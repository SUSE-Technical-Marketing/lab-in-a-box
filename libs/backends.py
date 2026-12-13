#!/usr/bin/env python3
# Part of lab-in-a-box — VM/hypervisor backend abstraction.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backends.py — hypervisor/VM-backend abstraction.

VMBackend is the interface a compute backend implements to create, destroy and manage the VMs a
lab definition describes. LibvirtBackend is the default and holds the libvirt/KVM logic. The flat
functions in lab_creation.py (create_vm, delete_vm, copy_vm_image, vm_is_reusable, reboot_vm,
copy_to_hypervisor, _host_resources) are thin wrappers that build a LibvirtBackend and delegate to
it, so existing callers keep working.

get_backend() is the factory callers use. It resolves the KVM host (resolve_kvm_host and
locate_kvm_host) and returns a ready VMBackend, so callers never handle host selection or
connection URIs. setup_vm.py and destroy_vm.py call resolve_kvm_host and locate_kvm_host directly.
"""


import contextlib
import json
import os
import re
import threading
import time
from pathlib import Path

import image_catalogue
import locations
import dns_zone
import primary
import services
from lab_creation import _RED, _RESET, log, die, warn
import lab_creation as _lc
from backend_base import (
    _read_conflict_confirmation, _parse_sku_table, _poll_for_ip, _cloud_no_mac, _mac_lock, POWER_POLL_SECONDS,
    POWER_WAIT_SECONDS, RUNNING_STATES, POWERED_OFF_STATES, state_matches, wait_for_power_state, _ip_lock,
    _shared_resource_locks, _shared_resource_locks_guard, shared_resource_lock, guest_primary_address,
    guest_private_ip, guest_subnet_cidr, _reachable_for_keep, _cloud_reachable_for_keep, _answers_ssh_for_keep,
    _cloud_no_ip, _check_or_generate_ip, _check_or_generate_mac, _parse_k8s_cpu, _parse_k8s_memory, parse_open_ports,
    _gce_name, VMBackend, marketplace_optin_message, data_disk_name,
)
from backend_libvirt import LibvirtBackend
from backend_harvester import HarvesterBackend
from backend_hetzner import HetznerBackend
from backend_aws import AWSBackend
from backend_gcp import GCPBackend
from backend_alibaba import AlibabaBackend
from backend_scaleway import ScalewayBackend
from backend_upcloud import UpCloudBackend
from backend_ovhcloud import OVHcloudBackend
from backend_exoscale import ExoscaleBackend


# What get_backend() sets on a backend from the node it is made for.
NODE_SETTINGS = ("arch", "gpus", "gpu_model", "disk_type", "disk_iops")


@contextlib.contextmanager
def as_shared_vm(backend):
    """
    Within the block, `backend` creates or prices a VM its account shares with every lab (the cloud DNS VM, an
    overlay gateway) instead of the node it was made for: that node's NODE_SETTINGS are put aside, so the shared VM
    has its backend's defaults, and are back when the block ends. A setting `backend` does not carry is left alone.
    """
    kept = {name: getattr(backend, name) for name in NODE_SETTINGS if hasattr(backend, name)}
    for name in kept:
        setattr(backend, name, getattr(VMBackend, name))
    try:
        yield backend
    finally:
        for name, value in kept.items():
            setattr(backend, name, value)


def static_ip_requested(env) -> bool:
    """
    True when the lab definition asks this node to keep its public address across restarts: static_ip "true" in
    `common` or on the node itself. `env` is a merged variable mapping (lab_creation.load_vm_vars()), which has
    already resolved the per-node value over the common one, so this is the single place the flag is interpreted.
    """
    return str((env or {}).get("static_ip", "")).lower() == "true"


BACKENDS = {backend_class.NAME: backend_class for backend_class in (
    LibvirtBackend, HarvesterBackend, HetznerBackend, AWSBackend, GCPBackend, AlibabaBackend, ScalewayBackend,
    UpCloudBackend, OVHcloudBackend, ExoscaleBackend)}


# The backends that declare themselves cloud providers (VMBackend.CLOUD), and those whose VMs run on hypervisors this
# tool reaches itself (VMBackend.HYPERVISOR).
CLOUD_BACKEND_NAMES = frozenset(name for name, backend_class in BACKENDS.items() if backend_class.CLOUD)
HYPERVISOR_BACKEND_NAMES = frozenset(name for name, backend_class in BACKENDS.items() if backend_class.HYPERVISOR)


def catalogue_name(backend_name: str) -> str:
    """The name the image catalogue and the locations file have for backend `backend_name`."""
    backend_class = BACKENDS.get(backend_name)
    return (backend_class.CATALOGUE_NAME or backend_class.NAME) if backend_class else backend_name


# The options block of the cloud DNS VM's named.conf (cloud_dns_options()). The lab's own networks are substituted
# into the two recursion lines; everything else gets the zone and nothing more.
_OPTIONS_TEMPLATE = (
    "\tlisten-on port 53 { any; };",
    "\tlisten-on-v6 port 53 { none; };",
    "\tallow-query { any; };",
    "\tallow-query-cache { __NETWORKS__localhost; localnets; };",
    "\tallow-recursion { __NETWORKS__localhost; localnets; };",
    "\tallow-transfer { none; };",
    "\tallow-update { none; };",
    "\tversion none;",
    "\tminimal-responses yes;",
    # Forward rather than walk the root zone. A cloud instance usually has no IPv6, and BIND chasing the IPv6
    # addresses of the root's nameservers logs "network unreachable" and stalls (confirmed live on 2026-10-17: the
    # lab zone answered but nothing external resolved). The cloud's own resolver comes first, then two public ones,
    # and "forward first" still lets it recurse itself if all three are unreachable.
    "\tforwarders { 169.254.169.253; 9.9.9.9; 1.1.1.1; };",
    "\tforward first;",
    "\trate-limit { responses-per-second 15; window 5; };",
)


def cloud_dns_options(lab_networks=()) -> list:
    """The options statements of the cloud DNS VM's named.conf, recursing for `lab_networks` (CIDR strings) only."""
    return [line.replace("__NETWORKS__", "".join("{}; ".format(c) for c in lab_networks or [])).strip()
            for line in _OPTIONS_TEMPLATE]


