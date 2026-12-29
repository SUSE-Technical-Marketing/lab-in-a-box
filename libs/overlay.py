#!/usr/bin/env python3
# Part of lab-in-a-box — cross-cloud WireGuard overlay network.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/overlay.py: a hub-and-spoke, site-to-site WireGuard overlay, so that lab nodes in different clouds, and the home
libvirt lab, can reach each other by their real IP addresses.

A site is one libvirt environment or one cloud account. Each site has exactly one gateway, and only gateways join the overlay.
Lab nodes never do. The home site's gateway is the automation VM. A cloud account's gateway is either the hub account's gateway
VM (OVERLAY_HUB_ACCOUNT) or a small dedicated gateway VM created for that account.

  - Each gateway advertises its own site's real subnet in AllowedIPs on the hub. A node's real IP, not an overlay address, is
    what is reachable across the tunnel. The overlay CIDR (default 10.99.0.0/16) addresses only the gateways' WireGuard
    interfaces, which avoids collisions between sites that reuse the same private range.
  - Every other host at a site gets a persistent route for each remote site's subnet, through its own site gateway. Those hosts
    do not run WireGuard.
  - Keys are generated on each gateway itself, so a private key never crosses SSH.
  - Overlay address allocation, and the registry of sites and their subnets, are plain text files on the hub. They are
    append-only, which suits an overlay of a few sites.

Known limits:
  - No DNS records are created. A node is reachable by hostname only if that name already resolves to an address in a routed subnet.
  - Routes are pushed when a node is provisioned. A node provisioned before a new site joins gets the new routes when it is
    provisioned again.
  - Route persistence uses a systemd oneshot unit, so it assumes systemd.
  - A gateway forwards for its site's other nodes, which a provider filtering on the instance's own addresses
    drops. Only AWS (SourceDestCheck) and GCP (canIpForward) have such a filter and a way to clear it, which
    backends.disable_source_dest_check() does on both, and which GCP also takes at create time
    (create_vm(can_ip_forward=True)). Hetzner Cloud, Alibaba Cloud, Scaleway, UpCloud, Exoscale and OVHcloud
    publish no such per-instance filter, so there is nothing to clear there.
  - The hub is never destroyed automatically, as with the cloud DNS VM. It is a single point of failure, and cross-site traffic
    goes through its region.
"""

import hashlib
import ipaddress
import shlex
from pathlib import Path

from lab_creation import (ssh_run, ssh_output, log, warn, die, wait_for_ssh_command, install_packages,
                          package_manager,
                          CLOUD_INFRA_VM_CPUS, CLOUD_INFRA_VM_MEM_MIB, CLOUD_INFRA_VM_DSK_GIB)
import backends
import dns_zone
import ipalloc
import services


DEFAULT_OVERLAY_CIDR = "10.99.0.0/16"
DEFAULT_WG_PORT = 51820

_WG_KEY_DIR = "/etc/wireguard"
_WG_PRIVKEY_PATH = _WG_KEY_DIR + "/wg0.key"
_WG_PUBKEY_PATH = _WG_KEY_DIR + "/wg0.pub"
_WG_CONF_PATH = _WG_KEY_DIR + "/wg0.conf"
_ALLOC_PATH = _WG_KEY_DIR + "/overlay_allocations"
_SITE_REGISTRY_PATH = _WG_KEY_DIR + "/overlay_sites"
_NODE_REGISTRY_PATH = _WG_KEY_DIR + "/overlay_nodes"
_DNS_REGISTRY_PATH = _WG_KEY_DIR + "/overlay_dns"

# Held on the hub while one of its files is changed, so runs on different automation nodes take turns too.
_LOCK_PATH = _WG_KEY_DIR + "/.lab-overlay.lock"
_CHANGED_MEANWHILE = 75
_UPDATE_ATTEMPTS = 50

_ROUTES_SCRIPT_PATH = "/etc/lab-overlay-routes.sh"
_ROUTES_UNIT_PATH = "/etc/systemd/system/lab-overlay-routes.service"

# The package that brings `wg`, per package manager: Debian/Ubuntu call it "wireguard" (a meta-package that pulls
# wireguard-tools), everyone else "wireguard-tools".
_WG_PACKAGES = {
    "apt-get": ["wireguard"],
    "zypper": ["wireguard-tools"],
    "transactional-update": ["wireguard-tools"],
    "dnf": ["wireguard-tools"],
    "yum": ["wireguard-tools"],
}


def site_name_for(backend_name, account):
    """Canonical site-registry name for a cloud account, or "home" for
    libvirt — shared by setup_vm.py (to identify which site a node
    belongs to) and this module's own gateway/site-registry functions, so
    both sides always agree on the same name."""
    if backend_name not in backends.CLOUD_BACKEND_NAMES:
        return "home"
    return "{}-{}".format(backend_name, account or "default")


def dns_vm_name_for_site(site_name):
    """
    The cloud DNS VM serving `site_name`, by name: the inverse of site_name_for() composed with
    backends.cloud_dns_vm_name(). "" for the libvirt and Harvester site, whose DNS server is the automation node
    itself and has no such VM.

    A site name already determines it, so the hub registry does not have to record it. That is what lets a reader
    resolve the server out of its own copy of the zone instead of trusting an address the registry wrote down
    earlier (see _preferred_dns_address()).
    """
    if not site_name or site_name == "home":
        return ""
    backend_name, _, account = site_name.partition("-")
    if not account or account == "default":
        return "lab-dns-{}".format(backend_name)
    return "lab-dns-{}-{}".format(backend_name, account)


def _zone_address(file_name, short):
    """The address this host's own copy of zone file `file_name` gives node `short`; "" when it has neither."""
    if not file_name or not short:
        return ""
    try:
        text = (Path(services.NAMED_ZONE_DIR) / file_name).read_text(errors="replace")
    except OSError:
        return ""
    return dns_zone.node_address(text, short)


