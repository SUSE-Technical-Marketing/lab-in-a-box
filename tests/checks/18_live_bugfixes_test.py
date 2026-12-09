#!/usr/bin/env python3
# Regression tests for live-deployment bugs. SSH and subprocess calls are mocked. Run from 18_live_bugfixes.sh, in its own container (see tests/run_tests.sh).
import json
import shlex
import socket
import subprocess
import sys
from unittest import mock
import tempfile
from pathlib import Path

# Several blocks below do `backends.subprocess.run = _fake_...` — since
# `backends.subprocess` IS the same shared subprocess module object (not a
# copy), that reassigns subprocess.run GLOBALLY for the rest of this
# process, not just within backends.py. Captured here, before any of those
# run, so process_template()'s own real subprocess.run(["bash", "-c", ...])
# call (genuine heredoc rendering, nothing to mock) can be restored around
# any later prepare_install_iso() test that needs it to actually execute.
_real_subprocess_run = subprocess.run

# Tolerant of pyyaml not being installed in this container — same pattern
# already used in 11_primary_test.py/13_addon_common_test.py/
# 30_setup_harvester_cluster_test.py.
try:
    import yaml as _yaml
    _has_yaml = True
except ImportError:
    _has_yaml = False

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import services  # noqa: E402
# Every zone path depends on the target's os-release, which services.py reads over SSH; nothing here
# has a host to ask, so the default answer is an unknown family and its default zone directory.
services.detect_os = lambda hostname: {"id": "", "ver_id": "", "like": "", "ver_major": ""}
import dns_zone  # noqa: E402
import backends  # noqa: E402
import lab_creation as lc  # noqa: E402
import mgradm_common  # noqa: E402
import db_common  # noqa: E402

sys.path.insert(0, str(_REPO / "scripts"))
import apps  # noqa: E402
install_uyuni = apps.load_addon_module("install_uyuni", str(_REPO / "scripts"))  # no .py: loaded by path
import mgr_server  # noqa: E402
install_smlm = apps.load_addon_module("install_smlm", str(_REPO / "scripts"))  # no .py: loaded by path
install_postgresql = apps.load_addon_module("install_postgresql", str(_REPO / "scripts"))  # no .py: loaded by path
install_struts_demo = apps.load_addon_module("install_struts_demo", str(_REPO / "scripts"))  # no .py: loaded by path
install_wordpress = apps.load_addon_module("install_wordpress", str(_REPO / "scripts"))  # no .py: loaded by path
install_smlm_proxy = apps.load_addon_module("install_smlm_proxy", str(_REPO / "scripts"))  # no .py: loaded by path

# This test container has no local virsh/virt-install — force
# run_libvirt_tool()'s local branch so the mocked subprocess.run below is
# what actually gets called (matching the real automation VM host, which
# always has these tools locally), not the SSH-fallback branch. See
# 10_lab_creation_core_test.py's identical patch for the full rationale.
lc._has_local_binary = lambda binary: True

# add_to_dns/del_from_dns/add_service_dns also touch a LOCAL zone file
# (NAMED_ZONE_DIR / "<domain>.lan") — real absolute paths under
# /var/lib/named, which must never be touched for real in this containerized
# test. Point it at a scratch tempdir instead.
services.NAMED_ZONE_DIR = Path(tempfile.mkdtemp())

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


class FakeResult:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeSSH:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or []

    def __call__(self, hostname, cmd, **kwargs):
        self.calls.append((hostname, cmd, kwargs))
        for substr, result in self.responses:
            if substr in cmd:
                return result
        return FakeResult()


# ── An unreachable secondary DNS server must not abort provisioning ───────
# add_to_dns logs a failure for an unreachable secondary server and continues, as the bash version does.
def _dying_ssh(hostname, cmd, **kwargs):
    if kwargs.get("check", True):
        raise RuntimeError("SSH command failed (rc=255) on {}: no route to host".format(hostname))
    return FakeResult(returncode=255)


services.ssh_run = _dying_ssh
svc = services.DNSService()
# avoid a real local `systemctl restart named`; add_to_dns also restarts the masters it reached
svc.restart_named = lambda remote_servers=None: None
# the master gate waits between attempts for a server that is still booting; there is nothing to wait for here
svc._REACHABLE_DELAY = 0
# add_to_dns makes each master a master of the zone first, so the zone files and the named.conf it would
# declare them in are this check's own, not the container's /etc and /var/lib/named.
_zone_dir = tempfile.mkdtemp()
services.NAMED_ZONE_DIR = Path(_zone_dir)
services.NAMED_CONF = Path(_zone_dir) / "named.conf"
services.NAMED_CONF.write_text("")

try:
    svc.add_to_dns("vm1.mydemo.lab", "192.168.88.199", "mydemo.lab", "88.168.192",
                    remote_dns_servers=["1.2.3.4"])
    ok = True
except RuntimeError:
    ok = False
check("DNSService.add_to_dns: an unreachable secondary DNS server does not raise", ok)

try:
    svc.del_from_dns("vm1.mydemo.lab", "192.168.88.199", "mydemo.lab", "88.168.192",
                      remote_dns_servers=["1.2.3.4"])
    ok = True
except RuntimeError:
    ok = False
check("DNSService.del_from_dns: an unreachable secondary DNS server does not raise", ok)

try:
    svc.add_service_dns(
        {"nodes": {"vm1": {"myip": "192.168.88.10", "kcluster": "c1"}}},
        "c1", "rke2", "cluster1", "mydemo.lab", remote_dns_servers=["1.2.3.4"])
    ok = True
except RuntimeError:
    ok = False
check("DNSService.add_service_dns: an unreachable secondary DNS server does not raise", ok)

svc.add_service_dns(
    {"nodes": {"s1": {"myip": "192.168.88.21", "kcluster": "c2"},
               "a1": {"myip": "192.168.88.22", "kcluster": "c2", "KUBERNETES_NODE_TYPE": "agent"},
               "x1": {"myip": "192.168.88.23", "kcluster": "c2", "INSTALL_RKE2_TYPE": "agent"}}},
    "c2", "rke2", "svc2", "mydemo.lab")
_svc_lines = [l for l in (services.NAMED_ZONE_DIR / "mydemo.lab.lan").read_text().splitlines() if l.startswith("svc2")]
check("DNSService.add_service_dns: points at the KUBERNETES_NODE_TYPE agents only, the retired key is not read",
      _svc_lines == ["svc2\tIN A  192.168.88.22"])

# -- add_service_dns: cloud nodes have no static 'myip' -> fall back to each node's backend.get_ip() --
import primary  # noqa: E402


class _FakeCloudBackend:
    def __init__(self, ip):
        self._ip = ip

    def get_ip(self, vm_name):
        return self._ip


_real_get_backend = backends.get_backend
_real_load_config = primary.load_config
backends.get_backend = lambda definition, config, vm_name, **kw: _FakeCloudBackend({
    "pluto.mydemoaws.lab": "63.179.193.145", "earth.mydemoaws.lab": "63.179.193.146",
}.get(vm_name))
primary.load_config = lambda: {}

cloud_def = {"nodes": {
    "pluto.mydemoaws.lab": {"kcluster": "ai-gpu"},
    "earth.mydemoaws.lab": {"kcluster": "ai-gpu"},
    "other.mydemoaws.lab": {"kcluster": "other-cluster", "myip": "10.0.0.5"},
}}
fake = FakeSSH()
services.ssh_run = fake
svc.add_service_dns(cloud_def, "ai-gpu", "rke2", "ollama.ai-gpu", "mydemoaws.lab")
written = (Path(_zone_dir) / "mydemoaws.lab.lan").read_text()
check("add_service_dns: falls back to backend.get_ip() when no node of the cluster has a 'myip'",
      "63.179.193.145" in written and "63.179.193.146" in written)
check("add_service_dns: only asks nodes that actually belong to this cluster",
      "10.0.0.5" not in written)

warned = []
_real_warn = services.warn
services.warn = lambda msg: warned.append(msg)
backends.get_backend = lambda definition, config, vm_name, **kw: _FakeCloudBackend(None)
fake = FakeSSH()
services.ssh_run = fake
svc.add_service_dns(cloud_def, "ai-gpu", "rke2", "ollama.ai-gpu", "mydemoaws.lab")
check("add_service_dns: still just warns (never raises) when the backend fallback also finds no IP",
      len(warned) == 1 and "NOT added" in warned[0])
services.warn = _real_warn
backends.get_backend = _real_get_backend
primary.load_config = _real_load_config

# And confirm it's genuinely check=False being passed, not just a lucky
# no-op — every remote-server SSH call the two DNS-mutating paths make must
# explicitly opt out of raising.
fake = FakeSSH()
services.ssh_run = fake
# The block above left 1.2.3.4 recorded as unreachable, and that is remembered for the whole process on purpose:
# a master is probed once, not once per record. This check gives it a working SSH instead, so it has to forget.
services.DNSService._reachable_cache = {}
svc.add_to_dns("vm1.mydemo.lab", "192.168.88.199", "mydemo.lab", "88.168.192",
                remote_dns_servers=["1.2.3.4"])
