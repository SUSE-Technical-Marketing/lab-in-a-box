#!/usr/bin/env python3
# Part of lab-in-a-box — the OVHcloud VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_ovhcloud.py — OVHcloudBackend, the VMBackend of OVHcloud (backend "ovhcloud" in a lab definition).
"""


import hashlib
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
    _poll_for_ip, _cloud_no_mac, guest_subnet_cidr, _cloud_reachable_for_keep, _cloud_no_ip, VMBackend,
    data_disk_name,
)


class OVHcloudBackend(VMBackend):
    """
    Talks to the OVHcloud API (Public Cloud instances, `{endpoint}/cloud/project/...`) directly with the
    stdlib urllib.request. OVHcloud signs requests itself, instead of using a bearer token or Basic Auth as the
    other raw-REST backends do.

    Auth, all required: OVH_APPLICATION_KEY and OVH_APPLICATION_SECRET come from an OVH API application created
    at https://api.ovh.com/createApp/. OVH_CONSUMER_KEY is a consumer key validated for that application and
    scoped to the /cloud/project/* routes. OVH uses this two-step application and consumer model. OVH_SERVICE_NAME
    (the Public Cloud project ID) and OVH_REGION (e.g. "GRA7", "SBG5", "BHS5") are required. OVH_ENDPOINT is
    optional and defaults to https://eu.api.ovh.com/1.0. Set it to the ca or us root for accounts registered
    outside the EU.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend only
    consumes them:

      - config_method must be "cloud-init".
      - SOURCE_IMAGE must be a region-scoped OVHcloud Public Cloud imageId (a UUID, looked up through OVH's image API
        or the console). It is not a qcow2 or ISO filename, and it is not a readable name.
      - vm_dsk_gb cannot be set at creation. The disk is bundled with the flavor, as on Hetzner and Scaleway. The
        backend warns instead of silently under-provisioning.
      - MAC addresses are not a customer-assignable concept on OVHcloud.
      - Flavor IDs are per-region UUIDs, not stable names, so the backend cannot ship a static vCPU and RAM table.
        _pick_flavor() calls GET .../flavor?region=<region> at create time and picks the smallest flavor whose
        vcpus and ram fields meet the request.

    Request signing follows OVH's documented scheme: X-Ovh-Application, X-Ovh-Consumer, X-Ovh-Timestamp and
    X-Ovh-Signature headers. The signature is "$1$" + SHA1_HEX(AppSecret+"+"+ConsumerKey+"+"+METHOD+"+"+URL+"+"+BODY+"+"+TIMESTAMP).
    The timestamp comes from the unauthenticated /auth/time endpoint, as in OVH's own SDKs, so local clock drift
    does not break signatures.
    """

    NAME = "ovhcloud"
    CLOUD = True

    PLACE_SETTING = "OVH_REGION"

    def __init__(self, application_key, application_secret, consumer_key, service_name, region,
                 endpoint="https://eu.api.ovh.com/1.0", vm_img_loc=None, lab_setup_path=None):
        self.application_key = application_key
        self.application_secret = application_secret
        self.consumer_key = consumer_key
        self.service_name = service_name
        self.region = region
        self.endpoint = endpoint.rstrip("/")
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        application_key = config.get("OVH_APPLICATION_KEY")
        application_secret = config.get("OVH_APPLICATION_SECRET")
        consumer_key = config.get("OVH_CONSUMER_KEY")
        service_name = config.get("OVH_SERVICE_NAME")
        region = config.get("OVH_REGION")
        endpoint = config.get("OVH_ENDPOINT") or "https://eu.api.ovh.com/1.0"
        missing = [k for k, v in (
            ("OVH_APPLICATION_KEY", application_key), ("OVH_APPLICATION_SECRET", application_secret),
            ("OVH_CONSUMER_KEY", consumer_key), ("OVH_SERVICE_NAME", service_name), ("OVH_REGION", region),
        ) if not v]
        if missing:
            die("backend 'ovhcloud' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        return cls(application_key, application_secret, consumer_key, service_name, region,
                   endpoint=endpoint, vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _server_timestamp(self):
        """
        Return the current time from OVH's unauthenticated /auth/time endpoint. The signature timestamp comes from OVH's
        server, as in OVH's SDKs, so a drifted local clock does not break authentication.
        """
        req = urllib.request.Request("{}/auth/time".format(self.endpoint), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return int(resp.read().decode("utf-8").strip())
        except (urllib.error.URLError, ValueError):
            return int(time.time())

    def _sign(self, method, url, body_str, timestamp):
        to_sign = "+".join([self.application_secret, self.consumer_key, method, url, body_str, str(timestamp)])
        return "$1$" + hashlib.sha1(to_sign.encode("utf-8")).hexdigest()

    def _api(self, method, path, body=None):
        url = "{}{}".format(self.endpoint, path)
        body_str = json.dumps(body) if body is not None else ""
        timestamp = self._server_timestamp()
        signature = self._sign(method, url, body_str, timestamp)
        data = body_str.encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-Ovh-Application": self.application_key,
            "X-Ovh-Consumer": self.consumer_key,
            "X-Ovh-Timestamp": str(timestamp),
            "X-Ovh-Signature": signature,
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("OVHcloud API {} {} failed ({}): {}".format(method, path, e.code, detail))

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("OVHcloudBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_instance(self, vm_name):
        result = self._api("GET", "/cloud/project/{}/instance".format(self.service_name))
        instances = result or []
        return next((i for i in instances if i.get("name") == vm_name), None)

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: an instance can be snapshotted into an image."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: the OVHcloud API's image endpoint is read-only, with no
        import operation. Uploading a disk here means talking to the region's OpenStack Glance service directly,
        which is a different API from the one this backend speaks, so a product that can only be delivered as a
        prebuilt disk cannot be delivered on this backend.
        """
        return False

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this project's own image of that name, in this region."""
        listed = self._api("GET", "/cloud/project/{}/image?region={}".format(
            self.service_name, self.region)) or []
        found = [i for i in listed if i.get("name") == name and str(i.get("status") or "") == "active"]
        return str(found[0].get("id") or "") if found else ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: snapshot this instance into an image of that name.

        The call returns as soon as the snapshot is accepted, so the image is waited for by name: OVHcloud
        reports it as "queued" or "saving" until it is active.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("no OVHcloud instance for VM '{}' to make an image from".format(vm_name))
        self._api("POST", "/cloud/project/{}/instance/{}/snapshot".format(
            self.service_name, instance["id"]), {"snapshotName": name})
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self.find_image(name)
            if found:
                return found
            if time.time() > deadline:
                die("OVHcloud image '{}' was still not active after {} s".format(name, self.IMAGE_WAIT))
            log("  - {} is still being saved, waiting".format(name))
            time.sleep(self.IMAGE_INTERVAL)

    def _pick_flavor(self, vm_cpu, vm_mem_mb, vm_name):
        """No stable name/vCPU/RAM table is possible here — flavorId is a per-region UUID, so this
        does a real flavor-list call and picks the smallest one satisfying both constraints."""
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        flavors = self._api("GET", "/cloud/project/{}/flavor?region={}".format(
            self.service_name, self.region)) or []
        candidates = [f for f in flavors if f.get("vcpus", 0) >= int(vm_cpu)
                      and (f.get("ram", 0) / 1024.0) >= needed_mem_gb]
        if not candidates:
            die("OVHcloudBackend found no flavor in region '{}' big enough for VM '{}' ({} vCPU / "
                "{} MiB)".format(self.region, vm_name, vm_cpu, vm_mem_mb))
        candidates.sort(key=lambda f: (f.get("vcpus", 0), f.get("ram", 0)))
        return candidates[0]["id"]

    # extra_disks are Block Storage volumes of the type of their class, DATA_DISK_CLASS for a disk that names none.
    # A volume is attached once its status is "available" and deleted once it is "available" again after its detach;
    # that status is asked for this many times, this many seconds apart.
    DATA_DISKS = True
    DATA_DISK_TYPES = {"standard": "classic", "ssd": "high-speed", "fast": "high-speed-gen2"}
    DATA_DISK_CLASS = "ssd"
    VOLUME_WAIT_TRIES = 24
    VOLUME_WAIT_INTERVAL = 5

    def _volume_path(self, suffix="") -> str:
        """The API path of this project's volumes, followed by `suffix`."""
        return "/cloud/project/{}/volume{}".format(self.service_name, suffix)

    def _volume_available(self, volume_id) -> bool:
        """Wait for the volume to be "available". False when it did not become so in time."""
        for _attempt in range(self.VOLUME_WAIT_TRIES):
            if (self._api("GET", self._volume_path("/{}".format(volume_id))) or {}).get("status") == "available":
                return True
            time.sleep(self.VOLUME_WAIT_INTERVAL)
        return False

    def _data_volumes(self, vm_name) -> list:
        """The volumes create_vm() made for `vm_name`'s extra disks that still exist, found by name
        (data_disk_name())."""
        prefix = data_disk_name(vm_name, 1)[:-1]
        listed = self._api("GET", self._volume_path("?region={}".format(self.region))) or []
        return sorted((volume for volume in listed
                       if str(volume.get("name") or "").startswith(prefix)
                       and str(volume["name"])[len(prefix):].isdigit()), key=lambda volume: str(volume["name"]))

    def _create_data_disks(self, vm_name, data_disks) -> None:
        """Create one empty volume per entry of `data_disks` (see data_disks_of()) and attach it to the instance
        named `vm_name`. Raises RuntimeError or KeyError when a volume cannot be created or attached."""
        instance = self._find_instance(vm_name)
        for number, disk in enumerate(data_disks, 1):
            name = data_disk_name(vm_name, number)
            volume = self._api("POST", self._volume_path(), {
                "name": name, "region": self.region, "size": disk["size"],
                "type": self.DATA_DISK_TYPES[disk["type"] or self.DATA_DISK_CLASS]})
            if not self._volume_available(volume["id"]):
                raise RuntimeError("volume '{}' did not become available".format(name))
            self._api("POST", self._volume_path("/{}/attach".format(volume["id"])), {"instanceId": instance["id"]})

    def _delete_volume(self, volume) -> None:
        """Delete `volume` once it is available. A volume that stays is reported, since it keeps being billed."""
        problem = "it did not become available"
        try:
            if self._volume_available(volume["id"]):
                self._api("DELETE", self._volume_path("/{}".format(volume["id"])))
                return
        except RuntimeError as e:
            problem = str(e)
        _lc.warn("OVHcloud volume '{}' could not be deleted and is still billed — delete it by hand: {}".format(
            volume.get("name", volume["id"]), problem))

    def _order_catalog(self) -> dict:
        """The public cloud order catalog of the account's subsidiary, which sets the currency. The subsidiary is
        read from GET /me, so a consumer key limited to /cloud/project raises RuntimeError."""
        subsidiary = cloud_prices.cached(("ovh-subsidiary", self.consumer_key),
                                         lambda: (self._api("GET", "/me") or {})["ovhSubsidiary"])
        return cloud_prices.cached(
            ("ovh-catalog", self.endpoint, subsidiary),
            lambda: cloud_prices.http_json("{}/order/catalog/public/cloud?ovhSubsidiary={}".format(
                self.endpoint, subsidiary)))

    def _volume_cost_line(self, disk) -> dict:
        """The cost line of the volume create_vm() makes of one extra disk, at the catalog's price per GiB of its
        type."""
        volume_type = self.DATA_DISK_TYPES.get(disk["type"] or self.DATA_DISK_CLASS, disk["type"])

        def volume():
            rate, currency = cloud_prices.ovh_volume_hourly(self._order_catalog(), volume_type)
            return rate * int(disk["size"]), currency

        return cloud_prices.priced(cloud_prices.DISK, "{} volume, {} GiB".format(volume_type, disk["size"]), volume)

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: one line per disk, see _volume_cost_line()."""
        return [self._volume_cost_line(disk) for disk in data_disks or []]

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: the hourly price of the flavor's plan in the public cloud order catalog of
        the account's subsidiary (_order_catalog()). Disk and public address are part of the flavor. A consumer key
        limited to /cloud/project gives an unknown line.
        """
        flavor_id = cloud_instance_type or self._pick_flavor(vm_cpu, vm_mem_mb, "cost estimate")
        try:
            flavor = self._api("GET", "/cloud/project/{}/flavor/{}".format(self.service_name, flavor_id)) or {}
        except RuntimeError as e:
            return [cloud_prices.line(cloud_prices.COMPUTE, flavor_id, note=str(e))]

        def compute():
            plan_code = (flavor.get("planCodes") or {}).get("hourly")
            if not plan_code:
                raise LookupError("OVHcloud flavor {} has no hourly plan".format(flavor_id))
            return cloud_prices.ovh_hourly(self._order_catalog(), plan_code)

        return [cloud_prices.priced(cloud_prices.COMPUTE, flavor.get("name") or flavor_id, compute)]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return an IPv4 public address from the instance's ipAddresses list (entries shaped {"ip": ..., "type": "public" or
        "private", "version": 4}). Falls back to a private address. Returns None if the instance does not exist or has no IP yet.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        addrs = instance.get("ipAddresses") or []
        public = next((a["ip"] for a in addrs if a.get("type") == "public" and a.get("version") == 4), None)
        if public:
            return public
        private = next((a["ip"] for a in addrs if a.get("ip")), None)
        return private

    def list_used_macs(self):
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        instance = self._find_instance(vm_name)
        status = (instance or {}).get("status")
        if not instance or status != "ACTIVE":
            log("  {}KEEP CHECK{} \"{}{}{}\": not ACTIVE on OVHcloud (status: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("OVHcloud instance '{}' not found — cannot reboot".format(vm_name))
        try:
            self._api("POST", "/cloud/project/{}/instance/{}/reboot".format(
                self.service_name, instance["id"]), {"type": "hard"})
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance or {}).get("status", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        """
        Bring the instance back: unshelve when stop_vm() shelved it (its status then starts with SHELVED), start
        otherwise. Unshelving restores the instance from the snapshot shelving made and deletes that snapshot.
        """
        action = "unshelve" if self.vm_state(vm_name).startswith("SHELVED") else "start"
        self._instance_action(vm_name, action)

    def stop_vm(self, vm_name):
        """
        Shelve the instance: OVHcloud keeps the disk as a snapshot and the instance's main address, and releases
        everything else. A plain stop would keep the whole instance on the bill, which is why this is the shelve
        and not the stop; start_vm() unshelves it again.
        """
        self._instance_action(vm_name, "shelve")

    def stop_billing_note(self):
        return ("OVHcloud: shelved rather than stopped, which bills the snapshot of its disk instead of the "
                "instance (a stop would bill in full). A monthly instance is only free of charge for a whole "
                "month shelved: unshelving it at all bills that month. Unshelving takes longer than a start.")

    def _instance_action(self, vm_name, action):
        instance = self._find_instance(vm_name)
        if not instance:
            die("OVHcloud instance '{}' not found — cannot {}".format(vm_name, action))
        try:
            self._api("POST", "/cloud/project/{}/instance/{}/{}".format(
                self.service_name, instance["id"], action))
        except RuntimeError as e:
            die(str(e))

    def open_vm_ports(self, vm_name, ports):
        """OVHcloud Public Cloud instances accept inbound traffic unless a firewall/security group
        you set up says otherwise — nothing for lab-in-a-box to open."""
        if ports:
            log("- open_ports: OVHcloud Public Cloud lets inbound traffic in by default — nothing to "
                "open (add rules yourself if this project filters traffic)")

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the first IPv4 entry in the instance's ipAddresses list whose type is
        "private". An instance has one only when it is attached to a private network (vRack). None otherwise.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        addrs = instance.get("ipAddresses") or []
        return next((a["ip"] for a in addrs
                     if a.get("type") == "private" and a.get("version") == 4 and a.get("ip")), None)

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the prefix on the guest's own primary interface
        (guest_subnet_cidr()). OVHcloud does publish a subnet CIDR (cloud.network.Subnet's cidr), but only for a
        private network in a region, which this project does not create; the interface the instance is actually
        reached on is what another site has to route to. None when `vm_name` is not given or the guest cannot be
        asked.
        """
        if not vm_name:
            return None
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        instance = self._find_instance(vm_name)
        volumes = self._data_volumes(vm_name)
        try:
            for volume in volumes:
                for instance_id in volume.get("attachedTo") or []:
                    self._api("POST", self._volume_path("/{}/detach".format(volume["id"])),
                              {"instanceId": instance_id})
            if instance:
                self._api("DELETE", "/cloud/project/{}/instance/{}".format(self.service_name, instance["id"]))
        except RuntimeError as e:
            die(str(e))
        for volume in volumes:
            self._delete_volume(volume)

    def public_images(self) -> list:
        """VMBackend.public_images() override: OVHcloud's public Linux images in this region, by image ID."""
        listed = self._api("GET", "/cloud/project/{}/image?region={}&osType=linux".format(
            self.service_name, self.region)) or []
        return [{"id": str(i.get("id") or ""), "name": str(i.get("name") or ""), "arch": ""}
                for i in listed if i.get("id") and str(i.get("visibility") or "public") == "public"]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'ovhcloud' backend — set it to a real "
                "OVHcloud Public Cloud imageId (UUID) for region '{}'".format(vm_name, self.region))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def places(self) -> list:
        """VMBackend.places() override: the regions of this Public Cloud project, by name ("DE1")."""
        return [str(region) for region in self._api("GET", "/cloud/project/{}/region".format(self.service_name)) or []]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_flavor()'s live API call and
        # uses the given OVHcloud flavorId verbatim. The flavorId is a per-region UUID; see this
        # class's docstring for why there is no stable name.
        flavor_id = cloud_instance_type or self._pick_flavor(vm_cpu, vm_mem, vm_name)

        body = {
            "name": vm_name,
            "flavorId": flavor_id,
            "imageId": iso_image,
            "region": self.region,
            "userData": self._user_data_by_vm.get(vm_name, ""),
        }
        log("Creating VM '{}' on OVHcloud (flavorId={}, region={})".format(vm_name, flavor_id, self.region))
        try:
            self._api("POST", "/cloud/project/{}/instance".format(self.service_name), body)
        except RuntimeError as e:
            die(str(e))

        # ipAddresses are not populated until well after BUILDING completes, so get_ip() polls.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        ip_address = _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)
        if data_disks:
            try:
                self._create_data_disks(vm_name, data_disks)
            except (RuntimeError, KeyError, TypeError) as e:
                die("VM '{}' was created, but not all of its extra disks: {}".format(vm_name, e))
        return ip_address

    def host_resources(self):
        return 9999, 999999, 999999
