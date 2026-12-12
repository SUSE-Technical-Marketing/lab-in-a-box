#!/usr/bin/env python3
# Unit tests for extra_disks: the schema field, backends.data_disks_of()/data_disk_problems(), the virt-install
# arguments LibvirtBackend builds for them, the EBS volumes AWSBackend creates and prices, setup_lab's disk space
# check and the cost estimate. Nothing here reaches a hypervisor. Run
# from 177_extra_disks.sh, in its own container — see tests/run_tests.sh.
import sys
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "scripts"))

import backends            # noqa: E402
from backend_patch import patch_backends  # noqa: E402
import aws_catalog  # noqa: E402
import cloud_prices        # noqa: E402
import lab_cost            # noqa: E402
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
                 "c": {"backend": "scaleway"}, "w": {"backend": "aws"}}}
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
      == ["node 'c': backend 'scaleway' does not create extra_disks"])
check("libvirt and aws create extra disks, a backend that says nothing does not",
      backends.LibvirtBackend.DATA_DISKS and backends.AWSBackend.DATA_DISKS and not backends.VMBackend.DATA_DISKS)
check("a backend that creates no extra disks prices none", backends.VMBackend.data_disks_cost(object(), [{}], 2, 4096) == [])

# ── AWS: a volume per disk ─────────────────────────────────────────────────────────────────────────────────────────
aws = backends.AWSBackend.__new__(backends.AWSBackend)
aws.region, aws.disk_type, aws.disk_iops = "eu-central-1", "ssd", 0
asked = [{"size": 200, "type": "fast", "iops": 0}, {"size": 1000, "type": "standard", "iops": 4000},
         {"size": 50, "type": "", "iops": 0}]
check("AWS: the root volume, then one volume per extra disk, each removed with the instance",
      aws._block_device_mappings("/dev/sda1", 40, asked) == [
          {"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 40, "VolumeType": "gp3"}},
          {"DeviceName": "/dev/sdf", "Ebs": {"VolumeSize": 200, "VolumeType": "io2", "Iops": 3000,
                                             "DeleteOnTermination": True}},
          {"DeviceName": "/dev/sdg", "Ebs": {"VolumeSize": 1000, "VolumeType": "gp3", "Iops": 4000,
                                             "DeleteOnTermination": True}},
          {"DeviceName": "/dev/sdh", "Ebs": {"VolumeSize": 50, "VolumeType": "gp3", "DeleteOnTermination": True}}])
check("AWS: a node without extra disks has its root volume only",
      [m["DeviceName"] for m in aws._block_device_mappings("/dev/xvda", 40, None)] == ["/dev/xvda"])
with patch_backends("die", side_effect=SystemExit("died")) as died:
    try:
        aws.create_vm("vm", 2, 4096, 40, None, config_method="cloud-init", data_disks=[{"size": 1}] * 12)
    except SystemExit:
        pass
    check("AWS: more disks than one instance can be given are refused before anything is created",
          died.call_count == 1 and "at most 11" in died.call_args[0][0])
cloud_prices._CACHE.clear()
with mock.patch.object(aws_catalog, "ebs_gb_month_price", side_effect=lambda r, g, t: {"gp3": 0.08,
                                                                                               "io2": 0.125}[t]), \
        mock.patch.object(aws_catalog, "ebs_iops_month_prices", return_value={"EBS IOPS": 0.065}), \
        mock.patch.object(aws, "_aws", create=True):
    priced = aws.data_disks_cost(asked, 2, 4096)
check("AWS price: each extra disk as the volume it becomes, with its provisioned IOPS",
      [l["sku"] for l in priced] == ["EBS io2, 200 GiB", "EBS io2, 3000 provisioned IOPS", "EBS gp3, 1000 GiB",
                                     "EBS gp3, 1000 provisioned IOPS", "EBS gp3, 50 GiB"]
      and abs(priced[2]["amount"] - 0.08 * 1000 / cloud_prices.HOURS_PER_MONTH) < 1e-9
      and abs(priced[1]["amount"] - 3000 * 0.065 / cloud_prices.HOURS_PER_MONTH) < 1e-9)

# ── the cost estimate counts them ──────────────────────────────────────────────────────────────────────────────────
class Priced(backends.VMBackend):
    account = "acct"

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        return [cloud_prices.line(cloud_prices.COMPUTE, "type", 1.0, "USD")]

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type=""):
        return [cloud_prices.line(cloud_prices.DISK, "{} GiB".format(d["size"]), 0.5, "USD") for d in data_disks]


