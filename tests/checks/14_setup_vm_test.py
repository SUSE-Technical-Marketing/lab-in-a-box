#!/usr/bin/env python3
# Mocked unit tests for scripts/setup_vm.py — backends.get_backend() is
# monkeypatched to return a fake backend recording every call made on it
# (matching how setup_vm.py now goes through the backend abstraction
# instead of lab_creation's flat wrapper functions directly). Verifies provision_vm()'s call ordering (DNS
# registered before the VM is created, VM created before the connectivity
# wait) and the "existing node" refusal — not real provisioning. Run from
# 14_setup_vm.sh, in its own container — see tests/run_tests.sh.
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "scripts"))

import setup_vm  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


order = []
create_vm_kwargs = {}


def _rec(name, ret=None):
    def _f(*a, **kw):
        order.append(name)
        return ret
    return _f


class _FakeBackend:
    remote_host = "hv1"

    def check_or_generate_mac(self, *a, **kw):
        order.append("check_or_generate_mac")
        return "aa:bb:cc:dd:ee:ff", "network=default,model=virtio"

    def check_or_generate_ip(self, vm_name, myip, definition):
        order.append("check_or_generate_ip")
        return myip

    def copy_vm_image(self, *a, **kw):
        order.append("copy_vm_image")

    def push_provisioning_files(self, *a, **kw):
        order.append("push_provisioning_files")

    def create_vm(self, *a, **kw):
        order.append("create_vm")
        create_vm_kwargs.update(kw)

    def reboot_vm(self, *a, **kw):
        order.append("reboot_vm")


definition = {
    "nodes": {"vm1": {"myip": "192.168.1.50"}},
    "common": {"SOURCE_IMAGE": "img.qcow2", "VM_MEM": "4096", "VM_DSK": "40", "VM_CPU": "2"},
}
config = {"REMOTE_HOST": "hv1", "VIRT_SRV": "qemu+ssh://root@hv1/system?keyfile=.ssh/id_rsa"}
defaults = {"ISO_LOC": "/iso", "LAB_SETUP_PATH": "/lab", "VM_IMG_LOC": "/var/lib/libvirt/images/"}

setup_vm.is_existing_node = lambda node_cfg: False
setup_vm.validate_lab_definition = lambda *a, **kw: True
setup_vm.backends.get_backend = lambda *a, **kw: _FakeBackend()
setup_vm.load_vm_vars = lambda definition, vm_name: {
    "myip": "192.168.1.50", "mymac": "", "mydomain": "mydemo.lab",
    "config_method": "cloud-init", "VM_CPU": "2", "VM_MEM": "4096", "VM_DSK": "40",
    "SOURCE_IMAGE": "img.qcow2", "cloud_instance_type": "m5.2xlarge",
}
setup_vm.prepare_cloud_init = _rec("prepare_cloud_init")
setup_vm.prepare_ignition_combustion = _rec("prepare_ignition_combustion")
setup_vm.prepare_virt_customize_for_vm = _rec("prepare_virt_customize_for_vm")
setup_vm.prepare_install_iso = _rec("prepare_install_iso")
setup_vm.add_to_dns = _rec("add_to_dns")
setup_vm.clean_ssh_keys = _rec("clean_ssh_keys")
setup_vm.check_ssh_conn = _rec("check_ssh_conn")
setup_vm.register_suse = _rec("register_suse")
setup_vm.boot_id = lambda host: order.append("boot_id") or "boot-1"
reboot_waits = []
setup_vm.wait_for_reboot = lambda host, old: order.append("wait_for_reboot") or reboot_waits.append((host, old)) or True
lab_dns_calls = []
setup_vm.use_lab_dns = lambda host, ip, domain, check_name="": order.append("use_lab_dns") or lab_dns_calls.append(
    (host, ip, domain, check_name))

setup_vm.provision_vm(definition, config, defaults, "vm1")

check("provision_vm: MAC resolved before the image is copied",
      order.index("check_or_generate_mac") < order.index("copy_vm_image"))
