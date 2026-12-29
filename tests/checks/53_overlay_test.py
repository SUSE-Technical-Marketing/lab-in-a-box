#!/usr/bin/env python3
# Unit tests for libs/overlay.py — the cross-cloud, SITE-TO-SITE WireGuard
# overlay (hub-and-spoke among SITE GATEWAYS, never individual lab nodes —
# see the module's own docstring). No real
# WireGuard/SSH: ssh_run/ssh_output are monkeypatched directly on the
# module (same convention as 52_ansible_control_node_test.py), and a fake
# VMBackend stands in for backends.ensure_cloud_dns_vm()'s own
# reuse-vs-create test pattern (see 42_cloud_dns_vm_test.py). Run from
# 53_overlay.sh, in its own container — see tests/run_tests.sh.
import ipaddress
import os
import subprocess
import sys
import tempfile
import threading
from unittest import mock
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import lab_creation  # noqa: E402
import overlay  # noqa: E402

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


calls = []
# host -> {cmd_substring: FakeResult} — first matching substring wins; falls back to rc=0/"" .
scripted = {}


def _fake_ssh_run(hostname, cmd, check=True, input_text=None, capture=False, user="root"):
    calls.append((hostname, cmd, input_text))
    for sub, result in scripted.get(hostname, {}).items():
        if sub in cmd:
            return result
    return FakeResult(returncode=0, stdout="")


def _fake_ssh_output(hostname, cmd):
    return _fake_ssh_run(hostname, cmd, capture=True).stdout.strip()


overlay.ssh_run = _fake_ssh_run
overlay.ssh_output = _fake_ssh_output


def reset():
    calls.clear()
    scripted.clear()


class RealHub:
    """
    A hub whose files live in a directory of this container: every command sent to it runs for real, with
    /etc/wireguard read as that directory and the commands that touch the kernel stubbed. Used as a context manager,
    it stands in for overlay's SSH.
    """
    STUBS = {"wg": 'case "$1" in genkey) date +%s%N;; pubkey) sed s/^/pub-/;; esac',
             "ip": ":", "systemctl": ":", "sysctl": ":"}

    def __init__(self, **files):
        self.directory = Path(tempfile.mkdtemp())
        self.etc = self.directory / "wireguard"
        self.etc.mkdir()
        for name, text in files.items():
            (self.etc / name).write_text(text)
        for name, body in self.STUBS.items():
            stub = self.directory / name
            stub.write_text("#!/bin/sh\n{}\n".format(body))
            stub.chmod(0o755)

    def run(self, hostname, cmd, check=True, input_text=None, capture=False, user="root"):
        result = subprocess.run(
            ["sh", "-c", cmd.replace("/etc/wireguard", str(self.etc))], input=input_text or "",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            env=dict(os.environ, PATH="{}:{}".format(self.directory, os.environ["PATH"])))
        if check and result.returncode != 0:
            raise RuntimeError("{}: {}".format(cmd, result.stderr))
        return result

    def text(self, name):
        return (self.etc / name).read_text()

    def __enter__(self):
        overlay.ssh_run = self.run
        overlay.ssh_output = lambda host, cmd: self.run(host, cmd).stdout.strip()
        return self

    def __exit__(self, *_error):
        overlay.ssh_run, overlay.ssh_output = _fake_ssh_run, _fake_ssh_output


def concurrently(*tasks):
    """Run every task in a thread of its own, released together; returns their results in order."""
    start = threading.Barrier(len(tasks))
    results = [None] * len(tasks)

    def one(position):
        start.wait()
        try:
            results[position] = tasks[position]()
        except Exception as error:  # a failure is what the caller compares the result against
            results[position] = error

    threads = [threading.Thread(target=one, args=(position,)) for position in range(len(tasks))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


# ── site_name_for() / hub_vm_name(): naming conventions ────────────────────
check("site_name_for(): libvirt is always 'home', account ignored",
      overlay.site_name_for("libvirt", None) == "home" and overlay.site_name_for("libvirt", "x") == "home")
check("site_name_for(): harvester is also 'home' (on-prem, like libvirt)",
      overlay.site_name_for("harvester", None) == "home")
check("site_name_for(): a cloud backend with no account -> '<backend>-default'",
      overlay.site_name_for("aws", None) == "aws-default" and overlay.site_name_for("aws", "") == "aws-default")
check("site_name_for(): a cloud backend with a named account -> '<backend>-<account>'",
      overlay.site_name_for("aws", "aws-tmm") == "aws-aws-tmm")

check("hub_vm_name(): no/default account -> 'lab-overlay-gw-<backend>'",
      overlay.hub_vm_name("aws", None) == "lab-overlay-gw-aws"
      and overlay.hub_vm_name("aws", "default") == "lab-overlay-gw-aws")
check("hub_vm_name(): named account -> 'lab-overlay-gw-<backend>-<account>'",
      overlay.hub_vm_name("aws", "aws-tmm") == "lab-overlay-gw-aws-aws-tmm")


# ── _render_hub_config / _render_spoke_config: real content, correct prefix ─
hub_conf = overlay._render_hub_config("HUBPRIV", 51820, "10.99.0.1", "10.99.0.0/16")
check("_render_hub_config: embeds the private key", "PrivateKey = HUBPRIV" in hub_conf)
check("_render_hub_config: Address carries the overlay CIDR's own prefix length (/16)",
      "Address = 10.99.0.1/16" in hub_conf)
check("_render_hub_config: ListenPort is set", "ListenPort = 51820" in hub_conf)
check("_render_hub_config: has no [Peer] block — peers are added live via wg set, not baked in",
      "[Peer]" not in hub_conf)

spoke_conf = overlay._render_spoke_config("SPOKEPRIV", "10.99.0.2", "10.99.0.0/16",
                                           "10.99.0.0/16,192.168.88.0/24", "HUBPUB", "203.0.113.50", 51820)
check("_render_spoke_config: embeds the private key", "PrivateKey = SPOKEPRIV" in spoke_conf)
check("_render_spoke_config: Address carries the OVERLAY CIDR's own prefix (its admin address)",
      "Address = 10.99.0.2/16" in spoke_conf)
check("_render_spoke_config: has exactly ONE [Peer] — the hub only (hub-and-spoke)",
      spoke_conf.count("[Peer]") == 1)
check("_render_spoke_config: AllowedIPs is exactly the caller-supplied list (overlay admin CIDR "
      "UNION every other known site's real subnet) — real site-to-site routing, not a single /32",
      "AllowedIPs = 10.99.0.0/16,192.168.88.0/24" in spoke_conf)
check("_render_spoke_config: PersistentKeepalive is set (needed behind NAT)",
      "PersistentKeepalive = 25" in spoke_conf)
check("_render_spoke_config: Endpoint points at the real hub IP:port",
      "Endpoint = 203.0.113.50:51820" in spoke_conf)


# ── generate_wg_keypair: idempotent — reuse vs generate (unchanged mechanics) ──
reset()
scripted["hostA"] = {
    "test -f": FakeResult(returncode=1),
    "cat /etc/wireguard/wg0.key": FakeResult(returncode=0, stdout="PRIVKEYDATA\n"),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="PUBKEYDATA\n"),
}
priv, pub = overlay.generate_wg_keypair("hostA")
check("generate_wg_keypair: returns the real private key content", priv == "PRIVKEYDATA")
check("generate_wg_keypair: returns the real public key content", pub == "PUBKEYDATA")
check("generate_wg_keypair: generates via 'wg genkey | tee ... | wg pubkey' when no key exists",
      any("wg genkey" in c and "wg pubkey" in c for _, c, _ in calls))