cost_lab = {"common": {"VM_CPU": 2, "VM_MEM": 4096, "VM_DSK": 40, "backend": "aws"},
            "nodes": {"a": {"extra_disks": [{"size": 200}, {"size": 60}]}, "b": {}}}
with mock.patch.object(lab_cost.backends, "get_backend", return_value=Priced.__new__(Priced)), \
        mock.patch.object(lab_cost, "_node_env", return_value={}), \
        mock.patch.object(lab_cost.backends, "cloud_dns_vm_name", return_value="dns"):
    found = lab_cost.estimate(cost_lab, {}, {})
by_node = {entry["name"]: [l["sku"] for l in entry["lines"]] for entry in found["nodes"]}
check("cost estimate: a node's lines are its VM's plus its extra disks'",
      by_node == {"a": ["type", "200 GiB", "60 GiB"], "b": ["type"]})
check("cost estimate: and its totals include them", found["totals"][0]["hour"] == 3.0)

# ── KVM: an image file per disk ────────────────────────────────────────────────────────────────────────────────────
kvm = backends.LibvirtBackend.__new__(backends.LibvirtBackend)
kvm.vm_img_loc, kvm.remote_host, kvm.lab_setup_path, kvm.virt_srv = "/images", "kvm1", "/srv", "qemu:///system"
calls = []
with mock.patch.object(kvm, "_virt_install", side_effect=lambda *a, **k: calls.append(a) or mock.Mock(returncode=0)), \
        mock.patch.object(kvm, "_graphics", return_value="vnc"), patch_backends("ssh_run"), \
        patch_backends("log"):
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

# ── Google Cloud: a persistent disk per extra disk ─────────────────────────────────────────────────────────────────
gcp = backends.GCPBackend.__new__(backends.GCPBackend)
check("GCP: one --create-disk per extra disk, deleted with the instance, balanced when it names no class",
      gcp._disk_args(40, [{"size": 200, "type": "fast", "iops": 0}, {"size": 50, "type": "", "iops": 0}])
      == ["--boot-disk-size", "40GB",
          "--create-disk", "size=200GB,type=pd-ssd,auto-delete=yes,device-name=data1",
          "--create-disk", "size=50GB,type=pd-balanced,auto-delete=yes,device-name=data2"])
with mock.patch.object(gcp, "_unit_price", return_value=(0.0001, "USD")):
    priced = gcp.data_disks_cost([{"size": 200, "type": "fast", "iops": 0}, {"size": 50, "type": "", "iops": 0}],
                                 2, 4096)
check("GCP price: each extra disk has its own line",
      [l["sku"] for l in priced] == ["ssd persistent disk, 200 GiB", "balanced persistent disk, 50 GiB"]
      and priced[0]["amount"] is None and abs(priced[1]["amount"] - 0.005) < 1e-9)
check("GCP creates extra disks", backends.GCPBackend.DATA_DISKS)

# ── Alibaba Cloud: a data disk per extra disk ──────────────────────────────────────────────────────────────────────
ali = backends.AlibabaBackend.__new__(backends.AlibabaBackend)
ali_disks = [{"size": 200, "type": "fast", "iops": 0}, {"size": 50, "type": "", "iops": 0}]
check("Alibaba: one DataDisk.N per extra disk, with a category only when it names a class",
      ali._data_disk_args(ali_disks) == ["--DataDisk.1.Size", "200", "--DataDisk.1.Category", "cloud_essd",
                                         "--DataDisk.2.Size", "50"] and ali._data_disk_args(None) == [])
answer = {"PriceInfo": {"Price": {"TradePrice": 1.0, "Currency": "USD", "DetailInfos": {"DetailInfo": [
    {"Resource": "instanceType", "TradePrice": 0.8}, {"Resource": "dataDisk", "TradePrice": 0.12}]}}}}
sent = []
with mock.patch.object(ali, "_aliyun", side_effect=lambda *a: sent.append(a) or answer, create=True):
    priced = ali.data_disks_cost(ali_disks, 2, 4096, cloud_instance_type="ecs.g7.large")
check("Alibaba price: the data disks' own line from DescribePrice, asked with the disks",
      [(l["sku"], l["amount"], l["currency"]) for l in priced] == [("2 data disk(s), 250 GiB", 0.12, "USD")]
      and "--DataDisk.2.Size" in sent[0] and sent[0][sent[0].index("--InstanceType") + 1] == "ecs.g7.large")
with mock.patch.object(ali, "_aliyun", return_value={"PriceInfo": {"Price": {"TradePrice": 1.0}}}, create=True):
    unknown = ali.data_disks_cost(ali_disks, 2, 4096, cloud_instance_type="ecs.g7.large")