check("provision_vm: the boot id is read before the reboot and waited to change after it, since the SSH port of a "
      "node going down still answers",
      order.index("boot_id") < order.index("reboot_vm") < order.index("wait_for_reboot")
      and reboot_waits[-1] == ("192.168.1.50", "boot-1"))
check("provision_vm: SSH is polled only once the node is in its new boot",
      order.index("wait_for_reboot") < len(order) - 1 - order[::-1].index("check_ssh_conn"))
check("provision_vm: config_method='cloud-init' dispatches to prepare_cloud_init only",
      "prepare_cloud_init" in order
      and "prepare_ignition_combustion" not in order
      and "prepare_virt_customize_for_vm" not in order
      and "prepare_install_iso" not in order)
check("provision_vm: DNS is registered AFTER the VM is created "
      "(a cloud backend's real IP is only known once create_vm() returns)",
      order.index("create_vm") < order.index("add_to_dns"))
check("provision_vm: the VM is created before the first connectivity wait",
      order.index("create_vm") < order.index("check_ssh_conn"))
check("provision_vm: pointed at the lab DNS right after the first connectivity check, then rebooted and waited on "
      "again, so the reboot shows the DNS configuration lasts",
      order.count("check_ssh_conn") == 2
      and order.index("use_lab_dns") == order.index("check_ssh_conn") + 1
      and order.index("boot_id") == order.index("use_lab_dns") + 1
      and order.index("reboot_vm") == order.index("boot_id") + 1)
check("provision_vm: a libvirt node has no cloud DNS VM to be pointed at", lab_dns_calls[-1][1] == "")
check("provision_vm: a SUSE node is registered once it is reachable after its reboot, before anything installs "
      "packages on it",
      order.count("register_suse") == 1
      and order.index("register_suse") > len(order) - 1 - order[::-1].index("check_ssh_conn"))
check("provision_vm: stale SSH host keys cleaned before the connectivity wait",
      order.index("clean_ssh_keys") < order.index("check_ssh_conn"))
check("provision_vm: cloud_instance_type is threaded from env through to backend.create_vm() "
      "(see README's Compute backends table)",
      create_vm_kwargs.get("cloud_instance_type") == "m5.2xlarge")


# ── provision_vm: a node's own scc_regcode/scc_email win over the lab-wide SUSE_regcode/SUSE_email ──
# (e.g. a different subscription per node) — same SSH-based register_suse() either way, never cloud-init:
# a credential belongs in a one-time, non-persisted SSH exchange, not baked into a boot-time file the
# instance (or its cloud metadata service) keeps around.
register_suse_calls = []
setup_vm.register_suse = lambda *a, **kw: order.append("register_suse") or register_suse_calls.append(a)
setup_vm.load_vm_vars = lambda definition, vm_name: {
    "myip": "192.168.1.50", "mymac": "", "mydomain": "mydemo.lab",
    "config_method": "cloud-init", "VM_CPU": "2", "VM_MEM": "4096", "VM_DSK": "40",
    "SOURCE_IMAGE": "img.qcow2", "cloud_instance_type": "m5.2xlarge",
    "SUSE_regcode": "LAB-WIDE-CODE", "SUSE_email": "lab@x.lab",
    "scc_regcode": "NODE-OWN-CODE", "scc_email": "node@x.lab",
}
setup_vm.provision_vm(definition, config, defaults, "vm1")
check("provision_vm: a node's own scc_regcode wins over the lab-wide SUSE_regcode",
      register_suse_calls[-1][1] == "NODE-OWN-CODE")
check("provision_vm: a node's own scc_email wins over the lab-wide SUSE_email",
      register_suse_calls[-1][2] == "node@x.lab")