remote_calls = [kw for h, c, kw in fake.calls if h == "1.2.3.4"]
check("DNSService.add_to_dns: every remote-server call passes check=False",
      len(remote_calls) >= 3 and all(kw.get("check") is False for kw in remote_calls))

# ── A stale PTR record for a reused IP is replaced ─────────────────────────
# The reverse zone keeps one PTR record per IP. A new hostname for an IP replaces the stale record.
services.ssh_run = lambda *a, **kw: FakeResult()
ptr_svc = services.DNSService()
ptr_svc.restart_named = lambda remote_servers=None: None
services.NAMED_ZONE_DIR = Path(tempfile.mkdtemp())

ptr_svc.add_to_dns("node1a.mydemo.lab", "192.168.88.142", "mydemo.lab", "88.168.192")
ptr_svc.add_to_dns("venus.mydemo.lab", "192.168.88.142", "mydemo.lab", "88.168.192")

rev_file = services.NAMED_ZONE_DIR / "88.168.192.db"
rev_lines = [l for l in rev_file.read_text().splitlines() if l.strip()]
check("DNSService.add_to_dns: reusing an IP replaces the OLD PTR record, not "
      "just adds a second one alongside it",
      not any("node1a.mydemo.lab" in l for l in rev_lines))
check("DNSService.add_to_dns: the NEW PTR record for the reused IP is present",
      any("venus.mydemo.lab" in l for l in rev_lines))
check("DNSService.add_to_dns: exactly one PTR record exists for the IP, not two",
      len([l for l in rev_lines if l.split()[:1] == ["142"] and "PTR" in l.split()]) == 1)

# A different octet must be completely unaffected by this — the removal is
# keyed on the octet as a whole token, not a substring (same node1-vs-node10
# precision _dns_add_line's own docstring documents).
services.NAMED_ZONE_DIR = Path(tempfile.mkdtemp())
ptr_svc.add_to_dns("node1.mydemo.lab", "192.168.88.1", "mydemo.lab", "88.168.192")
ptr_svc.add_to_dns("node10.mydemo.lab", "192.168.88.10", "mydemo.lab", "88.168.192")
rev_file2 = services.NAMED_ZONE_DIR / "88.168.192.db"
rev_lines2 = [l for l in rev_file2.read_text().splitlines() if l.strip()]
check("DNSService.add_to_dns: removing a stale PTR for octet '1' never touches "
      "octet '10' (no substring false-positive)",
      any("node1.mydemo.lab" in l for l in rev_lines2)
      and any("node10.mydemo.lab" in l for l in rev_lines2))


# ── No mynet_reverse: only the A record, no "<empty>.db" reverse zone file ──
services.NAMED_ZONE_DIR = Path(tempfile.mkdtemp())
fake = FakeSSH()
services.ssh_run = fake
ptr_svc.add_to_dns("cloud1.mydemo.lab", "18.0.0.5", "mydemo.lab", "", remote_dns_servers=["1.2.3.4"])
check("DNSService.add_to_dns: without mynet_reverse the A record is still added",
      "cloud1" in (services.NAMED_ZONE_DIR / "mydemo.lab.lan").read_text())
check("DNSService.add_to_dns: without mynet_reverse no reverse zone file is written",
      sorted(p.name for p in services.NAMED_ZONE_DIR.iterdir()) == ["mydemo.lab.lan"])
check("DNSService.add_to_dns: without mynet_reverse no remote call touches a .db file",
      not any(".db" in c for h, c, kw in fake.calls))
ptr_svc.del_from_dns("cloud1.mydemo.lab", "18.0.0.5", "mydemo.lab", "", remote_dns_servers=["1.2.3.4"])
check("DNSService.del_from_dns: without mynet_reverse the A record is removed and no .db file appears",
      "cloud1" not in (services.NAMED_ZONE_DIR / "mydemo.lab.lan").read_text()
      and not any(p.suffix == ".db" for p in services.NAMED_ZONE_DIR.iterdir())
      and not any(".db" in c for h, c, kw in fake.calls))

# ── --qemu-commandline is passed as one argv element ──────────────────────
# The value starts with "-". Passed as separate arguments, argparse reads it as a flag, so it is one token: --qemu-commandline="...".
subproc_calls = []


def _fake_run(args, **kwargs):
    subproc_calls.append(args)
    return FakeResult(returncode=0)


backends.subprocess.run = _fake_run
backend = backends.LibvirtBackend(
    "qemu+ssh://root@hv1/system?keyfile=.ssh/id_rsa",
    remote_host="hv1", iso_loc="/iso", vm_img_loc="/var/lib/libvirt/images",
    lab_setup_path="/srv/www/htdocs/lab_creation",
)
backend.create_vm(
    "vm1", "2", "4096", "40", "network=default,model=virtio",
    config_method="", ign_file="vm1.ign", com_file="vm1",
)
argv = subproc_calls[-1]
check("create_vm (ignition+combustion): --qemu-commandline is a single argv element",
      "--qemu-commandline" not in argv)
qemu_arg = next((a for a in argv if a.startswith("--qemu-commandline=")), None)
check("create_vm (ignition+combustion): --qemu-commandline=<value> form is used", qemu_arg is not None)
check("create_vm (ignition+combustion): value carries both fw_cfg entries",
      qemu_arg is not None and "opt/com.coreos/config" in qemu_arg and "opt/org.opensuse.combustion/script" in qemu_arg)


# ── disk_format="raw": the USB-delivery lab-host VM's own disk needs to be
# dd-able directly onto a USB block device afterward, which QCOW2's own
# container format doesn't allow — a deliberate, narrow exception to this
# project's usual QCOW2-everywhere convention. Default stays qcow2,
# byte-for-byte unchanged.
subproc_calls.clear()
backend.create_vm(
    "vm1", "2", "4096", "40", "network=default,model=virtio",
    config_method="", ign_file="vm1.ign", com_file="vm1",
)
disk_arg = next(a for a in subproc_calls[-1] if a.startswith("size="))
check("create_vm: default disk_format is still qcow2, no driver.type override",
      ".qcow2" in disk_arg and "driver.type" not in disk_arg)

subproc_calls.clear()
backend.create_vm(
    "vm1", "2", "4096", "40", "network=default,model=virtio",
    config_method="", ign_file="vm1.ign", com_file="vm1", disk_format="raw",
)
disk_arg = next(a for a in subproc_calls[-1] if a.startswith("size="))
check("create_vm: disk_format='raw' uses a .raw path with an explicit driver.type",
      ".raw" in disk_arg and ".qcow2" not in disk_arg and "driver.type=raw" in disk_arg)


# ── vm_machine: old guests need --machine pc ──────────────────────────────
# A 2015-era CentOS 7 image does not boot under the q35 default, and boots with --machine pc (i440fx). The field is empty
# by default, so images that already boot are unaffected.
subproc_calls.clear()
backend.create_vm(
    "vm1", "2", "4096", "40", "network=default,model=virtio",
    config_method="virt_customize", ign_file="vm1.ign", com_file="vm1",
)
check("create_vm: no vm_machine given -> no --machine flag at all, virt-install picks its own default",
      "--machine" not in subproc_calls[-1])

subproc_calls.clear()
backend.create_vm(
    "vm1", "2", "4096", "40", "network=default,model=virtio",
    config_method="virt_customize", ign_file="vm1.ign", com_file="vm1", vm_machine="pc",
)
argv = subproc_calls[-1]
check("create_vm: vm_machine='pc' adds --machine pc to the virt-install invocation",
      "--machine" in argv and argv[argv.index("--machine") + 1] == "pc")
check("create_vm: no nested_virtualization -> no --cpu flag, virt-install picks its own CPU", "--cpu" not in argv)

subproc_calls.clear()
backend.create_vm(
    "vm1", "2", "4096", "40", "network=default,model=virtio",
    config_method="virt_customize", ign_file="vm1.ign", com_file="vm1", nested_virtualization="true",
)
argv = subproc_calls[-1]
check("create_vm: nested_virtualization='true' gives the VM the host's own CPU",
      "--cpu" in argv and argv[argv.index("--cpu") + 1] == "host-passthrough")


# ── config_method="install_iso" (Ubuntu autoinstall) ──────────────────────
# The ISO is booted with an explicit kernel and initrd, which carry the autoinstall argument, because --location cannot
# read a path on the remote hypervisor. The ISO's casper/vmlinuz and initrd are extracted on the hypervisor with xorriso.
# --cdrom stays attached, because the initrd mounts it as the install source.
_real_os_unlink = backends.os.unlink
backends.os.unlink = lambda path: None  # mkisofs/scp are mocked, so the seed
                                          # .iso this branch tries to unlink
                                          # after "uploading" was never really
                                          # created — avoid a real ENOENT.
