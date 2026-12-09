#!/usr/bin/env python3
# Unit tests for libs/backends.py's ensure_cloud_dns_vm() and its cloud-init generator
# (_cloud_dns_vm_user_data()). No real cloud account needed: a fake backend records every call made on
# it. Verifies the reuse-vs-create decision, the generated YAML's validity and shell-script
# correctness, and CLOUD_BACKEND_NAMES' own membership — not real provider behavior. Run from
# 42_cloud_dns_vm.sh, in its own container — see tests/run_tests.sh.
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import backends  # noqa: E402
import lab_creation  # noqa: E402
import dns_zone  # noqa: E402
import services  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def _cp(rc, stdout="", stderr=""):
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr=stderr)


# ── CLOUD_BACKEND_NAMES: every registered backend except libvirt/harvester ─
check("CLOUD_BACKEND_NAMES excludes libvirt", "libvirt" not in backends.CLOUD_BACKEND_NAMES)
check("CLOUD_BACKEND_NAMES excludes harvester", "harvester" not in backends.CLOUD_BACKEND_NAMES)
for name in ("hetzner", "aws", "gcp", "alibaba", "scaleway", "upcloud", "ovhcloud", "exoscale"):
    check("CLOUD_BACKEND_NAMES includes '{}'".format(name), name in backends.CLOUD_BACKEND_NAMES)
check("CLOUD_BACKEND_NAMES has exactly the 8 cloud backends, no more/fewer",
      len(backends.CLOUD_BACKEND_NAMES) == 8)


# ── _cloud_dns_vm_user_data(): produces valid, parseable YAML ──────────────
user_data = backends._cloud_dns_vm_user_data("ssh-ed25519 AAAAtest test@example", "mydemo.lab")
check("_cloud_dns_vm_user_data() starts with the real #cloud-config header",
      user_data.startswith("#cloud-config\n"))
check("_cloud_dns_vm_user_data() embeds the real SSH pubkey", "ssh-ed25519 AAAAtest test@example" in user_data)
check("_cloud_dns_vm_user_data() installs the real bind9 package", "bind9" in user_data)