def _cloud_dns_vm_user_data(root_ssh_key: str, mydomain: str, provider_resolver: str = "") -> str:
    """
    Minimal cloud-init for the cloud DNS VM created by ensure_cloud_dns_vm(): it installs BIND and starts it. It
    does NOT configure what named serves: ensure_cloud_dns_vm() writes the whole named.conf over SSH once the VM is
    up (DNSService.serve_site_view() in libs/services.py), on a VM it creates and on one it reuses alike. Nor does it
    create the zone: the VM is one of the lab's DNS masters, so DNSService.ensure_zone() creates the zone over SSH,
    the same way it does for every other master — setup_vm.py adds this VM's address to remote_dns_servers, and
    add_to_dns() reaches it from there.

    The DNS VM boots from the lab's own image, so runcmd detects the OS family from /etc/os-release for the things
    that must happen at first boot:
      - Debian/Ubuntu: package bind9, user bind.
      - SUSE: package bind, user named.
      - Fedora family (RHEL, Amazon Linux): package bind, user named.
    ZONE_DIR comes from libs/dns_zone.py, the same table ensure_zone() uses, so both agree on where that family's
    named reads a zone: /etc/bind on Debian and Ubuntu, whose AppArmor profile denies anything else, and
    /var/lib/named elsewhere. Using each distribution's own permitted directory is what removes the need to
    rewrite its AppArmor profile or relabel for SELinux at all.

    `provider_resolver`, the backend's provider_resolver(), is written to /etc/resolv.conf before the package
    install when the backend has one. Without it the VM resolves through whatever the network hands out, which on a
    network a previous DNS VM was registered in is that dead VM: the install then cannot reach the package mirror,
    BIND is never installed, and no replacement DNS VM can come up for as long as the network points at the dead
    one. Empty leaves the guest's resolver untouched.

    runcmd entries run as one shell script, so the variables set by the first entry apply to the later ones.
    """

    def yq(s):
        """YAML single-quoted scalar: wrap in '...', doubling any literal ' per YAML's own
        escaping rule (YAML single-quoted strings don't support backslash escapes at all)."""
        return "'" + s.replace("'", "''") + "'"

    # Each entry is one shell command, run through runcmd after cloud-init's own modules.
    commands = []
    if provider_resolver:
        # Before the install, and only for it: named replaces this file's role entirely once it is serving.
        commands.append('printf "nameserver %s\\n" {} > /etc/resolv.conf'.format(provider_resolver))
    commands += [
        '. /etc/os-release; case " $ID $ID_LIKE " in'
        ' *" debian "*|*" ubuntu "*) BIND_INSTALL="apt-get update -q && apt-get install -y bind9"; BIND_USER=bind;'
        ' ZONE_DIR={deb};;'
        ' *" suse "*|*" sles "*|*" opensuse "*) BIND_INSTALL="zypper --non-interactive install bind"; BIND_USER=named;'
        ' ZONE_DIR={other};;'
        ' *) BIND_INSTALL="dnf install -y bind"; BIND_USER=named; ZONE_DIR={other};;'
        ' esac'.format(deb=dns_zone.ZONE_DIR_DEBIAN, other=dns_zone.ZONE_DIR_DEFAULT),
        'sh -c "$BIND_INSTALL"',
        "mkdir -p \"$ZONE_DIR\"",
        'chown -R "$BIND_USER:$BIND_USER" "$ZONE_DIR"',
        'chmod 0755 "$ZONE_DIR"',
        "systemctl enable --now named 2>/dev/null || systemctl enable --now bind9",
        'systemctl is-active named >/dev/null 2>&1 || systemctl is-active bind9 >/dev/null 2>&1'
        ' || { echo "BIND did not start" >&2; exit 1; }',
    ]
    runcmd_block = "\n".join("  - {}".format(yq(cmd)) for cmd in commands)

    # A top-level ssh_authorized_keys grants the key only to the distro default user, and the image's login wrapper
    # keeps root SSH blocked. Every SSH call this project makes assumes root, so root is declared explicitly under
    # users:, the same convention as template_user-data.
    return (
        "#cloud-config\n"
        "users:\n"
        "  - default\n"
        "  - name: root\n"
        "    lock_passwd: false\n"
        "    ssh_authorized_keys:\n"
        "      - {key}\n"
        "runcmd:\n"
        "{runcmd_block}\n"
    ).format(key=root_ssh_key.strip(), runcmd_block=runcmd_block)


def cloud_dns_image(definition, config, vm_name):
    """
    The image for the cloud DNS VM of `vm_name`'s backend: CLOUD_DNS_IMAGE from its cloud account (or
    lab_creation.cfg), "" when unset; ensure_cloud_dns_vm() then uses the backend's opensuse_image(), then the lab's
    own image. The DNS VM's cloud-init (_cloud_dns_vm_user_data()) supports Debian/Ubuntu, SUSE and Fedora-family
    images.
    """
    _account, eff_config, _cloudtype = resolve_cloud_account(definition, config, vm_name)
    return str(eff_config.get("CLOUD_DNS_IMAGE") or "")


def dns_recursion_networks(backend):
    """
    The networks the cloud DNS VM may recurse for, as CIDR strings.

    A lab node resolves through this server, and a node can be in any cloud's private subnet or in the home lab, so
    the private ranges are what may recurse: every lab network is one of them, and no address on the public internet
    is, which is what keeps an open port 53 from being an open resolver. The backend's own subnet is named too when
    it knows it, and the overlay's range for a lab that uses it.
    """
    networks = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"]
    try:
        own = backend.get_subnet_cidr()
    except Exception:                                            # noqa: BLE001 - best effort, it only narrows nothing
        own = None
    if own and own not in networks:
        networks.append(own)
    return networks