subproc_calls.clear()
backend.create_vm(
    "vm1", "2", "4096", "40", "network=default,model=virtio",
    config_method="install_iso", install_type="autoinstall",
    iso_image="ubuntu-24.04-live-server-amd64.iso", iso_loc="/iso",
)
backends.os.unlink = _real_os_unlink
extract_call = next(c for c in subproc_calls if "xorriso" in c[-1])
check("create_vm (autoinstall): extracts vmlinuz+initrd from the ISO via xorriso (no mount needed)",
      "-extract /casper/vmlinuz" in extract_call[-1] and "-extract /casper/initrd" in extract_call[-1]
      and "/iso/ubuntu-24.04-live-server-amd64.iso" in extract_call[-1])
install_call = next(c for c in subproc_calls if "virt-install" in c[0])
boot_arg = install_call[install_call.index("--boot") + 1]
check("create_vm (autoinstall): --boot carries kernel=, initrd=, and cmdline=autoinstall",
      "kernel=" in boot_arg and "initrd=" in boot_arg and "cmdline=autoinstall" in boot_arg)
check("create_vm (autoinstall): --cdrom is still attached (the initrd mounts it as the install source)",
      "--cdrom" in install_call
      and "ubuntu-24.04-live-server-amd64.iso" in install_call[install_call.index("--cdrom") + 1])
check("create_vm (autoinstall): no disk carries a per-device boot.order= "
      "(direct kernel boot bypasses cdrom/hd boot order entirely)",
      not any("boot.order" in a for a in install_call))

# ── config_method="install_iso": reset to disk boot after the install ───────
# After the install, virt-install restarts the domain with the installer's kernel and initrd. The reset destroys the
# domain, sets plain disk boot with virt-xml, detaches the stale seed cdrom and starts the domain. --edit on a running
# domain changes only the offline definition, so the destroy must come first.
calls_after_install = subproc_calls[subproc_calls.index(install_call) + 1:]
destroy_call = next((c for c in calls_after_install if "destroy" in c), None)
edit_call = next((c for c in calls_after_install if "--edit" in c), None)
remove_call = next((c for c in calls_after_install if "--remove-device" in c), None)
start_call = next((c for c in calls_after_install if "start" in c), None)
check("create_vm (autoinstall): destroys the auto-restarted domain before touching its boot config",
      destroy_call is not None)
check("create_vm (autoinstall): virt-xml --edit resets boot to kernel=,initrd=,cmdline=,hd",
      edit_call is not None
      and edit_call[edit_call.index("--boot") + 1] == "kernel=,initrd=,cmdline=,hd")
check("create_vm (autoinstall): virt-xml --remove-device detaches the stale seed cdrom",
      remove_call is not None and "seed_vm1.iso" in remove_call[remove_call.index("--disk") + 1])
check("create_vm (autoinstall): destroy happens before the boot-config edit",
      destroy_call is not None and edit_call is not None
      and calls_after_install.index(destroy_call) < calls_after_install.index(edit_call))
check("create_vm (autoinstall): the domain is started again after the boot-config reset",
      start_call is not None and edit_call is not None
      and calls_after_install.index(edit_call) < calls_after_install.index(start_call))

# ── The xorriso extraction command quotes vm_name-derived paths ──────────────
# vm_name comes from the lab JSON and is not validated, so the extraction paths are quoted, as the cleanup command already is.
backends.os.unlink = lambda path: None
subproc_calls.clear()
backend.create_vm(
    "two words", "2", "4096", "40", "network=default,model=virtio",
    config_method="install_iso", install_type="autoinstall",
    iso_image="ubuntu-24.04-live-server-amd64.iso", iso_loc="/iso",
)
backends.os.unlink = _real_os_unlink
extract_call = next(c for c in subproc_calls if "xorriso" in c[-1])
check("create_vm (autoinstall): xorriso extraction quotes the vm_name-derived vmlinuz/initrd paths",
      "'/var/lib/libvirt/images/two words_vmlinuz'" in extract_call[-1]
      and "'/var/lib/libvirt/images/two words_initrd'" in extract_call[-1])
check("create_vm (autoinstall): xorriso extraction quotes the ISO source path too",
      "'/iso/ubuntu-24.04-live-server-amd64.iso'" in extract_call[-1])


# ── --location-based installs (kickstart, autoyast, preseed) ───────────────
# The --location install tree comes from ensure_iso_install_tree(), and the call site must use its return value.
# The --location branch builds its own argv, so it passes --boot from VM_BOOT. Without it the guest boots legacy BIOS,
# while the kickstart bootloader assumes the configured firmware.
_real_ensure_iso_install_tree = backends.ensure_iso_install_tree
iso_tree_calls = []
backends.ensure_iso_install_tree = lambda remote_host, iso_loc, iso_image: (
    iso_tree_calls.append((remote_host, iso_loc, iso_image))
    or "http://hv1:8890/{}/".format(iso_image))
subproc_calls.clear()
backend.create_vm(
    "vm1", "2", "4096", "40", "network=default,model=virtio",
    config_method="install_iso", install_type="kickstart",
    iso_image="rhel-10.2-x86_64-dvd.iso", iso_loc="/iso", boot="uefi",
)
backends.ensure_iso_install_tree = _real_ensure_iso_install_tree
check("create_vm (kickstart): calls ensure_iso_install_tree with the hypervisor/iso_loc/iso_image",
      iso_tree_calls == [("hv1", "/iso", "rhel-10.2-x86_64-dvd.iso")])
install_call = next(c for c in subproc_calls if "virt-install" in c[0])
check("create_vm (kickstart): --location uses ensure_iso_install_tree's own URL, not a bare path",
      install_call[install_call.index("--location") + 1] == "http://hv1:8890/rhel-10.2-x86_64-dvd.iso/")
check("create_vm (kickstart): --boot carries the resolved boot_flag (matches VM_BOOT, "
      "not virt-install's own legacy-BIOS default)",
      "--boot" in install_call and install_call[install_call.index("--boot") + 1] == "uefi")
check("create_vm (kickstart): --extra-args still carries the real inst.ks= URL",
      "inst.ks=" in install_call[install_call.index("--extra-args") + 1])
check("create_vm (kickstart): the kickstart is fetched over HTTPS, accepting the self-signed certificate by default",
      "inst.ks=https://" in install_call[install_call.index("--extra-args") + 1]
      and "inst.noverifyssl" in install_call[install_call.index("--extra-args") + 1].split())
check("create_vm (kickstart): --extra-args carries inst.text "
      "(without it, Anaconda starts its default graphical/WebUI path in a --noautoconsole "
      "environment and hangs with zero further disk/network activity, and no error)",
      "inst.text" in install_call[install_call.index("--extra-args") + 1])
check("create_vm (kickstart): --extra-args carries TERM=vt100 "
      "(Anaconda's newt/slang text UI queries the terminal's capabilities on startup and blocks "
      "waiting for a reply that nothing attached with --noautoconsole ever sends)",
      "TERM=vt100" in install_call[install_call.index("--extra-args") + 1])


# ── prepare_install_iso (autoinstall): hostname is set by a late command ─────
# The autoinstall config has no identity section, so the hostname is set by an explicit late command, as the sshd config is.
pubkey_path = Path("/root/.ssh/id_rsa.pub")
pubkey_path.parent.mkdir(parents=True, exist_ok=True)
if not pubkey_path.exists():
    pubkey_path.write_text("ssh-rsa AAAAtest test@test\n")
with tempfile.TemporaryDirectory() as tmp:
    lc.prepare_install_iso(
        "venus.mydemo.lab", tmp, "autoinstall", "ubuntu-24.04-live-server-amd64.iso",
        "52:54:00:aa:bb:cc", "192.168.88.116", "24", "192.168.88.1", "192.168.88.73",
        "mydemo.lab", "x",
    )
    autoinstall_user_data = (Path(tmp) / "install_iso" / "venus.mydemo.lab" / "user-data").read_text()
check("prepare_install_iso (autoinstall): a late-command sets /etc/hostname to the real node name",
      'echo "venus.mydemo.lab" > /target/etc/hostname' in autoinstall_user_data)

# vm_name is quoted in the late command, because the command runs as a shell command in the install target and vm_name
# is not validated. A name with a space must stay one shell word.
with tempfile.TemporaryDirectory() as tmp:
    lc.prepare_install_iso(
        "two words", tmp, "autoinstall", "ubuntu-24.04-live-server-amd64.iso",
        "52:54:00:aa:bb:cc", "192.168.88.116", "24", "192.168.88.1", "192.168.88.73",
        "mydemo.lab", "x",
    )
    autoinstall_user_data = (Path(tmp) / "install_iso" / "two words" / "user-data").read_text()
check("prepare_install_iso (autoinstall): the hostname late-command quotes vm_name",
      'echo "two words" > /target/etc/hostname' in autoinstall_user_data)

