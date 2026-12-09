#!/usr/bin/env python3
# Unit tests for libs/locations.py and what reads it: lab_creation's hypervisor selection, backends' placement of a
# cloud node and the lab-builder's location choices. Nothing here reaches a network or a hypervisor. Run from
# 174_locations.sh, in its own container — see tests/run_tests.sh.
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "webui" / "lib"))

import locations               # noqa: E402
import lab_creation as lc      # noqa: E402
import backends                # noqa: E402
import discovery               # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def dies(call):
    """The message `call` dies with, "" when it returns."""
    with mock.patch.object(lc, "die", side_effect=SystemExit("died")) as lc_die, \
            mock.patch.object(backends, "die", side_effect=SystemExit("died")) as be_die:
        try:
            call()
        except SystemExit:
            used = lc_die if lc_die.called else be_die
            return used.call_args[0][0]
    return ""


tmp = tempfile.TemporaryDirectory()
own = Path(tmp.name) / "locations.yaml"
os.environ[locations.OPERATOR_PATH_ENV] = str(own)

# ── no file ────────────────────────────────────────────────────────────────────────────────────────────────────────
check("no file: no label", locations.labels() == {})
check("no file: a location is a hypervisor's own name", locations.kvm_hosts("hv2") == ["hv2"])
check("no file: no cloud place", locations.cloud_place("central-europe", "aws") == "")

# ── the operator's file ────────────────────────────────────────────────────────────────────────────────────────────
own.write_text((_REPO / "templates" / "locations.yaml.example").read_text())
locations._cache.clear()
check("the example file is read: its labels", sorted(locations.labels()) == ["central-europe", "lab-room-1"])
check("kvm_hosts: a list of hypervisors, and one written as a plain string",
      locations.kvm_hosts("central-europe") == ["kvm1.example.lab", "kvm2.example.lab"]
      and locations.kvm_hosts("lab-room-1") == ["kvm3.example.lab"])
check("kvm_hosts: a label the file does not name is still a hypervisor's own name",
      locations.kvm_hosts("hv9") == ["hv9"])
check("cloud_place: the provider's own name, '' for a target the label has no entry for",
      locations.cloud_place("central-europe", "hetzner") == "fsn1"
      and locations.cloud_place("lab-room-1", "aws") == "" and locations.cloud_place("nowhere", "aws") == "")
check("the example names a place for every cloud backend",
      set(locations.labels()["central-europe"]) == set(backends.CLOUD_BACKEND_NAMES) | {locations.KVM})

lab = {"common": {"location": "central-europe"},
       "nodes": {"a": {}, "b": {"location": "lab-room-1"}, "c": {"location": "hv9"}}}
check("location_of: the node's own, else common's",
      [locations.location_of(lab, n) for n in "abc"] == ["central-europe", "lab-room-1", "hv9"]
      and locations.location_of({"nodes": {"x": {}}}, "x") == "")

own.write_text("locations: [not, a, mapping]\n")
locations._cache.clear()
try:
    locations.labels()
    check("a file without a locations mapping is refused", False)
except RuntimeError as e:
    check("a file without a locations mapping is refused, naming the file", str(own) in str(e))
own.write_text((_REPO / "templates" / "locations.yaml.example").read_text()
               + "  cloud-only:\n    aws: eu-west-1\n    hetzner: hel1\n")
locations._cache.clear()

# ── KVM: the hypervisor a node is created on ───────────────────────────────────────────────────────────────────────
config = {"REMOTE_HOST": "kvm1.example.lab", "KVM_HOSTS": "kvm1.example.lab kvm2.example.lab kvm3.example.lab"}
check("location_hosts: none without a location", lc.location_hosts({"nodes": {"x": {}}}, "x") == [])
check("image_source_hosts: a location's hypervisors are the candidates",
      lc.image_source_hosts(lab, "a", config) == ["kvm1.example.lab", "kvm2.example.lab"]
      and lc.image_source_hosts(lab, "b", config) == ["kvm3.example.lab"])
check("resolve_kvm_host: a location of one hypervisor is that hypervisor, without probing",
      lc.resolve_kvm_host(lab, "b", config)[0] == "kvm3.example.lab"
      and lc.resolve_kvm_host(lab, "c", config)[0] == "hv9")
with mock.patch.object(lc, "select_kvm_host", return_value="kvm2.example.lab") as picked:
    host, _uri = lc.resolve_kvm_host(lab, "a", config)
    check("resolve_kvm_host: a location of several hypervisors is chosen among them only",
          host == "kvm2.example.lab" and picked.call_args[0][0] == ["kvm1.example.lab", "kvm2.example.lab"])