register_suse_calls.clear()
setup_vm.load_vm_vars = lambda definition, vm_name: {
    "myip": "192.168.1.50", "mymac": "", "mydomain": "mydemo.lab",
    "config_method": "cloud-init", "VM_CPU": "2", "VM_MEM": "4096", "VM_DSK": "40",
    "SOURCE_IMAGE": "img.qcow2", "cloud_instance_type": "m5.2xlarge",
    "SUSE_regcode": "LAB-WIDE-CODE", "SUSE_email": "lab@x.lab",
}
setup_vm.provision_vm(definition, config, defaults, "vm1")
check("provision_vm: falls back to the lab-wide SUSE_regcode when the node sets none of its own",
      register_suse_calls[-1][1] == "LAB-WIDE-CODE" and register_suse_calls[-1][2] == "lab@x.lab")


# ── An "existing" node must never be provisioned ────────────────────────────
setup_vm.is_existing_node = lambda node_cfg: True
died = False
try:
    setup_vm.provision_vm(definition, config, defaults, "vm1")
except SystemExit:
    died = True
check("provision_vm: refuses to provision a node marked 'existing'", died)


# ── config_method dispatch: empty string -> ignition+combustion ─────────────
setup_vm.is_existing_node = lambda node_cfg: False
order.clear()
setup_vm.load_vm_vars = lambda definition, vm_name: {
    "myip": "192.168.1.50", "mymac": "", "mydomain": "mydemo.lab",
    "config_method": "", "VM_CPU": "2", "VM_MEM": "4096", "VM_DSK": "40",
    "SOURCE_IMAGE": "img.qcow2",
}
setup_vm.provision_vm(definition, config, defaults, "vm1")
check("provision_vm: config_method='' dispatches to prepare_ignition_combustion",
      "prepare_ignition_combustion" in order and "prepare_cloud_init" not in order)



# ── provision_vm(): the overlay lets a node reach its site gateway ──────────
# Both cloud branches (node in the hub's own account, node in another account with a site gateway) open traffic between
# the account's own VMs, so the node can reach the gateway that forwards for it.
from unittest import mock  # noqa: E402


class _FakeCloudBackend(_FakeBackend):
    def __init__(self, account):
        self.account = account

    def get_subnet_cidr(self, vm_name=""):
        return "172.31.16.0/20"

    def resolve_image_name(self, name, instance_type=""):
        return name

    def get_private_ip(self, vm_name):
        return "172.31.0.53" if isinstance(vm_name, str) and vm_name.startswith("lab-dns-") else "172.31.22.45"

    def disable_source_dest_check(self, vm_name):
        order.append("disable_source_dest_check:" + self.account)

    def allow_internal_traffic(self):
        order.append("allow_internal_traffic:" + self.account)



for node_account, branch in (("hub", "hub's own site"), ("other", "site gateway")):
    order.clear()
    hub_backend, node_backend = _FakeCloudBackend("hub"), _FakeCloudBackend(node_account)
    setup_vm.load_vm_vars = lambda definition, vm_name: {
        "myip": "", "mymac": "", "mydomain": "mydemo.lab", "config_method": "cloud-init", "VM_CPU": "2",
        "VM_MEM": "4096", "VM_DSK": "40", "SOURCE_IMAGE": "ami-1", "overlay": "true", "OVERLAY_HUB_ACCOUNT": "hub"}
    with mock.patch.object(setup_vm.backends, "get_backend", return_value=node_backend), \
            mock.patch.object(setup_vm.backends, "effective_backend_name", return_value="aws"), \
            mock.patch.object(setup_vm.backends, "resolve_cloud_account", return_value=(node_account, {}, "aws")), \
            mock.patch.object(setup_vm.backends, "get_backend_for_account", return_value=(hub_backend, "aws")), \
            mock.patch.object(setup_vm.backends, "ensure_cloud_dns_vm", return_value="10.0.0.53"), \
            mock.patch.object(setup_vm, "overlay") as ov, \
            mock.patch("pathlib.Path.read_text", return_value="ssh-rsa KEY"):
        ov.ensure_overlay_hub.return_value = ("18.0.0.1", "10.99.0.1", "HUBPUB")
        ov.site_name_for.side_effect = lambda backend_name, account: "aws-" + account
        ov.list_other_sites.return_value = [("home", "192.168.88.0/24")]
        setup_vm.provision_vm(definition, config, defaults, "vm1")
    check("provision_vm ({}): the node is pointed at the lab's own DNS VM by its private address, since a query "
          "to the public one arrives from outside and is refused recursion".format(branch),
          lab_dns_calls[-1][1:3] == ("172.31.0.53", "mydemo.lab"))
    check("provision_vm overlay ({}): traffic between the account's own VMs is allowed".format(branch),
          "allow_internal_traffic:" + node_account in order)
    check("provision_vm overlay ({}): the node is routed through its site gateway".format(branch),
          ov.ensure_route_via_site_gateway.call_args[0] == ("vm1", "172.31.22.45", ["192.168.88.0/24"]))
    check("provision_vm overlay ({}): a site gateway VM is created only outside the hub's account".format(branch),
          ov.ensure_site_gateway_vm.called == (node_account != "hub"))

