#!/usr/bin/env python3
# Part of lab-in-a-box — the libvirt/KVM VM backend.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_libvirt.py — LibvirtBackend, the VMBackend of libvirt/KVM (backend "libvirt" in a lab definition).
"""


import json
import os
import re
import shlex
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import image_catalogue
import ipalloc
import netinstall
import provisioning
from lab_creation import (
    _RED, _YELLOW, _RESET, _empty, log, die, ssh_run, run_libvirt_tool, resolve_install_type, setup_salt,
    resolve_kvm_host, locate_kvm_host, ensure_iso_install_tree,
)
import lab_creation as _lc
from backend_base import _mac_lock, POWER_POLL_SECONDS, _reachable_for_keep, _check_or_generate_mac, VMBackend


class LibvirtBackend(VMBackend):
    """
    The default backend. Talks to a libvirt hypervisor over `virsh --connect <virt_srv>` and
    provisions files and images over SSH to `remote_host`. The constructor keeps virt_srv, remote_host,
    vm_img_loc, lab_setup_path and iso_loc as instance state.

    remote_host, iso_loc, vm_img_loc and lab_setup_path are optional. Operations that only need virt_srv
    (delete_vm, reboot_vm, vm_is_reusable, check_or_generate_mac, list_used_macs) do not require them.
    """

    NAME = "libvirt"
    HYPERVISOR = True
    NETBOOT = True
    CATALOGUE_NAME = "kvm"

    NESTED_VIRTUALIZATION = True
    DATA_DISKS = True

    def __init__(self, virt_srv, remote_host=None, iso_loc=None, vm_img_loc=None, lab_setup_path=None):
        self.virt_srv = virt_srv
        self.remote_host = remote_host
        self.iso_loc = iso_loc
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path

    def _virsh(self, *args, **kwargs):
        """See run_libvirt_tool()'s docstring: local virsh with --connect
        when available (unchanged, everywhere it already is), SSH to
        self.remote_host running against qemu:///system otherwise."""
        return run_libvirt_tool("virsh", self.remote_host, self.virt_srv, args, **kwargs)

    def _virt_install(self, *args, **kwargs):
        """Same fallback as _virsh(), for virt-install."""
        return run_libvirt_tool("virt-install", self.remote_host, self.virt_srv, args, **kwargs)

    def _graphics(self):
        """virt-install --graphics value: spice, or vnc when the hypervisor's
        domcapabilities list graphics types without spice (SLES 16's QEMU).
        Queried once per backend; spice when the query fails."""
        if getattr(self, "_graphics_value", None) is None:
            r = self._virsh("domcapabilities", capture_output=True, text=True, check=False)
            out = str(getattr(r, "stdout", "") or "")
            no_spice = r.returncode == 0 and "<graphics supported='yes'>" in out \
                and "<value>spice</value>" not in out
            self._graphics_value = "{},listen=0.0.0.0".format("vnc" if no_spice else "spice")
        return self._graphics_value

    def _virt_xml(self, *args, **kwargs):
        """Same fallback as _virsh(), for virt-xml (edits an already-defined domain's
        XML in place, as used by create_vm()'s autoinstall branch)."""
        return run_libvirt_tool("virt-xml", self.remote_host, self.virt_srv, args, **kwargs)

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        """
        for_existing=False (default) → placing a NEW VM: uses resolve_kvm_host()
        (resource-based selection across KVM_HOSTS, or the sole configured host).
        for_existing=True → an operation on an EXISTING VM (destroy/reboot/reuse
        check): uses locate_kvm_host() instead, which asks each host directly
        rather than re-running selection (see locate_kvm_host()'s docstring for
        why the two must never be conflated). Moved here verbatim from
        get_backend() — zero behavior change, just relocated to where a
        second backend's own resolve() can now live alongside it.
        """
        if for_existing:
            remote_host, virt_srv = locate_kvm_host(definition, vm_name, config)
        else:
            remote_host, virt_srv = resolve_kvm_host(definition, vm_name, config, vm_img_loc)
        return cls(virt_srv, remote_host=remote_host, iso_loc=iso_loc,
                   vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    # ── MAC / domain introspection ──────────

    def list_used_macs(self):
        """
        Returns (all_domain_lines, mac_by_domain) — the raw `virsh list --all
        --name` output lines and a {domain: lowercased_mac} map built from
        each domain's first vnet interface.
        """
        domains = self._virsh(
            "list", "--all", "--name",
            capture_output=True, text=True,
        ).stdout.splitlines()
        domains = [d.strip() for d in domains if d.strip()]

        mac_by_domain = {}
        for dom in domains:
            domif = self._virsh(
                "domiflist", dom,
                capture_output=True, text=True,
            ).stdout
            for line in domif.splitlines():
                if not line[:1].isspace():
                    continue
                fields = line.split()
                if len(fields) >= 5 and re.match(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$", fields[4].lower()):
                    mac_by_domain[dom] = fields[4].lower()
                    break
        return domains, mac_by_domain

    def vm_exists(self, vm_name):
        """True when a domain by this name is defined on this backend's host."""
        result = self._virsh(
            "dominfo", vm_name,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        """Validate or generate the MAC for a VM — see _check_or_generate_mac()'s
        docstring (this backend's own list_used_macs() supplies the map of
        MACs already in use)."""
        with _mac_lock:
            _, mac_by_domain = self.list_used_macs()
            return _check_or_generate_mac(mac_by_domain, vm_name, mymac, definition, bridge, vm_net_model)

    def vm_network(self, bridge):
        """
        {"mygw", "mymask"} of the network on this hypervisor's bridge `bridge` (ipalloc.bridge_network()), read over
        SSH from a remote host, or {} when the host or the bridge says nothing.
        """
        def ip_json(*args):
            if self.remote_host:
                out = ssh_run(self.remote_host, " ".join(["ip", "-j", "-4"] + [shlex.quote(a) for a in args]),
                              capture=True, check=False)
            else:
                out = subprocess.run(["ip", "-j", "-4"] + list(args), stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, universal_newlines=True)
            try:
                return json.loads(getattr(out, "stdout", "") or "[]")
            except ValueError:
                return []
        return ipalloc.bridge_network(ip_json("addr", "show", "dev", bridge), ip_json("route", "show", "default"),
                                      bridge)

    def list_used_ips(self):
        """
        The addresses this hypervisor can see: the leases of every libvirt network it serves, and the neighbour
        table of the host itself, which holds whatever its bridges have been talking to. Best effort, since a
        hypervisor that answers neither still leaves ipalloc its other sources.
        """
        found = set()
        networks = self._virsh("net-list", "--name", capture_output=True, text=True, check=False)
        for net in (getattr(networks, "stdout", "") or "").split():
            leases = self._virsh("net-dhcp-leases", net, capture_output=True, text=True, check=False)
            found.update(ipalloc.ips_in_text(getattr(leases, "stdout", "") or ""))
        if self.remote_host:
            neighbours = ssh_run(self.remote_host, "ip -4 neigh show", capture=True, check=False)
        else:
            neighbours = subprocess.run(["ip", "-4", "neigh", "show"], stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, universal_newlines=True)
        found.update(ipalloc.ips_in_text(getattr(neighbours, "stdout", "") or ""))
        return found

    def vm_is_reusable(self, vm_name, mymac, myip):
        """
        Returns True when the VM should be kept, False when it must be destroyed
        and recreated. Checks in order: running on hypervisor, MAC matches (only
        when mymac is set), DNS resolves to expected IP, SSH accessible with
        default credentials. Any failed check returns False (safe default =
        recreate).
        """
        # stdout=PIPE/stderr=PIPE/universal_newlines=True, not
        # capture_output=/text= (Python 3.7+ only) — see targets.py's
        # check_ssh_only_reachability() for the identical fix and why.
        state = self._virsh(
            "domstate", vm_name, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        ).stdout.strip()
        if state != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on hypervisor (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False

        if not _empty(mymac):
            _, mac_by_domain = self.list_used_macs()
            actual_mac = mac_by_domain.get(vm_name)
            if mymac.lower() != (actual_mac or "NOT_FOUND"):
                log("  {}KEEP CHECK{} \"{}{}{}\": MAC mismatch (want \"{}\", got \"{}\") — will recreate".format(
                    _YELLOW, _RESET, _RED, vm_name, _RESET, mymac, actual_mac or "none"))
                return False
        return _reachable_for_keep(vm_name, myip)

    def vm_state(self, vm_name):
        """The domain's own virsh state ("running", "shut off", "paused", …), or "not found"."""
        result = self._virsh("domstate", vm_name, capture_output=True, text=True, check=False)
        state = (getattr(result, "stdout", "") or "").strip()
        return state if result.returncode == 0 and state else "not found"

    def start_vm(self, vm_name):
        """Power the domain on. A domain that is already running is left alone rather than treated as a failure."""
        if self.vm_state(vm_name) == "running":
            return
        result = self._virsh("start", vm_name, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            die("virsh start failed for '{}': {}".format(vm_name, (getattr(result, "stderr", "") or "").strip()))

    def stop_vm(self, vm_name, timeout=120):
        """
        Shut the domain down, keeping its definition and its disks. ACPI first (`virsh shutdown`, the guest's own
        orderly shutdown), and `virsh destroy` once `timeout` seconds have passed without it going down, because an
        ACPI signal often does not reach a guest in this nested-virt setup — the same graceful-then-forceful
        escalation reboot_vm() and delete_vm() use.
        """
        if self.vm_state(vm_name) == "not found":
            die("no domain '{}' on this hypervisor — cannot stop it".format(vm_name))
        self._virsh("shutdown", vm_name, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.vm_state(vm_name) in ("shut off", "not found"):
                return
            time.sleep(POWER_POLL_SECONDS)
        log("- '{}' did not shut down in {}s — powering it off".format(vm_name, timeout))
        self._virsh("destroy", vm_name, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    def reboot_vm(self, vm_name):
        """
        Reboot a VM. A guest-side reboot is preferred over virsh or ACPI, because in this nested-virt environment
        `virsh reset` can boot back into an older transactional-update snapshot, and ACPI signals often do not reach the
        guest in time.

        If the guest is reachable over SSH, the method runs `reboot` inside the guest and returns at once. The resulting
        broken pipe or connection reset is the expected outcome. Callers poll for the guest to come back with
        check_ssh_conn(). The virsh-mediated ACPI and reset sequence is used only when the guest is not reachable over SSH,
        since there is no other way to intervene in that case.
        """
        try:
            probe = socket.create_connection((vm_name, 22), timeout=3)
            probe.close()
            reachable = True
        except OSError:
            reachable = False

        if reachable:
            ssh_run(vm_name, "sync && reboot", check=False)
            return

        self._virsh("reboot", vm_name, check=False)
        event = self._virsh(
            "event", vm_name, "--event", "lifecycle", "--timeout", "120",
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        if event.returncode == 0:
            return

        log("- \"{}{}{}\" did not reboot — trying a graceful shutdown+start cycle".format(_RED, vm_name, _RESET))
        self._virsh("shutdown", vm_name, check=False)
        stopped = self._virsh(
            "event", vm_name, "--event", "lifecycle", "--timeout", "120",
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        # stdout=PIPE/stderr=PIPE/universal_newlines=True, not
        # capture_output=/text= (Python 3.7+ only) — same fix as
        # vm_is_reusable() above.
        state = self._virsh(
            "domstate", vm_name,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, check=False,
        )
        if stopped.returncode == 0 or "shut off" in (state.stdout or ""):
            self._virsh("start", vm_name, check=False)
            return

        log("- \"{}{}{}\" did not shut down cleanly either — forcing a hard power cycle "
            "(last resort; may lose a just-written transactional-update snapshot)".format(
                _RED, vm_name, _RESET))
        self._virsh("reset", vm_name, check=False)

    def delete_vm(self, vm_name):
        """
        Remove a VM and all its storage from the hypervisor, in two calls:

          1. destroy: force power-off if the domain is running. It does not remove the definition, so calling it on a
             stopped domain is harmless.
          2. undefine --nvram --remove-all-storage: deletes the disk images and the NVRAM/UEFI vars file, and removes the
             definition.

        The definition must still exist when step 2 runs. An undefine issued before destroy would remove the definition
        while the domain is running, and the later --remove-all-storage call would then fail with "domain not found" and
        leave the disk image behind.
        """
        log("Deleting VM '{}'".format(vm_name))
        self._virsh("destroy", vm_name,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        self._virsh("undefine", vm_name, "--nvram", "--remove-all-storage",
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    def _require_host_arch(self, vm_name: str) -> None:
        """Die when the lab asks for an architecture (VM_ARCH) this hypervisor does not have. A VM runs on its
        host's own processor: another architecture would be emulated, far too slowly for a lab node."""
        if not self.arch:
            return
        answer = ssh_run(self.remote_host, "uname -m", check=False, capture=True)
        host_arch = {"aarch64": "arm64"}.get((answer.stdout or "").strip(), (answer.stdout or "").strip())
        if host_arch and host_arch != self.arch:
            die("VM '{}': VM_ARCH is '{}' but KVM host {} is {} — place the node on a host of that architecture "
                "(location)".format(vm_name, self.arch, self.remote_host, host_arch))

    def _product_image_file(self, product: str) -> str:
        """
        The file in ISO_LOC on this hypervisor that holds product `product` (a name of the image catalogue,
        libs/image_catalogue.py): downloaded and verified first when the catalogue names where it is published, else
        the newest file matching the product's pattern. Dies when the hypervisor has no such file, saying which file
        to put there and where it comes from.
        """
        found = image_catalogue.kvm_image(product, self.arch or self.DEFAULT_ARCH)
        if found.url:
            _lc.fetch_source_image(self.remote_host, self.iso_loc, found.file, found.url, "", found.checksum_url)
            return found.file
        # The pattern is left unquoted for the hypervisor's shell to expand; it holds file-name characters only.
        listing = ssh_run(self.remote_host, "cd {} && ls -t {} 2>/dev/null | head -1".format(
            shlex.quote(self.iso_loc), found.file), check=False, capture=True)
        newest = (listing.stdout or "").strip()
        if not newest:
            die("no image of '{}' in {}:{} — put a file named like {} there (from {})".format(
                product, self.remote_host, self.iso_loc, found.file, found.obtain or "its vendor"))
        return newest

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", disk_format="qcow2", source_sha256=""):
        """
        Copy a QCOW2 source image and resize it on the hypervisor, landing
        it at the exact path create_vm()'s own disk_format expects
        (<vm_name>.qcow2, or <vm_name>.raw — see create_vm's docstring for
        why "raw" exists at all).

        iso_image can be:
        - A product name of the image catalogue ("sles16", "debian13"; see _product_image_file())
        - A local filename (looked for in ISO_LOC)
        - A URL (http://, https://, ftp://, file://; mirrors separated by spaces) — fetched once
          into ISO_LOC on the hypervisor and checked against source_sha256
          (lab_creation.fetch_source_image)
        - A local file path — copied directly

        source_sha256 can be:
        - A checksum value to validate the image
        - A URL to fetch the checksum from
        - A local file path to read the checksum from

        install_iso, netboot, kernel_iso: the disk is created empty by
        virt-install, so there's nothing to copy or resize.

        disk_format="raw": the source is genuinely QCOW2 content — a plain
        `cp` renamed to .raw would NOT be a valid raw disk (QCOW2 has its
        own container format/header), so this converts via `qemu-img
        convert -O raw`, not cp, when raw is requested. This is the one
        place the QCOW2->raw conversion cost is ever paid — once, here, at
        creation time — never later against an already-built multi-GB
        appliance image (see build_lab_usb.py / the plan's own reasoning
        for choosing raw from the start instead of converting at the end).
        """
        if config_method in ("install_iso", "netboot", "kernel_iso"):
            log("- {}: skipping base image copy (disk created by virt-install)".format(config_method))
            return

        from source_utils import is_url

        ext = "raw" if disk_format == "raw" else "qcow2"
        dest = "{}/{}.{}".format(self.vm_img_loc, vm_name, ext)

        # Handle SOURCE_IMAGE: can be URL, local filename in ISO_LOC, or local file path
        if is_url(iso_image):
            # A verified copy in ISO_LOC on the KVM host (setup_lab.py fetches it first; cached then)
            image = _lc.image_file_name(iso_image)
            sha256, sha256_url = _lc.source_checksum(source_sha256)
            _lc.fetch_source_image(self.remote_host, self.iso_loc, image, iso_image, sha256, sha256_url)
            src_q = shlex.quote("{}/{}".format(self.iso_loc, image))
        elif image_catalogue.kvm_image(iso_image, self.arch or self.DEFAULT_ARCH):
            src_q = shlex.quote("{}/{}".format(self.iso_loc, self._product_image_file(iso_image)))
        else:
            # Local file handling (backward compatible)
            # Check if it's a local file path or just a filename
            if "/" in iso_image or "\\" in iso_image:
                # It's a file path
                src_q = shlex.quote(iso_image)
            else:
                # It's a filename in ISO_LOC
                src_q = shlex.quote("{}/{}".format(self.iso_loc, iso_image))
        dest_q = shlex.quote(dest)

        log("- Copy the image for the new VM \"{}{}{}\"".format(_RED, vm_name, _RESET))
        if disk_format == "raw":
            result = ssh_run(self.remote_host, "qemu-img convert -O raw {} {}".format(src_q, dest_q), check=False)
            if result.returncode != 0:
                die("Failed to convert image for vm \"{}\" to raw".format(vm_name))
        else:
            result = ssh_run(self.remote_host, "cp {} {}".format(src_q, dest_q), check=False)
            if result.returncode != 0:
                die("Failed to copy image for vm  \"{}\"".format(vm_name))

        log("- Resize to {}G".format(vm_dsk_gb))
        result = ssh_run(self.remote_host, "qemu-img resize -f {} {} {}".format(
            ext, dest_q, shlex.quote("{}G".format(vm_dsk_gb))), check=False)
        if result.returncode != 0:
            die("Failed to resize VM image \"{}\" to \"{}G\"".format(vm_name, vm_dsk_gb))

        if disk_format == "raw":
            # GPT keeps a backup header and partition table at the end of the disk. Growing a raw
            # image with qemu-img resize leaves that backup in the middle of the disk, so the raw
            # path relocates it. qcow2 disks are created at their final size and never grown, so
            # this applies to raw images only.
            log("- Repair GPT backup header/table after resize (raw disks only)")
            result = ssh_run(self.remote_host, "sgdisk -e {}".format(dest_q), check=False)
            if result.returncode != 0:
                die("Failed to repair GPT backup header on \"{}\" after resize".format(vm_name))

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        os_variant="slem5.4", boot="uefi", config_method="",  # boot: "uefi", "firmware=bios", "hd", …
        extra_disks=None, extra_filesystems=None, vm_dsk_bus="virtio",
        ign_file=None, com_file=None, salt_states="",
        install_type="", iso_image="", iso_loc="", mydns="",
        vcluster="", mymac=None,  # unused here — already embedded in `network` by check_or_generate_mac()
        disk_format="qcow2",  # "qcow2" (default, unchanged) or "raw" — see below
        vm_machine="",  # "" (default, unchanged) lets virt-install pick its own
                         # machine type (currently q35) — see below for why this
                         # ever needs overriding
        cloud_instance_type="",  # unused here — a cloud-backend-only override (see setup_vm.py's
                                  # own call site); accepted and ignored so setup_vm.py can pass
                                  # it unconditionally without needing to know which backend it's
                                  # talking to.
        open_ports=None,  # unused here — an AWS-only override (see AWSBackend.create_vm()'s own
                           # _ensure_security_group_access()); accepted and ignored for the same
                           # reason as cloud_instance_type above — this is the only backend
                           # without a trailing **kwargs, so it needs every cloud-only kwarg
                           # listed explicitly or setup_vm.py's unconditional call breaks it.
        nested_virtualization="",  # "true" gives the VM the host's own CPU, see below
        data_disks=None,  # the lab's extra_disks: [{"size": GiB, ...}], an image file each, see below
        provisioning_base_url="",  # lab_creation.cfg's PROVISIONING_BASE_URL, see libs/provisioning.py
        provisioning_tls_verify="",  # lab_creation.cfg's PROVISIONING_TLS_VERIFY, see libs/provisioning.py
        boot_kernel="", boot_initrd="", boot_cmdline="", boot_media="",  # config_method "kernel_iso" only
    ):
        """
        Create a VM on a KVM hypervisor with virt-install. Each config_method has its own branch:

            ""              → Ignition + Combustion (SLE Micro default)
            "install_iso"   → full OS install from an installer ISO: autoyast, kickstart or preseed (via --location and
                              --extra-args, blocks with --wait -1), or Ubuntu autoinstall (via --cdrom and a seed CDROM
                              built with mkisofs, also --wait -1)
            "iso-cloud-init"→ a stub that creates no VM
            "netboot"       → an empty disk and the network as the next boot device: the first boot netboots the
                              product's installer (libs/netinstall.py), every later one uses the installed disk
            "kernel_iso"    → boot_kernel and boot_initrd (paths on the hypervisor) booted with boot_cmdline and
                              the ISO boot_media attached, waiting until the installer powers the node off; the
                              domain is then started on its own disk (libs/netinstall.py)
            "virt_customize"→ the image is already configured by prepare_virt_customize_for_vm(); boot it directly
            "cloud-init"    → cloud-init ISO attached as a cdrom, then a 3-minute wait, optional salt state apply,
                              eject, reboot

        extra_disks entries look like "/dev/sdb,bus=scsi" or "UUID=xxx,bus=sata": a path or UUID= reference, with an
        optional per-disk bus override.

        data_disks entries (see data_disks_of()) each become an empty image file of that size next to the VM's own,
        "<vm>-data<N>.qcow2", allocated in full like the system disk and removed with the VM. Their "type" and
        "iops" say nothing on a hypervisor and are not read.

        nested_virtualization "true" adds --cpu host-passthrough, so the guest sees the host CPU's virtualization
        extensions and can run virtual machines of its own. The hypervisor's KVM module must itself allow nesting.

        vm_machine overrides the machine type. The default is q35, chosen by virt-install and libosinfo. Some old guests
        do not boot under q35: a 2015-era CentOS 7 GenericCloud image stops in a dracut emergency shell, because its
        virtio-blk root disk does not appear in time under the PCIe topology. Setting `--machine pc` (the legacy i440fx
        chipset) boots the same disk. The field is empty by default, so images that already boot are unchanged.
        """
        vm_img_loc = self.vm_img_loc
        remote_host = self.remote_host
        lab_setup_path = self.lab_setup_path

        log("Creating VM '{}'".format(vm_name))
        self._require_host_arch(vm_name)

        # Normalise boot flag: "uefi=off" / "bios" / "legacy" → "firmware=bios"
        _BIOS_ALIASES = {"uefi=off", "bios", "legacy"}
        boot_flag = "firmware=bios" if boot in _BIOS_ALIASES else boot

        extra_disk_args = []
        for dsk in (extra_disks or []):
            bus_match = re.search(r",bus=([a-z]+)", dsk)
            dsk_bus_override = bus_match.group(1) if bus_match else ""
            dsk_path = dsk.split(",")[0]
            if "UUID" in dsk_path:
                lookup = ssh_run(
                    remote_host,
                    "lsblk -o UUID,PATH | grep {} | cut -d' ' -f2".format(dsk_path.replace("UUID=", "")),
                    capture=True, check=False,
                )
                dsk_path = lookup.stdout.strip()
            extra_bus = dsk_bus_override or vm_dsk_bus or "virtio"
            extra_disk_args += ["--disk", "path={},bus={}".format(dsk_path, extra_bus)]

        data_disk_args = []
        for number, disk in enumerate(data_disks or [], 1):
            data_disk_args += ["--disk", "size={},path={}/{}-data{}.qcow2,sparse=no,bus={}".format(
                disk["size"], vm_img_loc, vm_name, number, vm_dsk_bus or "virtio")]
        extra_disk_args += data_disk_args

        extra_fs_args = []
        for fs in (extra_filesystems or []):
            extra_fs_args += ["--filesystem", fs]

        # disk_format="raw" is a deliberate, narrow exception to this
        # project's usual QCOW2-everywhere convention — used only for the
        # USB-delivery lab-host VM, whose own disk needs to be `dd`-able
        # directly onto a USB block device afterward (QCOW2's own container
        # format isn't). ".raw" filename + an explicit driver.type, same
        # dotted virt-install syntax already used for sparse=/boot.order=
        # above.
        disk_ext = "raw" if disk_format == "raw" else "qcow2"
        disk_type_arg = ",driver.type=raw" if disk_format == "raw" else ""
        base_args = [
            "--name", vm_name, "--autostart",
            "--boot", boot_flag, "--vcpus", str(vm_cpu), "--memory", str(vm_mem),
            "--os-variant", os_variant, "--import",
            "--disk", "size={},path={}/{}.{},sparse=no,bus={},boot.order=1{}".format(
                vm_dsk_gb, vm_img_loc, vm_name, disk_ext, vm_dsk_bus or "virtio", disk_type_arg),
            "--graphics", self._graphics(),
            "--network", network, "--noautoconsole",
        ]
        if vm_machine:
            base_args += ["--machine", vm_machine]
        cpu_args = ["--cpu", "host-passthrough"] if str(nested_virtualization).lower() == "true" else []
        base_args += cpu_args

        if config_method == "":
            ign = ign_file or vm_name
            com = com_file or vm_name
            qemu_args = (
                "-fw_cfg name=opt/com.coreos/config,"
                "file={}/ignition/{} "
                "-fw_cfg name=opt/org.opensuse.combustion/script,"
                "file={}/combustion/{}".format(lab_setup_path, ign, lab_setup_path, com)
            )
            # "--qemu-commandline", qemu_args (two argv elements) makes
            # argparse (virt-install's CLI parser) treat qemu_args as a new
            # option rather than this one's value, since it starts with "-"
            # (-fw_cfg ...) — "expected one argument". The single
            # --qemu-commandline=<value> form (bash's own
            # libs/lab_creation.bash uses this exact form) avoids the
            # ambiguity entirely.
            r = self._virt_install(
                *(base_args + extra_fs_args + extra_disk_args + ["--qemu-commandline={}".format(qemu_args)]))
            if r.returncode != 0:
                die("virt-install failed for '{}'".format(vm_name))

        elif config_method == "install_iso":
            itype = resolve_install_type(install_type, iso_image)

            if itype == "autoinstall":
                # Ubuntu 22+ subiquity: boot from --cdrom + a second "cidata" seed
                # CDROM. --wait -1 blocks until the installer powers the VM off.
                seed_local = tempfile.mktemp(prefix="seed_{}_".format(vm_name), suffix=".iso")
                seed_remote = "{}/seed_{}.iso".format(vm_img_loc, vm_name)
                mkiso = subprocess.run([
                    "mkisofs", "-J", "-l", "-R", "-V", "cidata", "-iso-level", "3",
                    "-o", seed_local,
                    "{}/install_iso/{}/user-data".format(lab_setup_path, vm_name),
                    "{}/install_iso/{}/meta-data".format(lab_setup_path, vm_name),
                ])
                if mkiso.returncode != 0:
                    die("mkisofs seed failed for '{}'".format(vm_name))
                scp = subprocess.run([
                    "scp", "-o", "StrictHostKeyChecking=accept-new", seed_local,
                    "root@{}:{}".format(remote_host, seed_remote),
                ])
                os.unlink(seed_local)
                if scp.returncode != 0:
                    die("scp seed failed for '{}'".format(vm_name))

                # A bare --cdrom leaves the install ISO without boot priority, so the firmware falls
                # through to the empty disk. A domain-level --boot cdrom,hd device list sets the order.
                #
                # Subiquity (Ubuntu's installer) runs unattended only when 'autoinstall' is on the kernel
                # command line, regardless of the seed config. --location cannot inject it here:
                # --extra-args applies only to --location, and --location needs an install tree the
                # client can read, not a path on the remote hypervisor. The ISO's casper/vmlinuz and
                # initrd are therefore extracted on the hypervisor with xorriso and booted directly via
                # --boot kernel=,initrd=,cmdline=autoinstall. --cdrom stays attached because the
                # extracted initrd mounts it as the install source.
                vmlinuz_remote = "{}/{}_vmlinuz".format(vm_img_loc, vm_name)
                initrd_remote = "{}/{}_initrd".format(vm_img_loc, vm_name)
                extract = ssh_run(
                    remote_host,
                    "rm -f '{v}' '{i}' && xorriso -osirrox on -indev '{iso_loc}/{iso_image}' "
                    "-extract /casper/vmlinuz '{v}' -extract /casper/initrd '{i}'".format(
                        v=vmlinuz_remote, i=initrd_remote, iso_loc=iso_loc, iso_image=iso_image),
                    check=False)
                if extract.returncode != 0:
                    die("failed to extract installer kernel/initrd from '{}' for '{}'".format(
                        iso_image, vm_name))

                log("- Installing Ubuntu via autoinstall + seed CDROM (blocks until installer finishes)…")
                r = self._virt_install(
                    "--name", vm_name, "--vcpus", str(vm_cpu), "--memory", str(vm_mem),
                    "--os-variant", os_variant or "ubuntu24.04",
                    "--boot", "kernel={},initrd={},cmdline=autoinstall".format(vmlinuz_remote, initrd_remote),
                    "--cdrom", "{}/{}".format(iso_loc, iso_image),
                    "--disk", "size={},path={}/{}.qcow2,sparse=no,bus={}".format(
                        vm_dsk_gb, vm_img_loc, vm_name, vm_dsk_bus or "virtio"),
                    "--disk", "path={},device=cdrom,readonly=on".format(seed_remote),
                    *(extra_disk_args + [
                        "--graphics", self._graphics(),
                        "--network", network, "--noautoconsole", "--wait", "-1",
                    ]))
                ssh_run(remote_host, "rm -f '{}' '{}' '{}'".format(
                    seed_remote, vmlinuz_remote, initrd_remote), check=False)
                if r.returncode != 0:
                    die("virt-install (autoinstall) failed for '{}'".format(vm_name))

                # The direct kernel/initrd boot is valid only for the installer's first boot, and the seed
                # cdrom is stale once the install is done — see lab_creation.reset_to_disk_boot().
                if not _lc.reset_to_disk_boot(self.remote_host, self.virt_srv, vm_name, seed_remote):
                    die("failed to reset '{}' to disk boot after autoinstall".format(vm_name))
                return

            # A bare hypervisor-local path here fails with "Cannot access install
            # tree on remote connection" whenever virt-install runs on a
            # different host than the hypervisor (this project's own default
            # architecture) — see ensure_iso_install_tree()'s own docstring for
            # the full explanation and why Ubuntu's --cdrom-based autoinstall
            # branch above never hit this. Serves the ISO over HTTP directly
            # from the hypervisor instead, which works the same way regardless
            # of where virt-install itself runs.
            location_arg = ensure_iso_install_tree(remote_host, iso_loc, iso_image)
            answer_file = "{}/lab_creation/install_iso/{}.{}".format(
                provisioning.base_url(mydns, provisioning_base_url), vm_name,
                {"autoyast": "xml", "kickstart": "ks", "preseed": "preseed"}[itype])
            extra_args = provisioning.installer_args(itype, answer_file, provisioning.tls_verify(provisioning_tls_verify))

            log("- Installing via {} (this will block until the installer finishes)…".format(itype))
            r = self._virt_install(
                "--name", vm_name, "--vcpus", str(vm_cpu), "--memory", str(vm_mem),
                "--os-variant", os_variant,
                # This call builds its own argv, so it must pass --boot itself. Without it virt-install
                # falls back to its legacy-BIOS default, while the kickstart bootloader and the domain
                # firmware must agree with VM_BOOT (uefi by default).
                "--boot", boot_flag,
                "--location", location_arg,
                "--extra-args", "{} console=ttyS0,115200n8".format(extra_args),
                "--disk", "size={},path={}/{}.qcow2,sparse=no,bus={},boot.order=1".format(
                    vm_dsk_gb, vm_img_loc, vm_name, vm_dsk_bus or "virtio"),
                *(extra_disk_args + [
                    "--graphics", self._graphics(),
                    "--network", network, "--noautoconsole", "--wait", "-1",
                ]))
            if r.returncode != 0:
                die("virt-install (install_iso) failed for '{}'".format(vm_name))
            # Installer powered off the VM — bring it back up and mark autostart
            self._virsh("autostart", vm_name)
            self._virsh("start", vm_name)

        elif config_method == "iso-cloud-init":
            pass

        elif config_method == "netboot":
            r = self._virt_install(*netinstall.netboot_vm_args(
                vm_name, vm_cpu, vm_mem, vm_dsk_gb, vm_img_loc, network, os_variant, self._graphics()),
                *(cpu_args + data_disk_args))
            if r.returncode != 0:
                die("virt-install (netboot) failed for '{}'".format(vm_name))

        elif config_method == "kernel_iso":
            r = self._virt_install(*netinstall.kernel_iso_vm_args(
                vm_name, vm_cpu, vm_mem, vm_dsk_gb, vm_img_loc, network, os_variant, self._graphics(),
                boot_kernel, boot_initrd, boot_cmdline, boot_media), *(cpu_args + data_disk_args))
            if r.returncode != 0:
                die("virt-install (kernel_iso) failed for '{}'".format(vm_name))
            if not _lc.reset_to_disk_boot(remote_host, self.virt_srv, vm_name):
                die("could not take '{}' off its installer kernel".format(vm_name))

        elif config_method == "virt_customize":
            # Image already fully configured by prepare_virt_customize_for_vm() —
            # boot it directly, no provisioning kernel args, no extra cdrom.
            r = self._virt_install(*(base_args + extra_fs_args + extra_disk_args))
            if r.returncode != 0:
                die("virt-install failed for '{}'".format(vm_name))

        elif config_method == "cloud-init":
            ci_iso = "{}/{}_ci.iso".format(vm_img_loc, vm_name)
            r = self._virt_install(*(base_args + extra_fs_args + extra_disk_args +
                                      ["--disk", "{},device=cdrom".format(ci_iso)]))
            if r.returncode != 0:
                die("virt-install for cloud-init failed for '{}'".format(vm_name))

            log("  - Waiting 3 minutes")
            time.sleep(180)

            if salt_states:
                log("  - applying salt states")
                setup_salt(vm_name, salt_states, lab_setup_path)
                for state in salt_states.split():
                    subprocess.run(["salt-ssh", "-i", "-v", "--update-roster", vm_name, "state.apply", state])

            log("  - eject media")
            self._virsh("change-media", vm_name, "--eject", ci_iso, check=False)

            log("- reboot node")
            self._virsh("reboot", vm_name, check=False)

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """
        Copy the provisioning materials needed for the install to the
        hypervisor.

        config_method:
          "virt_customize" / "install_iso" → nothing to copy — both are already
            entirely hypervisor-side (virt-customize) or automation-VM-HTTP-side
            (install_iso answer files), same early return as bash.
          ""  (ignition+combustion, the default) → rsync the per-VM combustion
            file and ignition file, then chmod them world-readable.
          anything else (e.g. "cloud-init") → rsync the per-VM template_* output
            files, then build a NoCloud cidata ISO from them on the hypervisor.
        """
        remote_host = self.remote_host
        lab_setup_path = self.lab_setup_path
        vm_img_loc = vm_img_loc or self.vm_img_loc

        log("- Copy accross the lab setup materials")
        mkdir_test = ssh_run(remote_host, "[[ -d {0}/ ]] || mkdir -p {0}/".format(lab_setup_path), check=False)
        if mkdir_test.returncode != 0:
            die("failed creating new folder {}".format(lab_setup_path))

        if config_method in ("virt_customize", "install_iso"):
            return

        if config_method == "":
            r = ssh_run(remote_host, "mkdir -p {}/{{combustion,ignition}}".format(lab_setup_path), check=False)
            if r.returncode != 0:
                die("failed creating combustion/ignition folders on {}".format(remote_host))

            r = subprocess.run(["rsync", "-aqv",
                                 "{}/combustion/{}".format(lab_setup_path, vm_name),
                                 "root@{}:{}/combustion/".format(remote_host, lab_setup_path)])
            if r.returncode != 0:
                die("failed to rsync combustion file for '{}'".format(vm_name))

            r = subprocess.run(["rsync", "-aqv",
                                 "{}/ignition/{}.ign".format(lab_setup_path, vm_name),
                                 "root@{}:{}/ignition/".format(remote_host, lab_setup_path)])
            if r.returncode != 0:
                die("failed to rsync ignition file for '{}'".format(vm_name))

            r = ssh_run(remote_host, "chmod 0644 {0}/ignition/* {0}/combustion/*".format(lab_setup_path), check=False)
            if r.returncode != 0:
                die("failed to chmod ignition/combustion files on {}".format(remote_host))
        else:
            r = ssh_run(remote_host, "mkdir -p {}/{}".format(lab_setup_path, config_method), check=False)
            if r.returncode != 0:
                die("failed creating '{}' folder on {}".format(config_method, remote_host))

            # bash relied on an unquoted shell glob (${_vm_name}*) which bash itself
            # expands before invoking rsync — expand it the same way here.
            sources = sorted(str(p) for p in Path(lab_setup_path, config_method).glob("{}*".format(vm_name)))
            if not sources:
                die("no '{}' files found for '{}' in {}/{}".format(config_method, vm_name, lab_setup_path, config_method))
            r = subprocess.run(["rsync", "-aqv"] + sources +
                                ["root@{}:{}/{}/".format(remote_host, lab_setup_path, config_method)])
            if r.returncode != 0:
                die("failed to rsync '{}' files for '{}'".format(config_method, vm_name))

            # vm_name is interpolated unquoted into the 'for i in {vm}*' and '${i/{vm}_/}' patterns on
            # purpose: bash pattern expansion needs the unquoted glob. Every other use of vm_name here
            # is shlex.quote()'d, so a name with spaces or shell metacharacters cannot break or inject
            # into the remote command.
            ci_iso = shlex.quote("{}/{}_ci.iso".format(vm_img_loc, vm_name))
            tmp_iso = shlex.quote("/tmp/ci_{}.iso".format(vm_name))
            remote_cmd = (
                "cd {lsp_q}; "
                "for i in {vm}*; do cp \"${{i}}\" \"/tmp/${{i/{vm}_/}}\"; done ; "
                "rm -f {ci_iso}; "
                "mkisofs -J -l -R -V cidata -iso-level 3 -o {tmp_iso} "
                "/tmp/user-data /tmp/meta-data /tmp/network-config "
                "&& mv {tmp_iso} {ci_iso}"
            ).format(lsp_q=shlex.quote("{}/{}/".format(lab_setup_path, config_method)),
                      vm=vm_name, ci_iso=ci_iso, tmp_iso=tmp_iso)
            r = ssh_run(remote_host, remote_cmd, check=False)
            if r.returncode != 0:
                die("failed to build cidata ISO for '{}'".format(vm_name))

    def host_resources(self):
        """
        Return free vCPUs, free memory (MiB) and free disk (MiB) on self.vm_img_loc for this backend's host, over SSH.
        Raises RuntimeError or ValueError on any query failure. The caller, typically select_kvm_host, treats that host as
        disqualified instead of failing the whole selection.

        virsh runs locally on `host` (qemu:///system), not through self.virt_srv's qemu+ssh:// URI. The command already runs
        on that host over SSH, and a second SSH hop back to the same host would wait for an unaccepted host key when run
        unattended.
        """
        host = self.remote_host
        vm_img_loc = self.vm_img_loc
        total_cpus = int(_lc.ssh_output(host, "nproc"))

        running = [d for d in _lc.ssh_output(
            host, "virsh --connect qemu:///system list --name").splitlines() if d.strip()]
        used_cpus = 0
        for dom in running:
            used_cpus += int(_lc.ssh_output(
                host, "virsh --connect qemu:///system vcpucount --current {}".format(dom.strip())))
        free_cpu = max(total_cpus - used_cpus, 0)

        free_mem = int(_lc.ssh_output(host, "free -m | awk '/^Mem:/{print $7}'"))
        free_disk = int(re.sub(r"[^0-9]", "", _lc.ssh_output(
            host, "df -BM --output=avail {} | tail -1".format(vm_img_loc))))

        return free_cpu, free_mem, free_disk