def ensure_infra_address(backend, vm_name: str, role: str) -> str:
    """
    Reserve the public address of a shared infrastructure VM — the cloud DNS VM (ensure_cloud_dns_vm()), the overlay
    hub or a site gateway (overlay.ensure_overlay_hub(), overlay.ensure_site_gateway_vm()) — and return it, or ""
    on a backend that reserves nothing (VMBackend.ensure_stable_address()).

    These VMs belong to no single lab, so the lab definition's own static_ip flag cannot speak for them, and they
    are reserved unconditionally: every lab on that backend resolves through that DNS VM and routes through that
    hub, so an address that moves breaks all of them at once, where a lab node's moving address breaks one lab.

    `role` names the VM in the message when nothing is reserved, so an operator reading the log knows the address
    was left as the provider assigned it rather than silently failed.
    """
    address = backend.ensure_stable_address(vm_name)
    if not address:
        log("- {} \"{}{}{}\" keeps the address its provider assigns: this backend reserves none".format(
            role, _RED, vm_name, _RESET))
    return address


def cloud_dns_vm_name(backend, backend_name: str) -> str:
    """
    The name of the cloud DNS VM `backend` uses: "lab-dns-<backend_name>" for the unnamed or "default" cloud account,
    "lab-dns-<backend_name>-<account>" for a named one, since each account is its own cloud network.
    """
    acct = getattr(backend, "account", "") or ""
    if acct in ("", "default"):
        return "lab-dns-{}".format(backend_name)
    return "lab-dns-{}-{}".format(backend_name, acct)


def ensure_cloud_dns_vm(backend, backend_name, root_ssh_key, mydomain, iso_image, lab_setup_path, preferred_image="",
                        site=""):
    """
    Ensure the cloud DNS VM exists and return its address, serialised against the other threads of a --parallel run.

    The work is _ensure_cloud_dns_vm(); this wrapper holds the backend's "dns" shared-resource lock across it, so
    the VM is looked up and created once however many nodes are being created at the same time, and puts aside what
    the node `backend` was made for asks (as_shared_vm()), so the VM is the same whichever node needs it first.
    """
    with shared_resource_lock(backend, "dns"), as_shared_vm(backend):
        return _ensure_cloud_dns_vm(backend, backend_name, root_ssh_key, mydomain, iso_image, lab_setup_path,
                                    preferred_image=preferred_image, site=site)


def start_if_stopped(backend, backend_name: str, vm_name: str, label: str) -> bool:
    """
    Start `vm_name` when the provider says it exists but is powered off, and return whether it was started.

    For the VMs shared by every node of one backend and account, which a lab reuses instead of creating: the cloud
    DNS VM (_ensure_cloud_dns_vm()) and the overlay hub and site gateway (overlay.ensure_overlay_hub(),
    overlay.ensure_site_gateway_vm()). A stopped one is the normal state after scripts/vm_power.py powered a lab
    down, not a broken one, so it is started again rather than reported as unusable.

    `label` names the VM's role in the messages, lower case and fit for the middle of a sentence ("cloud DNS VM").

    False means there was nothing to start: the VM is already up, the provider reports no state, or the backend
    cannot start a VM, in which case the caller's own health probe decides whether it is usable. Dies when a start
    was attempted and the VM did not reach a running state within POWER_WAIT_SECONDS.

    A provider that releases a public address on stop hands back a different one on start, so the caller re-reads
    the address after this returns rather than keeping one read before it.
    """
    try:
        state = backend.vm_state(vm_name)
    except NotImplementedError:
        return False
    if not state_matches(state, POWERED_OFF_STATES):
        return False
    log("- The {} \"{}{}{}\" on backend \"{}\" is {} — starting it".format(
        label, _RED, vm_name, _RESET, backend_name, state))
    try:
        backend.start_vm(vm_name)
    except NotImplementedError:
        log("- Backend \"{}\" cannot start a VM on its own: '{}' has to be started with the provider's own "
            "tooling".format(backend_name, vm_name))
        return False
    state = wait_for_power_state(backend, vm_name, RUNNING_STATES, timeout=POWER_WAIT_SECONDS)
    if not state_matches(state, RUNNING_STATES):
        die("{} '{}' on backend '{}' did not start within {}s (state: {}) — every node of this lab depends on it. "
            "Check it with the provider, or power the lab up again with "
            "vm_power.py <lab-file> start.".format(label, vm_name, backend_name, POWER_WAIT_SECONDS, state))
    return True


def _register_dns_vm_record(backend, dns_vm_name: str, ip: str, mydomain: str, site: str) -> None:
    """
    Give the cloud DNS VM its own A record in the zone it serves: its public address in the external view and its
    private one in its own site's view, so a client inside that site reaches it over the private network.

    It is otherwise the one host of a cloud lab that nothing can reach by name, which leaves every message naming
    it, and anyone trying to reach it by hand, with an address to look up through the provider's own tooling. No
    PTR record: it is not on the lab's reverse network.
    """
    if not mydomain:
        return
    services.DNSService().add_to_dns(
        "{}.{}".format(dns_vm_name, mydomain), ip, mydomain, "", remote_dns_servers=[ip], site=site,
        private_ip=backend.get_private_ip(dns_vm_name) or "")