# ── register_dns(): a cloud node is in its own site's view at its private address ───────────────────────────
dns_calls = []
setup_vm.add_to_dns = lambda *a, **kw: dns_calls.append((a, kw))
cloud_backend = _FakeCloudBackend("acct1")
cloud_env = {"myip": "18.0.0.9", "mydomain": "mydemo.lab", "SOURCE_IMAGE": "ami-1"}
with mock.patch.object(setup_vm.backends, "effective_backend_name", return_value="aws"), \
        mock.patch.object(setup_vm.backends, "ensure_cloud_dns_vm", return_value="18.0.0.53") as ensured, \
        mock.patch("pathlib.Path.read_text", return_value="ssh-rsa KEY"):
    dns = setup_vm.register_dns(definition, config, cloud_backend, "vm1", cloud_env, "/lab")
check("register_dns: the cloud DNS VM is configured for the node's site",
      ensured.call_args[1].get("site") == "aws-acct1")
check("register_dns: a cloud node is written at its public address, and at its private one in its site's view",
      dns_calls[-1][0][:2] == ("vm1", "18.0.0.9")
      and dns_calls[-1][1].get("site") == "aws-acct1" and dns_calls[-1][1].get("private_ip") == "172.31.22.45")
check("register_dns: the DNS VM is written to as a master, and the node resolves through its private address",
      "18.0.0.53" in dns_calls[-1][1]["remote_dns_servers"] and dns.lab_dns_ip == "172.31.0.53")

dns_calls.clear()
with mock.patch.object(setup_vm.backends, "effective_backend_name", return_value="libvirt"):
    dns = setup_vm.register_dns(definition, config, _FakeBackend(), "vm1", {"myip": "192.168.1.50"}, "/lab")
check("register_dns: a node outside any cloud has no site and is not repointed",
      dns_calls[-1][1].get("site") == "" and dns.lab_dns_ip == "")

# ── refresh_kept_node_dns(): a node --keep reuses is registered from the address its backend reports ──────────
class _KeptBackend(_FakeCloudBackend):
    def get_ip(self, vm_name):
        return "18.0.0.77"


kept_definition = {"nodes": {"vm1": {}}}
lab_dns_calls.clear()
with mock.patch.object(setup_vm.backends, "get_backend", return_value=_KeptBackend("acct1")), \
        mock.patch.object(setup_vm.backends, "effective_backend_name", return_value="aws"), \
        mock.patch.object(setup_vm.backends, "ensure_cloud_dns_vm", return_value="18.0.0.53"), \
        mock.patch.object(setup_vm.harvester, "cluster_of", return_value=""), \
        mock.patch("pathlib.Path.read_text", return_value="ssh-rsa KEY"):
    setup_vm.load_vm_vars = lambda definition, vm_name: {"myip": "", "mydomain": "mydemo.lab"}
    setup_vm.refresh_kept_node_dns(kept_definition, config, defaults, "vm1")
