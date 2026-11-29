#!/usr/bin/env python3
# Part of lab-in-a-box: which operating system a source image is, and the base channel a client of it registers with.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/os_channels.py: the operating system a source image file is, read off its name, and how a client of that system
registers with SUSE Multi-Linux Manager or Uyuni.

    os_of(image)            the OSES entry an image file name matches, or {}
    supports(entry, server) whether `server` ("smlm" or "uyuni") can register a client of `entry` without SCC
    activation_key(entry, server)   that entry's <server>_activation_keys item
    common_channels(entries)        every Uyuni spacewalk-common-channels section those entries need

Only the base channel is kept here. The key's child channels are read from the server when it is configured
(<server>_activation_key_auto_child_channels): on SMLM the product's mandatory channels and those of its recommended
extensions, the client tools among them; on Uyuni the channels spacewalk-common-channels created under the base.

"smlm" is the base channel label of the product in SUSE's product tree (scc.suse.com/suma/product_tree.json, tag
SUMA5.2). "uyuni" lists the sections of Uyuni's utils/spacewalk-common-channels.ini to create, base section first, and
"uyuni_base" the label that base section gets; an entry without them needs SCC on Uyuni too. An image that matches no
entry, or an architecture other than x86_64/amd64, is not one this table can register.
"""

import re

# key: the activation key's name, which the server prefixes with the organization ID ("1-sles16").
# suse: a SUSE operating system, which a Multi-Linux lab always includes one of.
# pattern: matched, case-insensitively, against the image file name; the first entry that matches wins.
OSES = (
    {"key": "sles15sp7", "desc": "SLES 15 SP7", "suse": True, "pattern": r"sles-?15-?sp7",
     "smlm": "sle-product-sles15-sp7-pool-x86_64"},
    {"key": "sles16", "desc": "SLES 16", "suse": True, "pattern": r"sles-?16\.0",
     "smlm": "sle-product-sles-16.0-x86_64"},
    {"key": "slmicro61", "desc": "SL Micro 6.1", "suse": True, "pattern": r"sl-micro.*6\.1",
     "smlm": "sl-micro-6.1-pool-x86_64"},
    {"key": "slmicro62", "desc": "SL Micro 6.2", "suse": True, "pattern": r"sl-micro.*6\.2",
     "smlm": "sl-micro-6.2-pool-x86_64"},
    {"key": "leap16", "desc": "openSUSE Leap 16", "suse": True, "pattern": r"leap-16\.0",
     "smlm": "opensuse-leap-16.0-x86_64",
     "uyuni": ("opensuse_leap16_0", "opensuse_leap16_0-uyuni-client"), "uyuni_base": "opensuse_leap16_0-x86_64"},
    {"key": "leap156", "desc": "openSUSE Leap 15.6", "suse": True, "pattern": r"leap-15\.6",
     "smlm": "opensuse-leap-15.6-pool-x86_64",
     "uyuni": ("opensuse_leap15_6", "opensuse_leap15_6-updates", "opensuse_leap15_6-sle-updates",
               "opensuse_leap15_6-backports-updates", "opensuse_leap15_6-uyuni-client"),
     "uyuni_base": "opensuse_leap15_6-x86_64"},
    {"key": "leapmicro61", "desc": "openSUSE Leap Micro 6.1", "suse": True, "pattern": r"leap-micro.*6\.1",
     "uyuni": ("opensuse_micro6_1", "opensuse_micro6_1-uyuni-client"), "uyuni_base": "opensuse_micro6_1-x86_64"},
    {"key": "rhel9", "desc": "RHEL 9", "suse": False, "pattern": r"rhel-9", "smlm": "el9-pool-x86_64"},
    {"key": "rhel10", "desc": "RHEL 10", "suse": False, "pattern": r"rhel-10", "smlm": "el10-pool-x86_64"},
    {"key": "centos7", "desc": "CentOS 7", "suse": False, "pattern": r"centos-7", "smlm": "centos7-x86_64",
     "uyuni": ("centos7", "centos7-updates", "centos7-uyuni-client"), "uyuni_base": "centos7-x86_64"},
    {"key": "alma9", "desc": "AlmaLinux 9", "suse": False, "pattern": r"almalinux-9", "smlm": "almalinux9-x86_64",
     "uyuni": ("almalinux9", "almalinux9-appstream", "almalinux9-uyuni-client"), "uyuni_base": "almalinux9-x86_64"},
    {"key": "alma10", "desc": "AlmaLinux 10", "suse": False, "pattern": r"almalinux-10", "smlm": "almalinux10-x86_64",
     "uyuni": ("almalinux10", "almalinux10-appstream", "almalinux10-uyuni-client"),
     "uyuni_base": "almalinux10-x86_64"},
    {"key": "rocky9", "desc": "Rocky Linux 9", "suse": False, "pattern": r"rocky-9", "smlm": "rockylinux-9-x86_64",
     "uyuni": ("rockylinux9", "rockylinux9-appstream", "rockylinux9-uyuni-client"),
     "uyuni_base": "rockylinux9-x86_64"},
    {"key": "rocky10", "desc": "Rocky Linux 10", "suse": False, "pattern": r"rocky-10", "smlm": "rockylinux-10-x86_64",
     "uyuni": ("rockylinux10", "rockylinux10-appstream", "rockylinux10-uyuni-client"),
     "uyuni_base": "rockylinux10-x86_64"},
    {"key": "oraclelinux9", "desc": "Oracle Linux 9", "suse": False, "pattern": r"oraclelinux-?9|^ol9",
     "smlm": "oraclelinux9-x86_64",
     "uyuni": ("oraclelinux9", "oraclelinux9-appstream", "oraclelinux9-uyuni-client"),
     "uyuni_base": "oraclelinux9-x86_64"},
    {"key": "oraclelinux10", "desc": "Oracle Linux 10", "suse": False, "pattern": r"oraclelinux-?10|^ol10",
     "smlm": "oraclelinux10-x86_64",
     "uyuni": ("oraclelinux10", "oraclelinux10-appstream", "oraclelinux10-uyuni-client"),
     "uyuni_base": "oraclelinux10-x86_64"},
    {"key": "amazonlinux2023", "desc": "Amazon Linux 2023", "suse": False, "pattern": r"al2023|amazon-?linux-?2023",
     "smlm": "amazonlinux2023-x86_64",
     "uyuni": ("amazonlinux2023", "amazonlinux2023-uyuni-client"), "uyuni_base": "amazonlinux2023-x86_64"},
    {"key": "ubuntu2204", "desc": "Ubuntu 22.04", "suse": False, "pattern": r"ubuntu-22\.04.*amd64",
     "smlm": "ubuntu-2204-amd64-main-amd64"},
    {"key": "ubuntu2404", "desc": "Ubuntu 24.04", "suse": False, "pattern": r"ubuntu-24\.04.*amd64",
     "smlm": "ubuntu-2404-amd64-main-amd64",
     "uyuni": ("ubuntu-2404-pool-amd64-uyuni", "ubuntu-2404-amd64-main-uyuni", "ubuntu-2404-amd64-main-updates-uyuni",
               "ubuntu-2404-amd64-main-security-uyuni", "ubuntu-2404-amd64-uyuni-client"),
     "uyuni_base": "ubuntu-24.04-pool-amd64-uyuni"},
    {"key": "debian12", "desc": "Debian 12", "suse": False, "pattern": r"debian-12.*amd64",
     "smlm": "debian-12-pool-amd64",
     "uyuni": ("debian-12-pool-amd64-uyuni", "debian-12-amd64-main-updates-uyuni",
               "debian-12-amd64-main-security-uyuni", "debian-12-amd64-uyuni-client"),
     "uyuni_base": "debian-12-pool-amd64-uyuni"},
    {"key": "debian13", "desc": "Debian 13", "suse": False, "pattern": r"debian-13.*amd64",
     "smlm": "debian-13-pool-amd64",
     "uyuni": ("debian-13-pool-amd64-uyuni", "debian-13-amd64-main-updates-uyuni",
               "debian-13-amd64-main-security-uyuni", "debian-13-amd64-uyuni-client"),
     "uyuni_base": "debian-13-pool-amd64-uyuni"},
)

_NOT_X86 = re.compile(r"aarch64|arm64|ppc64|s390x", re.IGNORECASE)


def os_of(image: str) -> dict:
    """The OSES entry source image file name `image` matches, or {} for one this table cannot register."""
    name = str(image or "").rsplit("/", 1)[-1]
    if _NOT_X86.search(name):
        return {}
    return next((dict(entry) for entry in OSES if re.search(entry["pattern"], name, re.IGNORECASE)), {})


def supports(entry: dict, server: str) -> bool:
    """Whether `server` ("smlm" or "uyuni") has a base channel for `entry`: SMLM through SCC, Uyuni without it."""
    return bool(entry.get("smlm" if server == "smlm" else "uyuni"))


def activation_key(entry: dict, server: str) -> dict:
    """`entry`'s activation key as a <server>_activation_keys item, its child channels read from the server."""
    p = server
    return {"{}_activation_key".format(p): entry["key"], "{}_activation_key_desc".format(p): entry["desc"],
            "{}_activation_key_base_channel".format(p): entry["smlm"] if server == "smlm" else entry["uyuni_base"],
            "{}_activation_key_auto_child_channels".format(p): "true"}


def common_channels(entries) -> list:
    """Every spacewalk-common-channels section `entries` need on Uyuni, in order, each once."""
    out = []
    for entry in entries:
        for section in entry.get("uyuni") or ():
            if section not in out:
                out.append(section)
    return out