def _ensure_cloud_dns_vm(backend, backend_name, root_ssh_key, mydomain, iso_image, lab_setup_path,
                         preferred_image="", site=""):
    """
    Idempotently ensures a small, cheap DNS-serving VM exists for this cloud backend, and returns its real IP.
    There is one DNS VM per backend, e.g. "lab-dns-aws", reused by every lab that uses that backend. It is not
    created per lab.

    Cloud nodes generally cannot reach automation.mydemo.lab's own BIND server, which sits behind the home lab's NAT
    and is not reachable from the internet. A cloud cluster therefore needs its own DNS server inside the same
    cloud network, and its nodes resolve each other through it. See provision_vm() in setup_vm.py for how this plugs
    into add_to_dns()'s remote_dns_servers mechanism.

    Each cloud node is pointed at this server's private address from inside the guest once it is up
    (lab_creation.use_lab_dns(), called by setup_vm.py's provision_vm()), whatever the provider's DHCP hands out.

    The server answers in two views (DNSService.serve_site_view()), configured every time this returns, on a VM it
    creates and on one it reuses. A client reaching it from a private address, which is a node of `site` or one
    routed to it, gets `site`'s view, where that site's own nodes are at their private addresses: traffic between
    two nodes of one cloud network then stays inside it, instead of leaving through the internet gateway to come
    back from a public address the network's own rules do not admit. Every other client gets the external view,
    the public addresses every other master serves. Without `site` the server is left serving what it already does.

    With multiple cloud accounts (backend.account set, see resolve_cloud_account()), each account is an isolated
    cloud network, so the DNS VM is per account: "lab-dns-<backend>-<account>". The unnamed or "default" account
    keeps the plain "lab-dns-<backend>" name.

    Reuse and creation: the fixed name "lab-dns-<backend_name>[-<account>]" is looked up with vm_exists() and get_ip().
    A VM that exists but is powered off is started again first (start_if_stopped()), since that is the
    normal state after the lab was powered down and not a reason to replace it.
    If the VM does not exist, it is created with the same backend's create_vm(), at lab_creation.CLOUD_INFRA_VM_CPUS /
    CLOUD_INFRA_VM_MEM_MIB / CLOUD_INFRA_VM_DSK_GIB — the smallest size its image can boot, which is set by kernel
    decompression and not by BIND. Its image is the first of: `preferred_image` (the account's CLOUD_DNS_IMAGE,
    see cloud_dns_image()), the backend's opensuse_image(), and `iso_image`, the image the calling lab configured. The
    image is looked up only when the VM is created. copy_vm_image() needs iso_loc and vm_img_loc only for libvirt. Each
    cloud backend's copy_vm_image() validation is a no-op.

    Nodes query this server through its private IP; DNS queries to its public IP can be intercepted by networks on
    the path.
    """
    dns_vm_name = cloud_dns_vm_name(backend, backend_name)
    networks = dns_recursion_networks(backend)

    if backend.vm_exists(dns_vm_name):
        # A VM that exists but is powered off is started first, and its address read only afterwards: a provider
        # that released its public address on stop hands back a different one.
        started = start_if_stopped(backend, backend_name, dns_vm_name, "cloud DNS VM")
        # Reserved before the address is read, so a DNS VM that came back from a stop with a new public address
        # gets its reserved one now and this run already uses that.
        ip = ensure_infra_address(backend, dns_vm_name, "cloud DNS VM") or backend.get_ip(dns_vm_name)
        if ip:
            # Having an address is not being alive: an instance that never booted still has one, and reusing it
            # points every node of the lab at a server that answers nothing. Ask it the same question the create
            # path waits on — at once for a server that was already up, and with the create path's own patience
            # for one just started from cold, which has to boot and bring named up before it can answer.
            if not _lc.wait_for_ssh_command(
                    ip, "systemctl is-active named || systemctl is-active bind9",
                    timeout=240 if started else 30):
                die("cloud DNS VM '{}' ({}, state: {}) exists on backend '{}' but is not serving DNS: no SSH, or "
                    "named is not active. Every node of this lab would resolve through it. Destroy it and re-run, "
                    "which creates a replacement: destroy_vm.py cannot, since it is not a node of any lab, so "
                    "remove it with the provider's own tooling.".format(
                        dns_vm_name, ip, backend.vm_state(dns_vm_name), backend_name))
            log("- Reusing existing cloud DNS VM \"{}{}{}\" ({})".format(_RED, dns_vm_name, _RESET, ip))
            if site:
                services.DNSService().serve_site_view(ip, site, ["localhost", "localnets"] + networks,
                                                      cloud_dns_options(networks))
                _register_dns_vm_record(backend, dns_vm_name, ip, mydomain, site)
            return ip
        die("cloud DNS VM '{}' exists on backend '{}' but reported no IP — check it manually "
            "before retrying".format(dns_vm_name, backend_name))

    log("- No cloud DNS VM found for backend \"{}{}{}\" — creating \"{}{}{}\"".format(
        _RED, backend_name, _RESET, _RED, dns_vm_name, _RESET))

    iso_image = preferred_image or backend.opensuse_image() or iso_image
    log("- Cloud DNS VM image: {}".format(iso_image))

    base = Path(lab_setup_path) / "cloud-init"
    base.mkdir(parents=True, exist_ok=True)
    (base / "{}_user-data".format(dns_vm_name)).write_text(
        _cloud_dns_vm_user_data(root_ssh_key, mydomain, provider_resolver=backend.provider_resolver()))

    backend.copy_vm_image(iso_image, dns_vm_name, _lc.CLOUD_INFRA_VM_DSK_GIB, config_method="cloud-init")
    backend.push_provisioning_files(dns_vm_name, config_method="cloud-init")
    # DNS, and nothing else. A lab node resolves through this server from whatever network it is in, so 53 has to
    # be reachable; the server itself answers the lab's own zone to anyone and recurses only for the lab's networks
    # (see cloud_dns_options()), so an open 53 is not an open resolver. SSH is opened by the backend's own rule.
    ip = backend.create_vm(
        dns_vm_name, _lc.CLOUD_INFRA_VM_CPUS, _lc.CLOUD_INFRA_VM_MEM_MIB, _lc.CLOUD_INFRA_VM_DSK_GIB, None,
        config_method="cloud-init", iso_image=iso_image, mymac=None,
        open_ports=["53/udp", "53/tcp"],
    )
    if not ip:
        die("cloud DNS VM '{}' was created on backend '{}' but create_vm() reported no IP — "
            "cannot continue".format(dns_vm_name, backend_name))

    # Reserved before anything is told this address: on AWS and Alibaba Cloud the reservation replaces the
    # auto-assigned address, so the one create_vm() reported is not the one this VM will keep.
    ip = ensure_infra_address(backend, dns_vm_name, "cloud DNS VM") or ip

    # create_vm() returns once the provider has assigned an IP, but cloud-init still needs time to
    # install bind9 and write the zone. Wait until cloud-init has finished and named is active, so
    # add_to_dns()'s later SSH append finds the zone file. Installing the bind9 package starts named
    # before the zone exists, so named being active alone is not enough. Because the DNS VM is a
    # secondary server, check=False would otherwise hide that race completely.
    log("- Waiting for \"{}{}{}\" to finish installing and starting BIND".format(_RED, dns_vm_name, _RESET))
    if not _lc.wait_for_ssh_command(
            ip, "test -f /var/lib/cloud/instance/boot-finished && systemctl is-active named", timeout=240):
        die("cloud DNS VM '{}' ({}) never finished cloud-init with 'named' active within 240s — check it "
            "manually (SSH in and inspect cloud-init's own log, /var/log/cloud-init-output.log)"
            .format(dns_vm_name, ip))

    if site:
        services.DNSService().serve_site_view(ip, site, ["localhost", "localnets"] + networks,
                                              cloud_dns_options(networks))
        _register_dns_vm_record(backend, dns_vm_name, ip, mydomain, site)
    log("- Cloud DNS VM \"{}{}{}\" ready at {}".format(_RED, dns_vm_name, _RESET, ip))
    return ip