asked = []


def fake_virsh(tool, host, virt_srv, args, **kwargs):
    asked.append(host)
    return mock.Mock(returncode=0 if host == "kvm2.example.lab" else 1)


with mock.patch.object(lc, "run_libvirt_tool", side_effect=fake_virsh):
    host, _uri = lc.locate_kvm_host(lab, "a", config)
    check("locate_kvm_host: an existing VM is looked for on its location's hypervisors only",
          host == "kvm2.example.lab" and asked == ["kvm1.example.lab", "kvm2.example.lab"])
message = dies(lambda: lc.resolve_kvm_host({"nodes": {"x": {"location": "cloud-only"}}}, "x", config))
check("a label without a KVM hypervisor stops the run, naming the label and the file",
      "'cloud-only'" in message and str(own) in message)

# ── clouds: the account's place ────────────────────────────────────────────────────────────────────────────────────
check("every cloud backend names its place setting; libvirt and harvester have none",
      all(backends.BACKENDS[n].PLACE_SETTING for n in backends.CLOUD_BACKEND_NAMES)
      and not backends.LibvirtBackend.PLACE_SETTING and not backends.HarvesterBackend.PLACE_SETTING)
check("the backends whose node may be placed outside the account's own place",
      sorted(n for n, c in backends.BACKENDS.items() if c.PLACE_PER_NODE)
      == ["exoscale", "hetzner", "scaleway", "upcloud"])
account = {"HETZNER_LOCATION": "nbg1", "AWS_REGION": "eu-central-1", "OTHER": "kept"}
check("placed_config: no location, or a backend without a place, leaves the settings alone",
      backends.placed_config("hetzner", "", account, "x") is account
      and backends.placed_config("libvirt", "central-europe", account, "x") is account)
placed = backends.placed_config("hetzner", "central-europe", account, "x")
check("placed_config: the place of the label replaces the account's, in a copy",
      placed["HETZNER_LOCATION"] == "fsn1" and placed["OTHER"] == "kept" and account["HETZNER_LOCATION"] == "nbg1")
check("placed_config: the account's own place is accepted where the account is bound to it",
      backends.placed_config("aws", "central-europe", account, "x") is account)
message = dies(lambda: backends.placed_config("aws", "cloud-only", account, "x"))
check("placed_config: another place is refused where the account is bound to its own",
      "'eu-west-1'" in message and "'eu-central-1'" in message and "AWS_REGION" in message)
message = dies(lambda: backends.placed_config("gcp", "cloud-only", {"GCP_ZONE": "europe-west3-a"}, "x"))
check("placed_config: a label without an entry for the backend stops the run, naming the file",
      "no 'gcp' entry" in message and str(own) in message)

mixed = {"common": {"location": "cloud-only"},
         "nodes": {"k": {"backend": "libvirt"}, "g": {"backend": "gcp"}, "h": {"backend": "hetzner"},
                   "v": {"backend": "harvester"}, "n": {"backend": "gcp", "location": "central-europe"}}}
problems = backends.location_problems(mixed, {}, list(mixed["nodes"]))
check("location_problems: the nodes whose backend the label has no entry for",
      len(problems) == 2 and "node 'k': location 'cloud-only' has no 'kvm' entry" in problems[0]
      and "node 'g': location 'cloud-only' has no 'gcp' entry" in problems[1])
check("location_problems: none for a lab without a location",
      backends.location_problems({"nodes": {"a": {"backend": "aws"}}}, {}, ["a"]) == [])

# ── the lab-builder's choices ──────────────────────────────────────────────────────────────────────────────────────
discovery._libs_cache.pop("locations", None)
choices = discovery.location_choices()
check("location_choices: every label, saying what it is on each target",
      [c["value"] for c in choices] == ["central-europe", "cloud-only", "lab-room-1"]
      and "kvm: kvm1.example.lab, kvm2.example.lab" in choices[0]["label"] and "aws: eu-central-1" in choices[0]["label"])
enums = discovery.dynamic_enums({"hosts": [{"host": "kvm1.example.lab", "error": None}]})
check("the location field offers the hypervisors, then the labels",
      [c["value"] for c in enums["location"]] == ["", "kvm1.example.lab", "central-europe", "cloud-only", "lab-room-1"])

tmp.cleanup()
if failures:
    print("{} locations check(s) failed".format(len(failures)))
    sys.exit(1)
print("all locations checks passed")