def hub_vm_name(backend_name, account):
    """Canonical fixed name for a cloud account's dedicated gateway VM —
    shared by ensure_overlay_hub()/ensure_site_gateway_vm() (which create
    it) and setup_vm.py (which needs to look it up again later to resolve
    its private IP for route-pushing), so the naming convention lives in
    exactly one place. Mirrors backends.ensure_cloud_dns_vm()'s own
    "lab-dns-<backend>[-<account>]" convention."""
    if account in ("", "default", None):
        return "lab-overlay-gw-{}".format(backend_name)
    return "lab-overlay-gw-{}-{}".format(backend_name, account)


def _gateway_vm_user_data(root_ssh_key):
    """
    Return minimal cloud-init for a new hub or gateway VM. It enables root SSH, so that ensure_overlay_hub_ready() and
    ensure_wg_installed() can install WireGuard, write wg0.conf and set ip_forward over SSH, as on every lab node.

    The root user is declared under users:. A top-level ssh_authorized_keys grants the key only to the distro's default user, and
    image defaults then reject root SSH.
    """
    return (
        "#cloud-config\n"
        "package_update: true\n"
        "users:\n"
        "  - default\n"
        "  - name: root\n"
        "    lock_passwd: false\n"
        "    ssh_authorized_keys:\n"
        "      - {key}\n"
    ).format(key=root_ssh_key.strip())


def _create_gateway_vm(backend, backend_name, vm_name, iso_image, lab_setup_path,
                        root_ssh_key, open_ports=None):
    """
    Create a gateway VM and return its IP once cloud-init has finished on it, so callers can SSH in as root right away.
    create_vm() requires the cloud-init user-data file, so the file is written first. The same is done for the DNS VM in
    backends.ensure_cloud_dns_vm().
    """
    log("- No gateway VM found for backend \"{}\" — creating \"{}\"".format(backend_name, vm_name))
    base = Path(lab_setup_path) / "cloud-init"
    base.mkdir(parents=True, exist_ok=True)
    (base / "{}_user-data".format(vm_name)).write_text(_gateway_vm_user_data(root_ssh_key))

    backend.copy_vm_image(iso_image, vm_name, CLOUD_INFRA_VM_DSK_GIB, config_method="cloud-init")
    backend.push_provisioning_files(vm_name, config_method="cloud-init")
    # can_ip_forward: a gateway forwards for its site's other nodes, which a provider that filters on the
    # instance's own addresses drops. Only the backends with such a filter act on it (GCPBackend); the rest ignore
    # it through **kwargs. The equivalent for an already-created VM is backend.disable_source_dest_check().
    # as_shared_vm: the gateway is the same whichever node's backend creates it.
    with backends.as_shared_vm(backend):
        ip = backend.create_vm(vm_name, CLOUD_INFRA_VM_CPUS, CLOUD_INFRA_VM_MEM_MIB, CLOUD_INFRA_VM_DSK_GIB,
                               None, config_method="cloud-init", iso_image=iso_image, mymac=None,
                               open_ports=open_ports or [], can_ip_forward=True)
    if not ip:
        die("gateway VM '{}' was created on backend '{}' but create_vm() reported "
            "no IP".format(vm_name, backend_name))
    log("- Waiting for \"{}\" to finish cloud-init".format(vm_name))
    if not wait_for_ssh_command(ip, "test -f /var/lib/cloud/instance/boot-finished", timeout=600):
        die("gateway VM '{}' ({}) did not finish cloud-init within 600s — check it manually "
            "(/var/log/cloud-init-output.log)".format(vm_name, ip))
    return ip


def ensure_wg_installed(host):
    """Idempotently installs the package that provides `wg` on `host` (no-op if `wg` already exists)."""
    if ssh_run(host, "command -v wg >/dev/null 2>&1", check=False).returncode == 0:
        return
    manager = package_manager(host)
    install_packages(host, _WG_PACKAGES.get(manager, ["wireguard-tools"]), manager=manager)


def _locked(script):
    """The command that runs the shell `script` while holding this module's lock on the host it is sent to."""
    return "mkdir -p {} && flock {} sh -c {}".format(
        shlex.quote(_WG_KEY_DIR), shlex.quote(_LOCK_PATH), shlex.quote(script))


def _update_registry(hub_host, path, change):
    """
    Change the registry file `path` on the hub so that no concurrent change is lost. `change` takes the file's lines
    and returns the lines it should hold; it may be called more than once and must not keep state between calls.

    The hub writes the new content under its lock, and only while the file still is what `change` was given; a run
    that changed it in between makes this one read it again. Nothing is written when the lines stay the same.
    Returns the lines the file holds afterwards. Raises RuntimeError when the hub cannot be written to.
    """
    quoted = shlex.quote(path)
    for _ in range(_UPDATE_ATTEMPTS):
        found = ssh_run(hub_host, "mkdir -p {} && touch {f} && cat {f}".format(
            shlex.quote(_WG_KEY_DIR), f=quoted), capture=True).stdout
        lines = found.splitlines()
        wanted = change(list(lines))
        if wanted == lines:
            return lines
        result = ssh_run(hub_host, _locked(
            "[ \"$(sha256sum < {f} | cut -d' ' -f1)\" = {seen} ] || exit {changed}; cat > {f}.new && mv {f}.new {f}".format(
                f=quoted, seen=hashlib.sha256(found.encode("utf-8")).hexdigest(), changed=_CHANGED_MEANWHILE)),
            check=False, input_text="".join(line + "\n" for line in wanted))
        if result.returncode == 0:
            return wanted
        if result.returncode != _CHANGED_MEANWHILE:
            raise RuntimeError("cannot write {} on the overlay hub {} (exit {})".format(
                path, hub_host, result.returncode))
    raise RuntimeError("{} on the overlay hub {} kept changing: gave up after {} attempts".format(
        path, hub_host, _UPDATE_ATTEMPTS))


