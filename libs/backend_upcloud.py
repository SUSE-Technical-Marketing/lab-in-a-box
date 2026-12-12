#!/usr/bin/env python3
# Part of lab-in-a-box — the UpCloud VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_upcloud.py — UpCloudBackend, the VMBackend of UpCloud (backend "upcloud" in a lab definition).
"""


import base64
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import cloud_prices
import primary
from lab_creation import _RED, _YELLOW, _RESET, log, die
from backend_base import (
    _parse_sku_table, _poll_for_ip, _cloud_no_mac, guest_subnet_cidr, _cloud_reachable_for_keep, _cloud_no_ip,
    VMBackend,
)


class UpCloudBackend(VMBackend):
    """
    Talks to the UpCloud API (api.upcloud.com/1.3) directly with the stdlib urllib.request, using HTTP
    Basic Auth. This is UpCloud's simplest documented method. The token-based alternative is not supported, so
    the backend has one auth path, as HetznerBackend and ScalewayBackend do.

    Auth: UPCLOUD_USERNAME and UPCLOUD_PASSWORD are required. They belong to an UpCloud subaccount with API
    access enabled in the control panel. UPCLOUD_ZONE (e.g. "fi-hel1", "uk-lon1", "us-chi1") is also required.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method must be "cloud-init".
      - SOURCE_IMAGE must be an UpCloud storage or template UUID the operator can access. It is the clone source
        for storage_devices. It is never a qcow2 or ISO filename.
      - vm_cpu and vm_mem are matched to the smallest sufficient fixed plan in UpCloudBackend.PLANS. UpCloud
        names plans "NxCPU-MGB". This is the same fixed-SKU approach as Hetzner, AWS and Scaleway.
      - vm_dsk_gb maps directly to the storage device's size field, as in AWS and GCP.
      - MAC addresses are not a customer-assignable concept on UpCloud.
      - A server is found by name with a client-side filter over the full GET /server list. The list endpoint
        has no server-side name filter. This is adequate for a lab-sized account, but slow on an account with
        many servers.
    """

    NAME = "upcloud"
    CLOUD = True

    PLACE_SETTING = "UPCLOUD_ZONE"
    PLACE_PER_NODE = True

    API_BASE = "https://api.upcloud.com/1.3"

    # Used only when UPCLOUD_PLANS isn't set — see resolve() and README's Compute backends table
    # for the override and the real URL to UpCloud's own current plan lineup.
    PLANS = [
        ("1xCPU-2GB", 1, 2), ("2xCPU-4GB", 2, 4), ("4xCPU-8GB", 4, 8), ("6xCPU-16GB", 6, 16),
    ]

    def __init__(self, username, password, zone, plans=None, vm_img_loc=None, lab_setup_path=None):
        self.username = username
        self.password = password
        self.zone = zone
        self.plans = plans  # UPCLOUD_PLANS override, or None -> PLANS
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        username = config.get("UPCLOUD_USERNAME")
        password = config.get("UPCLOUD_PASSWORD")
        zone = config.get("UPCLOUD_ZONE")
        missing = [k for k, v in (("UPCLOUD_USERNAME", username), ("UPCLOUD_PASSWORD", password),
                                   ("UPCLOUD_ZONE", zone)) if not v]
        if missing:
            die("backend 'upcloud' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        # UPCLOUD_PLANS: optional full override of the built-in PLANS table, in the form
        # "name:cores:mem_gb,...", e.g. "1xCPU-2GB:1:2,2xCPU-4GB:2:4". See _parse_sku_table() for the
        # exact format and the README for UpCloud's current plans.
        plans = _parse_sku_table(config.get("UPCLOUD_PLANS"), "UPCLOUD_PLANS")
        return cls(username, password, zone, plans=plans, vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _api(self, method, path, body=None):
        url = "{}{}".format(self.API_BASE, path)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        auth = base64.b64encode("{}:{}".format(self.username, self.password).encode("utf-8")).decode("ascii")
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Basic {}".format(auth),
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("UpCloud API {} {} failed ({}): {}".format(method, path, e.code, detail))

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("UpCloudBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_server(self, vm_name):
        """Client-side filter over the full server list — see this class's own docstring for why."""
        result = self._api("GET", "/server")
        servers = ((result or {}).get("servers") or {}).get("server", [])
        return next((s for s in servers if s.get("title") == vm_name), None)

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: a storage device is turned into a template."""
        return True

    def image_import_supported(self) -> bool:
        """VMBackend.image_import_supported() override: a storage can be imported from a URL or an upload."""
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this account's own template of that title, as its UUID."""
        result = self._api("GET", "/storage/template")
        listed = ((result or {}).get("storages") or {}).get("storage") or []
        found = [st for st in listed if st.get("title") == name]
        return str(found[0].get("uuid") or "") if found else ""

    def _wait_for_storage(self, uuid: str, name: str) -> str:
        """Wait until storage `uuid` is online, and return it. UpCloud reports "maintenance" while it works."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._api("GET", "/storage/{}".format(uuid))
            state = str(((found or {}).get("storage") or {}).get("state") or "")
            if state == "online":
                return uuid
            if state == "error":
                die("UpCloud storage for image '{}' ended in error".format(name))
            if time.time() > deadline:
                die("UpCloud storage for image '{}' was still '{}' after {} s".format(
                    name, state or "unknown", self.IMAGE_WAIT))
            log("  - {} is {}, waiting".format(name, state or "maintenance"))
            time.sleep(self.IMAGE_INTERVAL)

    def _boot_storage(self, server: dict, vm_name: str) -> str:
        """The UUID of `server`'s own disk, read off the server rather than assumed."""
        detail = self._api("GET", "/server/{}".format(server.get("uuid")))
        devices = (((detail or {}).get("server") or {}).get("storage_devices") or {}).get("storage_device") or []
        disks = [d for d in devices if str(d.get("type") or "disk") == "disk"]
        if not disks:
            die("VM '{}' has no disk to make an image from".format(vm_name))
        return str(disks[0].get("storage") or "")

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """VMBackend.image_from_vm() override: templatize this server's own disk."""
        server = self._find_server(vm_name)
        if not server:
            die("no UpCloud server for VM '{}' to make an image from".format(vm_name))
        storage = self._boot_storage(server, vm_name)
        created = self._api("POST", "/storage/{}/templatize".format(storage), {
            "storage": {"title": name},
        })
        uuid = str(((created or {}).get("storage") or {}).get("uuid") or "")
        if not uuid:
            die("UpCloud returned no template uuid for '{}'".format(vm_name))
        return self._wait_for_storage(uuid, name)

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: create an empty storage, have UpCloud import the disk into it from
        `source`, an http:// or https:// URL, and keep it as a template.
        """
        if not str(source).startswith(("http://", "https://")):
            die("UpCloud imports a disk from a URL it can reach: expected http:// or https://, got "
                "'{}'".format(source))
        created = self._api("POST", "/storage", {"storage": {"title": name, "size": 10, "zone": self.zone}})
        uuid = str(((created or {}).get("storage") or {}).get("uuid") or "")
        if not uuid:
            die("UpCloud returned no storage uuid to import '{}' into".format(name))
        self._api("POST", "/storage/{}/import".format(uuid), {
            "storage_import": {"source": "http_import", "source_location": source},
        })
        return self._wait_for_storage(uuid, name)

    def _pick_plan(self, vm_cpu, vm_mem_mb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.plans or self.PLANS
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("UpCloudBackend has no known plan big enough for VM '{}' ({} vCPU / {} MiB) — extend "
            "UpCloudBackend.PLANS or set UPCLOUD_PLANS in /etc/lab_creation.cfg".format(
                vm_name, vm_cpu, vm_mem_mb))

    # The storage tier of each class of storage a lab asks for, and the tier of a disk of no class.
    SYSTEM_DISK_CLASSES = {"standard": "hdd", "ssd": "standard", "fast": "maxiops"}
    DATA_DISKS = True
    DEFAULT_TIER = "maxiops"

    def _tier(self, disk_class) -> str:
        """The storage tier of `disk_class`, DEFAULT_TIER for none."""
        return self.SYSTEM_DISK_CLASSES.get(disk_class, self.DEFAULT_TIER)

    def _storage_devices(self, vm_name, iso_image, vm_dsk_gb, data_disks) -> list:
        """
        The storage_device list of one server: its system disk, cloned from `iso_image`, on the tier of the class
        of storage the lab asks for, then one empty storage per entry of `data_disks` (see data_disks_of()), titled
        "<vm>-data<N>". delete_vm() removes them all with the server.
        """
        devices = [{
            "action": "clone",
            "storage": iso_image,
            "title": "{}-disk0".format(vm_name),
            "size": int(vm_dsk_gb),
            "tier": self._tier(self.disk_type),
        }]
        for number, disk in enumerate(data_disks or [], 1):
            devices.append({
                "action": "create",
                "title": "{}-data{}".format(vm_name, number),
                "size": disk["size"],
                "tier": self._tier(disk["type"]),
            })
        return devices

    def _zone_prices(self) -> dict:
        """This zone's entry of GET /price."""
        prices = cloud_prices.cached(("upcloud-price", self.username), lambda: self._api("GET", "/price"))
        return cloud_prices.upcloud_zone(prices, self.zone)

    def _currency(self) -> str:
        """The currency the account is billed in."""
        return cloud_prices.cached(("upcloud-currency", self.username),
                                   lambda: (self._api("GET", "/account") or {})["account"]["currency"])

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: each disk at the price GET /price gives its tier in this zone."""
        def storage(disk):
            return lambda: (cloud_prices.upcloud_hourly(
                self._zone_prices(), "storage_{}".format(self._tier(disk["type"]))) * disk["size"], self._currency())

        return [cloud_prices.priced(cloud_prices.DISK, "{} storage, {} GiB".format(
            self._tier(disk["type"]), disk["size"]), storage(disk)) for disk in data_disks or []]

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: the plan's price in this zone from GET /price, in the account's currency,
        and storage of the system disk's tier for what VM_DSK asks beyond the storage the plan includes. The public
        address is an unknown line: the price list does not say whether a plan includes it.
        """
        plan = cloud_instance_type or self._pick_plan(vm_cpu, vm_mem_mb, "cost estimate")
        zone_prices, currency, tier = self._zone_prices, self._currency, self._tier(self.disk_type)

        def compute():
            return cloud_prices.upcloud_hourly(zone_prices(), "server_plan_{}".format(plan)), currency()

        def disk():
            plans = cloud_prices.cached(("upcloud-plans", self.username), lambda: self._api("GET", "/plan"))
            extra_gb = max(0, int(vm_dsk_gb) - cloud_prices.upcloud_plan_storage_gb(plans, plan))
            return cloud_prices.upcloud_hourly(zone_prices(), "storage_{}".format(tier)) * extra_gb, currency()

        return [
            cloud_prices.priced(cloud_prices.COMPUTE, plan, compute),
            cloud_prices.priced(cloud_prices.DISK, "{} storage beyond the plan's own, of {} GiB".format(
                tier, vm_dsk_gb), disk),
            cloud_prices.line(cloud_prices.ADDRESS, "public IPv4",
                              note="UpCloud's price list does not say whether the plan includes it"),
        ]

    def vm_exists(self, vm_name):
        return self._find_server(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the server's IP address, preferring the public address from ip_addresses.ip_address (access="public"). Falls
        back to the first "private" address, for example on a private-network-only plan. Returns None if the server does not
        exist or reports no IP addresses yet.
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        addrs = ((server.get("ip_addresses") or {}).get("ip_address")) or []
        public = next((a["address"] for a in addrs if a.get("access") == "public" and a.get("address")), None)
        if public:
            return public
        private = next((a["address"] for a in addrs if a.get("address")), None)
        return private

    def list_used_macs(self):
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        server = self._find_server(vm_name)
        state = (server or {}).get("state")
        if not server or state != "started":
            log("  {}KEEP CHECK{} \"{}{}{}\": not started on UpCloud (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        server = self._find_server(vm_name)
        if not server:
            die("UpCloud server '{}' not found — cannot reboot".format(vm_name))
        try:
            self._api("POST", "/server/{}/restart".format(server["uuid"]), {"restart_server": {}})
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        server = self._find_server(vm_name)
        return (server or {}).get("state", "unknown") if server else "not found"

    def start_vm(self, vm_name):
        server = self._require_server(vm_name, "start")
        try:
            self._api("POST", "/server/{}/start".format(server["uuid"]))
        except RuntimeError as e:
            die(str(e))

    def stop_billing_note(self):
        return ("UpCloud: what a stopped server costs depends on its plan — a flexible, hourly plan stops "
                "charging for the compute, while a fixed plan is billed for the month either way, and its storage "
                "is billed in both cases. Check your own plan before counting on a saving.")

    def stop_vm(self, vm_name):
        server = self._require_server(vm_name, "stop")
        try:
            self._api("POST", "/server/{}/stop".format(server["uuid"]),
                      {"stop_server": {"stop_type": "soft", "timeout": "120"}})
        except RuntimeError as e:
            die(str(e))

    def _require_server(self, vm_name, action):
        server = self._find_server(vm_name)
        if not server:
            die("UpCloud server '{}' not found — cannot {}".format(vm_name, action))
        return server

    def open_vm_ports(self, vm_name, ports):
        """UpCloud (server firewall off by default) instances accept inbound traffic unless a firewall/security group
        you set up says otherwise — nothing for lab-in-a-box to open."""
        if ports:
            log("- open_ports: UpCloud (server firewall off by default) lets inbound traffic in by default — nothing to "
                "open (add rules yourself if this project filters traffic)")

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the server's first address whose access is "private", from
        ip_addresses.ip_address[]. Every UpCloud server has one on the zone's utility network. None when the server
        does not exist or reports no private address.
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        addrs = ((server.get("ip_addresses") or {}).get("ip_address")) or []
        return next((a["address"] for a in addrs if a.get("access") == "private" and a.get("address")), None)

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the prefix on the guest's own primary interface
        (guest_subnet_cidr()). UpCloud records the range on the network (ip_networks[].address) rather than on the
        server, and resolving it from the API means the server's interfaces, then that network, for an answer the
        guest already holds. None when `vm_name` is not given or the guest cannot be asked.
        """
        if not vm_name:
            return None
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        server = self._find_server(vm_name)
        if not server:
            return
        try:
            self._api("DELETE", "/server/{}?storages=1".format(server["uuid"]))
        except RuntimeError as e:
            die(str(e))

    def public_images(self) -> list:
        """VMBackend.public_images() override: UpCloud's public templates, by UUID."""
        result = self._api("GET", "/storage/template")
        listed = ((result or {}).get("storages") or {}).get("storage") or []
        return [{"id": str(st.get("uuid") or ""), "name": str(st.get("title") or ""), "arch": ""}
                for st in listed if st.get("uuid") and str(st.get("access") or "public") == "public"]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'upcloud' backend — set it to a real "
                "UpCloud storage/template UUID".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def places(self) -> list:
        """VMBackend.places() override: UpCloud's zones, by id ("de-fra1")."""
        found = self._api("GET", "/zone") or {}
        return [str(zone["id"]) for zone in (found.get("zones") or {}).get("zone") or [] if zone.get("id")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_plan() and uses the given
        # UpCloud plan name verbatim.
        plan = cloud_instance_type or self._pick_plan(vm_cpu, vm_mem, vm_name)

        body = {
            "server": {
                "zone": self.zone,
                "title": vm_name,
                "hostname": vm_name,
                "plan": plan,
                "user_data": self._user_data_by_vm.get(vm_name, ""),
                "storage_devices": {
                    "storage_device": self._storage_devices(vm_name, iso_image, vm_dsk_gb, data_disks),
                },
            },
        }
        log("Creating VM '{}' on UpCloud (plan={})".format(vm_name, plan))
        try:
            self._api("POST", "/server", body)
        except RuntimeError as e:
            die(str(e))

        # UpCloud's create-server response may carry the assigned IP addresses inline, but get_ip() polls
        # regardless, so the response shape is not parsed separately, matching AWSBackend.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        return 9999, 999999, 999999
