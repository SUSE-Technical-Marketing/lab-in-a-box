#!/usr/bin/env python3
"""
The image catalogue: what a product name in SOURCE_IMAGE ("sles16", "debian13") is on each target, so a lab definition
names an operating system and never a file, a URL or a provider's image ID.

Three files, merged in this order product by product and, inside a product, target by target:

  * shipped:     /usr/share/lab_creation/images.json (a checkout: <repo>/templates/images.json), replaced by an
                 upgrade
  * discovered:  <operator file>.system_modified.yaml, written by `lab_image_catalogue.py discover --write` with the
                 images it found at a cloud provider (libs/image_discovery.py)
  * operator:    /etc/lab_creation/images.yaml (IMAGE_CATALOGUE in the environment overrides the path), which adds
                 products and replaces the targets it names; templates/images.yaml.example documents every key

A product carries a "label", a "match" (groups of words: a provider's image is this product when its name holds a
word of every group) and one block per target, named after the backend ("kvm" for libvirt, "aws", "gcp", ...):

  kvm   file      the image's file name in the hypervisor's image directory, per architecture. A shell pattern
                  ("rhel-9.*-x86_64-kvm.qcow2") names the newest file that matches.
        url       the directory the file is downloaded from when it is not there (a string, or one per architecture)
        checksum  the checksum file in that directory, or a full URL; "{file}" stands for the file name
        obtain    where an operator gets a file that cannot be downloaded without an account
        index     for a file whose name changes with every release: the https page of its publisher that links to
                  it (a string, or one per architecture). "file" is then a shell pattern, the newest link that
                  matches is downloaded, and "checksum" is the name or pattern of the checksum file among the same
                  page's links ("{file}" stands for the file found). Read when a lab is created, never when one
                  is validated.
        directory with "index", for a publisher that keeps each release in a directory of its own: a shell
                  pattern for the directories the index page links to. The newest one is the page the file and
                  the checksum file are looked up in.
  harvester
        file, url, index, directory    as for kvm: the file Harvester downloads to make its own image of the
                  product, which is named after the release found. An address whose content changes ("latest")
                  does not belong here: Harvester downloads an image again from it when it has lost every copy.
        image     instead of those: the name of a VirtualMachineImage the operator imported
  any other cloud
        image     the provider's own name for the image (a slug, a family, a template name or an ID), as one string
                  or per architecture
  any   deploy    how a node of this product is deployed on this target, by lab parameter (config_method, VM_BOOT,
                  VM_MACHINE, network_renderer): the value a lab that sets none gets, or {default, supported} to
                  also refuse a lab that sets a value the product does not support there
  aws   ssm       an AWS Systems Manager public parameter per architecture, or
        owner, name, include_deprecated    the publisher's account ID and an image name pattern per architecture

    products()                  -> every product, merged
    product_names()             -> product name -> label
    target_image(product, target, arch)  -> ProductImage, or None when the name is no product with a file there
    kvm_image(product, arch)    -> target_image() on a KVM hypervisor
    published(found)            -> a ProductImage with an "index", as the file its publisher's page links to now
    deploy(product, target)     -> lab parameter -> (default, supported values) on that target
    cloud_image(product, target, arch)  -> the provider's image name, "" when the catalogue has none
    forget()                    -> read the files again on the next use
    target_products(target)     -> product name -> that target's block (with the product's label)
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

__version__ = "__LABVERSION__"

import fnmatch
import json
import os
import posixpath
import re
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from html.parser import HTMLParser
from pathlib import Path

SCHEMA_VERSION = "1.4"
SHIPPED_PATHS = (Path("/usr/share/lab_creation/images.json"),
                 Path(__file__).resolve().parents[1] / "templates" / "images.json")
OPERATOR_PATH = "/etc/lab_creation/images.yaml"
OPERATOR_PATH_ENV = "IMAGE_CATALOGUE"

# A SUSE product name may carry how it is licensed on a cloud, which a hypervisor's own image file does not have.
_LICENSING_SUFFIX = re.compile(r"-(byos|payg)$")
_PATTERN_CHARS = re.compile(r"[*?\[]")

# One product's image file on a target. `file` is a file name, or a shell pattern when `is_pattern`; `url` and
# `checksum_url` are "" for an image that is not downloaded; `obtain` says where such a file comes from. `index` is
# the page that links to the newest file matching `file` and to the checksum file matching `index_checksum`, or to
# the directories matching `directory` that hold them; all "" for a product without one (published() resolves them).
# `release` is a file name that tells one release from the next: the file's own, with the release directory's name
# added when the publisher names the file the same in every release. "" until the file is known.
ProductImage = namedtuple(
    "ProductImage", "product file is_pattern url checksum_url obtain index index_checksum directory release")

# What a link of an index page may be named to be taken as an image or checksum file.
_LINKED_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
INDEX_TIMEOUT = 30
INDEX_MAX_BYTES = 2 * 1024 * 1024

_cache = {}
_published_cache = {}


def operator_path() -> Path:
    """The operator's catalogue file: $IMAGE_CATALOGUE, else /etc/lab_creation/images.yaml."""
    return Path(os.environ.get(OPERATOR_PATH_ENV) or OPERATOR_PATH)