def generate_wg_keypair(host):
    """
    Idempotently generates a WireGuard keypair ON `host` itself (never
    locally, never centrally — see module docstring), at the fixed paths
    this module always uses (_WG_PRIVKEY_PATH/_WG_PUBKEY_PATH). Returns
    (private_key, public_key) as stripped strings.
    """
    exists = ssh_run(host, "test -f {}".format(shlex.quote(_WG_PRIVKEY_PATH)), check=False).returncode == 0
    if exists:
        log("- WireGuard keypair already exists on {} — reusing it".format(host))
    else:
        ssh_run(host, _locked("test -f {priv} || {{ umask 077; wg genkey | tee {priv} | wg pubkey > {pub} && "
                              "chmod 600 {priv}; }}".format(
                                  priv=shlex.quote(_WG_PRIVKEY_PATH), pub=shlex.quote(_WG_PUBKEY_PATH))))
        log("- Generated a new WireGuard keypair on {}".format(host))
    privkey = ssh_output(host, "cat {}".format(shlex.quote(_WG_PRIVKEY_PATH)))
    pubkey = ssh_output(host, "cat {}".format(shlex.quote(_WG_PUBKEY_PATH)))
    return privkey, pubkey


def _render_hub_config(private_key, port, hub_overlay_ip, overlay_cidr):
    prefix = ipaddress.ip_network(overlay_cidr).prefixlen
    return (
        "[Interface]\n"
        "PrivateKey = {pk}\n"
        "Address = {ip}/{prefix}\n"
        "ListenPort = {port}\n"
    ).format(pk=private_key, ip=hub_overlay_ip, prefix=prefix, port=port)


def _render_spoke_config(private_key, node_overlay_ip, overlay_cidr,
                          allowed_ips_csv, hub_pubkey, hub_endpoint, hub_port):
    prefix = ipaddress.ip_network(overlay_cidr).prefixlen
    return (
        "[Interface]\n"
        "PrivateKey = {pk}\n"
        "Address = {ip}/{prefix}\n"
        "\n"
        "[Peer]\n"
        "PublicKey = {hpub}\n"
        "Endpoint = {hep}:{hport}\n"
        "AllowedIPs = {allowed}\n"
        "PersistentKeepalive = 25\n"
    ).format(pk=private_key, ip=node_overlay_ip, prefix=prefix,
              hpub=hub_pubkey, hep=hub_endpoint, hport=hub_port, allowed=allowed_ips_csv)


def _allocate_overlay_ip(hub_host, name, overlay_cidr):
    """
    Idempotently allocates (or returns the existing) overlay admin IP for
    `name` (a SITE name — see site_name_for()), tracked in _ALLOC_PATH on
    the hub itself. The hub's own address (network[1], e.g. 10.99.0.1 for
    10.99.0.0/16) is always reserved and never handed out here. Sequential
    allocation starting at the next address after the hub, skipping
    anything already recorded. Dies if the CIDR is exhausted.

    Concurrent callers never get the same address for two names, nor two addresses for one name: see
    _update_registry().
    """
    net = ipaddress.ip_network(overlay_cidr)

    def allocate(lines):
        taken = dict(line.split() for line in lines if len(line.split()) == 2)
        if name in taken:
            return lines
        used = {net[1]} | {ipaddress.ip_address(address) for address in taken.values()}
        free = next((candidate for candidate in net.hosts() if candidate not in used), None)
        if free is None:
            die("overlay CIDR '{}' is exhausted — no free address left for '{}'".format(overlay_cidr, name))
        return lines + ["{} {}".format(name, free)]

    lines = _update_registry(hub_host, _ALLOC_PATH, allocate)
    return next(line.split()[1] for line in lines if line.split()[:1] == [name] and len(line.split()) == 2)


def _register_site(hub_host, site_name, site_cidr):
    """
    Idempotent upsert of `site_name`'s real subnet CIDR into the hub's own
    site registry (_SITE_REGISTRY_PATH), one line per site.
    Called every time a site's gateway (re-)asserts itself, so a site's
    subnet can change (rare, but not assumed impossible) without manual
    cleanup.
    """
    _update_registry(hub_host, _SITE_REGISTRY_PATH, lambda lines: _upsert(
        lines, "{} {}".format(site_name, site_cidr), lambda fields: fields[:1] == [site_name]))


def _upsert(lines, line, replaces):
    """
    `lines` with `line` in the place of the first one whose fields `replaces` accepts, or at the end when there is
    none. Every other line it accepts, and every blank one, is dropped.
    """
    kept, placed = [], False
    for current in lines:
        fields = current.split()
        if not fields:
            continue
        if not replaces(fields):
            kept.append(current)
        elif not placed:
            kept.append(line)
            placed = True
    return kept if placed else kept + [line]


def list_other_sites(hub_host, exclude_site_name=None):
    """
    Returns [(site_name, site_cidr), ...] for every site currently
    registered on the hub, excluding `exclude_site_name` (a site's own
    entry, when the caller IS that site). Public (no leading underscore) —
    called directly by setup_vm.py to know which remote subnets to route
    a newly-provisioned node's traffic toward.
    """
    ssh_run(hub_host, "mkdir -p {d} && touch {f}".format(
        d=shlex.quote(_WG_KEY_DIR), f=shlex.quote(_SITE_REGISTRY_PATH)))
    raw = ssh_output(hub_host, "cat {}".format(shlex.quote(_SITE_REGISTRY_PATH)))
    result = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] != exclude_site_name:
            result.append((parts[0], parts[1]))
    return result


