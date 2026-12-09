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
    current_places(key, fetch)        -> the places a provider account offers now, read at most once a day

A provider's own list of places changes over time. It is read through the backend (VMBackend.places()) when a node
with a location is created, kept in /var/lib/lab_creation/cloud_places.json (LAB_PLACES_CACHE overrides the path)
and read again once it is a day old, so an entry of the operator's file naming a place the provider no longer offers
is refused with the places it does offer.
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

__version__ = "__LABVERSION__"

import json
import os
import time
from pathlib import Path

SCHEMA_VERSION = "1.0"
OPERATOR_PATH = "/etc/lab_creation/locations.yaml"
OPERATOR_PATH_ENV = "LAB_LOCATIONS"
KVM = "kvm"
PLACES_CACHE = "/var/lib/lab_creation/cloud_places.json"
PLACES_CACHE_ENV = "LAB_PLACES_CACHE"
PLACES_MAX_AGE = 86400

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


def places_cache_path() -> Path:
    """The file the providers' places are kept in: LAB_PLACES_CACHE when set, else under /var/lib/lab_creation."""
    return Path(os.environ.get(PLACES_CACHE_ENV) or PLACES_CACHE)


def _cached_places() -> dict:
    """The cache file's content, {key: {"fetched": epoch seconds, "places": [...]}}; {} when it cannot be read."""
    try:
        data = json.loads(places_cache_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def current_places(key: str, fetch, refresh: bool = False):
    """
    The places provider account `key` ("<backend>:<account>") offers now, as a list of the provider's own names, or
    None when they cannot be known.

    The cached list is answered while it is younger than PLACES_MAX_AGE, unless `refresh`. Otherwise fetch() is
    called: it returns the list, or None when the provider has no way to list its places, and raises RuntimeError
    when the provider cannot be reached, in which case the cached list is answered whatever its age. A list that
    was read is stored; a cache file that cannot be written is not an error, the list is then read again next time.
    """
    cached = _cached_places()
    entry = cached.get(key) if isinstance(cached.get(key), dict) else {}
    if not refresh and entry.get("places") and time.time() - float(entry.get("fetched") or 0) < PLACES_MAX_AGE:
        return list(entry["places"])
    try:
        places = fetch()
    except RuntimeError:
        return list(entry["places"]) if entry.get("places") else None
    if places is None:
        return None
    cached[key] = {"fetched": int(time.time()), "places": sorted(str(place) for place in places)}
    path = places_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(cached, indent=1, sort_keys=True))
        os.replace(str(tmp), str(path))
    except OSError:
        pass
    return list(cached[key]["places"])