# ── prepare_install_iso (autoinstall): YAML values are escaped ────────────
# Network and credential values are written as escaped YAML scalars. A value with an embedded newline must not create keys.
malicious_domain = "mydemo.lab]\nssh_pwauth: false\nfake_key: injected"
with tempfile.TemporaryDirectory() as tmp:
    lc.prepare_install_iso(
        "venus.mydemo.lab", tmp, "autoinstall", "ubuntu-24.04-live-server-amd64.iso",
        "52:54:00:aa:bb:cc", "192.168.88.116", "24", "192.168.88.1", "192.168.88.73",
        malicious_domain, "x",
    )
    autoinstall_user_data = (Path(tmp) / "install_iso" / "venus.mydemo.lab" / "user-data").read_text()
if _has_yaml:
    parsed = _yaml.safe_load(autoinstall_user_data)
    check("prepare_install_iso (autoinstall): a mydomain value with an embedded colon+newline "
          "is preserved as DATA, not parsed as new YAML structure — only 'autoinstall' is a "
          "top-level key, nothing got injected",
          list(parsed.keys()) == ["autoinstall"])
    check("prepare_install_iso (autoinstall): the malicious value itself is still there, intact",
          malicious_domain in parsed["autoinstall"]["network"]["network"]["ethernets"]["id0"]
          ["nameservers"]["search"])
else:
    check("prepare_install_iso (autoinstall): the malicious value's own colon+newline never "
          "appears un-escaped in the rendered YAML (substring check, no pyyaml)",
          "\nssh_pwauth: false" not in autoinstall_user_data)

# ── prepare_install_iso (kickstart/autoyast): inject the real public key ─────
# The answer file gets the automation VM's own public key, not the ROOT_SSH_KEY config value, which can drift from it.
_stale_config_key = "ssh-rsa AAAAstaleconfigkey stale@config"
_saved_subprocess_run = subprocess.run
subprocess.run = _real_subprocess_run  # process_template() genuinely shells out — nothing to mock
try:
    for _itype, _ext in (("kickstart", "ks"), ("autoyast", "xml")):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "install_iso").mkdir(parents=True)
            real_tpl = _REPO / "templates" / "install_iso.template_{}".format(_itype)
            (Path(tmp) / "install_iso" / "template_{}".format(_itype)).write_text(real_tpl.read_text())
            lc.prepare_install_iso(
                "deimos.mydemo.lab", tmp, _itype, "rhel-10.2-x86_64-dvd.iso",
                "52:54:00:aa:bb:cc", "192.168.88.146", "24", "192.168.88.1", "192.168.88.73",
                "mydemo.lab", "x", root_ssh_key=_stale_config_key,
            )
            rendered = (Path(tmp) / "install_iso" / "deimos.mydemo.lab.{}".format(_ext)).read_text()
        check("prepare_install_iso ({}): the automation VM's real pubkey is injected".format(_itype),
              pubkey_path.read_text().strip() in rendered)
        check("prepare_install_iso ({}): a stale/mismatched ROOT_SSH_KEY config value is NOT "
              "injected".format(_itype),
              _stale_config_key not in rendered)
finally:
    subprocess.run = _saved_subprocess_run


# ── copy_vm_image writes the disk in the format create_vm expects ────────────
# With disk_format raw, copy_vm_image writes a raw image with qemu-img convert -O raw, so create_vm finds the disk it imports.
subproc_calls.clear()
backend.copy_vm_image("source.qcow2", "vm1", "40", config_method="cloud-init")
cmds = [" ".join(c) for c in subproc_calls]
check("copy_vm_image: default disk_format still plain `cp` to <vm_name>.qcow2, unchanged",
      any("cp" in c and "vm1.qcow2" in c for c in cmds)
      and not any("qemu-img convert" in c for c in cmds))
check("copy_vm_image: default disk_format resizes with -f qcow2",
      any("qemu-img resize -f qcow2" in c and "vm1.qcow2" in c for c in cmds))
check("copy_vm_image: default disk_format never runs a GPT repair (qcow2 disks aren't grown post-copy)",
      not any("sgdisk" in c for c in cmds))

subproc_calls.clear()
backend.copy_vm_image("source.qcow2", "vm1", "40", config_method="cloud-init", disk_format="raw")
cmds = [" ".join(c) for c in subproc_calls]
check("copy_vm_image: disk_format='raw' converts (not cp's) the source into <vm_name>.raw",
      any("qemu-img convert -O raw" in c and "source.qcow2" in c and "vm1.raw" in c for c in cmds))
check("copy_vm_image: disk_format='raw' never does a plain cp of the source image",
      not any("cp /iso/source.qcow2" in c for c in cmds))
check("copy_vm_image: disk_format='raw' resizes with -f raw against the .raw path",
      any("qemu-img resize -f raw" in c and "vm1.raw" in c for c in cmds))
# GPT backup header and table repair ─────────────────────────────────────
# Growing a raw GPT disk with qemu-img resize leaves the backup structures at the old end of the disk. sgdisk -e moves them back.
check("copy_vm_image: disk_format='raw' repairs the GPT backup header/table after resize",
      any("sgdisk -e" in c and "vm1.raw" in c for c in cmds))


# ── delete_vm: destroy first, then one undefine that removes storage ───────
# destroy stops a running domain and keeps its definition. The single undefine --nvram --remove-all-storage then removes the
# definition and the disks.
virsh_calls = []


def _fake_virsh_run(args, **kwargs):
    virsh_calls.append(args)
    return FakeResult(returncode=0)


backends.subprocess.run = _fake_virsh_run
backend.delete_vm("vm1")
check("delete_vm: issues exactly 2 virsh calls (destroy, then undefine+remove-all-storage)",
      len(virsh_calls) == 2)
check("delete_vm: never calls a bare 'undefine' without --remove-all-storage",
      not any("undefine" in a and "--remove-all-storage" not in a for a in virsh_calls))
check("delete_vm: destroy runs before the storage-removing undefine",
      "destroy" in virsh_calls[0] and "undefine" in virsh_calls[1])
check("delete_vm: the undefine call includes --remove-all-storage",
      "--remove-all-storage" in virsh_calls[1])


# ── reboot_vm: reboot over SSH when the guest is reachable ─────────────────
# virsh reset can boot back into an older transactional-update snapshot, and ACPI signals often never reach the guest. A
# reboot from inside the guest over SSH is reliable. The virsh escalation is used only when the guest is not reachable.
sync_ssh_calls = []


def _fake_ssh_run(hostname, cmd, **kwargs):
    sync_ssh_calls.append((hostname, cmd, kwargs))
    return FakeResult(returncode=0)


class _FakeSocket:
    def close(self):
        pass


# Happy path: the guest is reachable over SSH -> reboots directly, never
# touches virsh at all.
virsh_calls.clear()
sync_ssh_calls.clear()
backends.ssh_run = _fake_ssh_run
backends.subprocess.run = _fake_virsh_run
backends.socket.create_connection = lambda addr, timeout=None: _FakeSocket()
backend.reboot_vm("vm1")
check("reboot_vm: reboots directly over SSH when the guest is reachable",
      any(h == "vm1" and c == "sync && reboot" for h, c, kw in sync_ssh_calls))
check("reboot_vm: the SSH reboot command is check=False (a dropped connection is expected)",
      all(kw.get("check") is False for h, c, kw in sync_ssh_calls))
check("reboot_vm: never touches virsh when the guest is reachable over SSH",
      len(virsh_calls) == 0)

# The guest is NOT reachable over SSH -> falls back to virsh's ACPI reboot,
# which succeeds this time -> nothing further needed.
virsh_calls.clear()
sync_ssh_calls.clear()


def _unreachable(addr, timeout=None):
    raise OSError("connection refused")


backends.socket.create_connection = _unreachable
backends.subprocess.run = _fake_virsh_run
backend.reboot_vm("vm1")
check("reboot_vm: falls back to virsh when the guest isn't reachable over SSH",
      len(sync_ssh_calls) == 0 and any("reboot" in a for a in virsh_calls))
check("reboot_vm: unreachable-guest happy path never calls shutdown or reset",
      not any("shutdown" in a or "reset" in a for a in virsh_calls))

# Unreachable guest, AND the ACPI reboot's event never arrives, but the
# escalated ACPI shutdown's event DOES -> starts the domain back up, never
# touches `reset`.
virsh_calls.clear()


def _fake_virsh_reboot_fails_shutdown_works(args, **kwargs):
    virsh_calls.append(args)
    if "event" in args:
        # First event call is for the reboot; second is for the shutdown.
        is_first = sum(1 for a in virsh_calls if "event" in a) == 1
        return FakeResult(returncode=1 if is_first else 0)
    if "domstate" in args:
        return FakeResult(returncode=0, stdout="shut off\n")
    return FakeResult(returncode=0)