reset()
scripted["hostA"] = {
    "test -f": FakeResult(returncode=0),
    "cat /etc/wireguard/wg0.key": FakeResult(returncode=0, stdout="EXISTINGPRIV\n"),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="EXISTINGPUB\n"),
}
priv2, pub2 = overlay.generate_wg_keypair("hostA")
check("generate_wg_keypair: reuses an existing key instead of regenerating",
      priv2 == "EXISTINGPRIV" and not any("wg genkey" in c for _, c, _ in calls))


# ── _allocate_overlay_ip: sequential, reserves the hub address, idempotent per site name ──
reset()
scripted["hub1"] = {"cat /etc/wireguard/overlay_allocations": FakeResult(returncode=0, stdout="")}
ip1 = overlay._allocate_overlay_ip("hub1", "home", "10.99.0.0/24")
check("_allocate_overlay_ip: first allocation skips the hub's own reserved address (.1)",
      ip1 != "10.99.0.1")
check("_allocate_overlay_ip: allocates a real address inside the given CIDR",
      ipaddress.ip_address(ip1) in ipaddress.ip_network("10.99.0.0/24"))
check("_allocate_overlay_ip: persists the allocation in the hub's own file",
      any("overlay_allocations" in c and body == "home {}\n".format(ip1) for _, c, body in calls))

reset()
scripted["hub1"] = {
    "cat /etc/wireguard/overlay_allocations": FakeResult(returncode=0, stdout="home 10.99.0.2\n"),
}
ip_again = overlay._allocate_overlay_ip("hub1", "home", "10.99.0.0/24")
check("_allocate_overlay_ip: a site already recorded gets its EXISTING ip back, not a new one",
      ip_again == "10.99.0.2" and not any(body for _, _, body in calls))


# ── _register_site / list_other_sites: upsert + exclude-self listing ────────
reset()
scripted["hub1"] = {"cat /etc/wireguard/overlay_sites": FakeResult(returncode=0, stdout="")}
overlay._register_site("hub1", "home", "192.168.88.0/24")
check("_register_site: writes the site name + real CIDR to the registry file",
      any(inp and "home 192.168.88.0/24" in inp for _, _, inp in calls))

reset()
scripted["hub1"] = {
    "cat /etc/wireguard/overlay_sites": FakeResult(
        returncode=0, stdout="home 192.168.88.0/24\naws-aws-tmm 172.31.0.0/20\n"),
}
overlay._register_site("hub1", "home", "10.0.0.0/24")
written = next(inp for _, c, inp in calls if "cat > " in c and "overlay_sites" in c)
check("_register_site: replaces an existing site's line (upsert), not appends a duplicate",
      "home 10.0.0.0/24" in written and "home 192.168.88.0/24" not in written)
check("_register_site: leaves OTHER sites' entries untouched",
      "aws-aws-tmm 172.31.0.0/20" in written)

reset()
scripted["hub1"] = {
    "cat /etc/wireguard/overlay_sites": FakeResult(
        returncode=0, stdout="home 192.168.88.0/24\naws-aws-tmm 172.31.0.0/20\n"),
}
others = overlay.list_other_sites("hub1", exclude_site_name="home")
check("list_other_sites: returns every OTHER site as (name, cidr) pairs",
      others == [("aws-aws-tmm", "172.31.0.0/20")])
others_none_excluded = overlay.list_other_sites("hub1")
check("list_other_sites: with no exclusion, returns every registered site",
      set(others_none_excluded) == {("home", "192.168.88.0/24"), ("aws-aws-tmm", "172.31.0.0/20")})


# ── add_peer_to_hub: multi-CIDR AllowedIPs, idempotent ──
reset()
scripted["hub1"] = {"grep -qxF": FakeResult(returncode=1)}  # marker not yet present
overlay.add_peer_to_hub("hub1", "aws-aws-tmm", "GWPUB", ["10.99.0.5/32", "172.31.0.0/20"])
check("add_peer_to_hub: applies the peer LIVE via wg set with the FULL comma-joined AllowedIPs",
      any("wg set wg0 peer" in c and "GWPUB" in c and "10.99.0.5/32,172.31.0.0/20" in c
          for _, c, _ in calls))
check("add_peer_to_hub: persists a marked [Peer] block with the real site subnet, not just a /32",
      any(inp and "# peer: aws-aws-tmm" in inp and "PublicKey = GWPUB" in inp
          and "AllowedIPs = 10.99.0.5/32,172.31.0.0/20" in inp for _, _, inp in calls))
check("add_peer_to_hub: adds a REAL kernel route for every AllowedIPs CIDR via wg0 "
      "(`wg set` alone does not install the kernel route that wg-quick normally would, so the "
      "hub could decrypt traffic from a new peer but had no route to reply)",
      any("ip route replace 10.99.0.5/32 dev wg0" in c for _, c, _ in calls)
      and any("ip route replace 172.31.0.0/20 dev wg0" in c for _, c, _ in calls))

reset()
scripted["hub1"] = {"grep -qxF": FakeResult(returncode=0)}  # marker already present
overlay.add_peer_to_hub("hub1", "aws-aws-tmm", "GWPUB", ["10.99.0.5/32", "172.31.0.0/20"])
check("add_peer_to_hub: still re-asserts the live wg set (idempotent, cheap, always correct)",
      any("wg set wg0 peer" in c for _, c, _ in calls))


# ── ensure_overlay_hub_ready: init vs already-up vs down, + optional site registration ──
reset()
scripted["hub2"] = {
    "test -f /etc/wireguard/wg0.conf": FakeResult(returncode=1),
    "test -f": FakeResult(returncode=1),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="HUBPUBKEY\n"),
    "cat /etc/wireguard/wg0.key": FakeResult(returncode=0, stdout="HUBPRIVKEY\n"),
}
hub_ip, hub_pub = overlay.ensure_overlay_hub_ready("hub2", wg_port=51820, overlay_cidr="10.99.0.0/16")
check("ensure_overlay_hub_ready: hub takes the first usable overlay address", hub_ip == "10.99.0.1")
check("ensure_overlay_hub_ready: returns the real hub public key", hub_pub == "HUBPUBKEY")
check("ensure_overlay_hub_ready: first-time init enables IPv4 forwarding",
      any("net.ipv4.ip_forward=1" in c for _, c, _ in calls))
check("ensure_overlay_hub_ready: first-time init enables+starts wg-quick@wg0",
      any("systemctl enable --now wg-quick@wg0" in c for _, c, _ in calls))
check("ensure_overlay_hub_ready: writes a wg0.conf with NO [Peer] block yet (spokes join later)",
      any(inp and inp.startswith("[Interface]") and "[Peer]" not in inp for _, _, inp in calls))
check("ensure_overlay_hub_ready: with no site_name/site_cidr given, never touches the site registry",
      not any("overlay_sites" in c for _, c, _ in calls))

reset()
scripted["hub2"] = {
    "test -f /etc/wireguard/wg0.conf": FakeResult(returncode=0),
    "wg show wg0": FakeResult(returncode=0),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="HUBPUBKEY\n"),
    "cat /etc/wireguard/overlay_sites": FakeResult(returncode=0, stdout=""),
}
overlay.ensure_overlay_hub_ready("hub2", wg_port=51820, overlay_cidr="10.99.0.0/16",
                                  site_name="aws-aws-tmm", site_cidr="172.31.0.0/20")
check("ensure_overlay_hub_ready: already configured+up — does NOT re-run wg genkey or rewrite the conf",
      not any("wg genkey" in c for _, c, _ in calls)
      and not any(inp and inp.startswith("[Interface]") for _, _, inp in calls))