# The cloud account named at the execution point (--cloud-account), which outranks the lab definition: the same
# precedence an AWS profile already has over raw keys. Set once from the command line before any node is resolved.
_cloud_account_override = ""

# The accounts resolved so far in this run, so the warning below is given once per additional account rather than
# once per node. Threads of a --parallel run share it.
_accounts_selected = set()
_accounts_selected_lock = threading.Lock()


def set_cloud_account_override(name: str) -> None:
    """Pin every cloud node of this run to cloud account `name` (the --cloud-account option). "" clears it."""
    global _cloud_account_override
    _cloud_account_override = name or ""


def take_cloud_account_option(args: list) -> list:
    """
    Apply and strip the --cloud-account option, returning `args` without it.

    Accepts "--cloud-account NAME" and "--cloud-account=NAME". Dies when the name is missing, so a typo is not
    silently taken as "no account given". Every command that creates or destroys a cloud node calls this on its own
    argument list before parsing the rest, which is what keeps the option identical across them.
    """
    out, rest = [], list(args)
    while rest:
        a = rest.pop(0)
        if a == "--cloud-account":
            if not rest or rest[0].startswith("-"):
                die("--cloud-account needs the name of a cloud account, e.g. --cloud-account aws-tmm "
                    "(the credentials files are listed by setup_credentials.py)")
            set_cloud_account_override(rest.pop(0))
        elif a.startswith("--cloud-account="):
            name = a.split("=", 1)[1]
            if not name:
                die("--cloud-account= needs the name of a cloud account, e.g. --cloud-account=aws-tmm "
                    "(the credentials files are listed by setup_credentials.py)")
            set_cloud_account_override(name)
        else:
            out.append(a)
    return out


def _note_account_selected(account: str, backend_name: str) -> None:
    """
    Record that `account` is in use and, from the second distinct account on, warn what using more than one means.

    Each credential file is a separate deployment platform: its own region, VPC, security group, images and address
    space. Nodes under different accounts are not on one network and reach each other only through the overlay, and
    an AMI or instance type resolved under one account does not exist under another.
    """
    with _accounts_selected_lock:
        if account in _accounts_selected:
            return
        _accounts_selected.add(account)
        if len(_accounts_selected) < 2:
            return
        others = ", ".join(sorted(a for a in _accounts_selected if a != account))
    _lc.warn("- This run now uses more than one cloud account: \"{}\" ({}) alongside {}. Each account is a separate "
         "deployment platform with its own region, network, security group, images and addresses: nodes under "
         "different accounts are not on one network and reach each other only through the overlay, and an image or "
         "instance type resolved under one does not exist under another.".format(account, backend_name, others))


def _resolve_account_name(definition, config, vm_name):
    """
    Return the cloud_account name that applies to `vm_name`, in this order of precedence:
      1. --cloud-account, set with set_cloud_account_override(): the execution point outranks the lab definition,
         since pinning an account in the file ties the lab to one operator and makes it unshareable.
      2. the "cloud_account" field, on the node, then on common.
      3. auto-discovery: the credentials files are searched for an account matching the node's backend, so an
         encrypted account is used even when the lab JSON does not name it. This runs only when the node's own
         "backend" field names a cloud backend, so a libvirt or harvester node never scans the credentials
         directory.

    Returns "" when no account applies, in which case lab_creation.cfg is read directly. Never returns None.

    Dies when auto-discovery finds more than one credentials file for the provider, naming them and both ways to
    resolve it. It cannot guess: the accounts are different platforms, not different spellings of one.
    """
    node_cfg = definition.get("nodes", {}).get(vm_name, {}) or {}
    common_cfg = definition.get("common", {}) or {}
    backend_name = node_cfg.get("backend") or common_cfg.get("backend") or config.get("BACKEND") or "libvirt"
    if _cloud_account_override:
        if backend_name in CLOUD_BACKEND_NAMES:
            _note_account_selected(_cloud_account_override, backend_name)
        return _cloud_account_override
    account = node_cfg.get("cloud_account") or common_cfg.get("cloud_account") or ""
    if account:
        if backend_name in CLOUD_BACKEND_NAMES:
            _note_account_selected(account, backend_name)
        return account
    if backend_name not in CLOUD_BACKEND_NAMES:
        return ""
    found, matches = primary.find_cloud_account_for_cloudtype(backend_name, config=config)
    if found:
        _note_account_selected(found, backend_name)
        return found
    if len(matches) > 1:
        die("VM '{vm}': backend '{be}' has no \"cloud_account\" set and {n} credentials files match it: {names}.\n"
            "Each of those is a separate cloud platform, with its own region, network, images and addresses, so "
            "there is no right one to guess. Pick one of:\n"
            "  --cloud-account <name>   on setup_lab.py, setup_vm.py, destroy_lab.py or destroy_vm.py (preferred: "
            "the lab definition stays shareable)\n"
            "  \"cloud_account\": \"<name>\"   in the lab definition, under common or under this node (pins the "
            "lab to one operator's account)".format(vm=vm_name, be=backend_name, n=len(matches),
                                                    names=", ".join(matches)))
    return ""


def resolve_cloud_account(definition, config, vm_name):
    """
    Multiple cloud accounts, the same way KVM_HOSTS gives multiple hypervisors.

    An account is a file /etc/lab_creation/credentials/<name>.{yaml,json,cfg}
    (path configurable via lab_creation.cfg's CREDENTIALS_PATH), encrypted by
    default (see libs/crypto_store.py + scripts/setup_credentials.py), carrying
    a `cloudtype` (aws/gcp/…) plus that provider's usual connection keys
    (AWS_REGION, etc.) — see primary.load_cloud_account(). A node (or common)
    picks one with a "cloud_account": "<name>" field, exactly like
    "location": "<label>" — or one is auto-discovered (see
    _resolve_account_name()) if none is named explicitly.

    Returns (account_name, effective_config, cloudtype):
      - no account applies -> ("", config, None): today's behaviour,
        keys read straight from lab_creation.cfg.
      - resolved -> (name, config-with-the-account-file's-keys-layered-on-top, cloudtype).
    Dies (via primary) if the named/discovered account file is missing or has no cloudtype.
    """
    account = _resolve_account_name(definition, config, vm_name)
    if not account:
        return "", config, None
    acct = primary.load_cloud_account(account, config=config)
    cloudtype = acct.get("CLOUDTYPE", "")
    merged = dict(config)
    merged.update(acct)
    return account, merged, cloudtype


