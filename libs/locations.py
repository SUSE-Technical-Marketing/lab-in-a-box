#!/usr/bin/env python3
"""
Locations: what a lab's "location" (a label such as "central-europe" or "lab-room-1") is on each target, so a lab
definition says where a node should be in the operator's own words and never names a hypervisor, a region or a zone.

The operator's file is /etc/lab_creation/locations.yaml (LAB_LOCATIONS in the environment overrides the path);
templates/locations.yaml.example documents it. Each label carries one entry per target, named after the backend:

  kvm               one KVM hypervisor, or a list of them; a node is created on the one with the most free resources
  any cloud backend that provider's own name for the place (a region, a zone or a location)

A label the file does not name is, on KVM, a hypervisor's own name. On a cloud it is an error, since no provider's
place can be guessed from a label.

    location_of(definition, vm_name)  -> the node's location, else common's, else ""
    kvm_hosts(label)                  -> the hypervisors of `label`
    cloud_place(label, target)        -> the provider's place of `label`, "" when the file has none for `target`
    labels()                          -> every label of the file with its entries
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

__version__ = "__LABVERSION__"

import os
from pathlib import Path

SCHEMA_VERSION = "1.0"
OPERATOR_PATH = "/etc/lab_creation/locations.yaml"
OPERATOR_PATH_ENV = "LAB_LOCATIONS"
KVM = "kvm"

_cache = {}


def operator_path() -> Path:
    """The operator's locations file: LAB_LOCATIONS when set, else /etc/lab_creation/locations.yaml."""
    return Path(os.environ.get(OPERATOR_PATH_ENV) or OPERATOR_PATH)


def labels() -> dict:
    """
    Every label of the operator's file: {label: {target: entry}}, {} when there is no file. Read once per process
    and path. RuntimeError when the file exists and cannot be read.
    """
    path = operator_path()
    key = str(path)
    if key in _cache:
        return _cache[key]
    found = {}
    if path.is_file():
        try:
            import yaml
        except ImportError:
            raise RuntimeError("PyYAML is required to read the locations file '{}'".format(path))
        try:
            data = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError as e:
            raise RuntimeError("the locations file '{}' is not valid YAML: {}".format(path, e))
        found = data.get("locations") if isinstance(data, dict) else None
        if not isinstance(found, dict):
            raise RuntimeError("the locations file '{}' has no 'locations' mapping".format(path))
        found = {str(label): (entry if isinstance(entry, dict) else {}) for label, entry in found.items()}
    _cache[key] = found
    return found


def location_of(definition: dict, vm_name: str) -> str:
    """The location of node `vm_name`: its own, else common's, else ""."""
    node = (definition.get("nodes") or {}).get(vm_name) or {}
    common = definition.get("common") or {}
    return str(node.get("location") or common.get("location") or "").strip()


def kvm_hosts(label: str) -> list:
    """
    The KVM hypervisors of `label`: the "kvm" entry of the label in the operator's file, or [label] when the file
    does not name the label, which is then a hypervisor's own name. [] when the file names the label without a
    "kvm" entry.
    """
    known = labels()
    if label not in known:
        return [label]
    hosts = known[label].get(KVM) or []
    return [str(host) for host in ([hosts] if isinstance(hosts, str) else hosts)]


def cloud_place(label: str, target: str) -> str:
    """The provider's own name of `label` on cloud backend `target`, "" when the operator's file has none."""
    return str((labels().get(label) or {}).get(target) or "")