check("ensure_overlay_hub_ready: WITH site_name/site_cidr given, registers the hub's own site too "
      "(the hub is a site gateway for its own account's nodes, same as every spoke)",
      any(inp and "aws-aws-tmm 172.31.0.0/20" in inp for _, _, inp in calls))

reset()
scripted["hub2"] = {
    "test -f /etc/wireguard/wg0.conf": FakeResult(returncode=0),
    "wg show wg0": FakeResult(returncode=1),  # configured but down (e.g. after a reboot)
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="HUBPUBKEY\n"),
}
overlay.ensure_overlay_hub_ready("hub2", wg_port=51820, overlay_cidr="10.99.0.0/16")
check("ensure_overlay_hub_ready: configured but down — brings wg0 up without regenerating keys",
      any("systemctl enable --now wg-quick@wg0" in c for _, c, _ in calls)
      and not any("wg genkey" in c for _, c, _ in calls))


# ── ensure_overlay_hub / ensure_site_gateway_vm: reuse vs create (fake backend) ──
class _FakeBackendReuse:
    def __init__(self, state="running"):
        self.account = ""
        self.calls = []
        self.state = state

    def vm_exists(self, vm_name):
        self.calls.append(("vm_exists", vm_name))
        return True

    def vm_state(self, vm_name):
        self.calls.append(("vm_state", vm_name))
        return self.state

    def start_vm(self, vm_name):
        self.calls.append(("start_vm", vm_name))
        self.state = "running"

    def get_ip(self, vm_name):
        self.calls.append(("get_ip", vm_name))
        return "203.0.113.9"

    def ensure_stable_address(self, vm_name):
        # A backend that reserves nothing answers "": the caller keeps the address the provider gave.
        self.calls.append(("ensure_stable_address", vm_name))
        return ""

    def create_vm(self, *a, **kw):
        raise AssertionError("create_vm() must not be called when the VM already exists")


reset()
scripted["203.0.113.9"] = {
    "test -f /etc/wireguard/wg0.conf": FakeResult(returncode=0),
    "wg show wg0": FakeResult(returncode=0),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="REUSEDPUB\n"),
}
reuse_backend = _FakeBackendReuse()
hub_public_ip, hub_overlay_ip, hub_pub = overlay.ensure_overlay_hub(
    reuse_backend, "aws", "ami-xyz", "/tmp/lab-setup", "ssh-ed25519 AAAAfake test@example")
check("ensure_overlay_hub: reuse path checks vm_exists() with the fixed 'lab-overlay-gw-<backend>' name",
      ("vm_exists", "lab-overlay-gw-aws") in reuse_backend.calls)
check("ensure_overlay_hub: reuse path returns the existing hub's real public IP",
      hub_public_ip == "203.0.113.9")
check("ensure_overlay_hub: reuse path still returns a real overlay IP + pubkey",
      hub_overlay_ip == "10.99.0.1" and hub_pub == "REUSEDPUB")


class _FakeBackendCreate:
    def __init__(self):
        self.account = "prod"
        self.calls = []

    def vm_exists(self, vm_name):
        self.calls.append(("vm_exists", vm_name))
        return False

    def vm_state(self, vm_name):
        raise AssertionError("vm_state() must not be called when the VM does not exist")

    def copy_vm_image(self, *a, **kw):
        self.calls.append(("copy_vm_image", a, kw))

    def push_provisioning_files(self, *a, **kw):
        self.calls.append(("push_provisioning_files", a, kw))

    def create_vm(self, vm_name, cpu, mem, dsk, network, **kwargs):
        self.calls.append(("create_vm", vm_name, cpu, mem, dsk, network, kwargs))
        return "203.0.113.77"

    def ensure_stable_address(self, vm_name):
        self.calls.append(("ensure_stable_address", vm_name))
        return ""


reset()
scripted["203.0.113.77"] = {
    "test -f /etc/wireguard/wg0.conf": FakeResult(returncode=1),
    "test -f": FakeResult(returncode=1),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="NEWHUBPUB\n"),
    "cat /etc/wireguard/wg0.key": FakeResult(returncode=0, stdout="NEWHUBPRIV\n"),
}
create_backend = _FakeBackendCreate()
with tempfile.TemporaryDirectory() as tmp, mock.patch.object(overlay, "wait_for_ssh_command", return_value=True):
    hub_public_ip2, _, _ = overlay.ensure_overlay_hub(
        create_backend, "aws", "ami-xyz", tmp, "ssh-ed25519 AAAAfake test@example", wg_port=51820)
    check("ensure_overlay_hub: create path writes a cloud-init user-data file "
          "(create_vm() dies without one)",
          (Path(tmp) / "cloud-init" / "lab-overlay-gw-aws-prod_user-data").exists())
check("ensure_overlay_hub: create path uses the per-account gateway name ('lab-overlay-gw-aws-prod')",
      ("vm_exists", "lab-overlay-gw-aws-prod") in create_backend.calls)
check("ensure_overlay_hub: create path returns the newly created hub's real IP",
      hub_public_ip2 == "203.0.113.77")
create_call = next(c for c in create_backend.calls if c[0] == "create_vm")
check("ensure_overlay_hub: create path opens the WireGuard UDP port via the existing open_ports kwarg "
      "(the HUB needs an inbound listener — unlike a plain spoke gateway, see ensure_site_gateway_vm)",
      create_call[-1].get("open_ports") == ["51820/udp"])

reset()
create_backend2 = _FakeBackendCreate()
waits = []
with tempfile.TemporaryDirectory() as tmp, \
        mock.patch.object(overlay, "wait_for_ssh_command", side_effect=lambda h, c, **kw: waits.append((h, c)) or True):
    gw_ip = overlay.ensure_site_gateway_vm(create_backend2, "aws", "ami-xyz", tmp,
                                            "ssh-ed25519 AAAAfake test@example")
check("ensure_site_gateway_vm: create path returns the new gateway's real IP", gw_ip == "203.0.113.77")
check("ensure_site_gateway_vm: create path waits for cloud-init to finish before returning",
      waits == [("203.0.113.77", "test -f /var/lib/cloud/instance/boot-finished")])
died = []
with tempfile.TemporaryDirectory() as tmp, mock.patch.object(overlay, "wait_for_ssh_command", return_value=False), \
        mock.patch.object(overlay, "die", side_effect=lambda m: died.append(m) or (_ for _ in ()).throw(SystemExit(1))):
    try:
        overlay.ensure_site_gateway_vm(_FakeBackendCreate(), "aws", "ami-xyz", tmp, "ssh-ed25519 AAAAfake test@example")
    except SystemExit:
        pass
check("ensure_site_gateway_vm: dies naming the VM when cloud-init never finishes",
      len(died) == 1 and "lab-overlay-gw-aws-prod" in died[0])
gw_create_call = next(c for c in create_backend2.calls if c[0] == "create_vm")
check("ensure_site_gateway_vm: does NOT open any inbound port (a spoke gateway only connects OUT)",
      "open_ports" not in gw_create_call[-1] or not gw_create_call[-1].get("open_ports"))
check("ensure_site_gateway_vm: sizes the gateway from the CLOUD_INFRA_VM_* constants, not its own literals",
      (gw_create_call[2], gw_create_call[3], gw_create_call[4])
      == (lab_creation.CLOUD_INFRA_VM_CPUS, lab_creation.CLOUD_INFRA_VM_MEM_MIB,
          lab_creation.CLOUD_INFRA_VM_DSK_GIB))
check("the gateway gets at least 1 GiB, the floor its image needs to decompress a kernel at boot",
      lab_creation.CLOUD_INFRA_VM_MEM_MIB >= 1024)


