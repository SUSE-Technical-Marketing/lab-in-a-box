#!/usr/bin/env python3.11
# Part of lab-in-a-box, it will setup a VM
# Author/s: Raul Mahiques
# License: GPLv3
#
# Python equivalent of scripts/setup_vm.sh — calls the python libraries
# (lab_creation, k8s, primary) directly, in-process. No bash is sourced or
# executed by this script.

"""
setup_vm.py — provision a single VM from a lab definition.

Usage:
    setup_vm.py <lab-file> <vm_hostname>
"""

__version__ = "__LABVERSION__"

import ipaddress
import socket
import sys
from pathlib import Path
from typing import NamedTuple

# Installed location (mirrors bash's _lib_path=/usr/local/lib/lab_creation);
# fall back to the repo copy for local development.
for _candidate in ("/usr/local/lib/lab_creation", str(Path(__file__).resolve().parent.parent / "libs")):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import primary  # noqa: E402
import migrations  # noqa: E402
import reconcile  # noqa: E402
from lab_creation import (  # noqa: E402
    die, log, warn,
    validate_lab_definition, load_vm_vars,
    prepare_ignition_combustion, prepare_cloud_init,
    prepare_virt_customize_for_vm, prepare_install_iso,
    add_to_dns, clean_ssh_keys, check_ssh_conn, boot_id, wait_for_reboot,
    run_node_commands, register_suse, use_lab_dns,
)
from targets import is_existing_node  # noqa: E402
import backends  # noqa: E402
import harvester  # noqa: E402
import images  # noqa: E402
import overlay  # noqa: E402
import ssh_keys  # noqa: E402
from destroy_vm import destroy_vm  # noqa: E402


class LabDns(NamedTuple):
    """Where a node's DNS records went, as register_dns() returns it."""
    site_server: str        # the server answering for the node's site, for the overlay's DNS registry
    lab_dns_ip: str         # the address the node itself resolves through (use_lab_dns()); "" to leave it alone
    site: str               # the node's DNS site (DNSService.add_to_dns()); "" for a node outside any cloud
    private_ip: str         # the node's address inside its site; "" when its backend reports none


def register_dns(definition, config, backend, vm_name: str, env: dict, lab_setup_path: str,
                 ensure_cloud_dns: bool = True) -> LabDns:
    """
    Register `vm_name` at env["myip"] in the lab's DNS masters: REMOTE_DNS_SERVERS, and for a cloud node the
    cloud DNS VM of its site (backends.ensure_cloud_dns_vm()), which `ensure_cloud_dns` False leaves out. A cloud
    node is its site's own view at its private address, and at its public one everywhere else.
    """
    # Honours a per-node/common "cloud_account" (its cloudtype), same as get_backend() above —
    # so a multi-account cloud lab still routes through the cloud-DNS-VM path below.
    backend_name = backends.effective_backend_name(definition, config, vm_name)

    remote_dns_servers = env.get("REMOTE_DNS_SERVERS", "").split()
    # Which server serves this site, for the overlay's own DNS registry. A site on libvirt or Harvester is served by
    # this automation node's own BIND, which every lab node already resolves through (mydns).
    site_dns_server = env.get("mydns", "")
    lab_dns_ip = site = private_ip = ""
    # ensure_cloud_dns=False: the caller is building the server that will serve this network's DNS
    # itself, so there is nothing to delegate to. setup_automation_node.py passes it: a cloud
    # automation node runs the lab's own BIND, and a second DNS VM beside it would be one more
    # instance to pay for and the one the network would actually be pointed at.
    if ensure_cloud_dns and backend_name in backends.CLOUD_BACKEND_NAMES:
        site = overlay.site_name_for(backend_name, getattr(backend, "account", ""))
        private_ip = backend.get_private_ip(vm_name) or ""
        # A cloud node generally can't reach automation.mydemo.lab's own BIND (behind the home
        # lab's NAT) — a real multi-node cloud cluster needs a DNS server living inside that same
        # cloud network to resolve its own nodes. See ensure_cloud_dns_vm()'s own docstring.
        dns_vm_ip = backends.ensure_cloud_dns_vm(
            backend, backend_name, Path("/root/.ssh/id_rsa.pub").read_text().strip(),
            env.get("mydomain", ""), env.get("SOURCE_IMAGE", ""), lab_setup_path,
            preferred_image=backends.cloud_dns_image(definition, config, vm_name), site=site,
        )
        remote_dns_servers.append(dns_vm_ip)
        site_dns_server = dns_vm_ip
        # The node asks the DNS VM at its private address: a query to the public one leaves through the internet
        # gateway, arrives from the node's own public address, and is refused recursion (see
        # backends.dns_recursion_networks()). dns_vm_ip stays the address this host reaches it by.
        lab_dns_ip = backend.get_private_ip(backends.cloud_dns_vm_name(backend, backend_name)) or dns_vm_ip

    if env.get("myip"):
        add_to_dns(vm_name, env["myip"], env.get("mydomain", ""), env.get("mynet_reverse", ""),
                   remote_dns_servers=remote_dns_servers or None, site=site, private_ip=private_ip)
    else:
        warn("- No myip known for \"{}\" — backend never reported one — skipping DNS registration".format(vm_name))
    return LabDns(site_dns_server, lab_dns_ip, site, private_ip)


