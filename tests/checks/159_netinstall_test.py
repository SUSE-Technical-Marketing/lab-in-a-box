#!/usr/bin/env python3
# libs/netinstall.py and LibvirtBackend's netboot/kernel_iso — see 159_netinstall.sh.
import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import backends  # noqa: E402
from backend_patch import patch_backends  # noqa: E402
import netinstall  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def dies(fn, *args, **kwargs):
    with mock.patch.object(netinstall, "die", side_effect=SystemExit("die")):
        try:
            fn(*args, **kwargs)
        except SystemExit:
            return True
    return False


# ── checksums and publishing ───────────────────────────────────────────────────────────────────────────────────────
src = Path(tempfile.mkdtemp())
(src / "k").write_bytes(b"kernel")
(src / "r").write_bytes(b"root")
sums = src / "release.sha512"
sums.write_text("{}  k\n{} *r\nnot a line\n".format(hashlib.sha512(b"kernel").hexdigest(),
                                                     hashlib.sha512(b"root").hexdigest()))
check("published_digests: sha512sum's two columns, binary-mode names too, other lines ignored",
      netinstall.published_digests(sums.as_uri(), "sha512") == {"k": hashlib.sha512(b"kernel").hexdigest(),
                                                                 "r": hashlib.sha512(b"root").hexdigest()})
web = Path(tempfile.mkdtemp()) / "www"
assets = [("k", (src / "k").as_uri()), ("r", (src / "r").as_uri())]
netinstall.publish_assets(assets, web, sums.as_uri())
check("publish_assets: every file downloaded and recorded as verified",
      (web / "k").read_bytes() == b"kernel" and (web / "r.sha512-verified").is_file())
with mock.patch.object(netinstall.urllib.request, "urlretrieve") as fetch:
    netinstall.publish_assets(assets, web, sums.as_uri())
check("publish_assets: a verified copy is not fetched again", not fetch.called)
(src / "bad").write_bytes(b"tampered")
sums.write_text(sums.read_text() + "{}  bad\n".format("0" * 128))
check("publish_assets: a file that does not match its checksum is removed and the run dies",
      dies(netinstall.publish_assets, [("bad", (src / "bad").as_uri())], web, sums.as_uri())
      and not (web / "bad").exists())
check("publish_assets: a file the checksum list does not name is refused",
      dies(netinstall.publish_assets, [("other", (src / "k").as_uri())], web, sums.as_uri()))

# ── staging on the hypervisor ──────────────────────────────────────────────────────────────────────────────────────
with mock.patch.object(netinstall, "fetch_source_image") as fetched, \
        mock.patch.object(netinstall, "ssh_run", return_value=subprocess.CompletedProcess([], 1, "", "")), \
        mock.patch.object(netinstall, "scp_to", return_value=subprocess.CompletedProcess([], 0)) as copied:
    paths = netinstall.stage_assets("kvm1", "/iso/", [("k", (src / "k").as_uri()), ("i", "https://h/i.iso")],
                                    sums.as_uri())
check("stage_assets: the paths in ISO_LOC, in order", paths == ["/iso/k", "/iso/i"])
check("stage_assets: an http(s) URL is downloaded on the hypervisor and verified there",
      fetched.call_args[0][:4] == ("kvm1", "/iso/", "i", "https://h/i.iso")
      and fetched.call_args[1] == {"digest_url": sums.as_uri(), "algo": "sha512"})
check("stage_assets: a file of this node is verified here and copied over",
      copied.call_args[0] == ("kvm1", str(src / "k"), "/iso/k"))
with mock.patch.object(netinstall, "ssh_run", return_value=subprocess.CompletedProcess(
        [], 0, hashlib.sha512(b"kernel").hexdigest() + "  /iso/k\n", "")), \
        mock.patch.object(netinstall, "scp_to") as copied:
    netinstall.stage_assets("kvm1", "/iso", [("k", (src / "k").as_uri())], sums.as_uri())
