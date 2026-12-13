#!/usr/bin/env python3
# Unit tests for VM_DSK_TYPE and VM_DSK_IOPS: the schema fields, backends.system_disk_of()/disk_class_warnings(),
# the EBS volume AWSBackend creates and prices for each class, and what get_backend() hands a backend. Nothing here
# reaches a network. Run from 178_disk_classes.sh, in its own container — see tests/run_tests.sh.
import json
import sys
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import backends            # noqa: E402
import aws_catalog  # noqa: E402
import cloud_prices        # noqa: E402
import lab_schema_base     # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# ── the schema ─────────────────────────────────────────────────────────────────────────────────────────────────────
schema = lab_schema_base.base_lab_schema()
for section in ("common", "nodes"):
    names = {f["name"]: f for f in schema["sections"][section]["fields"]}
    check("the schema declares VM_DSK_TYPE (one of three classes) and VM_DSK_IOPS in '{}'".format(section),
          names["VM_DSK_TYPE"]["enum"] == ["standard", "ssd", "fast"] and not names["VM_DSK_TYPE"]["required"]
          and names["VM_DSK_IOPS"]["type"] == "integer")

# ── what the lab asks for ──────────────────────────────────────────────────────────────────────────────────────────
lab = {"common": {"VM_DSK_TYPE": "ssd", "backend": "aws"},
       "nodes": {"a": {}, "f": {"VM_DSK_TYPE": "fast", "VM_DSK_IOPS": "5000"}, "h": {"backend": "hetzner"},
                 "k": {"backend": "libvirt"}}}
check("system_disk_of: the node's class and IOPS, else common's",
      backends.system_disk_of(lab, "a") == ("ssd", 0) and backends.system_disk_of(lab, "f") == ("fast", 5000))
check("system_disk_of: IOPS without a class are not read",
      backends.system_disk_of({"nodes": {"n": {"VM_DSK_IOPS": 9000}}}, "n") == ("", 0))
check("disk_class_warnings: a cloud whose system disk comes with the instance type warns, a hypervisor does not",
      backends.disk_class_warnings(lab, {}, list(lab["nodes"]))
      == ["node 'h': VM_DSK_TYPE is ignored on backend 'hetzner', whose system disk comes with the instance type"])
check("disk_class_warnings: nothing for a lab that names no class",
      backends.disk_class_warnings({"nodes": {"h": {"backend": "hetzner"}}}, {}, ["h"]) == [])
check("every class a backend maps is one the schema offers",
      all(set(c.SYSTEM_DISK_CLASSES) <= set(lab_schema_base.DISK_TYPES) for c in backends.BACKENDS.values()))

# ── AWS: the volume ────────────────────────────────────────────────────────────────────────────────────────────────
aws = backends.AWSBackend.__new__(backends.AWSBackend)
aws.region = "eu-central-1"
check("AWS: no class, only the size, so the volume stays what the AMI makes it",
      aws._ebs(40) == {"VolumeSize": 40} and aws._ebs("40", "", 9000) == {"VolumeSize": 40})
check("AWS: standard and ssd are gp3, with the IOPS the lab gives",
      aws._ebs(40, "standard") == {"VolumeSize": 40, "VolumeType": "gp3"}
      and aws._ebs(40, "ssd", 6000) == {"VolumeSize": 40, "VolumeType": "gp3", "Iops": 6000})
check("AWS: fast is io2, with 3000 IOPS when the lab gives none",
      aws._ebs(40, "fast") == {"VolumeSize": 40, "VolumeType": "io2", "Iops": 3000}
      and aws._ebs(40, "fast", 10000)["Iops"] == 10000)

# ── AWS: its price ─────────────────────────────────────────────────────────────────────────────────────────────────
asked = []


def gb_month(run_aws, region, volume_type):
    asked.append(volume_type)
    return {"gp3": 0.08, "io2": 0.125}[volume_type]


def iops_month(run_aws, region, volume_type):
    return {"gp3": {"EBS IOPS": 0.005}, "io2": {"EBS IOPS": 0.065, "EBS IOPS Tier 2": 0.0455}}[volume_type]


def price_list(*products):
    """A `pricing get-products` answer with one product per (group, usagetype, USD price)."""
    return {"PriceList": [json.dumps({
        "product": {"attributes": {"group": group, "usagetype": usagetype}},
        "terms": {"OnDemand": {"t": {"priceDimensions": {"d": {"unit": "IOPS-Mo", "pricePerUnit": {"USD": usd}}}}}},
    }) for group, usagetype, usd in products]}


