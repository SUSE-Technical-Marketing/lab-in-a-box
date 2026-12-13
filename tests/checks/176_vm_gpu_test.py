#!/usr/bin/env python3
# Unit tests for VM_GPU: aws_catalog's GPU instance types, backends.gpus_of()/gpu_problems(), AWS's choice of a GPU
# instance type and what get_backend() hands a backend. Nothing here reaches a network. Run from 176_vm_gpu.sh, in
# its own container — see tests/run_tests.sh.
import sys
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import aws_catalog         # noqa: E402
import backends            # noqa: E402
from backend_patch import patch_backends  # noqa: E402
import cloud_prices        # noqa: E402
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
    names = {f["name"]: f for f in schema["sections"][section]["fields"]}
    check("the schema declares VM_GPU (a count) and VM_GPU_MODEL in '{}'".format(section),
          names["VM_GPU"]["type"] == "integer" and names["VM_GPU"]["min"] == 0
          and names["VM_GPU_MODEL"]["type"] == "string" and not names["VM_GPU"]["required"])

# ── the instance types that have GPUs ──────────────────────────────────────────────────────────────────────────────
sent = []


def fake_aws(*args, **kwargs):
    sent.append(args)
    return {"InstanceTypes": [
        {"InstanceType": "g4dn.xlarge", "GpuInfo": {"Gpus": [{"Name": "T4", "Manufacturer": "NVIDIA", "Count": 1}]}},
        {"InstanceType": "g5.12xlarge", "GpuInfo": {"Gpus": [{"Name": "A10G", "Manufacturer": "NVIDIA", "Count": 4}]}},
        {"InstanceType": "g4ad.xlarge", "GpuInfo": {"Gpus": [{"Name": "Radeon Pro V520", "Manufacturer": "AMD",
                                                              "Count": 1}]}},
        {"InstanceType": "m6a.large"},
        {"InstanceType": "odd.large", "GpuInfo": {"Gpus": []}},
    ]}


gpu_types = aws_catalog.region_gpu_types(fake_aws, "x86_64")
check("region_gpu_types: only the types with GPUs, as (count, maker and model)",
      gpu_types == {"g4dn.xlarge": (1, "NVIDIA T4"), "g5.12xlarge": (4, "NVIDIA A10G"),
                    "g4ad.xlarge": (1, "AMD Radeon Pro V520")})
check("region_gpu_types: asks for the architecture it was given",
      "Name=processor-info.supported-architecture,Values=x86_64" in sent[0])
check("with_gpus: at least the count asked, any kind without a model",
      aws_catalog.with_gpus(gpu_types, 1) == {"g4dn.xlarge", "g5.12xlarge", "g4ad.xlarge"}
      and aws_catalog.with_gpus(gpu_types, 2) == {"g5.12xlarge"})
check("with_gpus: the model is a part of maker and model, whatever the case",
      aws_catalog.with_gpus(gpu_types, 1, "nvidia") == {"g4dn.xlarge", "g5.12xlarge"}
      and aws_catalog.with_gpus(gpu_types, 1, "t4") == {"g4dn.xlarge"}
      and aws_catalog.with_gpus(gpu_types, 1, "h100") == set())

# ── what the lab asks for ──────────────────────────────────────────────────────────────────────────────────────────
lab = {"common": {"VM_GPU": 1, "VM_GPU_MODEL": "nvidia", "backend": "aws"},
       "nodes": {"a": {}, "none": {"VM_GPU": 0}, "two": {"VM_GPU": "2", "VM_GPU_MODEL": "L4"},
                 "h": {"backend": "hetzner"}, "t": {"backend": "hetzner", "cloud_instance_type": "gpu-type"},
                 "k": {"backend": "libvirt"}}}
check("gpus_of: the node's VM_GPU and VM_GPU_MODEL, else common's; a node can ask for none",
      backends.gpus_of(lab, "a") == (1, "nvidia") and backends.gpus_of(lab, "none") == (0, "")
      and backends.gpus_of(lab, "two") == (2, "L4") and backends.gpus_of({"nodes": {"n": {}}}, "n") == (0, ""))
errors, warnings = backends.gpu_problems(lab, {}, list(lab["nodes"]))
check("gpu_problems: a cloud that cannot choose a GPU type needs it named",
      errors == ["node 'h': backend 'hetzner' cannot choose a GPU instance type by itself — name one in "
                 "cloud_instance_type"])
check("gpu_problems: a backend that gives a VM no GPU warns and does not refuse",
      warnings == ["node 'k': VM_GPU is ignored on backend 'libvirt', which gives a VM no GPU"])
check("gpu_problems: nothing for a lab that asks for no GPU",
      backends.gpu_problems({"nodes": {"h": {"backend": "hetzner"}}}, {}, ["h"]) == ([], []))