check("Alibaba price: an answer that does not itemise them is unknown, never a guess",
      unknown[0]["amount"] is None and "itemise" in unknown[0]["note"]
      and ali.data_disks_cost([], 2, 4096) == [])
with patch_backends("die", side_effect=SystemExit("died")) as died:
    try:
        ali.create_vm("vm", 2, 4096, 40, None, config_method="cloud-init", data_disks=[{"size": 20}] * 17)
    except SystemExit:
        pass
    check("Alibaba: more disks than one instance takes are refused before anything is created",
          died.call_count == 1 and "at most 16" in died.call_args[0][0])

# ── UpCloud: a storage per extra disk ──────────────────────────────────────────────────────────────────────────────
up = backends.UpCloudBackend.__new__(backends.UpCloudBackend)
up.username, up.zone = "user", "fi-hel1"
up_disks = [{"size": 200, "type": "standard", "iops": 0}, {"size": 50, "type": "", "iops": 0},
            {"size": 30, "type": "ssd", "iops": 0}]
check("UpCloud: the system disk, then one empty storage per extra disk on its tier",
      up._storage_devices("vm", "img", 40, up_disks)[1:] == [
          {"action": "create", "title": "vm-data1", "size": 200, "tier": "hdd"},
          {"action": "create", "title": "vm-data2", "size": 50, "tier": "maxiops"},
          {"action": "create", "title": "vm-data3", "size": 30, "tier": "standard"}])
answers = {"/price": {"prices": {"zone": [{"name": "fi-hel1", "storage_maxiops": {"amount": 1, "price": 0.028},
                                           "storage_hdd": {"amount": 1, "price": 0.013}}]}},
           "/account": {"account": {"currency": "EUR"}}}
cloud_prices._CACHE.clear()
with mock.patch.object(up, "_api", side_effect=lambda method, path, body=None: answers[path], create=True):
    priced = up.data_disks_cost(up_disks, 2, 4096)
check("UpCloud price: each extra disk at its tier's price, a tier the price list lacks is unknown",
      [l["sku"] for l in priced] == ["hdd storage, 200 GiB", "maxiops storage, 50 GiB", "standard storage, 30 GiB"]
      and priced[0]["amount"] is not None and priced[1]["amount"] is not None
      and abs(priced[0]["amount"] / priced[1]["amount"] - (0.013 * 200) / (0.028 * 50)) < 1e-9
      and priced[0]["currency"] == "EUR" and priced[2]["amount"] is None)

# ── Hetzner Cloud: a Volume per extra disk ─────────────────────────────────────────────────────────────────────────
check("volumes are named after their VM, dots as dashes", backends.data_disk_name("n1.lab.example", 2) == "n1-lab-example-data2")
hz = backends.HetznerBackend.__new__(backends.HetznerBackend)
hz.token, hz.location, hz._user_data_by_vm = "token", "", {}
calls = []


def hetzner_api(method, path, body=None):
    calls.append((method, path, body))
    if (method, path) == ("POST", "/servers"):
        return {"server": {"id": 7, "public_net": {"ipv4": {"ip": "192.0.2.7"}}}}
    if method == "GET" and path.startswith("/volumes?name="):
        name = path.split("=", 1)[1]
        return {"volumes": [v for v in [{"id": 31, "name": "n1-lab-data1", "server": 7},
                                        {"id": 32, "name": "n1-lab-data2", "server": None}] if v["name"] == name]}
    if method == "GET" and path.startswith("/servers?name="):
        return {"servers": [{"id": 7, "name": "n1.lab"}]}
    return {}


with mock.patch.object(hz, "_api", side_effect=hetzner_api, create=True), \
        mock.patch.object(hz, "_pick_server_type", return_value="cx22"), patch_backends("log"):
    hz.create_vm("n1.lab", 2, 4096, 40, None, config_method="cloud-init", iso_image="img",
                 data_disks=[{"size": 200, "type": "fast", "iops": 0}, {"size": 50, "type": "", "iops": 0}])
check("Hetzner: after the server, one Volume per extra disk, created for that server and not mounted",
      [c for c in calls if c[1] == "/volumes"] == [
          ("POST", "/volumes", {"name": "n1-lab-data1", "size": 200, "server": 7, "automount": False}),
          ("POST", "/volumes", {"name": "n1-lab-data2", "size": 50, "server": 7, "automount": False})]
      and calls[0][1] == "/servers")
calls.clear()
with mock.patch.object(hz, "_api", side_effect=hetzner_api, create=True), patch_backends("log"):
    hz.delete_vm("n1.lab")
