#!/usr/bin/env python3
# Part of lab-in-a-box — the Harvester VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_harvester.py — HarvesterBackend, the VMBackend of Harvester (backend "harvester" in a lab definition).
"""


import json
import re
import subprocess
import time
from pathlib import Path

import image_catalogue
from lab_creation import _RED, _YELLOW, _RESET, _empty, log, die
from backend_base import (
    _mac_lock, POWER_POLL_SECONDS, _reachable_for_keep, _check_or_generate_mac, _parse_k8s_cpu, _parse_k8s_memory,
    VMBackend,
)


class HarvesterBackend(VMBackend):
    """
    Provisions guest VMs on an existing, externally managed Harvester cluster instead of a
    KVM/libvirt hypervisor. This backend consumes a cluster that already exists, as LibvirtBackend
    consumes an existing KVM host. It is separate from scripts/install_harvester, which installs
    Harvester components inside an RKE2 or K3s cluster.

    Requirements and limits:
      - config_method="cloud-init" only. Ignition and Combustion have no KubeVirt equivalent.
      - Single cluster. The kubeconfig and namespace come from /etc/lab_creation.cfg
        (HARVESTER_KUBECONFIG and HARVESTER_NAMESPACE), not from per-node lab-JSON fields.
      - The cluster must share the bridge and L2 segment of the automation VM, so the existing DNS and
        BIND logic applies unchanged. This backend does not configure cluster networking.
      - copy_vm_image() imports the image of a product the image catalogue (libs/image_catalogue.py) names a
        download for in its "harvester" block: a VirtualMachineImage named after the publisher's release, which
        Harvester downloads itself and which later labs reuse. Harvester is given no checksum: it accepts a
        SHA-512 only. Any other SOURCE_IMAGE is a VirtualMachineImage the operator imported beforehand, named
        after it (or after the catalogue's "image" for that product); the backend exits with a clear error if
        it is missing, rather than creating a VM without a boot disk.
      - With HARVESTER_NETWORK set in /etc/lab_creation.cfg, create_vm() attaches the VM to an existing
        Multus NetworkAttachmentDefinition ("<namespace>/<name>", or a bare name in HARVESTER_NAMESPACE).
        The VM then gets a LAN-routable IP, which the DNS and SSH conventions need. The backend exits with a
        clear error if the NAD is missing and never creates one. The physical network (which NIC, which
        VLAN) is a cluster-level decision for the operator. Without HARVESTER_NETWORK the VM uses the pod
        network, and that address is not reachable through the DNS and SSH conventions.

    Resource shapes come from the current Kubernetes and Harvester CRDs. VirtualMachine is kubevirt.io/v1.
    VirtualMachineImage is harvesterhci.io/v1beta1. NetworkAttachmentDefinition is k8s.cni.cncf.io/v1,
    referenced from the VM's networks[] entry through multus.networkName as "<namespace>/<name>". The VM
    interface keeps the bridge binding for both pod and Multus networks. A DataVolume that boots from an
    existing image needs the harvesterhci.io/imageId annotation ("<namespace>/<image-name>") and the
    image's status.storageClassName, which Harvester generates per image ("longhorn-image-<suffix>").
    create_vm() reads that value from the VirtualMachineImage at run time. virtctl start, stop and
    restart control the VM lifecycle.
    """

    NAME = "harvester"
    # How long Harvester is given to download an image, and how often it is asked, in seconds.
    IMAGE_IMPORT_TIMEOUT = 3600
    IMAGE_IMPORT_POLL = 10

    def __init__(self, kubeconfig, namespace="default", vm_img_loc=None, lab_setup_path=None,
                 network_attachment=None):
        self.kubeconfig = kubeconfig
        self.namespace = namespace
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        # <namespace>/<name> of an existing Multus NetworkAttachmentDefinition
        # (k8s.cni.cncf.io/v1) — see create_vm()'s docstring for why this backend
        # doesn't create one itself. None (the default) preserves the original
        # pod-network behavior — backward compatible, no config change required.
        self.network_attachment = network_attachment

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        kubeconfig = config.get("HARVESTER_KUBECONFIG")
        if not kubeconfig:
            die("backend 'harvester' requires HARVESTER_KUBECONFIG to be set in /etc/lab_creation.cfg "
                "(VM '{}')".format(vm_name))
        namespace = config.get("HARVESTER_NAMESPACE") or "default"
        network_attachment = config.get("HARVESTER_NETWORK") or None
        return cls(kubeconfig, namespace=namespace, vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path,
                   network_attachment=network_attachment)

    def _kubectl(self, *args, **kwargs):
        return subprocess.run(
            ["kubectl", "--kubeconfig", self.kubeconfig, "-n", self.namespace] + list(args), **kwargs)

    def _virtctl(self, *args, **kwargs):
        return subprocess.run(
            ["virtctl", "--kubeconfig", self.kubeconfig, "-n", self.namespace] + list(args), **kwargs)

    @staticmethod
    def _image_name(iso_image):
        """Derive a DNS-1123-safe VirtualMachineImage name from an SOURCE_IMAGE filename."""
        base = Path(iso_image or "").stem
        return re.sub(r"[^a-z0-9-]+", "-", base.lower()).strip("-") or "image"

    def _image(self, iso_image: str) -> tuple:
        """
        (name, source) of the VirtualMachineImage SOURCE_IMAGE `iso_image` boots from. `source` is the catalogue's
        ProductImage Harvester downloads it from when it does not have it, with its URL and release known, or None
        for an image the operator provides. Dies when the publisher's index cannot tell the current release.
        """
        arch = self.arch or self.DEFAULT_ARCH
        named = image_catalogue.cloud_image(iso_image, self.NAME, arch)
        if named:
            return named, None
        found = image_catalogue.target_image(iso_image, self.NAME, arch)
        if found and found.index:
            try:
                found = image_catalogue.published(found)
            except RuntimeError as e:
                die("cannot find the current release of '{}' for Harvester: {}".format(iso_image, e))
        if not found or not found.url:
            return self._image_name(iso_image), None
        return self._image_name(found.release), found

    def _import_image(self, image_name: str, source) -> None:
        """Make Harvester download `source` (a ProductImage with its URL) as VirtualMachineImage `image_name`."""
        log("- Importing image \"{}{}{}\" into Harvester from {}".format(_RED, image_name, _RESET, source.url))
        manifest = {
            "apiVersion": "harvesterhci.io/v1beta1", "kind": "VirtualMachineImage",
            "metadata": {"name": image_name, "namespace": self.namespace},
            "spec": {"displayName": Path(source.release).stem, "sourceType": "download", "url": source.url},
        }
        result = self._kubectl("apply", "-f", "-", input=json.dumps(manifest), text=True)
        if result.returncode != 0:
            die("failed to create Harvester VirtualMachineImage '{}'".format(image_name))

    def _wait_image_imported(self, image_name: str) -> None:
        """
        Return once VirtualMachineImage `image_name` reports its condition Imported as True. Dies when it reports
        RetryLimitExceeded, or after IMAGE_IMPORT_TIMEOUT seconds, with what Harvester last said about the import.
        """
        deadline = time.time() + self.IMAGE_IMPORT_TIMEOUT
        while True:
            result = self._kubectl("get", "virtualmachineimage", image_name, "-o", "json",
                                   capture_output=True, text=True)
            status = (json.loads(result.stdout or "{}").get("status") or {}) if result.returncode == 0 else {}
            conditions = {c.get("type"): c for c in status.get("conditions") or []}
            if (conditions.get("Imported") or {}).get("status") == "True":
                return
            said = (conditions.get("Imported") or {}).get("message") or "{}% downloaded".format(
                status.get("progress", 0))
            if (conditions.get("RetryLimitExceeded") or {}).get("status") == "True":
                die("Harvester gave up importing VirtualMachineImage '{}': {}".format(image_name, said))
            if time.time() >= deadline:
                die("Harvester VirtualMachineImage '{}' was not imported within {} seconds: {}".format(
                    image_name, self.IMAGE_IMPORT_TIMEOUT, said))
            time.sleep(self.IMAGE_IMPORT_POLL)

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("HarvesterBackend only supports config_method=\"cloud-init\" (got '{}') for VM '{}'".format(
                config_method or "<empty>", vm_name))

    def vm_exists(self, vm_name):
        result = self._kubectl("get", "virtualmachine", vm_name,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return result.returncode == 0

    def list_used_macs(self):
        """Returns (vm_names, {vm_name: lowercased_mac}) from every VirtualMachineInstance's
        first interface with a MAC address."""
        result = self._kubectl("get", "vmi", "-o", "json", capture_output=True, text=True)
        if result.returncode != 0:
            return [], {}
        items = json.loads(result.stdout or "{}").get("items", [])
        names = []
        mac_by_name = {}
        for item in items:
            name = item.get("metadata", {}).get("name")
            if not name:
                continue
            names.append(name)
            interfaces = item.get("spec", {}).get("domain", {}).get("devices", {}).get("interfaces", []) or []
            for iface in interfaces:
                mac = iface.get("macAddress")
                if mac:
                    mac_by_name[name] = mac.lower()
                    break
        return names, mac_by_name

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        with _mac_lock:
            _, mac_by_name = self.list_used_macs()
            return _check_or_generate_mac(mac_by_name, vm_name, mymac, definition, bridge, vm_net_model)

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as LibvirtBackend's: True = keep, False = destroy and
        recreate. Checks the VirtualMachine's own printStatus (Running),
        then falls through to the same MAC/DNS/SSH checks."""
        result = self._kubectl("get", "virtualmachine", vm_name,
                                "-o", "jsonpath={.status.printableStatus}",
                                capture_output=True, text=True)
        status = (result.stdout or "").strip()
        if result.returncode != 0 or status != "Running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not Running on the Harvester cluster (status: {}) — "
                "will recreate".format(_YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False

        if not _empty(mymac):
            _, mac_by_name = self.list_used_macs()
            actual_mac = mac_by_name.get(vm_name)
            if mymac.lower() != (actual_mac or "NOT_FOUND"):
                log("  {}KEEP CHECK{} \"{}{}{}\": MAC mismatch (want \"{}\", got \"{}\") — will recreate".format(
                    _YELLOW, _RESET, _RED, vm_name, _RESET, mymac, actual_mac or "none"))
                return False
        return _reachable_for_keep(vm_name, myip)

    def vm_state(self, vm_name):
        """The VirtualMachine's printableStatus ("Running", "Stopped", "Starting", …), or "not found"."""
        result = self._kubectl("get", "virtualmachine", vm_name, "-o",
                                "jsonpath={.status.printableStatus}",
                                capture_output=True, text=True, check=False)
        state = (getattr(result, "stdout", "") or "").strip()
        return state if result.returncode == 0 and state else "not found"

    def start_vm(self, vm_name):
        """Power the VM on through virtctl, as reboot_vm() and delete_vm() drive it."""
        if self.vm_state(vm_name) == "not found":
            die("no Harvester VirtualMachine '{}' — cannot start it".format(vm_name))
        result = self._virtctl("start", vm_name)
        if result.returncode != 0:
            die("virtctl start failed for '{}'".format(vm_name))

    def stop_vm(self, vm_name, timeout=120):
        """
        Stop the VM through virtctl, keeping the VirtualMachine and its volumes, and wait up to `timeout` seconds
        for it to report itself stopped. virtctl's own stop is already a graceful guest shutdown.
        """
        if self.vm_state(vm_name) == "not found":
            die("no Harvester VirtualMachine '{}' — cannot stop it".format(vm_name))
        result = self._virtctl("stop", vm_name)
        if result.returncode != 0:
            die("virtctl stop failed for '{}'".format(vm_name))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.vm_state(vm_name) in ("Stopped", "not found"):
                return
            time.sleep(POWER_POLL_SECONDS)
        log("- '{}' has not reported itself stopped after {}s".format(vm_name, timeout))

    def reboot_vm(self, vm_name):
        result = self._virtctl("restart", vm_name)
        if result.returncode != 0:
            die("virtctl restart failed for '{}'".format(vm_name))

    def delete_vm(self, vm_name):
        """Graceful virtctl stop first (short timeout), then kubectl delete —
        mirrors this project's existing graceful-then-forceful pattern
        (reboot_vm's SSH-first, ACPI-then-hard-reset escalation)."""
        log("Deleting VM '{}'".format(vm_name))
        self._virtctl("stop", vm_name, timeout=30)
        result = self._kubectl("delete", "virtualmachine", vm_name, "--ignore-not-found",
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode != 0:
            die("kubectl delete virtualmachine failed for '{}'".format(vm_name))

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        image_name, source = self._image(iso_image)
        result = self._kubectl("get", "virtualmachineimage", image_name,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode != 0 and source is None:
            die("Harvester VirtualMachineImage '{}' not found in namespace '{}' — import it before deploying "
                "VM '{}': the image catalogue names no download of '{}' for Harvester".format(
                    image_name, self.namespace, vm_name, iso_image))
        if result.returncode != 0:
            self._import_image(image_name, source)
        if source is not None:
            self._wait_image_imported(image_name)

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Applies a cloud-init Secret (userdata/networkdata) that create_vm()'s
        VirtualMachine manifest references via BOTH cloudInitNoCloud.secretRef
        (userdata) and cloudInitNoCloud.networkDataSecretRef (networkdata) —
        the cloud-init files themselves are generated the same
        backend-agnostic way as for LibvirtBackend (prepare_cloud_init()),
        just delivered differently."""
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        networkdata_path = base / "{}_network-config".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))

        secret_manifest = {
            "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
            "metadata": {"name": "{}-cloudinit".format(vm_name), "namespace": self.namespace},
            "stringData": {
                "userdata": userdata_path.read_text(),
                "networkdata": networkdata_path.read_text() if networkdata_path.is_file() else "",
            },
        }
        result = self._kubectl("apply", "-f", "-", input=json.dumps(secret_manifest), text=True)
        if result.returncode != 0:
            die("failed to apply cloud-init Secret for '{}'".format(vm_name))

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        image_name = self._image(iso_image)[0]

        image_result = self._kubectl("get", "virtualmachineimage", image_name,
                                      "-o", "json", capture_output=True, text=True)
        if image_result.returncode != 0:
            die("Harvester VirtualMachineImage '{}' not found for VM '{}'".format(image_name, vm_name))
        image_status = json.loads(image_result.stdout or "{}").get("status", {}) or {}
        storage_class = image_status.get("storageClassName")
        if not storage_class:
            die("VirtualMachineImage '{}' has no status.storageClassName yet — it may still be "
                "importing; wait for it to become Ready before deploying VM '{}'".format(
                    image_name, vm_name))

        if self.network_attachment:
            nad_namespace, _, nad_name = self.network_attachment.rpartition("/")
            nad_namespace = nad_namespace or self.namespace
            nad_result = self._kubectl("get", "network-attachment-definitions.k8s.cni.cncf.io", nad_name,
                                        "-n", nad_namespace,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if nad_result.returncode != 0:
                die("Harvester NetworkAttachmentDefinition '{}' not found — pre-create it (a VLAN "
                    "network, in Harvester's own terms) before deploying VM '{}' with "
                    "HARVESTER_NETWORK set (HarvesterBackend does not create one itself)".format(
                        self.network_attachment, vm_name))
            vm_network = {"name": "default", "multus": {"networkName": self.network_attachment}}
        else:
            vm_network = {"name": "default", "pod": {}}

        secret_name = "{}-cloudinit".format(vm_name)
        # "bridge" is the KubeVirt interface binding for both pod and Multus networks. Only the
        # networks[] entry above (pod or multus) decides which network the VM gets.
        interface = {"name": "default", "bridge": {}}
        if mymac:
            interface["macAddress"] = mymac

        vm_manifest = {
            "apiVersion": "kubevirt.io/v1",
            "kind": "VirtualMachine",
            "metadata": {"name": vm_name, "namespace": self.namespace},
            "spec": {
                "running": True,
                "dataVolumeTemplates": [{
                    "metadata": {
                        "name": "{}-rootdisk".format(vm_name),
                        "annotations": {"harvesterhci.io/imageId": "{}/{}".format(self.namespace, image_name)},
                    },
                    "spec": {
                        "pvc": {
                            "accessModes": ["ReadWriteMany"],
                            "volumeMode": "Block",
                            "storageClassName": storage_class,
                            "resources": {"requests": {"storage": "{}Gi".format(vm_dsk_gb)}},
                        },
                        # A Harvester VirtualMachineImage import does not create a clonable PVC. The image is
                        # stored as a Longhorn BackingImage instead. The per-image storageClassName is backed by
                        # that BackingImage, so a source.blank PVC provisioned under it comes up pre-populated
                        # with the image content through Longhorn's CSI driver. source.pvc would need a PVC of the
                        # same name, which does not exist.
                        "source": {"blank": {}},
                    },
                }],
                "template": {
                    "metadata": {"labels": {"kubevirt.io/vm": vm_name}},
                    "spec": {
                        "domain": {
                            "cpu": {"cores": int(vm_cpu)},
                            # KubeVirt requires memory.guest or resources.limits.memory; requests alone are rejected.
                            # limits and requests are set to the same value, the memory the VM is sized for.
                            "resources": {"requests": {"memory": "{}Mi".format(vm_mem)},
                                          "limits": {"memory": "{}Mi".format(vm_mem)}},
                            "devices": {
                                "disks": [
                                    {"name": "rootdisk", "disk": {"bus": "virtio"}},
                                    {"name": "cloudinitdisk", "disk": {"bus": "virtio"}},
                                ],
                                "interfaces": [interface],
                            },
                        },
                        "networks": [vm_network],
                        "volumes": [
                            {"name": "rootdisk", "dataVolume": {"name": "{}-rootdisk".format(vm_name)}},
                            # cloudInitNoCloud reads networkdata only from networkDataSecretRef, not from the
                            # 'networkdata' key inside secretRef's target. Both fields point at the same Secret, which
                            # push_provisioning_files() populates with both keys. Without networkDataSecretRef,
                            # cloud-init falls back to DHCP on every detected interface.
                            {"name": "cloudinitdisk", "cloudInitNoCloud": {
                                "secretRef": {"name": secret_name},
                                "networkDataSecretRef": {"name": secret_name},
                            }},
                        ],
                    },
                },
            },
        }

        log("Creating VM '{}' on Harvester".format(vm_name))
        result = self._kubectl("apply", "-f", "-", input=json.dumps(vm_manifest), text=True)
        if result.returncode != 0:
            die("kubectl apply failed for VirtualMachine '{}'".format(vm_name))

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking
        logic: allocatable capacity (kubectl get nodes) minus current usage
        (kubectl top nodes, needs metrics-server), summed across the
        cluster. free_disk_mb has no cluster-wide equivalent via kubectl
        alone — returns 0 (never disqualifies a Harvester target on disk)
        until a real cluster is available to wire up Harvester's own
        storage-capacity API instead.
        """
        nodes_result = self._kubectl("get", "nodes", "-o", "json", capture_output=True, text=True)
        if nodes_result.returncode != 0:
            raise RuntimeError("kubectl get nodes failed: {}".format(nodes_result.stderr))
        nodes = json.loads(nodes_result.stdout or "{}").get("items", [])

        total_cpu_m = 0
        total_mem_ki = 0
        for n in nodes:
            alloc = n.get("status", {}).get("allocatable", {})
            total_cpu_m += _parse_k8s_cpu(alloc.get("cpu", "0"))
            total_mem_ki += _parse_k8s_memory(alloc.get("memory", "0Ki"))

        used_cpu_m = 0
        used_mem_ki = 0
        top_result = self._kubectl("top", "nodes", "--no-headers", capture_output=True, text=True)
        if top_result.returncode == 0:
            for line in top_result.stdout.splitlines():
                fields = line.split()
                if len(fields) >= 5:
                    used_cpu_m += _parse_k8s_cpu(fields[1])
                    used_mem_ki += _parse_k8s_memory(fields[3])

        free_cpu = max((total_cpu_m - used_cpu_m) // 1000, 0)
        free_mem_mb = max((total_mem_ki - used_mem_ki) // 1024, 0)
        free_disk_mb = 0
        return free_cpu, free_mem_mb, free_disk_mb
