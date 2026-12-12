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
from backend_patch import patch_backends  # noqa: E402
import discovery               # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def dies(call):
    """The message `call` dies with, "" when it returns."""
    with mock.patch.object(lc, "die", side_effect=SystemExit("died")) as lc_die, \
            patch_backends("die", side_effect=SystemExit("died")) as be_die:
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

# ── the places a provider offers now ───────────────────────────────────────────────────────────────────────────────
import json   # noqa: E402
import time   # noqa: E402

cache = Path(tmp.name) / "state" / "cloud_places.json"
os.environ[locations.PLACES_CACHE_ENV] = str(cache)
calls = []


def fetch():
    calls.append(1)
    return ["nbg1", "fsn1"]


check("current_places: read through the backend, sorted, and stored",
      locations.current_places("hetzner:default", fetch) == ["fsn1", "nbg1"] and len(calls) == 1
      and json.loads(cache.read_text())["hetzner:default"]["places"] == ["fsn1", "nbg1"])
check("current_places: a list younger than a day is not read again",
      locations.current_places("hetzner:default", fetch) == ["fsn1", "nbg1"] and len(calls) == 1)
check("current_places: refresh reads it again", locations.current_places("hetzner:default", fetch, True)
      and len(calls) == 2)
aged = json.loads(cache.read_text())
aged["hetzner:default"]["fetched"] = int(time.time()) - locations.PLACES_MAX_AGE - 5
cache.write_text(json.dumps(aged))
check("current_places: a list a day old is read again", locations.current_places("hetzner:default", fetch)
      and len(calls) == 3)
cache.write_text(json.dumps(aged))


def unreachable():
    raise RuntimeError("no route")


check("current_places: an unreachable provider answers the list read last, whatever its age",
      locations.current_places("hetzner:default", unreachable) == ["fsn1", "nbg1"])
check("current_places: an unreachable provider with nothing read before is unknown",
      locations.current_places("aws:other", unreachable) is None)
check("current_places: a provider without a listing is unknown, and nothing is stored for it",
      locations.current_places("scaleway:default", lambda: None) is None
      and "scaleway:default" not in json.loads(cache.read_text()))
check("current_places: each account has its own list",
      locations.current_places("hetzner:second", lambda: ["hel1"]) == ["hel1"]
      and locations.current_places("hetzner:default", fetch) == ["fsn1", "nbg1"])

hetzner = backends.HetznerBackend.__new__(backends.HetznerBackend)
hetzner.account = "third"
with mock.patch.object(hetzner, "_api", return_value={"locations": [{"name": "fsn1"}, {"name": "nbg1"}, {}]}) as api:
    check("places (Hetzner): the names of GET /locations",
          hetzner.places() == ["fsn1", "nbg1"] and api.call_args[0] == ("GET", "/locations"))
    check("place_problem: none when the provider offers the label's place",
          backends.place_problem(hetzner, "hetzner", "central-europe") == "")
    problem = backends.place_problem(hetzner, "hetzner", "cloud-only")
    check("place_problem: a place the provider does not offer is named with the ones it does",
          "'hel1'" in problem and "fsn1, nbg1" in problem and str(own) in problem)
    check("place_problem: none for a label without a place on that backend",
          backends.place_problem(hetzner, "hetzner", "lab-room-1") == "")
aws = backends.AWSBackend.__new__(backends.AWSBackend)
with mock.patch.object(aws, "_aws", return_value={"Regions": [{"RegionName": "eu-central-1"}, {"RegionName": "us-east-1"}]}):
    check("places (AWS): the RegionName of every enabled region", aws.places() == ["eu-central-1", "us-east-1"])
gcp = backends.GCPBackend.__new__(backends.GCPBackend)
with mock.patch.object(gcp, "_gcloud", return_value=[{"name": "europe-west3-a", "status": "UP"},
                                                     {"name": "europe-west3-b", "status": "DOWN"}]):
    check("places (GCP): the zones that are up", gcp.places() == ["europe-west3-a"])
alibaba = backends.AlibabaBackend.__new__(backends.AlibabaBackend)
with mock.patch.object(alibaba, "_aliyun", return_value={"Regions": {"Region": [{"RegionId": "eu-central-1"}]}}):
    check("places (Alibaba): the RegionId of every region", alibaba.places() == ["eu-central-1"])
upcloud = backends.UpCloudBackend.__new__(backends.UpCloudBackend)
with mock.patch.object(upcloud, "_api", return_value={"zones": {"zone": [{"id": "de-fra1"}, {"id": "fi-hel1"}]}}):
    check("places (UpCloud): the id of every zone", upcloud.places() == ["de-fra1", "fi-hel1"])
ovh = backends.OVHcloudBackend.__new__(backends.OVHcloudBackend)
ovh.service_name = "proj"
with mock.patch.object(ovh, "_api", return_value=["DE1", "GRA11"]) as api:
    check("places (OVHcloud): the project's region names",
          ovh.places() == ["DE1", "GRA11"] and api.call_args[0] == ("GET", "/cloud/project/proj/region"))
exoscale = backends.ExoscaleBackend.__new__(backends.ExoscaleBackend)
with mock.patch.object(exoscale, "_exo", return_value=[{"name": "de-fra-1"}, {"name": "ch-gva-2"}]):
    check("places (Exoscale): the name of every zone", exoscale.places() == ["de-fra-1", "ch-gva-2"])
check("places: Scaleway, libvirt and Harvester have no listing",
      backends.ScalewayBackend.__new__(backends.ScalewayBackend).places() is None
      and backends.LibvirtBackend.__new__(backends.LibvirtBackend).places() is None)

# ── the command ────────────────────────────────────────────────────────────────────────────────────────────────────
import contextlib        # noqa: E402
import importlib.util    # noqa: E402
import io                # noqa: E402

_spec = importlib.util.spec_from_file_location("lab_locations", str(_REPO / "scripts" / "lab_locations.py"))
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    check("command: no subcommand prints the help, list prints the labels",
          tool.main([]) == 0 and tool.main(["list"]) == 0)
check("command: list says what each label is on each target",
      "central-europe" in out.getvalue() and "hetzner: fsn1" in out.getvalue())
out, errors = io.StringIO(), io.StringIO()
with mock.patch.object(backends, "get_backend_for_account", return_value=hetzner), \
        mock.patch("primary.load_config", return_value={}), \
        mock.patch.object(hetzner, "_api", return_value={"locations": [{"name": "fsn1"}]}), \
        contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
    code = tool.main(["places", "--cloud-account", "fourth"])
check("command: places prints what the provider offers and fails on a label naming another place",
      code == 1 and "hetzner offers: fsn1" in out.getvalue() and "'hel1'" in errors.getvalue())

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