changes = [(m, p) for m, p, _b in calls if m != "GET"]
check("Hetzner: deleting the VM detaches its attached Volumes, deletes the server, then every Volume",
      changes == [("POST", "/volumes/31/actions/detach"), ("DELETE", "/servers/7"), ("DELETE", "/volumes/31"),
                  ("DELETE", "/volumes/32")])


def refusing(method, path, body=None):
    if method == "DELETE":
        raise RuntimeError("locked")
    return {}


with mock.patch.object(hz, "_api", side_effect=refusing, create=True), \
        mock.patch.object(backends.time, "sleep") as slept, mock.patch.object(backends._lc, "warn") as warned:
    hz._delete_volume({"id": 31, "name": "n1-lab-data1"})
check("Hetzner: a Volume that cannot be deleted is tried again, then reported as still billed",
      slept.call_count == hz.VOLUME_DELETE_TRIES and warned.call_count == 1
      and "n1-lab-data1" in warned.call_args[0][0] and "still billed" in warned.call_args[0][0])
cloud_prices._CACHE.clear()
pricing = {"pricing": {"currency": "EUR", "volume": {"price_per_gb_month": {"net": "0.0440", "gross": "0.0524"}}}}
with mock.patch.object(hz, "_api", return_value=pricing, create=True):
    priced = hz.data_disks_cost([{"size": 100, "type": "", "iops": 0}], 2, 4096)
check("Hetzner price: the net Volume price per GB and month, by the hour",
      priced[0]["sku"] == "Volume, 100 GB" and priced[0]["currency"] == "EUR"
      and abs(priced[0]["amount"] - 0.044 * 100 / cloud_prices.HOURS_PER_MONTH) < 1e-9)

# ── Exoscale: a Block Storage volume per extra disk ────────────────────────────────────────────────────────────────
exo = backends.ExoscaleBackend.__new__(backends.ExoscaleBackend)
exo._userdata_path_by_vm = {}
ran = []


def exo_cli(*args, **kwargs):
    ran.append(args)
    if args[:3] == ("compute", "block-storage", "list"):
        return [{"name": "n1-lab-data1"}, {"name": "n1-lab-data2"}, {"name": "n1-lab-database"},
                {"name": "n10-lab-data1"}]
    return None


with mock.patch.object(exo, "_exo", side_effect=exo_cli), patch_backends("log"), \
        mock.patch.object(exo, "_pick_instance_type", return_value="standard.medium"), \
        patch_backends("_poll_for_ip", return_value="192.0.2.9"), \
        mock.patch.object(exo, "get_ip", return_value="192.0.2.9"):
    exo.create_vm("n1.lab", 2, 4096, 40, None, config_method="cloud-init", iso_image="img",
                  data_disks=[{"size": 200, "type": "", "iops": 0}, {"size": 50, "type": "", "iops": 0}])
storage = [a for a in ran if a[1] == "block-storage"]
check("Exoscale: after the instance, each extra disk is created and attached to it",
      storage == [("compute", "block-storage", "create", "n1-lab-data1", "--size", "200"),
                  ("compute", "block-storage", "attach", "n1-lab-data1", "n1.lab"),
                  ("compute", "block-storage", "create", "n1-lab-data2", "--size", "50"),
                  ("compute", "block-storage", "attach", "n1-lab-data2", "n1.lab")]
      and ran[0][:3] == ("compute", "instance", "create"))
ran.clear()
with mock.patch.object(exo, "_exo", side_effect=exo_cli), patch_backends("log"), \
        mock.patch.object(exo, "vm_exists", return_value=True):
    exo.delete_vm("n1.lab")
check("Exoscale: deleting the VM deletes the instance, then its own volumes and no other",
      ran == [("compute", "instance", "delete", "n1.lab", "-f"), ("compute", "block-storage", "list"),
                  ("compute", "block-storage", "delete", "n1-lab-data1", "-f"),
                  ("compute", "block-storage", "delete", "n1-lab-data2", "-f")])
unknown = exo.data_disks_cost([{"size": 200, "type": "", "iops": 0}], 2, 4096)
check("Exoscale price: an extra disk is an unknown line, never left out",
      unknown[0]["amount"] is None and unknown[0]["sku"] == "Block Storage volume, 200 GiB")

# ── OVHcloud: a Block Storage volume per extra disk ────────────────────────────────────────────────────────────────
ovh = backends.OVHcloudBackend.__new__(backends.OVHcloudBackend)
ovh.service_name, ovh.region, ovh._user_data_by_vm = "proj", "GRA9", {}
sent = []
VOLUMES = [{"id": "v1", "name": "n1-lab-data1", "attachedTo": ["i7"]}, {"id": "v2", "name": "n1-lab-data2"},
           {"id": "v3", "name": "n10-lab-data1"}, {"id": "v4", "name": "n1-lab-database"}]


