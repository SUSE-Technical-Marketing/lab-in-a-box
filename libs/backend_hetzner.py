#!/usr/bin/env python3
# Part of lab-in-a-box — the Hetzner Cloud VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_hetzner.py — HetznerBackend, the VMBackend of Hetzner Cloud (backend "hetzner" in a lab definition).
"""


import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import locations
import cloud_prices
import primary
from lab_creation import _RED, _YELLOW, _RESET, log, die
import lab_creation as _lc
from backend_base import (
    _parse_sku_table, _poll_for_ip, _cloud_no_mac, guest_subnet_cidr, _cloud_reachable_for_keep, _cloud_no_ip,
    _check_or_generate_mac, VMBackend, data_disk_name,
)


class HetznerBackend(VMBackend):
    """
    Talks to the Hetzner Cloud API (https://api.hetzner.cloud/v1) directly over HTTPS from wherever
    this code runs. Hetzner's API is the hypervisor, so there is no separate host to SSH into or
    kubectl. Auth: a Hetzner Cloud API token (HETZNER_TOKEN in lab_creation.cfg), scoped to one Hetzner
    Cloud project. The project is the boundary where the VMs live, as HARVESTER_NAMESPACE is for
    Harvester. The backend uses the stdlib urllib, like the other HTTP backends.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this
    backend only consumes them:

      - config_method: only "cloud-init". Hetzner takes a `user_data` field at server creation, the same
        mechanism HarvesterBackend uses. Ignition and Combustion are not supported.
      - SOURCE_IMAGE: Hetzner has no upload for arbitrary qcow2 or ISO files. SOURCE_IMAGE is either a curated
        system image name (e.g. "ubuntu-24.04") or the numeric ID of a private snapshot the operator
        created beforehand. It is never a qcow2 filename. The backend does not create or upload images.
      - vm_cpu and vm_mem: Hetzner sells fixed (cpu, memory) server_type SKUs (cx22, cx32, cpx31, ...)
        and no custom sizes. create_vm() picks the smallest server_type whose cores and memory meet or
        exceed the request. No new per-node instance-type field is added.
      - vm_dsk_gb: each server_type has a fixed local disk bundled with it, and it cannot be resized at
        creation. The backend does not attach a separate Volume to make up the difference. It exits with a
        clear error if vm_dsk_gb is larger than the chosen server_type's disk.
      - MAC addresses: the Hetzner API has no customer-assigned MAC field. check_or_generate_mac() still
        uses the shared _check_or_generate_mac() helper, so a mymac value is resolved and saved to the lab
        definition like on every backend. The value is never sent to Hetzner or read back from it.
        list_used_macs() always returns an empty list.
    """

    NAME = "hetzner"
    CLOUD = True

    PLACE_SETTING = "HETZNER_LOCATION"
    PLACE_PER_NODE = True

    API_BASE = "https://api.hetzner.cloud/v1"

    # Smallest-to-largest by (cores, memory_gb), covering the shared-vCPU lineup used for
    # typical lab-sized nodes. Used only when HETZNER_SERVER_TYPES is not set. The README's
    # Compute backends table gives the override format and the URL of Hetzner's current lineup.
    SERVER_TYPES = [
        ("cx22", 2, 4), ("cx32", 4, 8), ("cx42", 8, 16), ("cx52", 16, 32),
    ]

    def __init__(self, token, location=None, server_types=None, vm_img_loc=None, lab_setup_path=None):
        self.token = token
        self.location = location  # e.g. "nbg1"/"fsn1"/"hel1"/"ash"/"hil" — None lets Hetzner pick
        self.server_types = server_types  # HETZNER_SERVER_TYPES override, or None -> SERVER_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        token = config.get("HETZNER_TOKEN")
        if not token:
            die("backend 'hetzner' requires HETZNER_TOKEN to be set in /etc/lab_creation.cfg "
                "(VM '{}')".format(vm_name))
        location = config.get("HETZNER_LOCATION") or None
        # HETZNER_SERVER_TYPES: optional full override of the built-in SERVER_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "cx22:2:4,cx32:4:8". See _parse_sku_table() for the
        # exact format and the README for Hetzner's current lineup.
        server_types = _parse_sku_table(config.get("HETZNER_SERVER_TYPES"), "HETZNER_SERVER_TYPES")
        return cls(token, location=location, server_types=server_types,
                   vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _api(self, method, path, body=None):
        """One JSON request against the Hetzner Cloud API. Returns the parsed response body
        (or None for a 204/empty body); raises RuntimeError with the real API error message on
        failure rather than a bare HTTPError, so callers' die() messages stay meaningful."""
        url = "{}{}".format(self.API_BASE, path)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer {}".format(self.token),
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("Hetzner API {} {} failed ({}): {}".format(method, path, e.code, detail))

    # How long an image is waited for, and how often it is asked about.
    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    # Hetzner snapshots carry no name of their own, only a description and labels, so an image this project owns
    # is found by this label rather than by name.
    IMAGE_LABEL = "lab-in-a-box"

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: POST /servers/{id}/actions/create_image makes a snapshot."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: Hetzner has no such operation. Its /images collection is
        read-only, with no POST and no import of any kind, so a disk built elsewhere cannot be registered here.
        A product that can only be delivered as a prebuilt disk cannot run on this backend.
        """
        return False

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: the snapshot labelled with `name`, as the id create_vm() takes."""
        result = self._api("GET", "/images?type=snapshot&status=available&label_selector={}%3D{}".format(
            self.IMAGE_LABEL, name))
        images = (result or {}).get("images") or []
        return str(images[0].get("id") or "") if images else ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: snapshot this VM's disk, labelled so find_image() can find it again.

        A snapshot is taken of a running server; Hetzner does not require it to be off. The label is what carries
        the name, because a snapshot's own name field is not settable.
        """
        server = self._find_server(vm_name)
        if not server:
            die("no Hetzner server for VM '{}' to make an image from".format(vm_name))
        created = self._api("POST", "/servers/{}/actions/create_image".format(server["id"]), {
            "type": "snapshot",
            "description": name,
            "labels": {self.IMAGE_LABEL: name},
        })
        image_id = str(((created or {}).get("image") or {}).get("id") or "")
        if not image_id:
            die("Hetzner create_image returned no image id for '{}'".format(vm_name))
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._api("GET", "/images/{}".format(image_id))
            status = str(((found or {}).get("image") or {}).get("status") or "")
            if status == "available":
                return image_id
            if time.time() > deadline:
                die("Hetzner snapshot {} for image '{}' was still '{}' after {} s".format(
                    image_id, name, status or "unknown", self.IMAGE_WAIT))
            log("  - {} is {}, waiting".format(name, status or "creating"))
            time.sleep(self.IMAGE_INTERVAL)

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("HetznerBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_server(self, vm_name):
        result = self._api("GET", "/servers?name={}".format(vm_name))
        servers = (result or {}).get("servers", [])
        return servers[0] if servers else None

    def _pick_server_type(self, vm_cpu, vm_mem_mb, vm_dsk_gb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.server_types or self.SERVER_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("HetznerBackend has no known server_type big enough for VM '{}' ({} vCPU / {} MiB) — "
            "extend HetznerBackend.SERVER_TYPES or set HETZNER_SERVER_TYPES in "
            "/etc/lab_creation.cfg".format(vm_name, vm_cpu, vm_mem_mb))

    # extra_disks are Volumes, of the one kind Hetzner has, so a disk's class and IOPS are not read. A Volume is
    # deleted once its detach has finished, which is waited for this many times, this many seconds apart.
    DATA_DISKS = True
    VOLUME_DELETE_TRIES = 12
    VOLUME_DELETE_INTERVAL = 5

    def _pricing(self) -> dict:
        """The "pricing" object of GET /pricing."""
        return cloud_prices.cached(("hetzner-pricing", self.token),
                                   lambda: (self._api("GET", "/pricing") or {})["pricing"])

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: each disk at the net Volume price per GB and month of GET
        /pricing."""
        def volume(disk):
            return lambda: (float(self._pricing()["volume"]["price_per_gb_month"]["net"]) * disk["size"]
                            / cloud_prices.HOURS_PER_MONTH, self._pricing()["currency"])

        return [cloud_prices.priced(cloud_prices.DISK, "Volume, {} GB".format(disk["size"]), volume(disk))
                for disk in data_disks or []]

    def _data_volumes(self, vm_name) -> list:
        """The Volumes create_vm() made for `vm_name`'s extra disks, found by name (data_disk_name()), in order."""
        found = []
        while True:
            name = data_disk_name(vm_name, len(found) + 1)
            listed = (self._api("GET", "/volumes?name={}".format(name)) or {}).get("volumes") or []
            if not listed:
                return found
            found.append(listed[0])

    def _delete_volume(self, volume) -> None:
        """Delete `volume`, trying again while Hetzner still refuses it. A Volume that stays is reported, since it
        keeps being billed."""
        problem = ""
        for _attempt in range(self.VOLUME_DELETE_TRIES):
            try:
                self._api("DELETE", "/volumes/{}".format(volume["id"]))
                return
            except RuntimeError as e:
                problem = str(e)
                time.sleep(self.VOLUME_DELETE_INTERVAL)
        _lc.warn("Hetzner Volume '{}' could not be deleted and is still billed — delete it by hand: {}".format(
            volume.get("name", volume["id"]), problem))

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: net prices from GET /server_types and GET /pricing, in the currency of the
        token's account. The disk is part of the server type. Without HETZNER_LOCATION the prices are the highest of
        any location, since Hetzner picks the location only when it creates the server.
        """
        server_type = cloud_instance_type or self._pick_server_type(vm_cpu, vm_mem_mb, vm_dsk_gb, "cost estimate")
        pricing = self._pricing

        def compute():
            found = (self._api("GET", "/server_types?name={}".format(server_type)) or {}).get("server_types")
            if not found:
                raise LookupError("Hetzner knows no server type '{}'".format(server_type))
            return cloud_prices.hetzner_server_hourly(found[0], self.location), pricing()["currency"]

        def address():
            return cloud_prices.hetzner_ipv4_hourly(pricing(), self.location), pricing()["currency"]

        lines = [cloud_prices.priced(cloud_prices.COMPUTE, server_type, compute),
                 cloud_prices.priced(cloud_prices.ADDRESS, "primary IPv4", address)]
        if not self.location:
            for entry in lines:
                entry["note"] = entry["note"] or "HETZNER_LOCATION is not set: the highest price of any location"
        return lines

    def vm_exists(self, vm_name):
        return self._find_server(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IPv4 address of the server named vm_name, from public_net.ipv4.ip. Returns None if the server
        does not exist, or has no public IPv4 assigned yet (an IPv4-less server, or one still initializing).
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        return ((server.get("public_net") or {}).get("ipv4") or {}).get("ip") or None

    def list_used_macs(self):
        """Hetzner has no MAC-address concept at all — nothing to check a new one against."""
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)  # Hetzner assigns its own networking — see _cloud_no_mac()'s docstring

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as the other backends': True = keep, False = destroy and recreate. Checks
        the server's own status (running), then falls through to the same DNS/SSH checks — MAC is
        deliberately skipped (see this class's own docstring: Hetzner has no MAC concept)."""
        server = self._find_server(vm_name)
        status = (server or {}).get("status")
        if not server or status != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on Hetzner (status: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        server = self._find_server(vm_name)
        if not server:
            die("Hetzner server '{}' not found — cannot reboot".format(vm_name))
        try:
            self._api("POST", "/servers/{}/actions/reboot".format(server["id"]))
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        server = self._find_server(vm_name)
        return (server or {}).get("status", "unknown") if server else "not found"

    def start_vm(self, vm_name):
        self._server_action(vm_name, "poweron")

    def stop_vm(self, vm_name):
        self._server_action(vm_name, "shutdown")  # ACPI, like the other backends' graceful stop

    def stop_billing_note(self):
        return ("Hetzner Cloud: stopping saves nothing — a server is billed for as long as it exists, powered "
                "off or not. Only deleting it stops the charge, so destroy the lab (destroy_lab.py) instead, or "
                "accept the cost of leaving it stopped.")

    def _server_action(self, vm_name, action):
        server = self._find_server(vm_name)
        if not server:
            die("Hetzner server '{}' not found — cannot {}".format(vm_name, action))
        try:
            self._api("POST", "/servers/{}/actions/{}".format(server["id"], action))
        except RuntimeError as e:
            die(str(e))

    def open_vm_ports(self, vm_name, ports):
        """Hetzner Cloud instances accept inbound traffic unless a firewall/security group
        you set up says otherwise — nothing for lab-in-a-box to open."""
        if ports:
            log("- open_ports: Hetzner Cloud lets inbound traffic in by default — nothing to "
                "open (add rules yourself if this project filters traffic)")

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the server's address on the first private network it is attached to,
        from private_net[].ip. None when the server does not exist or is attached to no private network, which is
        the default: a Hetzner server has only its public address until a network is attached to it.
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        for entry in (server.get("private_net") or []):
            if entry.get("ip"):
                return entry["ip"]
        return None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the ip_range of the network `vm_name` is attached to, which is the
        range every other site has to route to reach this one. Falls back to asking the guest itself
        (guest_subnet_cidr()) when the server is attached to no private network, so a lab whose nodes are on their
        public addresses still advertises something routable. None when neither answers.
        """
        if not vm_name:
            return None
        server = self._find_server(vm_name)
        if not server:
            return None
        for entry in (server.get("private_net") or []):
            network_id = entry.get("network")
            if not network_id:
                continue
            result = self._api("GET", "/networks/{}".format(network_id))
            ip_range = ((result or {}).get("network") or {}).get("ip_range")
            if ip_range:
                return ip_range
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        server = self._find_server(vm_name)
        volumes = self._data_volumes(vm_name)
        try:
            for volume in volumes:
                if volume.get("server"):
                    self._api("POST", "/volumes/{}/actions/detach".format(volume["id"]))
            if server:
                self._api("DELETE", "/servers/{}".format(server["id"]))
        except RuntimeError as e:
            die(str(e))
        for volume in volumes:
            self._delete_volume(volume)

    def public_images(self) -> list:
        """VMBackend.public_images() override: Hetzner's system images, by name."""
        listed = (self._api("GET", "/images?type=system&status=available&per_page=50") or {}).get("images") or []
        arch = {"x86": "x86_64", "arm": "arm64"}
        return [{"id": str(i.get("name") or ""), "arch": arch.get(str(i.get("architecture") or ""), ""),
                 "name": "{} {}".format(i.get("name") or "", i.get("description") or "")}
                for i in listed if i.get("name")]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        """No-op beyond validation — SOURCE_IMAGE is a Hetzner image NAME/ID here, not a file to
        copy anywhere (see this class's own docstring)."""
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'hetzner' backend — set it to a real "
                "Hetzner system-image name (e.g. \"ubuntu-24.04\") or your own snapshot ID".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Stashes this VM's already-generated cloud-init user-data for create_vm() to send at
        server-creation time — Hetzner has no separate "push after boot" step; user_data is a
        field on the create-server request itself, read by cloud-init on first boot same as any
        other cloud-init cloud (matches HarvesterBackend's own call-order assumption: this always
        runs before create_vm(), see setup_vm.py's provision_vm())."""
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def places(self) -> list:
        """VMBackend.places() override: Hetzner's locations, by name ("fsn1")."""
        return [str(loc["name"]) for loc in (self._api("GET", "/locations") or {}).get("locations") or []
                if loc.get("name")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_server_type() and uses
        # the given Hetzner server_type name verbatim, e.g. a type that is not in the built-in table
        # or a HETZNER_SERVER_TYPES override.
        server_type = cloud_instance_type or self._pick_server_type(vm_cpu, vm_mem, vm_dsk_gb, vm_name)

        body = {
            "name": vm_name,
            "server_type": server_type,
            "image": iso_image,
            "user_data": self._user_data_by_vm.get(vm_name, ""),
        }
        if self.location:
            body["location"] = self.location

        log("Creating VM '{}' on Hetzner Cloud (server_type={})".format(vm_name, server_type))
        try:
            result = self._api("POST", "/servers", body)
        except RuntimeError as e:
            die(str(e))
        server = (result or {}).get("server", {})
        disk_gb = server.get("server_type", {}).get("disk")
        if disk_gb and int(vm_dsk_gb) > int(disk_gb):
            log("  {}WARNING{}: requested {}G disk but server_type '{}' only includes {}G — "
                "HetznerBackend does not attach extra Volumes to make up the difference".format(
                    _YELLOW, _RESET, vm_dsk_gb, server_type, disk_gb))

        # extra_disks: one Volume each, created for this server, which attaches it, and left unformatted.
        try:
            for number, disk in enumerate(data_disks or [], 1):
                self._api("POST", "/volumes", {"name": data_disk_name(vm_name, number), "size": disk["size"],
                                               "server": server["id"], "automount": False})
        except (RuntimeError, KeyError) as e:
            die("VM '{}' was created on Hetzner Cloud but its extra disks were not: {}".format(vm_name, e))

        # The create-server response carries the new server's public IPv4 inline. get_ip() is a
        # short poll that runs only when that field is missing, for example while the IPv4 is still
        # being provisioned.
        ip = ((server.get("public_net") or {}).get("ipv4") or {}).get("ip") or None
        if not ip:
            log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
            ip = _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)
        return ip

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking logic. Hetzner has
        no "cluster capacity" concept the way libvirt/Harvester do — a Hetzner project's real
        constraint is its account-level server LIMIT, not CPU/RAM headroom (Hetzner's own capacity
        is effectively unlimited from a single lab's perspective). Returns a large constant instead
        of 0 so a "hetzner" node is never wrongly treated as out of capacity by multi-host
        selection logic that expects a real number here.
        """
        return 9999, 999999, 999999