def _shipped() -> dict:
    """The products of the shipped catalogue; RuntimeError when no copy of it is installed."""
    for path in SHIPPED_PATHS:
        if path.is_file():
            return json.loads(path.read_text()).get("products") or {}
    raise RuntimeError("the image catalogue is not installed: none of {} exists".format(
        ", ".join(str(p) for p in SHIPPED_PATHS)))


def forget() -> None:
    """Drop what was read, so the next use reads the catalogue files and the index pages again."""
    _cache.clear()
    _published_cache.clear()


def _yaml_products(path: Path) -> dict:
    """The products of catalogue file `path`, {} when there is none; RuntimeError when it cannot be read."""
    if not path.is_file():
        return {}
    try:
        import yaml
    except ImportError:
        raise RuntimeError("PyYAML is required to read the image catalogue '{}'".format(path))
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise RuntimeError("the image catalogue '{}' is not valid YAML: {}".format(path, e))
    products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(products, dict):
        raise RuntimeError("the image catalogue '{}' has no 'products' mapping".format(path))
    return products


def products() -> dict:
    """
    Every product, by name: the shipped catalogue with the discovered file and then the operator's file merged
    over it. A product a later file names keeps the targets that file's entry does not mention. Read once per
    process and path; forget() reads again.
    """
    key = str(operator_path())
    if key not in _cache:
        merged = {name: dict(entry) for name, entry in _shipped().items()}
        for path in (Path(key + ".system_modified.yaml"), operator_path()):
            for name, entry in _yaml_products(path).items():
                merged[str(name).lower()] = dict(merged.get(str(name).lower()) or {}, **(entry or {}))
        _cache[key] = merged
    return _cache[key]


def product_names() -> dict:
    """Product name -> its label, for every product in the catalogue."""
    return {name: str(entry.get("label") or name) for name, entry in products().items()}


def target_products(target: str) -> dict:
    """Product name -> its `target` block with the product's "label" added, for every product that has that block."""
    return {name: dict(entry[target], label=str(entry.get("label") or name))
            for name, entry in products().items() if isinstance(entry.get(target), dict)}


def product_key(product: str) -> str:
    """`product` as the catalogue names it: lower case, without the "-byos"/"-payg" a cloud's licensing adds."""
    return _LICENSING_SUFFIX.sub("", str(product or "").strip().lower())


def deploy(product: str, target: str) -> dict:
    """
    How a node of `product` is deployed on `target` ("kvm", "aws", ...): lab parameter -> (default, supported), from
    the target block's "deploy". `supported` is the tuple of values the product accepts there, empty when any value
    is accepted. {} when `product` is not a product name or says nothing for that target.
    """
    block = ((products().get(product_key(product)) or {}).get(target) or {}).get("deploy") or {}
    out = {}
    for key, spec in block.items():
        if isinstance(spec, dict):
            out[key] = (str(spec.get("default", "")), tuple(str(v) for v in spec.get("supported") or ()))
        else:
            out[key] = (str(spec), ())
    return out


def cloud_image(product: str, target: str, arch: str = "x86_64") -> str:
    """The provider's own image name of `product` on cloud `target` for `arch`; "" when the catalogue has none."""
    block = (products().get(product_key(product)) or {}).get(target)
    return _for_arch(block.get("image"), arch) if isinstance(block, dict) else ""


def _for_arch(value, arch: str) -> str:
    """`value` for architecture `arch`: itself when it is a string, its `arch` key when it is a mapping, else ""."""
    if isinstance(value, dict):
        return str(value.get(arch) or "")
    return str(value or "")


def kvm_image(product: str, arch: str = "x86_64"):
    """target_image() of `product` on a KVM hypervisor."""
    return target_image(product, "kvm", arch)