def ensure_cloud_dns_ready(definition, config, defaults, vm_name: str) -> None:
    """
    Make sure the DNS VM a cloud node will resolve through exists, is running and is answering, before anything is
    destroyed for that node's sake.

    This is a precondition, not provisioning: register_dns() ensures the same VM again later, where it also
    configures the site view it serves. It is checked up front because the DNS VM is shared infrastructure outside
    this lab, and a run that cannot have it is a run that cannot provision the node — recreating a working node
    first would leave the lab worse off than not running at all. Dies (backends.ensure_cloud_dns_vm()) when the VM
    cannot be made ready; does nothing for a node that is not on a cloud backend, or whose DNS is served by the
    node itself (a Harvester cluster node).
    """
    backend_name = backends.effective_backend_name(definition, config, vm_name)
    if backend_name not in backends.CLOUD_BACKEND_NAMES or harvester.cluster_of(definition, vm_name):
        return
    lab_setup_path = defaults.get("LAB_SETUP_PATH", "/srv/www/htdocs/lab_creation")
    backend = backends.get_backend(definition, config, vm_name, for_existing=True,
                                    lab_setup_path=lab_setup_path)
    env = {}
    env.update(defaults)
    env.update(config)
    env.update(load_vm_vars(definition, vm_name))
    # site="": existence and health only. The view this server serves is configured by register_dns()'s own call,
    # once the node has an address to put in it.
    backends.ensure_cloud_dns_vm(
        backend, backend_name, Path("/root/.ssh/id_rsa.pub").read_text().strip(),
        env.get("mydomain", ""), env.get("SOURCE_IMAGE", ""), lab_setup_path,
        preferred_image=backends.cloud_dns_image(definition, config, vm_name),
    )


def refresh_kept_node_dns(definition, config, defaults, vm_name: str) -> None:
    """
    Register a node setup_lab.py --keep reuses in the lab's DNS masters, as provision_vm() does a node it creates,
    and point it at the lab's DNS server from inside the guest. Its address is read from its backend, since a cloud
    node's is not in the definition, and stored on the definition for the steps after this one.

    This is also what brings an existing node current when its address moved (libs/reconcile.py), so it reserves
    the node's address first when the lab asks for a fixed one.
    """
    lab_setup_path = defaults.get("LAB_SETUP_PATH", "/srv/www/htdocs/lab_creation")
    backend = backends.get_backend(definition, config, vm_name, for_existing=True,
                                    vm_img_loc=defaults.get("VM_IMG_LOC", "/var/lib/libvirt/images/").rstrip("/"),
                                    iso_loc=defaults.get("ISO_LOC", "/var/lib/libvirt/images/sources"),
                                    lab_setup_path=lab_setup_path)
    env = {}
    env.update(defaults)
    env.update(config)
    env.update(load_vm_vars(definition, vm_name))
    # Before the address is read: on some providers reserving one replaces the address the node is answering on,
    # and this is where an existing node gets the reservation its definition asks for (static_ip).
    reconcile.ensure_node_address(
        backend, backends.effective_backend_name(definition, config, vm_name), vm_name, env)
    myip = backend.get_ip(vm_name) or env.get("myip", "")
    if myip:
        env["myip"] = myip
        definition.setdefault("nodes", {}).setdefault(vm_name, {})["myip"] = myip
    dns = register_dns(definition, config, backend, vm_name, env, lab_setup_path,
                       ensure_cloud_dns=not harvester.cluster_of(definition, vm_name))
    use_lab_dns(myip or vm_name, dns.lab_dns_ip, env.get("mydomain", ""), check_name=vm_name)