# ── a stopped hub or gateway is started, not reported as broken ──────────────
# Stopped is the normal state after vm_power.py powered the lab down, and both VMs are shared across labs, so the
# next run starts them again rather than refusing or replacing them. The address is read AFTER the start, because a
# provider that released the public address on stop hands back a different one.
reset()
scripted["203.0.113.9"] = {
    "test -f /etc/wireguard/wg0.conf": FakeResult(returncode=0),
    "wg show wg0": FakeResult(returncode=0),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="REUSEDPUB\n"),
}
stopped_hub = _FakeBackendReuse(state="stopped")
overlay.ensure_overlay_hub(stopped_hub, "aws", "ami-xyz", "/tmp/lab-setup", "ssh-ed25519 AAAAfake test@example")
check("ensure_overlay_hub: a stopped hub is started instead of being refused",
      ("start_vm", "lab-overlay-gw-aws") in stopped_hub.calls)
check("ensure_overlay_hub: the hub's address is read only after it was started",
      stopped_hub.calls.index(("start_vm", "lab-overlay-gw-aws"))
      < stopped_hub.calls.index(("get_ip", "lab-overlay-gw-aws")))

reset()
scripted["203.0.113.9"] = {
    "test -f /etc/wireguard/wg0.conf": FakeResult(returncode=0),
    "wg show wg0": FakeResult(returncode=0),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="REUSEDPUB\n"),
}
running_hub = _FakeBackendReuse(state="running")
overlay.ensure_overlay_hub(running_hub, "aws", "ami-xyz", "/tmp/lab-setup", "ssh-ed25519 AAAAfake test@example")
check("ensure_overlay_hub: a running hub is left alone, never restarted",
      not any(c[0] == "start_vm" for c in running_hub.calls))

reset()
stopped_gw = _FakeBackendReuse(state="shut off")
gw_ip_stopped = overlay.ensure_site_gateway_vm(stopped_gw, "aws", "ami-xyz", "/tmp/lab-setup",
                                               "ssh-ed25519 AAAAfake test@example")
check("ensure_site_gateway_vm: a stopped gateway is started instead of being refused",
      ("start_vm", "lab-overlay-gw-aws") in stopped_gw.calls)
check("ensure_site_gateway_vm: a started gateway's address is still returned",
      gw_ip_stopped == "203.0.113.9")
check("ensure_site_gateway_vm: the gateway's address is read only after it was started",
      stopped_gw.calls.index(("start_vm", "lab-overlay-gw-aws"))
      < stopped_gw.calls.index(("get_ip", "lab-overlay-gw-aws")))


# ── a parallel run creates one hub, not one per worker ───────────────────────
# Both functions look the VM up and then create it, so without the shared lock N workers each find it absent and
# each create one (the four duplicate DNS instances of 2026-10-30). The hub and the site gateway of one account are
# the same VM name, so they share the "overlay" lock.
class _CountingBackend:
    """Counts create_vm() calls, and reports the VM as existing only once one has been created."""

    def __init__(self):
        self.account = "race"
        self.created = []
        self._lock = threading.Lock()

    def vm_exists(self, vm_name):
        return bool(self.created)

    def vm_state(self, vm_name):
        return "running"

    def get_ip(self, vm_name):
        return "203.0.113.55"

    def ensure_stable_address(self, vm_name):
        return ""

    def copy_vm_image(self, *a, **kw):
        pass

    def push_provisioning_files(self, *a, **kw):
        pass

    def create_vm(self, vm_name, cpu, mem, dsk, network, **kwargs):
        with self._lock:
            self.created.append(vm_name)
        return "203.0.113.55"


reset()
scripted["203.0.113.55"] = {
    "test -f /etc/wireguard/wg0.conf": FakeResult(returncode=0),
    "wg show wg0": FakeResult(returncode=0),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="RACEPUB\n"),
}
race_backend = _CountingBackend()
with tempfile.TemporaryDirectory() as tmp, mock.patch.object(overlay, "wait_for_ssh_command", return_value=True):
    _race_threads = [threading.Thread(
        target=overlay.ensure_overlay_hub,
        args=(race_backend, "aws", "ami-xyz", tmp, "ssh-ed25519 AAAAfake test@example")) for _ in range(4)]
    for _t in _race_threads:
        _t.start()
    for _t in _race_threads:
        _t.join()
check("ensure_overlay_hub: four concurrent calls create exactly one hub VM", len(race_backend.created) == 1)

reset()
race_gw = _CountingBackend()
with tempfile.TemporaryDirectory() as tmp, mock.patch.object(overlay, "wait_for_ssh_command", return_value=True):
    _race_threads = [threading.Thread(
        target=overlay.ensure_site_gateway_vm,
        args=(race_gw, "aws", "ami-xyz", tmp, "ssh-ed25519 AAAAfake test@example")) for _ in range(4)]
    for _t in _race_threads:
        _t.start()
    for _t in _race_threads:
        _t.join()
check("ensure_site_gateway_vm: four concurrent calls create exactly one gateway VM", len(race_gw.created) == 1)


# ── ensure_overlay_site_gateway: full site-join flow, AllowedIPs covers every known site ──
reset()
scripted["gw1"] = {
    "test -f": FakeResult(returncode=1),
    "cat /etc/wireguard/wg0.key": FakeResult(returncode=0, stdout="GWPRIV\n"),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="GWPUB\n"),
    "wg show wg0": FakeResult(returncode=1),  # not up yet
}
scripted["hub3"] = {
    "cat /etc/wireguard/overlay_allocations": FakeResult(returncode=0, stdout=""),
    "cat /etc/wireguard/overlay_sites": FakeResult(returncode=0, stdout="aws-aws-tmm 172.31.0.0/20\n"),
    "grep -qxF": FakeResult(returncode=1),
}
gw_overlay_ip = overlay.ensure_overlay_site_gateway(
    "home", "gw1", "hub3", "HUBPUBKEY", 51820, "192.168.88.0/24", overlay_cidr="10.99.0.0/16")
check("ensure_overlay_site_gateway: returns a real allocated overlay admin IP",
      ipaddress.ip_address(gw_overlay_ip) in ipaddress.ip_network("10.99.0.0/16"))
check("ensure_overlay_site_gateway: registers its OWN site with its real subnet",
      any(h == "hub3" and inp and "home 192.168.88.0/24" in inp for h, _, inp in calls))
check("ensure_overlay_site_gateway: writes a spoke config whose AllowedIPs covers BOTH the overlay "
      "admin CIDR and every OTHER already-known site's real subnet (172.31.0.0/20)",
      any(h == "gw1" and inp and "AllowedIPs = 10.99.0.0/16,172.31.0.0/20" in inp
          for h, _, inp in calls))
check("ensure_overlay_site_gateway: brings the interface up via systemctl (not yet up)",
      any(h == "gw1" and "systemctl enable --now wg-quick@wg0" in c for h, c, _ in calls))
check("ensure_overlay_site_gateway: enables IPv4 forwarding on the gateway itself (it now forwards "
      "for its own site's other nodes, not just the hub)",
      any(h == "gw1" and "net.ipv4.ip_forward=1" in c for h, c, _ in calls))
check("ensure_overlay_site_gateway: registers itself on the hub with its admin /32 PLUS its real "
      "site subnet as AllowedIPs — real site-to-site routing",
      any(h == "hub3" and "wg set wg0 peer" in c and "GWPUB" in c
          and "192.168.88.0/24" in c for h, c, _ in calls))

