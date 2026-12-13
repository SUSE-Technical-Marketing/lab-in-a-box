#!/usr/bin/env python3
# Part of lab-in-a-box — the Exoscale VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_exoscale.py — ExoscaleBackend, the VMBackend of Exoscale (backend "exoscale" in a lab definition).
"""


import json
import os
import re
import subprocess
import time
from pathlib import Path

import cloud_prices
import primary
from lab_creation import _RED, _YELLOW, _RESET, log, die
from backend_base import (
    _parse_sku_table, _poll_for_ip, _cloud_no_mac, guest_private_ip, guest_subnet_cidr, _cloud_reachable_for_keep,
    _cloud_no_ip, parse_open_ports, _gce_name, VMBackend, data_disk_name,
)


class ExoscaleBackend(VMBackend):
    """
    Talks to Exoscale by running the `exo` CLI (`exo compute instance ...`). This follows the convention
    AWSBackend, GCPBackend and AlibabaBackend use. Exoscale's IAM-key request signing is proprietary, so the CLI
    handles it.

    Auth: EXOSCALE_API_KEY and EXOSCALE_API_SECRET are passed as environment variables to the exo subprocess only,
    and are never written to disk. This is exo's non-interactive auth method, so no config profile is needed.
    EXOSCALE_ZONE (e.g. "ch-gva-2", "de-fra-1", "at-vie-1") is required. Exoscale is always zone-scoped.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend only
    consumes them:

      - config_method: only "cloud-init". It is passed to `exo compute instance create --cloud-init <file>`
        pointing at the generated cloud-init file. The CLI reads and encodes the file.
      - SOURCE_IMAGE must be an Exoscale template ID or name the operator can access. It is not a qcow2 or ISO filename.
      - vm_cpu and vm_mem are matched to the smallest sufficient fixed instance-type in
        ExoscaleBackend.INSTANCE_TYPES, which follows Exoscale's "standard.<size>" naming.
      - vm_dsk_gb maps directly to --disk-size.
      - MAC addresses are not a customer-assignable concept on Exoscale.
    """

    NAME = "exoscale"
    CLOUD = True

    PLACE_SETTING = "EXOSCALE_ZONE"
    PLACE_PER_NODE = True

    # Smallest-to-largest by (cores, memory_gb), following Exoscale's standard family naming.
    # Used only when EXOSCALE_INSTANCE_TYPES is not set. resolve() and the README's Compute
    # backends table give the override and the catalog URL.
    INSTANCE_TYPES = [
        ("standard.tiny", 1, 1), ("standard.small", 1, 2), ("standard.medium", 2, 4),
        ("standard.large", 4, 8), ("standard.extra-large", 4, 16),
    ]

    def __init__(self, api_key, api_secret, zone, instance_types=None, vm_img_loc=None, lab_setup_path=None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.zone = zone
        self.instance_types = instance_types  # EXOSCALE_INSTANCE_TYPES override, or None -> INSTANCE_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._userdata_path_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        api_key = config.get("EXOSCALE_API_KEY")
        api_secret = config.get("EXOSCALE_API_SECRET")
        zone = config.get("EXOSCALE_ZONE")
        missing = [k for k, v in (("EXOSCALE_API_KEY", api_key), ("EXOSCALE_API_SECRET", api_secret),
                                   ("EXOSCALE_ZONE", zone)) if not v]
        if missing:
            die("backend 'exoscale' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        # EXOSCALE_INSTANCE_TYPES: optional full override of the built-in INSTANCE_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "standard.tiny:1:1,standard.small:1:2". See
        # _parse_sku_table() for the exact format and the README for Exoscale's current catalog.
        instance_types = _parse_sku_table(config.get("EXOSCALE_INSTANCE_TYPES"), "EXOSCALE_INSTANCE_TYPES")
        return cls(api_key, api_secret, zone, instance_types=instance_types,
                   vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _exo(self, *args, **kwargs):
        """One `exo` CLI invocation, zone/auth applied uniformly. Returns the parsed JSON stdout
        (or None for a command with no output), raises RuntimeError with the real CLI stderr on a
        non-zero exit — mirrors AWSBackend._aws()'s own contract."""
        env = dict(os.environ)
        env["EXOSCALE_API_KEY"] = self.api_key
        env["EXOSCALE_API_SECRET"] = self.api_secret
        cmd = ["exo"] + list(args) + ["--zone", self.zone, "-O", "json"]
        result = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("exo {} failed: {}".format(" ".join(args), result.stderr.strip()))
        return json.loads(result.stdout) if result.stdout.strip() else None

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: a snapshot of an instance is promoted to a template."""
        return True

    def image_import_supported(self) -> bool:
        """VMBackend.image_import_supported() override: a template can be registered from a URL."""
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this account's own template of that name."""
        try:
            listed = self._exo("compute", "instance-template", "list", "--visibility", "private") or []
        except RuntimeError:
            return ""
        rows = listed if isinstance(listed, list) else listed.get("templates") or []
        found = [t for t in rows if t.get("name") == name]
        return str(found[0].get("id") or "") if found else ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: snapshot this instance, then promote that snapshot to a template.

        Exoscale keeps the two apart: a snapshot belongs to the instance it came from and cannot start a new one,
        while a template can. Promoting is what makes the result reusable.
        """
        snapshot = self._exo("compute", "instance", "snapshot", "create", vm_name)
        snapshot_id = str((snapshot or {}).get("id") or "")
        if not snapshot_id:
            die("Exoscale returned no snapshot id for '{}'".format(vm_name))
        promoted = self._exo("compute", "instance-snapshot", "promote", snapshot_id,
                             "--template-name", name)
        image_id = str((promoted or {}).get("id") or "")
        if not image_id:
            die("Exoscale returned no template id for '{}'".format(vm_name))
        return image_id

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: register a template Exoscale fetches itself from `source`, an http://
        or https:// URL. Exoscale also requires the disk's MD5 checksum, published beside it as <source>.md5.
        """
        if not str(source).startswith(("http://", "https://")):
            die("Exoscale registers a template from a URL it fetches: expected http:// or https://, got "
                "'{}'".format(source))
        registered = self._exo("compute", "instance-template", "register", name,
                               "--url", source, "--checksum", "{}.md5".format(source))
        image_id = str((registered or {}).get("id") or "")
        if not image_id:
            die("Exoscale returned no template id for '{}'".format(name))
        return image_id

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("ExoscaleBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_instance(self, vm_name):
        result = self._exo("compute", "instance", "list") or []
        return next((i for i in result if i.get("name") == vm_name), None)

    def _pick_instance_type(self, vm_cpu, vm_mem_mb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.instance_types or self.INSTANCE_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("ExoscaleBackend has no known instance-type big enough for VM '{}' ({} vCPU / {} MiB) "
            "— extend ExoscaleBackend.INSTANCE_TYPES or set EXOSCALE_INSTANCE_TYPES in "
            "/etc/lab_creation.cfg".format(vm_name, vm_cpu, vm_mem_mb))

    # extra_disks are Block Storage volumes, of the one kind Exoscale has, so a disk's class and IOPS are not read.
    DATA_DISKS = True

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: one unknown line per disk, like hourly_cost()."""
        return [cloud_prices.line(cloud_prices.DISK, "Block Storage volume, {} GiB".format(disk["size"]),
                                  note="Exoscale documents no price API") for disk in data_disks or []]

    def _data_volume_names(self, vm_name) -> list:
        """The names of the Block Storage volumes create_vm() made for `vm_name`'s extra disks that still exist."""
        prefix = data_disk_name(vm_name, 1)[:-1]
        return sorted(str(volume.get("name")) for volume in self._exo("compute", "block-storage", "list") or []
                      if str(volume.get("name") or "").startswith(prefix)
                      and str(volume["name"])[len(prefix):].isdigit())

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """VMBackend.hourly_cost() override: one unknown line, since Exoscale documents no price API."""
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem_mb, "cost estimate")
        return [cloud_prices.line(cloud_prices.COMPUTE, instance_type, note="Exoscale documents no price API")]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IP from the instance-list entry's "public-ip" field, as printed by exo's JSON output. Returns None
        if the instance does not exist or has no public IP yet, for example a private-network-only instance or one still
        starting.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        return instance.get("public-ip") or None

    def list_used_macs(self):
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        instance = self._find_instance(vm_name)
        state = (instance or {}).get("state")
        if not instance or state != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on Exoscale (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        if not self.vm_exists(vm_name):
            die("Exoscale instance '{}' not found — cannot reboot".format(vm_name))
        try:
            self._exo("compute", "instance", "reboot", vm_name, "-f")
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance or {}).get("state", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        try:
            self._exo("compute", "instance", "start", vm_name)
        except RuntimeError as e:
            die(str(e))

    def stop_vm(self, vm_name):
        try:
            self._exo("compute", "instance", "stop", vm_name, "--force")
        except RuntimeError as e:
            die(str(e))

    def stop_billing_note(self):
        return ("Exoscale: a stopped instance is billed for the storage it keeps, not for its compute. Its "
                "public address is released unless it is an Elastic IP, so it comes back different, which is why "
                "starting re-registers the lab's DNS.")

    def open_vm_ports(self, vm_name, ports):
        """
        Create a per-VM security group (lab-<vm>) with one ingress rule per port from anywhere, and attach it to the
        instance. Exoscale's default security group allows no inbound traffic. Existing rules or attachments are left alone.
        """
        if not ports:
            return
        name = _gce_name(vm_name.split(".")[0])
        try:
            groups = self._exo("compute", "security-group", "list") or []
            if not any(g.get("name") == name for g in groups):
                self._exo("compute", "security-group", "create", name)
        except RuntimeError as e:
            die(str(e))
        for port, proto in parse_open_ports(ports):
            try:
                self._exo("compute", "security-group", "rule", "add", name, "--flow", "ingress",
                          "--protocol", proto, "--port", str(port), "--network", "0.0.0.0/0")
            except RuntimeError as e:
                if "already" not in str(e).lower() and "duplicate" not in str(e).lower():
                    die(str(e))
        try:
            self._exo("compute", "instance", "security-group", "add", vm_name, name)
        except RuntimeError as e:
            if "already" not in str(e).lower():
                die(str(e))


    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — asked of the guest itself (guest_private_ip()). An Exoscale instance's
        private address is a lease on a Private Network (the network object carries start-ip/end-ip/netmask and its
        leases, the instance carries none), and a Private Network is not something this project attaches, so the
        address the instance actually holds is the one the guest reports. None when the guest cannot be asked.
        """
        host = self.get_ip(vm_name)
        return (guest_private_ip(host) or None) if host else None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the prefix on the guest's own primary interface
        (guest_subnet_cidr()). Exoscale publishes no CIDR field at all: a Private Network states a netmask and an
        address range, which would have to be recombined, and only for a network this project does not create. None
        when `vm_name` is not given or the guest cannot be asked.
        """
        if not vm_name:
            return None
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None
    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        try:
            if self.vm_exists(vm_name):
                self._exo("compute", "instance", "delete", vm_name, "-f")
            for name in self._data_volume_names(vm_name):
                self._exo("compute", "block-storage", "delete", name, "-f")
        except RuntimeError as e:
            die(str(e))

    def public_images(self) -> list:
        """VMBackend.public_images() override: Exoscale's public templates in this zone, by template ID."""
        listed = self._exo("compute", "instance-template", "list", "--visibility", "public") or []
        return [{"id": str(i.get("id") or ""), "name": str(i.get("name") or ""), "arch": ""}
                for i in listed if i.get("id")]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'exoscale' backend — set it to a real "
                "Exoscale template ID/name".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Just validates the file exists — `exo`'s own `--cloud-init` flag reads the file path
        directly at create time, no stash/encode step needed (unlike Alibaba's Base64 requirement
        or Scaleway's separate PATCH call)."""
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._userdata_path_by_vm[vm_name] = str(userdata_path)

    def places(self) -> list:
        """VMBackend.places() override: Exoscale's zones, by name ("de-fra-1")."""
        return [str(zone["name"]) for zone in self._exo("zone") or [] if zone.get("name")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", open_ports=None, data_disks=None,
        **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_instance_type() and uses
        # the given Exoscale instance-type name verbatim.
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem, vm_name)
        userdata_path = self._userdata_path_by_vm.get(vm_name)

        log("Creating VM '{}' on Exoscale (instance-type={})".format(vm_name, instance_type))
        args = [
            "compute", "instance", "create", vm_name,
            "--template", iso_image,
            "--instance-type", instance_type,
            "--disk-size", str(int(vm_dsk_gb)),
        ]
        if userdata_path:
            args += ["--cloud-init", userdata_path]
        try:
            self._exo(*args)
            # extra_disks: one Block Storage volume each, created empty and attached to the instance.
            for number, disk in enumerate(data_disks or [], 1):
                name = data_disk_name(vm_name, number)
                self._exo("compute", "block-storage", "create", name, "--size", str(disk["size"]))
                self._exo("compute", "block-storage", "attach", name, vm_name)
        except RuntimeError as e:
            die(str(e))

        # open_ports at create time, for a VM that never reaches setup_vm.py's own open_vm_ports() call: the
        # cloud DNS VM (backends._ensure_cloud_dns_vm(), port 53) and the overlay hub (overlay._create_gateway_vm(),
        # the WireGuard port) are created straight through create_vm(), and on this backend a port is closed until
        # a rule says otherwise. Idempotent, and a no-op when the lab asked for no ports.
        if open_ports:
            self.open_vm_ports(vm_name, open_ports)

        # exo compute instance create is synchronous, but get_ip() still polls, matching AWSBackend.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        return 9999, 999999, 999999