def apply_image_catalogue(definition: dict, config: dict) -> None:
    """
    Fill in, in `definition` and in memory only, what the image catalogue (libs/image_catalogue.py) knows about each
    node the lab creates, for the target the node is deployed on:

      * How it is deployed. A lab parameter the product's "deploy" names (config_method, VM_BOOT, VM_MACHINE,
        network_renderer) and that neither the node nor common sets gets the product's default. A node on a cloud
        whose config_method is set nowhere gets "cloud-init", which is what every cloud backend provisions with.
        A value the lab does set is kept, and refused when the product does not support it on that target.
      * Where its image comes from. On a KVM hypervisor, a product the catalogue can download becomes the image's
        URL in SOURCE_IMAGE with its checksum URL in SOURCE_SHA256, which is what downloads, verifies and checks a
        base image everywhere else. A product whose file name changes with every release is looked up on its
        publisher's index page first (image_catalogue.published()), from this machine; when that fails, a warning
        says so and the product is treated as not downloadable. A product that is not downloadable keeps its name
        and is found by its file pattern when the VM is created.

    Existing nodes, Harvester cluster nodes and nodes whose backend cannot be decided are left alone. Dies listing
    every unsupported value.
    """
    import harvester
    import targets
    common = definition.get("common") or {}
    refused = []
    for vm_name, node in (definition.get("nodes") or {}).items():
        node = dict(node) if isinstance(node, dict) else {}
        if targets.is_existing_node(node) or harvester.cluster_of(definition, vm_name):
            continue
        try:
            backend_name = effective_backend_name(definition, config, vm_name)
        except SystemExit:
            continue
        target = catalogue_name(backend_name)
        product = node.get("SOURCE_IMAGE") or common.get("SOURCE_IMAGE") or ""
        deploy = image_catalogue.deploy(product, target)
        if backend_name in CLOUD_BACKEND_NAMES:
            deploy.setdefault("config_method", ("cloud-init", ()))
        for key, (default, supported) in deploy.items():
            if key not in node and key not in common:
                node[key] = default
                continue
            value = str(node[key] if key in node else common[key])
            if supported and value not in supported:
                refused.append("nodes.{}: {} '{}' is not supported by '{}' on {} (supported: {})".format(
                    vm_name, key, value, product, target, ", ".join(repr(v) for v in supported)))
        arch = str(node.get("VM_ARCH") or common.get("VM_ARCH") or VMBackend.DEFAULT_ARCH)
        found = image_catalogue.kvm_image(product, arch) if backend_name in HYPERVISOR_BACKEND_NAMES else None
        if found and found.index:
            try:
                found = image_catalogue.published(found)
            except RuntimeError as e:
                warn("nodes.{}: {}; using the newest image of '{}' already on the hypervisor".format(
                    vm_name, e, product))
        if found and found.url:
            node.update(SOURCE_IMAGE=found.url, SOURCE_SHA256=found.checksum_url)
        definition["nodes"][vm_name] = node
    if refused:
        die("; ".join(refused))


def placed_config(backend_name: str, label: str, config: dict, vm_name: str) -> dict:
    """
    `config` for a VM whose location is `label`: unchanged when there is no label, when the backend has no place
    setting, or when the label is the account's own place; otherwise a copy whose place setting (AWS_REGION,
    HETZNER_LOCATION, ...) is the label's place on that backend (libs/locations.py). Dies when the locations file
    has no place for the label on that backend, and when the backend's account cannot be used in another place.
    """
    backend_cls = BACKENDS[backend_name]
    setting = backend_cls.PLACE_SETTING
    if not label or not setting:
        return config
    try:
        place = locations.cloud_place(label, backend_name)
    except RuntimeError as e:
        die(str(e))
    if not place:
        die("VM '{}': location '{}' has no '{}' entry in {}".format(
            vm_name, label, backend_name, locations.operator_path()))
    current = str(config.get(setting) or "")
    if place == current:
        return config
    if not backend_cls.PLACE_PER_NODE:
        die("VM '{}': location '{}' is '{}' on backend '{}', but its cloud account is set up for '{}' ({}). The "
            "account's network belongs to that place: use a cloud account of '{}' for this node".format(
                vm_name, label, place, backend_name, current, setting, place))
    return dict(config, **{setting: place})


def arch_of(definition: dict, vm_name: str) -> str:
    """The architecture the lab asks for node `vm_name`: its VM_ARCH, else common's, else "" (none named)."""
    node = (definition.get("nodes") or {}).get(vm_name) or {}
    return str(node.get("VM_ARCH") or (definition.get("common") or {}).get("VM_ARCH") or "").strip()


def arch_problems(definition: dict, config: dict, vm_names) -> list:
    """
    The nodes among `vm_names` whose architecture (VM_ARCH) their cloud backend cannot choose an instance type for
    by itself and that name none in cloud_instance_type, as sentences.
    """
    out = []
    common = definition.get("common") or {}
    for vm_name in vm_names:
        arch = arch_of(definition, vm_name)
        node = (definition.get("nodes") or {}).get(vm_name) or {}
        if not arch or node.get("cloud_instance_type") or common.get("cloud_instance_type"):
            continue
        name = effective_backend_name(definition, config, vm_name)
        if name in CLOUD_BACKEND_NAMES and arch not in BACKENDS[name].SIZED_ARCHITECTURES:
            out.append("node '{}': backend '{}' cannot choose an {} instance type by itself — name one in "
                       "cloud_instance_type".format(vm_name, name, arch))
    return out