# Re-run (already up, a new remote site appeared meanwhile): reloads via down+up, AllowedIPs grows.
reset()
scripted["gw1"] = {
    "test -f": FakeResult(returncode=0),
    "cat /etc/wireguard/wg0.key": FakeResult(returncode=0, stdout="GWPRIV\n"),
    "cat /etc/wireguard/wg0.pub": FakeResult(returncode=0, stdout="GWPUB\n"),
    "wg show wg0": FakeResult(returncode=0),  # already up
}
scripted["hub3"] = {
    "cat /etc/wireguard/overlay_allocations": FakeResult(returncode=0, stdout="home 10.99.0.2\n"),
    "cat /etc/wireguard/overlay_sites": FakeResult(
        returncode=0, stdout="home 192.168.88.0/24\naws-aws-tmm 172.31.0.0/20\ngcp-default 10.0.0.0/24\n"),
    "grep -qxF": FakeResult(returncode=0),
}
gw_overlay_ip2 = overlay.ensure_overlay_site_gateway(
    "home", "gw1", "hub3", "HUBPUBKEY", 51820, "192.168.88.0/24", overlay_cidr="10.99.0.0/16")
check("ensure_overlay_site_gateway: re-join reuses its previously allocated overlay admin IP",
      gw_overlay_ip2 == "10.99.0.2")
check("ensure_overlay_site_gateway: re-join with an already-up interface reloads via wg-quick down+up",
      any(h == "gw1" and "wg-quick down wg0" in c and "wg-quick up wg0" in c for h, c, _ in calls))
check("ensure_overlay_site_gateway: refreshed AllowedIPs now covers a THIRD site that joined later "
      "(gcp-default) — routing knowledge grows on every re-run",
      any(h == "gw1" and inp and "172.31.0.0/20" in inp and "10.0.0.0/24" in inp
          for h, _, inp in calls))
check("ensure_overlay_site_gateway: excludes its OWN site (home) from its own AllowedIPs list",
      not any(h == "gw1" and inp and inp.count("192.168.88.0/24") > 0 for h, _, inp in calls))


# ── ensure_route_via_site_gateway: writes an idempotent persistent route unit on a plain node ──
reset()
overlay.ensure_route_via_site_gateway("mercury.mydemo.lab", "192.168.88.5", ["172.31.0.0/20"])
check("ensure_route_via_site_gateway: writes a route script with the real gateway IP and CIDR",
      any(inp and "ip route replace 172.31.0.0/20 via 192.168.88.5" in inp for _, _, inp in calls))
check("ensure_route_via_site_gateway: installs+enables a systemd oneshot unit for persistence",
      any("systemctl daemon-reload" in c and "enable --now lab-overlay-routes.service" in c
          for _, c, _ in calls))
check("ensure_route_via_site_gateway: the unit's ExecStart points at the real route script",
      any(inp and "ExecStart=/etc/lab-overlay-routes.sh" in inp for _, _, inp in calls))

reset()
overlay.ensure_route_via_site_gateway("mercury.mydemo.lab", "192.168.88.5", [])
check("ensure_route_via_site_gateway: no remote CIDRs at all -> complete no-op (nothing to route yet)",
      len(calls) == 0)


print()
# ── the node registry: who the hub routes to ───────────────────────────────
# Gaps closed here: a node provisioned before another site joined never learned that site's subnet, and a retired
# site's routes could never be taken off the nodes holding them, because the hub knew its sites but not their nodes.
reset()
overlay.register_node("hub", "aws-tmm", "n1.lab", "10.0.0.9")
written = [body for host, cmd, body in calls if body is not None and "overlay_nodes" in cmd]
check("a node is recorded on the hub, one line per node",
      written and written[-1].strip() == "aws-tmm n1.lab 10.0.0.9")

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_nodes": FakeResult(stdout="aws-tmm n1.lab 10.0.0.9\n")}
overlay.register_node("hub", "aws-tmm", "n1.lab", "10.0.0.250")
written = [body for host, cmd, body in calls if body is not None and "overlay_nodes" in cmd]
check("recording the same node again replaces its line rather than adding one",
      written and written[-1].strip() == "aws-tmm n1.lab 10.0.0.250")

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_nodes":
                   FakeResult(stdout="home n0.lab 192.168.88.73\naws-tmm n1.lab 10.0.0.9\n")}
check("every node is listed", overlay.list_nodes("hub")
      == [("home", "n0.lab", "192.168.88.73"), ("aws-tmm", "n1.lab", "10.0.0.9")])
check("one site's nodes can be asked for on their own",
      overlay.list_nodes("hub", site_name="home") == [("home", "n0.lab", "192.168.88.73")])

with RealHub(overlay_nodes="home n0.lab 192.168.88.73\naws-tmm n1.lab 10.0.0.9\naws-tmm n1xlab 10.0.0.8\n") as hub:
    overlay.forget_node("hub", "n1.lab")
    check("forgetting a node drops that node's line and no other",
          hub.text("overlay_nodes") == "home n0.lab 192.168.88.73\naws-tmm n1xlab 10.0.0.8\n")

with mock.patch.object(overlay, "ssh_run", side_effect=RuntimeError("no route")), \
        mock.patch.object(overlay, "warn") as warned:
    overlay.forget_node("hub", "n1.lab")
check("forgetting a node on a hub that cannot be reached is a warning, so a teardown goes on", warned.called)

# ── a node learns about a site that joined after it ───────────────────────
reset()
scripted["hub"] = {
    "cat /etc/wireguard/overlay_nodes": FakeResult(stdout="home n0.lab 192.168.88.73\naws-tmm n1.lab 10.0.0.9\n"),
    "cat /etc/wireguard/overlay_sites": FakeResult(stdout="home 192.168.88.0/24\naws-tmm 10.0.0.0/16\n"),
}
refreshed, unreachable = overlay.refresh_routes("hub")
check("every registered node is refreshed", (refreshed, unreachable) == (2, 0))
home_script = [body for host, cmd, body in calls
               if host == "n0.lab" and body and "ip route replace" in body]
check("the home node is routed to the other site's subnet, via its own gateway",
      home_script and "ip route replace 10.0.0.0/16 via 192.168.88.73" in home_script[-1])
check("...and not to its own site's subnet",
      home_script and "192.168.88.0/24" not in home_script[-1])
cloud_script = [body for host, cmd, body in calls
                if host == "n1.lab" and body and "ip route replace" in body]
check("the cloud node is routed the other way, via its own gateway",
      cloud_script and "ip route replace 192.168.88.0/24 via 10.0.0.9" in cloud_script[-1])
check("one site's nodes can be refreshed alone",
      overlay.refresh_routes("hub", only_site="home")[0] == 1)

# A node that is not answering is reported, not retried forever: its own next provisioning run routes it anyway.
reset()
scripted["hub"] = {
    "cat /etc/wireguard/overlay_nodes": FakeResult(stdout="home n0.lab 192.168.88.73\n"),
    "cat /etc/wireguard/overlay_sites": FakeResult(stdout="home 192.168.88.0/24\naws-tmm 10.0.0.0/16\n"),
}
scripted["n0.lab"] = {"true": FakeResult(returncode=255)}
check("an unreachable node is counted, and nothing is written to it",
      overlay.refresh_routes("hub") == (0, 1)
      and not any(host == "n0.lab" and body for host, _c, body in calls))

# The last other site going away leaves a node with no overlay route at all, not a stale one.
reset()
scripted["hub"] = {
    "cat /etc/wireguard/overlay_nodes": FakeResult(stdout="home n0.lab 192.168.88.73\n"),
    "cat /etc/wireguard/overlay_sites": FakeResult(stdout="home 192.168.88.0/24\n"),
}
overlay.refresh_routes("hub")
check("the route script and its unit are removed when no other site is left",
      any(host == "n0.lab" and "rm -f /etc/lab-overlay-routes.sh" in cmd for host, cmd, _b in calls))