backends.subprocess.run = _fake_virsh_reboot_fails_shutdown_works
backend.reboot_vm("vm1")
check("reboot_vm: escalates to a graceful shutdown+start cycle, not reset",
      any("shutdown" in a for a in virsh_calls) and any("start" in a for a in virsh_calls)
      and not any("reset" in a for a in virsh_calls))

# Unreachable guest, and neither the reboot's nor the shutdown's lifecycle
# event arrives, and domstate never reports "shut off" either -> only THEN
# falls back to a hard reset, as a genuine last resort.
virsh_calls.clear()


def _fake_virsh_run_no_event(args, **kwargs):
    virsh_calls.append(args)
    if "event" in args:
        return FakeResult(returncode=1)
    if "domstate" in args:
        return FakeResult(returncode=0, stdout="running\n")
    return FakeResult(returncode=0)


backends.subprocess.run = _fake_virsh_run_no_event
backend.reboot_vm("vm1")
check("reboot_vm: still falls back to a hard reset when nothing graceful works",
      any("reset" in a for a in virsh_calls))
check("reboot_vm: tries shutdown before giving up and resetting",
      virsh_calls.index(next(a for a in virsh_calls if "shutdown" in a))
      < virsh_calls.index(next(a for a in virsh_calls if "reset" in a)))

backends.socket.create_connection = socket.create_connection


# ── vm_is_reusable / reboot_vm: Python 3.6 subprocess arguments ───────────────
# These calls use stdout=PIPE, stderr=PIPE and universal_newlines=True. capture_output and text need Python 3.7 or later,
# and the test suite runs on 3.6.
def _py36_strict_run(args, **kwargs):
    # Mimics real Python 3.6's subprocess.run(): TypeError on either
    # Python-3.7+-only kwarg, exactly what the fixed code must never pass.
    if "capture_output" in kwargs or "text" in kwargs:
        raise TypeError("run() got an unexpected keyword argument (mimics Python 3.6)")
    if "event" in args:
        return FakeResult(returncode=1)  # no lifecycle event -> forces reboot_vm's escalation
    if "domstate" in args:
        return FakeResult(returncode=0, stdout="shut off\n")
    return FakeResult(returncode=0)


backends.subprocess.run = _py36_strict_run
domstate_error = None
try:
    # mymac="" skips the MAC-mismatch branch entirely (_empty(mymac) is
    # True), and state != "running" (from the fake above) returns False
    # immediately after the one call this test cares about -- isolating
    # exactly the domstate check, without needing to also fake DNS/SSH.
    backend.vm_is_reusable("vm1", "", "10.0.0.1")
except TypeError as e:
    domstate_error = e
check("vm_is_reusable: its domstate check never raises TypeError under Python-3.6-strict "
      "subprocess.run kwargs", domstate_error is None)

backends.socket.create_connection = lambda addr, timeout=None: (_ for _ in ()).throw(OSError("unreachable"))
domstate_error = None
try:
    # Guest unreachable over SSH -> falls to the virsh escalation path;
    # reboot/shutdown both "fail" (no event) under this fake -> reaches the
    # domstate check (the second fix) -> "shut off" -> starts the domain.
    backend.reboot_vm("vm1")
except TypeError as e:
    domstate_error = e
check("reboot_vm: its domstate check never raises TypeError under Python-3.6-strict "
      "subprocess.run kwargs", domstate_error is None)
backends.socket.create_connection = socket.create_connection


# ── push_provisioning_files (cloud-init): vm_name paths are quoted ──────────
# The paths that build the NoCloud ISO are shell-quoted. The glob and the pattern expansion in the same command stay unquoted, on purpose.
rsync_calls = []


def _fake_rsync_run(args, **kwargs):
    rsync_calls.append(args)
    return FakeResult(returncode=0)


with tempfile.TemporaryDirectory() as tmp:
    ci_dir = Path(tmp) / "cloud-init"
    ci_dir.mkdir()
    for suffix in ("user-data", "meta-data", "network-config"):
        (ci_dir / "two words_{}".format(suffix)).write_text("x")

    backend2 = backends.LibvirtBackend(
        "qemu+ssh://root@hv1/system?keyfile=.ssh/id_rsa",
        remote_host="hv1", iso_loc="/iso", vm_img_loc="/var/lib/libvirt/images",
        lab_setup_path=tmp,
    )
    rsync_calls.clear()
    sync_ssh_calls.clear()
    backends.subprocess.run = _fake_rsync_run
    backend2.push_provisioning_files("two words", config_method="cloud-init")

ci_call = next(c for h, c, kw in sync_ssh_calls if "mkisofs" in c)
check("push_provisioning_files (cloud-init): rm -f target is quoted",
      "rm -f '/var/lib/libvirt/images/two words_ci.iso'" in ci_call)
check("push_provisioning_files (cloud-init): mkisofs -o target is quoted",
      "-o '/tmp/ci_two words.iso'" in ci_call)
check("push_provisioning_files (cloud-init): the final mv's source and destination are both quoted",
      "mv '/tmp/ci_two words.iso' '/var/lib/libvirt/images/two words_ci.iso'" in ci_call)
check("push_provisioning_files (cloud-init): the cp step's variable expansions are quoted",
      'cp "${i}" "/tmp/${i/two words_/}"' in ci_call)


# ── mgradm install: the pg_hba race is handled during the install ───────────
# The install runs in the background, and pg_hba is patched as soon as uyuni-db is ready. This happens before uyuni-server's
# first connection, so one install command completes. The guard lives in libs/mgradm_common.py. install_uyuni re-exports it,
# so patches must target mgradm_common's own globals.
mgradm_common.time.sleep = lambda *a, **kw: None

fake = FakeSSH(responses=[("pg_isready", FakeResult(returncode=0)),
                          ("test -f", FakeResult(returncode=0)),
                          ("cat ", FakeResult(returncode=0, stdout="0\n"))])
mgradm_common.ssh_run = fake
install_uyuni._run_install_with_pg_hba_guard("host1", "mgradm install podman --admin-login admin")
launch_calls = [c for h, c, kw in fake.calls if "nohup" in c]
check("_run_install_with_pg_hba_guard: launches mgradm install in the background",
      len(launch_calls) == 1 and "mgradm install podman" in launch_calls[0])
hba_calls = [c for h, c, kw in fake.calls if "pg_hba_custom.conf" in c]
check("_run_install_with_pg_hba_guard: patches pg_hba once uyuni-db is ready",
      len(hba_calls) == 1)
pg_isready_idx = next(i for i, (h, c, kw) in enumerate(fake.calls) if "pg_isready" in c)
hba_idx = next(i for i, (h, c, kw) in enumerate(fake.calls) if "pg_hba_custom.conf" in c)
check("_run_install_with_pg_hba_guard: pg_hba patch happens after uyuni-db is confirmed ready",
      hba_idx > pg_isready_idx)

# Timeout, and the core server never came up either (spacewalk.target inactive) -> die(), not a silent return.
fake = FakeSSH(responses=[("pg_isready", FakeResult(returncode=0)),
                          ("test -f", FakeResult(returncode=1)),
                          ("systemctl is-active --quiet spacewalk.target", FakeResult(returncode=1))])
mgradm_common.ssh_run = fake
try:
    install_uyuni._run_install_with_pg_hba_guard("host1", "mgradm install podman", timeout=1, poll_interval=1)
    died = False
except SystemExit:
    died = True
check("_run_install_with_pg_hba_guard: dies if the install never finishes and the core server never "
      "came up either", died)

# Timeout, but spacewalk.target IS active: mgradm's own CLI is most likely stuck on an optional,
# unentitled image (attestation/tftpd/hub-xmlrpc-api) after the real server already bootstrapped —
# this must NOT die, so the caller goes on to mgr-sync add credentials/channels/activation keys.
warned = []
mgradm_common.warn = lambda msg: warned.append(msg)
fake = FakeSSH(responses=[("pg_isready", FakeResult(returncode=0)),
                          ("test -f", FakeResult(returncode=1)),
                          ("systemctl is-active --quiet spacewalk.target", FakeResult(returncode=0))])
mgradm_common.ssh_run = fake
died = False
try:
    install_uyuni._run_install_with_pg_hba_guard("host1", "mgradm install podman", timeout=1, poll_interval=1)
except SystemExit:
    died = True
check("_run_install_with_pg_hba_guard: a timeout with spacewalk.target already active does not die",
      not died)
check("_run_install_with_pg_hba_guard: ...and warns instead, naming the host and the install log",
      len(warned) == 1 and "host1" in warned[0] and "/tmp/mgradm_install.log" in warned[0])
check("_run_install_with_pg_hba_guard: spacewalk.target is checked inside the uyuni-server container, "
      "not on the host — it exists only in the container's own init, so a bare host-level check would "
      "always report it inactive and this whole recovery path would never fire",
      any("podman exec uyuni-server systemctl is-active" in c[1] for c in fake.calls))

# The install command itself reports a non-zero exit in its rc file -> die().
fake = FakeSSH(responses=[("pg_isready", FakeResult(returncode=0)),
                          ("test -f", FakeResult(returncode=0)),
                          ("cat ", FakeResult(returncode=0, stdout="1\n"))])