def add_peer_to_hub(hub_host, peer_name, peer_pubkey, allowed_cidrs):
    """
    Register `peer_name`, a site gateway, as a WireGuard peer on the hub, with `allowed_cidrs` as its AllowedIPs. The list holds
    the gateway's overlay address and its real site subnet, for example ["10.99.0.5/32", "192.168.88.0/24"]. The hub then routes the
    site's real subnet to that gateway.

    The peer is applied at once with wg set, and a marked [Peer] block is written to wg0.conf, so the peer survives a restart of the
    hub's WireGuard service.

    A kernel route is also added for each CIDR, with ip route replace. wg set updates only WireGuard's own routing table. Without the
    kernel route, the hub decrypts traffic from a new site but cannot send replies back for its subnet. ip route replace is
    idempotent, so the function is safe to call again when a site rejoins.
    """
    allowed_csv = ",".join(allowed_cidrs)
    marker = "# peer: {}".format(peer_name)
    block = "\n{marker}\n[Peer]\nPublicKey = {pk}\nAllowedIPs = {allowed}\n".format(
        marker=marker, pk=peer_pubkey, allowed=allowed_csv)
    ssh_run(hub_host, _locked("grep -qxF {marker} {conf} || cat >> {conf}".format(
        marker=shlex.quote(marker), conf=shlex.quote(_WG_CONF_PATH))), input_text=block)
    ssh_run(hub_host, "wg set wg0 peer {} allowed-ips {} persistent-keepalive 25".format(
        shlex.quote(peer_pubkey), shlex.quote(allowed_csv)))
    for cidr in allowed_cidrs:
        ssh_run(hub_host, "ip route replace {} dev wg0".format(shlex.quote(cidr)))
    log("- Registered site gateway '{}' as a peer on the overlay hub, routing {}".format(
        peer_name, allowed_csv))


def remove_peer_from_hub(hub_host, peer_name):
    """
    Removal of `peer_name`'s peer entry from the hub, both the live wg0 interface state (`wg set ... remove`) and the
    persisted wg0.conf block. Looked up entirely from the hub's own recorded state (the marker comment and the
    PublicKey line under it), never from the peer itself, which may be gone. Best effort: a hub that is unreachable,
    or a peer that was never registered, is a silent no-op. Called by retire_site().
    """
    marker = "# peer: {}".format(peer_name)
    script = (
        "ln=$(grep -nxF {marker} {conf} 2>/dev/null | head -1 | cut -d: -f1); "
        "if [ -n \"$ln\" ]; then "
        "pubkey=$(sed -n \"$((ln+2))p\" {conf} | awk '{{print $3}}'); "
        "[ -n \"$pubkey\" ] && wg set wg0 peer \"$pubkey\" remove 2>/dev/null; "
        "end=$(awk -v start=\"$ln\" 'NR>start && /^$/{{print NR; exit}}' {conf}); "
        "[ -z \"$end\" ] && end=$(wc -l < {conf}); "
        "sed -i \"${{ln}},${{end}}d\" {conf}; "
        "fi"
    ).format(marker=shlex.quote(marker), conf=shlex.quote(_WG_CONF_PATH))
    ssh_run(hub_host, _locked(script), check=False)
    log("- Removed site gateway '{}' from the overlay hub (best-effort)".format(peer_name))


def register_node(hub_host, site_name, node_host, gateway_lan_ip):
    """
    Record, on the hub, that `node_host` at `site_name` reaches the overlay through `gateway_lan_ip`. Idempotent
    upsert of one line per node, the same shape as _register_site()'s.

    The hub already knows the sites and the overlay addresses it handed out; it did not know the ordinary nodes, and
    without them a node provisioned before another site joined could never be told about that site's subnet, and a
    retired site's routes could never be taken off the nodes that hold them.
    """
    _update_registry(hub_host, _NODE_REGISTRY_PATH, lambda lines: _upsert(
        lines, "{} {} {}".format(site_name, node_host, gateway_lan_ip), lambda fields: fields[1:2] == [node_host]))


def list_nodes(hub_host, site_name=None):
    """
    Returns [(site_name, node_host, gateway_lan_ip), ...] for every node registered on the hub, or only `site_name`'s
    when given. A hub with no registry yet answers with nothing.
    """
    ssh_run(hub_host, "mkdir -p {d} && touch {f}".format(
        d=shlex.quote(_WG_KEY_DIR), f=shlex.quote(_NODE_REGISTRY_PATH)))
    raw = ssh_output(hub_host, "cat {}".format(shlex.quote(_NODE_REGISTRY_PATH)))
    out = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 3 and (site_name is None or parts[0] == site_name):
            out.append((parts[0], parts[1], parts[2]))
    return out


def forget_node(hub_host, node_host):
    """Drop `node_host` from the hub's node registry, for a node that is being destroyed. Best effort: a hub that
    cannot be reached is reported and the line stays."""
    _drop_lines(hub_host, _NODE_REGISTRY_PATH, lambda fields: fields[1:2] == [node_host])


def _drop_lines(hub_host, path, drops):
    """Remove from the registry `path` every line whose fields `drops` accepts; a failure is a warning."""
    try:
        _update_registry(hub_host, path, lambda lines: [line for line in lines if not drops(line.split())])
    except RuntimeError as error:
        warn("- {}".format(error))


def register_dns_server(hub_host, site_name, dns_ip, mydomain="", private_ip=""):
    """
    Record, on the hub, which DNS server serves `site_name` and which zone it is a master of. Idempotent upsert of
    one "site address domain [private address]" line per (site, domain).

    One line per pair, not per site: a cloud account's DNS VM is shared by every lab on that account and holds one
    zone per lab (backends.ensure_cloud_dns_vm()), so two labs there state two true things about one server. Keyed
    on the site alone, the second one to run replaced the first's line, and the first lab's next run then found its
    own site registered for another domain, left that server out, and silently stopped writing its records to the
    very server already holding its zone. A multi-site lab lost cross-site resolution that way; a single-site one
    did not, because its own site is excluded from the lookup anyway.

    Both of the server's addresses are recorded. A reader prefers the private one, so the records of one site are
    written into another site's server across the overlay rather than over the internet, and falls back to the
    public one where the private one cannot be reached — an automation node whose own lab has no site of its own is
    not a peer of the hub and has no route to another site's subnet (see _preferred_dns_address()). A line written
    before the private address was recorded has three fields and still reads correctly.

    Every DNS server in this project is a master of the same zone and records reach them by being written to each
    one's zone file (libs/services.py's add_to_dns, through its remote_dns_servers list), so a site's nodes become
    resolvable at another site by writing their records there too. The hub is where a run finds the other sites'
    servers, exactly as it finds their subnets.

    The zone is recorded because one hub serves every lab that joins it. A server registered for another lab's
    domain is a master of a zone this lab has no records in, so writing to it would put this lab's names on a
    server no node of it ever queries — see list_dns_servers().
    """
    # Positional, so the private address can only follow a domain: a site registered without one keeps three
    # fields and is read as having no private address.
    recorded = " ".join(part for part in (site_name, dns_ip, mydomain, private_ip if mydomain else "") if part)

    def replaces(fields):
        # A line of this site that names no domain cannot be told apart from the one being written, and left in
        # place it would be read as every other lab's server (see list_dns_servers()).
        return fields[0] == site_name and (len(fields) < 3 or fields[2] == mydomain)

    _update_registry(hub_host, _DNS_REGISTRY_PATH, lambda lines: _upsert(lines, recorded, replaces))