sent = []
rates = aws_catalog.ebs_iops_month_prices(
    lambda *args, **kwargs: sent.append(args) or price_list(
        ("EBS IOPS", "EBS:VolumeP-IOPS.io2", "0.0720"), ("EBS IOPS", "EBS:VolumeP-IOPS.MULTI_AZ_1.io2", "0.1440"),
        ("EBS IOPS Tier 2", "EBS:VolumeP-IOPS.io2.tier2", "0.0504"),
        ("EBS IOPS Tier 3", "EBS:VolumeP-IOPS.io2.tier3", "0.0353")), "eu-west-3", "io2")
check("AWS IOPS prices: asked by region, volume type and the IOPS group description; the lowest price of each tier",
      rates == {"EBS IOPS": 0.072, "EBS IOPS Tier 2": 0.0504, "EBS IOPS Tier 3": 0.0353}
      and "Type=TERM_MATCH,Field=groupDescription,Value=IOPS" in sent[0]
      and "Type=TERM_MATCH,Field=volumeApiName,Value=io2" in sent[0]
      and "Type=TERM_MATCH,Field=regionCode,Value=eu-west-3" in sent[0])
check("AWS IOPS cost: the first 32000 IOPS of a volume at the first rate, the next 32000 at the second, the rest at "
      "the third",
      abs(aws_catalog.ebs_iops_month_cost(rates, 3000) - 3000 * 0.072) < 1e-9
      and abs(aws_catalog.ebs_iops_month_cost(rates, 70000)
              - (32000 * 0.072 + 32000 * 0.0504 + 6000 * 0.0353)) < 1e-9)
try:
    aws_catalog.ebs_iops_month_cost({"EBS IOPS": 0.072}, 40000)
    check("AWS IOPS cost: a tier without a price is not guessed", False)
except LookupError:
    check("AWS IOPS cost: a tier without a price is not guessed", True)

cloud_prices._CACHE.clear()
with mock.patch.object(aws_catalog, "ebs_gb_month_price", side_effect=gb_month), \
        mock.patch.object(aws_catalog, "ebs_iops_month_prices", side_effect=iops_month), \
        mock.patch.object(aws, "_aws", create=True):
    plain = aws._ebs_cost_lines(100)
    fast = aws._ebs_cost_lines(100, "fast")
    ssd_more = aws._ebs_cost_lines(100, "ssd", 5000)
    ssd = aws._ebs_cost_lines(100, "ssd", 3000)
check("AWS price: no class is priced as gp3 storage, one line",
      len(plain) == 1 and plain[0]["sku"] == "EBS gp3, 100 GiB"
      and abs(plain[0]["amount"] - 0.08 * 100 / cloud_prices.HOURS_PER_MONTH) < 1e-9)
check("AWS price: fast is io2 storage plus its provisioned IOPS at their own rate",
      [l["sku"] for l in fast] == ["EBS io2, 100 GiB", "EBS io2, 3000 provisioned IOPS"]
      and abs(fast[0]["amount"] - 0.125 * 100 / cloud_prices.HOURS_PER_MONTH) < 1e-9
      and abs(fast[1]["amount"] - 3000 * 0.065 / cloud_prices.HOURS_PER_MONTH) < 1e-9
      and fast[1]["currency"] == "USD")
check("AWS price: gp3 bills only the IOPS above the 3000 its storage includes",
      [l["sku"] for l in ssd_more] == ["EBS gp3, 100 GiB", "EBS gp3, 2000 provisioned IOPS"] and len(ssd) == 1
      and abs(ssd_more[1]["amount"] - 2000 * 0.005 / cloud_prices.HOURS_PER_MONTH) < 1e-9)
aws.disk_type, aws.disk_iops = "fast", 4000
with mock.patch.object(aws_catalog, "ebs_gb_month_price", side_effect=gb_month), \
        mock.patch.object(aws_catalog, "ebs_iops_month_prices", side_effect=iops_month), \
        mock.patch.object(aws, "_aws", create=True), \
        mock.patch.object(aws, "_region_catalog", return_value=({}, {"m6a.large": 0.1})), \
        mock.patch.object(aws_catalog, "public_ipv4_hour_price", return_value=0.005):
    lines = aws.hourly_cost(2, 4096, 50, cloud_instance_type="m6a.large")
    check("AWS price: a node's estimate carries its system disk's class",
          [l["sku"] for l in lines] == ["m6a.large", "EBS io2, 50 GiB", "EBS io2, 4000 provisioned IOPS",
                                        "public IPv4"])
    with backends.as_shared_vm(aws):
        shared = aws.hourly_cost(2, 4096, 50, cloud_instance_type="m6a.large")
    check("AWS price: a VM shared by the account does not",
          [l["sku"] for l in shared] == ["m6a.large", "EBS gp3, 50 GiB", "public IPv4"])