try:
    import yaml
    parsed = yaml.safe_load(user_data)
    check("the generated cloud-init is valid YAML", isinstance(parsed, dict))
    runcmd = parsed.get("runcmd", [])
    check("runcmd is a non-empty list of shell command strings",
          isinstance(runcmd, list) and len(runcmd) > 0 and all(isinstance(c, str) for c in runcmd))
    joined = "\n".join(runcmd)
    # The zone is NOT created here: this VM is one of the lab's DNS masters, so DNSService.ensure_zone() creates
    # it over SSH once the VM is up, the same way it does for every other master. One zone-creation path.
    check("runcmd does not write the zone file, which ensure_zone() does over SSH",
          "mydemo.lab.lan" not in joined)
    check("...nor the zone stanza", not any('zone "mydemo.lab"' in c for c in runcmd))
    check("runcmd creates the zone directory its own named may read, from the one shared table",
          any('mkdir -p "$ZONE_DIR"' in c for c in runcmd))
    check("the directory is chosen per family: /etc/bind on Debian and Ubuntu, /var/lib/named elsewhere",
          any("ZONE_DIR={}".format(dns_zone.ZONE_DIR_DEBIAN) in c
              and "ZONE_DIR={}".format(dns_zone.ZONE_DIR_DEFAULT) in c for c in runcmd))
    check("runcmd does NOT create a bind9.service -> named.service alias symlink, since Ubuntu's "
          "bind9 package already ships a working named.service, which the symlink would shadow",
          not any("ln -sf" in c and "named.service" in c for c in runcmd))
    # Using each distribution's own permitted directory is what removes the need to rewrite its AppArmor profile
    # or relabel for SELinux: a zone under /etc/bind is already readable by Debian's confined named.
    check("runcmd no longer rewrites the AppArmor profile",
          not any("apparmor" in c.lower() for c in runcmd))
    check("...nor relabels for SELinux", not any("named_zone_t" in c for c in runcmd))
    check("runcmd enables and starts named (no alias needed) at the end",
          runcmd[-2].startswith("systemctl enable --now named"))
    detect = runcmd[0]
    check("runcmd first picks the BIND package, user and config file per OS family from /etc/os-release",
          detect.startswith(". /etc/os-release") and "apt-get install -y bind9" in detect
          and "zypper --non-interactive install bind" in detect and "dnf install -y bind" in detect)
    check("cloud-config installs no package itself: the package name differs per OS family",
          "packages" not in parsed)
    check("the include of this project's own zone file is not written here either, since the file it would "
          "include is written by ensure_zone() over SSH",
          not any("include \"/etc/named.lab.conf\";" in c for c in runcmd))
    check("runcmd writes no serving policy, which ensure_cloud_dns_vm() writes over SSH as the whole named.conf",
          not any("allow-recursion" in c or "options" in c for c in runcmd))

    # Every runcmd entry must actually be a runnable shell command — real, not just
    # syntactically-plausible-looking text.
    all_ok = True
    for cmd in runcmd:
        result = subprocess.run(["bash", "-n", "-c", cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode != 0:
            all_ok = False
            print("  bash -n rejected:", cmd, "->", result.stderr.decode("utf-8", "replace"))
    check("every generated runcmd entry is syntactically valid shell (bash -n)", all_ok)
except ImportError:
    print("no PyYAML for this interpreter — the YAML-parse checks run under python3.11")


# ── ensure_cloud_dns_vm(): reuse path — vm_exists() + get_ip(), no create_vm() call ──
class _FakeBackendReuse:
    def __init__(self, state="running"):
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
        return "203.0.113.100"

    def ensure_stable_address(self, vm_name):
        # What every real backend answers when it reserves nothing: "", so the caller keeps the provider's
        # address. A backend that does reserve one returns it, and the DNS VM is then read at that address.
        self.calls.append(("ensure_stable_address", vm_name))
        return ""

    def get_private_ip(self, vm_name):
        self.calls.append(("get_private_ip", vm_name))
        return "10.0.0.53"

    def create_vm(self, *a, **kw):
        self.calls.append(("create_vm", a, kw))
        raise AssertionError("create_vm() must not be called when the DNS VM already exists")

    def opensuse_image(self):
        raise AssertionError("opensuse_image() must not be called when the DNS VM already exists")

    def provider_resolver(self):
        return ""


# A reused DNS VM is only reused when it answers: every reuse check below says it does, and the refusal when it
# does not is checked on its own further down.
_serving = mock.patch.object(backends._lc, "wait_for_ssh_command", return_value=True)

reuse_backend = _FakeBackendReuse()
with _serving, tempfile.TemporaryDirectory() as tempfile_dir:
    ip = backends.ensure_cloud_dns_vm(
        reuse_backend, "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab", "ami-xyz", tempfile_dir)
check("ensure_cloud_dns_vm() returns the existing DNS VM's real IP on reuse", ip == "203.0.113.100")
check("ensure_cloud_dns_vm() checks vm_exists() with the fixed 'lab-dns-<backend>' name",
      ("vm_exists", "lab-dns-aws") in reuse_backend.calls)
check("ensure_cloud_dns_vm() calls get_ip() on reuse", ("get_ip", "lab-dns-aws") in reuse_backend.calls)
# The DNS VM belongs to no lab, so no lab definition's static_ip can speak for it: every lab on this backend
# resolves through it, and an address that moves breaks all of them at once.
check("ensure_cloud_dns_vm() reserves the DNS VM's address whatever any lab definition says",
      ("ensure_stable_address", "lab-dns-aws") in reuse_backend.calls)
check("...before reading the address, so a DNS VM that came back from a stop on a new address is read at the "
      "reserved one",
      reuse_backend.calls.index(("ensure_stable_address", "lab-dns-aws"))
      < reuse_backend.calls.index(("get_ip", "lab-dns-aws")))

# The views are configured on every call that names a site, on a reused VM as on a new one.
with mock.patch.object(services.DNSService, "serve_site_view", return_value=True) as served, \
        mock.patch.object(services.DNSService, "add_to_dns") as registered, \
        mock.patch.object(backends._lc, "wait_for_ssh_command", return_value=True), \
        tempfile.TemporaryDirectory() as tempfile_dir:
    backends.ensure_cloud_dns_vm(_FakeBackendReuse(), "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab",
                                 "ami-xyz", tempfile_dir, site="aws-acct1")
check("a reused DNS VM is given its site's view, at the address this host reaches it by",
      served.call_count == 1 and served.call_args[0][:2] == ("203.0.113.100", "aws-acct1"))
check("...and its own A record, so the one host of a cloud lab nothing could name becomes resolvable",
      registered.call_count == 1
      and registered.call_args[0][:4] == ("lab-dns-aws.mydemo.lab", "203.0.113.100", "mydemo.lab", ""))
check("...written into its own zone and into this host's, and into its site's view at its private address, which "
      "is how a client inside that site reaches it",
      registered.call_args[1] == {"remote_dns_servers": ["203.0.113.100"], "site": "aws-acct1",
                                  "private_ip": "10.0.0.53"})
check("...for the private ranges and the server's own networks",
      "localnets" in served.call_args[0][2] and "10.0.0.0/8" in served.call_args[0][2])
with mock.patch.object(services.DNSService, "serve_site_view", return_value=True) as served, \
        mock.patch.object(services.DNSService, "add_to_dns") as unregistered, \
        mock.patch.object(backends._lc, "wait_for_ssh_command", return_value=True), \
        tempfile.TemporaryDirectory() as tempfile_dir:
    backends.ensure_cloud_dns_vm(_FakeBackendReuse(), "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab",
                                 "ami-xyz", tempfile_dir)
check("without a site, what the server serves is left alone", not served.called)
check("...and no record is written either: with no site there is no view to put a private address in, and the "
      "public one alone would be wrong for every client already inside one", not unregistered.called)

# An instance that never booted still has an address, so having one is not being alive. Reusing it would point
# every node of the lab at a server that answers nothing.
_refusals = []
with mock.patch.object(backends._lc, "wait_for_ssh_command", return_value=False), \
        mock.patch.object(backends, "die", side_effect=lambda m, *a, **kw: _refusals.append(m)), \
        tempfile.TemporaryDirectory() as tempfile_dir:
    backends.ensure_cloud_dns_vm(_FakeBackendReuse(), "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab",
                                 "ami-xyz", tempfile_dir)
check("a DNS VM that has an address but does not serve is refused, not reused",
      _refusals and "not serving DNS" in _refusals[0])
check("the refusal says how to recover", _refusals and "Destroy it" in _refusals[0])

# ── a DNS VM that is merely powered off is started again, not declared broken ──
# This is the normal state after vm_power.py stopped the lab: the next run brings its own DNS back with it,
# instead of telling the operator to delete the VM with the provider's own tooling.
stopped_backend = _FakeBackendReuse(state="stopped")
with mock.patch.object(backends._lc, "wait_for_ssh_command", return_value=True) as probed, \
        mock.patch.object(backends, "POWER_POLL_SECONDS", 0), \
        tempfile.TemporaryDirectory() as tempfile_dir:
    ip = backends.ensure_cloud_dns_vm(
        stopped_backend, "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab", "ami-xyz", tempfile_dir)
check("a stopped DNS VM is started instead of being refused",
      ("start_vm", "lab-dns-aws") in stopped_backend.calls)
check("...and is then reused, with its address read after the start, not before",
      ip == "203.0.113.100"
      and stopped_backend.calls.index(("start_vm", "lab-dns-aws"))
      < stopped_backend.calls.index(("get_ip", "lab-dns-aws")))
check("...and is given the create path's own patience to boot and bring named up",
      probed.call_args[1].get("timeout") == 240)

running_backend = _FakeBackendReuse(state="running")
with mock.patch.object(backends._lc, "wait_for_ssh_command", return_value=True) as probed, \
        tempfile.TemporaryDirectory() as tempfile_dir:
    backends.ensure_cloud_dns_vm(
        running_backend, "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab", "ami-xyz", tempfile_dir)
check("a DNS VM that is already up is not started again",
      not any(c[0] == "start_vm" for c in running_backend.calls))
check("...and is only given the short probe, because a healthy server answers at once",
      probed.call_args[1].get("timeout") == 30)


class _WontStart(_FakeBackendReuse):
    def start_vm(self, vm_name):
        self.calls.append(("start_vm", vm_name))   # the provider accepted it; the VM never comes up


_refusals = []
wont_start = _WontStart(state="stopped")
with mock.patch.object(backends, "die", side_effect=lambda m, *a, **kw: _refusals.append(m)), \
        mock.patch.object(backends, "POWER_POLL_SECONDS", 0), \
        mock.patch.object(backends, "POWER_WAIT_SECONDS", 0), \
        mock.patch.object(backends._lc, "wait_for_ssh_command", return_value=True), \
        tempfile.TemporaryDirectory() as tempfile_dir:
    backends.ensure_cloud_dns_vm(
        wont_start, "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab", "ami-xyz", tempfile_dir)
check("a DNS VM that does not come up is refused, naming the state it is stuck in",
      _refusals and "did not start" in _refusals[0] and "stopped" in _refusals[0])


class _NoPower(_FakeBackendReuse):
    def start_vm(self, vm_name):
        raise NotImplementedError


with mock.patch.object(backends._lc, "wait_for_ssh_command", return_value=True), \
        tempfile.TemporaryDirectory() as tempfile_dir:
    ip = backends.ensure_cloud_dns_vm(
        _NoPower(state="stopped"), "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab", "ami-xyz",
        tempfile_dir)
check("a backend with no power support falls through to the health probe rather than crashing",
      ip == "203.0.113.100")

# The state vocabulary itself: shared with scripts/vm_power.py, so one spelling cannot drift from the other.
for _state in ("stopped", "Stopped", "shut off", "SHUTOFF", "TERMINATED", "SHELVED_OFFLOADED", "off", "poweroff"):
    check("'{}' is a powered-off state".format(_state),
          backends.state_matches(_state, backends.POWERED_OFF_STATES))
for _state in ("running", "Running", "ACTIVE", "pending"):
    check("'{}' is not read as powered off".format(_state),
          not backends.state_matches(_state, backends.POWERED_OFF_STATES))
check("a state the provider did not report matches nothing",
      not backends.state_matches("", backends.POWERED_OFF_STATES)
      and not backends.state_matches(None, backends.RUNNING_STATES))
check("'running' and 'ACTIVE' are the states a started VM has arrived in",
      backends.state_matches("running", backends.RUNNING_STATES)
      and backends.state_matches("ACTIVE", backends.RUNNING_STATES))


# ── ensure_cloud_dns_vm(): create path — vm_exists() False, full create flow, real IP returned ──
class _FakeBackendCreate:
    def __init__(self, opensuse=""):
        self.calls = []
        self.opensuse = opensuse

    def opensuse_image(self):
        self.calls.append(("opensuse_image",))
        return self.opensuse

    def vm_exists(self, vm_name):
        self.calls.append(("vm_exists", vm_name))
        return False

    def provider_resolver(self):
        return "169.254.169.253"

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method=""):
        self.calls.append(("copy_vm_image", iso_image, vm_name, vm_dsk_gb, config_method))

    def push_provisioning_files(self, vm_name, config_method=""):
        self.calls.append(("push_provisioning_files", vm_name, config_method))

    def create_vm(self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network, config_method="", iso_image="", mymac=None,
                  open_ports=None):
        self.calls.append(("create_vm", vm_name, vm_cpu, vm_mem, vm_dsk_gb, config_method, iso_image))
        self.open_ports = open_ports
        return "203.0.113.101"

    def ensure_stable_address(self, vm_name):
        self.calls.append(("ensure_stable_address", vm_name))
        return ""

    def get_private_ip(self, vm_name):
        self.calls.append(("get_private_ip", vm_name))
        return "10.0.0.54"


create_backend = _FakeBackendCreate()
with tempfile.TemporaryDirectory() as tempfile_dir:
    # ensure_cloud_dns_vm() itself (not the backend) polls `ssh ... systemctl is-active named`
    # after create_vm() returns, because cloud-init's package install continues after the IP is assigned.
    # Mocked here the same way every other backend test in this suite mocks subprocess.run.
    with mock.patch.object(backends.subprocess, "run", return_value=_cp(0)):
        ip = backends.ensure_cloud_dns_vm(
            create_backend, "hetzner", "ssh-ed25519 AAAAtest test@example", "mydemo.lab",
            "ubuntu-24.04", tempfile_dir)
    userdata_file = Path(tempfile_dir) / "cloud-init" / "lab-dns-hetzner_user-data"
    check("ensure_cloud_dns_vm() writes the DNS VM's own cloud-init file to the real expected path",
          userdata_file.is_file())

check("ensure_cloud_dns_vm() returns the newly created DNS VM's real IP", ip == "203.0.113.101")
with tempfile.TemporaryDirectory() as tempfile_dir, \
        mock.patch.object(backends.subprocess, "run", return_value=_cp(0)), \
        mock.patch.object(services.DNSService, "add_to_dns") as registered, \
        mock.patch.object(services.DNSService, "serve_site_view", return_value=True) as served:
    backends.ensure_cloud_dns_vm(_FakeBackendCreate(), "hetzner", "ssh-ed25519 AAAAtest test@example",
                                 "mydemo.lab", "ubuntu-24.04", tempfile_dir, site="hetzner-default")
check("a new DNS VM is given its site's view once it is up",
      served.call_count == 1 and served.call_args[0][:2] == ("203.0.113.101", "hetzner-default"))
check("a new DNS VM is given its own A record too",
      registered.call_count == 1
      and registered.call_args[0][0] == "lab-dns-hetzner.mydemo.lab"
      and registered.call_args[1]["private_ip"] == "10.0.0.54")
# vm_name sits at a different tuple index per call shape: index 1 for vm_exists/
# push_provisioning_files/create_vm, index 2 for copy_vm_image(iso_image, vm_name, ...).
_vm_name_by_call = {
    "vm_exists": lambda c: c[1], "copy_vm_image": lambda c: c[2],
    "push_provisioning_files": lambda c: c[1], "create_vm": lambda c: c[1],
    "ensure_stable_address": lambda c: c[1],
    "get_private_ip": lambda c: c[1],
    "opensuse_image": lambda c: "lab-dns-hetzner",
}
check("ensure_cloud_dns_vm() uses the fixed 'lab-dns-<backend>' name throughout",
      all(_vm_name_by_call[c[0]](c) == "lab-dns-hetzner" for c in create_backend.calls)
      and ("vm_exists", "lab-dns-hetzner") in create_backend.calls)
check("ensure_cloud_dns_vm() falls back to the lab's own image when the backend has no openSUSE image",
      any(c[0] == "create_vm" and c[6] == "ubuntu-24.04" for c in create_backend.calls))
check("ensure_cloud_dns_vm() sizes the DNS VM from the CLOUD_INFRA_VM_* constants, not its own literals",
      any(c[0] == "create_vm"
          and c[2] == lab_creation.CLOUD_INFRA_VM_CPUS
          and c[3] == lab_creation.CLOUD_INFRA_VM_MEM_MIB
          and c[4] == lab_creation.CLOUD_INFRA_VM_DSK_GIB
          for c in create_backend.calls))
check("a shared infra VM gets at least 1 GiB, the floor its image needs to decompress a kernel at boot",
      lab_creation.CLOUD_INFRA_VM_MEM_MIB >= 1024)
call_order = [c[0] for c in create_backend.calls]
check("ensure_cloud_dns_vm() follows the real call order: vm_exists -> copy_vm_image -> "
      "push_provisioning_files -> create_vm -> ensure_stable_address",
      call_order == ["vm_exists", "opensuse_image", "copy_vm_image", "push_provisioning_files", "create_vm",
                     "ensure_stable_address"])
check("the new DNS VM's address is reserved before anything is told what it is: on a provider that reserves "
      "one, the address create_vm() reported is not the address the VM keeps",
      call_order.index("ensure_stable_address") == len(call_order) - 1)


# ── ensure_cloud_dns_vm(): image order — CLOUD_DNS_IMAGE, then openSUSE, then the lab's image ──
def _created_image(backend, preferred=""):
    with tempfile.TemporaryDirectory() as d, mock.patch.object(backends.subprocess, "run", return_value=_cp(0)):
        backends.ensure_cloud_dns_vm(backend, "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab",
                                     "ami-lab", d, preferred_image=preferred)
    return [c[6] for c in backend.calls if c[0] == "create_vm"][0]


check("ensure_cloud_dns_vm() boots the backend's openSUSE image when CLOUD_DNS_IMAGE is unset",
      _created_image(_FakeBackendCreate(opensuse="ami-leap")) == "ami-leap")
_preferred_backend = _FakeBackendCreate(opensuse="ami-leap")
check("ensure_cloud_dns_vm() boots CLOUD_DNS_IMAGE when set, without looking up openSUSE",
      _created_image(_preferred_backend, preferred="ami-chosen") == "ami-chosen"
      and ("opensuse_image",) not in _preferred_backend.calls)
check("ensure_cloud_dns_vm() boots the lab's image when there is neither",
      _created_image(_FakeBackendCreate()) == "ami-lab")


# ── suse_catalogue.newest_leap(): highest Leap version, then newest date, matching architecture ──
import suse_catalogue  # noqa: E402

_catalogue = [
    {"name": "openSUSE-Leap-15-6-v20261001-hvm-ssd-x86_64", "id": "ami-156", "publishedon": "20261001"},
    {"name": "openSUSE-Leap-16-0-v20260801-hvm-ssd-x86_64", "id": "ami-16-old", "publishedon": "20260801"},
    {"name": "openSUSE-Leap-16-0-v20260930-hvm-ssd-x86_64", "id": "ami-16-new", "publishedon": "20260930"},
    {"name": "openSUSE-Leap-16-0-v20261005-hvm-ssd-arm64", "id": "ami-16-arm", "publishedon": "20261005"},
    {"name": "suse-sles-16-0-v20261010-hvm-ssd-x86_64", "id": "ami-sles", "publishedon": "20261010"},
]
check("newest_leap(): picks Leap 16.0 over a newer-dated 15.6, the latest 16.0 build, and only x86_64",
      suse_catalogue.newest_leap(_catalogue, "-x86_64").get("id") == "ami-16-new")
check("newest_leap(): the arm64 build when asked for it",
      suse_catalogue.newest_leap(_catalogue, "-arm64").get("id") == "ami-16-arm")
check("newest_leap(): {} when the list has no openSUSE Leap image",
      suse_catalogue.newest_leap(_catalogue[-1:], "-x86_64") == {})

# ── suse_catalogue.newest_sles(): the plain pay-as-you-go SLES, never a BYOS or a different product ──
# A BYOS image needs a registration code before its zypper installs anything, and chost, sapcal and hardened are
# other products, so a lab that just wants a SLES node must not be handed one of those.
_sles = [
    {"name": "suse-sles-15-7-v20261012-hvm-ssd-x86_64", "id": "ami-157", "publishedon": "20261012"},
    {"name": "suse-sles-16-0-v20260901-hvm-ssd-x86_64", "id": "ami-16-old", "publishedon": "20260901"},
    {"name": "suse-sles-16-0-v20261008-hvm-ssd-x86_64", "id": "ami-16-new", "publishedon": "20261008"},
    {"name": "suse-sles-16-0-byos-v20261013-hvm-ssd-x86_64", "id": "ami-16-byos", "publishedon": "20261013"},
    {"name": "suse-sles-16-0-chost-byos-v20261014-hvm-ssd-x86_64", "id": "ami-16-chost", "publishedon": "20261014"},
    {"name": "suse-sles-16-0-sapcal-v20261015-hvm-ssd-x86_64", "id": "ami-16-sap", "publishedon": "20261015"},
    {"name": "suse-sles-16-0-hardened-byos-v20261016-hvm-ssd-x86_64", "id": "ami-16-hard",
     "publishedon": "20261016"},
    {"name": "suse-sles-16-0-v20261009-hvm-ssd-arm64", "id": "ami-16-arm", "publishedon": "20261009"},
    {"name": "openSUSE-Leap-16-0-v20261015-hvm-ssd-x86_64", "id": "ami-leap", "publishedon": "20261015"},
]
check("newest_sles(): the newest plain SLES 16, not the newer-dated BYOS, chost, sapcal or hardened builds",
      suse_catalogue.newest_sles(_sles, "-x86_64").get("id") == "ami-16-new")
check("newest_sles(): one major version when asked",
      suse_catalogue.newest_sles(_sles, "-x86_64", major=15).get("id") == "ami-157")
check("newest_sles(): the arm64 build when asked for it",
      suse_catalogue.newest_sles(_sles, "-arm64").get("id") == "ami-16-arm")
check("newest_sles(): openSUSE Leap is not SLES",
      suse_catalogue.newest_sles([_sles[-1]], "-x86_64") == {})
check("newest_sles(): {} when no major matches",
      suse_catalogue.newest_sles(_sles, "-x86_64", major=12) == {})

# ── a lab can name the product instead of an AMI ID ───────────────────────
# An ID copied by hand ages: SUSE publishes a new build every few weeks, and the wrong one can be a different
# product. A SLES 15 AMI has no NetworkManager for RKE2 to configure, which is how a GPU lab failed.
_res = backends.AWSBackend.__new__(backends.AWSBackend)
_res.region = "eu-central-1"
with mock.patch.object(suse_catalogue, "active_images", return_value=_sles):
    check("'sles16' resolves to the region's newest SLES 16 AMI, BYOS by default (2026-11-12)",
          _res.resolve_image_name("sles16") == "ami-16-byos")
    check("'sles16.0' means the same", _res.resolve_image_name("sles16.0") == "ami-16-byos")
    check("'sles' takes the newest major there is", _res.resolve_image_name("sles") == "ami-16-byos")
    check("the name is case-insensitive", _res.resolve_image_name("SLES16") == "ami-16-byos")
    check("'sles16-payg' opts back into the plain pay-as-you-go AMI",
          _res.resolve_image_name("sles16-payg") == "ami-16-new")
    check("'sles16-byos' still works too, now a no-op since it's the default",
          _res.resolve_image_name("sles16-byos") == "ami-16-byos")
    check("an AMI ID is left exactly as it is",
          _res.resolve_image_name("ami-0123456789abcdef0") == "ami-0123456789abcdef0")
    check("a libvirt image name is left alone too, since a lab may hold both",
          _res.resolve_image_name("SL-Micro.x86_64-6.1-Default-qcow-GM.qcow2")
          == "SL-Micro.x86_64-6.1-Default-qcow-GM.qcow2")
with mock.patch.object(suse_catalogue, "active_images", return_value=[]):
    try:
        _res.resolve_image_name("sles16")
        check("a region with no such image is an error naming the alternative", False)
    except SystemExit:
        pass
with mock.patch.object(suse_catalogue, "active_images", side_effect=OSError("no route")):
    try:
        _res.resolve_image_name("sles16")
        check("an unreachable catalogue is an error, not a silent wrong image", False)
    except SystemExit:
        pass
check("every other backend passes anything that is not a product name through unchanged",
      backends.HetznerBackend.__new__(backends.HetznerBackend).resolve_image_name("my-snapshot") == "my-snapshot")
check("the resolution happens before the AMI is looked up",
      "iso_image = self.resolve_image_name(iso_image, instance_type=instance_type)"
      in (_REPO / "libs" / "backends.py").read_text())


# ── AWSBackend.opensuse_image(): the region's newest Leap AMI; "" with a warning when unreachable ──
_aws = backends.AWSBackend.__new__(backends.AWSBackend)
_aws.region = "eu-central-1"
with mock.patch.object(suse_catalogue, "active_images", return_value=_catalogue) as _active:
    check("AWSBackend.opensuse_image(): the newest Leap x86_64 AMI of the region",
          _aws.opensuse_image() == "ami-16-new")
check("AWSBackend.opensuse_image(): asks SUSE's catalogue for its own region",
      _active.call_args[0] == ("amazon", "eu-central-1"))
_warnings = []
with mock.patch.object(suse_catalogue, "active_images", side_effect=OSError("timed out")), \
     mock.patch.object(backends._lc, "warn", side_effect=_warnings.append):
    check("AWSBackend.opensuse_image(): \"\" when the catalogue cannot be reached", _aws.opensuse_image() == "")
check("AWSBackend.opensuse_image(): warns when the catalogue cannot be reached",
      len(_warnings) == 1 and "eu-central-1" in _warnings[0])
check("VMBackend.opensuse_image(): \"\" for a backend without a lookup",
      backends.HetznerBackend.__new__(backends.HetznerBackend).opensuse_image() == "")


# ── ensure_cloud_dns_vm(): create path — create_vm() reports no IP dies clearly ──
class _FakeBackendNoIP(_FakeBackendCreate):
    def create_vm(self, *a, **kw):
        return None


died = []
with mock.patch.object(backends, "die",
                        side_effect=lambda msg: died.append(msg) or (_ for _ in ()).throw(SystemExit)):
    with tempfile.TemporaryDirectory() as tempfile_dir:
        try:
            backends.ensure_cloud_dns_vm(
                _FakeBackendNoIP(), "aws", "ssh-ed25519 AAAAtest test@example", "mydemo.lab",
                "ami-xyz", tempfile_dir)
        except SystemExit:
            pass
check("ensure_cloud_dns_vm() dies clearly when create_vm() reports no IP at all",
      any("no IP" in m for m in died))



# The bind9 package starts named before cloud-init has written the zone, so named being active is not enough on its
# own: add_to_dns()'s later append would find no zone file to append to.
source = (_REPO / "libs" / "backends.py").read_text() if "_REPO" in dir() else Path(
    __file__).resolve().parents[2].joinpath("libs", "backends.py").read_text()
check("the cloud DNS VM is ready only once cloud-init has finished and named is active",
      "/var/lib/cloud/instance/boot-finished && systemctl is-active named" in source)

# ── the cloud DNS VM answers on a public address, so its policy is written, not inherited ─────────────────────────
# The policy is the named.conf ensure_cloud_dns_vm() writes over SSH (DNSService.serve_site_view()), asserted as
# text: these properties are the ones that keep a public port 53 safe.
_ud_text = dns_zone.view_named_conf(backends.cloud_dns_options(["172.31.80.0/20"]),
                                    ["localhost", "localnets", "172.31.80.0/20"])
_boot = backends._cloud_dns_vm_user_data("ssh-rsa AAAA key", "mydemo.lab")
check("it writes a serving policy of its own", "rate-limit" in _ud_text and "options" in _ud_text)
check("the lab's zone is answered to anyone, since a lab node can be on any network",
      "allow-query { any; }" in _ud_text)
check("recursion is only for the networks the lab is on, so an open 53 is not an open resolver",
      "allow-recursion { 172.31.80.0/20;" in _ud_text and "allow-query-cache { 172.31.80.0/20;" in _ud_text)
check("it cannot be used to amplify an attack",
      "rate-limit { responses-per-second 15; window 5; }" in _ud_text)
check("it hands out no zone transfers and takes no updates",
      "allow-transfer { none; }" in _ud_text and "allow-update { none; }" in _ud_text)
check("it does not announce its version", "version none;" in _ud_text)
check("it answers on every address but listens on no IPv6",
      "listen-on port 53 { any; }" in _ud_text and "listen-on-v6 port 53 { none; }" in _ud_text)
# A cloud instance usually has no IPv6, and BIND chasing the root's IPv6 nameservers stalls: confirmed live on
# 2026-10-17, when the lab zone answered while nothing external resolved at all.
check("it forwards rather than walking the root zone",
      "forwarders { 169.254.169.253; 9.9.9.9; 1.1.1.1; }" in _ud_text and "forward first" in _ud_text)
check("the whole file is written, so no directive the distribution ships contradicts it",
      _ud_text.startswith("options {") and "include" not in _ud_text.split("};")[0])
check("clients of the site get the site view, which may recurse",
      'view "site"' in _ud_text and "match-clients { localhost; localnets; 172.31.80.0/20; };" in _ud_text)
check("everyone else gets the external view, which never recurses",
      'view "external"' in _ud_text and "match-clients { any; };" in _ud_text
      and _ud_text.index('view "external"') < _ud_text.index("recursion no;"))
check("a configuration named refuses, or does not start with, is not left in place",
      "named-checkconf" in services._SERVE_SITE_VIEW and "lab-previous" in services._SERVE_SITE_VIEW)
check("the service is started by either of its names, and a failure to start is an error",
      "enable --now named" in _boot and "enable --now bind9" in _boot and "BIND did not start" in _boot)
check("port 53 is opened for it, which is what it exists for",
      'open_ports=["53/udp", "53/tcp"]' in (_REPO / "libs" / "backends.py").read_text())


class _Subnetted:
    def get_subnet_cidr(self, vm_name=""):
        return "172.31.80.0/20"


_nets = backends.dns_recursion_networks(_Subnetted())
check("the networks allowed to recurse are the private ones plus the backend's own subnet",
      "10.0.0.0/8" in _nets and "192.168.0.0/16" in _nets and "172.31.80.0/20" in _nets)
check("no public range may recurse", not any(n.startswith(("0.", "1.", "8.", "18.")) for n in _nets))


class _NoSubnet:
    def get_subnet_cidr(self, vm_name=""):
        raise RuntimeError("no subnet configured")


check("a backend that cannot say what its subnet is still gets the private ranges",
      len(backends.dns_recursion_networks(_NoSubnet())) >= 4)

# ── cloud_dns_vm_name(): the one place the DNS VM's name is formed ──────────
class _Acct(object):
    def __init__(self, account):
        self.account = account


check("cloud_dns_vm_name(): no account gives 'lab-dns-<backend>'",
      backends.cloud_dns_vm_name(object(), "aws") == "lab-dns-aws")
check("cloud_dns_vm_name(): the 'default' account keeps the plain name",
      backends.cloud_dns_vm_name(_Acct("default"), "aws") == "lab-dns-aws")
check("cloud_dns_vm_name(): a named account gets its own DNS VM",
      backends.cloud_dns_vm_name(_Acct("aws-tmm"), "aws") == "lab-dns-aws-aws-tmm")

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all cloud_dns_vm checks passed")