mgradm_common.ssh_run = fake
try:
    install_uyuni._run_install_with_pg_hba_guard("host1", "mgradm install podman", timeout=5, poll_interval=1)
    died = False
except SystemExit:
    died = True
check("_run_install_with_pg_hba_guard: dies if mgradm install's own exit code is non-zero", died)

# setup_uyuni(): the --organization value is shell-quoted as one argument.
install_uyuni.ssh_run = FakeSSH([("podman container exists uyuni-server", FakeResult(returncode=1))])
install_uyuni.reboot_vm = lambda virt_srv, hostname: None
install_uyuni.check_ssh_conn = lambda hostname: None
install_uyuni.time.sleep = lambda s: None
captured_install_cmd = []
install_uyuni._run_install_with_pg_hba_guard = lambda hostname, cmd: captured_install_cmd.append(cmd)
install_uyuni._ensure_server_container_active = lambda hostname: None
install_uyuni.setup_uyuni("host1", "virt1", {"uyuni_org": "SUSE Test"})
check("setup_uyuni(): a multi-word uyuni_org is shell-quoted as ONE argument, not split",
      "--organization 'SUSE Test'" in captured_install_cmd[0])


# ── CLM build: restart the server and retry when the align worker is stuck ─
# Uyuni's async CLM align worker can wedge after a few builds. The wrapper restarts uyuni-server and re-triggers the action
# when a build does not finish. run_clm_actions and _trigger_clm_action dispatch and validate the actions.

# _trigger_clm_action: build vs promote dispatch, and promote's own
# 'from_env' validation.
build_calls = []
promote_calls = []
mgr_server.sc.build_content_project = lambda h, e, p, msg: build_calls.append((h, e, p, msg))
mgr_server.sc.promote_content_project = lambda h, e, p, frm: promote_calls.append((h, e, p, frm))
mgr_server._trigger_clm_action("host1", "mgrctl exec --", "proj", "build", {"message": "m"})
check("_trigger_clm_action: build dispatches to sc.build_content_project with the message",
      build_calls == [("host1", "mgrctl exec --", "proj", "m")])

mgr_server._trigger_clm_action("host1", "mgrctl exec --", "proj", "promote", {"from_env": "dev"})
check("_trigger_clm_action: promote dispatches to sc.promote_content_project with from_env",
      promote_calls == [("host1", "mgrctl exec --", "proj", "dev")])

died = False
try:
    mgr_server._trigger_clm_action("host1", "mgrctl exec --", "proj", "promote", {})
except SystemExit:
    died = True
check("_trigger_clm_action: promote without 'from_env' dies", died)

# _wait_for_clm_with_restart_retry — happy path: reaches a terminal status
# on the very first (short) poll, never restarts, never re-triggers.
calls = {"wait": [], "trigger": [], "restart": []}


def _fake_wait_ok(hostname, exec_prefix, project, env, timeout=None, die_on_timeout=None, **kw):
    calls["wait"].append((timeout, die_on_timeout))
    return "built"


mgr_server.sc.wait_for_content_environment = _fake_wait_ok
mgr_server.sc.build_content_project = lambda *a, **kw: calls["trigger"].append(a)
mgr_server.ssh_run = lambda *a, **kw: calls["restart"].append(a)
status = mgr_server.wait_for_clm_with_restart_retry(
    "host1", "mgrctl exec --", "proj", "build", {}, "dev", timeout=1800, stall_timeout=300)
check("_wait_for_clm_with_restart_retry: happy path returns immediately, no restart",
      status == "built" and len(calls["wait"]) == 1 and len(calls["restart"]) == 0)
check("_wait_for_clm_with_restart_retry: first poll uses the short stall_timeout, not the full timeout, "
      "and does not ask wait_for_content_environment to die on timeout",
      calls["wait"][0] == (300, False))

# Stuck once, then recovers after a restart + retry of the same action.
calls = {"wait": [], "trigger": [], "restart": []}


def _fake_wait_stuck_then_ok(hostname, exec_prefix, project, env, timeout=None, die_on_timeout=None, **kw):
    calls["wait"].append((timeout, die_on_timeout))
    return "built" if len(calls["wait"]) > 1 else "building"


mgr_server.sc.wait_for_content_environment = _fake_wait_stuck_then_ok
mgr_server.sc.build_content_project = lambda *a, **kw: calls["trigger"].append(a)
mgr_server.ssh_run = lambda *a, **kw: calls["restart"].append(a)
install_uyuni.time.sleep = lambda s: None
mgr_server.ensure_server_container_active = lambda hostname, **kw: None
status = mgr_server.wait_for_clm_with_restart_retry(
    "host1", "mgrctl exec --", "proj", "build", {"message": "m"}, "dev", timeout=1800, stall_timeout=300)
check("_wait_for_clm_with_restart_retry: recovers after one restart+retry", status == "built")
check("_wait_for_clm_with_restart_retry: polls exactly twice (initial + one retry)", len(calls["wait"]) == 2)
check("_wait_for_clm_with_restart_retry: restarts uyuni-server.service before retrying",
      any("systemctl restart uyuni-server.service" in str(c) for c in calls["restart"]))
check("_wait_for_clm_with_restart_retry: re-triggers the same action (build) after restart",
      len(calls["trigger"]) == 1)
check("_wait_for_clm_with_restart_retry: only the LAST poll asks wait_for_content_environment to die on timeout",
      calls["wait"][0][1] is False and calls["wait"][1][1] is True)

# Never recovers -> the final poll's own die_on_timeout=True is what
# actually raises (simulated here, since the real wait_for_content_environment
# implementation's own polling loop isn't what's under test in this file).
calls = {"wait": [], "trigger": [], "restart": []}


def _fake_wait_always_stuck(hostname, exec_prefix, project, env, timeout=None, die_on_timeout=None, **kw):
    calls["wait"].append((timeout, die_on_timeout))
    if die_on_timeout:
        raise SystemExit(1)
    return "building"


mgr_server.sc.wait_for_content_environment = _fake_wait_always_stuck
mgr_server.sc.build_content_project = lambda *a, **kw: calls["trigger"].append(a)
mgr_server.ssh_run = lambda *a, **kw: calls["restart"].append(a)
died = False
try:
    mgr_server.wait_for_clm_with_restart_retry(
        "host1", "mgrctl exec --", "proj", "build", {}, "dev", timeout=1800, stall_timeout=300)
except SystemExit:
    died = True
check("_wait_for_clm_with_restart_retry: dies for real if the retry doesn't recover either",
      died and len(calls["wait"]) == 2)

# run_clm_actions: no-op, validation, and full orchestration (trigger + wait).
mgr_server.sc.ensure_spacecmd_config = lambda *a, **kw: None
calls = {"trigger": []}
mgr_server.sc.build_content_project = lambda h, e, p, msg: calls["trigger"].append(("build", p))
mgr_server.sc.promote_content_project = lambda h, e, p, frm: calls["trigger"].append(("promote", p, frm))
mgr_server.run_clm_actions("host1", {}, "uyuni", mgr_server.PODMAN_EXEC, "install_uyuni")
check("run_clm_actions: no-op when uyuni_content_lifecycle_actions is unset", calls["trigger"] == [])

died = False
try:
    mgr_server.run_clm_actions("host1", {"uyuni_content_lifecycle_actions": [{"project": "p", "action": "bogus"}]},
                               "uyuni", mgr_server.PODMAN_EXEC, "install_uyuni")
except SystemExit:
    died = True
check("run_clm_actions: invalid action dies", died)

died = False
try:
    mgr_server.run_clm_actions(
        "host1", {"uyuni_content_lifecycle_actions": [{"project": "proj", "action": "build", "wait": True}]},
        "uyuni", mgr_server.PODMAN_EXEC, "install_uyuni")
except SystemExit:
    died = True
check("run_clm_actions: 'wait' without 'wait_env' dies", died)

calls = {"trigger": []}
mgr_server.sc.wait_for_content_environment = lambda *a, **kw: "built"
mgr_server.run_clm_actions(
    "host1", {"uyuni_content_lifecycle_actions": [
        {"project": "proj", "action": "build", "message": "m"},
        {"project": "proj", "action": "promote", "from_env": "dev"},
    ]}, "uyuni", mgr_server.PODMAN_EXEC, "install_uyuni")
check("run_clm_actions: runs build then promote in order",
      calls["trigger"] == [("build", "proj"), ("promote", "proj", "dev")])