def provision_vm(definition, config, defaults, vm_name, ensure_cloud_dns=True):
    """
    Provision one VM. Mirrors setup_vm.sh end to end.

    definition : the loaded lab definition — a primary.LabDefinition (see
                 primary.py), so it already knows its own source path and
                 format. Nothing here needs a separate path argument:
                 validate_lab_definition() reads definition.source_path for
                 its banner, and check_or_generate_mac() reads it too (via
                 primary.save_definition()) if a MAC conflict needs to be
                 persisted — neither re-reads the file itself.
    config     : lab_creation.cfg dict (REMOTE_HOST, VIRT_SRV, KVM_HOSTS, ROOT_SSH_KEY, …).
    defaults   : lab_creation.defaults dict (LAB_SETUP_PATH, VM_IMG_LOC, ISO_LOC, …).
    vm_name    : the node key in definition["nodes"] to provision.

    Returns one message per pre_commands command that failed on the VM (an empty list when all of them succeeded or
    there are none), for the caller's own run report.
    """
    node_cfg = definition.get("nodes", {}).get(vm_name, {}) or {}
    if is_existing_node(node_cfg):
        die("'{}' is marked \"existing\" — it is a pre-provisioned host and must not "
            "be provisioned by setup_vm.py".format(vm_name))

    iso_loc        = defaults.get("ISO_LOC", "/var/lib/libvirt/images/sources")
    lab_setup_path = defaults.get("LAB_SETUP_PATH", "/srv/www/htdocs/lab_creation")
    vm_img_loc     = defaults.get("VM_IMG_LOC", "/var/lib/libvirt/images/").rstrip("/")

    # New VM placement — resolves whichever backend this VM uses (libvirt by
    # default; see backends.get_backend()'s docstring for the selection
    # precedence and each backend's own resolve() for how it finds its
    # target: a KVM host for libvirt, a kubeconfig/cluster for harvester).
    backend = backends.get_backend(definition, config, vm_name, for_existing=False,
                                    vm_img_loc=vm_img_loc, iso_loc=iso_loc, lab_setup_path=lab_setup_path)

    # A node with no myip is given one before it is validated, the same way a node with no mymac is: from the
    # network this definition already describes, deterministically from the node's name (libs/ipalloc.py).
    backend.check_or_generate_ip(vm_name, (definition.get("nodes", {}).get(vm_name) or {}).get("myip", ""),
                                 definition)

    if not validate_lab_definition(definition, config, iso_loc, lab_setup_path,
                                    target_node=vm_name, vm_img_loc=vm_img_loc):
        sys.exit(1)

    # bash: defaults, then cfg, then JSON (load_vm_vars) last — JSON wins on
    # any name collision, since it's sourced/exported last in that pipeline.
    env = {}
    env.update(defaults)
    env.update(config)
    env.update(load_vm_vars(definition, vm_name))

    ign_file = "{}.ign".format(vm_name)
    com_file = vm_name

    mymac, network = backend.check_or_generate_mac(
        vm_name, env.get("mymac", ""), definition,
        bridge=env.get("BRIDGE", "br0"),
        vm_net_model=env.get("VM_NET_MODEL", "virtio"),
    )
    env["mymac"] = mymac

    # A Harvester node boots its AMI with the Harvester configuration as user-data (see libs/harvester.py); the cluster
    # VIP is the create node's, picked from the subnet when harvester_vip is empty.
    harv_clu = harvester.cluster_of(definition, vm_name)
    harv_vip = ""
    # On a KVM hypervisor a Harvester node is installed by its own installer, by netboot or from the ISO
    # (harvester.prepare_libvirt_node()), with a static address and the cluster's VIP from the lab's network.
    harv_on_kvm = bool(harv_clu) and backends.effective_backend_name(definition, config, vm_name) in backends.HYPERVISOR_BACKEND_NAMES
    install_args = {}
    if harv_on_kvm:
        install_args = harvester.prepare_libvirt_node(
            definition, config, defaults, vm_name, mymac, [Path("/root/.ssh/id_rsa.pub").read_text().strip()],
            harvester.password_hash(definition, harv_clu, env.get("ROOT_PWD_HASH", "")), backend.remote_host)
        env["config_method"] = install_args.pop("config_method")
        harv_vip = harvester.cluster_vip(definition, harv_clu)
    elif harv_clu:
        env["config_method"] = "cloud-init"
        harv_first = harvester.create_node(definition, harv_clu)
        harv_vip = harvester.cluster_cfg(definition, harv_clu).get("harvester_vip") or ""
        if vm_name == harv_first:
            harv_vip = harv_vip or backend.free_private_ip()
        else:
            harv_vip = harv_vip or next(iter(backend.secondary_ips(harv_first)), "") or die(
                "Harvester node '{}': create node '{}' has no VIP yet; create it first".format(vm_name, harv_first))

    config_method = env.get("config_method", "") or ""

    # A node that keeps a reusable image of a product (keep_image) is built from that image whenever one is
    # already there, instead of installing the product again. The image's own id replaces SOURCE_IMAGE, and its
    # checksum goes with it: a provider's image has no file to verify, unlike a downloaded qcow2.
    keep_product, keep_version = images.product_of(definition, vm_name)
    if keep_product:
        kept = images.existing(backend, keep_product, keep_version)
        if kept:
            env["SOURCE_IMAGE"] = kept
            env["SOURCE_SHA256"] = ""
            env["SOURCE_SHA256_URL"] = ""

    # On a cloud, a product name becomes that provider's image of the product (libs/image_catalogue.py).
    if backends.effective_backend_name(definition, config, vm_name) in backends.CLOUD_BACKEND_NAMES:
        env["SOURCE_IMAGE"] = backend.resolve_image_name(env.get("SOURCE_IMAGE", ""),
                                                         instance_type=env.get("cloud_instance_type", ""))

    backend.copy_vm_image(env.get("SOURCE_IMAGE", ""), vm_name,
                           env.get("VM_DSK", ""), config_method=config_method,
                           source_sha256=env.get("SOURCE_SHA256", ""))

    if config_method == "":
        prepare_ignition_combustion(
            vm_name, lab_setup_path,
            env.get("ROOT_PWD_HASH", ""), env.get("ROOT_SSH_KEY", ""),
            env.get("mysource", ""), env.get("sourcepath", ""),
            env.get("mydns", ""), env.get("myip", ""), env.get("mymask", ""), env.get("mygw", ""),
            env.get("SUSE_email", ""), env.get("SUSE_regcode", ""), env.get("SUSE_url", ""),
        )
    elif harv_clu and not harv_on_kvm:
        user_data = Path(lab_setup_path) / "cloud-init" / "{}_user-data".format(vm_name)
        user_data.parent.mkdir(parents=True, exist_ok=True)
        user_data.write_text(harvester.user_data(harvester.node_config(
            definition, harv_clu, vm_name, harv_vip, [Path("/root/.ssh/id_rsa.pub").read_text().strip()],
            harvester.password_hash(definition, harv_clu, env.get("ROOT_PWD_HASH", "")))))
    elif config_method == "cloud-init":
        prepare_cloud_init(vm_name, lab_setup_path, env)
    elif config_method == "virt_customize":
        # virt_customize is a libvirt-only config_method — HarvesterBackend's
        # copy_vm_image() (already called above) already died on any
        # non-cloud-init config_method for that backend, so backend.remote_host
        # is only ever reached here for a genuine LibvirtBackend.
        prepare_virt_customize_for_vm(
            backend.remote_host, vm_img_loc, vm_name,
            env.get("myip", ""), env.get("mymask", ""), env.get("mygw", ""),
            env.get("mydns", ""), env.get("mydomain", ""), mymac,
            vm_root_pass=env.get("VM_ROOT_PASS"), root_pwd_hash=env.get("ROOT_PWD_HASH"),
            root_ssh_key_path=env.get("ROOT_SSH_KEY"),
        )
    elif config_method == "install_iso":
        prepare_install_iso(
            vm_name, lab_setup_path, env.get("install_type", ""), env.get("SOURCE_IMAGE", ""),
            mymac, env.get("myip", ""), env.get("mymask", ""), env.get("mygw", ""),
            env.get("mydns", ""), env.get("mydomain", ""),
            env.get("ROOT_PWD_HASH", ""), root_ssh_key=env.get("ROOT_SSH_KEY"),
        )
    # else: "iso-cloud-init" — nothing to prepare (mirrors bash: no prepare_* branch for it)

    backend.push_provisioning_files(vm_name, config_method=config_method, vm_img_loc=vm_img_loc)

    # DNS registration happens after create_vm(). A cloud backend's IP is known only after the provider assigns it, so create_vm()'s
    # return value is used for it. libvirt and Harvester return None, and the static myip from the lab JSON is used.
    open_ports = []
    for entry in list(env.get("open_ports") or []) + (harvester.OPEN_PORTS if harv_clu else []):
        if str(entry) not in open_ports:
            open_ports.append(str(entry))
    created_ip = backend.create_vm(
        vm_name,
        env.get("VM_CPU", ""), env.get("VM_MEM", ""), env.get("VM_DSK", ""),
        network,
        os_variant=env.get("VM_OSVARIANT", "slem5.4"),
        boot=env.get("VM_BOOT", "uefi"),
        config_method=config_method,
        extra_disks=env.get("extra_dsk", "").split() or None,
        extra_filesystems=env.get("extra_fs", "").split() or None,
        vm_dsk_bus=env.get("VM_DSK_BUS", "virtio"),
        ign_file=ign_file, com_file=com_file,
        salt_states=env.get("salt_states", ""),
        install_type=env.get("install_type", ""), iso_image=env.get("SOURCE_IMAGE", ""),
        iso_loc=iso_loc, mydns=env.get("mydns", ""),
        vcluster=env.get("vcluster", ""),
        mymac=mymac,
        vm_machine=env.get("VM_MACHINE", ""),
        # cloud_instance_type: an explicit per-node or common lab-JSON override of a cloud backend's instance type, server type, plan or
        # flavor. The built-in sizing tables are not used when it is set. Other backends ignore it. See the Compute backends table.
        cloud_instance_type=env.get("cloud_instance_type", ""),
        # open_ports: the ports the node opens to anywhere, for example ["443", "4505", "4506"] or "69/udp", with the ports a Harvester
        # node needs added. Each cloud backend opens them in its own terms; libvirt and Harvester ignore the list.
        open_ports=open_ports,
        # nested_virtualization: "true" lets the VM run virtual machines of its own. A Harvester node always gets it.
        nested_virtualization=harvester.NESTED_VIRTUALIZATION if harv_clu else env.get("nested_virtualization") or "",
        # extra_disks: the additional empty disks of the node, created with it and removed with it.
        data_disks=backends.data_disks_of(definition, vm_name),
        # Where installers fetch their answer files from the automation node, and whether its certificate is verified. See
        # libs/provisioning.py.
        provisioning_base_url=env.get("PROVISIONING_BASE_URL", ""),
        provisioning_tls_verify=env.get("PROVISIONING_TLS_VERIFY", ""),
        **install_args
    )
    if created_ip:
        env["myip"] = created_ip
        # Also on the definition, so every later step reaches the node at the address its provider assigned rather
        # than at a name only this lab's own DNS server resolves. setup_lab.py shares this dict with provision_vm().
        definition.setdefault("nodes", {}).setdefault(vm_name, {})["myip"] = created_ip

    # static_ip: before the address is registered anywhere, because on some providers reserving one replaces the
    # address the node is answering on. reconcile.ensure_node_address() is the same call every later run makes, so
    # a node created before the flag was set gets its reservation then instead of only when it is rebuilt.
    stable_ip = reconcile.ensure_node_address(
        backend, backends.effective_backend_name(definition, config, vm_name), vm_name, env)
    if stable_ip:
        env["myip"] = stable_ip
        definition.setdefault("nodes", {}).setdefault(vm_name, {})["myip"] = stable_ip

    if open_ports:
        # Every backend's own firewall/security-group mechanism (VMBackend.open_vm_ports).
        backend.open_vm_ports(vm_name, open_ports)
    if harv_clu and not harv_on_kvm:
        backend.allow_internal_traffic()
        if vm_name == harvester.create_node(definition, harv_clu):
            backend.assign_secondary_ip(vm_name, harv_vip)

    dns = register_dns(definition, config, backend, vm_name, env, lab_setup_path,
                       ensure_cloud_dns=ensure_cloud_dns and not harv_clu)
    site_dns_server, lab_dns_ip = dns.site_server, dns.lab_dns_ip

    clean_ssh_keys(vm_name, env.get("myip", ""))
    if harv_on_kvm:
        # The node is installing itself; the cluster is waited for in setup_lab.py's Kubernetes phase.
        log("\t\tVM \"{}\" created (Harvester cluster \"{}\", VIP {})".format(vm_name, harv_clu, harv_vip))
        return []

    # What to poll for SSH. A cloud node is reached at the address its provider just assigned, not at
    # its name: the name is registered by the line above, and whether it resolves from here depends on
    # this host serving that lab's domain, which a lab in its own cloud domain does not require. Polling
    # the name would make creating such a node impossible from a host that is not its DNS server.
    ssh_target = env.get("myip") or vm_name

    # Wait for it to come online, reboot, then wait again — matches bash
    # exactly. check_ssh_conn() already dies internally on timeout (mirrors
    # fail_with_error inside bash's check_ssh_conn), so — as in bash — the
    # "VM failed to come online" messages there are effectively unreachable;
    # any real timeout aborts from inside check_ssh_conn itself.
    check_ssh_conn(ssh_target)
    # Before the reboot below, so the node comes back from it already resolving through the lab's DNS server, and
    # the reboot shows the configuration lasts.
    use_lab_dns(ssh_target, lab_dns_ip, env.get("mydomain", ""), check_name=vm_name)
    if harv_clu:
        # The Harvester appliance installs itself at first boot; it is not rebooted, and the cluster is waited for in
        # setup_lab.py's Kubernetes phase (k8s.HarvesterDistro).
        log("\t\tVM \"{}\" created (Harvester cluster \"{}\", VIP {})".format(vm_name, harv_clu, harv_vip))
        return []
    # A provider's reboot call returns before the node goes down, and its SSH port keeps answering until it does, so
    # the node's own boot id is what shows the reboot happened; anything sent before that reaches a node shutting down.
    previous_boot = boot_id(ssh_target)
    backend.reboot_vm(vm_name)
    if previous_boot:
        wait_for_reboot(ssh_target, previous_boot)
    check_ssh_conn(ssh_target)

    # A BYOS SUSE image has no package repositories until it is registered, and everything from here on may install
    # packages. Done over SSH once the node is up, so it is the same for every provisioning method and backend.
    # This node's own scc_regcode/scc_email (e.g. a different subscription per node) win over the single
    # lab-wide SUSE_regcode/SUSE_email in lab_creation.cfg when set; register_suse() already pipes the code
    # over stdin, never as a command-line argument or into any persisted provisioning file.
    register_suse(ssh_target, env.get("scc_regcode") or env.get("SUSE_regcode", ""),
                  env.get("scc_email") or env.get("SUSE_email", ""), env.get("SUSE_url", ""))

    # The VM is up and reachable: run its pre_commands before anything else is done to it (setup_lab.py's Kubernetes
    # and add-on phases come after this returns). A failure is reported and does not stop the rest of the lab.
    pre_failures = run_node_commands(definition, vm_name, "pre")

    # Cross-cloud WireGuard overlay (see libs/overlay.py), enabled with common.overlay or OVERLAY_ENABLED. It is site-to-site, not
    # per-node. Only each site's automation VM, or a small gateway VM for a non-hub cloud account, joins the overlay. A node gets a
    # persistent local route to every other site's subnet, through its own site's gateway.
    overlay_enabled = str(env.get("overlay") or env.get("OVERLAY_ENABLED") or "").strip().lower() in (
        "1", "true", "yes")
    if overlay_enabled:
        overlay_cidr = env.get("OVERLAY_CIDR") or overlay.DEFAULT_OVERLAY_CIDR
        wg_port = int(env.get("OVERLAY_WG_PORT") or overlay.DEFAULT_WG_PORT)
        hub_account = env.get("OVERLAY_HUB_ACCOUNT")
        if not hub_account:
            die("overlay is enabled (\"overlay\": true) but OVERLAY_HUB_ACCOUNT is not set in "
                "lab_creation.cfg — the overlay hub needs a designated cloud account to run in")
        hub_backend, hub_backend_name = backends.get_backend_for_account(
            hub_account, config, vm_img_loc=vm_img_loc, iso_loc=iso_loc, lab_setup_path=lab_setup_path)
        root_ssh_key = Path("/root/.ssh/id_rsa.pub").read_text().strip()
        hub_host, _hub_overlay_ip, hub_pubkey = overlay.ensure_overlay_hub(
            hub_backend, hub_backend_name, env.get("SOURCE_IMAGE", ""), lab_setup_path, root_ssh_key,
            wg_port=wg_port, overlay_cidr=overlay_cidr)

        this_backend_name = backends.effective_backend_name(definition, config, vm_name)
        this_account, _eff_cfg, _cloudtype = backends.resolve_cloud_account(definition, config, vm_name)
        this_site = overlay.site_name_for(this_backend_name, this_account)
        hub_site = overlay.site_name_for(hub_backend_name, getattr(hub_backend, "account", ""))

        gateway_lan_ip = None
        if this_site == hub_site:
            # This node's own site IS the hub account's site — the hub is
            # this site's gateway too. Register the hub's own site subnet
            # (so OTHER sites can route to this node) and clear the provider's
            # source/dest filter on the hub instance (best effort; only AWS and
            # GCP have one) so it can actually forward for this node.
            hub_vm_name = overlay.hub_vm_name(hub_backend_name, getattr(hub_backend, "account", ""))
            site_cidr = hub_backend.get_subnet_cidr(hub_vm_name)
            if site_cidr:
                overlay.ensure_overlay_hub_ready(hub_host, wg_port=wg_port, overlay_cidr=overlay_cidr,
                                                  site_name=hub_site, site_cidr=site_cidr)
                hub_backend.disable_source_dest_check(hub_vm_name)
                hub_backend.allow_internal_traffic()
                gateway_lan_ip = hub_backend.get_private_ip(hub_vm_name)
            else:
                warn("- backend '{}' has no known subnet CIDR — '{}' will not be routable "
                     "across the overlay from other sites".format(hub_backend_name, vm_name))
        elif this_backend_name not in backends.CLOUD_BACKEND_NAMES:
            gateway_host = env.get("mysource")
            if not gateway_host:
                die("overlay is enabled but 'mysource' (this site's own automation VM hostname) "
                    "is not set in lab_creation.cfg")
            site_cidr = (str(ipaddress.ip_network("{}/{}".format(env["mygw"], env["mymask"]), strict=False))
                         if env.get("mygw") and env.get("mymask") else None)
            if site_cidr:
                overlay.ensure_overlay_site_gateway(this_site, gateway_host, hub_host, hub_pubkey,
                                                     wg_port, site_cidr, overlay_cidr=overlay_cidr)
                gateway_lan_ip = socket.gethostbyname(gateway_host)
            else:
                warn("- 'mygw'/'mymask' not set — cannot determine this site's own subnet, "
                     "'{}' will not be routable across the overlay from other sites".format(vm_name))
        else:
            # This node, not the gateway: the gateway VM does not exist yet on a first run, and the node is on the
            # same network, so it answers the same question for a backend that reads the range off an instance.
            site_cidr = backend.get_subnet_cidr(vm_name)
            if site_cidr:
                gw_vm_name = overlay.hub_vm_name(this_backend_name, getattr(backend, "account", ""))
                gw_public_ip = overlay.ensure_site_gateway_vm(
                    backend, this_backend_name, env.get("SOURCE_IMAGE", ""), lab_setup_path, root_ssh_key)
                overlay.ensure_overlay_site_gateway(this_site, gw_public_ip, hub_host, hub_pubkey,
                                                     wg_port, site_cidr, overlay_cidr=overlay_cidr)
                backend.disable_source_dest_check(gw_vm_name)
                backend.allow_internal_traffic()
                gateway_lan_ip = backend.get_private_ip(gw_vm_name)
            else:
                warn("- backend '{}' has no known subnet CIDR — '{}' will not be routable "
                     "across the overlay from other sites".format(this_backend_name, vm_name))

        if gateway_lan_ip:
            remote_sites = overlay.list_other_sites(hub_host, exclude_site_name=this_site)
            overlay.ensure_route_via_site_gateway(vm_name, gateway_lan_ip,
                                                   [cidr for _, cidr in remote_sites])
            # The hub keeps the node, so a site that joins later can be routed to it without waiting for its next
            # provisioning run, and a retired site's route can be taken off it again.
            overlay.register_node(hub_host, this_site, vm_name, gateway_lan_ip)
            overlay.refresh_routes(hub_host)

            # A node is reachable across the overlay by its real hostname only where that name resolves, and each
            # site's DNS server is a master of the same zone that records are written into (libs/services.py). So
            # this site's server is registered on the hub, and this node's record is written into every other
            # site's server as well. add_to_dns() skips a line that is already there, so this is a re-run of the
            # same write with a wider list, not a second record.
            if site_dns_server:
                # Both addresses: another site writes this lab's records through the private one over the overlay,
                # and an automation node that is not itself a peer of the hub falls back to the public one. See
                # overlay.register_dns_server().
                overlay.register_dns_server(hub_host, this_site, site_dns_server, env.get("mydomain", ""),
                                            private_ip=lab_dns_ip)
            other_dns = [ip for _site, ip in overlay.list_dns_servers(
                hub_host, exclude_site=this_site, mydomain=env.get("mydomain", ""))]
            if other_dns and env.get("myip"):
                add_to_dns(vm_name, env["myip"], env.get("mydomain", ""), env.get("mynet_reverse", ""),
                           remote_dns_servers=other_dns, site=dns.site, private_ip=dns.private_ip)

    log("\t\tVM \"{}\" created".format(vm_name))
    return pre_failures