# The result of probing a site DNS server's private address, by address, so a run with many nodes probes each
# server once rather than once per node. A failure is cached too: a route that is not there does not appear
# mid-run.
_private_dns_reachable = {}


def _preferred_dns_address(site_name, public_ip, private_ip, mydomain=""):
    """
    Which address to write a site's records through: the private one when this machine can reach it, keeping the
    traffic on the overlay, and the public one otherwise.

    Both come from this host's own copy of the zone where it holds a record for that site's DNS VM, whose name the
    site already determines (dns_vm_name_for_site()): the site view's file gives the private address and the
    external view's the public one, both read locally with no query to anyone. The addresses the registry recorded
    are the fallback, for a reader holding no copy of that zone and for the first run, before the record exists.
    Reading the zone is what keeps this right when a server's address changed and nothing has re-registered it.

    Reachability is SSH answering, because writing a record IS an SSH call (libs/services.py's add_to_dns). It is
    probed once per address per run.
    """
    short = dns_vm_name_for_site(site_name)
    if short and mydomain:
        public_ip = _zone_address(dns_zone.forward_file(mydomain), short) or public_ip
        private_ip = _zone_address(dns_zone.site_file(mydomain, site_name), short) or private_ip
    if not private_ip or private_ip == public_ip:
        return public_ip
    if private_ip not in _private_dns_reachable:
        _private_dns_reachable[private_ip] = ssh_run(private_ip, "true", check=False).returncode == 0
        if not _private_dns_reachable[private_ip]:
            log("- site '{}': its DNS server's private address {} is not reachable from here, so its records go "
                "to {} instead".format(site_name, private_ip, public_ip))
    return private_ip if _private_dns_reachable[private_ip] else public_ip


def list_dns_servers(hub_host, exclude_site=None, mydomain=""):
    """
    Returns [(site_name, dns_ip), ...] for the sites whose DNS server this lab's records belong on: every site that
    registered one, excluding `exclude_site` (the caller's own, whose server the local write already reached) and
    excluding any registered for a domain other than `mydomain`.

    A site holds one line per domain its server is a master of, so one of them is chosen: the line naming
    `mydomain`, else a line naming no domain at all. One entry per site is returned either way.

    A line with no domain predates that field. It is included rather than dropped, because excluding it would stop
    an existing overlay resolving across sites until every site had run again, and register_dns_server() replaces
    such a line as each site is next used.
    """
    ssh_run(hub_host, "mkdir -p {d} && touch {f}".format(
        d=shlex.quote(_WG_KEY_DIR), f=shlex.quote(_DNS_REGISTRY_PATH)))
    raw = ssh_output(hub_host, "cat {}".format(shlex.quote(_DNS_REGISTRY_PATH)))
    # Grouped in the order the file lists each site, so the result does not depend on how a dict happens to order
    # its keys, and the first line of an equally good pair wins.
    order, by_site = [], {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0] == exclude_site:
            continue
        if parts[0] not in by_site:
            order.append(parts[0])
        by_site.setdefault(parts[0], []).append(parts)
    out = []
    for site in order:
        lines = by_site[site]
        # A line naming this lab's domain beats one naming none, so a site that carries both is written through
        # the server its own domain is recorded against.
        matching = [p for p in lines if len(p) > 2 and p[2] == mydomain] if mydomain else []
        legacy = [p for p in lines if len(p) < 3]
        chosen = (matching or legacy or [None])[0]
        if chosen is None:
            log("- site '{}' serves domain(s) {}, not '{}': its DNS server is left out of this lab's "
                "records".format(site, ", ".join(sorted({p[2] for p in lines if len(p) > 2})), mydomain))
            continue
        if len(chosen) < 3:
            warn("- site '{}' registered its DNS server before the domain was recorded: including it for "
                 "'{}', which is wrong if it serves another lab".format(site, mydomain or "this lab"))
        out.append((site, _preferred_dns_address(site, chosen[1], chosen[3] if len(chosen) > 3 else "",
                                                 mydomain=mydomain)))
    return out


def existing_hub_host(config, vm_img_loc=None, iso_loc=None, lab_setup_path=None):
    """
    The overlay hub's address when a hub already exists, and "" otherwise. Creates nothing.

    ensure_overlay_hub() is the provisioning path and builds the hub when it is missing, which is exactly wrong for
    a teardown: destroying a lab must not bring an overlay hub into being. This looks the hub VM up in the account
    OVERLAY_HUB_ACCOUNT names and answers "" for every reason a teardown should simply skip its overlay cleanup:
    no hub account configured, no hub VM, or no address on it.
    """
    account = (config or {}).get("OVERLAY_HUB_ACCOUNT")
    if not account:
        return ""
    try:
        hub_backend, hub_backend_name = backends.get_backend_for_account(
            account, config, vm_img_loc=vm_img_loc, iso_loc=iso_loc, lab_setup_path=lab_setup_path)
        vm_name = hub_vm_name(hub_backend_name, getattr(hub_backend, "account", ""))
        if not hub_backend.vm_exists(vm_name):
            return ""
        return hub_backend.get_ip(vm_name) or ""
    except (SystemExit, RuntimeError, OSError) as error:
        warn("- The overlay hub in account '{}' could not be looked up, so this lab's overlay registrations are "
             "left as they are: {}".format(account, error))
        return ""


