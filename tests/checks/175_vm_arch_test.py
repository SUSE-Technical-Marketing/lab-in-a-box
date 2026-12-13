#!/usr/bin/env python3
# Unit tests for VM_ARCH: backends.arch_of()/arch_problems(), the architecture get_backend() gives a backend, the
# image each backend resolves for it, AWS's choice of instance type and the KVM host check. Nothing here reaches a
# network or a hypervisor. Run from 175_vm_arch.sh, in its own container — see tests/run_tests.sh.
import json
import sys
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import backends            # noqa: E402
from backend_patch import patch_backends  # noqa: E402
import cloud_images  # noqa: E402
import lab_creation as lc  # noqa: E402
import lab_schema_base     # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def dies(call):
    """The message `call` dies with, "" when it returns."""
    with patch_backends("die", side_effect=SystemExit("died")) as died:
        try:
            call()
        except SystemExit:
            return died.call_args[0][0]
    return ""


# ── the schema ─────────────────────────────────────────────────────────────────────────────────────────────────────
schema = lab_schema_base.base_lab_schema()
for section in ("common", "nodes"):
    field = [f for f in schema["sections"][section]["fields"] if f["name"] == "VM_ARCH"]
    check("the schema declares VM_ARCH in '{}' as x86_64 or arm64, without a default".format(section),
          len(field) == 1 and field[0]["enum"] == ["x86_64", "arm64"] and "default" not in field[0]
          and not field[0]["required"])

# ── what the lab asks for ──────────────────────────────────────────────────────────────────────────────────────────
lab = {"common": {"VM_ARCH": "arm64", "backend": "aws"},
       "nodes": {"a": {}, "x": {"VM_ARCH": "x86_64"}, "h": {"backend": "hetzner"},
                 "t": {"backend": "hetzner", "cloud_instance_type": "cax21"}, "k": {"backend": "libvirt"}}}
check("arch_of: the node's VM_ARCH, else common's, else none",
      [backends.arch_of(lab, n) for n in "ax"] == ["arm64", "x86_64"]
      and backends.arch_of({"nodes": {"n": {}}}, "n") == "")
check("arch_problems: a cloud that cannot size that architecture needs the type named",
      backends.arch_problems(lab, {}, list(lab["nodes"]))
      == ["node 'h': backend 'hetzner' cannot choose an arm64 instance type by itself — name one in "
          "cloud_instance_type"])
check("arch_problems: none for a lab that names no architecture",
      backends.arch_problems({"nodes": {"h": {"backend": "hetzner"}}}, {}, ["h"]) == [])
check("only aws sizes arm64 by itself",
      [n for n, c in backends.BACKENDS.items() if "arm64" in c.SIZED_ARCHITECTURES] == ["aws"])

# ── a cloud image of that architecture ─────────────────────────────────────────────────────────────────────────────
gcp = backends.GCPBackend.__new__(backends.GCPBackend)
check("resolve_image_name: x86_64 when the lab names no architecture",
      gcp.resolve_image_name("debian13") == "projects/debian-cloud/global/images/family/debian-13")
gcp.arch = "arm64"
check("resolve_image_name: the catalogue's image of the lab's architecture",
      gcp.resolve_image_name("debian13") == "projects/debian-cloud/global/images/family/debian-13-arm64")

# ── AWS: the instance type ─────────────────────────────────────────────────────────────────────────────────────────
aws = backends.AWSBackend.__new__(backends.AWSBackend)
aws.region, aws.instance_types = "eu-central-1", None
asked = []


def catalog(arch):
    asked.append(arch)
    return ({"t4g.medium": (2, 4.0)}, {"t4g.medium": 0.03}) if arch == "arm64" else ({"t3.medium": (2, 4.0)},
                                                                                     {"t3.medium": 0.04})


with mock.patch.object(aws, "_region_catalog", side_effect=catalog):
    check("AWS: x86_64 is chosen when the lab names no architecture",
          aws._pick_instance_type(2, 4096, "n") == "t3.medium" and asked == ["x86_64"])
    aws.arch = "arm64"
    check("AWS: the cheapest type of the lab's architecture", aws._pick_instance_type(2, 4096, "n") == "t4g.medium")
    aws.instance_types = [("t3.large", 2, 8.0)]
    check("AWS: a configured x86_64 sizing table does not answer for arm64",
          aws._pick_instance_type(2, 4096, "n") == "t4g.medium")