def target_image(product: str, target: str, arch: str = "x86_64"):
    """
    The ProductImage of `product` on `target` ("kvm", "harvester") for architecture `arch` ("x86_64" or "arm64"), or
    None when `product` is not a product name whose `target` block names a file for that architecture. "-byos" and
    "-payg" are ignored: they choose a cloud's licensing.
    """
    name = product_key(product)
    block = (products().get(name) or {}).get(target)
    if not isinstance(block, dict):
        return None
    file_name = _for_arch(block.get("file"), arch)
    if not file_name:
        return None
    is_pattern = bool(_PATTERN_CHARS.search(file_name))
    base = _for_arch(block.get("url"), arch)
    url = checksum_url = ""
    if base and not is_pattern:
        base = base if base.endswith("/") else base + "/"
        url = base + file_name
        checksum = _for_arch(block.get("checksum"), arch).replace("{file}", file_name)
        checksum_url = checksum if "://" in checksum else (base + checksum if checksum else "")
    index = _for_arch(block.get("index"), arch)
    return ProductImage(name, file_name, is_pattern, url, checksum_url, str(block.get("obtain") or ""), index,
                        _for_arch(block.get("checksum"), arch) if index else "",
                        str(block.get("directory") or "") if index else "", file_name if url else "")


class _Links(HTMLParser):
    """Collects the href of every <a> of a page in `hrefs`."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "a":
            self.hrefs.extend(value for key, value in attrs if key == "href" and value)


def read_page(url: str) -> tuple:
    """(final URL, text) of https page `url`, redirects followed; RuntimeError when it cannot be read."""
    if not url.startswith("https://"):
        raise RuntimeError("an image index must be an https:// URL (got '{}')".format(url))
    try:
        with urllib.request.urlopen(url, timeout=INDEX_TIMEOUT) as response:
            return response.geturl(), response.read(INDEX_MAX_BYTES).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError("could not read the image index {}: {}".format(url, e))


def _linked(page_url: str, text: str, directories: bool = False) -> dict:
    """
    Name -> https URL for every link of page `text` (read from `page_url`) to a plainly named file, or with
    `directories` to a plainly named directory below the page itself.
    """
    parser = _Links()
    parser.feed(text)
    links = {}
    for href in parser.hrefs:
        link = urllib.parse.urljoin(page_url, href)
        path = urllib.parse.urlsplit(link).path
        name = posixpath.basename(path.rstrip("/"))
        if not link.startswith("https://") or not _LINKED_FILE.match(name) or path.endswith("/") != directories:
            continue
        if directories and not link.startswith(page_url):
            continue
        links[name] = link
    return links


def _newest(names, pattern: str) -> str:
    """The newest of `names` that match shell pattern `pattern`, "" when none does."""
    matching = sorted((name for name in names if fnmatch.fnmatchcase(name, pattern)), key=_release_order)
    return matching[-1] if matching else ""


def _published(found: ProductImage) -> tuple:
    """(file, URL, checksum URL, release) of `found` as its index lists it now; RuntimeError when it does not."""
    page_url, text = read_page(found.index)
    directory = ""
    if found.directory:
        directories = _linked(page_url, text, directories=True)
        directory = _newest(directories, found.directory)
        if not directory:
            raise RuntimeError("the image index {} links to no directory named like {}".format(
                found.index, found.directory))
        page_url, text = read_page(directories[directory])
    links = _linked(page_url, text)
    file_name = _newest(links, found.file)
    if not file_name:
        raise RuntimeError("the image index {} links to no image named like {}".format(page_url, found.file))
    checksum = _newest(links, found.index_checksum.replace("{file}", file_name)) if found.index_checksum else ""
    if found.index_checksum and not checksum:
        raise RuntimeError("the image index {} links to no checksum file named like {}".format(
            page_url, found.index_checksum))
    stem, suffix = posixpath.splitext(file_name)
    release = file_name if directory in file_name else "{}-{}{}".format(stem, directory, suffix)
    return file_name, links[file_name], links.get(checksum, ""), release


def _release_order(name: str) -> list:
    """A sort key that orders file names by the numbers in them as numbers: "2023.9" before "2023.12"."""
    return [(1, int(part), "") if part.isdigit() else (0, 0, part) for part in re.split(r"(\d+)", name)]


def published(found: ProductImage) -> ProductImage:
    """
    `found`, a ProductImage with an `index`, as the file its publisher lists now: `file` is the newest of the links
    of the index page that match the pattern (the numbers in a name compared as numbers), `url` that link,
    `checksum_url` the link matching `index_checksum` ("" when the product names none) and `release` the name that
    tells this release from the next. With a `directory`, the links are those of the newest directory the index
    page links to. Asks once per index and process (forget() asks again). RuntimeError when a page cannot be read
    or links to no such directory, image or checksum file.
    """
    key = (found.index, found.directory, found.file, found.index_checksum)
    if key not in _published_cache:
        try:
            _published_cache[key] = _published(found)
        except RuntimeError as e:
            _published_cache[key] = str(e)
    result = _published_cache[key]
    if isinstance(result, str):
        raise RuntimeError(result)
    return found._replace(file=result[0], is_pattern=False, url=result[1], checksum_url=result[2], release=result[3])