def forget_dns_server(hub_host, site_name, mydomain):
    """
    Drop the (`site_name`, `mydomain`) line from the hub's DNS registry, for a lab that has been destroyed.
    Returns whether a line was removed.

    Keyed per (site, domain), a line is no longer replaced by the next lab to run on that site, so a destroyed
    lab's line would stay for ever and have every reconciliation try to reach that server for a zone nobody holds.
    forget_site() still removes every line of a site being retired, which is a different thing: that site's server
    is going away, not one lab's zone on it.
    """
    if not mydomain:
        return False
    dropped = []

    def drop(lines):
        dropped[:] = [line for line in lines if line.split()[:1] == [site_name] and line.split()[2:3] == [mydomain]]
        return [line for line in lines if line not in dropped]

    _update_registry(hub_host, _DNS_REGISTRY_PATH, drop)
    if not dropped:
        return False
    log("- Site '{}' no longer serves '{}' on the overlay hub: that lab's line was removed".format(
        site_name, mydomain))
    return True


def dns_servers(hub_host, mydomain):
    """
    The other sites' DNS servers for `mydomain`, as (site name, address), which are the remote masters of that
    zone a reconciliation has to reach.

    This node's own addresses are left out: it is a master of the zone itself, reached as the local server rather
    than over SSH, so listing it as a remote one would have it compared against itself.
    """
    own = ipalloc.local_ips()
    return [(site_name, dns_ip) for site_name, dns_ip in list_dns_servers(hub_host, mydomain=mydomain)
            if dns_ip not in own]


def refresh_routes(hub_host, only_site=None):
    """
    Re-push the overlay routes of every node the hub knows about, so a node provisioned before another site joined
    learns that site's subnet, and a node still holding a retired site's subnet forgets it.

    ensure_route_via_site_gateway() rewrites the whole route script, so re-running it with the sites that exist now
    is both the way a route is added and the way one is removed. A node that cannot be reached is reported and
    skipped: it will pick the routes up at its own next provisioning run anyway.

    Returns (refreshed, unreachable) as counts.
    """
    nodes = list_nodes(hub_host, site_name=only_site)
    if not nodes:
        return 0, 0
    sites = {name: cidr for name, cidr in list_other_sites(hub_host)}
    refreshed = unreachable = 0
    for site_name, node_host, gateway_lan_ip in nodes:
        remote = [cidr for name, cidr in sites.items() if name != site_name]
        if ssh_run(node_host, "true", check=False).returncode != 0:
            warn("- Overlay routes not refreshed on '{}' (unreachable); its next provisioning run will "
                 "do it".format(node_host))
            unreachable += 1
            continue
        if remote:
            ensure_route_via_site_gateway(node_host, gateway_lan_ip, remote)
        else:
            # The last other site is gone: the node keeps no overlay route at all.
            ssh_run(node_host, "systemctl disable --now lab-overlay-routes.service 2>/dev/null; rm -f {} {}".format(
                shlex.quote(_ROUTES_SCRIPT_PATH), shlex.quote(_ROUTES_UNIT_PATH)), check=False)
            log("- Removed the overlay routes of '{}': no other site is left".format(node_host))
        refreshed += 1
    return refreshed, unreachable


def retire_site(hub_host, site_name):
    """
    Take `site_name` out of the overlay: its gateway stops being a peer of the hub, the hub stops routing its subnet,
    its lines go from the site, allocation and node registries, and every node still routing toward it is refreshed
    so the route goes away.

    The site's own VMs are not touched. Destroying them is destroy_lab's job, and a site is retired exactly when its
    lab is gone, so this is about the shared hub rather than the lab.

    Returns the site's CIDR, or "" when the hub had no such site.
    """
    sites = dict(list_other_sites(hub_host))
    site_cidr = sites.get(site_name, "")
    if not site_cidr:
        warn("- The overlay hub has no site '{}' to retire".format(site_name))
        return ""

    remove_peer_from_hub(hub_host, site_name)
    ssh_run(hub_host, "ip route del {} dev wg0 2>/dev/null || true".format(shlex.quote(site_cidr)), check=False)

    for path in (_SITE_REGISTRY_PATH, _ALLOC_PATH, _NODE_REGISTRY_PATH, _DNS_REGISTRY_PATH):
        _drop_lines(hub_host, path, lambda fields: fields[:1] == [site_name])

    refreshed, unreachable = refresh_routes(hub_host)
    log("- Retired overlay site '{}' ({}): peer and hub route removed, registries cleaned, {} node(s) "
        "re-routed, {} unreachable".format(site_name, site_cidr, refreshed, unreachable))
    return site_cidr