with mock.patch.object(aws, "_region_catalog", return_value=({}, {})):
    message = dies(lambda: aws._pick_instance_type(2, 4096, "n"))
    check("AWS: arm64 without live prices asks for cloud_instance_type, never an x86_64 table entry",
          "arm64" in message and "cloud_instance_type" in message)
with mock.patch.object(aws, "_ensure_internet_gateway"), mock.patch.object(aws, "_ensure_security_group_access"), \
        mock.patch.object(aws, "_require_cloud_init"), mock.patch.object(aws, "_find_instance", return_value=None):
    message = dies(lambda: aws.create_vm("n", 2, 4096, 40, "", config_method="cloud-init",
                                         cloud_instance_type="m6a.large", iso_image="ami-1"))
check("AWS: a cloud_instance_type of another architecture than VM_ARCH is refused",
      "VM_ARCH is 'arm64'" in message and "m6a.large" in message and "x86_64" in message)
with mock.patch.object(cloud_images, "aws_product_image", return_value="ami-arm") as product:
    aws.resolve_image_name("ubuntu24.04", instance_type="")
    check("AWS: the image is the one of the lab's architecture", product.call_args[0][1] == "arm64")

# ── KVM: the host's own architecture ───────────────────────────────────────────────────────────────────────────────
kvm = backends.LibvirtBackend.__new__(backends.LibvirtBackend)
kvm.remote_host = "kvm1"
with patch_backends("ssh_run") as ssh:
    kvm._require_host_arch("n")
    check("KVM: the host is not asked when the lab names no architecture", not ssh.called)
kvm.arch = "arm64"
with patch_backends("ssh_run", return_value=mock.Mock(stdout="aarch64\n")):
    check("KVM: an arm64 host (aarch64) takes an arm64 node", dies(lambda: kvm._require_host_arch("n")) == "")
with patch_backends("ssh_run", return_value=mock.Mock(stdout="x86_64\n")):
    message = dies(lambda: kvm._require_host_arch("n"))
    check("KVM: a host of another architecture refuses the node, naming both",
          "VM_ARCH is 'arm64'" in message and "kvm1 is x86_64" in message)
check("KVM: a product's file for the architecture asked",
      lc.kvm_image_file("debian13", "arm64") == ("debian-13-genericcloud-arm64.qcow2", False)
      and lc.kvm_image_file("debian13") == ("debian-13-genericcloud-amd64.qcow2", False))
definition = {"common": {"SOURCE_IMAGE": "debian13"}, "nodes": {"a": {"VM_ARCH": "arm64"}, "b": {}}}
backends.apply_image_catalogue(definition, {})
check("KVM: a downloadable product becomes the URL of that architecture's image",
      definition["nodes"]["a"]["SOURCE_IMAGE"].endswith("debian-13-genericcloud-arm64.qcow2")
      and definition["nodes"]["b"]["SOURCE_IMAGE"].endswith("debian-13-genericcloud-amd64.qcow2"))

# ── get_backend hands the architecture to the backend ──────────────────────────────────────────────────────────────
made = backends.LibvirtBackend.__new__(backends.LibvirtBackend)
with mock.patch.object(backends.LibvirtBackend, "resolve", return_value=made):
    backends.get_backend({"nodes": {"n": {"VM_ARCH": "arm64"}}}, {}, "n")
    check("get_backend: the backend carries the node's VM_ARCH", made.arch == "arm64")
    backends.get_backend({"nodes": {"n": {}}}, {}, "n")
    check("get_backend: and none when the lab names none", made.arch == "")
with mock.patch.object(backends.HetznerBackend, "resolve", return_value=mock.Mock()):
    message = dies(lambda: backends.get_backend({"nodes": {"n": {"VM_ARCH": "arm64", "backend": "hetzner"}}}, {}, "n"))
    check("get_backend: a new node its cloud cannot size is refused", "cloud_instance_type" in message)
    check("get_backend: an existing node is never refused for it",
          dies(lambda: backends.get_backend({"nodes": {"n": {"VM_ARCH": "arm64", "backend": "hetzner"}}}, {}, "n",
                                            for_existing=True)) == "")

if failures:
    print("{} VM_ARCH check(s) failed".format(len(failures)))
    sys.exit(1)
print("all VM_ARCH checks passed")
