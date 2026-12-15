#!/usr/bin/env python3
"""
SUSE Public Cloud Information Tracker (https://susepubliccloudinfo.suse.com): the images SUSE publishes on each public
cloud, read over its public JSON API. Used to pick a provider's SLES, SUSE Linux Micro or openSUSE Leap image as SUSE
itself publishes it, never by a name search that could match an image someone else published under the same name.

    active_images(provider, region)      -> the images SUSE lists on a provider
    wanted(name)                         -> the SUSE product a SOURCE_IMAGE names, None when it names none
    newest(images, product, arch_suffix) -> the newest image of that product, {} when there is none
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

import collections
import json
import re
import urllib.request

API_URL = "https://susepubliccloudinfo.suse.com/v1"
TIMEOUT = 30

_LEAP_VERSION = re.compile(r"^opensuse-leap-(\d+)-(\d+)-", re.IGNORECASE)
# A provider's image names carry the "suse-" prefix (Amazon) or not (Google).
_SLES_VERSION = re.compile(r"^(?:suse-)?sles-(\d+)-(?:sp)?(\d+)-", re.IGNORECASE)
_MICRO_VERSION = re.compile(r"^(?:suse-)?sle-micro-(\d+)-(\d+)-", re.IGNORECASE)

# Variants that are not a plain pay-as-you-go SLES: BYOS wants a registration code before zypper
# works and is picked only when asked for, chost is the container host, ecs is built for another
# cloud, and sapcal, hardened and tomcat are their own products.
_SLES_VARIANTS = ("byos", "chost", "sapcal", "hardened", "sap", "ecs", "tomcat")

# SL Micro ships only a plain and a BYOS variant; the BYOS one is picked only when asked for.
_MICRO_VARIANTS = ("byos",)


def active_images(provider: str, region: str = "") -> list:
    """The active images SUSE lists for `provider` ("amazon", "google", ...), limited to `region` when given."""
    path = "{}/{}/{}images/active.json".format(API_URL, provider, region + "/" if region else "")
    with urllib.request.urlopen(path, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8")).get("images", [])


def arch_matches(name: str, arch_suffix: str) -> bool:
    """
    Whether image `name` is for the architecture `arch_suffix` ("-x86_64", "-arm64").

    The name either ends in the suffix, as the SLES and Leap images do, or carries it as its second-to-last segment
    followed by a billing-entity suffix, as the SL Micro images do ("...-hvm-ssd-x86_64-ltd").
    """
    if name.endswith(arch_suffix):
        return True
    head, _, tail = name.rpartition("-")
    return bool(tail) and head.endswith(arch_suffix)


def _has_variant(name: str, variant: str) -> bool:
    """Whether image `name` carries `variant` as one of its dash-separated parts."""
    return "-{}-".format(variant) in name or name.endswith("-" + variant)


def _newest(images: list, arch_suffix: str, version_re, variants: tuple,
            major: int = 0, minor: int = -1, require: str = "") -> dict:
    """
    The newest image of `images` whose name `version_re` matches with its major and minor version as the two groups,
    for `arch_suffix`, excluding every name carrying one of `variants` and, when `require` is given, every name not
    carrying it: the highest version, then the latest publish date, then the name, so a choice between two images
    differing only in a trailing suffix is stable. `major` and `minor` limit the result to one version; 0 and -1 take
    the highest there is. {} when there is none.
    """
    found = []
    for image in images:
        name = image.get("name", "")
        match = version_re.match(name)
        if not match or not arch_matches(name, arch_suffix):
            continue
        if any(_has_variant(name, variant) for variant in variants):
            continue
        if require and not _has_variant(name, require):
            continue
        version = (int(match.group(1)), int(match.group(2)))
        if major and version[0] != major:
            continue
        if minor >= 0 and version[1] != minor:
            continue
        found.append((version, image.get("publishedon", ""), name, image))
    return max(found, key=lambda entry: entry[:3])[3] if found else {}


def newest_leap(images: list, arch_suffix: str, major: int = 0, minor: int = -1) -> dict:
    """
    The newest openSUSE Leap image of `images` for `arch_suffix`. `major` and `minor` limit it to one version
    (16 and 0 for Leap 16.0); 0 and -1 take the highest there is.
    """
    return _newest(images, arch_suffix, _LEAP_VERSION, (), major=major, minor=minor)


def newest_sles(images: list, arch_suffix: str, major: int = 0, minor: int = -1, byos: bool = False) -> dict:
    """
    The newest plain SLES image of `images` for `arch_suffix`. `major` limits it to one major version (16 for
    SLES 16.x) and `minor` to one service pack or minor release (7 for SLES 15 SP7); 0 and -1 take the highest there
    is. A SLES 15 name spells its minor version "sp7" and a SLES 16 one "0", and both are read as the minor version
    here.

    The pay-as-you-go image by default; `byos` asks for the bring-your-own-subscription one instead, which needs no
    provider marketplace subscription but has no package repositories until the node is registered with a
    registration code. chost, ecs, sapcal, hardened and tomcat are different products and are never picked.
    """
    variants = tuple(v for v in _SLES_VARIANTS if v != "byos") if byos else _SLES_VARIANTS
    return _newest(images, arch_suffix, _SLES_VERSION, variants, major=major, minor=minor,
                   require="byos" if byos else "")


def newest_micro(images: list, arch_suffix: str, major: int = 0, minor: int = -1, byos: bool = False) -> dict:
    """
    The newest SUSE Linux Micro (SLE Micro) image of `images` for `arch_suffix`. `major` and `minor` limit it to one
    version (6 and 1 for SL Micro 6.1); 0 and -1 take the highest there is.

    The pay-as-you-go image by default; `byos` asks for the bring-your-own-subscription one instead, on the same
    terms as newest_sles().
    """
    variants = tuple(v for v in _MICRO_VARIANTS if v != "byos") if byos else _MICRO_VARIANTS
    return _newest(images, arch_suffix, _MICRO_VERSION, variants, major=major, minor=minor,
                   require="byos" if byos else "")


# The SUSE product names a SOURCE_IMAGE may carry, each with the picker that answers it, what to call the product in
# a message, and whether it comes in a bring-your-own-subscription and a pay-as-you-go build. "micro" and "slmicro"
# are the same product, as are "leap" and "opensuse".
_PRODUCTS = {
    "sles": (newest_sles, "SLES", True),
    "slmicro": (newest_micro, "SL Micro", True),
    "micro": (newest_micro, "SL Micro", True),
    "leap": (newest_leap, "openSUSE Leap", False),
    "opensuse": (newest_leap, "openSUSE Leap", False),
}
_PRODUCT_NAME = re.compile(r"^({})(\d+)?(?:[.-](\d+))?(-byos|-payg)?$".format("|".join(_PRODUCTS)))

# A SUSE product as a SOURCE_IMAGE names it. `picker` is its newest_*() function and `label` its name in a message;
# `major` and `minor` are the version asked for (0 and -1 when none); `suffix` is the "-byos"/"-payg" the name
# carries, "" when none; `licensed` says the product comes in both builds; `byos` says the
# bring-your-own-subscription build is the one to pick, which is the default for a licensed product.
Product = collections.namedtuple("Product", "picker label major minor suffix licensed byos")


def wanted(name: str):
    """
    The Product that SOURCE_IMAGE `name` asks for ("sles", "sles16", "sles15.7", "slmicro6.1-payg", "leap16", ...),
    None when `name` is not a SUSE product name.
    """
    match = _PRODUCT_NAME.match(str(name or "").strip().lower())
    if not match:
        return None
    picker, label, licensed = _PRODUCTS[match.group(1)]
    suffix = match.group(4) or ""
    return Product(picker, label, int(match.group(2) or 0), int(match.group(3)) if match.group(3) else -1,
                   suffix, licensed, licensed and suffix != "-payg")


def newest(images: list, product, arch_suffix: str) -> dict:
    """The newest image of `images` that is `product` (a Product) for `arch_suffix`; {} when there is none."""
    licensing = {"byos": True} if product.byos else {}
    return product.picker(images, arch_suffix, major=product.major, minor=product.minor, **licensing)