def gpus_of(definition: dict, vm_name: str) -> tuple:
    """(count, model) of the GPUs the lab asks for node `vm_name`: its VM_GPU and VM_GPU_MODEL, else common's;
    (0, "") when it asks for none or for something that is not a number."""
    node = (definition.get("nodes") or {}).get(vm_name) or {}
    common = definition.get("common") or {}
    count = str(node.get("VM_GPU", common.get("VM_GPU", "")) or "0").strip()
    if not count.isdigit() or not int(count):
        return 0, ""
    return int(count), str(node.get("VM_GPU_MODEL", common.get("VM_GPU_MODEL", "")) or "").strip()


def system_disk_of(definition: dict, vm_name: str) -> tuple:
    """(class, IOPS) the lab asks for the system disk of node `vm_name`: its VM_DSK_TYPE and VM_DSK_IOPS, else
    common's; ("", 0) when it names no class, since the IOPS belong to a class."""
    node = (definition.get("nodes") or {}).get(vm_name) or {}
    common = definition.get("common") or {}
    disk_class = str(node.get("VM_DSK_TYPE", common.get("VM_DSK_TYPE", "")) or "").strip()
    iops = str(node.get("VM_DSK_IOPS", common.get("VM_DSK_IOPS", "")) or "").strip()
    return (disk_class, int(iops) if iops.isdigit() else 0) if disk_class else ("", 0)


def disk_class_warnings(definition: dict, config: dict, vm_names) -> list:
    """The nodes among `vm_names` that ask for a class of system disk (VM_DSK_TYPE) on a cloud backend whose system
    disk comes with the instance type, as sentences."""
    out = []
    for vm_name in vm_names:
        if not system_disk_of(definition, vm_name)[0]:
            continue
        name = effective_backend_name(definition, config, vm_name)
        if name in CLOUD_BACKEND_NAMES and not BACKENDS[name].SYSTEM_DISK_CLASSES:
            out.append("node '{}': VM_DSK_TYPE is ignored on backend '{}', whose system disk comes with the "
                       "instance type".format(vm_name, name))
    return out


def gpu_problems(definition: dict, config: dict, vm_names) -> tuple:
    """
    (errors, warnings) about the GPUs the lab asks for the nodes in `vm_names` (VM_GPU), as sentences: an error for
    a cloud backend that cannot choose a GPU instance type by itself on a node naming none in cloud_instance_type,
    a warning for a backend that gives a VM no GPU at all.
    """
    errors, warnings = [], []
    common = definition.get("common") or {}
    for vm_name in vm_names:
        count, _model = gpus_of(definition, vm_name)
        if not count:
            continue
        node = (definition.get("nodes") or {}).get(vm_name) or {}
        name = effective_backend_name(definition, config, vm_name)
        if name not in CLOUD_BACKEND_NAMES:
            warnings.append("node '{}': VM_GPU is ignored on backend '{}', which gives a VM no GPU".format(
                vm_name, name))
        elif not BACKENDS[name].SIZES_GPUS and not (node.get("cloud_instance_type")
                                                    or common.get("cloud_instance_type")):
            errors.append("node '{}': backend '{}' cannot choose a GPU instance type by itself — name one in "
                          "cloud_instance_type".format(vm_name, name))
    return errors, warnings


def data_disks_of(definition: dict, vm_name: str) -> list:
    """
    The additional disks the lab asks for node `vm_name`: its extra_disks, else common's, as
    [{"size": GiB, "type": "standard" | "ssd" | "fast" | "", "iops": int or 0}]. An entry without a whole,
    positive size is left out; the schema validation reports it.
    """
    node = (definition.get("nodes") or {}).get(vm_name) or {}
    listed = node.get("extra_disks") if "extra_disks" in node else (definition.get("common") or {}).get("extra_disks")
    disks = []
    for entry in listed if isinstance(listed, list) else []:
        size = str(entry.get("size") or "") if isinstance(entry, dict) else ""
        if size.isdigit() and int(size):
            iops = str(entry.get("iops") or "")
            disks.append({"size": int(size), "type": str(entry.get("type") or ""),
                          "iops": int(iops) if iops.isdigit() else 0})
    return disks


def data_disk_problems(definition: dict, config: dict, vm_names) -> list:
    """The nodes among `vm_names` that ask for extra_disks on a backend that creates none, as sentences."""
    out = []
    for vm_name in vm_names:
        if not data_disks_of(definition, vm_name):
            continue
        name = effective_backend_name(definition, config, vm_name)
        if name in BACKENDS and not BACKENDS[name].DATA_DISKS:
            out.append("node '{}': backend '{}' does not create extra_disks".format(vm_name, name))
    return out


def place_problem(backend, backend_name: str, label: str, refresh: bool = False) -> str:
    """
    Why location `label` cannot be used on `backend` (an instance of backend `backend_name`): "" when the label has
    no place there, when the provider's current places cannot be known, or when they hold the label's place;
    otherwise a sentence naming the places the provider offers. The provider is asked at most once a day per
    account (locations.current_places()), or now on `refresh`.
    """
    place = locations.cloud_place(label, backend_name)
    if not place:
        return ""
    key = "{}:{}".format(backend_name, getattr(backend, "account", "") or "default")
    offered = locations.current_places(key, backend.places, refresh)
    if offered is None or place in offered:
        return ""
    return ("location '{}' is '{}' on backend '{}' in {}, a place that provider does not offer; it offers: "
            "{}".format(label, place, backend_name, locations.operator_path(), ", ".join(offered)))


def location_problems(definition: dict, config: dict, vm_names) -> list:
    """
    The nodes among `vm_names` whose location (their own, else common's) the locations file cannot place on their
    backend, as sentences: a cloud backend without an entry for the label, a label without a KVM hypervisor.
    """
    out = []
    for vm_name in vm_names:
        label = locations.location_of(definition, vm_name)
        if not label:
            continue
        name = effective_backend_name(definition, config, vm_name)
        try:
            if name in HYPERVISOR_BACKEND_NAMES:
                missing = not locations.kvm_hosts(label)
            else:
                missing = bool(name in BACKENDS and BACKENDS[name].PLACE_SETTING
                               and not locations.cloud_place(label, name))
        except RuntimeError as e:
            return [str(e)]
        if missing:
            out.append("node '{}': location '{}' has no '{}' entry in {}".format(
                vm_name, label, catalogue_name(name), locations.operator_path()))
    return out