def main():
    if primary.wants_help(sys.argv[1:]):
        print(
            "setup_vm.py — provision a single VM from a lab definition.\n\n"
            "Usage: setup_vm.py [--cloud-account <name>] <lab.json> <vm_hostname>\n\n""  --cloud-account <name>  use cloud account <name> for this VM, taking precedence\n""                          over \"cloud_account\" in the lab definition.\n\n"
            "Provisions a single VM: copies the disk image, generates provisioning files\n"
            "(Ignition+Combustion or cloud-init), registers DNS, and calls virt-install.\n\n"
            "Run 'setup_lab.py --input-definition [json|yaml]' for the full lab definition schema."
        )
        sys.exit(0)

    if len(sys.argv) > 1 and sys.argv[1] in ("--input-definition", "--schema"):
        import subprocess
        fmt = sys.argv[2] if len(sys.argv) > 2 else "json"
        sys.exit(subprocess.run(["setup_lab.py", "--input-definition", fmt]).returncode)

    if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-v"):
        print("{} {}".format(Path(sys.argv[0]).name, __version__))
        sys.exit(0)

    # Applied and stripped before the positional arguments are read, so the option reads the same on every
    # command that creates or destroys a cloud node.
    sys.argv[1:] = backends.take_cloud_account_option(sys.argv[1:])

    if len(sys.argv) < 3:
        die("Usage:\n{} <configuration file> <vm_name>".format(sys.argv[0]))

    lab_file = sys.argv[1]
    vm_name = sys.argv[2]

    defaults = primary.load_defaults()
    config = primary.load_config()
    definition = primary.load_definition(lab_file)
    lab_file = migrations.ensure_current(definition, lab_file)
    backends.apply_image_catalogue(definition, config)

    # Destroy-before-recreate: setup_lab.py's own orchestration already does this
    # (destroy_vm() unconditionally before provision_vm(), for every node, unless
    # --keep says it's reusable) — this standalone single-VM entrypoint never did,
    # forcing a manual `destroy_vm.py` call before every retry or it would die with
    # "Disk ... is already in use by other guests"/"Domain already exists" instead
    # of just doing the right thing. Mirrors setup_lab.py's own try/except shape:
    # destroy_vm() is already safe to call unconditionally (backend.delete_vm()
    # itself no-ops if the VM doesn't exist, and warns+returns for an "existing"
    # pre-provisioned node rather than touching it) — the only real difference here
    # is that a genuine destroy failure should abort outright (die()), since unlike
    # setup_lab.py's multi-node loop there is no "next node" to continue on to.
    try:
        destroy_vm(definition, config, defaults, vm_name)
    except SystemExit:
        pass  # "existing" node refusal, or nothing to destroy on a first run
    except RuntimeError as e:
        die("destroy before recreate failed for '{}': {}".format(vm_name, e))

    failures = provision_vm(definition, config, defaults, vm_name)
    # A key that cannot be added is a warning, printed by install_node_keys(), and does not fail the VM.
    if not harvester.cluster_of(definition, vm_name):
        ssh_keys.install_node_keys(definition, vm_name)
    # Provisioning one VM on its own has no later phase, so its post_commands run here. Under setup_lab.py they run
    # after this node's Kubernetes join and its own add-ons instead (phase_post_commands).
    failures += run_node_commands(definition, vm_name, "post")
    if failures:
        die("{} command(s) failed on '{}' — see the messages above".format(len(failures), vm_name))


if __name__ == "__main__":
    main()
