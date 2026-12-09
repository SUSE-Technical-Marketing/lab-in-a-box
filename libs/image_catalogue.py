#!/usr/bin/env python3
"""
The image catalogue: what a product name in SOURCE_IMAGE ("sles16", "debian13") is on each target, so a lab definition
names an operating system and never a file, a URL or a provider's image ID.

Two files, merged product by product and, inside a product, target by target:

  * shipped:   /usr/share/lab_creation/images.json (a checkout: <repo>/templates/images.json), replaced by an upgrade
  * operator:  /etc/lab_creation/images.yaml (IMAGE_CATALOGUE in the environment overrides the path), which adds
               products and replaces the targets it names; templates/images.yaml.example documents every key

A product carries a "label" and one block per target, named after the backend ("kvm" for libvirt, "aws", ...):

  kvm   file      the image's file name in the hypervisor's image directory, per architecture. A shell pattern
                  ("rhel-9.*-x86_64-kvm.qcow2") names the newest file that matches.
        url       the directory the file is downloaded from when it is not there (a string, or one per architecture)
        checksum  the checksum file in that directory, or a full URL; "{file}" stands for the file name
        obtain    where an operator gets a file that cannot be downloaded without an account
  any   deploy    how a node of this product is deployed on this target, by lab parameter (config_method, VM_BOOT,
                  VM_MACHINE, network_renderer): the value a lab that sets none gets, or {default, supported} to
                  also refuse a lab that sets a value the product does not support there
  aws   ssm       an AWS Systems Manager public parameter per architecture, or
        owner, name, include_deprecated    the publisher's account ID and an image name pattern per architecture

    products()                  -> every product, merged
    product_names()             -> product name -> label
    kvm_image(product, arch)    -> KvmImage, or None when the name is no product with a kvm block
    deploy(product, target)     -> lab parameter -> (default, supported values) on that target
    target_products(target)     -> product name -> that target's block (with the product's label)
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

__version__ = "__LABVERSION__"

import json
import os
import re
from collections import namedtuple
from pathlib import Path

SCHEMA_VERSION = "1.1"
SHIPPED_PATHS = (Path("/usr/share/lab_creation/images.json"),
                 Path(__file__).resolve().parents[1] / "templates" / "images.json")
OPERATOR_PATH = "/etc/lab_creation/images.yaml"
OPERATOR_PATH_ENV = "IMAGE_CATALOGUE"

# A SUSE product name may carry how it is licensed on a cloud, which a hypervisor's own image file does not have.
_LICENSING_SUFFIX = re.compile(r"-(byos|payg)$")
_PATTERN_CHARS = re.compile(r"[*?\[]")

# One product's image on a KVM hypervisor. `file` is a file name, or a shell pattern when `is_pattern`; `url` and
# `checksum_url` are "" for an image that is not downloaded; `obtain` says where such a file comes from.
KvmImage = namedtuple("KvmImage", "product file is_pattern url checksum_url obtain")

_cache = {}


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


def _operator() -> dict:
    """The products of the operator's catalogue file, {} when there is none; RuntimeError when it cannot be read."""
    path = operator_path()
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
    Every product, by name: the shipped catalogue with the operator's file merged over it. A product the operator
    names keeps the shipped targets the operator's entry does not mention. Read once per process and path.
    """
    key = str(operator_path())
    if key not in _cache:
        merged = {name: dict(entry) for name, entry in _shipped().items()}
        for name, entry in _operator().items():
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


def _for_arch(value, arch: str) -> str:
    """`value` for architecture `arch`: itself when it is a string, its `arch` key when it is a mapping, else ""."""
    if isinstance(value, dict):
        return str(value.get(arch) or "")
    return str(value or "")


def kvm_image(product: str, arch: str = "x86_64"):
    """
    The KvmImage of `product` for architecture `arch` ("x86_64" or "arm64"), or None when `product` is not a product
    name with a kvm block for that architecture. "-byos" and "-payg" are ignored: they choose a cloud's licensing.
    """
    name = product_key(product)
    block = (products().get(name) or {}).get("kvm")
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
    return KvmImage(name, file_name, is_pattern, url, checksum_url, str(block.get("obtain") or ""))
