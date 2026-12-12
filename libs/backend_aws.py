#!/usr/bin/env python3
# Part of lab-in-a-box — the AWS VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_aws.py — AWSBackend, the VMBackend of AWS (backend "aws" in a lab definition).
"""


import ipaddress
import json
import os
import re
import subprocess
import time
from pathlib import Path

import aws_catalog
import cloud_images
import cloud_prices
import primary
import provisioning
import suse_catalogue
from lab_creation import _RED, _YELLOW, _RESET, log, die
import lab_creation as _lc
from backend_base import (
    _parse_sku_table, _poll_for_ip, _cloud_no_mac, shared_resource_lock, _cloud_reachable_for_keep, _cloud_no_ip,
    VMBackend, marketplace_optin_message,
)


class AWSBackend(VMBackend):
    """
    Talks to Amazon EC2 by running the `aws` CLI (`aws ec2 ...`). This follows the convention used
    for virsh and virt-install (LibvirtBackend) and kubectl and virtctl (HarvesterBackend). AWS request
    signing (SigV4) is impractical to implement by hand, so the CLI handles it.

    Auth: either AWS_PROFILE (a named profile from ~/.aws/config), or AWS_ACCESS_KEY_ID and
    AWS_SECRET_ACCESS_KEY. The keys are passed as environment variables to the aws subprocess only and are
    never written to disk. AWS_SESSION_TOKEN is optional, but required for temporary credentials such as
    STS or SSO credentials, whose access key ID starts with ASIA. AWS_REGION is always required.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method: only "cloud-init", passed as EC2's --user-data at launch.
      - SOURCE_IMAGE: must be an AMI ID (e.g. "ami-0123456789abcdef0") the operator can access. The backend
        does not build, import or copy images.
      - Networking: EC2 needs a subnet and security group to be reachable. AWS_SUBNET_ID and
        AWS_SECURITY_GROUP_ID are optional. When omitted, EC2 uses the account's default VPC and security
        group, which suits a quick lab but not a production setup. AWS_KEY_NAME (an existing EC2 key pair in
        the region) is optional. Cloud-init user-data is the access mechanism on every backend; the key
        pair is an extra access path.
      - vm_cpu and vm_mem: EC2 sells fixed (vCPU, memory) instance types. The backend picks the cheapest
        x86_64 type the region offers that satisfies both, from the live specifications and on-demand prices
        libs/aws_catalog.py reads, and falls back to the smallest sufficient entry of INSTANCE_TYPES when
        that lookup is unavailable. vm_dsk_gb maps directly: the root EBS volume is sized at launch with
        --block-device-mappings, keyed off the AMI's root device name from describe-images.
      - EC2 instances have no native name field. The backend identifies a VM by the Name tag
        (aws ec2 describe-instances --filters Name=tag:Name,Values=<vm_name>).
      - MAC addresses: EC2 does not allow a custom MAC. check_or_generate_mac() and list_used_macs() are
        stubs, as in HetznerBackend.

    The CLI takes --count for run-instances. A subnet with MapPublicIpOnLaunch=false needs
    --associate-public-ip-address, or the instance has no reachable address.

    Nested virtualization is opt-in and off by default. The per-node or common lab-JSON field
    nested_virtualization: "true" adds --cpu-options "NestedVirtualization=enabled" to run-instances.
    AWS documents this for running KVM inside a regular, non-bare-metal EC2 instance
    (docs.aws.amazon.com/AWSEC2/latest/UserGuide/amazon-ec2-nested-virtualization.html). The kickstart and
    combustion lab pipeline, including a Harvester HCI ISO install that needs real /dev/kvm, can then run on
    an EC2 "hypervisor" node. Nothing after create_vm() changes: once setup_kvm_node.py installs libvirt, the
    instance behaves like bare metal. The supported families are listed in _NESTED_VIRT_SUPPORTED_FAMILIES.
    The backend exits with a message that names a supported alternative when the resolved instance family is
    not in that list. Nested virtualization requires an explicit cloud_instance_type: no burstable type
    supports it, and a burstable type is what both the live price lookup and INSTANCE_TYPES settle on for a
    lab-sized node.
    """

    NAME = "aws"
    CLOUD = True
    OWN_IMAGE_ID = ("ami-", "AMI ID")

    SIZED_ARCHITECTURES = ("x86_64", "arm64")
    SIZES_GPUS = True

    PLACE_SETTING = "AWS_REGION"

    NESTED_VIRTUALIZATION = True

    # Smallest-to-largest by (cores, memory_gb), the standard burstable general-purpose family, which every
    # region offers. Used when AWS_INSTANCE_TYPES isn't set and the live lookup in libs/aws_catalog.py
    # returns nothing; see resolve() and README's Compute backends table for the override and the URL to
    # AWS's own current EC2 instance-type catalog.
    INSTANCE_TYPES = [
        ("t3.micro", 2, 1), ("t3.small", 2, 2),
        ("t3.medium", 2, 4), ("t3.large", 2, 8), ("t3.xlarge", 4, 16), ("t3.2xlarge", 8, 32),
    ]

    # Instance families AWS documents as supporting nested virtualization, lowercased for
    # comparison. The list is taken from the "Considerations" section of the EC2 nested
    # virtualization user guide and covers only virtual (non-.metal) types. A .metal instance
    # already has direct hardware virtualization and needs no flag.
    _NESTED_VIRT_SUPPORTED_FAMILIES = {
        "m7i", "m7i-flex", "m8i", "m8id", "m8i-flex",
        "c7i", "c7i-flex", "c8i", "c8id", "c8i-flex",
        "r7i", "r7iz", "r8i", "r8id", "r8i-flex", "x8i",
        "i7i", "i7ie",
    }

    def __init__(self, region, profile=None, access_key=None, secret_key=None, session_token=None,
                 subnet_id=None, security_group_id=None, key_name=None, instance_types=None,
                 vm_img_loc=None, lab_setup_path=None):
        self.region = region
        self.profile = profile
        self.access_key = access_key
        self.secret_key = secret_key
        self.session_token = session_token
        self.subnet_id = subnet_id
        self.security_group_id = security_group_id
        self.key_name = key_name
        self.instance_types = instance_types  # AWS_INSTANCE_TYPES override, or None -> INSTANCE_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()
        self._instance_id_by_vm = {}  # populated by create_vm(), read by _find_instance()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        region = config.get("AWS_REGION")
        if not region:
            die("backend 'aws' requires AWS_REGION to be set in /etc/lab_creation.cfg (VM '{}')".format(vm_name))
        profile = config.get("AWS_PROFILE")
        access_key = None if profile else config.get("AWS_ACCESS_KEY_ID")
        secret_key = None if profile else config.get("AWS_SECRET_ACCESS_KEY")
        session_token = None if profile else config.get("AWS_SESSION_TOKEN")
        # AWS_PROFILE takes precedence when set. resolve_cloud_account() merges by key, so
        # AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN from /etc/lab_creation.cfg
        # would survive the merge. The aws CLI checks those variables before AWS_PROFILE, so they
        # are cleared here. A profile is an explicit auth choice and must not be overridden by raw
        # keys from another config layer.
        if not profile and not (access_key and secret_key):
            die("backend 'aws' requires either AWS_PROFILE, or both AWS_ACCESS_KEY_ID and "
                "AWS_SECRET_ACCESS_KEY, in /etc/lab_creation.cfg (VM '{}')".format(vm_name))
        if access_key and access_key.startswith("ASIA") and not session_token:
            die("backend 'aws': AWS_ACCESS_KEY_ID '{}' is a temporary/STS credential (starts with "
                "'ASIA') but no AWS_SESSION_TOKEN is set in /etc/lab_creation.cfg — it will be "
                "rejected without its paired session token (VM '{}')".format(access_key, vm_name))
        # AWS_INSTANCE_TYPES: optional full override of the built-in INSTANCE_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "t3.medium:2:4,t3.large:2:8". See _parse_sku_table()
        # for the exact format and the README for AWS's current EC2 instance-type catalog.
        instance_types = _parse_sku_table(config.get("AWS_INSTANCE_TYPES"), "AWS_INSTANCE_TYPES")
        return cls(region, profile=profile, access_key=access_key, secret_key=secret_key,
                   session_token=session_token, instance_types=instance_types,
                   subnet_id=config.get("AWS_SUBNET_ID"), security_group_id=config.get("AWS_SECURITY_GROUP_ID"),
                   key_name=config.get("AWS_KEY_NAME"), vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _aws(self, *args, region="", **kwargs):
        """One `aws` CLI invocation, region/auth applied uniformly. Returns the parsed JSON stdout
        (or None for a command with no output), raises RuntimeError with the real CLI stderr on a
        non-zero exit — mirrors HetznerBackend._api()'s own contract so callers' die() messages
        stay meaningful either way.

        `region` overrides this backend's own region for one call, for an AWS API served only from
        its own fixed regions rather than from the lab's, such as the Price List API."""
        env = dict(os.environ)
        if self.profile:
            env["AWS_PROFILE"] = self.profile
        if self.access_key:
            env["AWS_ACCESS_KEY_ID"] = self.access_key
        if self.secret_key:
            env["AWS_SECRET_ACCESS_KEY"] = self.secret_key
        if self.session_token:
            env["AWS_SESSION_TOKEN"] = self.session_token
        cmd = ["aws", "--region", region or self.region, "--output", "json"] + list(args)
        result = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("aws CLI {} failed: {}".format(" ".join(args), result.stderr.strip()))
        return json.loads(result.stdout) if result.stdout.strip() else None

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("AWSBackend only supports config_method=\"cloud-init\" (got '{}') for VM '{}'".format(
                config_method or "<empty>", vm_name))

    def _find_instance(self, vm_name):
        """
        Return the non-terminated instance tagged Name=<vm_name>, or None.

        If create_vm() has cached the InstanceId for this vm_name, that exact instance is returned. The cache is checked
        first because Name tags are not unique in EC2: a tag lookup can return a different instance with the same name, such
        as an older instance that still exists. Every other caller (vm_exists, delete_vm, a newly constructed backend with
        nothing cached) uses the tag lookup below.
        """
        cached_id = self._instance_id_by_vm.get(vm_name)
        if cached_id:
            result = self._aws(
                "ec2", "describe-instances",
                "--instance-ids", cached_id,
                "--filters", "Name=instance-state-name,Values=pending,running,stopping,stopped",
            )
            for reservation in (result or {}).get("Reservations", []):
                instances = reservation.get("Instances", [])
                if instances:
                    return instances[0]
            # Cached ID no longer matches a live instance (terminated elsewhere) —
            # fall through to the tag-based lookup rather than returning None outright.
        result = self._aws(
            "ec2", "describe-instances",
            "--filters", "Name=tag:Name,Values={}".format(vm_name),
            "Name=instance-state-name,Values=pending,running,stopping,stopped",
        )
        for reservation in (result or {}).get("Reservations", []):
            instances = reservation.get("Instances", [])
            if instances:
                return instances[0]
        return None

    # The (specs, prices) mappings libs/aws_catalog.py returns, keyed by (region, architecture) and shared by every
    # AWSBackend instance in the process. A lab sizes each of its nodes separately, while the two lookups behind one
    # entry cover several hundred instance types and take seconds, so they run once per region and architecture.
    _CATALOG_CACHE = {}

    def _region_catalog(self, arch):
        """
        The (specs, prices) mappings for `arch` in this backend's region, fetched once per process.

        Either mapping is empty when its own lookup failed, which _pick_instance_type() reads as "size this VM from
        the built-in table instead". A failure is therefore not fatal: prices need a permission (pricing:GetProducts)
        and an endpoint that an account restricted to EC2 alone does not have.
        """
        key = (self.region, arch)
        if key not in self._CATALOG_CACHE:
            try:
                specs = aws_catalog.region_instance_types(self._aws, arch)
            except (RuntimeError, OSError, ValueError):
                specs = {}
            prices = aws_catalog.region_prices(self._aws, self.region) if specs else {}
            if not prices:
                log("AWS returned no live {} instance types with prices for region {}: sizing VMs from the "
                    "built-in instance-type table instead".format(arch, self.region))
            self._CATALOG_CACHE[key] = (specs, prices)
        return self._CATALOG_CACHE[key]

    def _pick_gpu_instance_type(self, vm_cpu, vm_mem_mb, vm_name, arch):
        """
        The cheapest instance type of `arch` the region offers with at least self.gpus GPUs of self.gpu_model,
        `vm_cpu` vCPUs and `vm_mem_mb` MiB of memory. Dies when the region's instance types or prices cannot be
        read, or none qualifies: the sizing tables say nothing about GPUs.
        """
        specs, prices = self._region_catalog(arch)
        try:
            gpu_types = cloud_prices.cached(("aws-gpu-types", self.region, arch),
                                            lambda: aws_catalog.region_gpu_types(self._aws, arch))
        except (RuntimeError, OSError, ValueError):
            gpu_types = {}
        fitting = aws_catalog.with_gpus(gpu_types, self.gpus, self.gpu_model)
        cheapest = aws_catalog.cheapest_sufficient(
            vm_cpu, vm_mem_mb, {name: spec for name, spec in specs.items() if name in fitting}, prices)
        if not cheapest:
            die("AWSBackend found no {} instance type with {} GPU(s){} for VM '{}' ({} vCPU / {} MiB) among the "
                "priced instance types of region {} — name one with cloud_instance_type".format(
                    arch, self.gpus, " of '{}'".format(self.gpu_model) if self.gpu_model else "", vm_name,
                    vm_cpu, vm_mem_mb, self.region))
        return cheapest

    def _pick_instance_type(self, vm_cpu, vm_mem_mb, vm_name):
        """
        The instance type for a VM needing `vm_cpu` vCPUs and `vm_mem_mb` MiB of memory: the cheapest type of the
        lab's architecture (self.arch, x86_64 when the lab names none) the region actually offers, or the smallest
        sufficient entry of the sizing table when no live prices are available. An AWS_INSTANCE_TYPES table set in
        the configuration replaces the live lookup outright.

        arm64 is picked only when the lab asks for it, although it is consistently cheaper: a lab's add-on container
        images and guest images are not all published for it. The sizing tables hold x86_64 types only, so arm64
        without live prices needs the type named in cloud_instance_type.
        """
        arch = self.arch or self.DEFAULT_ARCH
        if self.gpus:
            return self._pick_gpu_instance_type(vm_cpu, vm_mem_mb, vm_name, arch)
        if not self.instance_types or arch != self.DEFAULT_ARCH:
            specs, prices = self._region_catalog(arch)
            cheapest = aws_catalog.cheapest_sufficient(vm_cpu, vm_mem_mb, specs, prices)
            if cheapest:
                return cheapest
        if arch != self.DEFAULT_ARCH:
            die("AWSBackend could not choose an {} instance type for VM '{}' ({} vCPU / {} MiB): region {} returned "
                "no live instance types with prices, and the sizing table holds x86_64 types only — name one with "
                "cloud_instance_type".format(arch, vm_name, vm_cpu, vm_mem_mb, self.region))
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.instance_types or self.INSTANCE_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("AWSBackend found no instance type big enough for VM '{}' ({} vCPU / {} MiB), neither in region {} "
            "nor in its sizing table — raise it with AWS_INSTANCE_TYPES in /etc/lab_creation.cfg, or name a type "
            "outright with cloud_instance_type".format(vm_name, vm_cpu, vm_mem_mb, self.region))

    # The EBS volume type the disk of an instance is priced as when the lab names no class of storage.
    COST_VOLUME_TYPE = "gp3"

    # The EBS volume type of each class of storage a lab asks for. The HDD types cannot be a root volume, so
    # "standard" is the cheapest SSD type.
    SYSTEM_DISK_CLASSES = {"standard": "gp3", "ssd": "gp3", "fast": "io2"}
    # The IOPS a volume type that cannot be created without them gets when the lab gives none, and the IOPS each
    # type includes in its storage price.
    DEFAULT_IOPS = {"io2": 3000}
    INCLUDED_IOPS = {"gp3": 3000}

    # extra_disks: the class of a disk that names none, and the device names they are attached as, in order, which
    # is also how many one instance can be given.
    DATA_DISKS = True
    DATA_DISK_CLASS = "ssd"
    DATA_DISK_DEVICES = tuple("/dev/sd" + letter for letter in "fghijklmnop")

    def _block_device_mappings(self, root_device, vm_dsk_gb, data_disks) -> list:
        """
        The run-instances block device mappings of one VM: its root volume on `root_device`, of the class of storage
        the lab asks for it, then one empty volume per entry of `data_disks` (see data_disks_of()), each deleted
        when the instance is terminated.
        """
        mappings = [{"DeviceName": root_device, "Ebs": self._ebs(vm_dsk_gb, self.disk_type, self.disk_iops)}]
        for device, disk in zip(self.DATA_DISK_DEVICES, data_disks or []):
            ebs = self._ebs(disk["size"], disk["type"] or self.DATA_DISK_CLASS, disk["iops"])
            ebs["DeleteOnTermination"] = True
            mappings.append({"DeviceName": device, "Ebs": ebs})
        return mappings

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: each disk priced as the EBS volume _block_device_mappings() makes
        it."""
        return [cost for disk in data_disks or []
                for cost in self._ebs_cost_lines(disk["size"], disk["type"] or self.DATA_DISK_CLASS, disk["iops"])]

    def _ebs(self, size_gb, disk_class="", iops=0) -> dict:
        """
        The Ebs block of a run-instances block device mapping for a volume of `size_gb` GiB of `disk_class`
        ("standard", "ssd", "fast") with `iops` provisioned IOPS. Without a class the block names no volume type and
        no IOPS, so the volume is what the AMI or AWS makes it.
        """
        ebs = {"VolumeSize": int(size_gb)}
        volume_type = self.SYSTEM_DISK_CLASSES.get(disk_class)
        if volume_type:
            ebs["VolumeType"] = volume_type
            iops = int(iops) or self.DEFAULT_IOPS.get(volume_type, 0)
            if iops:
                ebs["Iops"] = iops
        return ebs

    def _ebs_cost_lines(self, size_gb, disk_class="", iops=0) -> list:
        """
        The cost lines of one EBS volume as _ebs() creates it: its storage, priced as COST_VOLUME_TYPE without a
        class, and the provisioned IOPS AWS bills on top of the storage.
        """
        ebs = self._ebs(size_gb, disk_class, iops)
        volume_type = ebs.get("VolumeType", self.COST_VOLUME_TYPE)

        def storage():
            gb_month = cloud_prices.cached(
                ("aws-ebs", self.region, volume_type),
                lambda: aws_catalog.ebs_gb_month_price(self._aws, self.region, volume_type))
            return gb_month * int(size_gb) / cloud_prices.HOURS_PER_MONTH, "USD"

        lines = [cloud_prices.priced(cloud_prices.DISK, "EBS {}, {} GiB".format(volume_type, size_gb), storage)]
        billed_iops = ebs.get("Iops", 0) - self.INCLUDED_IOPS.get(volume_type, 0)

        def provisioned():
            rates = cloud_prices.cached(
                ("aws-ebs-iops", self.region, volume_type),
                lambda: aws_catalog.ebs_iops_month_prices(self._aws, self.region, volume_type))
            return aws_catalog.ebs_iops_month_cost(rates, billed_iops) / cloud_prices.HOURS_PER_MONTH, "USD"

        if billed_iops > 0:
            lines.append(cloud_prices.priced(
                cloud_prices.DISK, "EBS {}, {} provisioned IOPS".format(volume_type, billed_iops), provisioned))
        return lines

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: on-demand Linux prices from the Price List API, which needs the
        pricing:GetProducts permission. The root volume is priced by _ebs_cost_lines() for the class of storage the
        lab asks for, and the address as one public IPv4 address in use.
        """
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem_mb, "cost estimate")

        def compute():
            prices = self._region_catalog("x86_64")[1]
            if instance_type not in prices:
                raise LookupError("AWS returned no on-demand price for {} in {}".format(instance_type, self.region))
            return prices[instance_type], "USD"

        def address():
            return cloud_prices.cached(
                ("aws-ipv4", self.region), lambda: aws_catalog.public_ipv4_hour_price(self._aws, self.region)), "USD"

        return [
            cloud_prices.priced(cloud_prices.COMPUTE, instance_type, compute),
            *self._ebs_cost_lines(vm_dsk_gb, self.disk_type, self.disk_iops),
            cloud_prices.priced(cloud_prices.ADDRESS, "public IPv4", address),
        ]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IP of the instance named vm_name. Falls back to the private IP when no public IP is assigned,
        for example without AWS_SUBNET_ID and with auto-assign of public IPs disabled. Returns None if the instance does not
        exist yet or has no IP (still pending).
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        return instance.get("PublicIpAddress") or instance.get("PrivateIpAddress") or None

    def list_used_macs(self):
        """EC2 has no customer-assignable MAC-address concept — nothing to check against."""
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)  # EC2 assigns its own networking — see _cloud_no_mac()'s docstring

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as the other backends': True = keep, False = destroy and recreate."""
        instance = self._find_instance(vm_name)
        state = (instance or {}).get("State", {}).get("Name")
        if not instance or state != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on EC2 (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("EC2 instance '{}' not found — cannot reboot".format(vm_name))
        try:
            self._aws("ec2", "reboot-instances", "--instance-ids", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance.get("State") or {}).get("Name", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("EC2 instance '{}' not found — cannot start".format(vm_name))
        try:
            self._aws("ec2", "start-instances", "--instance-ids", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def stop_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("EC2 instance '{}' not found — cannot stop".format(vm_name))
        try:
            self._aws("ec2", "stop-instances", "--instance-ids", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def stop_billing_note(self):
        return ("AWS: a stopped instance costs nothing for its compute; its EBS volumes, snapshots and any "
                "Elastic IP not attached to a running instance still do. Without an Elastic IP its public "
                "address changes on the next start, which is why starting re-registers the lab's DNS.")

    def _find_eip(self, vm_name):
        """
        The Elastic IP reserved for `vm_name` as its DescribeAddresses entry, or None. Found by the same Name tag
        _find_instance() looks instances up by, so the address survives the instance it was allocated for.
        """
        try:
            result = self._aws("ec2", "describe-addresses", "--filters",
                               "Name=tag:Name,Values={}".format(vm_name))
        except RuntimeError as e:
            _lc.warn("could not list Elastic IPs for '{}': {}".format(vm_name, e))
            return None
        addresses = (result or {}).get("Addresses", [])
        return addresses[0] if addresses else None

    def ensure_stable_address(self, vm_name):
        """
        VMBackend.ensure_stable_address() override — an Elastic IP, allocated once and tagged with the VM's name so
        a later run finds the same one, then associated with the instance.

        Associating an Elastic IP releases the instance's auto-assigned public address, so what this returns is the
        instance's new public address and every caller has to use it in place of the one it had.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("EC2 instance '{}' not found — cannot reserve a stable address for it".format(vm_name))
        instance_id = instance["InstanceId"]

        existing = self._find_eip(vm_name)
        if existing and existing.get("InstanceId") == instance_id:
            return existing.get("PublicIp") or ""

        if existing:
            allocation_id, address = existing["AllocationId"], existing.get("PublicIp") or ""
        else:
            try:
                allocated = self._aws(
                    "ec2", "allocate-address", "--domain", "vpc", "--tag-specifications",
                    "ResourceType=elastic-ip,Tags=[{{Key=Name,Value={}}}]".format(vm_name))
            except RuntimeError as e:
                if "AddressLimitExceeded" in str(e):
                    die("backend 'aws': this region allows no further Elastic IP (AddressLimitExceeded). The "
                        "default quota is 5 per region, and static_ip reserves one per node that asks for it, "
                        "plus one each for the cloud DNS VM and the overlay hub. Either set static_ip to "
                        "\"false\" on nodes that do not need a fixed address, or raise the "
                        "\"EC2-VPC Elastic IPs\" quota for region '{}'.".format(self.region))
                die(str(e))
            allocation_id = (allocated or {}).get("AllocationId")
            address = (allocated or {}).get("PublicIp") or ""
            if not allocation_id:
                die("backend 'aws': allocate-address returned no AllocationId for '{}'".format(vm_name))

        try:
            # --allow-reassociation: the tag names this VM, so an address still recorded against an earlier
            # instance of the same name is this VM's own to take back.
            self._aws("ec2", "associate-address", "--instance-id", instance_id,
                      "--allocation-id", allocation_id, "--allow-reassociation")
        except RuntimeError as e:
            die(str(e))
        log("- Reserved Elastic IP {} for \"{}{}{}\"".format(address, _RED, vm_name, _RESET))
        return address or (self.get_ip(vm_name) or "")

    def release_stable_address(self, vm_name):
        """
        VMBackend.release_stable_address() override — disassociate and release the Elastic IP tagged with this VM's
        name. An Elastic IP that is still allocated is billed whether or not anything uses it, so this runs from
        delete_vm() even when the instance itself is already gone.
        """
        existing = self._find_eip(vm_name)
        if not existing:
            return
        if existing.get("AssociationId"):
            try:
                self._aws("ec2", "disassociate-address", "--association-id", existing["AssociationId"])
            except RuntimeError as e:
                _lc.warn("could not disassociate the Elastic IP of '{}': {}".format(vm_name, e))
        try:
            self._aws("ec2", "release-address", "--allocation-id", existing["AllocationId"])
            log("- Released Elastic IP {} of '{}'".format(existing.get("PublicIp") or "", vm_name))
        except RuntimeError as e:
            _lc.warn("could not release the Elastic IP of '{}' ({}): it stays allocated and billed: {}".format(
                vm_name, existing.get("PublicIp") or existing["AllocationId"], e))

    def open_vm_ports(self, vm_name, ports):
        """Same security-group rules create_vm() adds for open_ports."""
        if ports:
            self.ensure_ports_open(ports)

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        # Before the instance, and whether or not it still exists: an Elastic IP outlives the instance it was
        # associated with and is billed on its own (see release_stable_address()).
        self.release_stable_address(vm_name)
        instance = self._find_instance(vm_name)
        if not instance:
            return  # already gone — idempotent, matches every other backend's delete_vm()
        try:
            self._aws("ec2", "terminate-instances", "--instance-ids", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        """No-op beyond validation — SOURCE_IMAGE is a real AMI ID here, not a file to copy anywhere
        (see this class's own docstring)."""
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'aws' backend — set it to a real AMI ID "
                "(e.g. \"ami-0123456789abcdef0\")".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Stashes this VM's already-generated cloud-init user-data for create_vm() to send at
        launch time — EC2 has no separate "push after boot" step; user-data is a launch parameter
        read by cloud-init on first boot, same as every other cloud-init cloud (matches
        HarvesterBackend's/HetznerBackend's own call-order assumption: this always runs before
        create_vm(), see setup_vm.py's provision_vm())."""
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def _ensure_security_group_access(self, open_ports):
        """
        Serialise the security group ensure step across the threads of a --parallel run, then do it:
        _ensure_security_group_access_locked() is a look-up followed by a create, and N workers would otherwise
        each find it absent.
        """
        with shared_resource_lock(self, "securitygroup"):
            return self._ensure_security_group_access_locked(open_ports)

    def _ensure_security_group_access_locked(self, open_ports):
        """
        Ensure self.security_group_id allows: (1) SSH from anywhere, 0.0.0.0/0, always, since every AWS VM needs to be
        reachable and this project's own default policy is not to scope it down; and (2) each port in `open_ports`
        (the lab definition's open_ports list, e.g. ["443", "4505", "4506"] or ["69/udp"]; tcp by default) from anywhere,
        0.0.0.0/0, for public-facing service ports.

        Rules are only added, never removed or revoked, so rules configured by hand outside this project are kept. The method
        does nothing if no security group is configured.
        """
        if not self.security_group_id:
            return
        wanted = [(22, 22, "tcp", "0.0.0.0/0")]
        for entry in (open_ports or []):
            entry = str(entry)
            port_s, _, proto = entry.partition("/")
            port = int(port_s)
            wanted.append((port, port, (proto or "tcp").lower(), "0.0.0.0/0"))

        existing = set()
        sg_result = self._aws("ec2", "describe-security-groups", "--group-ids", self.security_group_id)
        for perm in ((sg_result or {}).get("SecurityGroups") or [{}])[0].get("IpPermissions", []):
            for r in perm.get("IpRanges", []):
                existing.add((perm.get("FromPort"), perm.get("ToPort"), perm.get("IpProtocol"), r.get("CidrIp")))

        for from_port, to_port, proto, cidr in wanted:
            if (from_port, to_port, proto, cidr) in existing:
                continue
            log("- Opening {}/{} from {} on security group {}".format(to_port, proto, cidr, self.security_group_id))
            self._aws("ec2", "authorize-security-group-ingress", "--group-id", self.security_group_id,
                       "--protocol", proto, "--port", str(to_port), "--cidr", cidr)

    def ensure_ports_open(self, open_ports):
        """
        VMBackend.ensure_ports_open() override — delegates straight to
        _ensure_security_group_access(), which already adds whatever's
        missing from `open_ports` (plus the unconditional SSH-from-
        anywhere rule) to self.security_group_id. The only
        difference from calling it via create_vm() is that this can run
        against an account with NO specific VM being created at all (see
        overlay.py's OVERLAY_HUB_ACCOUNT, used alongside an already-existing
        OVERLAY_HUB_HOST).
        """
        self._ensure_security_group_access(open_ports)

    def provider_resolver(self):
        """
        VMBackend.provider_resolver() override — the Amazon-provided resolver at the base of the VPC's link-local
        range. It answers from inside any VPC regardless of that VPC's DHCP option set.
        """
        return "169.254.169.253"

    def get_private_ip(self, vm_name):
        """VMBackend.get_private_ip() override — EC2's own PrivateIpAddress field."""
        instance = self._find_instance(vm_name)
        return (instance or {}).get("PrivateIpAddress") or None

    def get_subnet_cidr(self, vm_name=""):
        """VMBackend.get_subnet_cidr() override — describe-subnets on self.subnet_id's own
        CidrBlock. None if no subnet is configured at all. `vm_name` is ignored: this account is configured with its
        subnet directly."""
        if not self.subnet_id:
            return None
        result = self._aws("ec2", "describe-subnets", "--subnet-ids", self.subnet_id)
        subnets = (result or {}).get("Subnets") or []
        return subnets[0].get("CidrBlock") if subnets else None

    def opensuse_image(self, arch_suffix: str = "-x86_64") -> str:
        """
        VMBackend.opensuse_image() override: the newest openSUSE Leap AMI SUSE publishes in this region for
        `arch_suffix`, from the SUSE Public Cloud Information Tracker. "" with a warning when the tracker cannot be
        reached.
        """
        try:
            image = suse_catalogue.newest_leap(suse_catalogue.active_images("amazon", self.region), arch_suffix)
        except (OSError, ValueError) as exc:
            _lc.warn("could not read SUSE's public cloud image list for AWS region '{}': {}".format(self.region, exc))
            return ""
        return image.get("id", "")

    # Instance families that run arm64 (AWS Graviton). An instance type whose family carries a "g" after its
    # generation digit is a Graviton one (t4g, m7g, m6gd, x2gd, im4gn, g5g), which the GPU x86 families whose "g"
    # comes before the digit (g4dn, g6e) are not. a1, the first Graviton family, carries no letter at all.
    _ARM64_FAMILIES = ("a1",)

    # The SUSE product names resolve_image_name() takes, each with the libs/suse_catalogue.py picker that answers it
    # and what to call the product in an error. "micro" and "slmicro" are the same product, as are "leap" and
    # "opensuse".
    _SUSE_PRODUCTS = {
        "sles": (suse_catalogue.newest_sles, "SLES"),
        "slmicro": (suse_catalogue.newest_micro, "SL Micro"),
        "micro": (suse_catalogue.newest_micro, "SL Micro"),
        "leap": (suse_catalogue.newest_leap, "openSUSE Leap"),
        "opensuse": (suse_catalogue.newest_leap, "openSUSE Leap"),
    }

    @classmethod
    def instance_arch(cls, instance_type: str) -> str:
        """
        The processor architecture `instance_type` runs, "arm64" or "x86_64", so resolve_image_name() picks an image
        that instance can actually boot. "x86_64" for an empty or unrecognised type, which is what the default
        INSTANCE_TYPES table offers.
        """
        family = str(instance_type or "").split(".")[0].lower()
        if family in cls._ARM64_FAMILIES:
            return "arm64"
        match = re.match(r"^[a-z]+\d+([a-z]*)$", family)
        return "arm64" if match and "g" in match.group(1) else "x86_64"

    # How long an image is waited for before giving up, and how often it is asked about. An image of a 250 GiB
    # disk takes tens of minutes; a provider that is still copying is not an error.
    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: ec2 create-image makes an AMI from a running instance."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: ec2 import-snapshot reads a disk out of S3 and
        register-image turns it into an AMI. The account needs the vmimport service role EC2 VM Import requires;
        this project does not create it, and import_image() says so if it is missing.
        """
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this account's own AMI of that exact name, once it is usable."""
        found = self._aws("ec2", "describe-images", "--owners", "self",
                          "--filters", "Name=name,Values={}".format(name),
                          "Name=state,Values=available")
        images = (found or {}).get("Images") or []
        return str(images[0].get("ImageId") or "") if images else ""

    def _wait_for_ami(self, image_id: str, name: str) -> str:
        """Wait until `image_id` is available, and return it. An AMI is pending while EC2 copies its snapshot."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._aws("ec2", "describe-images", "--image-ids", image_id)
            images = (found or {}).get("Images") or []
            state = str((images[0] if images else {}).get("State") or "")
            if state == "available":
                return image_id
            if state in ("failed", "error", "invalid", "deregistered"):
                die("AMI '{}' for image '{}' ended in state '{}'".format(image_id, name, state))
            if time.time() > deadline:
                die("AMI '{}' for image '{}' was still '{}' after {} s".format(
                    image_id, name, state or "unknown", self.IMAGE_WAIT))
            log("  - {} is {}, waiting".format(name, state or "pending"))
            time.sleep(self.IMAGE_INTERVAL)

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: ec2 create-image on this VM's instance.

        The instance is rebooted as part of it, which is what makes the file systems consistent in the image.
        --no-reboot would avoid the interruption and risk an image that has to repair itself on first boot, so
        the reboot is kept: the VM has already done its slow work by the time this runs.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("no instance for VM '{}' to make an image from".format(vm_name))
        created = self._aws("ec2", "create-image", "--instance-id", instance["InstanceId"],
                            "--name", name,
                            "--description", "Built by lab-in-a-box from {}".format(vm_name))
        image_id = str((created or {}).get("ImageId") or "")
        if not image_id:
            die("ec2 create-image returned no AMI id for '{}'".format(vm_name))
        self._aws("ec2", "create-tags", "--resources", image_id,
                  "--tags", "Key=Name,Value={}".format(name), "Key=lab-in-a-box,Value={}".format(name))
        return self._wait_for_ami(image_id, name)

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: import a disk already in S3 and register it as an AMI. `source` is
        its S3 location, "s3://<bucket>/<key>".

        Two steps, because EC2 has no one-call equivalent: import-snapshot reads the disk and gives a snapshot,
        then register-image makes that snapshot the root device of an AMI. The AMI is registered for UEFI boot,
        which is what every image this project builds uses.
        """
        if not str(source).startswith("s3://"):
            die("AWS imports a disk from S3: expected an s3://<bucket>/<key> source, got '{}'".format(source))
        bucket, _, key = str(source)[len("s3://"):].partition("/")
        if not bucket or not key:
            die("'{}' names no bucket and key".format(source))
        container = json.dumps({"Description": name, "Format": "raw",
                                "UserBucket": {"S3Bucket": bucket, "S3Key": key}})
        try:
            started = self._aws("ec2", "import-snapshot", "--description", name,
                                "--disk-container", container)
        except RuntimeError as e:
            if "vmimport" in str(e) or "service role" in str(e).lower():
                raise RuntimeError(
                    "EC2 VM Import needs the 'vmimport' service role in this account, which lab-in-a-box does "
                    "not create: see the AWS VM Import/Export prerequisites. Original error: {}".format(e))
            raise
        task = str((started or {}).get("ImportTaskId") or "")
        if not task:
            die("ec2 import-snapshot returned no task id for '{}'".format(name))
        snapshot = self._wait_for_import_task(task, name)
        registered = self._aws("ec2", "register-image", "--name", name, "--architecture", "x86_64",
                               "--root-device-name", "/dev/sda1", "--ena-support", "--boot-mode", "uefi",
                               "--virtualization-type", "hvm",
                               "--block-device-mappings", json.dumps([{
                                   "DeviceName": "/dev/sda1",
                                   "Ebs": {"SnapshotId": snapshot, "DeleteOnTermination": True}}]))
        image_id = str((registered or {}).get("ImageId") or "")
        if not image_id:
            die("ec2 register-image returned no AMI id for '{}'".format(name))
        return self._wait_for_ami(image_id, name)

    def _wait_for_import_task(self, task: str, name: str) -> str:
        """Wait for import-snapshot task `task` and return the snapshot it produced."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._aws("ec2", "describe-import-snapshot-tasks", "--import-task-ids", task)
            tasks = (found or {}).get("ImportSnapshotTasks") or []
            detail = (tasks[0] if tasks else {}).get("SnapshotTaskDetail") or {}
            status = str(detail.get("Status") or "")
            if status == "completed":
                return str(detail.get("SnapshotId") or "")
            if status in ("deleted", "deleting", "error"):
                die("importing the disk for image '{}' failed: {}".format(
                    name, detail.get("StatusMessage") or status))
            if time.time() > deadline:
                die("importing the disk for image '{}' was still '{}' after {} s".format(
                    name, status or "unknown", self.IMAGE_WAIT))
            log("  - importing {}: {} {}".format(name, status or "active", detail.get("Progress") or ""))
            time.sleep(self.IMAGE_INTERVAL)

    def resolve_image_name(self, name: str, instance_type: str = "") -> str:
        """
        VMBackend.resolve_image_name() override. A product name is looked up as the region's newest image of that
        product, for the architecture `instance_type` runs (see instance_arch()):

          - "sles", "sles16", "sles16.0": the newest bring-your-own-subscription (BYOS) SLES AMI SUSE publishes —
            the preferred default; it needs no AWS Marketplace subscription, but its zypper has no repositories
            until the node is registered with a registration code (the encrypted credential store's "scc" kind;
            see setup_demo_server/setup_kvm_node.py's prepare_kvm_host()).
          - "slmicro", "slmicro6", "slmicro6.1", "micro": the newest BYOS SUSE Linux Micro AMI, same default.
          - any of those with "-payg" appended ("slmicro6.1-payg", "sles16-payg"): the pay-as-you-go AMI instead —
            registered against AWS's own update infrastructure automatically, no regcode needed, at the cost of
            AWS's own per-hour subscription charge on top of the instance price. "-byos" is still accepted
            (now the default, so it's a no-op) for any lab file already naming it explicitly.
          - "opensuse", "leap", "leap16", "leap16.0": the newest openSUSE Leap AMI — free, always the same image;
            "-byos"/"-payg" make no sense here and die with a clear message.
          - every name in libs/cloud_images.py's AWS_PRODUCTS ("ubuntu24.04", "rhel9", "rocky10", ...): the
            vendor's own current AMI, from its AWS Systems Manager public parameter or its own AWS account.

        Anything else, an "ami-…" included, is returned unchanged.

        A lab that names an AMI carries a region-specific ID that ages: SUSE publishes a new build every few weeks,
        and an ID copied by hand can be a different product altogether (a SLES 15 image has no NetworkManager for
        RKE2 to configure, which is how one GPU lab failed). Naming the product keeps the lab readable and current.
        """
        wanted = str(name or "").strip().lower()
        arch = self.arch or self.instance_arch(instance_type)
        arch_suffix = "-" + arch

        try:
            vendor_id = cloud_images.aws_product_image(wanted, arch, self._aws)
        except (RuntimeError, ValueError) as exc:
            die("could not resolve SOURCE_IMAGE '{}' to an {} AMI in AWS region '{}': {}".format(
                name, arch, self.region, exc))
        if vendor_id:
            return self._log_resolved(name, vendor_id, wanted)

        match = re.match(r"^(sles|slmicro|micro|leap|opensuse)(\d+)?(?:[.-](\d+))?(-byos|-payg)?$", wanted)
        if not match:
            return name
        product, major, minor, suffix = match.group(1), match.group(2), match.group(3), match.group(4)
        major = int(major) if major else 0
        minor = int(minor) if minor else -1
        picker, label = self._SUSE_PRODUCTS[product]
        has_licensing_choice = product in ("sles", "slmicro", "micro")
        if suffix and not has_licensing_choice:
            die("SOURCE_IMAGE '{}': openSUSE Leap is free and always the same image, so drop '{}'".format(
                name, suffix))
        # BYOS is the preferred default: no AWS Marketplace subscription charge on top of the instance price.
        # "-payg" opts back into the pay-as-you-go image (auto-registered, no regcode needed); "-byos" is still
        # accepted, now a no-op, for a lab file that already names it explicitly.
        byos = has_licensing_choice and suffix != "-payg"
        if byos:
            label += " BYOS"
        try:
            kwargs = {"byos": True} if byos else {}
            image = picker(suse_catalogue.active_images("amazon", self.region), arch_suffix,
                           major=major, minor=minor, **kwargs)
        except (OSError, ValueError) as exc:
            die("could not read SUSE's public cloud image list for AWS region '{}' to resolve SOURCE_IMAGE "
                "'{}': {}".format(self.region, name, exc))
        if not image.get("id"):
            die("SUSE publishes no {}{}{} {} image in AWS region '{}' — name an AMI ID in SOURCE_IMAGE "
                "instead".format("" if byos else "plain ", label, " " + str(major) if major else "", arch,
                                 self.region))
        return self._log_resolved(name, image["id"], image.get("name", ""))

    def _log_resolved(self, name: str, image_id: str, described: str) -> str:
        """Log which image `name` resolved to, and return `image_id`. One line per resolution, so a lab run records
        the exact AMI it launched from even though the lab definition names only a product."""
        if image_id:
            _lc.log("- SOURCE_IMAGE '{}' is {} ({}) in {}".format(name, image_id, described, self.region))
        return image_id

    def disable_source_dest_check(self, vm_name):
        """
        VMBackend.disable_source_dest_check() override — EC2's own
        SourceDestCheck instance attribute. Best-effort: a vm_name that
        doesn't currently resolve to a live instance is a silent no-op
        (mirrors this project's other best-effort teardown/setup-adjacent
        cloud calls), not a die() — this is a site gateway's own
        maintenance step, not a hard provisioning dependency for the node
        actually being created.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return
        instance_id = instance.get("InstanceId")
        if not instance_id:
            return
        self._aws("ec2", "modify-instance-attribute", "--instance-id", instance_id,
                   "--no-source-dest-check")
        log("- Disabled source/dest check on '{}' ({}) — required for it to forward traffic "
            "for other nodes in its site".format(vm_name, instance_id))

    def secondary_ips(self, vm_name):
        """The secondary private IPs on VM `vm_name`'s primary network interface ([] when the VM does not exist)."""
        instance = self._find_instance(vm_name) or {}
        enis = sorted(instance.get("NetworkInterfaces") or [],
                      key=lambda e: (e.get("Attachment") or {}).get("DeviceIndex", 0))
        if not enis:
            return []
        return [a["PrivateIpAddress"] for a in enis[0].get("PrivateIpAddresses", [])
                if not a.get("Primary") and a.get("PrivateIpAddress")]

    def free_private_ip(self):
        """
        An address of self.subnet_id that no network interface uses, counting down from the top of the subnet (AWS
        reserves the first four and the last). Dies without a configured subnet.
        """
        import ipaddress
        cidr = self.get_subnet_cidr() or die("backend 'aws': picking a free address needs AWS_SUBNET_ID")
        result = self._aws("ec2", "describe-network-interfaces", "--filters", "Name=subnet-id,Values={}".format(
            self.subnet_id))
        used = {a.get("PrivateIpAddress") for eni in (result or {}).get("NetworkInterfaces", [])
                for a in eni.get("PrivateIpAddresses", [])}
        hosts = list(ipaddress.ip_network(cidr).hosts())
        for addr in reversed(hosts[3:]):
            if str(addr) not in used:
                return str(addr)
        die("backend 'aws': subnet {} has no free address".format(cidr))

    def assign_secondary_ip(self, vm_name, ip=""):
        """
        Register a secondary private IP on VM `vm_name`'s primary network interface and return it: `ip` when given, else
        one AWS picks from the subnet. Idempotent: an IP already registered there is returned unchanged. The VPC routes
        a secondary IP only to that interface, so it serves as a fixed address (e.g. a cluster VIP) that does not move to
        another instance.
        """
        current = self.secondary_ips(vm_name)
        if ip and ip in current:
            return ip
        if not ip and current:
            return current[0]
        instance = self._find_instance(vm_name) or die("VM '{}' not found on AWS".format(vm_name))
        enis = sorted(instance.get("NetworkInterfaces") or [],
                      key=lambda e: (e.get("Attachment") or {}).get("DeviceIndex", 0))
        if not enis:
            die("VM '{}' has no network interface".format(vm_name))
        args = ["ec2", "assign-private-ip-addresses", "--network-interface-id", enis[0]["NetworkInterfaceId"]]
        args += ["--private-ip-addresses", ip] if ip else ["--secondary-private-ip-address-count", "1"]
        result = self._aws(*args)
        assigned = [a.get("PrivateIpAddress") for a in (result or {}).get("AssignedPrivateIpAddresses", [])]
        ip = ip or next((a for a in assigned if a), "")
        if not ip:
            die("AWS assigned no secondary IP to '{}'".format(vm_name))
        log("- Registered {} on '{}'".format(ip, vm_name))
        return ip

    def allow_internal_traffic(self):
        """
        Allow all traffic between the instances in self.security_group_id (an ingress rule whose source is the group
        itself). No-op without a configured security group; AWS's default security group already has this rule.
        """
        if not self.security_group_id:
            return
        sg_result = self._aws("ec2", "describe-security-groups", "--group-ids", self.security_group_id)
        for perm in ((sg_result or {}).get("SecurityGroups") or [{}])[0].get("IpPermissions", []):
            if perm.get("IpProtocol") == "-1" and any(
                    g.get("GroupId") == self.security_group_id for g in perm.get("UserIdGroupPairs", [])):
                return
        log("- Allowing all traffic between the instances of security group {}".format(self.security_group_id))
        self._aws("ec2", "authorize-security-group-ingress", "--group-id", self.security_group_id,
                  "--protocol", "-1", "--source-group", self.security_group_id)

    def _ensure_internet_gateway(self):
        """
        Serialise the internet gateway ensure step across the threads of a --parallel run, then do it:
        _ensure_internet_gateway_locked() is a look-up followed by a create, and N workers would otherwise each
        find it absent.
        """
        with shared_resource_lock(self, "gateway"):
            return self._ensure_internet_gateway_locked()

    def _ensure_internet_gateway_locked(self):
        """
        Ensure the subnet's VPC has a route to the internet. If no Internet Gateway is attached, create and attach one and
        add the route table's 0.0.0.0/0 route. The method does nothing if self.subnet_id is not set or a working IGW route
        already exists, so a second IGW is never created.

        A VPC without an attached Internet Gateway gives an instance a public IP that cannot be reached. The address is
        assigned, but no route exists for traffic to arrive by, and the symptom is a silent timeout from outside. Security
        groups and network ACLs are not evaluated in that case. This method adds the route, and
        _ensure_security_group_access() opens the ports. Both are needed.
        """
        if not self.subnet_id:
            return
        subnet_result = self._aws("ec2", "describe-subnets", "--subnet-ids", self.subnet_id)
        subnets = (subnet_result or {}).get("Subnets") or []
        if not subnets:
            die("backend 'aws': subnet '{}' not found — check AWS_SUBNET_ID".format(self.subnet_id))
        vpc_id = subnets[0]["VpcId"]

        igw_result = self._aws("ec2", "describe-internet-gateways",
                                "--filters", "Name=attachment.vpc-id,Values={}".format(vpc_id))
        igws = (igw_result or {}).get("InternetGateways") or []
        if igws:
            igw_id = igws[0]["InternetGatewayId"]
        else:
            log("- No Internet Gateway attached to VPC {} — creating one".format(vpc_id))
            create_result = self._aws("ec2", "create-internet-gateway")
            igw_id = create_result["InternetGateway"]["InternetGatewayId"]
            self._aws("ec2", "attach-internet-gateway", "--internet-gateway-id", igw_id, "--vpc-id", vpc_id)

        rt_result = self._aws("ec2", "describe-route-tables",
                               "--filters", "Name=association.subnet-id,Values={}".format(self.subnet_id))
        route_tables = (rt_result or {}).get("RouteTables") or []
        if not route_tables:
            # No explicit per-subnet association -> falls back to the VPC's
            # own main route table, same as AWS itself does.
            rt_result = self._aws("ec2", "describe-route-tables", "--filters",
                                   "Name=vpc-id,Values={}".format(vpc_id), "Name=association.main,Values=true")
            route_tables = (rt_result or {}).get("RouteTables") or []
        if not route_tables:
            die("backend 'aws': could not find a route table for subnet '{}' (VPC {})".format(
                self.subnet_id, vpc_id))
        rt_id = route_tables[0]["RouteTableId"]

        has_default_route = any(
            r.get("DestinationCidrBlock") == "0.0.0.0/0" for r in route_tables[0].get("Routes", []))
        if not has_default_route:
            log("- Adding a 0.0.0.0/0 route to Internet Gateway {} on route table {}".format(igw_id, rt_id))
            self._aws("ec2", "create-route", "--route-table-id", rt_id,
                       "--destination-cidr-block", "0.0.0.0/0", "--gateway-id", igw_id)

    def places(self) -> list:
        """VMBackend.places() override: the regions enabled for this account, by name ("eu-central-1")."""
        found = self._aws("ec2", "describe-regions") or {}
        return [str(region["RegionName"]) for region in found.get("Regions") or [] if region.get("RegionName")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", open_ports=None,
        nested_virtualization="", data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        if len(data_disks or []) > len(self.DATA_DISK_DEVICES):
            die("VM '{}': extra_disks lists {} disks, and backend 'aws' attaches at most {} to one instance".format(
                vm_name, len(data_disks), len(self.DATA_DISK_DEVICES)))
        self._ensure_internet_gateway()
        self._ensure_security_group_access(open_ports)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_instance_type() and uses
        # the given EC2 instance type name verbatim.
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem, vm_name)
        if self.arch and self.instance_arch(instance_type) != self.arch:
            die("VM '{}': VM_ARCH is '{}' but cloud_instance_type '{}' is an {} instance type — make the two "
                "agree, or remove one".format(vm_name, self.arch, instance_type, self.instance_arch(instance_type)))

        # nested_virtualization: opt-in, off by default. Dies here, before run-instances, when the
        # resolved instance type is not in the nested-virtualization family list, rather than letting
        # AWS reject the launch with a less actionable error. See this class's docstring for what the
        # flag enables.
        nested_virt_enabled = str(nested_virtualization).lower() == "true"
        if nested_virt_enabled:
            family = instance_type.split(".")[0].lower()
            if family not in self._NESTED_VIRT_SUPPORTED_FAMILIES:
                die("backend 'aws': nested_virtualization is 'true' but instance type '{}' "
                    "(family '{}') doesn't support it — AWS's own current supported-family list "
                    "is: {}. Set cloud_instance_type to one of those (e.g. \"m8id.8xlarge\") "
                    "explicitly; this backend's own default T3 family never supports nested "
                    "virtualization.".format(
                        instance_type, family, ", ".join(sorted(self._NESTED_VIRT_SUPPORTED_FAMILIES))))

        iso_image = self.resolve_image_name(iso_image, instance_type=instance_type)
        image_result = self._aws("ec2", "describe-images", "--image-ids", iso_image)
        images = (image_result or {}).get("Images", [])
        if not images:
            die("AMI '{}' not found for VM '{}' — check SOURCE_IMAGE and AWS_REGION".format(iso_image, vm_name))
        root_device = images[0].get("RootDeviceName", "/dev/xvda")

        # Raise vm_dsk_gb to the AMI's minimum root volume size when the requested size is smaller.
        # AWS rejects a smaller volume with InvalidBlockDeviceMapping. This is the one place that knows
        # the AMI's minimum, so it covers every caller, including ensure_cloud_dns_vm().
        for bdm in images[0].get("BlockDeviceMappings", []):
            if bdm.get("DeviceName") == root_device:
                ami_min_gb = (bdm.get("Ebs") or {}).get("VolumeSize")
                if ami_min_gb and int(vm_dsk_gb) < ami_min_gb:
                    log("- VM_DSK is {} GiB but AMI '{}' needs at least {} GiB — raising to {} GiB "
                        "(a smaller volume would fail at instance launch)".format(
                            vm_dsk_gb, iso_image, ami_min_gb, ami_min_gb))
                    vm_dsk_gb = ami_min_gb
                break

        args = [
            "ec2", "run-instances",
            "--image-id", iso_image,
            "--instance-type", instance_type,
            # The installed aws CLI takes --count, not the --min-count/--max-count pair; run-instances
            # help lists only --count.
            "--count", "1",
            "--user-data", self._user_data_by_vm.get(vm_name, ""),
            "--block-device-mappings",
            json.dumps(self._block_device_mappings(root_device, vm_dsk_gb, data_disks)),
            "--tag-specifications",
            "ResourceType=instance,Tags=[{{Key=Name,Value={}}}]".format(vm_name),
        ]
        if self.subnet_id:
            # Always pass --associate-public-ip-address when a subnet is given. A subnet with
            # MapPublicIpOnLaunch=false would otherwise create a private-IP-only instance, which the
            # SSH-based access model every backend assumes cannot reach.
            args += ["--subnet-id", self.subnet_id, "--associate-public-ip-address"]
        if self.security_group_id:
            args += ["--security-group-ids", self.security_group_id]
        if self.key_name:
            args += ["--key-name", self.key_name]
        if nested_virt_enabled:
            # The exact, documented flag (docs.aws.amazon.com/AWSEC2/latest/UserGuide/
            # amazon-ec2-nested-virtualization.html's own "AWS CLI" example) — not a guess.
            args += ["--cpu-options", "NestedVirtualization=enabled"]

        log("Creating VM '{}' on AWS EC2 (instance_type={}{})".format(
            vm_name, instance_type, ", nested virtualization enabled" if nested_virt_enabled else ""))
        try:
            run_result = self._aws(*args)
        except RuntimeError as e:
            die(marketplace_optin_message(iso_image, vm_name, str(e)) or str(e))

        # Cache the exact InstanceId returned by run-instances. Finding the instance again by its
        # Name tag can return a different instance when an older one with the same name still exists.
        # Later lookups for this vm_name within this backend instance (get_ip(), vm_exists(), ...)
        # target this exact instance. See _find_instance()'s docstring.
        new_instances = (run_result or {}).get("Instances", [])
        if new_instances:
            self._instance_id_by_vm[vm_name] = new_instances[0].get("InstanceId")

        # RunInstances returns the instance, but its IP fields are empty while the state is still
        # pending, so get_ip() polling is required. See create_vm()'s return-value contract on
        # VMBackend.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking logic. EC2 has no
        "cluster capacity" concept the way libvirt/Harvester do — a real constraint would be this
        account's own per-region vCPU service quota, not queried here (a real follow-up, not
        implemented — see HetznerBackend.host_resources()'s identical reasoning). Returns a large
        constant so an "aws" node is never wrongly treated as out of capacity.
        """
        return 9999, 999999, 999999