# ── retiring a site ───────────────────────────────────────────────────────
reset()
scripted["hub"] = {
    "cat /etc/wireguard/overlay_sites": FakeResult(stdout="home 192.168.88.0/24\naws-tmm 10.0.0.0/16\n"),
    "cat /etc/wireguard/overlay_nodes": FakeResult(stdout="home n0.lab 192.168.88.73\naws-tmm n1.lab 10.0.0.9\n"),
}
cidr = overlay.retire_site("hub", "aws-tmm")
hub_cmds = "\n".join(cmd for host, cmd, _b in calls if host == "hub")
check("the site's CIDR is reported back", cidr == "10.0.0.0/16")
check("its gateway stops being a peer of the hub", "# peer: aws-tmm" in hub_cmds and "wg set wg0 peer" in hub_cmds)
check("the hub stops routing its subnet", "ip route del 10.0.0.0/16 dev wg0" in hub_cmds)
_HOME = {"overlay_sites": "home 192.168.88.0/24\n", "overlay_allocations": "home 10.99.0.2\n",
         "overlay_nodes": "", "overlay_dns": "home 192.168.88.73 mydemo.lab\n",
         "wg0.conf": "[Interface]\nPrivateKey = k\n\n# peer: home\n[Peer]\nPublicKey = h\nAllowedIPs = a\n"}
_RETIRED = {"overlay_sites": "aws-tmm 10.0.0.0/16\n", "overlay_allocations": "aws-tmm 10.99.0.3\n",
            "overlay_nodes": "", "overlay_dns": "aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n",
            "wg0.conf": "\n# peer: aws-tmm\n[Peer]\nPublicKey = t\nAllowedIPs = b\n"}
with RealHub(**{name: _HOME[name] + _RETIRED[name] for name in _HOME}) as hub:
    overlay.retire_site("hub", "aws-tmm")
    for registry in _HOME:
        check("retiring a site leaves {} with the other site's entry alone".format(registry),
              hub.text(registry).strip() == _HOME[registry].strip())
check("no VM is created, started or destroyed",
      not any(k in hub_cmds for k in ("virsh", "virt-install", "run-instances", "terminate-instances")))

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_sites": FakeResult(stdout="home 192.168.88.0/24\n")}
check("retiring a site the hub does not have changes nothing",
      overlay.retire_site("hub", "nope") == ""
      and not any("ip route del" in cmd for _h, cmd, _b in calls))

# ── the command that exposes all of it ────────────────────────────────────
r = subprocess.run([sys.executable, str(_REPO / "scripts" / "overlay_ctl.py"), "--help"],
                   stdout=subprocess.PIPE, universal_newlines=True)
check("overlay_ctl.py explains itself", r.returncode == 0 and "retire" in r.stdout and "--hub" in r.stdout)
r = subprocess.run([sys.executable, str(_REPO / "scripts" / "overlay_ctl.py"), "list"],
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
check("it refuses to guess which hub to talk to", r.returncode != 0)
source = (_REPO / "scripts" / "overlay_ctl.py").read_text()
check("retiring a site asks first, since the hub is shared with every other lab",
      "Retire it? [y/N]" in source and "--yes" in source)
check("the installer deploys it",
      "overlay_ctl.py" in (_REPO / "install_automation_node_scripts.sh").read_text())

# ── a new site's arrival routes the nodes that are already there ──────────
setup_vm_source = (_REPO / "scripts" / "setup_vm.py").read_text()
check("provisioning records the node on the hub",
      "overlay.register_node(hub_host, this_site, vm_name, gateway_lan_ip)" in setup_vm_source)
check("...and refreshes the nodes of every other site, which is what closes the gap",
      "overlay.refresh_routes(hub_host)" in setup_vm_source)


# ── cross-site DNS: the record is written where it has to resolve ─────────
# Every DNS server here is a master of the same zone and a record arrives by being written into its zone file
# (libs/services.py), so a node becomes resolvable at another site by writing it there as well. The hub is where a
# run learns the other sites' servers.
reset()
overlay.register_dns_server("hub", "home", "192.168.88.73")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("a site's DNS server is recorded on the hub", written and written[-1].strip() == "home 192.168.88.73")

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns": FakeResult(stdout="home 192.168.88.73\n")}
overlay.register_dns_server("hub", "home", "192.168.88.9")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("registering the same site again replaces its line", written and written[-1].strip() == "home 192.168.88.9")

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="home 192.168.88.73\naws-tmm 10.0.0.53\n")}
check("every site's server is listed",
      overlay.list_dns_servers("hub") == [("home", "192.168.88.73"), ("aws-tmm", "10.0.0.53")])
check("a site's own server is left out when it asks, since the local write already reached it",
      overlay.list_dns_servers("hub", exclude_site="home") == [("aws-tmm", "10.0.0.53")])

# ── which servers a reconciliation reaches, which is all the overlay decides ──
reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="home 192.168.88.73\naws-tmm 10.0.0.53\n")}
with mock.patch.object(overlay.ipalloc, "local_ips", return_value=set()):
    servers = overlay.dns_servers("hub", "mydemo.lab")
check("every registered site's DNS server is a master to reconcile",
      servers == [("home", "192.168.88.73"), ("aws-tmm", "10.0.0.53")])
check("...named with its site, so the command can say which server it compared",
      all(isinstance(entry, tuple) and len(entry) == 2 for entry in servers))

# This node is a master of the zone itself, reached as the local server rather than over SSH, so listing it as a
# remote one would have it compared against itself.
reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="home 192.168.88.73\naws 10.0.0.53\n")}
with mock.patch.object(overlay.ipalloc, "local_ips", return_value={"192.168.88.73"}):
    servers = overlay.dns_servers("hub", "mydemo.lab")
check("a site served by this automation node itself is left out", servers == [("aws", "10.0.0.53")])
check("nothing is written while deciding who the masters are",
      not any(body for _h, _c, body in calls if body))

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns": FakeResult(stdout="")}
with mock.patch.object(overlay.ipalloc, "local_ips", return_value=set()):
    check("a hub with no registered server leaves nothing to compare against",
          overlay.dns_servers("hub", "mydemo.lab") == [])

check("the zone is no longer replaced from this node, since its copy holds every site's records only where it "
      "drives every site", not hasattr(overlay, "sync_zone_to_sites"))

setup_vm_source = (_REPO / "scripts" / "setup_vm.py").read_text()
check("the site's DNS server is registered with the zone it serves, so another lab's is not written to",
      'mydomain=env.get("mydomain", "")' in setup_vm_source)
check("provisioning registers this site's DNS server",
      "overlay.register_dns_server(hub_host, this_site, site_dns_server," in setup_vm_source)
check("...and writes the node's record into the other sites' servers",
      "overlay.list_dns_servers(" in setup_vm_source and "exclude_site=this_site" in setup_vm_source
      and "remote_dns_servers=other_dns" in setup_vm_source)
check("a libvirt or harvester site is served by this automation node's own BIND",
      'site_dns_server = env.get("mydns", "")' in setup_vm_source)
ctl = (_REPO / "scripts" / "overlay_ctl.py").read_text()
check("the command reconciles the sites' DNS servers",
      "dns-sync" in ctl and "overlay.dns_servers(" in ctl)
check("...by comparing what each one answers, not by overwriting it from this node",
      "service.sync_zone(" in ctl and "cat > " not in ctl)
