#!/usr/bin/env python3
# Part of lab-in-a-box: installing a product from its own installer, by netboot or from its ISO, onto lab nodes.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/netinstall.py: what any product that installs only from its own installer needs to put that installer on a
node on a KVM hypervisor, by one of two methods:

    pxe   netboot. The node's disk is empty and comes first in its boot order, so its first boot falls through to
          the network: iPXE fetches the product's kernel, initrd and root image over HTTP from the automation
          node and runs the installer, and every later boot uses the installed disk. Nothing is staged on the
          hypervisor.
    iso   the product's ISO attached to the node, booted through the product's own kernel and initrd. No PXE or
          DHCP service is needed and the node is served nothing but its answer file; the files are staged on the
          hypervisor, verified against their published checksums.

It is product-neutral: a product module (libs/harvester.py) names its assets, its kernel command line and the
answer file each node installs from, and this module serves or stages them and builds the VM.

    publish_assets(assets, web_root, digest_url, algo)    download into the HTTP tree the nodes netboot from
    stage_assets(host, iso_loc, assets, digest_url, algo) put them in ISO_LOC on a KVM host
    ipxe_script(kernel_url, initrd_url, cmdline)          an iPXE boot script
    netboot_vm_args(...), kernel_iso_vm_args(...)         virt-install arguments of the two methods
    pxe_section(definition, nodes, address_of_gateway)    the lab's "pxe" section for PXEService's ipxe-uefi mode

