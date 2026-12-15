#!/usr/bin/env python3
# Part of lab-in-a-box — the Google Cloud VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_gcp.py — GCPBackend, the VMBackend of Google Cloud (backend "gcp" in a lab definition).
"""


import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import cloud_prices
import image_catalogue
import provisioning
import suse_catalogue
from lab_creation import _RED, _YELLOW, _RESET, log, die
import lab_creation as _lc
from backend_base import (
    _poll_for_ip, _cloud_no_mac, RUNNING_STATES, POWERED_OFF_STATES, state_matches, wait_for_power_state,
    _cloud_reachable_for_keep, _cloud_no_ip, parse_open_ports, _gce_name, VMBackend,
)


class GCPBackend(VMBackend):
    """
    Talks to Google Compute Engine by running the `gcloud` CLI (`gcloud compute instances ...`). This
    follows the convention AWSBackend uses for `aws`. GCP request signing is service-account based, so the
    CLI handles it.

    Auth: GCP_SERVICE_ACCOUNT_KEY is the path to a service-account JSON key file. The backend runs
    `gcloud auth activate-service-account --key-file=...` the first time it is resolved. The call is
    idempotent, and gcloud's credential store keeps the activation across invocations. GCP_PROJECT and
    GCP_ZONE are required.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method: only "cloud-init", passed as `--metadata-from-file user-data=<path>`. It points at
        the cloud-init file prepare_cloud_init() generates, so no copy or upload step is needed.
      - SOURCE_IMAGE: must be a GCE image name the operator can access, such as "debian-12" or a custom image.
        The backend does not build or import images. GCP_IMAGE_PROJECT is optional and names the project that
        owns the image when it is not GCP_PROJECT (e.g. "debian-cloud" for Google's public Debian images).
        When omitted, GCP_PROJECT is assumed to own the image.
      - vm_cpu and vm_mem: GCP supports custom machine types (`e2-custom-<cpu>-<mem_mb>`). The backend builds
        one from vm_cpu and vm_mem instead of picking from a table. GCE requires memory in 256 MB multiples,
        so the memory is rounded up. An even vCPU count above 1 is required, so the vCPU count is rounded up to
        the next even number. See _normalize_custom_shape().
      - vm_dsk_gb maps directly to `--boot-disk-size`, as in AWSBackend.
      - Networking: GCP_NETWORK and GCP_SUBNET are optional. When omitted, gcloud uses the project's "default"
        auto-mode VPC.
      - MAC addresses: GCE does not allow a custom MAC on its VirtIO NIC. The backend has no MAC concept, as on
        every cloud backend.
    """

    NAME = "gcp"
    CLOUD = True

    PLACE_SETTING = "GCP_ZONE"

    def __init__(self, project, zone, service_account_key=None, image_project=None, network=None,
                 subnet=None, vm_img_loc=None, lab_setup_path=None):
        self.project = project
        self.zone = zone
        self.service_account_key = service_account_key
        self.image_project = image_project
        self.network = network
        self.subnet = subnet
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        project = config.get("GCP_PROJECT")
        zone = config.get("GCP_ZONE")
        if not project or not zone:
            die("backend 'gcp' requires both GCP_PROJECT and GCP_ZONE to be set in "
                "/etc/lab_creation.cfg (VM '{}')".format(vm_name))
        service_account_key = config.get("GCP_SERVICE_ACCOUNT_KEY")
        if service_account_key:
            result = subprocess.run(
                ["gcloud", "auth", "activate-service-account", "--key-file", service_account_key],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True,
            )
            if result.returncode != 0:
                die("gcloud auth activate-service-account failed: {}".format(result.stderr.strip()))
        return cls(project, zone, service_account_key=service_account_key,
                   image_project=config.get("GCP_IMAGE_PROJECT"), network=config.get("GCP_NETWORK"),
                   subnet=config.get("GCP_SUBNET"), vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _gcloud(self, *args, **kwargs):
        """One `gcloud` CLI invocation, project applied uniformly. Returns the parsed JSON stdout
        (or None for no output), raises RuntimeError with the real CLI stderr on a non-zero exit —
        same contract as HetznerBackend._api()/AWSBackend._aws()."""
        cmd = ["gcloud"] + list(args) + ["--project", self.project, "--format", "json", "--quiet"]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("gcloud {} failed: {}".format(" ".join(args), result.stderr.strip()))
        return json.loads(result.stdout) if result.stdout.strip() else None

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: an image is created from an instance's own boot disk."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: `gcloud compute images create --source-uri` registers a raw
        disk straight out of Cloud Storage, so no separate migration service is involved.
        """
        return True

    def find_image(self, name: str) -> str:
        """
        VMBackend.find_image() override: this project's own image of that name, by asking for it directly.

        Describing it rather than listing is deliberate: `gcloud compute images list` also returns the public
        images of Google's own projects, and this must only ever answer about an image in this project.
        """
        try:
            found = self._gcloud("compute", "images", "describe", name)
        except RuntimeError:
            return ""
        return str((found or {}).get("name") or "")

    def _boot_disk(self, instance: dict) -> str:
        """The name of `instance`'s boot disk, read off the instance rather than assumed from its name."""
        for disk in instance.get("disks") or []:
            if disk.get("boot") or not disk.get("deviceName"):
                return str(disk.get("source") or "").rstrip("/").rsplit("/", 1)[-1]
        return ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: an image of this VM's boot disk.

        The instance is stopped first and started again afterwards. GCE refuses an image of a disk attached to a
        running instance unless --force is passed, and --force captures the disk as it happens to be at that
        moment: a product worth keeping an image of is usually one with a database on it, and an image that has
        to repair itself on first boot is worth less than the interruption. This is the same trade AWS makes by
        rebooting the instance during create-image.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("no GCP instance for VM '{}' to make an image from".format(vm_name))
        disk = self._boot_disk(instance)
        if not disk:
            die("could not tell which disk of VM '{}' is its boot disk".format(vm_name))
        zone = str(instance.get("zone") or "").rstrip("/").rsplit("/", 1)[-1] or self.zone
        was_running = state_matches(self.vm_state(vm_name), RUNNING_STATES)
        if was_running:
            log("  - stopping {} so its disk is captured consistently".format(vm_name))
            self.stop_vm(vm_name)
            wait_for_power_state(self, vm_name, POWERED_OFF_STATES)
        try:
            created = self._gcloud("compute", "images", "create", name,
                                   "--source-disk", disk, "--source-disk-zone", zone,
                                   "--labels", "lab-in-a-box={}".format(name),
                                   "--description", "Built by lab-in-a-box from {}".format(vm_name))
        finally:
            if was_running:
                log("  - starting {} again".format(vm_name))
                self.start_vm(vm_name)
        image = str((created or {}).get("name") or "")
        if not image:
            die("gcloud compute images create returned no image for '{}'".format(vm_name))
        return image

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: register a raw disk already in Cloud Storage as an image. `source` is
        its gs:// URI, and GCE requires the disk to be a gzip-compressed tarball whose name ends in .tar.gz,
        containing the raw disk.
        """
        if not str(source).startswith("gs://") or not str(source).endswith(".tar.gz"):
            die("GCP registers a raw disk from Cloud Storage: expected a gs://... .tar.gz source, got "
                "'{}'".format(source))
        created = self._gcloud("compute", "images", "create", name, "--source-uri", source,
                               "--labels", "lab-in-a-box={}".format(name))
        image = str((created or {}).get("name") or "")
        if not image:
            die("gcloud compute images create returned no image for '{}'".format(name))
        return image

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("GCPBackend only supports config_method=\"cloud-init\" (got '{}') for VM '{}'".format(
                config_method or "<empty>", vm_name))

    def _find_instance(self, vm_name):
        result = self._gcloud("compute", "instances", "list", "--filter", "name={}".format(vm_name))
        instances = result or []
        return instances[0] if instances else None

    @staticmethod
    def _normalize_custom_shape(vm_cpu, vm_mem_mb):
        """
        Round a requested (vCPU, memory) pair to GCE's custom machine-type constraints: memory in exact 256 MB multiples,
        and an even vCPU count above 1. Both values are rounded up, so the VM is never smaller than requested. Lab JSON
        values that do not follow GCP's rules are accepted.
        """
        cpu = int(vm_cpu)
        if cpu > 1 and cpu % 2 != 0:
            cpu += 1
        mem_mb = int(vm_mem_mb)
        if mem_mb % 256 != 0:
            mem_mb += 256 - (mem_mb % 256)
        return cpu, mem_mb

    def _access_token(self):
        """An OAuth access token of the active gcloud account. Raises RuntimeError when gcloud gives none."""
        result = subprocess.run(["gcloud", "auth", "print-access-token"], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("gcloud auth print-access-token failed: {}".format(result.stderr.strip()))
        return result.stdout.strip()

    # The persistent disk type of each class of storage a lab asks for, the class of an extra disk that names none,
    # and the one type gcp_unit_prices() reads a price for, which is also what a boot disk of no class is priced as.
    SYSTEM_DISK_CLASSES = {"standard": "pd-standard", "ssd": "pd-balanced", "fast": "pd-ssd"}
    DATA_DISKS = True
    DATA_DISK_CLASS = "ssd"
    PRICED_DISK_TYPE = "pd-balanced"

    def _disk_args(self, vm_dsk_gb, data_disks) -> list:
        """
        The `instances create` arguments for the disks of one VM: the boot disk's size, and its type when the lab
        asks for a class of storage, then one empty disk per entry of `data_disks` (see data_disks_of()), deleted
        with the instance and named "data<N>" inside it.
        """
        args = ["--boot-disk-size", "{}GB".format(int(vm_dsk_gb))]
        if self.disk_type in self.SYSTEM_DISK_CLASSES:
            args += ["--boot-disk-type", self.SYSTEM_DISK_CLASSES[self.disk_type]]
        for number, disk in enumerate(data_disks or [], 1):
            args += ["--create-disk", "size={}GB,type={},auto-delete=yes,device-name=data{}".format(
                disk["size"], self._data_disk_type(disk), number)]
        return args

    def _data_disk_type(self, disk) -> str:
        """The persistent disk type of one data_disks entry: that of its class, of DATA_DISK_CLASS without one."""
        return self.SYSTEM_DISK_CLASSES.get(disk["type"], self.SYSTEM_DISK_CLASSES[self.DATA_DISK_CLASS])

    def _unit_price(self, name):
        """The (price per hour, currency) of one unit of `name` ("core", "ram", "disk", "address") in this region."""
        region = self._region()
        prices = cloud_prices.cached(
            ("gcp-prices", region),
            lambda: cloud_prices.gcp_unit_prices(cloud_prices.gcp_skus(self._access_token()), region))
        return cloud_prices.gcp_unit_price(prices, name, region)

    def _disk_cost_line(self, size_gb, disk_type) -> dict:
        """The cost line of one persistent disk of `disk_type`; unknown for a type other than PRICED_DISK_TYPE."""
        def disk():
            if disk_type != self.PRICED_DISK_TYPE:
                raise LookupError("only {} is priced here, not {}".format(self.PRICED_DISK_TYPE, disk_type))
            rate, currency = self._unit_price("disk")
            return rate * int(size_gb), currency

        return cloud_prices.priced(
            cloud_prices.DISK, "{} persistent disk, {} GiB".format(disk_type[len("pd-"):], size_gb), disk)

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: each disk as the persistent disk _disk_args() makes it."""
        return [self._disk_cost_line(disk["size"], self._data_disk_type(disk)) for disk in data_disks or []]

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: on-demand prices from the Cloud Billing Catalog for the E2 custom shape
        create_vm() builds, per vCPU and per GiB of memory, with its boot disk (_disk_cost_line(), a balanced
        persistent disk when the lab names no class) and one external IPv4 address. An explicit cloud_instance_type
        is an unknown compute line: the catalog prices parts, not machine types.
        """
        cpu, mem_mb = self._normalize_custom_shape(vm_cpu, vm_mem_mb)
        machine_type = cloud_instance_type or "e2-custom-{}-{}".format(cpu, mem_mb)
        part = self._unit_price

        def compute():
            if cloud_instance_type:
                raise LookupError("only the E2 custom shape this backend builds is priced, not an explicit "
                                  "machine type")
            (core, currency), (ram, _currency) = part("core"), part("ram")
            return core * cpu + ram * mem_mb / 1024.0, currency

        return [
            cloud_prices.priced(cloud_prices.COMPUTE, machine_type, compute),
            self._disk_cost_line(vm_dsk_gb, self.SYSTEM_DISK_CLASSES.get(self.disk_type, self.PRICED_DISK_TYPE)),
            cloud_prices.priced(cloud_prices.ADDRESS, "external IPv4", lambda: part("address")),
        ]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the external (public) IP of the instance, from networkInterfaces[].accessConfigs[].natIP. Falls back to the
        internal networkIP when the NIC has no external IP. Returns None if the instance does not exist or has no IP yet.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        nics = instance.get("networkInterfaces") or []
        if not nics:
            return None
        access_configs = nics[0].get("accessConfigs") or []
        if access_configs and access_configs[0].get("natIP"):
            return access_configs[0]["natIP"]
        return nics[0].get("networkIP") or None

    def list_used_macs(self):
        """GCE has no customer-assignable MAC-address concept on its standard VirtIO NIC —
        nothing to check a new one against."""
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)  # GCE assigns its own networking — see _cloud_no_mac()'s docstring

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as the other backends': True = keep, False = destroy and recreate."""
        instance = self._find_instance(vm_name)
        status = (instance or {}).get("status")
        if not instance or status != "RUNNING":
            log("  {}KEEP CHECK{} \"{}{}{}\": not RUNNING on GCE (status: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        try:
            self._gcloud("compute", "instances", "reset", vm_name, "--zone", self.zone)
        except RuntimeError as e:
            die(str(e))

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the instance's internal address, networkInterfaces[0].networkIP.
        None when the instance does not exist or reports no interface.
        """
        instance = self._find_instance(vm_name)
        nics = (instance or {}).get("networkInterfaces") or []
        return (nics[0].get("networkIP") or None) if nics else None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the ipCidrRange of the subnetwork the instance's first interface is
        on. The subnetwork is read from the instance rather than from GCP_SUBNET, because an auto-mode VPC assigns
        one per region and the lab need not name it. Falls back to the configured GCP_SUBNET when the instance has
        none to report. None when neither answers.
        """
        subnet_url = ""
        if vm_name:
            instance = self._find_instance(vm_name)
            nics = (instance or {}).get("networkInterfaces") or []
            subnet_url = (nics[0].get("subnetwork") or "") if nics else ""
        subnet = subnet_url.rsplit("/", 1)[-1] if subnet_url else self.subnet
        if not subnet:
            return None
        region = self.zone.rsplit("-", 1)[0]
        try:
            result = self._gcloud("compute", "networks", "subnets", "describe", subnet, "--region", region)
        except RuntimeError as e:
            _lc.warn("could not read GCP subnet '{}' in region '{}': {}".format(subnet, region, e))
            return None
        return (result or {}).get("ipCidrRange") or None

    def disable_source_dest_check(self, vm_name):
        """
        VMBackend.disable_source_dest_check() override — sets canIpForward on an EXISTING instance, which is what
        Compute Engine calls the same filter: without it the instance may send and receive only packets addressed to
        or from itself, so a gateway forwarding for other nodes is dropped before the guest sees the traffic.

        gcloud has no flag for it on `instances update`, so the instance's own configuration is exported, the field
        set, and the result applied with --most-disruptive-allowed-action=REFRESH; Compute Engine lists canIpForward
        among the properties a refresh alone can change, so the instance is not restarted. A VM this project creates
        as a gateway already has it from create_vm(can_ip_forward=True), which leaves this method nothing to do.

        Best effort, like the AWS override: a vm_name that does not resolve to a live instance, or a gcloud that
        refuses, is a warning rather than a die(). This is the gateway's own maintenance step, not a provisioning
        dependency of the node being created.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return
        if instance.get("canIpForward"):
            return
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
            path = tmp.name
        try:
            self._gcloud("compute", "instances", "export", vm_name, "--zone", self.zone, "--destination", path)
            text = Path(path).read_text()
            if re.search(r"^canIpForward:", text, re.M):
                text = re.sub(r"^canIpForward:.*$", "canIpForward: true", text, count=1, flags=re.M)
            else:
                text = "canIpForward: true\n" + text
            Path(path).write_text(text)
            self._gcloud("compute", "instances", "update-from-file", vm_name, "--zone", self.zone,
                         "--source", path, "--most-disruptive-allowed-action", "REFRESH")
        except (RuntimeError, OSError) as e:
            _lc.warn("could not enable IP forwarding on GCP instance '{}': {}".format(vm_name, e))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance or {}).get("status", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        try:
            self._gcloud("compute", "instances", "start", vm_name, "--zone", self.zone)
        except RuntimeError as e:
            die(str(e))

    def stop_vm(self, vm_name):
        try:
            self._gcloud("compute", "instances", "stop", vm_name, "--zone", self.zone)
        except RuntimeError as e:
            die(str(e))

    def stop_billing_note(self):
        return ("Google Cloud: a stopped (TERMINATED) instance costs nothing for its compute; its persistent "
                "disks, images and any reserved static address still do. An ephemeral public address is released, "
                "so it comes back different, which is why starting re-registers the lab's DNS.")

    def open_vm_ports(self, vm_name, ports):
        """
        Create one firewall rule per VM (lab-<vm>), allowing `ports` from anywhere to instances carrying the network tag of
        the same name. The tag is added to the VM.
        """
        if not ports:
            return
        name = _gce_name(vm_name.split(".")[0])
        allow = ",".join("{}:{}".format(proto, port) for port, proto in parse_open_ports(ports))
        try:
            existing = self._gcloud("compute", "firewall-rules", "list", "--filter", "name={}".format(name))
            if existing:
                self._gcloud("compute", "firewall-rules", "update", name, "--allow", allow)
            else:
                self._gcloud("compute", "firewall-rules", "create", name,
                             "--network", self.network or "default", "--direction", "INGRESS",
                             "--allow", allow, "--source-ranges", "0.0.0.0/0", "--target-tags", name)
            self._gcloud("compute", "instances", "add-tags", vm_name, "--zone", self.zone, "--tags", name)
        except RuntimeError as e:
            die(str(e))

    def _region(self):
        """This backend's region, which Compute Engine derives from the zone by dropping its last component."""
        return self.zone.rsplit("-", 1)[0]

    def _address_name(self, vm_name):
        """The name of the reserved address resource belonging to `vm_name` (_gce_name() rules, plus "-ip")."""
        return "{}-ip".format(_gce_name(vm_name.split(".")[0]))

    def ensure_stable_address(self, vm_name):
        """
        VMBackend.ensure_stable_address() override — promote the external address the instance already answers on
        into a reserved address of the same value (`compute addresses create --addresses <ip>`). The instance keeps
        the address it has, so nothing resolving to it changes; it simply stops being released when the instance
        stops.

        When a reservation for this VM exists but holds some other address, the instance is moved onto it by
        replacing its access config, which is the only way Compute Engine lets a running instance change external
        address. The access config is named from the instance's own, since the name is not fixed across the ways an
        instance can be created.
        """
        name, region = self._address_name(vm_name), self._region()
        try:
            reserved = (self._gcloud("compute", "addresses", "describe", name, "--region", region) or {})
        except RuntimeError:
            reserved = {}
        current = self.get_ip(vm_name)

        if reserved.get("address"):
            if reserved["address"] == current:
                return reserved["address"]
            instance = self._find_instance(vm_name) or {}
            nics = instance.get("networkInterfaces") or []
            configs = (nics[0].get("accessConfigs") if nics else None) or []
            config_name = (configs[0].get("name") if configs else None) or "external-nat"
            try:
                if configs:
                    self._gcloud("compute", "instances", "delete-access-config", vm_name,
                                 "--zone", self.zone, "--access-config-name", config_name)
                self._gcloud("compute", "instances", "add-access-config", vm_name, "--zone", self.zone,
                             "--access-config-name", config_name, "--address", reserved["address"])
            except RuntimeError as e:
                die(str(e))
            log("- Moved \"{}{}{}\" onto its reserved address {}".format(
                _RED, vm_name, _RESET, reserved["address"]))
            return reserved["address"]

        if not current:
            die("GCE instance '{}' has no external address to reserve".format(vm_name))
        try:
            self._gcloud("compute", "addresses", "create", name, "--addresses", current, "--region", region)
        except RuntimeError as e:
            die(str(e))
        log("- Reserved address {} for \"{}{}{}\"".format(current, _RED, vm_name, _RESET))
        return current

    def release_stable_address(self, vm_name):
        """
        VMBackend.release_stable_address() override — delete this VM's reserved address resource. A reserved address
        that no instance uses is still billed, so it goes with the instance.
        """
        try:
            self._gcloud("compute", "addresses", "delete", self._address_name(vm_name),
                         "--region", self._region())
        except RuntimeError as e:
            if "was not found" not in str(e) and "not found" not in str(e).lower():
                _lc.warn("could not delete the reserved address of '{}': it stays reserved and billed: {}".format(
                    vm_name, e))

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        # Before the instance: a reserved address outlives it and is billed on its own.
        self.release_stable_address(vm_name)
        if not self.vm_exists(vm_name):
            return  # already gone — idempotent, matches every other backend's delete_vm()
        try:
            self._gcloud("compute", "instances", "delete", vm_name, "--zone", self.zone)
        except RuntimeError as e:
            die(str(e))

    # How the names of the images SUSE publishes on Google Cloud end, per architecture.
    _SUSE_ARCH_SUFFIX = {"x86_64": "-x86-64", "arm64": "-arm64"}

    def resolve_image_name(self, name: str, instance_type: str = "") -> str:
        """
        VMBackend.resolve_image_name() override. A SUSE product name ("sles", "sles16", "sles15.7", "slmicro6.1",
        "leap16", ...) the image catalogue has no Google Cloud image for becomes the newest image of it SUSE
        publishes there, read from the SUSE Public Cloud Information Tracker (libs/suse_catalogue.py) and returned
        as its full resource path, which carries the image's own project.

        SLES and SUSE Linux Micro resolve to the bring-your-own-subscription image, which has no package
        repositories until the node is registered with a registration code; "-payg" after the name asks for the
        pay-as-you-go image instead, where SUSE publishes one. Everything else is VMBackend's own resolution.
        """
        arch = self.arch or self.DEFAULT_ARCH
        product = suse_catalogue.wanted(name)
        if not product or image_catalogue.cloud_image(name, self.NAME, arch):
            return super().resolve_image_name(name, instance_type)
        if product.suffix and not product.licensed:
            die("SOURCE_IMAGE '{}': openSUSE Leap is free and always the same image, so drop '{}'".format(
                name, product.suffix))
        try:
            image = suse_catalogue.newest(suse_catalogue.active_images("google"), product,
                                          self._SUSE_ARCH_SUFFIX.get(arch, "-" + arch))
        except (OSError, ValueError) as exc:
            die("could not read SUSE's public cloud image list for Google Cloud to resolve SOURCE_IMAGE "
                "'{}': {}".format(name, exc))
        if not image.get("name") or not image.get("project"):
            licensing = "" if not product.licensed else " bring-your-own-subscription" if product.byos \
                else " pay-as-you-go"
            die("SOURCE_IMAGE '{}': SUSE publishes no{} {}{} {} image on Google Cloud. Name an image in "
                "SOURCE_IMAGE instead".format(name, licensing, product.label,
                                              " " + str(product.major) if product.major else "", arch))
        path = "projects/{}/global/images/{}".format(image["project"], image["name"])
        _lc.log("- SOURCE_IMAGE '{}' is {} on {}".format(name, path, self.NAME))
        return path

    def public_images(self) -> list:
        """VMBackend.public_images() override: every public image family, as the family's own resource path."""
        arch = {"X86_64": "x86_64", "ARM64": "arm64"}
        families = {}
        for image in self._gcloud("compute", "images", "list") or []:
            link = str(image.get("selfLink") or "")
            if not image.get("family") or "/projects/" not in link:
                continue
            project = link.split("/projects/", 1)[1].split("/", 1)[0]
            path = "projects/{}/global/images/family/{}".format(project, image["family"])
            families[path] = {"id": path, "name": "{} {}".format(image["family"], image.get("description") or ""),
                              "arch": arch.get(str(image.get("architecture") or ""), "")}
        return list(families.values())

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        """No-op beyond validation — SOURCE_IMAGE is a real GCE image name here, not a file to copy
        anywhere (see this class's own docstring)."""
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'gcp' backend — set it to a real GCE "
                "image name (e.g. \"debian-12\")".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Unlike AWS/Hetzner, nothing to stash — create_vm() points --metadata-from-file directly
        at the same cloud-init file this validates exists (matches every other backend's call-
        order assumption: this always runs before create_vm(), see setup_vm.py's provision_vm())."""
        self._require_cloud_init(config_method, vm_name)
        userdata_path = Path(self.lab_setup_path) / "cloud-init" / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))

    def places(self) -> list:
        """VMBackend.places() override: the zones this project can use that are up, by name ("europe-west3-a")."""
        return [str(zone["name"]) for zone in self._gcloud("compute", "zones", "list") or []
                if zone.get("name") and str(zone.get("status") or "UP") == "UP"]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", open_ports=None,
        can_ip_forward=False, data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Used as the GCE machine-type string
        # verbatim (a predefined type such as n2-standard-4, or a correctly shaped custom one),
        # skipping _normalize_custom_shape().
        if cloud_instance_type:
            machine_type = cloud_instance_type
        else:
            cpu, mem_mb = self._normalize_custom_shape(vm_cpu, vm_mem)
            machine_type = "e2-custom-{}-{}".format(cpu, mem_mb)
        userdata_path = Path(self.lab_setup_path) / "cloud-init" / "{}_user-data".format(vm_name)

        args = [
            "compute", "instances", "create", vm_name,
            "--zone", self.zone,
            "--machine-type", machine_type,
            "--image", iso_image,
            *self._disk_args(vm_dsk_gb, data_disks),
            "--metadata-from-file", "user-data={}".format(userdata_path),
        ]
        # An image named by its full resource path (projects/<project>/global/images/...) carries its own project.
        if self.image_project and not iso_image.startswith("projects/"):
            args += ["--image-project", self.image_project]
        if self.network:
            args += ["--network", self.network]
        if self.subnet:
            args += ["--subnet", self.subnet]
        if can_ip_forward:
            # Compute Engine drops any packet an instance sends or receives that is not addressed to or from the
            # instance itself unless canIpForward is set, which a forwarding gateway needs. Set here rather than
            # afterwards because the create call takes it directly; disable_source_dest_check() is the same change
            # on an instance that already exists.
            args += ["--can-ip-forward"]

        log("Creating VM '{}' on GCP (machine_type={})".format(vm_name, machine_type))
        try:
            self._gcloud(*args)
        except RuntimeError as e:
            die(str(e))

        # open_ports at create time, for a VM that never reaches setup_vm.py's own open_vm_ports() call: the
        # cloud DNS VM (backends._ensure_cloud_dns_vm(), port 53) and the overlay hub (overlay._create_gateway_vm(),
        # the WireGuard port) are created straight through create_vm(), and on this backend a port is closed until
        # a rule says otherwise. Idempotent, and a no-op when the lab asked for no ports.
        if open_ports:
            self.open_vm_ports(vm_name, open_ports)

        # instances create is synchronous, but get_ip() still polls rather than trusting that the
        # IP is already present, matching AWSBackend.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking logic. GCE has no
        "cluster capacity" concept the way libvirt/Harvester do — a real constraint would be this
        project's own per-region quota, not queried here (a real follow-up, not implemented — see
        HetznerBackend/AWSBackend's identical reasoning). Returns a large constant so a "gcp" node
        is never wrongly treated as out of capacity.
        """
        return 9999, 999999, 999999
