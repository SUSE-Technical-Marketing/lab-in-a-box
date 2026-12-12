#!/usr/bin/env python3
# Part of lab-in-a-box — the Scaleway VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_scaleway.py — ScalewayBackend, the VMBackend of Scaleway (backend "scaleway" in a lab definition).
"""


import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import cloud_prices
import primary
import provisioning
from lab_creation import _RED, _YELLOW, _RESET, log, die
import lab_creation as _lc
from backend_base import (
    _parse_sku_table, _poll_for_ip, _cloud_no_mac, guest_private_ip, guest_subnet_cidr, _cloud_reachable_for_keep,
    _cloud_no_ip, VMBackend,
)


class ScalewayBackend(VMBackend):
    """
    Talks to the Scaleway Instance API (api.scaleway.com/instance/v1) directly with the stdlib
    urllib.request. This is the same Bearer-token REST shape as HetznerBackend. Scaleway's X-Auth-Token
    header needs no request signing, so no CLI is required.

    Auth: SCALEWAY_SECRET_KEY and SCALEWAY_PROJECT_ID are required. SCALEWAY_ZONE (e.g. "fr-par-1",
    "nl-ams-1", "pl-waw-1", "it-mil-1") is also required. Scaleway has no default region, unlike AWS and GCP.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method must be "cloud-init", which is sent in Scaleway's user_data server field.
      - SOURCE_IMAGE must be a Scaleway image ID or label.
      - vm_cpu and vm_mem are matched to the smallest sufficient fixed server_type in
        ScalewayBackend.SERVER_TYPES. Scaleway sells fixed-SKU instances, as Hetzner and AWS do.
      - vm_dsk_gb cannot be set independently at creation for most server_types. The local or block volume
        size is bundled with the plan, as on Hetzner. The backend does not attach a separate volume to make up
        a shortfall. It warns instead of silently under-provisioning.
      - MAC addresses are not a customer-assignable concept on Scaleway.
    """

    NAME = "scaleway"
    CLOUD = True

    PLACE_SETTING = "SCALEWAY_ZONE"
    PLACE_PER_NODE = True

    API_BASE = "https://api.scaleway.com/instance/v1"

    # Used only when SCALEWAY_SERVER_TYPES isn't set — see resolve() and README's Compute
    # backends table for the override and the real URL to Scaleway's own current lineup.
    SERVER_TYPES = [
        ("DEV1-S", 2, 2), ("DEV1-M", 3, 4), ("DEV1-L", 4, 8), ("GP1-S", 8, 32),
    ]

    def __init__(self, secret_key, project_id, zone, server_types=None, vm_img_loc=None, lab_setup_path=None):
        self.secret_key = secret_key
        self.project_id = project_id
        self.zone = zone
        self.server_types = server_types  # SCALEWAY_SERVER_TYPES override, or None -> SERVER_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        secret_key = config.get("SCALEWAY_SECRET_KEY")
        project_id = config.get("SCALEWAY_PROJECT_ID")
        zone = config.get("SCALEWAY_ZONE")
        missing = [k for k, v in (("SCALEWAY_SECRET_KEY", secret_key), ("SCALEWAY_PROJECT_ID", project_id),
                                   ("SCALEWAY_ZONE", zone)) if not v]
        if missing:
            die("backend 'scaleway' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        # SCALEWAY_SERVER_TYPES: optional full override of the built-in SERVER_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "DEV1-S:2:2,DEV1-M:3:4". See _parse_sku_table() for the
        # exact format and the README for Scaleway's current commercial-type lineup.
        server_types = _parse_sku_table(config.get("SCALEWAY_SERVER_TYPES"), "SCALEWAY_SERVER_TYPES")
        return cls(secret_key, project_id, zone, server_types=server_types,
                   vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _api(self, method, path, body=None):
        """One JSON request against the Scaleway Instance API. Same contract as
        HetznerBackend._api() (its closest sibling among these backends)."""
        url = "{}/zones/{}{}".format(self.API_BASE, self.zone, path)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-Auth-Token": self.secret_key,
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("Scaleway API {} {} failed ({}): {}".format(method, path, e.code, detail))

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("ScalewayBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_server(self, vm_name):
        result = self._api("GET", "/servers?name={}".format(vm_name))
        servers = (result or {}).get("servers", [])
        return servers[0] if servers else None

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: a snapshot of the root volume becomes an image."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: a snapshot can be created from an object already in Object
        Storage (CreateSnapshot's own bucket and key fields), and that snapshot then becomes an image.
        """
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this project's own image of that name."""
        result = self._api("GET", "/images?name={}".format(name))
        images = [i for i in ((result or {}).get("images") or []) if i.get("name") == name]
        return str(images[0].get("id") or "") if images else ""

    def _wait_for_snapshot(self, snapshot_id: str, name: str) -> str:
        """Wait until snapshot `snapshot_id` is available, and return it."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._api("GET", "/snapshots/{}".format(snapshot_id))
            state = str(((found or {}).get("snapshot") or {}).get("state") or "")
            if state == "available":
                return snapshot_id
            if state == "error":
                die("Scaleway snapshot for image '{}' ended in error".format(name))
            if time.time() > deadline:
                die("Scaleway snapshot for image '{}' was still '{}' after {} s".format(
                    name, state or "unknown", self.IMAGE_WAIT))
            log("  - {} is {}, waiting".format(name, state or "snapshotting"))
            time.sleep(self.IMAGE_INTERVAL)

    def _image_from_snapshot(self, snapshot_id: str, name: str) -> str:
        """Register snapshot `snapshot_id` as the root volume of an image called `name`."""
        created = self._api("POST", "/images", {
            "name": name,
            "root_volume": snapshot_id,
            "arch": "x86_64",
        })
        image_id = str(((created or {}).get("image") or {}).get("id") or "")
        if not image_id:
            die("Scaleway returned no image id for '{}'".format(name))
        return image_id

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: snapshot this server's root volume, then make that snapshot the root
        volume of an image. Scaleway has no one-call equivalent; an image is always built on a snapshot.
        """
        server = self._find_server(vm_name)
        if not server:
            die("no Scaleway server for VM '{}' to make an image from".format(vm_name))
        volumes = server.get("volumes") or {}
        root = (volumes.get("0") or {}).get("id") or ""
        if not root:
            die("could not tell which volume of VM '{}' is its root volume".format(vm_name))
        created = self._api("POST", "/snapshots", {"name": name, "volume_id": root})
        snapshot_id = str(((created or {}).get("snapshot") or {}).get("id") or "")
        if not snapshot_id:
            die("Scaleway returned no snapshot id for '{}'".format(vm_name))
        return self._image_from_snapshot(self._wait_for_snapshot(snapshot_id, name), name)

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: import a disk already in Object Storage as a snapshot, then register
        that snapshot as an image. `source` is "s3://<bucket>/<key>", Scaleway's Object Storage being
        S3-compatible.
        """
        if not str(source).startswith("s3://"):
            die("Scaleway imports a disk from Object Storage: expected an s3://<bucket>/<key> source, got "
                "'{}'".format(source))
        bucket, _, key = str(source)[len("s3://"):].partition("/")
        if not bucket or not key:
            die("'{}' names no bucket and key".format(source))
        created = self._api("POST", "/snapshots", {"name": name, "bucket": bucket, "key": key})
        snapshot_id = str(((created or {}).get("snapshot") or {}).get("id") or "")
        if not snapshot_id:
            die("Scaleway returned no snapshot id for the import of '{}'".format(name))
        return self._image_from_snapshot(self._wait_for_snapshot(snapshot_id, name), name)

    def _pick_server_type(self, vm_cpu, vm_mem_mb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.server_types or self.SERVER_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("ScalewayBackend has no known server_type big enough for VM '{}' ({} vCPU / {} MiB) — "
            "extend ScalewayBackend.SERVER_TYPES or set SCALEWAY_SERVER_TYPES in "
            "/etc/lab_creation.cfg".format(vm_name, vm_cpu, vm_mem_mb))

    PRODUCTS_PER_PAGE = 100

    def _server_products(self):
        """Every server type of this zone with its prices, keyed by name, read page by page."""
        products, page = {}, 1
        while True:
            answer = self._api("GET", "/products/servers?per_page={}&page={}".format(
                self.PRODUCTS_PER_PAGE, page)) or {}
            found = answer.get("servers") or {}
            products.update(found)
            if len(found) < self.PRODUCTS_PER_PAGE:
                return products
            page += 1

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: the hourly price the products list gives for the server type, whose disk
        is part of it. The public address is an unknown line: Scaleway bills it and its API prices none.
        """
        server_type = cloud_instance_type or self._pick_server_type(vm_cpu, vm_mem_mb, "cost estimate")

        def compute():
            products = cloud_prices.cached(("scaleway-products", self.zone), self._server_products)
            return cloud_prices.scaleway_hourly(products, server_type), cloud_prices.SCALEWAY_CURRENCY

        return [cloud_prices.priced(cloud_prices.COMPUTE, server_type, compute),
                cloud_prices.line(cloud_prices.ADDRESS, "public IPv4",
                                  note="Scaleway's API gives no address price")]

    def vm_exists(self, vm_name):
        return self._find_server(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IP of the server, from public_ip.address. Returns None if the server does not exist or has no
        public IP yet, for example while booting, or on a private-network-only server.
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        return (server.get("public_ip") or {}).get("address") or None

    def list_used_macs(self):
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        server = self._find_server(vm_name)
        state = (server or {}).get("state")
        if not server or state != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on Scaleway (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        server = self._find_server(vm_name)
        if not server:
            die("Scaleway server '{}' not found — cannot reboot".format(vm_name))
        try:
            self._api("POST", "/servers/{}/action".format(server["id"]), {"action": "reboot"})
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        server = self._find_server(vm_name)
        return (server or {}).get("state", "unknown") if server else "not found"

    def start_vm(self, vm_name):
        self._server_action(vm_name, "poweron")

    def stop_vm(self, vm_name):
        self._server_action(vm_name, "poweroff")

    def stop_billing_note(self):
        return ("Scaleway: a powered-off Instance costs nothing for its compute; its local storage and any "
                "flexible IP still do. Archiving it instead would move that storage to a snapshot and cost less "
                "again, but the data has to be moved both ways, so this stops in place.")

    def _server_action(self, vm_name, action):
        server = self._find_server(vm_name)
        if not server:
            die("Scaleway server '{}' not found — cannot {}".format(vm_name, action))
        try:
            self._api("POST", "/servers/{}/action".format(server["id"]), {"action": action})
        except RuntimeError as e:
            die(str(e))

    def open_vm_ports(self, vm_name, ports):
        """Scaleway (default security group policy: accept) instances accept inbound traffic unless a firewall/security group
        you set up says otherwise — nothing for lab-in-a-box to open."""
        if ports:
            log("- open_ports: Scaleway (default security group policy: accept) lets inbound traffic in by default — nothing to "
                "open (add rules yourself if this project filters traffic)")

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — asked of the guest itself (guest_private_ip()), not of the Instance
        API. The server object's own private_ip field is deprecated and is reported as null whenever the instance has
        routed IP enabled, which is how Scaleway creates instances now; the address an instance actually holds on a
        Private Network is a lease on that network, reached through the VPC and IPAM APIs rather than this one, and
        a Private Network is not something this project attaches. None when the guest cannot be asked.
        """
        host = self.get_ip(vm_name)
        return (guest_private_ip(host) or None) if host else None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the prefix on the guest's own primary interface
        (guest_subnet_cidr()), for the same reason get_private_ip() asks the guest: the range is a property of a
        Private Network this project does not attach, and the interface the node is actually reached on is the one
        another site has to route to. None when `vm_name` is not given or the guest cannot be asked.
        """
        if not vm_name:
            return None
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None

    def _find_flexible_ip(self, vm_name):
        """The flexible IP tagged with `vm_name`, as its GET /ips entry, or None."""
        try:
            result = self._api("GET", "/ips")
        except RuntimeError as e:
            _lc.warn("could not list flexible IPs for '{}': {}".format(vm_name, e))
            return None
        return next((entry for entry in (result or {}).get("ips", [])
                     if vm_name in (entry.get("tags") or [])), None)

    def ensure_stable_address(self, vm_name):
        """
        VMBackend.ensure_stable_address() override — a flexible IP, created once with the VM's name as its tag and
        attached to the server. A dynamic IP, which is what a server gets when none is given, is released back to
        Scaleway's pool whenever the server is powered off; a flexible IP stays with the account, and attaching one
        replaces the address the server answers on.
        """
        server = self._find_server(vm_name)
        if not server:
            die("Scaleway server '{}' not found — cannot reserve a stable address for it".format(vm_name))

        existing = self._find_flexible_ip(vm_name)
        if existing and (existing.get("server") or {}).get("id") == server["id"]:
            return existing.get("address") or ""

        if not existing:
            try:
                created = self._api("POST", "/ips", {"project": self.project_id, "tags": [vm_name]})
            except RuntimeError as e:
                die(str(e))
            existing = (created or {}).get("ip") or {}
            if not existing.get("id"):
                die("backend 'scaleway': POST /ips returned no IP id for '{}'".format(vm_name))
        try:
            self._api("PATCH", "/ips/{}".format(existing["id"]), {"server": server["id"]})
        except RuntimeError as e:
            die(str(e))
        address = existing.get("address") or ""
        log("- Reserved flexible IP {} for \"{}{}{}\"".format(address, _RED, vm_name, _RESET))
        return address or (self.get_ip(vm_name) or "")

    def release_stable_address(self, vm_name):
        """
        VMBackend.release_stable_address() override — delete this VM's flexible IP, which is billed for as long as
        the account holds it, powered off server or not.
        """
        existing = self._find_flexible_ip(vm_name)
        if not existing:
            return
        try:
            self._api("DELETE", "/ips/{}".format(existing["id"]))
            log("- Released flexible IP {} of '{}'".format(existing.get("address") or "", vm_name))
        except RuntimeError as e:
            _lc.warn("could not delete the flexible IP of '{}' ({}): it stays reserved and billed: {}".format(
                vm_name, existing.get("address") or existing["id"], e))

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        # Before the server: a flexible IP outlives it and is billed on its own.
        self.release_stable_address(vm_name)
        server = self._find_server(vm_name)
        if not server:
            return
        try:
            self._api("DELETE", "/servers/{}".format(server["id"]))
        except RuntimeError as e:
            die(str(e))

    MARKETPLACE_URL = "https://api.scaleway.com/marketplace/v2/images?per_page=100"

    def public_images(self) -> list:
        """VMBackend.public_images() override: the Scaleway Marketplace's images, by label."""
        req = urllib.request.Request(self.MARKETPLACE_URL, headers={"X-Auth-Token": self.secret_key})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                listed = (json.loads(resp.read() or b"{}") or {}).get("images") or []
        except (urllib.error.URLError, ValueError) as e:
            raise RuntimeError("Scaleway Marketplace image list failed: {}".format(e))
        return [{"id": str(i.get("label") or ""), "arch": "",
                 "name": "{} {}".format(i.get("label") or "", i.get("name") or "")}
                for i in listed if i.get("label")]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'scaleway' backend — set it to a real "
                "Scaleway image ID/label".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_server_type() and uses the
        # given Scaleway commercial_type name verbatim.
        server_type = cloud_instance_type or self._pick_server_type(vm_cpu, vm_mem, vm_name)

        body = {
            "name": vm_name,
            "commercial_type": server_type,
            "project": self.project_id,
            "image": iso_image,
        }
        log("Creating VM '{}' on Scaleway (server_type={})".format(vm_name, server_type))
        try:
            result = self._api("POST", "/servers", body)
        except RuntimeError as e:
            die(str(e))
        server = (result or {}).get("server", {})
        server_id = server.get("id")
        user_data = self._user_data_by_vm.get(vm_name, "")
        if server_id and user_data:
            # user_data is set with a separate PATCH to /servers/{id}/user_data/cloud-init, not inline
            # in the create body as Hetzner and AWS do it.
            try:
                url = "{}/zones/{}/servers/{}/user_data/cloud-init".format(self.API_BASE, self.zone, server_id)
                req = urllib.request.Request(url, data=user_data.encode("utf-8"), method="PATCH", headers={
                    "X-Auth-Token": self.secret_key, "Content-Type": "text/plain",
                })
                urllib.request.urlopen(req, timeout=30)
            except urllib.error.HTTPError as e:
                die("failed to set cloud-init user_data for '{}': {}".format(
                    vm_name, e.read().decode("utf-8", errors="replace")))
        try:
            self._api("POST", "/servers/{}/action".format(server_id), {"action": "poweron"})
        except RuntimeError as e:
            die(str(e))

        # A public IP is not reported until poweron completes, so get_ip() polling is required.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        return 9999, 999999, 999999