check("...reporting only when asked, and removing only when asked",
      "service.report_zone(" in ctl and "service.prune_zone(" in ctl)
check("--check and --prune are rejected together, since they ask for opposite things",
      "--check and --prune ask for opposite things" in ctl)
check("the reverse zone can be compared too, so PTR drift is not invisible",
      "mynet_reverse" in ctl)


# ── both of a site DNS server's addresses, and which one a record is written through ──
# A site's records reach another site's server over SSH. Across the overlay that is its PRIVATE address, which
# never moves and keeps the traffic inside the tunnel; but an automation node whose own lab has no site of its own
# is not a peer of the hub and has no route to it, so the public address stays recorded as the fallback.
reset()
overlay._private_dns_reachable.clear()
overlay.register_dns_server("hub", "aws-tmm", "203.0.113.9", "mydemo.lab", private_ip="10.0.0.53")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("a site's DNS server is recorded with both of its addresses",
      written and written[-1].strip() == "aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53")

reset()
overlay._private_dns_reachable.clear()
overlay.register_dns_server("hub", "aws-tmm", "203.0.113.9", private_ip="10.0.0.53")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("the private address is only recorded behind a domain, so a line can always be read by position",
      written and written[-1].strip() == "aws-tmm 203.0.113.9")

reset()
overlay._private_dns_reachable.clear()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n")}
check("a record is written through the site's private address when it answers, keeping the traffic on the "
      "overlay", overlay.list_dns_servers("hub", mydomain="mydemo.lab") == [("aws-tmm", "10.0.0.53")])

reset()
overlay._private_dns_reachable.clear()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n")}
scripted["10.0.0.53"] = {"true": FakeResult(returncode=1)}
check("it falls back to the public address when the private one cannot be reached from here, which is the case "
      "for an automation node that is not itself a site gateway",
      overlay.list_dns_servers("hub", mydomain="mydemo.lab") == [("aws-tmm", "203.0.113.9")])

reset()
overlay._private_dns_reachable.clear()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n")}
overlay.list_dns_servers("hub", mydomain="mydemo.lab")
overlay.list_dns_servers("hub", mydomain="mydemo.lab")
probes = [cmd for host, cmd, _body in calls if host == "10.0.0.53" and cmd == "true"]
check("the private address is probed once per run however many nodes ask, not once per node", len(probes) == 1)

reset()
overlay._private_dns_reachable.clear()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns": FakeResult(stdout="home 192.168.88.73 mydemo.lab\n")}
check("a line written before the private address was recorded is still read correctly",
      overlay.list_dns_servers("hub", mydomain="mydemo.lab") == [("home", "192.168.88.73")])


# ── one line per (site, domain), because one DNS server holds several labs' zones ──
# A cloud account's DNS VM is shared by every lab there and holds one zone per lab
# (backends.ensure_cloud_dns_vm()), so two labs state two true things about one server. Keyed on the site alone,
# the second to run replaced the first's line, and the first lab's next run then found its own site registered
# for another domain, left that server out, and stopped writing its records to the very server holding its zone.
reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n")}
overlay.register_dns_server("hub", "aws-tmm", "203.0.113.9", "mydemoaws.lab", private_ip="10.0.0.53")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("a second lab on the same account adds its own line instead of replacing the first lab's",
      written and sorted(written[-1].split("\n")) == sorted([
          "", "aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53", "aws-tmm 203.0.113.9 mydemoaws.lab 10.0.0.53"]))

reset()
overlay._private_dns_reachable.clear()
_TWO_LABS = ("aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n"
             "aws-tmm 203.0.113.9 mydemoaws.lab 10.0.0.53\n")
scripted["hub"] = {"cat /etc/wireguard/overlay_dns": FakeResult(stdout=_TWO_LABS)}
check("each lab is then written through that one server, which is what was silently lost before",
      overlay.list_dns_servers("hub", mydomain="mydemo.lab") == [("aws-tmm", "10.0.0.53")]
      and overlay.list_dns_servers("hub", mydomain="mydemoaws.lab") == [("aws-tmm", "10.0.0.53")])
check("...and a site is returned once, not once per line it holds",
      len(overlay.list_dns_servers("hub", mydomain="mydemo.lab")) == 1)

reset()
overlay._private_dns_reachable.clear()
_logged = []
scripted["hub"] = {"cat /etc/wireguard/overlay_dns": FakeResult(stdout=_TWO_LABS)}
with mock.patch.object(overlay, "log", side_effect=lambda m: _logged.append(m)):
    other = overlay.list_dns_servers("hub", mydomain="third.lab")
check("a site serving no zone of this lab is still left out", other == [])
check("...and the message names every domain it does serve, so the reason is readable",
      _logged and "mydemo.lab" in _logged[-1] and "mydemoaws.lab" in _logged[-1])

reset()
overlay._private_dns_reachable.clear()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="aws-tmm 203.0.113.9\naws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n")}
check("a line naming this lab's domain beats a legacy line naming none, so a site carrying both is written "
      "through the server its own domain is recorded against",
      overlay.list_dns_servers("hub", mydomain="mydemo.lab") == [("aws-tmm", "10.0.0.53")])

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="aws-tmm 203.0.113.9\naws-tmm 203.0.113.9 other.lab\n")}
overlay.register_dns_server("hub", "aws-tmm", "203.0.113.9", "mydemo.lab", private_ip="10.0.0.53")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("registering a site drops its own line from before the domain was recorded, which cannot be told apart "
      "from this one and would otherwise be read as every other lab's server for ever",
      written and "aws-tmm 203.0.113.9\n" not in written[-1]
      and "aws-tmm 203.0.113.9 other.lab" in written[-1]
      and "aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53" in written[-1])

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\nhome 192.168.88.73 mydemo.lab\n")}
overlay.register_dns_server("hub", "aws-tmm", "198.51.100.9", "mydemo.lab", private_ip="10.0.0.53")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("re-registering the same site and domain replaces that one line and leaves another site's alone",
      written and "aws-tmm 198.51.100.9 mydemo.lab 10.0.0.53" in written[-1]
      and "203.0.113.9" not in written[-1] and "home 192.168.88.73 mydemo.lab" in written[-1])

# ── a destroyed lab takes its own line off, and only its own ───────────────
reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns": FakeResult(stdout=_TWO_LABS)}
removed = overlay.forget_dns_server("hub", "aws-tmm", "mydemo.lab")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("destroying a lab removes its own (site, domain) line", removed is True)
check("...and leaves the other lab's line on the same server alone",
      written and written[-1].strip() == "aws-tmm 203.0.113.9 mydemoaws.lab 10.0.0.53")

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns": FakeResult(stdout=_TWO_LABS)}
check("a lab that has no line there changes nothing, which is every lab destroyed before this existed",
      overlay.forget_dns_server("hub", "aws-tmm", "never-registered.lab") is False
      and not [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd])
check("a lab with no domain removes nothing rather than guessing at a line",
      overlay.forget_dns_server("hub", "aws-tmm", "") is False)

reset()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                   FakeResult(stdout="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n")}
overlay.forget_dns_server("hub", "aws-tmm", "mydemo.lab")
written = [body for host, cmd, body in calls if body is not None and "overlay_dns" in cmd]
check("removing the last line empties the file instead of writing a blank one named as a site",
      written and written[-1] == "")

# The hub is looked up, never created: a teardown that brought an overlay hub into being would be absurd.
destroy_lab_source = (_REPO / "scripts" / "destroy_lab.py").read_text()
check("destroy_lab.py takes this lab's DNS registrations off the hub",
      "overlay.forget_dns_server(hub_host, site_name, mydomain)" in destroy_lab_source)