check("only aws chooses a GPU instance type by itself",
      [n for n, c in backends.BACKENDS.items() if c.SIZES_GPUS] == ["aws"])

# ── AWS: the instance type ─────────────────────────────────────────────────────────────────────────────────────────
aws = backends.AWSBackend.__new__(backends.AWSBackend)
aws.region, aws.instance_types = "eu-central-1", None
specs = {"g4dn.xlarge": (4, 16.0), "g5.12xlarge": (48, 192.0), "g4ad.xlarge": (4, 16.0), "m6a.large": (2, 8.0)}
prices = {"g4dn.xlarge": 0.6, "g5.12xlarge": 7.0, "g4ad.xlarge": 0.4, "m6a.large": 0.1}
with mock.patch.object(aws, "_region_catalog", return_value=(specs, prices)), \
        mock.patch.object(aws, "_aws", side_effect=fake_aws):
    check("AWS: no GPU asked, the cheapest type whatever it has", aws._pick_instance_type(2, 4096, "n") == "m6a.large")
    aws.gpus = 1
    check("AWS: the cheapest type with a GPU", aws._pick_instance_type(2, 4096, "n") == "g4ad.xlarge")
    aws.gpu_model = "NVIDIA"
    check("AWS: the cheapest type with a GPU of that kind", aws._pick_instance_type(2, 4096, "n") == "g4dn.xlarge")
    aws.gpus = 2
    check("AWS: at least the count asked", aws._pick_instance_type(2, 4096, "n") == "g5.12xlarge")
    aws.gpus = 8
    message = dies(lambda: aws._pick_instance_type(2, 4096, "n"))
    check("AWS: nothing with that many GPUs asks for cloud_instance_type, never a type without them",
          "8 GPU(s) of 'NVIDIA'" in message and "cloud_instance_type" in message)
cloud_prices._CACHE.clear()
aws.gpus, aws.gpu_model = 1, ""
with mock.patch.object(aws, "_region_catalog", return_value=(specs, prices)), \
        mock.patch.object(aws, "_aws", side_effect=RuntimeError("denied")):
    check("AWS: instance types that cannot be read are an error, not a type without a GPU",
          "cloud_instance_type" in dies(lambda: aws._pick_instance_type(2, 4096, "n")))

# ── get_backend hands the GPUs to the backend ──────────────────────────────────────────────────────────────────────
made = backends.LibvirtBackend.__new__(backends.LibvirtBackend)
with mock.patch.object(backends.LibvirtBackend, "resolve", return_value=made), \
        mock.patch.object(backends._lc, "warn") as warned:
    backends.get_backend({"nodes": {"n": {"VM_GPU": 2, "VM_GPU_MODEL": "T4"}}}, {}, "n")
    check("get_backend: the backend carries the node's GPUs", (made.gpus, made.gpu_model) == (2, "T4"))
    check("get_backend: a KVM node asking for a GPU is created, with a warning",
          warned.call_count == 1 and "VM_GPU is ignored" in warned.call_args[0][0])
with mock.patch.object(backends.HetznerBackend, "resolve", return_value=mock.Mock()):
    message = dies(lambda: backends.get_backend({"nodes": {"n": {"VM_GPU": 1, "backend": "hetzner"}}}, {}, "n"))
    check("get_backend: a new node its cloud cannot size is refused", "cloud_instance_type" in message)

# ── a VM shared by every lab of the account is not the node's ──────────────────────────────────────────────────────
aws.arch, aws.gpus, aws.gpu_model = "arm64", 2, "T4"
with backends.as_shared_vm(aws) as shared:
    check("as_shared_vm: the node's architecture and GPUs are put aside",
          shared is aws and (aws.arch, aws.gpus, aws.gpu_model) == ("", 0, ""))
check("as_shared_vm: and are back afterwards", (aws.arch, aws.gpus, aws.gpu_model) == ("arm64", 2, "T4"))
try:
    with backends.as_shared_vm(aws):
        raise RuntimeError("creation failed")
except RuntimeError:
    pass
check("as_shared_vm: also when the block fails", (aws.arch, aws.gpus, aws.gpu_model) == ("arm64", 2, "T4"))
created = []
with mock.patch.object(backends, "_ensure_cloud_dns_vm",
                       side_effect=lambda backend, *a, **k: created.append((backend.arch, backend.gpus)) or "ip"):
    backends.ensure_cloud_dns_vm(aws, "aws", "key", "lab.example", "image", "/srv")
check("the cloud DNS VM is created without the GPUs of the node that needs it first", created == [("", 0)])

if failures:
    print("{} VM_GPU check(s) failed".format(len(failures)))
    sys.exit(1)
print("all VM_GPU checks passed")