def ensure_overlay_hub_ready(hub_host, wg_port=DEFAULT_WG_PORT, overlay_cidr=DEFAULT_OVERLAY_CIDR,
                              site_name=None, site_cidr=None):
    """
    Idempotently initializes a WireGuard hub ON an ALREADY-REACHABLE host.
    Installs wireguard-tools, generates a keypair if needed, writes
    wg0.conf (hub side — no [Peer] blocks yet, those get appended by
    add_peer_to_hub() as site gateways join), enables IPv4 forwarding,
    brings wg0 up.

    If `site_name`/`site_cidr` are given, ALSO registers the hub's own
    site (its account's real subnet) in the site registry — the hub is a
    site gateway too, for its own account's nodes, same as every spoke;
    this is what lets a spoke route traffic to the hub-account's real
    nodes, not just to the hub's own admin address. Callers should also
    call backend.disable_source_dest_check() on the hub's own cloud
    instance (AWS-specific today) — not done here, since this function is
    cloud-account-agnostic on purpose.

    Returns (hub_overlay_ip, hub_pubkey).
    """
    ensure_wg_installed(hub_host)

    net = ipaddress.ip_network(overlay_cidr)
    hub_overlay_ip = str(net[1])

    conf_exists = ssh_run(hub_host, "test -f {}".format(shlex.quote(_WG_CONF_PATH)), check=False).returncode == 0
    if not conf_exists:
        privkey, _ = generate_wg_keypair(hub_host)
        conf = _render_hub_config(privkey, wg_port, hub_overlay_ip, overlay_cidr)
        ssh_run(hub_host, _locked("test -f {f} || {{ umask 077; cat > {f}; }}".format(
            f=shlex.quote(_WG_CONF_PATH))), input_text=conf)
        ssh_run(hub_host, "sysctl -w net.ipv4.ip_forward=1")
        ssh_run(hub_host, "grep -qxF 'net.ipv4.ip_forward=1' /etc/sysctl.conf || "
                           "echo 'net.ipv4.ip_forward=1' >> /etc/sysctl.conf")
        ssh_run(hub_host, "systemctl enable --now wg-quick@wg0")
        log("- Overlay hub initialized on {} (wg0 up, ip_forward enabled)".format(hub_host))
    else:
        # Already configured on a prior run — just make sure it's actually up (idempotent no-op
        # if it already is; `wg-quick up` on an already-up interface exits non-zero, so this only
        # brings it up when it's genuinely down, e.g. after a reboot without the enabled unit
        # having caught on yet).
        already_up = ssh_run(hub_host, "wg show wg0", check=False).returncode == 0
        if not already_up:
            ssh_run(hub_host, "systemctl enable --now wg-quick@wg0")
            log("- Overlay hub on {} was configured but not running — brought wg0 up".format(hub_host))

    hub_pubkey = ssh_output(hub_host, "cat {}".format(shlex.quote(_WG_PUBKEY_PATH)))

    if site_name and site_cidr:
        _register_site(hub_host, site_name, site_cidr)

    return hub_overlay_ip, hub_pubkey


def ensure_overlay_hub(backend, backend_name, iso_image, lab_setup_path, root_ssh_key,
                        wg_port=DEFAULT_WG_PORT, overlay_cidr=DEFAULT_OVERLAY_CIDR):
    """
    Idempotently ensures a cloud "overlay hub" VM exists on `backend` and
    is running as this lab's WireGuard hub. Mirrors
    backends.ensure_cloud_dns_vm()'s own reuse-or-create convention
    exactly (fixed name — see hub_vm_name() — same SOURCE_IMAGE the calling
    lab already configured, smallest instance size, and a real cloud-init
    user-data — see _create_gateway_vm()): this genuinely is "the
    automation VM's BIND role, transplanted into a cloud", the same move
    applied to routing instead of DNS (see TODO).

    Opens UDP/wg_port via the existing open_ports create_vm() kwarg (the
    same mechanism AWSBackend uses for a node's open_ports — see
    AWSBackend._ensure_security_group_access()) — the hub is the only
    gateway that needs an INBOUND port open; every spoke gateway connects
    OUT to it (see ensure_site_gateway_vm(), which does not open a port).

    Reuse and creation are serialised per backend and account with
    backends.shared_resource_lock(), so a --parallel run creates one hub
    however many nodes ask for it at the same time. An existing hub that
    the provider reports as powered off is started again first
    (backends.start_if_stopped()), since that is the normal state after
    scripts/vm_power.py powered the lab down.

    Returns (hub_public_ip, hub_overlay_ip, hub_pubkey). Does NOT register
    the hub's own site — call ensure_overlay_hub_ready() again (or rely on
    the one this function already made, it's idempotent) with
    site_name/site_cidr for that, and disable_source_dest_check()
    separately.
    """
    acct = getattr(backend, "account", "") or ""
    vm_name = hub_vm_name(backend_name, acct)

    with backends.shared_resource_lock(backend, "overlay"):
        if backend.vm_exists(vm_name):
            # A powered-off hub is started before its address is read: a provider that released its public address
            # on stop hands back a different one, so an address read first would be the old one.
            backends.start_if_stopped(backend, backend_name, vm_name, "overlay hub VM")
            hub_public_ip = backend.get_ip(vm_name)
            if not hub_public_ip:
                die("overlay hub VM '{}' exists on backend '{}' but reported no IP — check it "
                    "manually before retrying".format(vm_name, backend_name))
            log("- Reusing existing overlay hub VM \"{}\" ({})".format(vm_name, hub_public_ip))
        else:
            hub_public_ip = _create_gateway_vm(backend, backend_name, vm_name, iso_image, lab_setup_path,
                                               root_ssh_key, open_ports=["{}/udp".format(wg_port)])

        # The hub's address is the Endpoint in every spoke's WireGuard config, so a hub that comes back from a
        # stop on a different address drops every site's tunnel until each config is rewritten. It is reserved
        # whatever any lab definition says (backends.ensure_infra_address()).
        hub_public_ip = backends.ensure_infra_address(backend, vm_name, "overlay hub VM") or hub_public_ip

        hub_overlay_ip, hub_pubkey = ensure_overlay_hub_ready(hub_public_ip, wg_port=wg_port,
                                                              overlay_cidr=overlay_cidr)
    return hub_public_ip, hub_overlay_ip, hub_pubkey


def ensure_site_gateway_vm(backend, backend_name, iso_image, lab_setup_path, root_ssh_key):
    """
    Create or reuse a small, dedicated gateway VM for a cloud account that is not the hub's own account. The VM has the fixed name
    hub_vm_name() and the smallest instance size, and later calls reuse it. No inbound port is opened. A spoke gateway connects only
    outward to the hub, and PersistentKeepalive handles NAT traversal.

    The function returns the VM's IP, public or private as the provider reports it. Only SSH reachability from the automation node is
    needed.

    Reuse and creation are serialised per backend and account with backends.shared_resource_lock(), so a --parallel
    run creates one gateway however many nodes ask for it at the same time. An existing gateway that the provider
    reports as powered off is started again first (backends.start_if_stopped()).
    """
    acct = getattr(backend, "account", "") or ""
    vm_name = hub_vm_name(backend_name, acct)

    with backends.shared_resource_lock(backend, "overlay"):
        if backend.vm_exists(vm_name):
            # Started before its address is read, for the reason given in ensure_overlay_hub().
            backends.start_if_stopped(backend, backend_name, vm_name, "overlay site gateway VM")
            ip = backend.get_ip(vm_name)
            if not ip:
                die("site gateway VM '{}' exists on backend '{}' but reported no IP — check it "
                    "manually before retrying".format(vm_name, backend_name))
            log("- Reusing existing site gateway VM \"{}\" ({})".format(vm_name, ip))
            return backends.ensure_infra_address(backend, vm_name, "site gateway VM") or ip

        ip = _create_gateway_vm(backend, backend_name, vm_name, iso_image, lab_setup_path, root_ssh_key)
        return backends.ensure_infra_address(backend, vm_name, "site gateway VM") or ip


