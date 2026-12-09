#!/usr/bin/env python3
# Unit tests for extra_disks: the schema field, backends.data_disks_of()/data_disk_problems(), the virt-install
# arguments LibvirtBackend builds for them and setup_lab's disk space check. Nothing here reaches a hypervisor. Run
# from 177_extra_disks.sh, in its own container — see tests/run_tests.sh.
import sys
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "scripts"))

import backends            # noqa: E402
import lab_schema_base     # noqa: E402
import schema_validate     # noqa: E402
import setup_lab           # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# ── the schema ─────────────────────────────────────────────────────────────────────────────────────────────────────
schema = lab_schema_base.base_lab_schema()
for section in ("common", "nodes"):
    field = [f for f in schema["sections"][section]["fields"] if f["name"] == "extra_disks"]
    items = {f["name"]: f for f in field[0]["item_fields"]} if field else {}
    check("the schema declares extra_disks in '{}' as a list of size, type and iops".format(section),
          len(field) == 1 and field[0]["type"] == "array" and items["size"]["required"]
          and items["type"]["enum"] == ["standard", "ssd", "fast"] and not items["iops"]["required"])
node_fields = schema["sections"]["nodes"]["fields"]
check("validation: a well-formed list is accepted",
      not schema_validate.section_findings(node_fields, {"extra_disks": [{"size": 200, "type": "fast", "iops": 3000},
                                                                         {"size": 10}]}, "nodes.n"))
check("validation: a disk without a size, and an unknown class, are refused",
      schema_validate.section_findings(node_fields, {"extra_disks": [{"type": "ssd"}]}, "nodes.n")
      and schema_validate.section_findings(node_fields, {"extra_disks": [{"size": 5, "type": "turbo"}]}, "nodes.n"))

# ── what the lab asks for ──────────────────────────────────────────────────────────────────────────────────────────
lab = {"common": {"extra_disks": [{"size": 100, "type": "standard"}]},
       "nodes": {"a": {}, "own": {"extra_disks": [{"size": "200", "type": "fast", "iops": 4000}, {"size": 50}]},
                 "none": {"extra_disks": []}, "bad": {"extra_disks": [{"size": 0}, {"type": "ssd"}, "x"]},
                 "c": {"backend": "aws"}}}
check("data_disks_of: common's list for a node that names none",
      backends.data_disks_of(lab, "a") == [{"size": 100, "type": "standard", "iops": 0}])
check("data_disks_of: a node's own list replaces common's, an empty one included",
      backends.data_disks_of(lab, "own") == [{"size": 200, "type": "fast", "iops": 4000},
                                             {"size": 50, "type": "", "iops": 0}]
      and backends.data_disks_of(lab, "none") == [])
check("data_disks_of: entries without a positive size are left out",
      backends.data_disks_of(lab, "bad") == [] and backends.data_disks_of({"nodes": {"n": {}}}, "n") == [])
check("data_disk_problems: a backend that creates none refuses the node",
      backends.data_disk_problems(lab, {}, list(lab["nodes"]))
      == ["node 'c': backend 'aws' does not create extra_disks"])
check("libvirt creates extra disks", backends.LibvirtBackend.DATA_DISKS and not backends.VMBackend.DATA_DISKS)

# ── KVM: an image file per disk ────────────────────────────────────────────────────────────────────────────────────
kvm = backends.LibvirtBackend.__new__(backends.LibvirtBackend)
kvm.vm_img_loc, kvm.remote_host, kvm.lab_setup_path, kvm.virt_srv = "/images", "kvm1", "/srv", "qemu:///system"
calls = []
with mock.patch.object(kvm, "_virt_install", side_effect=lambda *a, **k: calls.append(a) or mock.Mock(returncode=0)), \
        mock.patch.object(kvm, "_graphics", return_value="vnc"), mock.patch.object(backends, "ssh_run"), \
        mock.patch.object(backends, "log"):
    kvm.create_vm("vm1", "2", "4096", "40", "network=default", config_method="virt_customize",
                  data_disks=[{"size": 200, "type": "fast", "iops": 0}, {"size": 50, "type": "", "iops": 0}])
    kvm.create_vm("vm2", "2", "4096", "40", "network=default", config_method="virt_customize")
disks = [a for a in calls[0] if "-data" in str(a)]
check("KVM: one image file per extra disk, next to the VM's own, allocated in full",
      disks == ["size=200,path=/images/vm1-data1.qcow2,sparse=no,bus=virtio",
                "size=50,path=/images/vm1-data2.qcow2,sparse=no,bus=virtio"])
check("KVM: each follows its own --disk, after the system disk",
      all(calls[0][calls[0].index(d) - 1] == "--disk" for d in disks)
      and calls[0].index(disks[0]) > [i for i, a in enumerate(calls[0]) if "boot.order=1" in str(a)][0])
check("KVM: a node without extra disks gets none", not [a for a in calls[1] if "-data" in str(a)])

# ── the disk space check counts them ───────────────────────────────────────────────────────────────────────────────
definition = {"common": {"VM_DSK": 40}, "nodes": {"a": {"extra_disks": [{"size": 200}, {"size": 60}]}, "b": {}}}
seen = {}


def shortfall(spaces, vm_disks, keep):
    seen.update(vm_disks)
    return ""


with mock.patch.object(setup_lab.backends, "effective_backend_name", return_value="libvirt"), \
        mock.patch.object(setup_lab.lc, "image_source_hosts", return_value=["kvm1"]), \
        mock.patch.object(setup_lab.lc, "image_download_requests", return_value=[]), \
        mock.patch.object(setup_lab.lc, "kvm_host_space", return_value={}), \
        mock.patch.object(setup_lab.lc, "kvm_space_shortfall", side_effect=shortfall):
    setup_lab.phase_check_kvm_space(definition, {}, "/iso", "/images", False)
check("space check: a VM needs its system disk plus its extra disks", seen == {"a": 300, "b": 40})

if failures:
    print("{} extra_disks check(s) failed".format(len(failures)))
    sys.exit(1)
print("all extra_disks checks passed")