# run_clm_actions(lab_file=...): a build that's still stuck after the usual restart recovery is handed
# off to a forever-retry background worker instead of dying for real — the same mandatory policy as
# every other SMLM/Uyuni-dependent operation, applied here without changing
# _wait_for_clm_with_restart_retry's own already-confirmed-live recovery mechanics at all.
mgr_server.sc.wait_for_content_environment = _fake_wait_always_stuck
mgr_server.sc.build_content_project = lambda *a, **kw: calls["trigger"].append(("build", a[2]))
_launched = []
mgr_server.sc.launch_forever_retry = lambda key, argv: _launched.append((key, argv))
calls["trigger"] = []
calls["wait"] = []
calls["restart"] = []
mgr_server.run_clm_actions(
    "host1", {"uyuni_content_lifecycle_actions": [
        {"project": "proj", "action": "build", "wait": True, "wait_env": "dev",
         "wait_timeout": 1800}]}, "uyuni", mgr_server.PODMAN_EXEC, "install_uyuni", lab_file="lab.json")
check("run_clm_actions(lab_file=...): a build still stuck after the restart recovery is handed off, "
      "not died on", len(_launched) == 1 and _launched[0][0] == "uyuni:host1:clm:proj/dev")
check("run_clm_actions(lab_file=...): the worker's own argv re-invokes this script unbuffered with "
      "--retry-step-worker and the project/wait_env label",
      "-u" in _launched[0][1] and _launched[0][1][-2:] == ["--retry-step-worker", "proj/dev"])

# only_label: the worker-dispatch path itself — runs ONLY the one matching entry, forever (via
# sc.run_forever_retry_worker, mocked here), skipping every other entry in the same list outright.
_forever_calls = []
mgr_server.sc.run_forever_retry_worker = lambda key, attempt: _forever_calls.append((key, attempt))
mgr_server.run_clm_actions(
    "host1", {"uyuni_content_lifecycle_actions": [
        {"project": "other", "action": "build", "wait": True, "wait_env": "dev"},
        {"project": "proj", "action": "build", "wait": True, "wait_env": "dev"},
    ]}, "uyuni", mgr_server.PODMAN_EXEC, "install_uyuni", only_label="proj/dev")
check("run_clm_actions(only_label=...): dispatches the matching entry only, to run_forever_retry_worker, "
      "under the same key launch_forever_retry would have used",
      len(_forever_calls) == 1 and _forever_calls[0][0] == "uyuni:host1:clm:proj/dev")


# ── install_smlm.main(): no unused module-level assignments ──────────────────
# main() does not assign names that are never declared or read, which would raise NameError on a normal run.
with tempfile.TemporaryDirectory() as tmp:
    smlm_json = Path(tmp) / "lab.json"
    smlm_json.write_text(
        '{"common": {}, "nodes": {"srv1.mydemo.lab": {"myip": "10.0.0.1", "kcluster": "c1", '
        '"KUBERNETES_NODE_TYPE": "server"}}, "kclusters": {"c1": {"clu_type": "rke2", '
        '"mydomain": "mydemo.lab"}}, "smlm": {"smlm_fqdn": "smlm.mydemo.lab", '
        '"scc_user": "u", "scc_password": "p"}}'
    )
    install_smlm.setup_helm = lambda *a, **kw: None
    install_smlm.setup_smlm_traefik = lambda *a, **kw: None
    install_smlm.ssh_run = lambda *a, **kw: FakeResult()  # setup_smlm_prereqs's own direct calls
    install_smlm.k8s.ssh_run = lambda *a, **kw: FakeResult()  # ...and its k8s.create_basic_auth_secret() calls
    smlm_setup_calls = []
    install_smlm.setup_smlm = lambda *a, **kw: smlm_setup_calls.append(a)
    old_argv = sys.argv
    sys.argv = ["install_smlm", str(smlm_json)]
    smlm_error = None
    try:
        install_smlm.main()
    except Exception as e:  # noqa: BLE001 — we need to see exactly what (if anything) escapes
        smlm_error = e
    finally:
        sys.argv = old_argv
check("install_smlm.main(): no longer raises NameError on its normal (non-flag) path",
      not isinstance(smlm_error, NameError))
check("install_smlm.main(): actually reaches setup_smlm() (proves it got all the way "
      "through the segment that crashes without the fix, not just past an earlier early-return)",
      len(smlm_setup_calls) == 1)


# ── db_common.digits_only(): port and version values are digits only ────────
# Values that are interpolated into remote shell commands must be digits. The check is shared by the database installers.
check("digits_only: a plain digit string passes through unchanged",
      db_common.digits_only({"p": "5432"}, "p", "1", "label") == "5432")
check("digits_only: a missing value falls back to the given default",
      db_common.digits_only({}, "p", "16", "label") == "16")

_digits_only_died = False
try:
    db_common.digits_only({"p": "16; rm -rf /"}, "p", "1", "label")
except SystemExit:
    _digits_only_died = True
check("digits_only: a value with a shell metacharacter dies rather than being "
      "returned for interpolation into a remote command",
      _digits_only_died)


# ── install_struts_demo / install_wordpress: namespaces are validated ───────
# The namespace and name values are validated before they reach a remote kubectl command.
struts_ssh_calls = []
install_struts_demo.ssh_run = lambda *a, **kw: struts_ssh_calls.append(a)
_struts_died = False
try:
    install_struts_demo.setup_struts_demo("host1", "/tmpl", {"struts_demo_ns": "bad;ns"})
except SystemExit:
    _struts_died = True
check("setup_struts_demo: a malicious struts_demo_ns exits before ever calling ssh_run",
      _struts_died and not struts_ssh_calls)

wordpress_ssh_calls = []
install_wordpress.ssh_run = lambda *a, **kw: wordpress_ssh_calls.append(a)
_wordpress_died = False
try:
    install_wordpress.setup_wordpress("host1", "/tmpl", {"wordpress_name": "bad;name"})
except SystemExit:
    _wordpress_died = True
check("setup_wordpress: a malicious wordpress_name exits before ever calling ssh_run",
      _wordpress_died and not wordpress_ssh_calls)


# ── install_smlm_proxy: the nested spacecmd command is quoted with shlex ────
# Free-text values are quoted with shlex.quote(), so an embedded single quote cannot break the command.
proxy_subproc_calls = []
install_smlm_proxy.subprocess.run = lambda args, **kw: proxy_subproc_calls.append(args) or FakeResult(returncode=1)
proxy_cfg = {
    "smlm_proxy_server_node": "smlm.mydemo.lab", "smlm_proxy_server_ns": "uyuni-server",
    "smlm_proxy_admin_user": "it's-admin", "smlm_proxy_admin_pass": "pass",
    "smlm_proxy_fqdn": "proxy.mydemo.lab", "smlm_proxy_server": "smlm.mydemo.lab",
}
try:
    install_smlm_proxy.generate_smlm_proxy_config("proxy1.mydemo.lab", proxy_cfg)
except SystemExit:
    pass
remote_cmd = proxy_subproc_calls[0][-1]
check("generate_smlm_proxy_config: an embedded single quote in admin_user doesn't break "
      "out of the remote command's own shell quoting (round-trips through shlex correctly)",
      shlex.split(remote_cmd)[shlex.split(remote_cmd).index("-u") + 1] == "it's-admin")


# ── setup_smlm_prereqs / setup_smlm_proxy_prereqs: quoted FQDN in a heredoc ──
# The FQDN is quoted with shlex.quote(), so an embedded single quote cannot break the heredoc.
fqdn_calls = []
install_smlm.ssh_run = lambda *a, **kw: fqdn_calls.append(a[1] if len(a) > 1 else kw.get("cmd", ""))
install_smlm.k8s.ssh_run = lambda *a, **kw: FakeResult()
install_smlm.k8s.set_longhorn_overprovisioning = lambda *a, **kw: None
install_smlm.k8s.create_basic_auth_secret = lambda *a, **kw: None
install_smlm.setup_smlm_prereqs("host1", {"smlm_fqdn": "a.b'; rm -rf /; echo '"})
tls_cmd = next(c for c in fqdn_calls if "openssl" in c)
check("setup_smlm_prereqs: an embedded single quote in smlm_fqdn round-trips through "
      "shlex correctly (the TLS heredoc's _fqdn= line stays one shell assignment)",
      shlex.split(tls_cmd.split("\n")[1])[0] == "_fqdn=a.b'; rm -rf /; echo '")

fqdn_calls.clear()
install_smlm_proxy.ssh_run = lambda *a, **kw: fqdn_calls.append(a[1] if len(a) > 1 else kw.get("cmd", ""))
install_smlm_proxy.k8s.set_longhorn_overprovisioning = lambda *a, **kw: None
install_smlm_proxy.setup_smlm_proxy_prereqs("host1", {"smlm_proxy_fqdn": "a.b'; rm -rf /; echo '"})
tls_cmd = next(c for c in fqdn_calls if "openssl" in c)
check("setup_smlm_proxy_prereqs: an embedded single quote in smlm_proxy_fqdn round-trips "
      "through shlex correctly (the TLS heredoc's _fqdn= line stays one shell assignment)",
      shlex.split(tls_cmd.split("\n")[1])[0] == "_fqdn=a.b'; rm -rf /; echo '")


# ── install_smlm_proxy: the SCC account from a credential, its own or the server's ──
import primary  # noqa: E402