def ovh_api(method, path, body=None):
    sent.append((method, path, body))
    if method == "GET" and path == "/cloud/project/proj/instance":
        return [{"id": "i7", "name": "n1.lab"}]
    if method == "GET" and path == "/cloud/project/proj/volume?region=GRA9":
        return VOLUMES
    if method == "GET":
        return {"status": "available"}
    if (method, path) == ("POST", "/cloud/project/proj/volume"):
        return {"id": "new{}".format(body["name"][-1])}
    return None


with mock.patch.object(ovh, "_api", side_effect=ovh_api), patch_backends("log"), \
        mock.patch.object(ovh, "_pick_flavor", return_value="flavor"), \
        patch_backends("_poll_for_ip", return_value="192.0.2.8"):
    ovh.create_vm("n1.lab", 2, 4096, 40, None, config_method="cloud-init", iso_image="img",
                  data_disks=[{"size": 200, "type": "fast", "iops": 0}, {"size": 50, "type": "", "iops": 0}])
check("OVHcloud: after the instance, one volume per extra disk of its class's type, attached once available",
      [c for c in sent if c[0] == "POST" and "volume" in c[1]] == [
          ("POST", "/cloud/project/proj/volume",
           {"name": "n1-lab-data1", "region": "GRA9", "size": 200, "type": "high-speed-gen2"}),
          ("POST", "/cloud/project/proj/volume/new1/attach", {"instanceId": "i7"}),
          ("POST", "/cloud/project/proj/volume",
           {"name": "n1-lab-data2", "region": "GRA9", "size": 50, "type": "high-speed"}),
          ("POST", "/cloud/project/proj/volume/new2/attach", {"instanceId": "i7"})]
      and sent.index(("GET", "/cloud/project/proj/volume/new1", None))
      < sent.index(("POST", "/cloud/project/proj/volume/new1/attach", {"instanceId": "i7"})))
sent.clear()
with mock.patch.object(ovh, "_api", side_effect=ovh_api), patch_backends("log"):
    ovh.delete_vm("n1.lab")
check("OVHcloud: deleting the VM detaches its volumes, deletes the instance, then its own volumes and no other",
      [(m, p, b) for m, p, b in sent if m != "GET"] == [
          ("POST", "/cloud/project/proj/volume/v1/detach", {"instanceId": "i7"}),
          ("DELETE", "/cloud/project/proj/instance/i7", None),
          ("DELETE", "/cloud/project/proj/volume/v1", None), ("DELETE", "/cloud/project/proj/volume/v2", None)])
with mock.patch.object(ovh, "_api", return_value={"status": "detaching"}) as busy, \
        mock.patch.object(backends.time, "sleep") as slept, mock.patch.object(backends._lc, "warn") as warned:
    ovh._delete_volume({"id": "v1", "name": "n1-lab-data1"})
check("OVHcloud: a volume that does not become available is not deleted, and is reported as still billed",
      slept.call_count == ovh.VOLUME_WAIT_TRIES and all(c[0][0] == "GET" for c in busy.call_args_list)
      and warned.call_count == 1 and "still billed" in warned.call_args[0][0])
catalog = {"locale": {"currencyCode": "EUR"}, "addons": [
    {"planCode": "volume.classic.monthly.postpaid",
     "pricings": [{"price": 4200000, "capacities": ["consumption"], "intervalUnit": "month"}]},
    {"planCode": "volume.classic.consumption",
     "pricings": [{"price": 5900, "capacities": ["consumption"], "intervalUnit": "none"}]}]}
with mock.patch.object(ovh, "_order_catalog", return_value=catalog):
    priced = ovh.data_disks_cost([{"size": 100, "type": "standard", "iops": 0},
                                  {"size": 10, "type": "fast", "iops": 0}], 2, 4096)
check("OVHcloud price: each volume at the hourly price per GiB of its type's consumption plan",
      priced[0]["sku"] == "classic volume, 100 GiB" and priced[0]["currency"] == "EUR"
      and abs(priced[0]["amount"] - 100 * 5900 / 1e8) < 1e-12)
check("OVHcloud price: a type the catalog has no consumption plan of is unknown",
      priced[1]["sku"] == "high-speed-gen2 volume, 10 GiB" and priced[1]["amount"] is None and priced[1]["note"])

if failures:
    print("{} extra_disks check(s) failed".format(len(failures)))
    sys.exit(1)
print("all extra_disks checks passed")