def ensure_overlay_site_gateway(site_name, gateway_host, hub_host, hub_pubkey, hub_wg_port,
                                 site_cidr, overlay_cidr=DEFAULT_OVERLAY_CIDR):
    """
    Idempotently makes `gateway_host` the WireGuard SITE GATEWAY for
    `site_name`, advertising `site_cidr` (that site's real subnet) to the
    hub — real site-to-site routing, not per-node overlay membership (see
    module docstring for why this replaced the original per-node design).

    Installs wireguard-tools, generates (or reuses) its own keypair,
    allocates itself a stable overlay ADMIN IP (tracked on the hub — see
    _allocate_overlay_ip(), keyed by site_name), registers its own site
    (_register_site()) and fetches every OTHER currently-known site so its
    own [Peer] AllowedIPs-from-hub covers all of them (refreshed on every
    call — see the module docstring's "not retroactive" caveat), writes
    wg0.conf, brings the interface up, enables IPv4 forwarding on itself
    (it now forwards for its own site's other nodes), and registers itself
    as a peer on the hub with AllowedIPs = its own overlay admin /32 PLUS
    its real site_cidr.

    Idempotent end to end — a re-run on an already-set-up gateway reuses
    its existing key/admin-IP and just refreshes routing knowledge.

    Returns the gateway's own overlay admin IP (rarely needed by callers —
    what matters is that site_cidr is now reachable through the tunnel).
    """
    ensure_wg_installed(gateway_host)
    privkey, pubkey = generate_wg_keypair(gateway_host)
    gateway_overlay_ip = _allocate_overlay_ip(hub_host, site_name, overlay_cidr)

    _register_site(hub_host, site_name, site_cidr)
    other_sites = list_other_sites(hub_host, exclude_site_name=site_name)
    allowed_ips = [overlay_cidr] + [cidr for _, cidr in other_sites]

    conf = _render_spoke_config(privkey, gateway_overlay_ip, overlay_cidr, ",".join(allowed_ips),
                                 hub_pubkey, hub_host, hub_wg_port)
    ssh_run(gateway_host, "mkdir -p {d} && cat > {f} && chmod 600 {f}".format(
        d=shlex.quote(_WG_KEY_DIR), f=shlex.quote(_WG_CONF_PATH)), input_text=conf)

    already_up = ssh_run(gateway_host, "wg show wg0", check=False).returncode == 0
    if already_up:
        # Config may have changed (new remote sites, hub recreated, ...) — reload rather than
        # assume the running interface still matches the file on disk.
        ssh_run(gateway_host, "wg-quick down wg0 2>/dev/null; wg-quick up wg0")
    else:
        ssh_run(gateway_host, "systemctl enable --now wg-quick@wg0")

    ssh_run(gateway_host, "sysctl -w net.ipv4.ip_forward=1")
    ssh_run(gateway_host, "grep -qxF 'net.ipv4.ip_forward=1' /etc/sysctl.conf || "
                           "echo 'net.ipv4.ip_forward=1' >> /etc/sysctl.conf")

    add_peer_to_hub(hub_host, site_name, pubkey, ["{}/32".format(gateway_overlay_ip), site_cidr])
    log("- Site '{}' gateway ({}) joined the overlay as {}, advertising {}".format(
        site_name, gateway_host, gateway_overlay_ip, site_cidr))
    return gateway_overlay_ip


def ensure_route_via_site_gateway(node_host, gateway_lan_ip, remote_cidrs):
    """
    Pushes a plain, PERSISTENT IP route on `node_host` (an ordinary lab
    node — never itself a WireGuard peer) for each CIDR in `remote_cidrs`,
    via `gateway_lan_ip` (its own site's gateway, reachable directly on
    the local subnet/bridge). This is the literal "local route on each
    host pointing at their local automation VM" — see module docstring.

    Persistence is a small systemd oneshot unit (ExecStart runs a plain
    `ip route replace` script) rather than any distro-specific network
    config file syntax (wicked ifroute- / NetworkManager / netplan /
    systemd-networkd all differ) — every OS image this project targets
    already has systemd, and `ip route replace` is idempotent on its own,
    so the unit is safe to re-run on every boot unconditionally.

    No-op if `remote_cidrs` is empty (nothing to route yet — e.g. this is
    the very first node at the very first site).
    """
    if not remote_cidrs:
        return
    lines = ["#!/bin/sh"] + [
        "ip route replace {} via {}".format(cidr, gateway_lan_ip) for cidr in remote_cidrs
    ]
    script = "\n".join(lines) + "\n"
    ssh_run(node_host, "cat > {f} && chmod 755 {f}".format(f=shlex.quote(_ROUTES_SCRIPT_PATH)),
            input_text=script)

    unit = (
        "[Unit]\n"
        "Description=lab-in-a-box overlay routes\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "ExecStart={script}\n"
        "RemainAfterExit=yes\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    ).format(script=_ROUTES_SCRIPT_PATH)
    ssh_run(node_host, "cat > {}".format(shlex.quote(_ROUTES_UNIT_PATH)), input_text=unit)
    ssh_run(node_host, "systemctl daemon-reload && systemctl enable --now lab-overlay-routes.service")
    log("- Routed {} via local site gateway {} on {}".format(
        ", ".join(remote_cidrs), gateway_lan_ip, node_host))