check("refresh_kept_node_dns: the kept node is registered at the address its backend reports",
      dns_calls[-1][0][:2] == ("vm1", "18.0.0.77") and dns_calls[-1][1].get("private_ip") == "172.31.22.45")
check("refresh_kept_node_dns: the address is kept on the definition for the add-ons",
      kept_definition["nodes"]["vm1"]["myip"] == "18.0.0.77")
check("refresh_kept_node_dns: the kept node is pointed at its site's DNS VM from inside the guest",
      lab_dns_calls[-1][:3] == ("18.0.0.77", "172.31.0.53", "mydemo.lab"))

# ── main(): --version / --help exit cleanly ─────────────────────────────────
import io
from contextlib import redirect_stdout

old_argv = sys.argv
sys.argv = ["setup_vm.py", "--version"]
buf = io.StringIO()
code = None
try:
    with redirect_stdout(buf):
        setup_vm.main()
except SystemExit as e:
    code = e.code
finally:
    sys.argv = old_argv
check("main --version: exits 0 and prints the version", code == 0 and "setup_vm.py" in buf.getvalue())

sys.argv = ["setup_vm.py", "--help"]
buf = io.StringIO()
code = None
try:
    with redirect_stdout(buf):
        setup_vm.main()
except SystemExit as e:
    code = e.code
finally:
    sys.argv = old_argv
check("main --help: exits 0 and prints usage", code == 0 and "Usage" in buf.getvalue())


# ── main(): destroy-before-recreate ──────────────────────────────────────────
# setup_vm.py's standalone entrypoint does not do this. setup_lab.py's orchestration always calls destroy_vm() before
# provision_vm() for every node (unless --keep says it's reusable), but a
# direct `setup_vm.py <lab-file> <vm>` retry after a failed attempt died with
# "Disk ... is already in use by other guests" instead of just recreating,
# forcing a manual destroy_vm.py call first every time. Mirrors setup_lab.py's
# own try/except shape (destroy_vm() is already safe to call unconditionally),
# except a genuine destroy failure aborts outright here — there's no "next
# node" to continue on to the way setup_lab.py's multi-node loop has.
setup_vm.primary.load_defaults = lambda: defaults
setup_vm.primary.load_config = lambda: config
setup_vm.primary.load_definition = lambda lab_file: definition
# provision_vm() returns the pre_commands failures of the VM it provisioned; main() adds its post_commands to them.
setup_vm.provision_vm = _rec("provision_vm", ret=[])

order.clear()
setup_vm.destroy_vm = _rec("destroy_vm")
sys.argv = ["setup_vm.py", "lab.json", "vm1"]
try:
    setup_vm.main()
finally:
    sys.argv = old_argv
check("main(): destroy_vm() is called before provision_vm()",
      order == ["destroy_vm", "provision_vm"])


def _destroy_vm_system_exit(*a, **kw):
    order.append("destroy_vm")
    raise SystemExit(1)


order.clear()
setup_vm.destroy_vm = _destroy_vm_system_exit
sys.argv = ["setup_vm.py", "lab.json", "vm1"]
try:
    setup_vm.main()
finally:
    sys.argv = old_argv
check("main(): a SystemExit from destroy_vm() (nothing to destroy, or an "
      "'existing' node refusal) does not stop provision_vm() from running",
      order == ["destroy_vm", "provision_vm"])


def _destroy_vm_runtime_error(*a, **kw):
    order.append("destroy_vm")
    raise RuntimeError("simulated destroy failure")


order.clear()
setup_vm.destroy_vm = _destroy_vm_runtime_error
sys.argv = ["setup_vm.py", "lab.json", "vm1"]
died = False
try:
    setup_vm.main()
except SystemExit:
    died = True
finally:
    sys.argv = old_argv
check("main(): a genuine RuntimeError from destroy_vm() aborts (die()) "
      "instead of proceeding to provision_vm()",
      died and order == ["destroy_vm"])


if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all setup_vm checks passed")