`assets` is a list of (file name, URL) pairs. The checksums are read from `digest_url`, a file in sha*sum's own
two-column format, and a file whose name it does not list is refused.
"""
import hashlib
import ipaddress
import shlex
import subprocess
import urllib.request
from pathlib import Path

from lab_creation import DIGESTS, die, fetch_source_image, log, scp_to, ssh_run

METHOD_PXE = "pxe"
METHOD_ISO = "iso"

# UEFI firmware without Secure Boot: iPXE's ipxe.efi is not signed for a VM's Secure Boot database, and the plain
# "--boot uefi" shorthand picks the Secure Boot variant on SUSE hypervisors.
OVMF_CODE = "/usr/share/qemu/ovmf-x86_64-code.bin"
OVMF_VARS = "/usr/share/qemu/ovmf-x86_64-vars.bin"


def published_digests(digest_url: str, algo: str) -> dict:
    """{file name: digest} from the sha*sum-format file at `digest_url`; dies when it cannot be read."""
    try:
        with urllib.request.urlopen(digest_url, timeout=60) as resp:
            text = resp.read().decode("utf-8", "replace")
    except OSError as e:
        die("could not read the checksums at {}: {}".format(digest_url, e))
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and len(parts[0]) == DIGESTS[algo]:
            out[parts[1].lstrip("*").rsplit("/", 1)[-1]] = parts[0].lower()
    return out


def _file_digest(path: Path, algo: str) -> str:
    """The `algo` digest of the file at `path`, read in 1 MiB blocks."""
    h = hashlib.new(algo)
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def publish_assets(assets, web_root: Path, digest_url: str, algo: str = "sha512") -> None:
    """
    Download each (name, url) of `assets` into `web_root`, the HTTP tree a netbooting node fetches its installer
    from, and verify it against `digest_url`. A copy already verified (recorded beside it in <name>.<algo>-verified)
    is not fetched again; a copy that does not match is removed and the run dies.
    """
    web_root.mkdir(parents=True, exist_ok=True)
    digests = published_digests(digest_url, algo)
    for name, url in assets:
        dest = web_root / name
        marker = web_root / "{}.{}-verified".format(name, algo)
        expected = digests.get(name) or die("{} lists no {} checksum for {}".format(digest_url, algo, name))
        if dest.is_file() and marker.is_file() and marker.read_text().strip() == expected:
            log("- {} already present and verified".format(name))
            continue
        log("- Downloading {}".format(url))
        try:
            urllib.request.urlretrieve(url, str(dest))
        except OSError as e:
            die("could not download {}: {}".format(url, e))
        if _file_digest(dest, algo) != expected:
            dest.unlink()
            die("{} does not match its published {} checksum".format(name, algo))
        marker.write_text(expected + "\n")


def stage_assets(host: str, iso_loc: str, assets, digest_url: str, algo: str = "sha512") -> list:
    """
    Put each (name, url) of `assets` in `iso_loc` on KVM host `host`, verified against `digest_url`, and return
    their paths there, in order. An http(s) URL is downloaded on the host itself (lab_creation.fetch_source_image);
    a file:// URL names a file on this automation node, which is verified here and copied over.
    """
    paths = []
    digests = None
    for name, url in assets:
        dest = "{}/{}".format(iso_loc.rstrip("/"), name)
        if url.startswith("file://"):
            if digests is None:
                digests = published_digests(digest_url, algo)
            local = Path(urllib.request.url2pathname(url[len("file://"):]))
            expected = digests.get(name) or die("{} lists no {} checksum for {}".format(digest_url, algo, name))
            if _file_digest(local, algo) != expected:
                die("{} does not match its published {} checksum".format(local, algo))
            present = ssh_run(host, "{}sum {} 2>/dev/null".format(algo, shlex.quote(dest)), capture=True,
                              check=False).stdout.split()
            if not present or present[0] != expected:
                log("- Copying {} to {}".format(local, host))
                if scp_to(host, str(local), dest).returncode != 0:
                    die("could not copy {} to {}:{}".format(local, host, dest))
        else:
            fetch_source_image(host, iso_loc, name, url, digest_url=digest_url, algo=algo)
        paths.append(dest)
    return paths


def ipxe_script(kernel_url: str, initrd_url: str, cmdline: str) -> str:
    """An iPXE script that takes an address by DHCP, then boots `kernel_url` with `cmdline` and `initrd_url`."""
    return "#!ipxe\ndhcp\nkernel {} {}\ninitrd {}\nboot\n".format(kernel_url, cmdline, initrd_url)


def _firmware(ovmf_code: str, ovmf_vars: str) -> str:
    return "uefi,loader={},loader.readonly=yes,loader.type=pflash,nvram.template={}".format(ovmf_code, ovmf_vars)


def netboot_vm_args(vm_name: str, vm_cpu, vm_mem, vm_dsk_gb, vm_img_loc: str, network: str, os_variant: str,
                    graphics: str, ovmf_code: str = OVMF_CODE, ovmf_vars: str = OVMF_VARS) -> list:
    """
    virt-install arguments for a node that netboots its installer: an empty disk with boot.order 1 and `network`
    (a --network value) with boot.order 2. Once one device has a boot.order libvirt follows the per-device order,
    so the empty disk falls through to the network on the first boot only.
    """
    return ["--name", vm_name, "--autostart", "--boot", _firmware(ovmf_code, ovmf_vars),
            "--vcpus", str(vm_cpu), "--memory", str(vm_mem), "--os-variant", os_variant,
            "--disk", "size={},path={}/{}.qcow2,sparse=no,bus=virtio,boot.order=1".format(
                vm_dsk_gb, vm_img_loc.rstrip("/"), vm_name),
            "--network", "{},boot.order=2".format(network),
            "--graphics", graphics, "--noautoconsole"]


def kernel_iso_vm_args(vm_name: str, vm_cpu, vm_mem, vm_dsk_gb, vm_img_loc: str, network: str, os_variant: str,
                       graphics: str, kernel: str, initrd: str, cmdline: str, iso: str,
                       ovmf_code: str = OVMF_CODE, ovmf_vars: str = OVMF_VARS) -> list:
    """
    virt-install arguments for a node installed from an ISO: `kernel` and `initrd` (paths on the hypervisor) booted
    directly with `cmdline`, `iso` attached as a CD-ROM, waiting until the installer powers the node off. The
    caller then takes the domain off the installer kernel (lab_creation.reset_to_disk_boot).
    """
    return ["--name", vm_name, "--boot", "{},kernel={},initrd={},cmdline={}".format(
                _firmware(ovmf_code, ovmf_vars), kernel, initrd, cmdline),
            "--vcpus", str(vm_cpu), "--memory", str(vm_mem), "--os-variant", os_variant,
            "--disk", "size={},path={}/{}.qcow2,sparse=no,bus=virtio,boot.order=1".format(
                vm_dsk_gb, vm_img_loc.rstrip("/"), vm_name),
            "--disk", "path={},device=cdrom,readonly=on".format(iso),
            "--network", network, "--graphics", graphics, "--noautoconsole", "--wait", "-1"]


def interface_towards(address: str) -> str:
    """The name of the interface of this host that reaches `address` (`ip -o route get`), or "" when none does."""
    r = subprocess.run(["ip", "-o", "route", "get", address], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                       universal_newlines=True)
    words = (r.stdout or "").split()
    return words[words.index("dev") + 1] if r.returncode == 0 and "dev" in words[:-1] else ""


def pxe_section(definition: dict, gateway: str, netmask: str) -> dict:
    """
    The lab's "pxe" section for PXEService's ipxe-uefi mode, the lab's own values first. What it leaves out is
    taken from the lab's network: dnsmasq listens on this automation node's interface towards `gateway`, and
    answers in proxy mode, only PXE requests and no address leases, for the network of `gateway` with `netmask`,
    which is safe on a bridge shared with a real DHCP server.
    """
    own = dict(definition.get("pxe") or {})
    own.setdefault("pxe_mode", "ipxe-uefi")
    if not own.get("pxe_bridge"):
        own["pxe_bridge"] = interface_towards(gateway) or die(
            "no interface of this automation node reaches the lab's gateway {}; set pxe.pxe_bridge".format(gateway))
    own.setdefault("pxe_dhcp_mode", "proxy")
    if own["pxe_dhcp_mode"] == "proxy" and not own.get("pxe_dhcp_proxy_subnet"):
        own["pxe_dhcp_proxy_subnet"] = str(ipaddress.ip_network("{}/{}".format(gateway, netmask),
                                                                strict=False).network_address)
    return own
