#!/usr/bin/env python3
"""
Find a catalogue product among the images a cloud provider publishes, so an operator does not have to look up a
provider's image names by hand.

A backend's public_images() lists what its provider offers as {"id", "name", "arch"}. A product of the image catalogue
(libs/image_catalogue.py) carries "match": groups of words, and an image is a candidate for the product when its name
holds at least one word of every group. Candidates are suggestions: nothing here decides which image a lab boots.
record() stores a chosen one in the discovered catalogue file, which the catalogue reads below the operator's own.

    candidates(product, images, arch)     -> the images of `images` that match `product`, best first
    suggestions(backend_name, images)     -> product -> candidates, for every product without that target
    record(target, chosen)                -> write product -> image into the discovered catalogue file
    no_image_message(...)                 -> what to tell an operator whose product has no image on a target
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

__version__ = "__LABVERSION__"

import re
from pathlib import Path

import image_catalogue

_SEPARATORS = re.compile(r"[^a-z0-9.]+")


def _normal(text: str) -> str:
    """`text` in lower case with every run of punctuation and spaces as one space, padded with spaces."""
    return " {} ".format(_SEPARATORS.sub(" ", str(text or "").lower()).strip())


def _has_word(haystack: str, word: str) -> bool:
    """Whether normalized `haystack` holds `word` as whole words: "9" matches "rhel 9", not "rhel 9.6" or "19"."""
    return _normal(word) in haystack


def candidates(product: str, images: list, arch: str = "x86_64") -> list:
    """
    The entries of `images` ({"id", "name", "arch"}) that are `product` for architecture `arch`: every "match" group
    of the product has a word in the image's name. An image that names no architecture fits any. The shortest id
    comes first, since a longer one usually adds a variant (minimal, GPU, a build date), then the ids in reverse
    order so a newer build precedes an older one. [] when the product has no "match".
    """
    groups = (image_catalogue.products().get(image_catalogue.product_key(product)) or {}).get("match") or []
    if not groups:
        return []
    found = []
    for image in images:
        if image.get("arch") and image["arch"] != arch:
            continue
        name = _normal(image.get("name"))
        if all(any(_has_word(name, word) for word in group) for group in groups):
            found.append(image)
    found.sort(key=lambda image: str(image.get("id")), reverse=True)
    return sorted(found, key=lambda image: len(str(image.get("id"))))


def suggestions(target: str, images: list, arch: str = "x86_64") -> dict:
    """Product -> candidates(), for every catalogue product that has no `target` block and at least one candidate."""
    out = {}
    for product, entry in sorted(image_catalogue.products().items()):
        if isinstance(entry.get(target), dict):
            continue
        found = candidates(product, images, arch)
        if found:
            out[product] = found
    return out


def discovered_path() -> Path:
    """The discovered catalogue file: the operator's file name with ".system_modified.yaml" appended."""
    return Path("{}.system_modified.yaml".format(image_catalogue.operator_path()))


def record(target: str, chosen: dict, arch: str = "x86_64") -> Path:
    """
    Store `chosen` (product -> image id) as the `target` image of each product, for architecture `arch`, in the
    discovered catalogue file, keeping what it already holds. The operator's own file is never written. Returns the
    file's path. Raises RuntimeError when PyYAML is missing.
    """
    try:
        import yaml
    except ImportError:
        raise RuntimeError("PyYAML is required to write the image catalogue")
    path = discovered_path()
    data = (yaml.safe_load(path.read_text()) if path.is_file() else None) or {}
    data["schema_version"] = image_catalogue.SCHEMA_VERSION
    products = data.setdefault("products", {})
    for product, image_id in sorted(chosen.items()):
        block = products.setdefault(product, {}).setdefault(target, {})
        images = block.get("image") if isinstance(block.get("image"), dict) else {}
        block["image"] = dict(images, **{arch: image_id})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=True, default_flow_style=False))
    image_catalogue.forget()
    return path


def no_image_message(product: str, target: str, arch: str, images: list) -> str:
    """
    What to tell an operator whose `product` has no image configured for `target`: the closest images the provider
    lists (`images`, from the backend's public_images()), and where to write the one that is right.
    """
    found = candidates(product, images, arch)[:5]
    where = "{} (products.{}.{}.image.{})".format(image_catalogue.operator_path(), image_catalogue.product_key(product),
                                                  target, arch)
    if not found:
        return ("the image catalogue has no '{}' image for '{}' and none of the {} image(s) the provider lists looks "
                "like it: set SOURCE_IMAGE to the provider's own image name, or add it to {}".format(
                    target, product, len(images), where))
    listed = "; ".join("{} ({})".format(image["id"], image["name"]) for image in found)
    return ("the image catalogue has no '{}' image for '{}'. The provider lists: {}. Add the right one to {}, or run "
            "`lab_image_catalogue.py discover --write` to store the first of them".format(target, product, listed, where))