def nested_virtualization_problems(definition: dict, config: dict, vm_names) -> list:
    """
    The nodes among `vm_names` that must run virtual machines of their own (their nested_virtualization, the node's
    or else common's, is "true", or they are Harvester nodes) on a backend that cannot offer it, as sentences.
    """
    import harvester

    out = []
    common = definition.get("common") or {}
    for vm_name in vm_names:
        node = (definition.get("nodes") or {}).get(vm_name) or {}
        asked = str(node.get("nested_virtualization", common.get("nested_virtualization", ""))).lower() == "true"
        is_harvester = bool(harvester.cluster_of(definition, vm_name))
        if not asked and not is_harvester:
            continue
        name = effective_backend_name(definition, config, vm_name)
        if name in BACKENDS and not BACKENDS[name].NESTED_VIRTUALIZATION:
            out.append("node '{}' {}, which backend '{}' cannot give a VM".format(
                vm_name, "is a Harvester node and needs nested virtualization" if is_harvester and not asked
                else "asks for nested_virtualization", name))
    return out


def effective_backend_name(definition, config, vm_name):
    """The backend name that actually applies to `vm_name`, honouring a
    cloud_account's cloudtype (which wins, making the `backend` field optional)
    before falling back to nodes[x].backend / common.backend / config["BACKEND"]
    / "libvirt" — the account may be named explicitly or auto-discovered (see
    _resolve_account_name()). Used by setup_vm.py / destroy_vm.py for their
    CLOUD_BACKEND_NAMES gate. Dies if a named/discovered cloud_account file is
    missing/invalid."""
    node_cfg = definition.get("nodes", {}).get(vm_name, {}) or {}
    common_cfg = definition.get("common", {}) or {}
    account = _resolve_account_name(definition, config, vm_name)
    if account:
        return primary.load_cloud_account(account, config=config).get("CLOUDTYPE", "")
    return node_cfg.get("backend") or common_cfg.get("backend") or config.get("BACKEND") or "libvirt"


def get_backend(definition, config, vm_name, for_existing=False, vm_img_loc=None,
                 iso_loc=None, lab_setup_path=None):
    """
    Resolve which backend a VM should use and return a ready instance,
    hiding host/cluster selection and connection-detail construction from
    the caller. Backend selection: a cloud_account's cloudtype (see
    resolve_cloud_account()) wins; else nodes[vm_name].backend, else
    common.backend, else config["BACKEND"], else "libvirt". Unknown name
    dies listing the known backends. The actual target-resolution work
    (which KVM host, which Harvester cluster) is delegated to the chosen
    backend's own resolve() classmethod — see VMBackend.resolve()'s
    docstring for why that split exists.
    """
    node_cfg = definition.get("nodes", {}).get(vm_name, {}) or {}
    common_cfg = definition.get("common", {}) or {}

    account, eff_config, cloudtype = resolve_cloud_account(definition, config, vm_name)
    explicit_backend = node_cfg.get("backend") or common_cfg.get("backend")
    if account and explicit_backend and explicit_backend != cloudtype:
        die("VM '{}': cloud_account '{}' is cloudtype '{}', but backend is set to '{}' — remove "
            "the backend field or make the two agree".format(
                vm_name, account, cloudtype, explicit_backend))

    backend_name = cloudtype or explicit_backend or eff_config.get("BACKEND") or "libvirt"

    backend_cls = BACKENDS.get(backend_name)
    if backend_cls is None:
        die("Unknown backend '{}' for VM '{}' — supported backends: {}".format(
            backend_name, vm_name, ", ".join(sorted(BACKENDS))))

    eff_config = placed_config(backend_name, locations.location_of(definition, vm_name), eff_config, vm_name)
    inst = backend_cls.resolve(definition, vm_name, eff_config, for_existing,
                                vm_img_loc=vm_img_loc, iso_loc=iso_loc, lab_setup_path=lab_setup_path)
    inst.account = account
    inst.arch = arch_of(definition, vm_name)
    inst.gpus, inst.gpu_model = gpus_of(definition, vm_name)
    inst.disk_type, inst.disk_iops = system_disk_of(definition, vm_name)
    if not for_existing:
        gpu_errors, gpu_warnings = gpu_problems(definition, config, [vm_name])
        for problem in (arch_problems(definition, config, [vm_name]) + gpu_errors
                        + data_disk_problems(definition, config, [vm_name])):
            die(problem)
        for warning in gpu_warnings + disk_class_warnings(definition, config, [vm_name]):
            _lc.warn(warning)
    label = locations.location_of(definition, vm_name)
    if label and not for_existing:
        problem = place_problem(inst, backend_name, label)
        if problem:
            die("VM '{}': {}".format(vm_name, problem))
    return inst


def get_backend_for_account(account_name, config, vm_img_loc=None, iso_loc=None, lab_setup_path=None):
    """
    Resolve a backend from a named cloud account, independent of any lab node. overlay.ensure_overlay_hub() uses it,
    because the hub lives in its own account (OVERLAY_HUB_ACCOUNT), which may differ from any lab node's backend or
    cloud_account.

    Mirrors get_backend() without the per-node backend and cloud_account resolution. A synthetic single-node definition is
    enough, because each backend's resolve() classmethod reads only the account's merged config and uses vm_name for error
    messages.
    """
    acct = primary.load_cloud_account(account_name, config=config)
    cloudtype = acct.get("CLOUDTYPE", "")
    if not cloudtype:
        die("cloud account '{}' has no CLOUDTYPE set".format(account_name))
    backend_cls = BACKENDS.get(cloudtype)
    if backend_cls is None:
        die("cloud account '{}' has unknown CLOUDTYPE '{}' — supported backends: {}".format(
            account_name, cloudtype, ", ".join(sorted(BACKENDS))))

    merged = dict(config)
    merged.update(acct)
    vm_name = "lab-overlay-hub"
    inst = backend_cls.resolve({"nodes": {vm_name: {}}}, vm_name, merged, False,
                                vm_img_loc=vm_img_loc, iso_loc=iso_loc, lab_setup_path=lab_setup_path)
    inst.account = account_name
    return inst, cloudtype