check("...finding the hub without creating one",
      "overlay.existing_hub_host(" in destroy_lab_source
      and "ensure_overlay_hub" not in destroy_lab_source)
check("...one (site, domain) pair per site, since a lab's nodes can sit on different sites and its kclusters "
      "can name different domains, through the same lab_sites() the --with-infra gates use",
      "for site_name, (_vm_name, _account, zones) in sorted(lab_sites(" in destroy_lab_source
      and "overlay.forget_dns_server(hub_host, site_name, mydomain)" in destroy_lab_source)

check("existing_hub_host() answers \"\" with no hub account configured, which is every lab with no overlay",
      overlay.existing_hub_host({}) == "")


# ── the server is resolved from this host's own zone, not from what the registry wrote down ──
# A site name already determines its DNS VM's name, so the registry never had to record it, and the address can
# come from the zone this host holds a copy of rather than from state written earlier.
check("a cloud site's DNS VM name is derived from the site",
      overlay.dns_vm_name_for_site("aws-tmm") == "lab-dns-aws-tmm"
      and overlay.dns_vm_name_for_site("hetzner-default") == "lab-dns-hetzner")
check("the libvirt and Harvester site has none: its DNS server is the automation node itself",
      overlay.dns_vm_name_for_site("home") == "" and overlay.dns_vm_name_for_site("") == "")

with tempfile.TemporaryDirectory() as _zones:
    Path(_zones, "mydemo.lab.lan").write_text(
        "$TTL 300\n@ IN SOA ns admin ( 1 )\nlab-dns-aws-tmm         IN  A       198.51.100.9\n")
    Path(_zones, "mydemo.lab.site-aws-tmm.lan").write_text(
        "$TTL 300\n@ IN SOA ns admin ( 1 )\nlab-dns-aws-tmm         IN  A       10.0.0.77\n")
    reset()
    overlay._private_dns_reachable.clear()
    scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                       FakeResult(stdout="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n")}
    with mock.patch.object(overlay.services, "NAMED_ZONE_DIR", Path(_zones)):
        resolved = overlay.list_dns_servers("hub", mydomain="mydemo.lab")
    check("the zone's own record wins over the address the registry recorded, so a server whose address changed "
          "is still reached without anything re-registering it", resolved == [("aws-tmm", "10.0.0.77")])

    reset()
    overlay._private_dns_reachable.clear()
    with mock.patch.object(overlay.services, "NAMED_ZONE_DIR", Path(_zones)), \
            mock.patch.object(overlay, "ssh_run",
                              side_effect=lambda host, cmd, **kw: FakeResult(returncode=1)
                              if host == "10.0.0.77" else FakeResult()), \
            mock.patch.object(overlay, "ssh_output", return_value="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n"):
        unreachable = overlay.list_dns_servers("hub", mydomain="mydemo.lab")
    check("...and the public one from the same zone is the fallback when the private one cannot be reached",
          unreachable == [("aws-tmm", "198.51.100.9")])

with tempfile.TemporaryDirectory() as _empty:
    reset()
    overlay._private_dns_reachable.clear()
    scripted["hub"] = {"cat /etc/wireguard/overlay_dns":
                       FakeResult(stdout="aws-tmm 203.0.113.9 mydemo.lab 10.0.0.53\n")}
    with mock.patch.object(overlay.services, "NAMED_ZONE_DIR", Path(_empty)):
        first_run = overlay.list_dns_servers("hub", mydomain="mydemo.lab")
    check("before that record exists, and for a reader holding no copy of the zone, the recorded addresses are "
          "still used: a lookup that cannot fail today must not start failing",
          first_run == [("aws-tmm", "10.0.0.53")])

reset()
overlay._private_dns_reachable.clear()
scripted["hub"] = {"cat /etc/wireguard/overlay_dns": FakeResult(stdout="home 192.168.88.73 mydemo.lab\n")}
check("the home site keeps its recorded address, which is mydns and does not move",
      overlay.list_dns_servers("hub", mydomain="mydemo.lab") == [("home", "192.168.88.73")])


# ── concurrent runs: the hub keeps every change, whichever automation node sent it ──────────────────────────────
# Each thread stands for a run of its own: they share nothing but the hub.
_SITES = ["site-{}".format(number) for number in range(12)]
with RealHub(overlay_allocations="") as hub:
    given = concurrently(*[lambda name=name: overlay._allocate_overlay_ip("hub", name, "10.99.0.0/24")
                           for name in _SITES])
    check("twelve sites joining at once get twelve different addresses: {}".format(given),
          len({str(address) for address in given}) == 12 and all(isinstance(address, str) for address in given))
    check("...and the hub recorded the address each one was told",
          dict(line.split() for line in hub.text("overlay_allocations").splitlines()) == dict(zip(_SITES, given)))
    check("...with no partial file left behind", not list(hub.etc.glob("*.new")))

with RealHub(overlay_allocations="") as hub:
    given = concurrently(*[lambda: overlay._allocate_overlay_ip("hub", "home", "10.99.0.0/24")] * 6)
    check("one site joining from several runs at once gets one address: {}".format(given),
          given == ["10.99.0.2"] * 6 and hub.text("overlay_allocations") == "home 10.99.0.2\n")

with RealHub() as hub:
    concurrently(*[lambda name=name, number=number: overlay._register_site(
        "hub", name, "10.{}.0.0/16".format(number)) for number, name in enumerate(_SITES)])
    check("twelve sites registering at once are all there",
          sorted(hub.text("overlay_sites").split()[::2]) == sorted(_SITES))
    concurrently(*[lambda name=name: overlay.register_node("hub", "home", name + ".lab", "192.168.88.73")
                   for name in _SITES],
                 *[lambda name=name: overlay.register_dns_server("hub", name, "203.0.113.9", "mydemo.lab")
                   for name in _SITES])
    check("...and so are the nodes and the DNS servers",
          len(hub.text("overlay_nodes").splitlines()) == 12 and len(hub.text("overlay_dns").splitlines()) == 12)

with RealHub(**{"wg0.conf": "[Interface]\n"}) as hub:
    concurrently(*[lambda: overlay.add_peer_to_hub("hub", "home", "KEY", ["10.99.0.2/32"])] * 6)
    check("a gateway added by several runs at once has one [Peer] block",
          hub.text("wg0.conf").count("# peer: home") == 1)

with RealHub() as hub:
    keys = concurrently(*[lambda: overlay.ensure_overlay_hub_ready("hub")] * 6)
    key = hub.text("wg0.key").strip()
    check("a hub set up by several runs at once has one key, the one its configuration and every run name",
          keys == [("10.99.0.1", "pub-" + key)] * 6 and hub.text("wg0.conf").count("PrivateKey = " + key) == 1)

with RealHub(overlay_sites="home 192.168.88.0/24\n") as hub:
    before = (hub.etc / "overlay_sites").stat().st_ino
    overlay._register_site("hub", "home", "192.168.88.0/24")
    check("registering what the hub already holds writes nothing",
          (hub.etc / "overlay_sites").stat().st_ino == before)

with RealHub() as hub, mock.patch.object(overlay, "_locked", side_effect=lambda script: "exit 3"):
    try:
        overlay._register_site("hub", "home", "192.168.88.0/24")
        refused = ""
    except RuntimeError as error:
        refused = str(error)
check("a hub that cannot be written to is an error naming the file and the hub",
      "overlay_sites" in refused and "hub" in refused)


if failures:
    print("{} check(s) FAILED:".format(len(failures)))
    for f in failures:
        print(" -", f)
    sys.exit(1)
print("all overlay checks passed")