_creds = Path(tempfile.mkdtemp())
for _name, _user in (("scc-proxy", "from-proxy-file"), ("scc-server", "from-server-file")):
    (_creds / "{}.json".format(_name)).write_text(json.dumps(
        {"credential_kind": "scc", "unencrypted": True, "scc_user": _user, "scc_password": "pw"}))


def _proxy_cfg(definition):
    with mock.patch.object(primary, "_DEFAULT_CREDENTIALS_DIRS", [str(_creds)]):
        return install_smlm_proxy.merged_config(definition)


check("smlm_proxy: its own scc_account names the SCC credential it uses",
      _proxy_cfg({"smlm_proxy": {"scc_account": "scc-proxy"}, "smlm": {"scc_account": "scc-server"}})["scc_user"]
      == "from-proxy-file")
check("smlm_proxy: unset, it uses the server's scc_account, so several 'scc' files are not ambiguous",
      _proxy_cfg({"smlm_proxy": {}, "smlm": {"scc_account": "scc-server"}})["scc_user"] == "from-server-file")
(_creds / "scc-server.json").unlink()
check("smlm_proxy: with no account named, the only 'scc' credential in the store is used",
      _proxy_cfg({"smlm_proxy": {}, "smlm": {"scc_user": "plain"}})["scc_user"] == "from-proxy-file")
(_creds / "scc-proxy.json").unlink()
check("smlm_proxy: with no credential, the server section's SCC fields are used as before",
      _proxy_cfg({"smlm_proxy": {}, "smlm": {"scc_user": "plain", "scc_password": "p"}})["scc_user"] == "plain")
with mock.patch.object(primary, "find_service_credential_for_kind", return_value=(None, [])):
    _v = install_smlm_proxy.ac.Validator({"smlm_proxy": {"smlm_proxy_fqdn": "p.lab", "smlm_proxy_server": "s.lab"}})
    install_smlm_proxy._validate(_v)
check("smlm_proxy: with no SCC account anywhere, both fields are reported",
      sum(1 for e in _v.errors if "scc_user" in e or "scc_password" in e) == 2)
_v = install_smlm_proxy.ac.Validator({"smlm_proxy": {"smlm_proxy_fqdn": "p.lab", "smlm_proxy_server": "s.lab"},
                   "smlm": {"scc_account": "scc-server"}})
install_smlm_proxy._validate(_v)
check("smlm_proxy: the server's scc_account satisfies the preflight", _v.errors == [])

# ── DNSService: concurrency test for _dns_lock ─────────────────────────────
# Several threads call add_to_dns() for different nodes on one zone file. Path.read_text is slowed slightly, so the race
# window is wide enough for the test to show that _dns_lock serializes the read-modify-write.
import threading  # noqa: E402
import time as _time  # noqa: E402

_real_read_text = Path.read_text


def _slow_read_text(self, *a, **kw):
    result = _real_read_text(self, *a, **kw)
    _time.sleep(0.005)  # widen the read -> write race window on purpose
    return result


Path.read_text = _slow_read_text

services.ssh_run = lambda *a, **kw: FakeResult()
stress_svc = services.DNSService()
stress_svc.restart_named = lambda remote_servers=None: None  # avoid a real local `systemctl restart named`
services.NAMED_ZONE_DIR = Path(tempfile.mkdtemp())

N_WORKERS = 12
threads = [
    threading.Thread(target=stress_svc.add_to_dns,
                      args=("host{}.paralleltest.lab".format(i), "10.99.0.{}".format(i),
                            "paralleltest.lab", "99.10"))
    for i in range(N_WORKERS)
]
for t in threads:
    t.start()
for t in threads:
    t.join()

Path.read_text = _real_read_text  # restore before any later test reads a real file

lan_file = services.NAMED_ZONE_DIR / "paralleltest.lab.lan"
rev_file = services.NAMED_ZONE_DIR / "99.10.db"
lan_lines = lan_file.read_text().splitlines()
rev_lines = rev_file.read_text().splitlines()
check("DNSService.add_to_dns under real concurrent threads (artificially widened race window): "
      "every single A record survives — {} of {} present".format(
          sum(1 for i in range(N_WORKERS) if any("host{}".format(i) in l for l in lan_lines)), N_WORKERS),
      all(any("host{}".format(i) in line for line in lan_lines) for i in range(N_WORKERS)))
check("DNSService.add_to_dns under real concurrent threads: every single PTR record survives too",
      all(any("host{}.paralleltest.lab".format(i) in line for line in rev_lines) for i in range(N_WORKERS)))
host_lines = [line for line in lan_lines if "host" in line]
check("DNSService.add_to_dns under real concurrent threads: no duplicate/corrupted lines "
      "(exactly {} A record lines, not more or fewer)".format(N_WORKERS),
      len(host_lines) == N_WORKERS)
check("...on top of the header the zone was created with, written once for all 12 threads",
      len(lan_lines) == N_WORKERS + len(dns_zone.forward_header("paralleltest.lab")))


# ── every backend's copy_vm_image takes source_sha256 ──────────────────────
# setup_vm.py passes source_sha256 to whichever backend the node uses; a backend without the parameter crashed a cloud
# deploy with a TypeError before creating the VM.
import inspect  # noqa: E402

_backends = [c for c in vars(backends).values()
             if inspect.isclass(c) and issubclass(c, backends.VMBackend)]
check("copy_vm_image: every backend accepts source_sha256 ({} backends)".format(len(_backends)),
      len(_backends) > 1 and all("source_sha256" in inspect.signature(c.copy_vm_image).parameters for c in _backends))

# ── the cloud DNS VM's image comes from CLOUD_DNS_IMAGE when set ─────────
# A lab whose own image cannot install BIND (e.g. an unregistered SLES BYOS AMI) gives its DNS VM another image.
_real_resolve = backends.resolve_cloud_account
backends.resolve_cloud_account = lambda d, c, v: ("bake", dict(c, CLOUD_DNS_IMAGE="ami-ubuntu"), "aws")
check("cloud_dns_image: the account's CLOUD_DNS_IMAGE wins",
      backends.cloud_dns_image({}, {}, "smlm.rodeo.lab") == "ami-ubuntu")
backends.resolve_cloud_account = lambda d, c, v: ("bake", dict(c), "aws")
check("cloud_dns_image: unset gives \"\" (ensure_cloud_dns_vm() then tries openSUSE, then the lab's image)",
      backends.cloud_dns_image({}, {}, "smlm.rodeo.lab") == "")
backends.resolve_cloud_account = _real_resolve
_setup_vm_src = (_REPO / "scripts" / "setup_vm.py").read_text()
check("setup_vm.py: cloud_dns_image() reaches ensure_cloud_dns_vm() as preferred_image, the lab's image as iso_image",
      "preferred_image=backends.cloud_dns_image(definition, config, vm_name)" in _setup_vm_src
      and "env.get(\"SOURCE_IMAGE\", \"\"), lab_setup_path" in _setup_vm_src)

# ── waiting for a condition, not for the clock ───────────────────────────
# Two fixed waits were removed: a 5 s guess before polling a rebooted node's port, which the node answered on its
# way down, and a blanket "2 + delay_min minutes for the cluster to stabilise" after an install that already waits
# for every node to report Ready.
_lab = (_REPO / "scripts" / "setup_lab.py").read_text()
check("the reboot wait compares the node's own boot id",
      "lc.boot_id(vm_name)" in _lab and "lc.wait_for_reboot(vm_name, boot_ids[vm_name])" in _lab)
check("the boot id is taken before the node is rebooted",
      _lab.index("boot_ids[vm_name] = lc.boot_id(vm_name)") < _lab.index("for_existing=True).reboot_vm(vm_name)"))
check("the cluster is waited for by its own system workloads",
      "k8s.wait_system_ready(" in _lab and "delay_min" in _lab)
check("setup_lab no longer sleeps at all", "time.sleep(" not in _lab)
check("delay_min became the patience, not the sleep", "timeout=60 * (2 + delay_min)" in _lab)

import k8s as _k8s  # noqa: E402

_waited = []
with mock.patch.object(_k8s, "ssh_run", side_effect=lambda h, c, **k: _waited.append(c) or mock.Mock(returncode=0)):
    ok = _k8s.wait_system_ready(_k8s.get_distro("k3s"), "n1", timeout=120)
check("it asks kubectl to wait for every kube-system pod",
      ok is True and _waited and "wait --for=condition=Ready pods --all -n kube-system --timeout=120s" in _waited[0])
with mock.patch.object(_k8s, "ssh_run", side_effect=lambda h, c, **k: mock.Mock(returncode=1)), \
     mock.patch.object(_k8s, "warn") as warned:
    check("pods that never become ready are a warning, not a dead run",
          _k8s.wait_system_ready(_k8s.get_distro("k3s"), "n1", timeout=5) is False and warned.called)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all live-bugfix regression checks passed")
