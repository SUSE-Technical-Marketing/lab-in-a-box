#!/usr/bin/env python3
# Part of lab-in-a-box — the Alibaba Cloud VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_alibaba.py — AlibabaBackend, the VMBackend of Alibaba Cloud (backend "alibaba" in a lab definition).
"""


import base64
import json
import subprocess
import time
from pathlib import Path

import cloud_prices
from lab_creation import _RED, _YELLOW, _RESET, log, die
import lab_creation as _lc
from backend_base import (
    _parse_sku_table, _poll_for_ip, _cloud_no_mac, _cloud_reachable_for_keep, _cloud_no_ip, parse_open_ports,
    VMBackend,
)


class AlibabaBackend(VMBackend):
    """
    Talks to Alibaba Cloud ECS by running the `aliyun` CLI (`aliyun ecs ...`). This follows the convention
    AWSBackend and GCPBackend use. Alibaba Cloud request signing is a proprietary scheme, so the CLI handles it.

    Auth: ALIBABA_ACCESS_KEY_ID and ALIBABA_ACCESS_KEY_SECRET are required. They are passed as --access-key-id
    and --access-key-secret flags on each call. ALIBABA_REGION is required.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method: only "cloud-init", passed as `--UserData`. Alibaba Cloud requires that value to be
        Base64-encoded, and this backend encodes it. The cloud-init file on disk stays plain text.
      - SOURCE_IMAGE: must be an Alibaba Cloud ImageId the operator can access. The backend does not build or
        import images.
      - Networking is required. Alibaba Cloud VPC instances need an explicit security group and VSwitch.
        ALIBABA_SECURITY_GROUP_ID and ALIBABA_VSWITCH_ID are both mandatory.
      - vm_cpu and vm_mem: Alibaba Cloud sells fixed (cpu, memory) InstanceType SKUs. The backend picks the
        smallest sufficient one from INSTANCE_TYPES.
      - vm_dsk_gb maps directly to `--SystemDisk.Size`, as in AWS and GCP.
      - InstanceName is a native field, so a VM is found with `DescribeInstances --InstanceName <vm_name>`.
      - MAC addresses: ECS does not allow a custom MAC. The backend has no MAC concept, as on every cloud
        backend.
    """

    NAME = "alibaba"
    CLOUD = True

    PLACE_SETTING = "ALIBABA_REGION"

    # Smallest-to-largest by (cores, memory_gb) — enough of Alibaba's own current general-purpose
    # lineup to cover this project's typical lab-sized nodes; extend as needed. Used only when
    # ALIBABA_INSTANCE_TYPES isn't set — see resolve() and README's Compute backends table for
    # the override and the real URL to Alibaba's own current ECS instance-family catalog.
    INSTANCE_TYPES = [
        ("ecs.g6.large", 2, 8), ("ecs.g6.xlarge", 4, 16), ("ecs.g6.2xlarge", 8, 32),
    ]

    def __init__(self, access_key_id, access_key_secret, region, security_group_id, vswitch_id,
                 instance_types=None, vm_img_loc=None, lab_setup_path=None):
        self.access_key_id = access_key_id
        self.access_key_secret = access_key_secret
        self.region = region
        self.security_group_id = security_group_id
        self.vswitch_id = vswitch_id
        self.instance_types = instance_types  # ALIBABA_INSTANCE_TYPES override, or None -> INSTANCE_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        access_key_id = config.get("ALIBABA_ACCESS_KEY_ID")
        access_key_secret = config.get("ALIBABA_ACCESS_KEY_SECRET")
        region = config.get("ALIBABA_REGION")
        security_group_id = config.get("ALIBABA_SECURITY_GROUP_ID")
        vswitch_id = config.get("ALIBABA_VSWITCH_ID")
        missing = [k for k, v in (
            ("ALIBABA_ACCESS_KEY_ID", access_key_id), ("ALIBABA_ACCESS_KEY_SECRET", access_key_secret),
            ("ALIBABA_REGION", region), ("ALIBABA_SECURITY_GROUP_ID", security_group_id),
            ("ALIBABA_VSWITCH_ID", vswitch_id),
        ) if not v]
        if missing:
            die("backend 'alibaba' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        # ALIBABA_INSTANCE_TYPES: optional full override of the built-in INSTANCE_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "ecs.g6.large:2:8". See _parse_sku_table() for the exact
        # format and the README for Alibaba's current ECS instance-family catalog.
        instance_types = _parse_sku_table(config.get("ALIBABA_INSTANCE_TYPES"), "ALIBABA_INSTANCE_TYPES")
        return cls(access_key_id, access_key_secret, region, security_group_id, vswitch_id,
                   instance_types=instance_types, vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _aliyun(self, *args, product="ecs", **kwargs):
        """One `aliyun` CLI invocation, region/auth applied uniformly. Returns the parsed JSON
        stdout (or None for no output), raises RuntimeError with the real CLI stderr on a non-zero
        exit — same contract as the other cloud backends' own request helpers.

        `product` is the Alibaba Cloud product the action belongs to. Instances are "ecs"; an EIP is
        "vpc" (ensure_stable_address())."""
        cmd = ["aliyun", product] + list(args) + [
            "--region", self.region,
            "--access-key-id", self.access_key_id,
            "--access-key-secret", self.access_key_secret,
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("aliyun {} {} failed: {}".format(
                product, " ".join(args), result.stderr.strip()))
        return json.loads(result.stdout) if result.stdout.strip() else None

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("AlibabaBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: ECS CreateImage makes a custom image from an instance."""
        return True

    def image_import_supported(self) -> bool:
        """VMBackend.image_import_supported() override: ECS ImportImage reads a disk out of OSS."""
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this account's own custom image of that name, once usable."""
        found = self._aliyun("DescribeImages", "--ImageName", name, "--ImageOwnerAlias", "self",
                             "--Status", "Available")
        listed = ((found or {}).get("Images") or {}).get("Image") or []
        return str(listed[0].get("ImageId") or "") if listed else ""

    def _wait_for_image(self, name: str) -> str:
        """Wait until the custom image called `name` is Available, and return its id."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self.find_image(name)
            if found:
                return found
            if time.time() > deadline:
                die("Alibaba image '{}' was still not Available after {} s".format(name, self.IMAGE_WAIT))
            log("  - {} is still being created, waiting".format(name))
            time.sleep(self.IMAGE_INTERVAL)

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """VMBackend.image_from_vm() override: a custom image of this instance's disks."""
        instance = self._find_instance(vm_name)
        if not instance:
            die("no Alibaba instance for VM '{}' to make an image from".format(vm_name))
        created = self._aliyun("CreateImage", "--InstanceId", instance["InstanceId"], "--ImageName", name,
                               "--Description", "Built by lab-in-a-box from {}".format(vm_name))
        if not str((created or {}).get("ImageId") or ""):
            die("ECS CreateImage returned no image id for '{}'".format(vm_name))
        return self._wait_for_image(name)

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: import a raw disk already in OSS. `source` is its OSS location,
        "oss://<bucket>/<object>".
        """
        if not str(source).startswith("oss://"):
            die("Alibaba imports a disk from OSS: expected an oss://<bucket>/<object> source, got "
                "'{}'".format(source))
        bucket, _, obj = str(source)[len("oss://"):].partition("/")
        if not bucket or not obj:
            die("'{}' names no bucket and object".format(source))
        self._aliyun("ImportImage", "--ImageName", name,
                     "--DiskDeviceMapping.1.OSSBucket", bucket,
                     "--DiskDeviceMapping.1.OSSObject", obj,
                     "--DiskDeviceMapping.1.Format", "RAW")
        return self._wait_for_image(name)

    def _find_instance(self, vm_name):
        result = self._aliyun("DescribeInstances", "--InstanceName", vm_name)
        instances = ((result or {}).get("Instances") or {}).get("Instance", [])
        return instances[0] if instances else None

    def _pick_instance_type(self, vm_cpu, vm_mem_mb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.instance_types or self.INSTANCE_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("AlibabaBackend has no known InstanceType big enough for VM '{}' ({} vCPU / {} MiB) — "
            "extend AlibabaBackend.INSTANCE_TYPES or set ALIBABA_INSTANCE_TYPES in "
            "/etc/lab_creation.cfg".format(vm_name, vm_cpu, vm_mem_mb))

    # The disk category of each class of storage a lab asks for, and how many data disks one instance takes.
    SYSTEM_DISK_CLASSES = {"standard": "cloud_efficiency", "ssd": "cloud_ssd", "fast": "cloud_essd"}
    DATA_DISKS = True
    MAX_DATA_DISKS = 16

    def _system_disk_args(self, vm_dsk_gb) -> list:
        """The RunInstances and DescribePrice parameters of the system disk: its size, and its category when the lab
        asks for a class of storage."""
        args = ["--SystemDisk.Size", str(int(vm_dsk_gb))]
        if self.disk_type in self.SYSTEM_DISK_CLASSES:
            args += ["--SystemDisk.Category", self.SYSTEM_DISK_CLASSES[self.disk_type]]
        return args

    def _data_disk_args(self, data_disks) -> list:
        """The RunInstances and DescribePrice parameters of `data_disks` (see data_disks_of()): one DataDisk.N per
        entry, with its size and, when it names a class, its category. Alibaba Cloud releases them with the
        instance."""
        args = []
        for number, disk in enumerate(data_disks or [], 1):
            args += ["--DataDisk.{}.Size".format(number), str(disk["size"])]
            if disk["type"] in self.SYSTEM_DISK_CLASSES:
                args += ["--DataDisk.{}.Category".format(number), self.SYSTEM_DISK_CLASSES[disk["type"]]]
        return args

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: one line for all the disks together, the price DescribePrice
        itemises for the data disks of the instance type."""
        if not data_disks:
            return []

        def disks():
            instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem_mb, "cost estimate")
            return cloud_prices.alibaba_data_disks(self._aliyun(
                "DescribePrice", "--ResourceType", "instance", "--InstanceType", instance_type,
                *self._data_disk_args(data_disks), "--PriceUnit", "Hour"))

        return [cloud_prices.priced(cloud_prices.DISK, "{} data disk(s), {} GiB".format(
            len(data_disks), sum(disk["size"] for disk in data_disks)), disks)]

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: the pay-as-you-go price DescribePrice gives for the instance type with its
        system disk, in the currency of the account's site. A public address has no price of its own here: what it
        costs is the traffic through it.
        """
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem_mb, "cost estimate")
        try:
            answer = self._aliyun(
                "DescribePrice", "--ResourceType", "instance", "--InstanceType", instance_type,
                *self._system_disk_args(vm_dsk_gb), "--PriceUnit", "Hour")
            return cloud_prices.alibaba_lines(answer, instance_type, int(vm_dsk_gb))
        except (LookupError, RuntimeError, OSError, ValueError, TypeError) as e:
            return [cloud_prices.line(cloud_prices.COMPUTE, instance_type, note=str(e))]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IP of the instance, from PublicIpAddress.IpAddress in DescribeInstances. Falls back to the VPC
        private IP (VpcAttributes.PrivateIpAddress.IpAddress) when no public IP is assigned. Returns None if the instance does
        not exist or has no IP yet.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        public_ips = (instance.get("PublicIpAddress") or {}).get("IpAddress") or []
        if public_ips:
            return public_ips[0]
        private_ips = ((instance.get("VpcAttributes") or {}).get("PrivateIpAddress") or {}).get("IpAddress") or []
        return private_ips[0] if private_ips else None

    def list_used_macs(self):
        """ECS has no customer-assignable MAC-address concept — nothing to check against."""
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)  # ECS assigns its own networking — see _cloud_no_mac()'s docstring

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as the other backends': True = keep, False = destroy and recreate."""
        instance = self._find_instance(vm_name)
        status = (instance or {}).get("Status")
        if not instance or status != "Running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not Running on Alibaba Cloud (status: {}) — will "
                "recreate".format(_YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("Alibaba Cloud instance '{}' not found — cannot reboot".format(vm_name))
        try:
            self._aliyun("RebootInstance", "--InstanceId", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance or {}).get("Status", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        self._instance_call(vm_name, "StartInstance")

    def stop_vm(self, vm_name):
        """
        Stop the instance in economical mode (StoppedMode=StopCharging), which suspends the charge for its vCPUs,
        memory, GPUs and image licence. A start brings it back, so nothing here is one-way, but two consequences
        are worth knowing: the compute is released, so a start fails while the zone has no capacity, and a
        system-assigned public address is released and comes back different (convert it to an EIP to keep it).
        The mode needs a pay-as-you-go instance in a VPC; ECS stops any other instance the ordinary way instead,
        without an error, and keeps charging for it.
        """
        self._instance_call(vm_name, "StopInstance", "--StoppedMode", "StopCharging")

    def stop_billing_note(self):
        return ("Alibaba Cloud: stopped in economical mode, so vCPUs, memory, GPUs and the image licence stop "
                "costing; the disks, their snapshots and any EIP still do. A pay-as-you-go instance in a VPC only "
                "— any other keeps charging. The public address changes on the next start unless it is an EIP.")

    def _instance_call(self, vm_name, call, *extra):
        instance = self._find_instance(vm_name)
        if not instance:
            die("Alibaba Cloud instance '{}' not found — cannot {}".format(vm_name, call))
        try:
            self._aliyun(call, "--InstanceId", instance["InstanceId"], *extra)
        except RuntimeError as e:
            die(str(e))

    def open_vm_ports(self, vm_name, ports):
        """
        Add ingress rules from anywhere to ALIBABA_SECURITY_GROUP_ID, which is shared by the lab's instances. Rules that
        already exist are left alone. The group is account-wide, so this needs nothing of `vm_name` and the work is
        ensure_ports_open()'s, as on AWS.
        """
        self.ensure_ports_open(ports)

    def ensure_ports_open(self, open_ports):
        """
        VMBackend.ensure_ports_open() override — the same ingress rules open_vm_ports() adds, with no VM named,
        because ALIBABA_SECURITY_GROUP_ID is shared by every instance of the account (see AWSBackend's own override).
        A rule that already exists is reported by the API as a duplicate and left alone.
        """
        for port, proto in parse_open_ports(open_ports):
            try:
                self._aliyun("AuthorizeSecurityGroup", "--SecurityGroupId", self.security_group_id,
                             "--IpProtocol", proto, "--PortRange", "{0}/{0}".format(port),
                             "--SourceCidrIp", "0.0.0.0/0")
            except RuntimeError as e:
                if "duplicate" not in str(e).lower():
                    die(str(e))

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the instance's VPC address, from
        VpcAttributes.PrivateIpAddress.IpAddress. None when the instance does not exist or reports none.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        addrs = ((instance.get("VpcAttributes") or {}).get("PrivateIpAddress") or {}).get("IpAddress") or []
        return addrs[0] if addrs else None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the CidrBlock of the VSwitch the lab's instances are on
        (ALIBABA_VSWITCH_ID, which this backend already requires), since that is the range another site routes to.
        `vm_name` is ignored: the account is configured with its VSwitch directly. None when it cannot be read.
        """
        if not self.vswitch_id:
            return None
        try:
            result = self._aliyun("DescribeVSwitches", "--VSwitchId", self.vswitch_id)
        except RuntimeError as e:
            _lc.warn("could not read Alibaba Cloud VSwitch '{}': {}".format(self.vswitch_id, e))
            return None
        switches = ((result or {}).get("VSwitches") or {}).get("VSwitch") or []
        return (switches[0].get("CidrBlock") or None) if switches else None

    def _find_eip(self, vm_name):
        """
        The EIP named after `vm_name` as its DescribeEipAddresses entry, or None. The list is filtered here rather
        than by the API, so the name of the filter parameter cannot drift out from under this.
        """
        try:
            result = self._aliyun("DescribeEipAddresses", product="vpc")
        except RuntimeError as e:
            _lc.warn("could not list EIPs for '{}': {}".format(vm_name, e))
            return None
        entries = ((result or {}).get("EipAddresses") or {}).get("EipAddress", [])
        return next((e for e in entries if e.get("Name") == vm_name), None)

    def ensure_stable_address(self, vm_name):
        """
        VMBackend.ensure_stable_address() override — an EIP, allocated once under the VM's own name and bound to the
        instance. A pay-as-you-go instance stopped in economical mode, the default for VPC instances, has its
        system-assigned public address released; an EIP is not, and binding one replaces the address the instance
        answers on.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("Alibaba Cloud instance '{}' not found — cannot reserve a stable address for it".format(vm_name))
        instance_id = instance["InstanceId"]

        existing = self._find_eip(vm_name)
        if existing and existing.get("InstanceId") == instance_id:
            return existing.get("IpAddress") or ""

        if existing:
            allocation_id, address = existing["AllocationId"], existing.get("IpAddress") or ""
        else:
            try:
                allocated = self._aliyun("AllocateEipAddress", "--Name", vm_name, product="vpc") or {}
            except RuntimeError as e:
                die(str(e))
            allocation_id, address = allocated.get("AllocationId"), allocated.get("EipAddress") or ""
            if not allocation_id:
                die("backend 'alibaba': AllocateEipAddress returned no AllocationId for '{}'".format(vm_name))
        try:
            self._aliyun("AssociateEipAddress", "--AllocationId", allocation_id,
                         "--InstanceId", instance_id, product="vpc")
        except RuntimeError as e:
            die(str(e))
        log("- Reserved EIP {} for \"{}{}{}\"".format(address, _RED, vm_name, _RESET))
        return address or (self.get_ip(vm_name) or "")

    def release_stable_address(self, vm_name):
        """
        VMBackend.release_stable_address() override — unbind and release this VM's EIP, which is billed for as long
        as it is allocated whether or not anything uses it.
        """
        existing = self._find_eip(vm_name)
        if not existing:
            return
        if existing.get("InstanceId"):
            try:
                self._aliyun("UnassociateEipAddress", "--AllocationId", existing["AllocationId"],
                             "--InstanceId", existing["InstanceId"], product="vpc")
            except RuntimeError as e:
                _lc.warn("could not unbind the EIP of '{}': {}".format(vm_name, e))
        try:
            self._aliyun("ReleaseEipAddress", "--AllocationId", existing["AllocationId"], product="vpc")
            log("- Released EIP {} of '{}'".format(existing.get("IpAddress") or "", vm_name))
        except RuntimeError as e:
            _lc.warn("could not release the EIP of '{}' ({}): it stays allocated and billed: {}".format(
                vm_name, existing.get("IpAddress") or existing["AllocationId"], e))

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        # Before the instance: an EIP outlives it and is billed on its own (see release_stable_address()).
        self.release_stable_address(vm_name)
        instance = self._find_instance(vm_name)
        if not instance:
            return  # already gone — idempotent, matches every other backend's delete_vm()
        try:
            self._aliyun("DeleteInstance", "--InstanceId", instance["InstanceId"], "--Force", "true")
        except RuntimeError as e:
            die(str(e))

    def public_images(self) -> list:
        """VMBackend.public_images() override: Alibaba Cloud's own (system) images in this region, by ImageId."""
        found = self._aliyun("DescribeImages", "--ImageOwnerAlias", "system", "--Status", "Available",
                             "--PageSize", "100")
        listed = ((found or {}).get("Images") or {}).get("Image") or []
        return [{"id": str(i.get("ImageId") or ""), "arch": str(i.get("Architecture") or ""),
                 "name": "{} {}".format(i.get("OSName") or "", i.get("ImageId") or "")}
                for i in listed if i.get("ImageId")]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        """No-op beyond validation — SOURCE_IMAGE is a real Alibaba Cloud ImageId here, not a file to
        copy anywhere (see this class's own docstring)."""
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'alibaba' backend — set it to a real "
                "Alibaba Cloud ImageId".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """
        Store this VM's generated cloud-init user-data, Base64-encoded, for create_vm() to send at launch. Alibaba Cloud's
        API requires Base64, while AWS and GCP accept raw text. This runs before create_vm(), as in setup_vm.py's
        provision_vm().
        """
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        raw = userdata_path.read_bytes()
        self._user_data_by_vm[vm_name] = base64.b64encode(raw).decode("ascii")

    def places(self) -> list:
        """VMBackend.places() override: Alibaba Cloud's regions, by RegionId ("eu-central-1")."""
        found = self._aliyun("DescribeRegions") or {}
        return [str(region["RegionId"]) for region in (found.get("Regions") or {}).get("Region") or []
                if region.get("RegionId")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", open_ports=None, data_disks=None,
        **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        if len(data_disks or []) > self.MAX_DATA_DISKS:
            die("VM '{}': extra_disks lists {} disks, and backend 'alibaba' attaches at most {} to one "
                "instance".format(vm_name, len(data_disks), self.MAX_DATA_DISKS))
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_instance_type() and uses
        # the given Alibaba Cloud InstanceType name verbatim.
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem, vm_name)
        user_data = self._user_data_by_vm.get(vm_name, "")

        log("Creating VM '{}' on Alibaba Cloud ECS (InstanceType={})".format(vm_name, instance_type))
        try:
            self._aliyun(
                "RunInstances",
                "--ImageId", iso_image,
                "--InstanceType", instance_type,
                "--InstanceName", vm_name,
                "--SecurityGroupId", self.security_group_id,
                "--VSwitchId", self.vswitch_id,
                *self._system_disk_args(vm_dsk_gb),
                *self._data_disk_args(data_disks),
                "--UserData", user_data,
            )
        except RuntimeError as e:
            die(str(e))

        # open_ports at create time, for a VM that never reaches setup_vm.py's own open_vm_ports() call: the
        # cloud DNS VM (backends._ensure_cloud_dns_vm(), port 53) and the overlay hub (overlay._create_gateway_vm(),
        # the WireGuard port) are created straight through create_vm(), and on this backend a port is closed until
        # a rule says otherwise. Idempotent, and a no-op when the lab asked for no ports.
        if open_ports:
            self.open_vm_ports(vm_name, open_ports)

        # RunInstances returns only an InstanceIdSets list, with no IP, so get_ip() polls
        # DescribeInstances.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking logic. ECS has no
        "cluster capacity" concept the way libvirt/Harvester do — a real constraint would be this
        account's own per-region instance quota, not queried here (a real follow-up, not
        implemented — see HetznerBackend/AWSBackend/GCPBackend's identical reasoning). Returns a
        large constant so an "alibaba" node is never wrongly treated as out of capacity.
        """
        return 9999, 999999, 999999