# ── get_backend hands the class to the backend ─────────────────────────────────────────────────────────────────────
made = backends.HetznerBackend.__new__(backends.HetznerBackend)
with mock.patch.object(backends.HetznerBackend, "resolve", return_value=made), \
        mock.patch.object(backends._lc, "warn") as warned:
    backends.get_backend({"nodes": {"n": {"VM_DSK_TYPE": "fast", "VM_DSK_IOPS": 7000, "backend": "hetzner"}}}, {}, "n")
    check("get_backend: the backend carries the node's class and IOPS", (made.disk_type, made.disk_iops) == ("fast", 7000))
    check("get_backend: a backend that cannot choose its system disk creates the node, with a warning",
          warned.call_count == 1 and "VM_DSK_TYPE is ignored" in warned.call_args[0][0])

# ── Google Cloud ───────────────────────────────────────────────────────────────────────────────────────────────────
gcp = backends.GCPBackend.__new__(backends.GCPBackend)
check("GCP: no class, only the boot disk's size", gcp._disk_args(40, None) == ["--boot-disk-size", "40GB"])
for asked, made in (("standard", "pd-standard"), ("ssd", "pd-balanced"), ("fast", "pd-ssd")):
    gcp.disk_type = asked
    check("GCP: {} is a {} boot disk".format(asked, made),
          gcp._disk_args(40, None) == ["--boot-disk-size", "40GB", "--boot-disk-type", made])
with mock.patch.object(gcp, "_unit_price", return_value=(0.0001, "USD")):
    balanced = gcp._disk_cost_line(100, "pd-balanced")
    other = gcp._disk_cost_line(100, "pd-ssd")
check("GCP price: a balanced disk has its price, another type is unknown and says why",
      balanced["sku"] == "balanced persistent disk, 100 GiB" and abs(balanced["amount"] - 0.01) < 1e-9
      and other["sku"] == "ssd persistent disk, 100 GiB" and other["amount"] is None and "pd-ssd" in other["note"])

# ── Alibaba Cloud ──────────────────────────────────────────────────────────────────────────────────────────────────
ali = backends.AlibabaBackend.__new__(backends.AlibabaBackend)
check("Alibaba: no class, only the system disk's size", ali._system_disk_args(40) == ["--SystemDisk.Size", "40"])
for asked, made in (("standard", "cloud_efficiency"), ("ssd", "cloud_ssd"), ("fast", "cloud_essd")):
    ali.disk_type = asked
    check("Alibaba: {} is a {} system disk".format(asked, made),
          ali._system_disk_args(40) == ["--SystemDisk.Size", "40", "--SystemDisk.Category", made])
sent = []
with mock.patch.object(ali, "_aliyun", side_effect=lambda *a: sent.append(a) or {}, create=True):
    ali.hourly_cost(2, 4096, 40, cloud_instance_type="ecs.g7.large")
check("Alibaba price: the system disk is priced as the class the lab asks for",
      sent[0][sent[0].index("--SystemDisk.Category") + 1] == "cloud_essd")

# ── UpCloud ────────────────────────────────────────────────────────────────────────────────────────────────────────
up = backends.UpCloudBackend.__new__(backends.UpCloudBackend)
check("UpCloud: no class keeps the MaxIOPS tier",
      up._storage_devices("vm", "img", 40, None) == [{"action": "clone", "storage": "img", "title": "vm-disk0",
                                                     "size": 40, "tier": "maxiops"}])
for asked, made in (("standard", "hdd"), ("ssd", "standard"), ("fast", "maxiops")):
    up.disk_type = asked
    check("UpCloud: {} is the {} tier".format(asked, made), up._storage_devices("vm", "img", 40, None)[0]["tier"] == made)

if failures:
    print("{} disk class check(s) failed".format(len(failures)))
    sys.exit(1)
print("all disk class checks passed")