check("stage_assets: a copy already there with the right checksum is not copied again", not copied.called)

# ── iPXE and the PXE section ───────────────────────────────────────────────────────────────────────────────────────
check("ipxe_script: DHCP, then the kernel with its command line and the initrd",
      netinstall.ipxe_script("http://a/k", "http://a/i", "x=1") == "#!ipxe\ndhcp\nkernel http://a/k x=1\n"
                                                                     "initrd http://a/i\nboot\n")
with mock.patch.object(netinstall.subprocess, "run", return_value=subprocess.CompletedProcess(
        [], 0, "192.168.88.1 dev eth1 src 192.168.88.73 uid 0 \\    cache\n", "")):
    check("interface_towards: the device of the route to the address", netinstall.interface_towards("192.168.88.1")
          == "eth1")
    check("pxe_section: ipxe-uefi in proxy mode on the interface and the network of the gateway",
          netinstall.pxe_section({}, "192.168.88.1", "255.255.255.0") == {
              "pxe_mode": "ipxe-uefi", "pxe_bridge": "eth1", "pxe_dhcp_mode": "proxy",
              "pxe_dhcp_proxy_subnet": "192.168.88.0"})
    check("pxe_section: the lab's own values win",
          netinstall.pxe_section({"pxe": {"pxe_bridge": "br9", "pxe_dhcp_mode": "full"}}, "10.0.0.1", "8") == {
              "pxe_mode": "ipxe-uefi", "pxe_bridge": "br9", "pxe_dhcp_mode": "full"})
with mock.patch.object(netinstall.subprocess, "run", return_value=subprocess.CompletedProcess([], 2, "", "")):
    check("pxe_section: no interface towards the gateway dies", dies(netinstall.pxe_section, {}, "10.9.9.1", "24"))

# ── LibvirtBackend's config_methods ────────────────────────────────────────────────────────────────────────────────
backend = backends.LibvirtBackend("qemu+ssh://root@kvm1/system", remote_host="kvm1", vm_img_loc="/vms",
                                  lab_setup_path="/srv")
backend._graphics = lambda: "vnc,listen=0.0.0.0"
installs = []
backend._virt_install = lambda *a, **k: installs.append(a) or subprocess.CompletedProcess(a, 0)
net = "bridge=br0,mac.address=52:54:00:00:00:01,model=virtio"
backend.create_vm("h1", 8, 16384, 250, net, config_method="netboot")
args = installs[-1]
check("netboot: an empty disk first, then the network, on UEFI without Secure Boot",
      "size=250,path=/vms/h1.qcow2,sparse=no,bus=virtio,boot.order=1" in args
      and net + ",boot.order=2" in args and "--import" not in args
      and any(a.startswith("uefi,loader={}".format(netinstall.OVMF_CODE)) for a in args))
with mock.patch.object(backends._lc, "reset_to_disk_boot", return_value=True) as reset:
    backend.create_vm("h2", 8, 16384, 250, net, config_method="kernel_iso", boot_kernel="/iso/k",
                      boot_initrd="/iso/i", boot_cmdline="a=b", boot_media="/iso/h.iso")
args = installs[-1]
check("kernel_iso: the release kernel and initrd with the command line, the ISO attached, waiting for the install",
      any("kernel=/iso/k,initrd=/iso/i,cmdline=a=b" in a for a in args)
      and "path=/iso/h.iso,device=cdrom,readonly=on" in args and args[-2:] == ("--wait", "-1"))
check("kernel_iso: then the domain is started on its own disk", reset.call_args[0] == ("kvm1", backend.virt_srv, "h2"))
with patch_backends("log"), patch_backends("ssh_run") as ssh:
    for method in ("netboot", "kernel_iso"):
        backend.copy_vm_image("", "h1", 250, config_method=method)
check("copy_vm_image: nothing is copied for a node its installer fills", not ssh.called)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all netinstall checks passed")
