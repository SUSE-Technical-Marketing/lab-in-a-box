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

import base64
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import aws_catalog
import cloud_images
import image_catalogue
import image_discovery
import locations
import cloud_prices
import dns_zone
import ipalloc
import netinstall
import primary
import provisioning
import services
import suse_catalogue
from lab_creation import (
    _RED, _YELLOW, _RESET,
    _empty,
    log, die,
    ssh_run, run_libvirt_tool,
    resolve_install_type, setup_salt,
    resolve_kvm_host, locate_kvm_host,
    ensure_iso_install_tree,
)
import lab_creation as _lc


def _read_conflict_confirmation():
    """
    Reads the y/N answer for a MAC-conflict prompt from the controlling TTY.
    Factored out of _check_or_generate_mac() so tests can monkeypatch it
    without needing a real /dev/tty (matches this codebase's own convention
    of reassigning a module-level name to fake something un-mockable
    otherwise — see e.g. lc.subprocess.run in the test suite).
    """
    with open("/dev/tty") as tty:
        return tty.readline().strip()


def _parse_sku_table(raw, config_key):
    """
    Parses the optional config-file override of a cloud backend's fixed (name, cores, mem_gb)
    sizing table. Format: "name:cores:mem_gb,name:cores:mem_gb,..." (e.g. "t3.medium:2:4,t3.large:2:8").
    Returns None when `raw` is empty or unset, so the caller keeps its built-in table. Otherwise returns
    the parsed list of (name, cores, mem_gb) tuples. That list replaces the built-in table entirely: it
    is a full override, not a merge, so an entry added this way must repeat the entries still wanted.

    Dies with a message that names the config key and the malformed entry on any parse error, rather
    than falling back silently or failing later with a KeyError or ValueError inside _pick_*().
    """
    if not raw:
        return None
    table = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) != 3:
            die("{} entry '{}' is invalid — expected \"name:cores:mem_gb\" (e.g. "
                "\"t3.medium:2:4\")".format(config_key, entry))
        name, cores_s, mem_s = parts
        try:
            cores = int(cores_s)
            mem_gb = float(mem_s)
        except ValueError:
            die("{} entry '{}' has a non-numeric cores/mem_gb field — expected "
                "\"name:cores:mem_gb\" (e.g. \"t3.medium:2:4\")".format(config_key, entry))
        table.append((name, cores, mem_gb))
    if not table:
        die("{} is set but contains no valid entries".format(config_key))
    return table


def _poll_for_ip(fetch_fn, vm_name, timeout=180, interval=5):
    """
    Shared polling loop for a cloud backend's create_vm(): repeatedly calls fetch_fn() (a
    zero-arg closure, typically a bound get_ip(vm_name)) until it returns a real IP, or dies with
    a clear message once `timeout` seconds have passed. Plain time.sleep() polling, matching this
    codebase's own established convention (see check_ssh_conn() in lab_creation.py) — no
    cancellation token needed here, unlike rodeo-cli's unrelated convention some contributors may
    know from that other project.
    """
    waited = 0
    while waited < timeout:
        ip = fetch_fn()
        if ip:
            return ip
        time.sleep(interval)
        waited += interval
    die("timed out after {}s waiting for '{}' to be assigned a real IP address".format(timeout, vm_name))


def _cloud_no_mac(mymac):
    """
    Shared check_or_generate_mac() body for the cloud backends (Hetzner, AWS, GCP, Alibaba,
    Scaleway, UpCloud, OVHcloud, Exoscale). A cloud provider assigns networking itself, so there is no
    MAC address to check, generate, resolve or persist. The function returns the mymac value from the
    lab JSON, or an empty string, with no generation, no conflict check and no definition save. The
    second return value is None, matching HarvesterBackend's libvirt-only network. No cloud create_vm()
    reads its `network` parameter.
    """
    return mymac or "", None


# Serializes MAC generation and conflict resolution across threads. The check in
# _check_or_generate_mac() is not atomic, and an explicit mymac already claimed by
# another VM can prompt on the tty and mutate the shared definition. The lock is held
# for the whole call, so the decision and any resulting definition update form one
# critical section.
_mac_lock = threading.Lock()

# How often a power operation re-reads a VM's state while waiting for it to reach the state asked for
# (LibvirtBackend.stop_vm, HarvesterBackend.stop_vm, scripts/vm_power.py's lab-wide ordering).
POWER_POLL_SECONDS = 3

# How long wait_for_power_state() gives a VM to reach the state asked for before returning its last one.
POWER_WAIT_SECONDS = 300

# Every spelling a backend reports for a VM that is up, and for one that is powered off but still exists and can be
# started again, lowercased and matched as a prefix: "shut off" (libvirt), "Stopped" (Harvester, Alibaba),
# "TERMINATED" (GCP), "SHELVED_OFFLOADED" (OVHcloud), "off" (Hetzner), "ACTIVE"/"Running"/"running"/"stopped".
# Shared, because two unrelated decisions read the same vocabulary: whether a power action has finished
# (scripts/vm_power.py) and whether a VM that exists is merely stopped rather than broken
# (start_if_stopped()).
RUNNING_STATES = ("running", "active")
POWERED_OFF_STATES = ("shut off", "shutoff", "stopped", "off", "terminated", "shelved", "poweroff")


def state_matches(state: str, prefixes) -> bool:
    """True when `state`, as a backend reported it, is one of `prefixes` (lowercased prefix match)."""
    low = (state or "").strip().lower()
    return bool(low) and any(low.startswith(prefix) for prefix in prefixes)


def wait_for_power_state(backend, vm_name: str, prefixes, timeout: int = POWER_WAIT_SECONDS) -> str:
    """
    `vm_name`'s state once it matches one of `prefixes`, or its last state after `timeout` seconds.

    Returns the state rather than raising, so the caller decides whether not arriving is an error: vm_power.py
    reports it per VM, while start_if_stopped() dies on it.
    """
    deadline = time.monotonic() + timeout
    state = backend.vm_state(vm_name)
    while not state_matches(state, prefixes) and time.monotonic() < deadline:
        time.sleep(POWER_POLL_SECONDS)
        state = backend.vm_state(vm_name)
    return state


# The same reason the MAC lock exists: picking an address, recording it in the shared definition and saving it are
# one decision, and two nodes being created at once must not reach the same one.
_ip_lock = threading.Lock()

# Serializes the ensure step for resources shared by every node of one backend and account: the cloud DNS VM, the
# overlay hub and site gateway VM, the security group and the internet gateway. Each is a look-up followed by a
# create with nothing held in between, so N parallel workers otherwise each find it absent and each create one.
# Node creation itself stays parallel: the lock covers only the shared resource, keyed by backend, account and
# resource so two backends do not block each other. Threads in one process are enough (setup_lab.py's --parallel
# is a ThreadPoolExecutor).
_shared_resource_locks = {}
_shared_resource_locks_guard = threading.Lock()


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


def shared_resource_lock(backend, resource: str):
    """The lock guarding `resource` for `backend`'s own account. Created on first use."""
    key = (type(backend).__name__, getattr(backend, "account", ""), resource)
    with _shared_resource_locks_guard:
        return _shared_resource_locks.setdefault(key, threading.Lock())


def guest_primary_address(host: str) -> str:
    """
    The IPv4 address and prefix of `host`'s own primary interface, as "10.0.0.5/20", or "" when it cannot be read.

    Asked of the guest over SSH, so the answer is the same shape on every provider and needs no cloud API. The
    primary interface is the one the guest routes out through, which is the interface a lab node is reached on and
    reaches its peers on, so its address is the node's private address and its prefix is that network's CIDR.

    Used by the backends whose provider does not report either in the instance itself: ScalewayBackend, where
    private_ip is deprecated and reported as null on any instance with routed IP enabled, and ExoscaleBackend and
    UpCloudBackend, where a private address belongs to a private network rather than to the instance.

    Returns "" for an unreachable host, a guest without iproute2, or any answer that is not an IPv4 address WITH a
    prefix, so a caller falls back exactly as it would on a provider that reports nothing. The prefix is required
    rather than defaulted: a bare address parses as a /32, and a /32 advertised to the overlay hub as a site's
    subnet routes that one host and silently nothing else. IPv6 is rejected for the same reason, the overlay
    routing IPv4 subnets.
    """
    cmd = ("dev=$(ip -4 -o route get 1.1.1.1 2>/dev/null | sed -n 's/.* dev \\([^ ]*\\).*/\\1/p'); "
           "[ -n \"$dev\" ] && ip -4 -o addr show dev \"$dev\" | awk '{print $4; exit}'")
    try:
        out = _lc.ssh_run(host, cmd, check=False, capture=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    if "/" not in out:
        return ""
    try:
        ipaddress.IPv4Interface(out)
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, ValueError):
        return ""
    return out


def guest_private_ip(host: str) -> str:
    """`host`'s own address on its primary interface, without the prefix, or "". See guest_primary_address()."""
    return guest_primary_address(host).partition("/")[0]


def guest_subnet_cidr(host: str) -> str:
    """The CIDR of the network on `host`'s primary interface ("10.0.0.0/20"), or "". See guest_primary_address()."""
    addr = guest_primary_address(host)
    if not addr:
        return ""
    return str(ipaddress.IPv4Interface(addr).network)


def _reachable_for_keep(vm_name: str, myip: str) -> bool:
    """
    The part of every backend's vm_is_reusable() after its own state check: True when `vm_name` resolves to `myip` and
    answers on SSH as root. Logs why not otherwise ("will recreate").
    """
    try:
        resolved_ip = socket.gethostbyname(vm_name)
    except OSError:
        resolved_ip = None
    if resolved_ip != myip:
        log("  {}KEEP CHECK{} \"{}{}{}\": IP mismatch (want \"{}\", DNS gives \"{}\") — will recreate".format(
            _YELLOW, _RESET, _RED, vm_name, _RESET, myip, resolved_ip or "none"))
        return False
    return _answers_ssh_for_keep(vm_name, vm_name)


def _cloud_reachable_for_keep(vm_name: str, address) -> bool:
    """
    A cloud backend's vm_is_reusable() after its own state check: True when `address`, the instance's own address as
    its provider reports it, answers on SSH as root. The provider assigns a cloud VM its address, so the lab
    definition has no myip to compare it with, and the automation node need not serve the lab's domain; neither is
    consulted. Logs why not otherwise ("will recreate").
    """
    if not address:
        log("  {}KEEP CHECK{} \"{}{}{}\": its provider reports no address — will recreate".format(
            _YELLOW, _RESET, _RED, vm_name, _RESET))
        return False
    return _answers_ssh_for_keep(vm_name, address)


def _answers_ssh_for_keep(vm_name: str, target: str) -> bool:
    """Whether `target` answers SSH as root, for the keep checks above. Logs "will recreate" for `vm_name` when not."""
    ssh_test = subprocess.run(
        ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
         "root@{}".format(target), "exit 0"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if ssh_test.returncode != 0:
        log("  {}KEEP CHECK{} \"{}{}{}\": SSH not accessible — will recreate".format(_YELLOW, _RESET, _RED, vm_name, _RESET))
        return False
    return True


def static_ip_requested(env) -> bool:
    """
    True when the lab definition asks this node to keep its public address across restarts: static_ip "true" in
    `common` or on the node itself. `env` is a merged variable mapping (lab_creation.load_vm_vars()), which has
    already resolved the per-node value over the common one, so this is the single place the flag is interpreted.
    """
    return str((env or {}).get("static_ip", "")).lower() == "true"


def _cloud_no_ip(myip):
    """
    A cloud backend's check_or_generate_ip(): the provider assigns the address, so there is nothing to allocate and
    an empty myip is not a gap. Returns myip unchanged, exactly as _cloud_no_mac() does for MACs.
    """
    return myip or ""


def _check_or_generate_ip(used_ips, vm_name, myip, definition):
    """
    The address `vm_name` will have, allocating one when the definition gives none.

    `myip` set is used as it is: the lab asked for that address by name, and the preflight already warns when
    something answers on it. `myip` empty is allocated by libs/ipalloc.py from the network the definition already
    describes, deterministically from the node's name, and written into the definition in memory so that everything
    downstream (DNS registration, provisioning files, the node's own configuration) sees one answer. The definition
    is then saved the same way a regenerated MAC is: through primary.save_definition(), a sibling file, never over
    the lab's own source.

    Returns the address, or die()s when the lab has no network to take one from or every address in it is taken.
    """
    if not _empty(myip):
        return myip

    allocated = ipalloc.allocate(vm_name, definition, used=used_ips)
    if not allocated:
        die("No address could be allocated for \"{}{}{}\": set 'myip' on it, or give the lab a 'mygw' and "
            "'mymask' with a free address in that network".format(_RED, vm_name, _RESET))

    definition["nodes"][vm_name]["myip"] = allocated
    output_path = primary.save_definition(definition)
    log("- No IP specified for \"{}{}{}\" — allocated {}; '{}' left untouched, the run's copy is '{}'".format(
        _RED, vm_name, _RESET, allocated, definition.source_path, output_path))
    return allocated


def _check_or_generate_mac(mac_by_domain, vm_name, mymac, definition, bridge, vm_net_model):
    """
    Shared MAC generate/validate/conflict-resolution logic — every backend's
    check_or_generate_mac() calls this with its own {domain: mac} map from
    its own list_used_macs(), so this one implementation isn't duplicated
    per backend. Returns (mymac, network) — the resolved MAC and the
    libvirt-style NETWORK string built from it (bridge=.../mac.address=...
    /model=...; used as-is by LibvirtBackend, ignored by HarvesterBackend,
    which builds its own KubeVirt interface spec instead).

    `definition` is the lab definition, already loaded once by the caller
    (primary.load_definition()) — a LabDefinition, so it already knows its
    own source path and format (see primary.py). This function has no
    business knowing either: it mutates `definition` in place and, on a
    conflict resolved by regenerating the MAC, calls
    primary.save_definition(definition) — which figures out where and in
    what format to write entirely on its own. There is no re-reading of the
    source file anywhere in this function, and no input_file/format
    parameter to thread through for a caller to get wrong.

    Behaviour:
      - mymac empty                              → generate a random locally-
        administered MAC not already in use.
      - mymac set, not in use (or used by this same VM) → use as-is.
      - mymac set, already used by a DIFFERENT VM → prompt on the controlling
        TTY to regenerate; on 'y'/'Y' update definition's nodes.<vm_name>.mymac
        in memory and save it (primary.save_definition — a new sibling file,
        the original source is never overwritten), then continue; on
        anything else, die().
    """
    used_macs = set(mac_by_domain.values())

    if _empty(mymac):
        mymac = _lc._generate_unused_mac(used_macs, vm_name=vm_name)
        log("- No MAC specified for \"{}{}{}\" — generated {}".format(_RED, vm_name, _RESET, mymac))
    else:
        mymac_lower = mymac.lower()
        owner = next((dom for dom, mac in mac_by_domain.items() if mac == mymac_lower), None)

        if owner and owner != vm_name:
            old_mac = mymac
            print("{}WARNING:{} MAC {} is already used by VM '{}'.".format(_YELLOW, _RESET, old_mac, owner),
                  file=sys.stderr)
            print("  Generate a new MAC and update {}? [y/N] ".format(definition.source_path), end="", flush=True)
            answer = _read_conflict_confirmation()
            if re.match(r"^[Yy]$", answer):
                # A conflict is resolved at random: the address derived from this name is the one already taken.
                mymac = _lc._generate_unused_mac(used_macs)
                definition["nodes"][vm_name]["mymac"] = mymac
                output_path = primary.save_definition(definition)
                log("- MAC updated to {} for \"{}{}{}\" — '{}' left untouched; updated copy written "
                    "to '{}' (merge it back by hand to keep this MAC on the next run)".format(
                        mymac, _RED, vm_name, _RESET, definition.source_path, output_path))
            else:
                die("MAC conflict on \"{}{}{}\" ({} owned by '{}') — aborting".format(
                    _RED, vm_name, _RESET, old_mac, owner))
        else:
            log("- MAC {} is available for \"{}{}{}\"".format(mymac, _RED, vm_name, _RESET))

    network = "bridge={},mac.address={},model={}".format(bridge, mymac, vm_net_model or "virtio")
    return mymac, network


def _parse_k8s_cpu(value):
    """Parse a Kubernetes CPU quantity ("500m", "2") into millicores."""
    value = str(value).strip()
    if value.endswith("m"):
        return int(value[:-1])
    return int(float(value) * 1000)


def _parse_k8s_memory(value):
    """Parse a Kubernetes memory quantity ("512Mi", "2Gi", "1024Ki", "2G", bare bytes) into KiB."""
    value = str(value).strip()
    units = {"Ki": 1.0, "Mi": 1024.0, "Gi": 1024.0 ** 2, "Ti": 1024.0 ** 3,
             "K": 1000.0 / 1024, "M": (1000.0 ** 2) / 1024, "G": (1000.0 ** 3) / 1024}
    for suffix in sorted(units, key=len, reverse=True):
        if value.endswith(suffix):
            return int(float(value[:-len(suffix)]) * units[suffix])
    return int(float(value) / 1024)  # bare bytes


def parse_open_ports(ports):
    """[(port, protocol)] from a lab-JSON open_ports list ("443", "69/udp", 8080, ...)."""
    out = []
    for entry in ports or []:
        port_s, _, proto = str(entry).partition("/")
        out.append((int(port_s), (proto or "tcp").lower()))
    return out


def _gce_name(text):
    """A GCE resource name (lowercase letters, digits, '-', starting with a letter)."""
    name = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return ("lab-" + name)[:63].rstrip("-")


class VMBackend(object):
    """Interface every compute backend implements."""

    # The name a lab definition and an account use for this backend ("backend", "cloudtype").
    NAME = ""

    # Name of the cloud account (see resolve_cloud_account()) this instance was
    # built for, or "" for the single default account / a non-cloud backend.
    # Set by get_backend() after resolve(); read by ensure_cloud_dns_vm() so the
    # per-account DNS VM gets a per-account name.
    account = ""

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        """
        Resolve wherever this backend's compute target actually is (a KVM
        host for LibvirtBackend, a kubeconfig/cluster for HarvesterBackend)
        and return a ready instance — the one place backend-specific
        connection/target resolution lives, so get_backend() itself never
        needs to know how a given backend finds its target.
        """
        raise NotImplementedError

    # Whether a VM of this backend can be given nested virtualization, so it can run virtual machines of its own
    # (create_vm()'s nested_virtualization). A backend that leaves this False is refused such a node.
    NESTED_VIRTUALIZATION = False

    # The processor architecture the lab asks for this backend's VM ("x86_64", "arm64"), "" when it names none;
    # get_backend() sets it from VM_ARCH. SIZED_ARCHITECTURES are the ones this backend can choose an instance type
    # for by itself: any other needs the type named in cloud_instance_type (see arch_problems()).
    DEFAULT_ARCH = "x86_64"
    arch = ""
    SIZED_ARCHITECTURES = (DEFAULT_ARCH,)

    # The GPUs the lab asks for this backend's VM (VM_GPU, VM_GPU_MODEL), set by get_backend(). SIZES_GPUS says
    # whether this backend can choose an instance type with them by itself: one that cannot needs the type named
    # in cloud_instance_type (see gpu_problems()).
    gpus = 0
    gpu_model = ""
    SIZES_GPUS = False

    # The class of storage the lab asks for this backend's VM's system disk and its IOPS (VM_DSK_TYPE, VM_DSK_IOPS),
    # set by get_backend(); "" and 0 for the backend's own default. SYSTEM_DISK_CLASSES maps each class this
    # backend can give a system disk to its own name for it; a backend whose system disk comes with the instance
    # type leaves it empty and ignores the two (see disk_class_warnings()).
    disk_type = ""
    disk_iops = 0
    SYSTEM_DISK_CLASSES = {}

    # Whether create_vm() creates the additional empty disks a lab asks for (extra_disks, its data_disks argument)
    # and they are removed with the VM. A backend that leaves this False is refused such a node.
    DATA_DISKS = False

    # The account setting that names where this backend creates its VMs (a region, a zone), "" when it has none, and
    # whether a node's location may name another place than the account's. It may not where the account's network
    # belongs to its place. See placed_config().
    PLACE_SETTING = ""
    PLACE_PER_NODE = False

    def places(self):
        """
        The places (regions, zones, locations) this account's provider offers now, as a list of the provider's own
        names, the form PLACE_SETTING takes. None when the provider has no way to list them. Raises RuntimeError
        when the provider cannot be asked.
        """
        return None

    def create_vm(self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network, **kwargs):
        """
        Create the VM. Cloud backends return the real, reachable IP address assigned to it, as a string, once the
        instance is running. They poll the provider's API or CLI when the create call does not return the address.
        LibvirtBackend and HarvesterBackend return None, because the caller already has a static `myip` from the lab
        JSON. setup_vm.py's provision_vm() uses a non-None return value in place of `myip` for DNS registration.
        """
        raise NotImplementedError

    def get_ip(self, vm_name):
        """
        Return the real IP address of the existing instance named vm_name, or None if it does not exist. Only cloud
        backends implement this. ensure_cloud_dns_vm() uses it to find an existing cloud DNS VM's address on a later run
        without recreating the VM. LibvirtBackend and HarvesterBackend raise NotImplementedError, because their addresses
        are the static `myip` from the lab JSON.
        """
        raise NotImplementedError

    def delete_vm(self, vm_name):
        raise NotImplementedError

    def vm_exists(self, vm_name):
        raise NotImplementedError

    def vm_is_reusable(self, vm_name, mymac, myip):
        raise NotImplementedError

    def reboot_vm(self, vm_name):
        raise NotImplementedError

    def vm_state(self, vm_name):
        """
        Power state of an existing VM, in the provider's own words (e.g. "running", "stopped"), or "not found".
        Backends that do not implement it raise NotImplementedError, and scripts/vm_power.py reports "unsupported".
        """
        raise NotImplementedError

    def start_vm(self, vm_name):
        """Power on an existing, stopped VM (see vm_state)."""
        raise NotImplementedError

    def stop_vm(self, vm_name):
        """Shut down an existing VM without deleting it (see vm_state)."""
        raise NotImplementedError

    def stop_billing_note(self):
        """
        What stopping a VM on this backend does to what it costs, as one sentence for the operator, or "" when the
        question does not arise (a hypervisor of their own). Provider behaviour differs enough that stopping is not
        a saving everywhere, so scripts/vm_power.py prints this with every stop rather than implying one.
        """
        return ""

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        What one VM of this size costs per hour on this backend, as a list of cost lines (libs/cloud_prices.py): its
        compute, its disk where the provider bills that separately from the instance, and its public address where
        that has a price of its own. A price the provider does not give is an unknown line, never an omitted or an
        assumed one. `cloud_instance_type` is the lab's explicit instance type and replaces the size picked from
        vm_cpu and vm_mem_mb. Traffic, snapshots and image licence charges are not part of the answer.

        The default is [], for a hypervisor of the operator's own. Every cloud backend overrides it.
        """
        return []

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """
        What the additional disks (`data_disks`, see data_disks_of()) of one VM cost per hour on this backend, as
        cost lines like hourly_cost()'s, whose other arguments say which VM for a provider that prices a disk with
        its instance. A price the provider does not give is an unknown line.

        The default is [], for a backend that creates no such disks. Every backend with DATA_DISKS overrides it.
        """
        return []

    def open_vm_ports(self, vm_name, ports):
        """
        Make `ports` (a lab-JSON open_ports list such as "443" or "69/udp"; tcp by default) reachable from anywhere
        on an existing VM. The operation is best effort and idempotent. The default does nothing, because libvirt has no
        firewall of its own and the host forwards ports. Cloud backends override it with their own firewall or
        security-group mechanism.
        """
        log("- open_ports: nothing to open on the '{}' backend".format(type(self).__name__))

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        raise NotImplementedError

    def list_used_macs(self):
        raise NotImplementedError

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        raise NotImplementedError

    def list_used_ips(self):
        """
        The addresses this backend can see in use and nothing else can: a set of strings. Empty by default, which
        leaves ipalloc with the definition, the lab DNS, this node's own addresses and its ping gate.
        """
        return set()

    def vm_network(self, bridge):
        """
        {"mygw", "mymask"} of the network a VM attached to host bridge `bridge` lands on, read from the host it runs
        on, or {} when this backend cannot tell (the default: a cloud provider or a cluster assigns the network).
        """
        return {}

    def check_or_generate_ip(self, vm_name, myip, definition):
        """Validate or allocate the address of a VM — see _check_or_generate_ip()."""
        with _ip_lock:
            return _check_or_generate_ip(self.list_used_ips(), vm_name, myip, definition)

    def host_resources(self):
        raise NotImplementedError

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        raise NotImplementedError

    def ensure_ports_open(self, open_ports):
        """
        Best effort: open `open_ports` (same shape as create_vm()'s open_ports argument, e.g. ["51820/udp"], tcp by
        default) for this account's compute, without creating a VM. Used when the overlay hub is an existing host
        (OVERLAY_HUB_HOST), which never goes through create_vm().

        This is the VM-less form of open_vm_ports(), which every cloud backend already implements. It is overridden
        only where a provider's own mechanism is account-wide rather than per instance, so it can run with no VM
        named: AWSBackend and AlibabaBackend, each on the security group their lab's instances share.

        A no-op by default, which is also the correct and final answer on Hetzner Cloud, Scaleway, UpCloud and
        OVHcloud Public Cloud: each accepts inbound traffic unless a firewall the operator set up says otherwise, so
        there is nothing for this project to open (see each one's open_vm_ports() for the same statement). On GCP and
        Exoscale the mechanism is per instance (a firewall rule targeting the VM's tag, a security group attached to
        the VM), so it cannot be applied without a VM name; open_vm_ports() is the entry point there.
        """
        pass

    def get_private_ip(self, vm_name):
        """
        Return the private (internal) IP of the existing instance named vm_name, or None. The overlay's site-gateway
        routing uses it: another node in the same site reaches the gateway through this address, not the public IP.

        Every cloud backend implements it. Where the provider reports the address in the instance itself it is read
        from there; where it does not, the guest is asked over SSH (guest_private_ip()), which is the same answer by
        a route that needs no cloud API.

        Returns None by default, which is right for LibvirtBackend and HarvesterBackend: their address is the static
        `myip` the lab definition already carries.
        """
        return None

    def provider_resolver(self):
        """
        Return the address of this provider's own always-reachable DNS resolver, or "" when it has none.

        The cloud DNS VM resolves through it at first boot (_cloud_dns_vm_user_data()) instead of through whatever
        the network hands out, because the network may hand out the address of a previous, dead DNS VM: the VM would
        then be unable to resolve its package mirror, never install BIND, and never serve, so no replacement could
        ever come up. This address answers whatever the network's own DNS settings say.

        Returns "" by default, which leaves the guest's resolver alone. Only AWSBackend overrides it.
        """
        return ""

    def get_subnet_cidr(self, vm_name=""):
        """
        Return this account's configured subnet CIDR (e.g. "172.31.0.0/20"), or None if the backend has no such concept
        or is not configured with one. A site gateway advertises this CIDR to the overlay hub as the routable subnet that
        other sites reach it through.

        `vm_name` is an existing instance of this account whose own network answers the question, for a provider that
        records the CIDR on the network rather than in the account's configuration. It is optional: a backend
        configured with the subnet directly (AWSBackend's subnet_id) ignores it. A backend that needs it and is not
        given it returns None rather than guessing.

        Returns None by default, for LibvirtBackend and HarvesterBackend: setup_vm.py derives the home site's subnet
        from mygw/mymask in lab_creation.cfg instead.
        """
        return None

    def disable_source_dest_check(self, vm_name):
        """
        Best effort: disable the instance's source/destination check. This is a cloud-provider packet filter that drops
        any packet not addressed to or from the instance's own IP, and it runs below the guest's net.ipv4.ip_forward. A
        gateway that forwards traffic for other nodes needs the check disabled, or the packets are dropped before they
        reach the guest kernel.

        Implemented where the provider has such a filter and exposes a way to turn it off: AWSBackend (EC2's
        SourceDestCheck instance attribute) and GCPBackend (canIpForward, which Compute Engine allows an existing
        instance to change with a refresh).

        A no-op on Hetzner Cloud, Alibaba Cloud ECS, Scaleway, UpCloud, Exoscale and OVHcloud Public Cloud: each
        publishes no such per-instance filter at all (Alibaba's ModifyInstanceAttribute has no field for it, and
        OVHcloud's /cloud API has no port-security or security-group concept anywhere in its schema), so there is
        nothing to disable. If a gateway on one of those providers turns out not to forward, the filter is not what
        this method would have fixed: check the provider's own routing and the guest's net.ipv4.ip_forward first.
        """
        pass

    def allow_internal_traffic(self) -> None:
        """
        Allow all traffic between this backend's own VMs, so a node can reach its site gateway and its kcluster peers.
        No-op by default; AWSBackend adds a security-group rule whose source is the group itself.
        """

    def ensure_stable_address(self, vm_name):
        """
        Reserve this VM's public address with the provider, so stopping and starting it hands back the same one.
        Returns the address in effect afterwards, which may differ from the one before the call, or "" when this
        backend reserves nothing. Idempotent: an address this VM already holds is reused, not replaced.

        Implemented where the provider releases an instance's auto-assigned public address on stop and offers a
        reservation that replaces it: AWSBackend (an Elastic IP), GCPBackend (promoting the address already
        assigned), AlibabaBackend (an EIP) and ScalewayBackend (a flexible IP in place of a dynamic one).

        A no-op on HetznerBackend, UpCloudBackend and OVHcloudBackend, which hold an instance's address for its
        whole lifetime and so have nothing to reserve, and on ExoscaleBackend, whose Elastic IP is an ADDITIONAL
        address the guest has to configure itself rather than a replacement for the instance's own (and a manual
        one does not survive a reboot without further automation). LibvirtBackend and HarvesterBackend address
        their VMs from the lab definition's own `myip`, which never moves.

        Callers must treat a "" return as "this backend keeps its address anyway", not as a failure.
        """
        return ""

    def release_stable_address(self, vm_name):
        """
        Give back the address ensure_stable_address() reserved for `vm_name`, so a destroyed VM leaves no reserved
        address behind to be billed. Best effort and idempotent: a VM that never had one is not an error. Called by
        the delete_vm() of every backend that implements ensure_stable_address(); a no-op by default.
        """

    def opensuse_image(self, arch_suffix: str = "-x86_64") -> str:
        """
        The newest openSUSE Leap image this backend can boot for `arch_suffix` ("-x86_64", "-arm64"), in the form its
        create_vm() takes as iso_image, or "" when the provider publishes none or it cannot be looked up. "" by
        default; AWSBackend overrides it.
        """
        return ""

    def images_supported(self) -> bool:
        """
        Whether this backend can make a reusable image from one of its own VMs (libs/images.py's capture route).
        False by default, which makes a caller install every time rather than fail.
        """
        return False

    def image_import_supported(self) -> bool:
        """
        Whether this backend can import a disk built outside the cloud and register it as a bootable image
        (libs/images.py's import route). False by default, and false for a provider whose API has no such
        operation at all, which is not every provider: Hetzner's /images is read-only and OVHcloud's image
        endpoint is a GET, so on those two a product that can only be delivered as a prebuilt disk cannot be
        delivered that way.
        """
        return False

    def find_image(self, name: str) -> str:
        """
        The id of this backend's own image called `name`, or "" when it has none. Only images this account owns
        are considered: a provider's public catalogue is reached through resolve_image_name() instead.
        """
        return ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        Make an image called `name` from `vm_name`'s own disk and return its id, waiting until the provider
        reports it usable. The VM itself is left as it is.
        """
        die("backend {} cannot make an image from a VM".format(type(self).__name__))

    def import_image(self, name: str, source: str) -> str:
        """
        Register a disk built outside the cloud as an image called `name`, and return its id. `source` is where
        the provider is to read it from, in that provider's own terms: an object-storage location or a URL.
        """
        die("backend {} cannot import a disk as an image".format(type(self).__name__))

    def public_images(self) -> list:
        """
        The operating-system images this backend's provider offers to every account, as {"id", "name", "arch"}:
        `id` is what create_vm() takes as its image, `name` is what the provider calls it, and `arch` is "x86_64",
        "arm64" or "" when the provider does not say. libs/image_discovery.py matches catalogue products against
        them. [] by default, for a backend that has no public catalogue; raises RuntimeError when the provider
        cannot be asked.
        """
        return []

    def resolve_image_name(self, name: str, instance_type: str = "") -> str:
        """
        The image `name` as this backend's create_vm() needs it. A product name such as "sles16" becomes the image
        the catalogue (libs/image_catalogue.py) names for this backend, so a lab can ask for an operating system
        instead of carrying an ID that goes stale and silently becomes a different image. A product the catalogue
        has no image of for this backend stops the run, with the closest images the provider lists
        (public_images()). Anything that is not a product name is returned unchanged.

        `instance_type` is the provider instance or plan type the VM will run on, for a provider that publishes a
        separate image per processor architecture and has to pick the one that instance can boot.
        """
        target = self.NAME
        arch = self.arch or self.DEFAULT_ARCH
        image = image_catalogue.cloud_image(name, target, arch)
        if image:
            _lc.log("- SOURCE_IMAGE '{}' is {} on {}".format(name, image, target))
            return image
        if image_catalogue.product_key(name) not in image_catalogue.products():
            return name
        try:
            listed = self.public_images()
        except RuntimeError as e:
            die("SOURCE_IMAGE '{}': the image catalogue has no '{}' image for it, and the provider's images could "
                "not be listed: {}".format(name, target, e))
        die("SOURCE_IMAGE '{}': {}".format(name, image_discovery.no_image_message(name, target, arch, listed)))


class LibvirtBackend(VMBackend):
    """
    The default backend. Talks to a libvirt hypervisor over `virsh --connect <virt_srv>` and
    provisions files and images over SSH to `remote_host`. The constructor keeps virt_srv, remote_host,
    vm_img_loc, lab_setup_path and iso_loc as instance state.

    remote_host, iso_loc, vm_img_loc and lab_setup_path are optional. Operations that only need virt_srv
    (delete_vm, reboot_vm, vm_is_reusable, check_or_generate_mac, list_used_macs) do not require them.
    """

    NAME = "libvirt"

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


class HarvesterBackend(VMBackend):
    """
    Provisions guest VMs on an existing, externally managed Harvester cluster instead of a
    KVM/libvirt hypervisor. This backend consumes a cluster that already exists, as LibvirtBackend
    consumes an existing KVM host. It is separate from scripts/install_harvester, which installs
    Harvester components inside an RKE2 or K3s cluster.

    Requirements and limits:
      - config_method="cloud-init" only. Ignition and Combustion have no KubeVirt equivalent.
      - Single cluster. The kubeconfig and namespace come from /etc/lab_creation.cfg
        (HARVESTER_KUBECONFIG and HARVESTER_NAMESPACE), not from per-node lab-JSON fields.
      - The cluster must share the bridge and L2 segment of the automation VM, so the existing DNS and
        BIND logic applies unchanged. This backend does not configure cluster networking.
      - copy_vm_image() does not import an image. The operator imports a VirtualMachineImage named after
        SOURCE_IMAGE beforehand. The backend exits with a clear error if it is missing, rather than creating
        a VM without a boot disk.
      - With HARVESTER_NETWORK set in /etc/lab_creation.cfg, create_vm() attaches the VM to an existing
        Multus NetworkAttachmentDefinition ("<namespace>/<name>", or a bare name in HARVESTER_NAMESPACE).
        The VM then gets a LAN-routable IP, which the DNS and SSH conventions need. The backend exits with a
        clear error if the NAD is missing and never creates one. The physical network (which NIC, which
        VLAN) is a cluster-level decision for the operator. Without HARVESTER_NETWORK the VM uses the pod
        network, and that address is not reachable through the DNS and SSH conventions.

    Resource shapes come from the current Kubernetes and Harvester CRDs. VirtualMachine is kubevirt.io/v1.
    VirtualMachineImage is harvesterhci.io/v1beta1. NetworkAttachmentDefinition is k8s.cni.cncf.io/v1,
    referenced from the VM's networks[] entry through multus.networkName as "<namespace>/<name>". The VM
    interface keeps the bridge binding for both pod and Multus networks. A DataVolume that boots from an
    existing image needs the harvesterhci.io/imageId annotation ("<namespace>/<image-name>") and the
    image's status.storageClassName, which Harvester generates per image ("longhorn-image-<suffix>").
    create_vm() reads that value from the VirtualMachineImage at run time. virtctl start, stop and
    restart control the VM lifecycle.
    """

    NAME = "harvester"

    def __init__(self, kubeconfig, namespace="default", vm_img_loc=None, lab_setup_path=None,
                 network_attachment=None):
        self.kubeconfig = kubeconfig
        self.namespace = namespace
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        # <namespace>/<name> of an existing Multus NetworkAttachmentDefinition
        # (k8s.cni.cncf.io/v1) — see create_vm()'s docstring for why this backend
        # doesn't create one itself. None (the default) preserves the original
        # pod-network behavior — backward compatible, no config change required.
        self.network_attachment = network_attachment

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        kubeconfig = config.get("HARVESTER_KUBECONFIG")
        if not kubeconfig:
            die("backend 'harvester' requires HARVESTER_KUBECONFIG to be set in /etc/lab_creation.cfg "
                "(VM '{}')".format(vm_name))
        namespace = config.get("HARVESTER_NAMESPACE") or "default"
        network_attachment = config.get("HARVESTER_NETWORK") or None
        return cls(kubeconfig, namespace=namespace, vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path,
                   network_attachment=network_attachment)

    def _kubectl(self, *args, **kwargs):
        return subprocess.run(
            ["kubectl", "--kubeconfig", self.kubeconfig, "-n", self.namespace] + list(args), **kwargs)

    def _virtctl(self, *args, **kwargs):
        return subprocess.run(
            ["virtctl", "--kubeconfig", self.kubeconfig, "-n", self.namespace] + list(args), **kwargs)

    @staticmethod
    def _image_name(iso_image):
        """Derive a DNS-1123-safe VirtualMachineImage name from an SOURCE_IMAGE filename."""
        base = Path(iso_image or "").stem
        return re.sub(r"[^a-z0-9-]+", "-", base.lower()).strip("-") or "image"

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("HarvesterBackend only supports config_method=\"cloud-init\" (got '{}') for VM '{}'".format(
                config_method or "<empty>", vm_name))

    def vm_exists(self, vm_name):
        result = self._kubectl("get", "virtualmachine", vm_name,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return result.returncode == 0

    def list_used_macs(self):
        """Returns (vm_names, {vm_name: lowercased_mac}) from every VirtualMachineInstance's
        first interface with a MAC address."""
        result = self._kubectl("get", "vmi", "-o", "json", capture_output=True, text=True)
        if result.returncode != 0:
            return [], {}
        items = json.loads(result.stdout or "{}").get("items", [])
        names = []
        mac_by_name = {}
        for item in items:
            name = item.get("metadata", {}).get("name")
            if not name:
                continue
            names.append(name)
            interfaces = item.get("spec", {}).get("domain", {}).get("devices", {}).get("interfaces", []) or []
            for iface in interfaces:
                mac = iface.get("macAddress")
                if mac:
                    mac_by_name[name] = mac.lower()
                    break
        return names, mac_by_name

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        with _mac_lock:
            _, mac_by_name = self.list_used_macs()
            return _check_or_generate_mac(mac_by_name, vm_name, mymac, definition, bridge, vm_net_model)

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as LibvirtBackend's: True = keep, False = destroy and
        recreate. Checks the VirtualMachine's own printStatus (Running),
        then falls through to the same MAC/DNS/SSH checks."""
        result = self._kubectl("get", "virtualmachine", vm_name,
                                "-o", "jsonpath={.status.printableStatus}",
                                capture_output=True, text=True)
        status = (result.stdout or "").strip()
        if result.returncode != 0 or status != "Running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not Running on the Harvester cluster (status: {}) — "
                "will recreate".format(_YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False

        if not _empty(mymac):
            _, mac_by_name = self.list_used_macs()
            actual_mac = mac_by_name.get(vm_name)
            if mymac.lower() != (actual_mac or "NOT_FOUND"):
                log("  {}KEEP CHECK{} \"{}{}{}\": MAC mismatch (want \"{}\", got \"{}\") — will recreate".format(
                    _YELLOW, _RESET, _RED, vm_name, _RESET, mymac, actual_mac or "none"))
                return False
        return _reachable_for_keep(vm_name, myip)

    def vm_state(self, vm_name):
        """The VirtualMachine's printableStatus ("Running", "Stopped", "Starting", …), or "not found"."""
        result = self._kubectl("get", "virtualmachine", vm_name, "-o",
                                "jsonpath={.status.printableStatus}",
                                capture_output=True, text=True, check=False)
        state = (getattr(result, "stdout", "") or "").strip()
        return state if result.returncode == 0 and state else "not found"

    def start_vm(self, vm_name):
        """Power the VM on through virtctl, as reboot_vm() and delete_vm() drive it."""
        if self.vm_state(vm_name) == "not found":
            die("no Harvester VirtualMachine '{}' — cannot start it".format(vm_name))
        result = self._virtctl("start", vm_name)
        if result.returncode != 0:
            die("virtctl start failed for '{}'".format(vm_name))

    def stop_vm(self, vm_name, timeout=120):
        """
        Stop the VM through virtctl, keeping the VirtualMachine and its volumes, and wait up to `timeout` seconds
        for it to report itself stopped. virtctl's own stop is already a graceful guest shutdown.
        """
        if self.vm_state(vm_name) == "not found":
            die("no Harvester VirtualMachine '{}' — cannot stop it".format(vm_name))
        result = self._virtctl("stop", vm_name)
        if result.returncode != 0:
            die("virtctl stop failed for '{}'".format(vm_name))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.vm_state(vm_name) in ("Stopped", "not found"):
                return
            time.sleep(POWER_POLL_SECONDS)
        log("- '{}' has not reported itself stopped after {}s".format(vm_name, timeout))

    def reboot_vm(self, vm_name):
        result = self._virtctl("restart", vm_name)
        if result.returncode != 0:
            die("virtctl restart failed for '{}'".format(vm_name))

    def delete_vm(self, vm_name):
        """Graceful virtctl stop first (short timeout), then kubectl delete —
        mirrors this project's existing graceful-then-forceful pattern
        (reboot_vm's SSH-first, ACPI-then-hard-reset escalation)."""
        log("Deleting VM '{}'".format(vm_name))
        self._virtctl("stop", vm_name, timeout=30)
        result = self._kubectl("delete", "virtualmachine", vm_name, "--ignore-not-found",
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode != 0:
            die("kubectl delete virtualmachine failed for '{}'".format(vm_name))

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        image_name = self._image_name(iso_image)
        result = self._kubectl("get", "virtualmachineimage", image_name,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode != 0:
            die("Harvester VirtualMachineImage '{}' not found in namespace '{}' — pre-import it "
                "before deploying VM '{}' (HarvesterBackend does not auto-import images)".format(
                    image_name, self.namespace, vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Applies a cloud-init Secret (userdata/networkdata) that create_vm()'s
        VirtualMachine manifest references via BOTH cloudInitNoCloud.secretRef
        (userdata) and cloudInitNoCloud.networkDataSecretRef (networkdata) —
        the cloud-init files themselves are generated the same
        backend-agnostic way as for LibvirtBackend (prepare_cloud_init()),
        just delivered differently."""
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        networkdata_path = base / "{}_network-config".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))

        secret_manifest = {
            "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
            "metadata": {"name": "{}-cloudinit".format(vm_name), "namespace": self.namespace},
            "stringData": {
                "userdata": userdata_path.read_text(),
                "networkdata": networkdata_path.read_text() if networkdata_path.is_file() else "",
            },
        }
        result = self._kubectl("apply", "-f", "-", input=json.dumps(secret_manifest), text=True)
        if result.returncode != 0:
            die("failed to apply cloud-init Secret for '{}'".format(vm_name))

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        image_name = self._image_name(iso_image)

        image_result = self._kubectl("get", "virtualmachineimage", image_name,
                                      "-o", "json", capture_output=True, text=True)
        if image_result.returncode != 0:
            die("Harvester VirtualMachineImage '{}' not found for VM '{}'".format(image_name, vm_name))
        image_status = json.loads(image_result.stdout or "{}").get("status", {}) or {}
        storage_class = image_status.get("storageClassName")
        if not storage_class:
            die("VirtualMachineImage '{}' has no status.storageClassName yet — it may still be "
                "importing; wait for it to become Ready before deploying VM '{}'".format(
                    image_name, vm_name))

        if self.network_attachment:
            nad_namespace, _, nad_name = self.network_attachment.rpartition("/")
            nad_namespace = nad_namespace or self.namespace
            nad_result = self._kubectl("get", "network-attachment-definitions.k8s.cni.cncf.io", nad_name,
                                        "-n", nad_namespace,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if nad_result.returncode != 0:
                die("Harvester NetworkAttachmentDefinition '{}' not found — pre-create it (a VLAN "
                    "network, in Harvester's own terms) before deploying VM '{}' with "
                    "HARVESTER_NETWORK set (HarvesterBackend does not create one itself)".format(
                        self.network_attachment, vm_name))
            vm_network = {"name": "default", "multus": {"networkName": self.network_attachment}}
        else:
            vm_network = {"name": "default", "pod": {}}

        secret_name = "{}-cloudinit".format(vm_name)
        # "bridge" is the KubeVirt interface binding for both pod and Multus networks. Only the
        # networks[] entry above (pod or multus) decides which network the VM gets.
        interface = {"name": "default", "bridge": {}}
        if mymac:
            interface["macAddress"] = mymac

        vm_manifest = {
            "apiVersion": "kubevirt.io/v1",
            "kind": "VirtualMachine",
            "metadata": {"name": vm_name, "namespace": self.namespace},
            "spec": {
                "running": True,
                "dataVolumeTemplates": [{
                    "metadata": {
                        "name": "{}-rootdisk".format(vm_name),
                        "annotations": {"harvesterhci.io/imageId": "{}/{}".format(self.namespace, image_name)},
                    },
                    "spec": {
                        "pvc": {
                            "accessModes": ["ReadWriteMany"],
                            "volumeMode": "Block",
                            "storageClassName": storage_class,
                            "resources": {"requests": {"storage": "{}Gi".format(vm_dsk_gb)}},
                        },
                        # A Harvester VirtualMachineImage import does not create a clonable PVC. The image is
                        # stored as a Longhorn BackingImage instead. The per-image storageClassName is backed by
                        # that BackingImage, so a source.blank PVC provisioned under it comes up pre-populated
                        # with the image content through Longhorn's CSI driver. source.pvc would need a PVC of the
                        # same name, which does not exist.
                        "source": {"blank": {}},
                    },
                }],
                "template": {
                    "metadata": {"labels": {"kubevirt.io/vm": vm_name}},
                    "spec": {
                        "domain": {
                            "cpu": {"cores": int(vm_cpu)},
                            # KubeVirt requires memory.guest or resources.limits.memory; requests alone are rejected.
                            # limits and requests are set to the same value, the memory the VM is sized for.
                            "resources": {"requests": {"memory": "{}Mi".format(vm_mem)},
                                          "limits": {"memory": "{}Mi".format(vm_mem)}},
                            "devices": {
                                "disks": [
                                    {"name": "rootdisk", "disk": {"bus": "virtio"}},
                                    {"name": "cloudinitdisk", "disk": {"bus": "virtio"}},
                                ],
                                "interfaces": [interface],
                            },
                        },
                        "networks": [vm_network],
                        "volumes": [
                            {"name": "rootdisk", "dataVolume": {"name": "{}-rootdisk".format(vm_name)}},
                            # cloudInitNoCloud reads networkdata only from networkDataSecretRef, not from the
                            # 'networkdata' key inside secretRef's target. Both fields point at the same Secret, which
                            # push_provisioning_files() populates with both keys. Without networkDataSecretRef,
                            # cloud-init falls back to DHCP on every detected interface.
                            {"name": "cloudinitdisk", "cloudInitNoCloud": {
                                "secretRef": {"name": secret_name},
                                "networkDataSecretRef": {"name": secret_name},
                            }},
                        ],
                    },
                },
            },
        }

        log("Creating VM '{}' on Harvester".format(vm_name))
        result = self._kubectl("apply", "-f", "-", input=json.dumps(vm_manifest), text=True)
        if result.returncode != 0:
            die("kubectl apply failed for VirtualMachine '{}'".format(vm_name))

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking
        logic: allocatable capacity (kubectl get nodes) minus current usage
        (kubectl top nodes, needs metrics-server), summed across the
        cluster. free_disk_mb has no cluster-wide equivalent via kubectl
        alone — returns 0 (never disqualifies a Harvester target on disk)
        until a real cluster is available to wire up Harvester's own
        storage-capacity API instead.
        """
        nodes_result = self._kubectl("get", "nodes", "-o", "json", capture_output=True, text=True)
        if nodes_result.returncode != 0:
            raise RuntimeError("kubectl get nodes failed: {}".format(nodes_result.stderr))
        nodes = json.loads(nodes_result.stdout or "{}").get("items", [])

        total_cpu_m = 0
        total_mem_ki = 0
        for n in nodes:
            alloc = n.get("status", {}).get("allocatable", {})
            total_cpu_m += _parse_k8s_cpu(alloc.get("cpu", "0"))
            total_mem_ki += _parse_k8s_memory(alloc.get("memory", "0Ki"))

        used_cpu_m = 0
        used_mem_ki = 0
        top_result = self._kubectl("top", "nodes", "--no-headers", capture_output=True, text=True)
        if top_result.returncode == 0:
            for line in top_result.stdout.splitlines():
                fields = line.split()
                if len(fields) >= 5:
                    used_cpu_m += _parse_k8s_cpu(fields[1])
                    used_mem_ki += _parse_k8s_memory(fields[3])

        free_cpu = max((total_cpu_m - used_cpu_m) // 1000, 0)
        free_mem_mb = max((total_mem_ki - used_mem_ki) // 1024, 0)
        free_disk_mb = 0
        return free_cpu, free_mem_mb, free_disk_mb


class HetznerBackend(VMBackend):
    """
    Talks to the Hetzner Cloud API (https://api.hetzner.cloud/v1) directly over HTTPS from wherever
    this code runs. Hetzner's API is the hypervisor, so there is no separate host to SSH into or
    kubectl. Auth: a Hetzner Cloud API token (HETZNER_TOKEN in lab_creation.cfg), scoped to one Hetzner
    Cloud project. The project is the boundary where the VMs live, as HARVESTER_NAMESPACE is for
    Harvester. The backend uses the stdlib urllib, like the other HTTP backends.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this
    backend only consumes them:

      - config_method: only "cloud-init". Hetzner takes a `user_data` field at server creation, the same
        mechanism HarvesterBackend uses. Ignition and Combustion are not supported.
      - SOURCE_IMAGE: Hetzner has no upload for arbitrary qcow2 or ISO files. SOURCE_IMAGE is either a curated
        system image name (e.g. "ubuntu-24.04") or the numeric ID of a private snapshot the operator
        created beforehand. It is never a qcow2 filename. The backend does not create or upload images.
      - vm_cpu and vm_mem: Hetzner sells fixed (cpu, memory) server_type SKUs (cx22, cx32, cpx31, ...)
        and no custom sizes. create_vm() picks the smallest server_type whose cores and memory meet or
        exceed the request. No new per-node instance-type field is added.
      - vm_dsk_gb: each server_type has a fixed local disk bundled with it, and it cannot be resized at
        creation. The backend does not attach a separate Volume to make up the difference. It exits with a
        clear error if vm_dsk_gb is larger than the chosen server_type's disk.
      - MAC addresses: the Hetzner API has no customer-assigned MAC field. check_or_generate_mac() still
        uses the shared _check_or_generate_mac() helper, so a mymac value is resolved and saved to the lab
        definition like on every backend. The value is never sent to Hetzner or read back from it.
        list_used_macs() always returns an empty list.
    """

    NAME = "hetzner"

    PLACE_SETTING = "HETZNER_LOCATION"
    PLACE_PER_NODE = True

    API_BASE = "https://api.hetzner.cloud/v1"

    # Smallest-to-largest by (cores, memory_gb), covering the shared-vCPU lineup used for
    # typical lab-sized nodes. Used only when HETZNER_SERVER_TYPES is not set. The README's
    # Compute backends table gives the override format and the URL of Hetzner's current lineup.
    SERVER_TYPES = [
        ("cx22", 2, 4), ("cx32", 4, 8), ("cx42", 8, 16), ("cx52", 16, 32),
    ]

    def __init__(self, token, location=None, server_types=None, vm_img_loc=None, lab_setup_path=None):
        self.token = token
        self.location = location  # e.g. "nbg1"/"fsn1"/"hel1"/"ash"/"hil" — None lets Hetzner pick
        self.server_types = server_types  # HETZNER_SERVER_TYPES override, or None -> SERVER_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        token = config.get("HETZNER_TOKEN")
        if not token:
            die("backend 'hetzner' requires HETZNER_TOKEN to be set in /etc/lab_creation.cfg "
                "(VM '{}')".format(vm_name))
        location = config.get("HETZNER_LOCATION") or None
        # HETZNER_SERVER_TYPES: optional full override of the built-in SERVER_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "cx22:2:4,cx32:4:8". See _parse_sku_table() for the
        # exact format and the README for Hetzner's current lineup.
        server_types = _parse_sku_table(config.get("HETZNER_SERVER_TYPES"), "HETZNER_SERVER_TYPES")
        return cls(token, location=location, server_types=server_types,
                   vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _api(self, method, path, body=None):
        """One JSON request against the Hetzner Cloud API. Returns the parsed response body
        (or None for a 204/empty body); raises RuntimeError with the real API error message on
        failure rather than a bare HTTPError, so callers' die() messages stay meaningful."""
        url = "{}{}".format(self.API_BASE, path)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer {}".format(self.token),
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("Hetzner API {} {} failed ({}): {}".format(method, path, e.code, detail))

    # How long an image is waited for, and how often it is asked about.
    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    # Hetzner snapshots carry no name of their own, only a description and labels, so an image this project owns
    # is found by this label rather than by name.
    IMAGE_LABEL = "lab-in-a-box"

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: POST /servers/{id}/actions/create_image makes a snapshot."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: Hetzner has no such operation. Its /images collection is
        read-only, with no POST and no import of any kind, so a disk built elsewhere cannot be registered here.
        A product that can only be delivered as a prebuilt disk cannot run on this backend.
        """
        return False

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: the snapshot labelled with `name`, as the id create_vm() takes."""
        result = self._api("GET", "/images?type=snapshot&status=available&label_selector={}%3D{}".format(
            self.IMAGE_LABEL, name))
        images = (result or {}).get("images") or []
        return str(images[0].get("id") or "") if images else ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: snapshot this VM's disk, labelled so find_image() can find it again.

        A snapshot is taken of a running server; Hetzner does not require it to be off. The label is what carries
        the name, because a snapshot's own name field is not settable.
        """
        server = self._find_server(vm_name)
        if not server:
            die("no Hetzner server for VM '{}' to make an image from".format(vm_name))
        created = self._api("POST", "/servers/{}/actions/create_image".format(server["id"]), {
            "type": "snapshot",
            "description": name,
            "labels": {self.IMAGE_LABEL: name},
        })
        image_id = str(((created or {}).get("image") or {}).get("id") or "")
        if not image_id:
            die("Hetzner create_image returned no image id for '{}'".format(vm_name))
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._api("GET", "/images/{}".format(image_id))
            status = str(((found or {}).get("image") or {}).get("status") or "")
            if status == "available":
                return image_id
            if time.time() > deadline:
                die("Hetzner snapshot {} for image '{}' was still '{}' after {} s".format(
                    image_id, name, status or "unknown", self.IMAGE_WAIT))
            log("  - {} is {}, waiting".format(name, status or "creating"))
            time.sleep(self.IMAGE_INTERVAL)

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("HetznerBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_server(self, vm_name):
        result = self._api("GET", "/servers?name={}".format(vm_name))
        servers = (result or {}).get("servers", [])
        return servers[0] if servers else None

    def _pick_server_type(self, vm_cpu, vm_mem_mb, vm_dsk_gb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.server_types or self.SERVER_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("HetznerBackend has no known server_type big enough for VM '{}' ({} vCPU / {} MiB) — "
            "extend HetznerBackend.SERVER_TYPES or set HETZNER_SERVER_TYPES in "
            "/etc/lab_creation.cfg".format(vm_name, vm_cpu, vm_mem_mb))

    # extra_disks are Volumes, of the one kind Hetzner has, so a disk's class and IOPS are not read. A Volume is
    # deleted once its detach has finished, which is waited for this many times, this many seconds apart.
    DATA_DISKS = True
    VOLUME_DELETE_TRIES = 12
    VOLUME_DELETE_INTERVAL = 5

    def _pricing(self) -> dict:
        """The "pricing" object of GET /pricing."""
        return cloud_prices.cached(("hetzner-pricing", self.token),
                                   lambda: (self._api("GET", "/pricing") or {})["pricing"])

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: each disk at the net Volume price per GB and month of GET
        /pricing."""
        def volume(disk):
            return lambda: (float(self._pricing()["volume"]["price_per_gb_month"]["net"]) * disk["size"]
                            / cloud_prices.HOURS_PER_MONTH, self._pricing()["currency"])

        return [cloud_prices.priced(cloud_prices.DISK, "Volume, {} GB".format(disk["size"]), volume(disk))
                for disk in data_disks or []]

    def _data_volumes(self, vm_name) -> list:
        """The Volumes create_vm() made for `vm_name`'s extra disks, found by name (data_disk_name()), in order."""
        found = []
        while True:
            name = data_disk_name(vm_name, len(found) + 1)
            listed = (self._api("GET", "/volumes?name={}".format(name)) or {}).get("volumes") or []
            if not listed:
                return found
            found.append(listed[0])

    def _delete_volume(self, volume) -> None:
        """Delete `volume`, trying again while Hetzner still refuses it. A Volume that stays is reported, since it
        keeps being billed."""
        problem = ""
        for _attempt in range(self.VOLUME_DELETE_TRIES):
            try:
                self._api("DELETE", "/volumes/{}".format(volume["id"]))
                return
            except RuntimeError as e:
                problem = str(e)
                time.sleep(self.VOLUME_DELETE_INTERVAL)
        _lc.warn("Hetzner Volume '{}' could not be deleted and is still billed — delete it by hand: {}".format(
            volume.get("name", volume["id"]), problem))

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: net prices from GET /server_types and GET /pricing, in the currency of the
        token's account. The disk is part of the server type. Without HETZNER_LOCATION the prices are the highest of
        any location, since Hetzner picks the location only when it creates the server.
        """
        server_type = cloud_instance_type or self._pick_server_type(vm_cpu, vm_mem_mb, vm_dsk_gb, "cost estimate")
        pricing = self._pricing

        def compute():
            found = (self._api("GET", "/server_types?name={}".format(server_type)) or {}).get("server_types")
            if not found:
                raise LookupError("Hetzner knows no server type '{}'".format(server_type))
            return cloud_prices.hetzner_server_hourly(found[0], self.location), pricing()["currency"]

        def address():
            return cloud_prices.hetzner_ipv4_hourly(pricing(), self.location), pricing()["currency"]

        lines = [cloud_prices.priced(cloud_prices.COMPUTE, server_type, compute),
                 cloud_prices.priced(cloud_prices.ADDRESS, "primary IPv4", address)]
        if not self.location:
            for entry in lines:
                entry["note"] = entry["note"] or "HETZNER_LOCATION is not set: the highest price of any location"
        return lines

    def vm_exists(self, vm_name):
        return self._find_server(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IPv4 address of the server named vm_name, from public_net.ipv4.ip. Returns None if the server
        does not exist, or has no public IPv4 assigned yet (an IPv4-less server, or one still initializing).
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        return ((server.get("public_net") or {}).get("ipv4") or {}).get("ip") or None

    def list_used_macs(self):
        """Hetzner has no MAC-address concept at all — nothing to check a new one against."""
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)  # Hetzner assigns its own networking — see _cloud_no_mac()'s docstring

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as the other backends': True = keep, False = destroy and recreate. Checks
        the server's own status (running), then falls through to the same DNS/SSH checks — MAC is
        deliberately skipped (see this class's own docstring: Hetzner has no MAC concept)."""
        server = self._find_server(vm_name)
        status = (server or {}).get("status")
        if not server or status != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on Hetzner (status: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        server = self._find_server(vm_name)
        if not server:
            die("Hetzner server '{}' not found — cannot reboot".format(vm_name))
        try:
            self._api("POST", "/servers/{}/actions/reboot".format(server["id"]))
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        server = self._find_server(vm_name)
        return (server or {}).get("status", "unknown") if server else "not found"

    def start_vm(self, vm_name):
        self._server_action(vm_name, "poweron")

    def stop_vm(self, vm_name):
        self._server_action(vm_name, "shutdown")  # ACPI, like the other backends' graceful stop

    def stop_billing_note(self):
        return ("Hetzner Cloud: stopping saves nothing — a server is billed for as long as it exists, powered "
                "off or not. Only deleting it stops the charge, so destroy the lab (destroy_lab.py) instead, or "
                "accept the cost of leaving it stopped.")

    def _server_action(self, vm_name, action):
        server = self._find_server(vm_name)
        if not server:
            die("Hetzner server '{}' not found — cannot {}".format(vm_name, action))
        try:
            self._api("POST", "/servers/{}/actions/{}".format(server["id"], action))
        except RuntimeError as e:
            die(str(e))

    def open_vm_ports(self, vm_name, ports):
        """Hetzner Cloud instances accept inbound traffic unless a firewall/security group
        you set up says otherwise — nothing for lab-in-a-box to open."""
        if ports:
            log("- open_ports: Hetzner Cloud lets inbound traffic in by default — nothing to "
                "open (add rules yourself if this project filters traffic)")

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the server's address on the first private network it is attached to,
        from private_net[].ip. None when the server does not exist or is attached to no private network, which is
        the default: a Hetzner server has only its public address until a network is attached to it.
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        for entry in (server.get("private_net") or []):
            if entry.get("ip"):
                return entry["ip"]
        return None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the ip_range of the network `vm_name` is attached to, which is the
        range every other site has to route to reach this one. Falls back to asking the guest itself
        (guest_subnet_cidr()) when the server is attached to no private network, so a lab whose nodes are on their
        public addresses still advertises something routable. None when neither answers.
        """
        if not vm_name:
            return None
        server = self._find_server(vm_name)
        if not server:
            return None
        for entry in (server.get("private_net") or []):
            network_id = entry.get("network")
            if not network_id:
                continue
            result = self._api("GET", "/networks/{}".format(network_id))
            ip_range = ((result or {}).get("network") or {}).get("ip_range")
            if ip_range:
                return ip_range
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        server = self._find_server(vm_name)
        volumes = self._data_volumes(vm_name)
        try:
            for volume in volumes:
                if volume.get("server"):
                    self._api("POST", "/volumes/{}/actions/detach".format(volume["id"]))
            if server:
                self._api("DELETE", "/servers/{}".format(server["id"]))
        except RuntimeError as e:
            die(str(e))
        for volume in volumes:
            self._delete_volume(volume)

    def public_images(self) -> list:
        """VMBackend.public_images() override: Hetzner's system images, by name."""
        listed = (self._api("GET", "/images?type=system&status=available&per_page=50") or {}).get("images") or []
        arch = {"x86": "x86_64", "arm": "arm64"}
        return [{"id": str(i.get("name") or ""), "arch": arch.get(str(i.get("architecture") or ""), ""),
                 "name": "{} {}".format(i.get("name") or "", i.get("description") or "")}
                for i in listed if i.get("name")]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        """No-op beyond validation — SOURCE_IMAGE is a Hetzner image NAME/ID here, not a file to
        copy anywhere (see this class's own docstring)."""
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'hetzner' backend — set it to a real "
                "Hetzner system-image name (e.g. \"ubuntu-24.04\") or your own snapshot ID".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Stashes this VM's already-generated cloud-init user-data for create_vm() to send at
        server-creation time — Hetzner has no separate "push after boot" step; user_data is a
        field on the create-server request itself, read by cloud-init on first boot same as any
        other cloud-init cloud (matches HarvesterBackend's own call-order assumption: this always
        runs before create_vm(), see setup_vm.py's provision_vm())."""
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def places(self) -> list:
        """VMBackend.places() override: Hetzner's locations, by name ("fsn1")."""
        return [str(loc["name"]) for loc in (self._api("GET", "/locations") or {}).get("locations") or []
                if loc.get("name")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_server_type() and uses
        # the given Hetzner server_type name verbatim, e.g. a type that is not in the built-in table
        # or a HETZNER_SERVER_TYPES override.
        server_type = cloud_instance_type or self._pick_server_type(vm_cpu, vm_mem, vm_dsk_gb, vm_name)

        body = {
            "name": vm_name,
            "server_type": server_type,
            "image": iso_image,
            "user_data": self._user_data_by_vm.get(vm_name, ""),
        }
        if self.location:
            body["location"] = self.location

        log("Creating VM '{}' on Hetzner Cloud (server_type={})".format(vm_name, server_type))
        try:
            result = self._api("POST", "/servers", body)
        except RuntimeError as e:
            die(str(e))
        server = (result or {}).get("server", {})
        disk_gb = server.get("server_type", {}).get("disk")
        if disk_gb and int(vm_dsk_gb) > int(disk_gb):
            log("  {}WARNING{}: requested {}G disk but server_type '{}' only includes {}G — "
                "HetznerBackend does not attach extra Volumes to make up the difference".format(
                    _YELLOW, _RESET, vm_dsk_gb, server_type, disk_gb))

        # extra_disks: one Volume each, created for this server, which attaches it, and left unformatted.
        try:
            for number, disk in enumerate(data_disks or [], 1):
                self._api("POST", "/volumes", {"name": data_disk_name(vm_name, number), "size": disk["size"],
                                               "server": server["id"], "automount": False})
        except (RuntimeError, KeyError) as e:
            die("VM '{}' was created on Hetzner Cloud but its extra disks were not: {}".format(vm_name, e))

        # The create-server response carries the new server's public IPv4 inline. get_ip() is a
        # short poll that runs only when that field is missing, for example while the IPv4 is still
        # being provisioned.
        ip = ((server.get("public_net") or {}).get("ipv4") or {}).get("ip") or None
        if not ip:
            log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
            ip = _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)
        return ip

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking logic. Hetzner has
        no "cluster capacity" concept the way libvirt/Harvester do — a Hetzner project's real
        constraint is its account-level server LIMIT, not CPU/RAM headroom (Hetzner's own capacity
        is effectively unlimited from a single lab's perspective). Returns a large constant instead
        of 0 so a "hetzner" node is never wrongly treated as out of capacity by multi-host
        selection logic that expects a real number here.
        """
        return 9999, 999999, 999999


class AWSBackend(VMBackend):
    """
    Talks to Amazon EC2 by running the `aws` CLI (`aws ec2 ...`). This follows the convention used
    for virsh and virt-install (LibvirtBackend) and kubectl and virtctl (HarvesterBackend). AWS request
    signing (SigV4) is impractical to implement by hand, so the CLI handles it.

    Auth: either AWS_PROFILE (a named profile from ~/.aws/config), or AWS_ACCESS_KEY_ID and
    AWS_SECRET_ACCESS_KEY. The keys are passed as environment variables to the aws subprocess only and are
    never written to disk. AWS_SESSION_TOKEN is optional, but required for temporary credentials such as
    STS or SSO credentials, whose access key ID starts with ASIA. AWS_REGION is always required.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method: only "cloud-init", passed as EC2's --user-data at launch.
      - SOURCE_IMAGE: must be an AMI ID (e.g. "ami-0123456789abcdef0") the operator can access. The backend
        does not build, import or copy images.
      - Networking: EC2 needs a subnet and security group to be reachable. AWS_SUBNET_ID and
        AWS_SECURITY_GROUP_ID are optional. When omitted, EC2 uses the account's default VPC and security
        group, which suits a quick lab but not a production setup. AWS_KEY_NAME (an existing EC2 key pair in
        the region) is optional. Cloud-init user-data is the access mechanism on every backend; the key
        pair is an extra access path.
      - vm_cpu and vm_mem: EC2 sells fixed (vCPU, memory) instance types. The backend picks the cheapest
        x86_64 type the region offers that satisfies both, from the live specifications and on-demand prices
        libs/aws_catalog.py reads, and falls back to the smallest sufficient entry of INSTANCE_TYPES when
        that lookup is unavailable. vm_dsk_gb maps directly: the root EBS volume is sized at launch with
        --block-device-mappings, keyed off the AMI's root device name from describe-images.
      - EC2 instances have no native name field. The backend identifies a VM by the Name tag
        (aws ec2 describe-instances --filters Name=tag:Name,Values=<vm_name>).
      - MAC addresses: EC2 does not allow a custom MAC. check_or_generate_mac() and list_used_macs() are
        stubs, as in HetznerBackend.

    The CLI takes --count for run-instances. A subnet with MapPublicIpOnLaunch=false needs
    --associate-public-ip-address, or the instance has no reachable address.

    Nested virtualization is opt-in and off by default. The per-node or common lab-JSON field
    nested_virtualization: "true" adds --cpu-options "NestedVirtualization=enabled" to run-instances.
    AWS documents this for running KVM inside a regular, non-bare-metal EC2 instance
    (docs.aws.amazon.com/AWSEC2/latest/UserGuide/amazon-ec2-nested-virtualization.html). The kickstart and
    combustion lab pipeline, including a Harvester HCI ISO install that needs real /dev/kvm, can then run on
    an EC2 "hypervisor" node. Nothing after create_vm() changes: once setup_kvm_node.py installs libvirt, the
    instance behaves like bare metal. The supported families are listed in _NESTED_VIRT_SUPPORTED_FAMILIES.
    The backend exits with a message that names a supported alternative when the resolved instance family is
    not in that list. Nested virtualization requires an explicit cloud_instance_type: no burstable type
    supports it, and a burstable type is what both the live price lookup and INSTANCE_TYPES settle on for a
    lab-sized node.
    """

    NAME = "aws"

    SIZED_ARCHITECTURES = ("x86_64", "arm64")
    SIZES_GPUS = True

    PLACE_SETTING = "AWS_REGION"

    NESTED_VIRTUALIZATION = True

    # Smallest-to-largest by (cores, memory_gb), the standard burstable general-purpose family, which every
    # region offers. Used when AWS_INSTANCE_TYPES isn't set and the live lookup in libs/aws_catalog.py
    # returns nothing; see resolve() and README's Compute backends table for the override and the URL to
    # AWS's own current EC2 instance-type catalog.
    INSTANCE_TYPES = [
        ("t3.micro", 2, 1), ("t3.small", 2, 2),
        ("t3.medium", 2, 4), ("t3.large", 2, 8), ("t3.xlarge", 4, 16), ("t3.2xlarge", 8, 32),
    ]

    # Instance families AWS documents as supporting nested virtualization, lowercased for
    # comparison. The list is taken from the "Considerations" section of the EC2 nested
    # virtualization user guide and covers only virtual (non-.metal) types. A .metal instance
    # already has direct hardware virtualization and needs no flag.
    _NESTED_VIRT_SUPPORTED_FAMILIES = {
        "m7i", "m7i-flex", "m8i", "m8id", "m8i-flex",
        "c7i", "c7i-flex", "c8i", "c8id", "c8i-flex",
        "r7i", "r7iz", "r8i", "r8id", "r8i-flex", "x8i",
        "i7i", "i7ie",
    }

    def __init__(self, region, profile=None, access_key=None, secret_key=None, session_token=None,
                 subnet_id=None, security_group_id=None, key_name=None, instance_types=None,
                 vm_img_loc=None, lab_setup_path=None):
        self.region = region
        self.profile = profile
        self.access_key = access_key
        self.secret_key = secret_key
        self.session_token = session_token
        self.subnet_id = subnet_id
        self.security_group_id = security_group_id
        self.key_name = key_name
        self.instance_types = instance_types  # AWS_INSTANCE_TYPES override, or None -> INSTANCE_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()
        self._instance_id_by_vm = {}  # populated by create_vm(), read by _find_instance()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        region = config.get("AWS_REGION")
        if not region:
            die("backend 'aws' requires AWS_REGION to be set in /etc/lab_creation.cfg (VM '{}')".format(vm_name))
        profile = config.get("AWS_PROFILE")
        access_key = None if profile else config.get("AWS_ACCESS_KEY_ID")
        secret_key = None if profile else config.get("AWS_SECRET_ACCESS_KEY")
        session_token = None if profile else config.get("AWS_SESSION_TOKEN")
        # AWS_PROFILE takes precedence when set. resolve_cloud_account() merges by key, so
        # AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN from /etc/lab_creation.cfg
        # would survive the merge. The aws CLI checks those variables before AWS_PROFILE, so they
        # are cleared here. A profile is an explicit auth choice and must not be overridden by raw
        # keys from another config layer.
        if not profile and not (access_key and secret_key):
            die("backend 'aws' requires either AWS_PROFILE, or both AWS_ACCESS_KEY_ID and "
                "AWS_SECRET_ACCESS_KEY, in /etc/lab_creation.cfg (VM '{}')".format(vm_name))
        if access_key and access_key.startswith("ASIA") and not session_token:
            die("backend 'aws': AWS_ACCESS_KEY_ID '{}' is a temporary/STS credential (starts with "
                "'ASIA') but no AWS_SESSION_TOKEN is set in /etc/lab_creation.cfg — it will be "
                "rejected without its paired session token (VM '{}')".format(access_key, vm_name))
        # AWS_INSTANCE_TYPES: optional full override of the built-in INSTANCE_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "t3.medium:2:4,t3.large:2:8". See _parse_sku_table()
        # for the exact format and the README for AWS's current EC2 instance-type catalog.
        instance_types = _parse_sku_table(config.get("AWS_INSTANCE_TYPES"), "AWS_INSTANCE_TYPES")
        return cls(region, profile=profile, access_key=access_key, secret_key=secret_key,
                   session_token=session_token, instance_types=instance_types,
                   subnet_id=config.get("AWS_SUBNET_ID"), security_group_id=config.get("AWS_SECURITY_GROUP_ID"),
                   key_name=config.get("AWS_KEY_NAME"), vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _aws(self, *args, region="", **kwargs):
        """One `aws` CLI invocation, region/auth applied uniformly. Returns the parsed JSON stdout
        (or None for a command with no output), raises RuntimeError with the real CLI stderr on a
        non-zero exit — mirrors HetznerBackend._api()'s own contract so callers' die() messages
        stay meaningful either way.

        `region` overrides this backend's own region for one call, for an AWS API served only from
        its own fixed regions rather than from the lab's, such as the Price List API."""
        env = dict(os.environ)
        if self.profile:
            env["AWS_PROFILE"] = self.profile
        if self.access_key:
            env["AWS_ACCESS_KEY_ID"] = self.access_key
        if self.secret_key:
            env["AWS_SECRET_ACCESS_KEY"] = self.secret_key
        if self.session_token:
            env["AWS_SESSION_TOKEN"] = self.session_token
        cmd = ["aws", "--region", region or self.region, "--output", "json"] + list(args)
        result = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("aws CLI {} failed: {}".format(" ".join(args), result.stderr.strip()))
        return json.loads(result.stdout) if result.stdout.strip() else None

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("AWSBackend only supports config_method=\"cloud-init\" (got '{}') for VM '{}'".format(
                config_method or "<empty>", vm_name))

    def _find_instance(self, vm_name):
        """
        Return the non-terminated instance tagged Name=<vm_name>, or None.

        If create_vm() has cached the InstanceId for this vm_name, that exact instance is returned. The cache is checked
        first because Name tags are not unique in EC2: a tag lookup can return a different instance with the same name, such
        as an older instance that still exists. Every other caller (vm_exists, delete_vm, a newly constructed backend with
        nothing cached) uses the tag lookup below.
        """
        cached_id = self._instance_id_by_vm.get(vm_name)
        if cached_id:
            result = self._aws(
                "ec2", "describe-instances",
                "--instance-ids", cached_id,
                "--filters", "Name=instance-state-name,Values=pending,running,stopping,stopped",
            )
            for reservation in (result or {}).get("Reservations", []):
                instances = reservation.get("Instances", [])
                if instances:
                    return instances[0]
            # Cached ID no longer matches a live instance (terminated elsewhere) —
            # fall through to the tag-based lookup rather than returning None outright.
        result = self._aws(
            "ec2", "describe-instances",
            "--filters", "Name=tag:Name,Values={}".format(vm_name),
            "Name=instance-state-name,Values=pending,running,stopping,stopped",
        )
        for reservation in (result or {}).get("Reservations", []):
            instances = reservation.get("Instances", [])
            if instances:
                return instances[0]
        return None

    # The (specs, prices) mappings libs/aws_catalog.py returns, keyed by (region, architecture) and shared by every
    # AWSBackend instance in the process. A lab sizes each of its nodes separately, while the two lookups behind one
    # entry cover several hundred instance types and take seconds, so they run once per region and architecture.
    _CATALOG_CACHE = {}

    def _region_catalog(self, arch):
        """
        The (specs, prices) mappings for `arch` in this backend's region, fetched once per process.

        Either mapping is empty when its own lookup failed, which _pick_instance_type() reads as "size this VM from
        the built-in table instead". A failure is therefore not fatal: prices need a permission (pricing:GetProducts)
        and an endpoint that an account restricted to EC2 alone does not have.
        """
        key = (self.region, arch)
        if key not in self._CATALOG_CACHE:
            try:
                specs = aws_catalog.region_instance_types(self._aws, arch)
            except (RuntimeError, OSError, ValueError):
                specs = {}
            prices = aws_catalog.region_prices(self._aws, self.region) if specs else {}
            if not prices:
                log("AWS returned no live {} instance types with prices for region {}: sizing VMs from the "
                    "built-in instance-type table instead".format(arch, self.region))
            self._CATALOG_CACHE[key] = (specs, prices)
        return self._CATALOG_CACHE[key]

    def _pick_gpu_instance_type(self, vm_cpu, vm_mem_mb, vm_name, arch):
        """
        The cheapest instance type of `arch` the region offers with at least self.gpus GPUs of self.gpu_model,
        `vm_cpu` vCPUs and `vm_mem_mb` MiB of memory. Dies when the region's instance types or prices cannot be
        read, or none qualifies: the sizing tables say nothing about GPUs.
        """
        specs, prices = self._region_catalog(arch)
        try:
            gpu_types = cloud_prices.cached(("aws-gpu-types", self.region, arch),
                                            lambda: aws_catalog.region_gpu_types(self._aws, arch))
        except (RuntimeError, OSError, ValueError):
            gpu_types = {}
        fitting = aws_catalog.with_gpus(gpu_types, self.gpus, self.gpu_model)
        cheapest = aws_catalog.cheapest_sufficient(
            vm_cpu, vm_mem_mb, {name: spec for name, spec in specs.items() if name in fitting}, prices)
        if not cheapest:
            die("AWSBackend found no {} instance type with {} GPU(s){} for VM '{}' ({} vCPU / {} MiB) among the "
                "priced instance types of region {} — name one with cloud_instance_type".format(
                    arch, self.gpus, " of '{}'".format(self.gpu_model) if self.gpu_model else "", vm_name,
                    vm_cpu, vm_mem_mb, self.region))
        return cheapest

    def _pick_instance_type(self, vm_cpu, vm_mem_mb, vm_name):
        """
        The instance type for a VM needing `vm_cpu` vCPUs and `vm_mem_mb` MiB of memory: the cheapest type of the
        lab's architecture (self.arch, x86_64 when the lab names none) the region actually offers, or the smallest
        sufficient entry of the sizing table when no live prices are available. An AWS_INSTANCE_TYPES table set in
        the configuration replaces the live lookup outright.

        arm64 is picked only when the lab asks for it, although it is consistently cheaper: a lab's add-on container
        images and guest images are not all published for it. The sizing tables hold x86_64 types only, so arm64
        without live prices needs the type named in cloud_instance_type.
        """
        arch = self.arch or self.DEFAULT_ARCH
        if self.gpus:
            return self._pick_gpu_instance_type(vm_cpu, vm_mem_mb, vm_name, arch)
        if not self.instance_types or arch != self.DEFAULT_ARCH:
            specs, prices = self._region_catalog(arch)
            cheapest = aws_catalog.cheapest_sufficient(vm_cpu, vm_mem_mb, specs, prices)
            if cheapest:
                return cheapest
        if arch != self.DEFAULT_ARCH:
            die("AWSBackend could not choose an {} instance type for VM '{}' ({} vCPU / {} MiB): region {} returned "
                "no live instance types with prices, and the sizing table holds x86_64 types only — name one with "
                "cloud_instance_type".format(arch, vm_name, vm_cpu, vm_mem_mb, self.region))
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.instance_types or self.INSTANCE_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("AWSBackend found no instance type big enough for VM '{}' ({} vCPU / {} MiB), neither in region {} "
            "nor in its sizing table — raise it with AWS_INSTANCE_TYPES in /etc/lab_creation.cfg, or name a type "
            "outright with cloud_instance_type".format(vm_name, vm_cpu, vm_mem_mb, self.region))

    # The EBS volume type the disk of an instance is priced as when the lab names no class of storage.
    COST_VOLUME_TYPE = "gp3"

    # The EBS volume type of each class of storage a lab asks for. The HDD types cannot be a root volume, so
    # "standard" is the cheapest SSD type.
    SYSTEM_DISK_CLASSES = {"standard": "gp3", "ssd": "gp3", "fast": "io2"}
    # The IOPS a volume type that cannot be created without them gets when the lab gives none, and the IOPS each
    # type includes in its storage price.
    DEFAULT_IOPS = {"io2": 3000}
    INCLUDED_IOPS = {"gp3": 3000}

    # extra_disks: the class of a disk that names none, and the device names they are attached as, in order, which
    # is also how many one instance can be given.
    DATA_DISKS = True
    DATA_DISK_CLASS = "ssd"
    DATA_DISK_DEVICES = tuple("/dev/sd" + letter for letter in "fghijklmnop")

    def _block_device_mappings(self, root_device, vm_dsk_gb, data_disks) -> list:
        """
        The run-instances block device mappings of one VM: its root volume on `root_device`, of the class of storage
        the lab asks for it, then one empty volume per entry of `data_disks` (see data_disks_of()), each deleted
        when the instance is terminated.
        """
        mappings = [{"DeviceName": root_device, "Ebs": self._ebs(vm_dsk_gb, self.disk_type, self.disk_iops)}]
        for device, disk in zip(self.DATA_DISK_DEVICES, data_disks or []):
            ebs = self._ebs(disk["size"], disk["type"] or self.DATA_DISK_CLASS, disk["iops"])
            ebs["DeleteOnTermination"] = True
            mappings.append({"DeviceName": device, "Ebs": ebs})
        return mappings

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: each disk priced as the EBS volume _block_device_mappings() makes
        it."""
        return [cost for disk in data_disks or []
                for cost in self._ebs_cost_lines(disk["size"], disk["type"] or self.DATA_DISK_CLASS, disk["iops"])]

    def _ebs(self, size_gb, disk_class="", iops=0) -> dict:
        """
        The Ebs block of a run-instances block device mapping for a volume of `size_gb` GiB of `disk_class`
        ("standard", "ssd", "fast") with `iops` provisioned IOPS. Without a class the block names no volume type and
        no IOPS, so the volume is what the AMI or AWS makes it.
        """
        ebs = {"VolumeSize": int(size_gb)}
        volume_type = self.SYSTEM_DISK_CLASSES.get(disk_class)
        if volume_type:
            ebs["VolumeType"] = volume_type
            iops = int(iops) or self.DEFAULT_IOPS.get(volume_type, 0)
            if iops:
                ebs["Iops"] = iops
        return ebs

    def _ebs_cost_lines(self, size_gb, disk_class="", iops=0) -> list:
        """
        The cost lines of one EBS volume as _ebs() creates it: its storage, priced as COST_VOLUME_TYPE without a
        class, and an unknown line for the provisioned IOPS AWS bills on top of the storage.
        """
        ebs = self._ebs(size_gb, disk_class, iops)
        volume_type = ebs.get("VolumeType", self.COST_VOLUME_TYPE)

        def storage():
            gb_month = cloud_prices.cached(
                ("aws-ebs", self.region, volume_type),
                lambda: aws_catalog.ebs_gb_month_price(self._aws, self.region, volume_type))
            return gb_month * int(size_gb) / cloud_prices.HOURS_PER_MONTH, "USD"

        lines = [cloud_prices.priced(cloud_prices.DISK, "EBS {}, {} GiB".format(volume_type, size_gb), storage)]
        billed_iops = ebs.get("Iops", 0) - self.INCLUDED_IOPS.get(volume_type, 0)
        if billed_iops > 0:
            lines.append(cloud_prices.line(
                cloud_prices.DISK, "EBS {}, {} provisioned IOPS".format(volume_type, billed_iops),
                note="provisioned IOPS are billed on top of the storage and are not priced here"))
        return lines

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: on-demand Linux prices from the Price List API, which needs the
        pricing:GetProducts permission. The root volume is priced by _ebs_cost_lines() for the class of storage the
        lab asks for, and the address as one public IPv4 address in use.
        """
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem_mb, "cost estimate")

        def compute():
            prices = self._region_catalog("x86_64")[1]
            if instance_type not in prices:
                raise LookupError("AWS returned no on-demand price for {} in {}".format(instance_type, self.region))
            return prices[instance_type], "USD"

        def address():
            return cloud_prices.cached(
                ("aws-ipv4", self.region), lambda: aws_catalog.public_ipv4_hour_price(self._aws, self.region)), "USD"

        return [
            cloud_prices.priced(cloud_prices.COMPUTE, instance_type, compute),
            *self._ebs_cost_lines(vm_dsk_gb, self.disk_type, self.disk_iops),
            cloud_prices.priced(cloud_prices.ADDRESS, "public IPv4", address),
        ]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IP of the instance named vm_name. Falls back to the private IP when no public IP is assigned,
        for example without AWS_SUBNET_ID and with auto-assign of public IPs disabled. Returns None if the instance does not
        exist yet or has no IP (still pending).
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        return instance.get("PublicIpAddress") or instance.get("PrivateIpAddress") or None

    def list_used_macs(self):
        """EC2 has no customer-assignable MAC-address concept — nothing to check against."""
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)  # EC2 assigns its own networking — see _cloud_no_mac()'s docstring

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as the other backends': True = keep, False = destroy and recreate."""
        instance = self._find_instance(vm_name)
        state = (instance or {}).get("State", {}).get("Name")
        if not instance or state != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on EC2 (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("EC2 instance '{}' not found — cannot reboot".format(vm_name))
        try:
            self._aws("ec2", "reboot-instances", "--instance-ids", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance.get("State") or {}).get("Name", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("EC2 instance '{}' not found — cannot start".format(vm_name))
        try:
            self._aws("ec2", "start-instances", "--instance-ids", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def stop_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("EC2 instance '{}' not found — cannot stop".format(vm_name))
        try:
            self._aws("ec2", "stop-instances", "--instance-ids", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def stop_billing_note(self):
        return ("AWS: a stopped instance costs nothing for its compute; its EBS volumes, snapshots and any "
                "Elastic IP not attached to a running instance still do. Without an Elastic IP its public "
                "address changes on the next start, which is why starting re-registers the lab's DNS.")

    def _find_eip(self, vm_name):
        """
        The Elastic IP reserved for `vm_name` as its DescribeAddresses entry, or None. Found by the same Name tag
        _find_instance() looks instances up by, so the address survives the instance it was allocated for.
        """
        try:
            result = self._aws("ec2", "describe-addresses", "--filters",
                               "Name=tag:Name,Values={}".format(vm_name))
        except RuntimeError as e:
            _lc.warn("could not list Elastic IPs for '{}': {}".format(vm_name, e))
            return None
        addresses = (result or {}).get("Addresses", [])
        return addresses[0] if addresses else None

    def ensure_stable_address(self, vm_name):
        """
        VMBackend.ensure_stable_address() override — an Elastic IP, allocated once and tagged with the VM's name so
        a later run finds the same one, then associated with the instance.

        Associating an Elastic IP releases the instance's auto-assigned public address, so what this returns is the
        instance's new public address and every caller has to use it in place of the one it had.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("EC2 instance '{}' not found — cannot reserve a stable address for it".format(vm_name))
        instance_id = instance["InstanceId"]

        existing = self._find_eip(vm_name)
        if existing and existing.get("InstanceId") == instance_id:
            return existing.get("PublicIp") or ""

        if existing:
            allocation_id, address = existing["AllocationId"], existing.get("PublicIp") or ""
        else:
            try:
                allocated = self._aws(
                    "ec2", "allocate-address", "--domain", "vpc", "--tag-specifications",
                    "ResourceType=elastic-ip,Tags=[{{Key=Name,Value={}}}]".format(vm_name))
            except RuntimeError as e:
                if "AddressLimitExceeded" in str(e):
                    die("backend 'aws': this region allows no further Elastic IP (AddressLimitExceeded). The "
                        "default quota is 5 per region, and static_ip reserves one per node that asks for it, "
                        "plus one each for the cloud DNS VM and the overlay hub. Either set static_ip to "
                        "\"false\" on nodes that do not need a fixed address, or raise the "
                        "\"EC2-VPC Elastic IPs\" quota for region '{}'.".format(self.region))
                die(str(e))
            allocation_id = (allocated or {}).get("AllocationId")
            address = (allocated or {}).get("PublicIp") or ""
            if not allocation_id:
                die("backend 'aws': allocate-address returned no AllocationId for '{}'".format(vm_name))

        try:
            # --allow-reassociation: the tag names this VM, so an address still recorded against an earlier
            # instance of the same name is this VM's own to take back.
            self._aws("ec2", "associate-address", "--instance-id", instance_id,
                      "--allocation-id", allocation_id, "--allow-reassociation")
        except RuntimeError as e:
            die(str(e))
        log("- Reserved Elastic IP {} for \"{}{}{}\"".format(address, _RED, vm_name, _RESET))
        return address or (self.get_ip(vm_name) or "")

    def release_stable_address(self, vm_name):
        """
        VMBackend.release_stable_address() override — disassociate and release the Elastic IP tagged with this VM's
        name. An Elastic IP that is still allocated is billed whether or not anything uses it, so this runs from
        delete_vm() even when the instance itself is already gone.
        """
        existing = self._find_eip(vm_name)
        if not existing:
            return
        if existing.get("AssociationId"):
            try:
                self._aws("ec2", "disassociate-address", "--association-id", existing["AssociationId"])
            except RuntimeError as e:
                _lc.warn("could not disassociate the Elastic IP of '{}': {}".format(vm_name, e))
        try:
            self._aws("ec2", "release-address", "--allocation-id", existing["AllocationId"])
            log("- Released Elastic IP {} of '{}'".format(existing.get("PublicIp") or "", vm_name))
        except RuntimeError as e:
            _lc.warn("could not release the Elastic IP of '{}' ({}): it stays allocated and billed: {}".format(
                vm_name, existing.get("PublicIp") or existing["AllocationId"], e))

    def open_vm_ports(self, vm_name, ports):
        """Same security-group rules create_vm() adds for open_ports."""
        if ports:
            self.ensure_ports_open(ports)

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        # Before the instance, and whether or not it still exists: an Elastic IP outlives the instance it was
        # associated with and is billed on its own (see release_stable_address()).
        self.release_stable_address(vm_name)
        instance = self._find_instance(vm_name)
        if not instance:
            return  # already gone — idempotent, matches every other backend's delete_vm()
        try:
            self._aws("ec2", "terminate-instances", "--instance-ids", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        """No-op beyond validation — SOURCE_IMAGE is a real AMI ID here, not a file to copy anywhere
        (see this class's own docstring)."""
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'aws' backend — set it to a real AMI ID "
                "(e.g. \"ami-0123456789abcdef0\")".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Stashes this VM's already-generated cloud-init user-data for create_vm() to send at
        launch time — EC2 has no separate "push after boot" step; user-data is a launch parameter
        read by cloud-init on first boot, same as every other cloud-init cloud (matches
        HarvesterBackend's/HetznerBackend's own call-order assumption: this always runs before
        create_vm(), see setup_vm.py's provision_vm())."""
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def _ensure_security_group_access(self, open_ports):
        """
        Serialise the security group ensure step across the threads of a --parallel run, then do it:
        _ensure_security_group_access_locked() is a look-up followed by a create, and N workers would otherwise
        each find it absent.
        """
        with shared_resource_lock(self, "securitygroup"):
            return self._ensure_security_group_access_locked(open_ports)

    def _ensure_security_group_access_locked(self, open_ports):
        """
        Ensure self.security_group_id allows: (1) SSH from anywhere, 0.0.0.0/0, always, since every AWS VM needs to be
        reachable and this project's own default policy is not to scope it down; and (2) each port in `open_ports`
        (the lab definition's open_ports list, e.g. ["443", "4505", "4506"] or ["69/udp"]; tcp by default) from anywhere,
        0.0.0.0/0, for public-facing service ports.

        Rules are only added, never removed or revoked, so rules configured by hand outside this project are kept. The method
        does nothing if no security group is configured.
        """
        if not self.security_group_id:
            return
        wanted = [(22, 22, "tcp", "0.0.0.0/0")]
        for entry in (open_ports or []):
            entry = str(entry)
            port_s, _, proto = entry.partition("/")
            port = int(port_s)
            wanted.append((port, port, (proto or "tcp").lower(), "0.0.0.0/0"))

        existing = set()
        sg_result = self._aws("ec2", "describe-security-groups", "--group-ids", self.security_group_id)
        for perm in ((sg_result or {}).get("SecurityGroups") or [{}])[0].get("IpPermissions", []):
            for r in perm.get("IpRanges", []):
                existing.add((perm.get("FromPort"), perm.get("ToPort"), perm.get("IpProtocol"), r.get("CidrIp")))

        for from_port, to_port, proto, cidr in wanted:
            if (from_port, to_port, proto, cidr) in existing:
                continue
            log("- Opening {}/{} from {} on security group {}".format(to_port, proto, cidr, self.security_group_id))
            self._aws("ec2", "authorize-security-group-ingress", "--group-id", self.security_group_id,
                       "--protocol", proto, "--port", str(to_port), "--cidr", cidr)

    def ensure_ports_open(self, open_ports):
        """
        VMBackend.ensure_ports_open() override — delegates straight to
        _ensure_security_group_access(), which already adds whatever's
        missing from `open_ports` (plus the unconditional SSH-from-
        anywhere rule) to self.security_group_id. The only
        difference from calling it via create_vm() is that this can run
        against an account with NO specific VM being created at all (see
        overlay.py's OVERLAY_HUB_ACCOUNT, used alongside an already-existing
        OVERLAY_HUB_HOST).
        """
        self._ensure_security_group_access(open_ports)

    def provider_resolver(self):
        """
        VMBackend.provider_resolver() override — the Amazon-provided resolver at the base of the VPC's link-local
        range. It answers from inside any VPC regardless of that VPC's DHCP option set.
        """
        return "169.254.169.253"

    def get_private_ip(self, vm_name):
        """VMBackend.get_private_ip() override — EC2's own PrivateIpAddress field."""
        instance = self._find_instance(vm_name)
        return (instance or {}).get("PrivateIpAddress") or None

    def get_subnet_cidr(self, vm_name=""):
        """VMBackend.get_subnet_cidr() override — describe-subnets on self.subnet_id's own
        CidrBlock. None if no subnet is configured at all. `vm_name` is ignored: this account is configured with its
        subnet directly."""
        if not self.subnet_id:
            return None
        result = self._aws("ec2", "describe-subnets", "--subnet-ids", self.subnet_id)
        subnets = (result or {}).get("Subnets") or []
        return subnets[0].get("CidrBlock") if subnets else None

    def opensuse_image(self, arch_suffix: str = "-x86_64") -> str:
        """
        VMBackend.opensuse_image() override: the newest openSUSE Leap AMI SUSE publishes in this region for
        `arch_suffix`, from the SUSE Public Cloud Information Tracker. "" with a warning when the tracker cannot be
        reached.
        """
        try:
            image = suse_catalogue.newest_leap(suse_catalogue.active_images("amazon", self.region), arch_suffix)
        except (OSError, ValueError) as exc:
            _lc.warn("could not read SUSE's public cloud image list for AWS region '{}': {}".format(self.region, exc))
            return ""
        return image.get("id", "")

    # Instance families that run arm64 (AWS Graviton). An instance type whose family carries a "g" after its
    # generation digit is a Graviton one (t4g, m7g, m6gd, x2gd, im4gn, g5g), which the GPU x86 families whose "g"
    # comes before the digit (g4dn, g6e) are not. a1, the first Graviton family, carries no letter at all.
    _ARM64_FAMILIES = ("a1",)

    # The SUSE product names resolve_image_name() takes, each with the libs/suse_catalogue.py picker that answers it
    # and what to call the product in an error. "micro" and "slmicro" are the same product, as are "leap" and
    # "opensuse".
    _SUSE_PRODUCTS = {
        "sles": (suse_catalogue.newest_sles, "SLES"),
        "slmicro": (suse_catalogue.newest_micro, "SL Micro"),
        "micro": (suse_catalogue.newest_micro, "SL Micro"),
        "leap": (suse_catalogue.newest_leap, "openSUSE Leap"),
        "opensuse": (suse_catalogue.newest_leap, "openSUSE Leap"),
    }

    @classmethod
    def instance_arch(cls, instance_type: str) -> str:
        """
        The processor architecture `instance_type` runs, "arm64" or "x86_64", so resolve_image_name() picks an image
        that instance can actually boot. "x86_64" for an empty or unrecognised type, which is what the default
        INSTANCE_TYPES table offers.
        """
        family = str(instance_type or "").split(".")[0].lower()
        if family in cls._ARM64_FAMILIES:
            return "arm64"
        match = re.match(r"^[a-z]+\d+([a-z]*)$", family)
        return "arm64" if match and "g" in match.group(1) else "x86_64"

    # How long an image is waited for before giving up, and how often it is asked about. An image of a 250 GiB
    # disk takes tens of minutes; a provider that is still copying is not an error.
    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: ec2 create-image makes an AMI from a running instance."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: ec2 import-snapshot reads a disk out of S3 and
        register-image turns it into an AMI. The account needs the vmimport service role EC2 VM Import requires;
        this project does not create it, and import_image() says so if it is missing.
        """
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this account's own AMI of that exact name, once it is usable."""
        found = self._aws("ec2", "describe-images", "--owners", "self",
                          "--filters", "Name=name,Values={}".format(name),
                          "Name=state,Values=available")
        images = (found or {}).get("Images") or []
        return str(images[0].get("ImageId") or "") if images else ""

    def _wait_for_ami(self, image_id: str, name: str) -> str:
        """Wait until `image_id` is available, and return it. An AMI is pending while EC2 copies its snapshot."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._aws("ec2", "describe-images", "--image-ids", image_id)
            images = (found or {}).get("Images") or []
            state = str((images[0] if images else {}).get("State") or "")
            if state == "available":
                return image_id
            if state in ("failed", "error", "invalid", "deregistered"):
                die("AMI '{}' for image '{}' ended in state '{}'".format(image_id, name, state))
            if time.time() > deadline:
                die("AMI '{}' for image '{}' was still '{}' after {} s".format(
                    image_id, name, state or "unknown", self.IMAGE_WAIT))
            log("  - {} is {}, waiting".format(name, state or "pending"))
            time.sleep(self.IMAGE_INTERVAL)

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: ec2 create-image on this VM's instance.

        The instance is rebooted as part of it, which is what makes the file systems consistent in the image.
        --no-reboot would avoid the interruption and risk an image that has to repair itself on first boot, so
        the reboot is kept: the VM has already done its slow work by the time this runs.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("no instance for VM '{}' to make an image from".format(vm_name))
        created = self._aws("ec2", "create-image", "--instance-id", instance["InstanceId"],
                            "--name", name,
                            "--description", "Built by lab-in-a-box from {}".format(vm_name))
        image_id = str((created or {}).get("ImageId") or "")
        if not image_id:
            die("ec2 create-image returned no AMI id for '{}'".format(vm_name))
        self._aws("ec2", "create-tags", "--resources", image_id,
                  "--tags", "Key=Name,Value={}".format(name), "Key=lab-in-a-box,Value={}".format(name))
        return self._wait_for_ami(image_id, name)

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: import a disk already in S3 and register it as an AMI. `source` is
        its S3 location, "s3://<bucket>/<key>".

        Two steps, because EC2 has no one-call equivalent: import-snapshot reads the disk and gives a snapshot,
        then register-image makes that snapshot the root device of an AMI. The AMI is registered for UEFI boot,
        which is what every image this project builds uses.
        """
        if not str(source).startswith("s3://"):
            die("AWS imports a disk from S3: expected an s3://<bucket>/<key> source, got '{}'".format(source))
        bucket, _, key = str(source)[len("s3://"):].partition("/")
        if not bucket or not key:
            die("'{}' names no bucket and key".format(source))
        container = json.dumps({"Description": name, "Format": "raw",
                                "UserBucket": {"S3Bucket": bucket, "S3Key": key}})
        try:
            started = self._aws("ec2", "import-snapshot", "--description", name,
                                "--disk-container", container)
        except RuntimeError as e:
            if "vmimport" in str(e) or "service role" in str(e).lower():
                raise RuntimeError(
                    "EC2 VM Import needs the 'vmimport' service role in this account, which lab-in-a-box does "
                    "not create: see the AWS VM Import/Export prerequisites. Original error: {}".format(e))
            raise
        task = str((started or {}).get("ImportTaskId") or "")
        if not task:
            die("ec2 import-snapshot returned no task id for '{}'".format(name))
        snapshot = self._wait_for_import_task(task, name)
        registered = self._aws("ec2", "register-image", "--name", name, "--architecture", "x86_64",
                               "--root-device-name", "/dev/sda1", "--ena-support", "--boot-mode", "uefi",
                               "--virtualization-type", "hvm",
                               "--block-device-mappings", json.dumps([{
                                   "DeviceName": "/dev/sda1",
                                   "Ebs": {"SnapshotId": snapshot, "DeleteOnTermination": True}}]))
        image_id = str((registered or {}).get("ImageId") or "")
        if not image_id:
            die("ec2 register-image returned no AMI id for '{}'".format(name))
        return self._wait_for_ami(image_id, name)

    def _wait_for_import_task(self, task: str, name: str) -> str:
        """Wait for import-snapshot task `task` and return the snapshot it produced."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._aws("ec2", "describe-import-snapshot-tasks", "--import-task-ids", task)
            tasks = (found or {}).get("ImportSnapshotTasks") or []
            detail = (tasks[0] if tasks else {}).get("SnapshotTaskDetail") or {}
            status = str(detail.get("Status") or "")
            if status == "completed":
                return str(detail.get("SnapshotId") or "")
            if status in ("deleted", "deleting", "error"):
                die("importing the disk for image '{}' failed: {}".format(
                    name, detail.get("StatusMessage") or status))
            if time.time() > deadline:
                die("importing the disk for image '{}' was still '{}' after {} s".format(
                    name, status or "unknown", self.IMAGE_WAIT))
            log("  - importing {}: {} {}".format(name, status or "active", detail.get("Progress") or ""))
            time.sleep(self.IMAGE_INTERVAL)

    def resolve_image_name(self, name: str, instance_type: str = "") -> str:
        """
        VMBackend.resolve_image_name() override. A product name is looked up as the region's newest image of that
        product, for the architecture `instance_type` runs (see instance_arch()):

          - "sles", "sles16", "sles16.0": the newest bring-your-own-subscription (BYOS) SLES AMI SUSE publishes —
            the preferred default; it needs no AWS Marketplace subscription, but its zypper has no repositories
            until the node is registered with a registration code (the encrypted credential store's "scc" kind;
            see setup_demo_server/setup_kvm_node.py's prepare_kvm_host()).
          - "slmicro", "slmicro6", "slmicro6.1", "micro": the newest BYOS SUSE Linux Micro AMI, same default.
          - any of those with "-payg" appended ("slmicro6.1-payg", "sles16-payg"): the pay-as-you-go AMI instead —
            registered against AWS's own update infrastructure automatically, no regcode needed, at the cost of
            AWS's own per-hour subscription charge on top of the instance price. "-byos" is still accepted
            (now the default, so it's a no-op) for any lab file already naming it explicitly.
          - "opensuse", "leap", "leap16", "leap16.0": the newest openSUSE Leap AMI — free, always the same image;
            "-byos"/"-payg" make no sense here and die with a clear message.
          - every name in libs/cloud_images.py's AWS_PRODUCTS ("ubuntu24.04", "rhel9", "rocky10", ...): the
            vendor's own current AMI, from its AWS Systems Manager public parameter or its own AWS account.

        Anything else, an "ami-…" included, is returned unchanged.

        A lab that names an AMI carries a region-specific ID that ages: SUSE publishes a new build every few weeks,
        and an ID copied by hand can be a different product altogether (a SLES 15 image has no NetworkManager for
        RKE2 to configure, which is how one GPU lab failed). Naming the product keeps the lab readable and current.
        """
        wanted = str(name or "").strip().lower()
        arch = self.arch or self.instance_arch(instance_type)
        arch_suffix = "-" + arch

        try:
            vendor_id = cloud_images.aws_product_image(wanted, arch, self._aws)
        except (RuntimeError, ValueError) as exc:
            die("could not resolve SOURCE_IMAGE '{}' to an {} AMI in AWS region '{}': {}".format(
                name, arch, self.region, exc))
        if vendor_id:
            return self._log_resolved(name, vendor_id, wanted)

        match = re.match(r"^(sles|slmicro|micro|leap|opensuse)(\d+)?(?:[.-](\d+))?(-byos|-payg)?$", wanted)
        if not match:
            return name
        product, major, minor, suffix = match.group(1), match.group(2), match.group(3), match.group(4)
        major = int(major) if major else 0
        minor = int(minor) if minor else -1
        picker, label = self._SUSE_PRODUCTS[product]
        has_licensing_choice = product in ("sles", "slmicro", "micro")
        if suffix and not has_licensing_choice:
            die("SOURCE_IMAGE '{}': openSUSE Leap is free and always the same image, so drop '{}'".format(
                name, suffix))
        # BYOS is the preferred default: no AWS Marketplace subscription charge on top of the instance price.
        # "-payg" opts back into the pay-as-you-go image (auto-registered, no regcode needed); "-byos" is still
        # accepted, now a no-op, for a lab file that already names it explicitly.
        byos = has_licensing_choice and suffix != "-payg"
        if byos:
            label += " BYOS"
        try:
            kwargs = {"byos": True} if byos else {}
            image = picker(suse_catalogue.active_images("amazon", self.region), arch_suffix,
                           major=major, minor=minor, **kwargs)
        except (OSError, ValueError) as exc:
            die("could not read SUSE's public cloud image list for AWS region '{}' to resolve SOURCE_IMAGE "
                "'{}': {}".format(self.region, name, exc))
        if not image.get("id"):
            die("SUSE publishes no {}{}{} {} image in AWS region '{}' — name an AMI ID in SOURCE_IMAGE "
                "instead".format("" if byos else "plain ", label, " " + str(major) if major else "", arch,
                                 self.region))
        return self._log_resolved(name, image["id"], image.get("name", ""))

    def _log_resolved(self, name: str, image_id: str, described: str) -> str:
        """Log which image `name` resolved to, and return `image_id`. One line per resolution, so a lab run records
        the exact AMI it launched from even though the lab definition names only a product."""
        if image_id:
            _lc.log("- SOURCE_IMAGE '{}' is {} ({}) in {}".format(name, image_id, described, self.region))
        return image_id

    def disable_source_dest_check(self, vm_name):
        """
        VMBackend.disable_source_dest_check() override — EC2's own
        SourceDestCheck instance attribute. Best-effort: a vm_name that
        doesn't currently resolve to a live instance is a silent no-op
        (mirrors this project's other best-effort teardown/setup-adjacent
        cloud calls), not a die() — this is a site gateway's own
        maintenance step, not a hard provisioning dependency for the node
        actually being created.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return
        instance_id = instance.get("InstanceId")
        if not instance_id:
            return
        self._aws("ec2", "modify-instance-attribute", "--instance-id", instance_id,
                   "--no-source-dest-check")
        log("- Disabled source/dest check on '{}' ({}) — required for it to forward traffic "
            "for other nodes in its site".format(vm_name, instance_id))

    def secondary_ips(self, vm_name):
        """The secondary private IPs on VM `vm_name`'s primary network interface ([] when the VM does not exist)."""
        instance = self._find_instance(vm_name) or {}
        enis = sorted(instance.get("NetworkInterfaces") or [],
                      key=lambda e: (e.get("Attachment") or {}).get("DeviceIndex", 0))
        if not enis:
            return []
        return [a["PrivateIpAddress"] for a in enis[0].get("PrivateIpAddresses", [])
                if not a.get("Primary") and a.get("PrivateIpAddress")]

    def free_private_ip(self):
        """
        An address of self.subnet_id that no network interface uses, counting down from the top of the subnet (AWS
        reserves the first four and the last). Dies without a configured subnet.
        """
        import ipaddress
        cidr = self.get_subnet_cidr() or die("backend 'aws': picking a free address needs AWS_SUBNET_ID")
        result = self._aws("ec2", "describe-network-interfaces", "--filters", "Name=subnet-id,Values={}".format(
            self.subnet_id))
        used = {a.get("PrivateIpAddress") for eni in (result or {}).get("NetworkInterfaces", [])
                for a in eni.get("PrivateIpAddresses", [])}
        hosts = list(ipaddress.ip_network(cidr).hosts())
        for addr in reversed(hosts[3:]):
            if str(addr) not in used:
                return str(addr)
        die("backend 'aws': subnet {} has no free address".format(cidr))

    def assign_secondary_ip(self, vm_name, ip=""):
        """
        Register a secondary private IP on VM `vm_name`'s primary network interface and return it: `ip` when given, else
        one AWS picks from the subnet. Idempotent: an IP already registered there is returned unchanged. The VPC routes
        a secondary IP only to that interface, so it serves as a fixed address (e.g. a cluster VIP) that does not move to
        another instance.
        """
        current = self.secondary_ips(vm_name)
        if ip and ip in current:
            return ip
        if not ip and current:
            return current[0]
        instance = self._find_instance(vm_name) or die("VM '{}' not found on AWS".format(vm_name))
        enis = sorted(instance.get("NetworkInterfaces") or [],
                      key=lambda e: (e.get("Attachment") or {}).get("DeviceIndex", 0))
        if not enis:
            die("VM '{}' has no network interface".format(vm_name))
        args = ["ec2", "assign-private-ip-addresses", "--network-interface-id", enis[0]["NetworkInterfaceId"]]
        args += ["--private-ip-addresses", ip] if ip else ["--secondary-private-ip-address-count", "1"]
        result = self._aws(*args)
        assigned = [a.get("PrivateIpAddress") for a in (result or {}).get("AssignedPrivateIpAddresses", [])]
        ip = ip or next((a for a in assigned if a), "")
        if not ip:
            die("AWS assigned no secondary IP to '{}'".format(vm_name))
        log("- Registered {} on '{}'".format(ip, vm_name))
        return ip

    def allow_internal_traffic(self):
        """
        Allow all traffic between the instances in self.security_group_id (an ingress rule whose source is the group
        itself). No-op without a configured security group; AWS's default security group already has this rule.
        """
        if not self.security_group_id:
            return
        sg_result = self._aws("ec2", "describe-security-groups", "--group-ids", self.security_group_id)
        for perm in ((sg_result or {}).get("SecurityGroups") or [{}])[0].get("IpPermissions", []):
            if perm.get("IpProtocol") == "-1" and any(
                    g.get("GroupId") == self.security_group_id for g in perm.get("UserIdGroupPairs", [])):
                return
        log("- Allowing all traffic between the instances of security group {}".format(self.security_group_id))
        self._aws("ec2", "authorize-security-group-ingress", "--group-id", self.security_group_id,
                  "--protocol", "-1", "--source-group", self.security_group_id)

    def _ensure_internet_gateway(self):
        """
        Serialise the internet gateway ensure step across the threads of a --parallel run, then do it:
        _ensure_internet_gateway_locked() is a look-up followed by a create, and N workers would otherwise each
        find it absent.
        """
        with shared_resource_lock(self, "gateway"):
            return self._ensure_internet_gateway_locked()

    def _ensure_internet_gateway_locked(self):
        """
        Ensure the subnet's VPC has a route to the internet. If no Internet Gateway is attached, create and attach one and
        add the route table's 0.0.0.0/0 route. The method does nothing if self.subnet_id is not set or a working IGW route
        already exists, so a second IGW is never created.

        A VPC without an attached Internet Gateway gives an instance a public IP that cannot be reached. The address is
        assigned, but no route exists for traffic to arrive by, and the symptom is a silent timeout from outside. Security
        groups and network ACLs are not evaluated in that case. This method adds the route, and
        _ensure_security_group_access() opens the ports. Both are needed.
        """
        if not self.subnet_id:
            return
        subnet_result = self._aws("ec2", "describe-subnets", "--subnet-ids", self.subnet_id)
        subnets = (subnet_result or {}).get("Subnets") or []
        if not subnets:
            die("backend 'aws': subnet '{}' not found — check AWS_SUBNET_ID".format(self.subnet_id))
        vpc_id = subnets[0]["VpcId"]

        igw_result = self._aws("ec2", "describe-internet-gateways",
                                "--filters", "Name=attachment.vpc-id,Values={}".format(vpc_id))
        igws = (igw_result or {}).get("InternetGateways") or []
        if igws:
            igw_id = igws[0]["InternetGatewayId"]
        else:
            log("- No Internet Gateway attached to VPC {} — creating one".format(vpc_id))
            create_result = self._aws("ec2", "create-internet-gateway")
            igw_id = create_result["InternetGateway"]["InternetGatewayId"]
            self._aws("ec2", "attach-internet-gateway", "--internet-gateway-id", igw_id, "--vpc-id", vpc_id)

        rt_result = self._aws("ec2", "describe-route-tables",
                               "--filters", "Name=association.subnet-id,Values={}".format(self.subnet_id))
        route_tables = (rt_result or {}).get("RouteTables") or []
        if not route_tables:
            # No explicit per-subnet association -> falls back to the VPC's
            # own main route table, same as AWS itself does.
            rt_result = self._aws("ec2", "describe-route-tables", "--filters",
                                   "Name=vpc-id,Values={}".format(vpc_id), "Name=association.main,Values=true")
            route_tables = (rt_result or {}).get("RouteTables") or []
        if not route_tables:
            die("backend 'aws': could not find a route table for subnet '{}' (VPC {})".format(
                self.subnet_id, vpc_id))
        rt_id = route_tables[0]["RouteTableId"]

        has_default_route = any(
            r.get("DestinationCidrBlock") == "0.0.0.0/0" for r in route_tables[0].get("Routes", []))
        if not has_default_route:
            log("- Adding a 0.0.0.0/0 route to Internet Gateway {} on route table {}".format(igw_id, rt_id))
            self._aws("ec2", "create-route", "--route-table-id", rt_id,
                       "--destination-cidr-block", "0.0.0.0/0", "--gateway-id", igw_id)

    def places(self) -> list:
        """VMBackend.places() override: the regions enabled for this account, by name ("eu-central-1")."""
        found = self._aws("ec2", "describe-regions") or {}
        return [str(region["RegionName"]) for region in found.get("Regions") or [] if region.get("RegionName")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", open_ports=None,
        nested_virtualization="", data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        if len(data_disks or []) > len(self.DATA_DISK_DEVICES):
            die("VM '{}': extra_disks lists {} disks, and backend 'aws' attaches at most {} to one instance".format(
                vm_name, len(data_disks), len(self.DATA_DISK_DEVICES)))
        self._ensure_internet_gateway()
        self._ensure_security_group_access(open_ports)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_instance_type() and uses
        # the given EC2 instance type name verbatim.
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem, vm_name)
        if self.arch and self.instance_arch(instance_type) != self.arch:
            die("VM '{}': VM_ARCH is '{}' but cloud_instance_type '{}' is an {} instance type — make the two "
                "agree, or remove one".format(vm_name, self.arch, instance_type, self.instance_arch(instance_type)))

        # nested_virtualization: opt-in, off by default. Dies here, before run-instances, when the
        # resolved instance type is not in the nested-virtualization family list, rather than letting
        # AWS reject the launch with a less actionable error. See this class's docstring for what the
        # flag enables.
        nested_virt_enabled = str(nested_virtualization).lower() == "true"
        if nested_virt_enabled:
            family = instance_type.split(".")[0].lower()
            if family not in self._NESTED_VIRT_SUPPORTED_FAMILIES:
                die("backend 'aws': nested_virtualization is 'true' but instance type '{}' "
                    "(family '{}') doesn't support it — AWS's own current supported-family list "
                    "is: {}. Set cloud_instance_type to one of those (e.g. \"m8id.8xlarge\") "
                    "explicitly; this backend's own default T3 family never supports nested "
                    "virtualization.".format(
                        instance_type, family, ", ".join(sorted(self._NESTED_VIRT_SUPPORTED_FAMILIES))))

        iso_image = self.resolve_image_name(iso_image, instance_type=instance_type)
        image_result = self._aws("ec2", "describe-images", "--image-ids", iso_image)
        images = (image_result or {}).get("Images", [])
        if not images:
            die("AMI '{}' not found for VM '{}' — check SOURCE_IMAGE and AWS_REGION".format(iso_image, vm_name))
        root_device = images[0].get("RootDeviceName", "/dev/xvda")

        # Raise vm_dsk_gb to the AMI's minimum root volume size when the requested size is smaller.
        # AWS rejects a smaller volume with InvalidBlockDeviceMapping. This is the one place that knows
        # the AMI's minimum, so it covers every caller, including ensure_cloud_dns_vm().
        for bdm in images[0].get("BlockDeviceMappings", []):
            if bdm.get("DeviceName") == root_device:
                ami_min_gb = (bdm.get("Ebs") or {}).get("VolumeSize")
                if ami_min_gb and int(vm_dsk_gb) < ami_min_gb:
                    log("- VM_DSK is {} GiB but AMI '{}' needs at least {} GiB — raising to {} GiB "
                        "(a smaller volume would fail at instance launch)".format(
                            vm_dsk_gb, iso_image, ami_min_gb, ami_min_gb))
                    vm_dsk_gb = ami_min_gb
                break

        args = [
            "ec2", "run-instances",
            "--image-id", iso_image,
            "--instance-type", instance_type,
            # The installed aws CLI takes --count, not the --min-count/--max-count pair; run-instances
            # help lists only --count.
            "--count", "1",
            "--user-data", self._user_data_by_vm.get(vm_name, ""),
            "--block-device-mappings",
            json.dumps(self._block_device_mappings(root_device, vm_dsk_gb, data_disks)),
            "--tag-specifications",
            "ResourceType=instance,Tags=[{{Key=Name,Value={}}}]".format(vm_name),
        ]
        if self.subnet_id:
            # Always pass --associate-public-ip-address when a subnet is given. A subnet with
            # MapPublicIpOnLaunch=false would otherwise create a private-IP-only instance, which the
            # SSH-based access model every backend assumes cannot reach.
            args += ["--subnet-id", self.subnet_id, "--associate-public-ip-address"]
        if self.security_group_id:
            args += ["--security-group-ids", self.security_group_id]
        if self.key_name:
            args += ["--key-name", self.key_name]
        if nested_virt_enabled:
            # The exact, documented flag (docs.aws.amazon.com/AWSEC2/latest/UserGuide/
            # amazon-ec2-nested-virtualization.html's own "AWS CLI" example) — not a guess.
            args += ["--cpu-options", "NestedVirtualization=enabled"]

        log("Creating VM '{}' on AWS EC2 (instance_type={}{})".format(
            vm_name, instance_type, ", nested virtualization enabled" if nested_virt_enabled else ""))
        try:
            run_result = self._aws(*args)
        except RuntimeError as e:
            die(marketplace_optin_message(iso_image, vm_name, str(e)) or str(e))

        # Cache the exact InstanceId returned by run-instances. Finding the instance again by its
        # Name tag can return a different instance when an older one with the same name still exists.
        # Later lookups for this vm_name within this backend instance (get_ip(), vm_exists(), ...)
        # target this exact instance. See _find_instance()'s docstring.
        new_instances = (run_result or {}).get("Instances", [])
        if new_instances:
            self._instance_id_by_vm[vm_name] = new_instances[0].get("InstanceId")

        # RunInstances returns the instance, but its IP fields are empty while the state is still
        # pending, so get_ip() polling is required. See create_vm()'s return-value contract on
        # VMBackend.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking logic. EC2 has no
        "cluster capacity" concept the way libvirt/Harvester do — a real constraint would be this
        account's own per-region vCPU service quota, not queried here (a real follow-up, not
        implemented — see HetznerBackend.host_resources()'s identical reasoning). Returns a large
        constant so an "aws" node is never wrongly treated as out of capacity.
        """
        return 9999, 999999, 999999


class GCPBackend(VMBackend):
    """
    Talks to Google Compute Engine by running the `gcloud` CLI (`gcloud compute instances ...`). This
    follows the convention AWSBackend uses for `aws`. GCP request signing is service-account based, so the
    CLI handles it.

    Auth: GCP_SERVICE_ACCOUNT_KEY is the path to a service-account JSON key file. The backend runs
    `gcloud auth activate-service-account --key-file=...` the first time it is resolved. The call is
    idempotent, and gcloud's credential store keeps the activation across invocations. GCP_PROJECT and
    GCP_ZONE are required.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method: only "cloud-init", passed as `--metadata-from-file user-data=<path>`. It points at
        the cloud-init file prepare_cloud_init() generates, so no copy or upload step is needed.
      - SOURCE_IMAGE: must be a GCE image name the operator can access, such as "debian-12" or a custom image.
        The backend does not build or import images. GCP_IMAGE_PROJECT is optional and names the project that
        owns the image when it is not GCP_PROJECT (e.g. "debian-cloud" for Google's public Debian images).
        When omitted, GCP_PROJECT is assumed to own the image.
      - vm_cpu and vm_mem: GCP supports custom machine types (`e2-custom-<cpu>-<mem_mb>`). The backend builds
        one from vm_cpu and vm_mem instead of picking from a table. GCE requires memory in 256 MB multiples,
        so the memory is rounded up. An even vCPU count above 1 is required, so the vCPU count is rounded up to
        the next even number. See _normalize_custom_shape().
      - vm_dsk_gb maps directly to `--boot-disk-size`, as in AWSBackend.
      - Networking: GCP_NETWORK and GCP_SUBNET are optional. When omitted, gcloud uses the project's "default"
        auto-mode VPC.
      - MAC addresses: GCE does not allow a custom MAC on its VirtIO NIC. The backend has no MAC concept, as on
        every cloud backend.
    """

    NAME = "gcp"

    PLACE_SETTING = "GCP_ZONE"

    def __init__(self, project, zone, service_account_key=None, image_project=None, network=None,
                 subnet=None, vm_img_loc=None, lab_setup_path=None):
        self.project = project
        self.zone = zone
        self.service_account_key = service_account_key
        self.image_project = image_project
        self.network = network
        self.subnet = subnet
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        project = config.get("GCP_PROJECT")
        zone = config.get("GCP_ZONE")
        if not project or not zone:
            die("backend 'gcp' requires both GCP_PROJECT and GCP_ZONE to be set in "
                "/etc/lab_creation.cfg (VM '{}')".format(vm_name))
        service_account_key = config.get("GCP_SERVICE_ACCOUNT_KEY")
        if service_account_key:
            result = subprocess.run(
                ["gcloud", "auth", "activate-service-account", "--key-file", service_account_key],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True,
            )
            if result.returncode != 0:
                die("gcloud auth activate-service-account failed: {}".format(result.stderr.strip()))
        return cls(project, zone, service_account_key=service_account_key,
                   image_project=config.get("GCP_IMAGE_PROJECT"), network=config.get("GCP_NETWORK"),
                   subnet=config.get("GCP_SUBNET"), vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _gcloud(self, *args, **kwargs):
        """One `gcloud` CLI invocation, project applied uniformly. Returns the parsed JSON stdout
        (or None for no output), raises RuntimeError with the real CLI stderr on a non-zero exit —
        same contract as HetznerBackend._api()/AWSBackend._aws()."""
        cmd = ["gcloud"] + list(args) + ["--project", self.project, "--format", "json", "--quiet"]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("gcloud {} failed: {}".format(" ".join(args), result.stderr.strip()))
        return json.loads(result.stdout) if result.stdout.strip() else None

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: an image is created from an instance's own boot disk."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: `gcloud compute images create --source-uri` registers a raw
        disk straight out of Cloud Storage, so no separate migration service is involved.
        """
        return True

    def find_image(self, name: str) -> str:
        """
        VMBackend.find_image() override: this project's own image of that name, by asking for it directly.

        Describing it rather than listing is deliberate: `gcloud compute images list` also returns the public
        images of Google's own projects, and this must only ever answer about an image in this project.
        """
        try:
            found = self._gcloud("compute", "images", "describe", name)
        except RuntimeError:
            return ""
        return str((found or {}).get("name") or "")

    def _boot_disk(self, instance: dict) -> str:
        """The name of `instance`'s boot disk, read off the instance rather than assumed from its name."""
        for disk in instance.get("disks") or []:
            if disk.get("boot") or not disk.get("deviceName"):
                return str(disk.get("source") or "").rstrip("/").rsplit("/", 1)[-1]
        return ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: an image of this VM's boot disk.

        The instance is stopped first and started again afterwards. GCE refuses an image of a disk attached to a
        running instance unless --force is passed, and --force captures the disk as it happens to be at that
        moment: a product worth keeping an image of is usually one with a database on it, and an image that has
        to repair itself on first boot is worth less than the interruption. This is the same trade AWS makes by
        rebooting the instance during create-image.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("no GCP instance for VM '{}' to make an image from".format(vm_name))
        disk = self._boot_disk(instance)
        if not disk:
            die("could not tell which disk of VM '{}' is its boot disk".format(vm_name))
        zone = str(instance.get("zone") or "").rstrip("/").rsplit("/", 1)[-1] or self.zone
        was_running = state_matches(self.vm_state(vm_name), RUNNING_STATES)
        if was_running:
            log("  - stopping {} so its disk is captured consistently".format(vm_name))
            self.stop_vm(vm_name)
            wait_for_power_state(self, vm_name, POWERED_OFF_STATES)
        try:
            created = self._gcloud("compute", "images", "create", name,
                                   "--source-disk", disk, "--source-disk-zone", zone,
                                   "--labels", "lab-in-a-box={}".format(name),
                                   "--description", "Built by lab-in-a-box from {}".format(vm_name))
        finally:
            if was_running:
                log("  - starting {} again".format(vm_name))
                self.start_vm(vm_name)
        image = str((created or {}).get("name") or "")
        if not image:
            die("gcloud compute images create returned no image for '{}'".format(vm_name))
        return image

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: register a raw disk already in Cloud Storage as an image. `source` is
        its gs:// URI, and GCE requires the disk to be a gzip-compressed tarball whose name ends in .tar.gz,
        containing the raw disk.
        """
        if not str(source).startswith("gs://") or not str(source).endswith(".tar.gz"):
            die("GCP registers a raw disk from Cloud Storage: expected a gs://... .tar.gz source, got "
                "'{}'".format(source))
        created = self._gcloud("compute", "images", "create", name, "--source-uri", source,
                               "--labels", "lab-in-a-box={}".format(name))
        image = str((created or {}).get("name") or "")
        if not image:
            die("gcloud compute images create returned no image for '{}'".format(name))
        return image

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("GCPBackend only supports config_method=\"cloud-init\" (got '{}') for VM '{}'".format(
                config_method or "<empty>", vm_name))

    def _find_instance(self, vm_name):
        result = self._gcloud("compute", "instances", "list", "--filter", "name={}".format(vm_name))
        instances = result or []
        return instances[0] if instances else None

    @staticmethod
    def _normalize_custom_shape(vm_cpu, vm_mem_mb):
        """
        Round a requested (vCPU, memory) pair to GCE's custom machine-type constraints: memory in exact 256 MB multiples,
        and an even vCPU count above 1. Both values are rounded up, so the VM is never smaller than requested. Lab JSON
        values that do not follow GCP's rules are accepted.
        """
        cpu = int(vm_cpu)
        if cpu > 1 and cpu % 2 != 0:
            cpu += 1
        mem_mb = int(vm_mem_mb)
        if mem_mb % 256 != 0:
            mem_mb += 256 - (mem_mb % 256)
        return cpu, mem_mb

    def _access_token(self):
        """An OAuth access token of the active gcloud account. Raises RuntimeError when gcloud gives none."""
        result = subprocess.run(["gcloud", "auth", "print-access-token"], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("gcloud auth print-access-token failed: {}".format(result.stderr.strip()))
        return result.stdout.strip()

    # The persistent disk type of each class of storage a lab asks for, the class of an extra disk that names none,
    # and the one type gcp_unit_prices() reads a price for, which is also what a boot disk of no class is priced as.
    SYSTEM_DISK_CLASSES = {"standard": "pd-standard", "ssd": "pd-balanced", "fast": "pd-ssd"}
    DATA_DISKS = True
    DATA_DISK_CLASS = "ssd"
    PRICED_DISK_TYPE = "pd-balanced"

    def _disk_args(self, vm_dsk_gb, data_disks) -> list:
        """
        The `instances create` arguments for the disks of one VM: the boot disk's size, and its type when the lab
        asks for a class of storage, then one empty disk per entry of `data_disks` (see data_disks_of()), deleted
        with the instance and named "data<N>" inside it.
        """
        args = ["--boot-disk-size", "{}GB".format(int(vm_dsk_gb))]
        if self.disk_type in self.SYSTEM_DISK_CLASSES:
            args += ["--boot-disk-type", self.SYSTEM_DISK_CLASSES[self.disk_type]]
        for number, disk in enumerate(data_disks or [], 1):
            args += ["--create-disk", "size={}GB,type={},auto-delete=yes,device-name=data{}".format(
                disk["size"], self._data_disk_type(disk), number)]
        return args

    def _data_disk_type(self, disk) -> str:
        """The persistent disk type of one data_disks entry: that of its class, of DATA_DISK_CLASS without one."""
        return self.SYSTEM_DISK_CLASSES.get(disk["type"], self.SYSTEM_DISK_CLASSES[self.DATA_DISK_CLASS])

    def _unit_price(self, name):
        """The (price per hour, currency) of one unit of `name` ("core", "ram", "disk", "address") in this region."""
        region = self._region()
        prices = cloud_prices.cached(
            ("gcp-prices", region),
            lambda: cloud_prices.gcp_unit_prices(cloud_prices.gcp_skus(self._access_token()), region))
        return cloud_prices.gcp_unit_price(prices, name, region)

    def _disk_cost_line(self, size_gb, disk_type) -> dict:
        """The cost line of one persistent disk of `disk_type`; unknown for a type other than PRICED_DISK_TYPE."""
        def disk():
            if disk_type != self.PRICED_DISK_TYPE:
                raise LookupError("only {} is priced here, not {}".format(self.PRICED_DISK_TYPE, disk_type))
            rate, currency = self._unit_price("disk")
            return rate * int(size_gb), currency

        return cloud_prices.priced(
            cloud_prices.DISK, "{} persistent disk, {} GiB".format(disk_type[len("pd-"):], size_gb), disk)

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: each disk as the persistent disk _disk_args() makes it."""
        return [self._disk_cost_line(disk["size"], self._data_disk_type(disk)) for disk in data_disks or []]

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: on-demand prices from the Cloud Billing Catalog for the E2 custom shape
        create_vm() builds, per vCPU and per GiB of memory, with its boot disk (_disk_cost_line(), a balanced
        persistent disk when the lab names no class) and one external IPv4 address. An explicit cloud_instance_type
        is an unknown compute line: the catalog prices parts, not machine types.
        """
        cpu, mem_mb = self._normalize_custom_shape(vm_cpu, vm_mem_mb)
        machine_type = cloud_instance_type or "e2-custom-{}-{}".format(cpu, mem_mb)
        part = self._unit_price

        def compute():
            if cloud_instance_type:
                raise LookupError("only the E2 custom shape this backend builds is priced, not an explicit "
                                  "machine type")
            (core, currency), (ram, _currency) = part("core"), part("ram")
            return core * cpu + ram * mem_mb / 1024.0, currency

        return [
            cloud_prices.priced(cloud_prices.COMPUTE, machine_type, compute),
            self._disk_cost_line(vm_dsk_gb, self.SYSTEM_DISK_CLASSES.get(self.disk_type, self.PRICED_DISK_TYPE)),
            cloud_prices.priced(cloud_prices.ADDRESS, "external IPv4", lambda: part("address")),
        ]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the external (public) IP of the instance, from networkInterfaces[].accessConfigs[].natIP. Falls back to the
        internal networkIP when the NIC has no external IP. Returns None if the instance does not exist or has no IP yet.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        nics = instance.get("networkInterfaces") or []
        if not nics:
            return None
        access_configs = nics[0].get("accessConfigs") or []
        if access_configs and access_configs[0].get("natIP"):
            return access_configs[0]["natIP"]
        return nics[0].get("networkIP") or None

    def list_used_macs(self):
        """GCE has no customer-assignable MAC-address concept on its standard VirtIO NIC —
        nothing to check a new one against."""
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)  # GCE assigns its own networking — see _cloud_no_mac()'s docstring

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as the other backends': True = keep, False = destroy and recreate."""
        instance = self._find_instance(vm_name)
        status = (instance or {}).get("status")
        if not instance or status != "RUNNING":
            log("  {}KEEP CHECK{} \"{}{}{}\": not RUNNING on GCE (status: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        try:
            self._gcloud("compute", "instances", "reset", vm_name, "--zone", self.zone)
        except RuntimeError as e:
            die(str(e))

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the instance's internal address, networkInterfaces[0].networkIP.
        None when the instance does not exist or reports no interface.
        """
        instance = self._find_instance(vm_name)
        nics = (instance or {}).get("networkInterfaces") or []
        return (nics[0].get("networkIP") or None) if nics else None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the ipCidrRange of the subnetwork the instance's first interface is
        on. The subnetwork is read from the instance rather than from GCP_SUBNET, because an auto-mode VPC assigns
        one per region and the lab need not name it. Falls back to the configured GCP_SUBNET when the instance has
        none to report. None when neither answers.
        """
        subnet_url = ""
        if vm_name:
            instance = self._find_instance(vm_name)
            nics = (instance or {}).get("networkInterfaces") or []
            subnet_url = (nics[0].get("subnetwork") or "") if nics else ""
        subnet = subnet_url.rsplit("/", 1)[-1] if subnet_url else self.subnet
        if not subnet:
            return None
        region = self.zone.rsplit("-", 1)[0]
        try:
            result = self._gcloud("compute", "networks", "subnets", "describe", subnet, "--region", region)
        except RuntimeError as e:
            _lc.warn("could not read GCP subnet '{}' in region '{}': {}".format(subnet, region, e))
            return None
        return (result or {}).get("ipCidrRange") or None

    def disable_source_dest_check(self, vm_name):
        """
        VMBackend.disable_source_dest_check() override — sets canIpForward on an EXISTING instance, which is what
        Compute Engine calls the same filter: without it the instance may send and receive only packets addressed to
        or from itself, so a gateway forwarding for other nodes is dropped before the guest sees the traffic.

        gcloud has no flag for it on `instances update`, so the instance's own configuration is exported, the field
        set, and the result applied with --most-disruptive-allowed-action=REFRESH; Compute Engine lists canIpForward
        among the properties a refresh alone can change, so the instance is not restarted. A VM this project creates
        as a gateway already has it from create_vm(can_ip_forward=True), which leaves this method nothing to do.

        Best effort, like the AWS override: a vm_name that does not resolve to a live instance, or a gcloud that
        refuses, is a warning rather than a die(). This is the gateway's own maintenance step, not a provisioning
        dependency of the node being created.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return
        if instance.get("canIpForward"):
            return
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
            path = tmp.name
        try:
            self._gcloud("compute", "instances", "export", vm_name, "--zone", self.zone, "--destination", path)
            text = Path(path).read_text()
            if re.search(r"^canIpForward:", text, re.M):
                text = re.sub(r"^canIpForward:.*$", "canIpForward: true", text, count=1, flags=re.M)
            else:
                text = "canIpForward: true\n" + text
            Path(path).write_text(text)
            self._gcloud("compute", "instances", "update-from-file", vm_name, "--zone", self.zone,
                         "--source", path, "--most-disruptive-allowed-action", "REFRESH")
        except (RuntimeError, OSError) as e:
            _lc.warn("could not enable IP forwarding on GCP instance '{}': {}".format(vm_name, e))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance or {}).get("status", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        try:
            self._gcloud("compute", "instances", "start", vm_name, "--zone", self.zone)
        except RuntimeError as e:
            die(str(e))

    def stop_vm(self, vm_name):
        try:
            self._gcloud("compute", "instances", "stop", vm_name, "--zone", self.zone)
        except RuntimeError as e:
            die(str(e))

    def stop_billing_note(self):
        return ("Google Cloud: a stopped (TERMINATED) instance costs nothing for its compute; its persistent "
                "disks, images and any reserved static address still do. An ephemeral public address is released, "
                "so it comes back different, which is why starting re-registers the lab's DNS.")

    def open_vm_ports(self, vm_name, ports):
        """
        Create one firewall rule per VM (lab-<vm>), allowing `ports` from anywhere to instances carrying the network tag of
        the same name. The tag is added to the VM.
        """
        if not ports:
            return
        name = _gce_name(vm_name.split(".")[0])
        allow = ",".join("{}:{}".format(proto, port) for port, proto in parse_open_ports(ports))
        try:
            existing = self._gcloud("compute", "firewall-rules", "list", "--filter", "name={}".format(name))
            if existing:
                self._gcloud("compute", "firewall-rules", "update", name, "--allow", allow)
            else:
                self._gcloud("compute", "firewall-rules", "create", name,
                             "--network", self.network or "default", "--direction", "INGRESS",
                             "--allow", allow, "--source-ranges", "0.0.0.0/0", "--target-tags", name)
            self._gcloud("compute", "instances", "add-tags", vm_name, "--zone", self.zone, "--tags", name)
        except RuntimeError as e:
            die(str(e))

    def _region(self):
        """This backend's region, which Compute Engine derives from the zone by dropping its last component."""
        return self.zone.rsplit("-", 1)[0]

    def _address_name(self, vm_name):
        """The name of the reserved address resource belonging to `vm_name` (_gce_name() rules, plus "-ip")."""
        return "{}-ip".format(_gce_name(vm_name.split(".")[0]))

    def ensure_stable_address(self, vm_name):
        """
        VMBackend.ensure_stable_address() override — promote the external address the instance already answers on
        into a reserved address of the same value (`compute addresses create --addresses <ip>`). The instance keeps
        the address it has, so nothing resolving to it changes; it simply stops being released when the instance
        stops.

        When a reservation for this VM exists but holds some other address, the instance is moved onto it by
        replacing its access config, which is the only way Compute Engine lets a running instance change external
        address. The access config is named from the instance's own, since the name is not fixed across the ways an
        instance can be created.
        """
        name, region = self._address_name(vm_name), self._region()
        try:
            reserved = (self._gcloud("compute", "addresses", "describe", name, "--region", region) or {})
        except RuntimeError:
            reserved = {}
        current = self.get_ip(vm_name)

        if reserved.get("address"):
            if reserved["address"] == current:
                return reserved["address"]
            instance = self._find_instance(vm_name) or {}
            nics = instance.get("networkInterfaces") or []
            configs = (nics[0].get("accessConfigs") if nics else None) or []
            config_name = (configs[0].get("name") if configs else None) or "external-nat"
            try:
                if configs:
                    self._gcloud("compute", "instances", "delete-access-config", vm_name,
                                 "--zone", self.zone, "--access-config-name", config_name)
                self._gcloud("compute", "instances", "add-access-config", vm_name, "--zone", self.zone,
                             "--access-config-name", config_name, "--address", reserved["address"])
            except RuntimeError as e:
                die(str(e))
            log("- Moved \"{}{}{}\" onto its reserved address {}".format(
                _RED, vm_name, _RESET, reserved["address"]))
            return reserved["address"]

        if not current:
            die("GCE instance '{}' has no external address to reserve".format(vm_name))
        try:
            self._gcloud("compute", "addresses", "create", name, "--addresses", current, "--region", region)
        except RuntimeError as e:
            die(str(e))
        log("- Reserved address {} for \"{}{}{}\"".format(current, _RED, vm_name, _RESET))
        return current

    def release_stable_address(self, vm_name):
        """
        VMBackend.release_stable_address() override — delete this VM's reserved address resource. A reserved address
        that no instance uses is still billed, so it goes with the instance.
        """
        try:
            self._gcloud("compute", "addresses", "delete", self._address_name(vm_name),
                         "--region", self._region())
        except RuntimeError as e:
            if "was not found" not in str(e) and "not found" not in str(e).lower():
                _lc.warn("could not delete the reserved address of '{}': it stays reserved and billed: {}".format(
                    vm_name, e))

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        # Before the instance: a reserved address outlives it and is billed on its own.
        self.release_stable_address(vm_name)
        if not self.vm_exists(vm_name):
            return  # already gone — idempotent, matches every other backend's delete_vm()
        try:
            self._gcloud("compute", "instances", "delete", vm_name, "--zone", self.zone)
        except RuntimeError as e:
            die(str(e))

    def public_images(self) -> list:
        """VMBackend.public_images() override: every public image family, as the family's own resource path."""
        arch = {"X86_64": "x86_64", "ARM64": "arm64"}
        families = {}
        for image in self._gcloud("compute", "images", "list") or []:
            link = str(image.get("selfLink") or "")
            if not image.get("family") or "/projects/" not in link:
                continue
            project = link.split("/projects/", 1)[1].split("/", 1)[0]
            path = "projects/{}/global/images/family/{}".format(project, image["family"])
            families[path] = {"id": path, "name": "{} {}".format(image["family"], image.get("description") or ""),
                              "arch": arch.get(str(image.get("architecture") or ""), "")}
        return list(families.values())

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        """No-op beyond validation — SOURCE_IMAGE is a real GCE image name here, not a file to copy
        anywhere (see this class's own docstring)."""
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'gcp' backend — set it to a real GCE "
                "image name (e.g. \"debian-12\")".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Unlike AWS/Hetzner, nothing to stash — create_vm() points --metadata-from-file directly
        at the same cloud-init file this validates exists (matches every other backend's call-
        order assumption: this always runs before create_vm(), see setup_vm.py's provision_vm())."""
        self._require_cloud_init(config_method, vm_name)
        userdata_path = Path(self.lab_setup_path) / "cloud-init" / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))

    def places(self) -> list:
        """VMBackend.places() override: the zones this project can use that are up, by name ("europe-west3-a")."""
        return [str(zone["name"]) for zone in self._gcloud("compute", "zones", "list") or []
                if zone.get("name") and str(zone.get("status") or "UP") == "UP"]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", open_ports=None,
        can_ip_forward=False, data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Used as the GCE machine-type string
        # verbatim (a predefined type such as n2-standard-4, or a correctly shaped custom one),
        # skipping _normalize_custom_shape().
        if cloud_instance_type:
            machine_type = cloud_instance_type
        else:
            cpu, mem_mb = self._normalize_custom_shape(vm_cpu, vm_mem)
            machine_type = "e2-custom-{}-{}".format(cpu, mem_mb)
        userdata_path = Path(self.lab_setup_path) / "cloud-init" / "{}_user-data".format(vm_name)

        args = [
            "compute", "instances", "create", vm_name,
            "--zone", self.zone,
            "--machine-type", machine_type,
            "--image", iso_image,
            *self._disk_args(vm_dsk_gb, data_disks),
            "--metadata-from-file", "user-data={}".format(userdata_path),
        ]
        # An image named by its full resource path (projects/<project>/global/images/...) carries its own project.
        if self.image_project and not iso_image.startswith("projects/"):
            args += ["--image-project", self.image_project]
        if self.network:
            args += ["--network", self.network]
        if self.subnet:
            args += ["--subnet", self.subnet]
        if can_ip_forward:
            # Compute Engine drops any packet an instance sends or receives that is not addressed to or from the
            # instance itself unless canIpForward is set, which a forwarding gateway needs. Set here rather than
            # afterwards because the create call takes it directly; disable_source_dest_check() is the same change
            # on an instance that already exists.
            args += ["--can-ip-forward"]

        log("Creating VM '{}' on GCP (machine_type={})".format(vm_name, machine_type))
        try:
            self._gcloud(*args)
        except RuntimeError as e:
            die(str(e))

        # open_ports at create time, for a VM that never reaches setup_vm.py's own open_vm_ports() call: the
        # cloud DNS VM (backends._ensure_cloud_dns_vm(), port 53) and the overlay hub (overlay._create_gateway_vm(),
        # the WireGuard port) are created straight through create_vm(), and on this backend a port is closed until
        # a rule says otherwise. Idempotent, and a no-op when the lab asked for no ports.
        if open_ports:
            self.open_vm_ports(vm_name, open_ports)

        # instances create is synchronous, but get_ip() still polls rather than trusting that the
        # IP is already present, matching AWSBackend.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking logic. GCE has no
        "cluster capacity" concept the way libvirt/Harvester do — a real constraint would be this
        project's own per-region quota, not queried here (a real follow-up, not implemented — see
        HetznerBackend/AWSBackend's identical reasoning). Returns a large constant so a "gcp" node
        is never wrongly treated as out of capacity.
        """
        return 9999, 999999, 999999


class AlibabaBackend(VMBackend):
    """
    Talks to Alibaba Cloud ECS by running the `aliyun` CLI (`aliyun ecs ...`). This follows the convention
    AWSBackend and GCPBackend use. Alibaba Cloud request signing is a proprietary scheme, so the CLI handles it.

    Auth: ALIBABA_ACCESS_KEY_ID and ALIBABA_ACCESS_KEY_SECRET are required. They are passed as --access-key-id
    and --access-key-secret flags on each call. ALIBABA_REGION is required.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method: only "cloud-init", passed as `--UserData`. Alibaba Cloud requires that value to be
        Base64-encoded, and this backend encodes it. The cloud-init file on disk stays plain text.
      - SOURCE_IMAGE: must be an Alibaba Cloud ImageId the operator can access. The backend does not build or
        import images.
      - Networking is required. Alibaba Cloud VPC instances need an explicit security group and VSwitch.
        ALIBABA_SECURITY_GROUP_ID and ALIBABA_VSWITCH_ID are both mandatory.
      - vm_cpu and vm_mem: Alibaba Cloud sells fixed (cpu, memory) InstanceType SKUs. The backend picks the
        smallest sufficient one from INSTANCE_TYPES.
      - vm_dsk_gb maps directly to `--SystemDisk.Size`, as in AWS and GCP.
      - InstanceName is a native field, so a VM is found with `DescribeInstances --InstanceName <vm_name>`.
      - MAC addresses: ECS does not allow a custom MAC. The backend has no MAC concept, as on every cloud
        backend.
    """

    NAME = "alibaba"

    PLACE_SETTING = "ALIBABA_REGION"

    # Smallest-to-largest by (cores, memory_gb) — enough of Alibaba's own current general-purpose
    # lineup to cover this project's typical lab-sized nodes; extend as needed. Used only when
    # ALIBABA_INSTANCE_TYPES isn't set — see resolve() and README's Compute backends table for
    # the override and the real URL to Alibaba's own current ECS instance-family catalog.
    INSTANCE_TYPES = [
        ("ecs.g6.large", 2, 8), ("ecs.g6.xlarge", 4, 16), ("ecs.g6.2xlarge", 8, 32),
    ]

    def __init__(self, access_key_id, access_key_secret, region, security_group_id, vswitch_id,
                 instance_types=None, vm_img_loc=None, lab_setup_path=None):
        self.access_key_id = access_key_id
        self.access_key_secret = access_key_secret
        self.region = region
        self.security_group_id = security_group_id
        self.vswitch_id = vswitch_id
        self.instance_types = instance_types  # ALIBABA_INSTANCE_TYPES override, or None -> INSTANCE_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        access_key_id = config.get("ALIBABA_ACCESS_KEY_ID")
        access_key_secret = config.get("ALIBABA_ACCESS_KEY_SECRET")
        region = config.get("ALIBABA_REGION")
        security_group_id = config.get("ALIBABA_SECURITY_GROUP_ID")
        vswitch_id = config.get("ALIBABA_VSWITCH_ID")
        missing = [k for k, v in (
            ("ALIBABA_ACCESS_KEY_ID", access_key_id), ("ALIBABA_ACCESS_KEY_SECRET", access_key_secret),
            ("ALIBABA_REGION", region), ("ALIBABA_SECURITY_GROUP_ID", security_group_id),
            ("ALIBABA_VSWITCH_ID", vswitch_id),
        ) if not v]
        if missing:
            die("backend 'alibaba' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        # ALIBABA_INSTANCE_TYPES: optional full override of the built-in INSTANCE_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "ecs.g6.large:2:8". See _parse_sku_table() for the exact
        # format and the README for Alibaba's current ECS instance-family catalog.
        instance_types = _parse_sku_table(config.get("ALIBABA_INSTANCE_TYPES"), "ALIBABA_INSTANCE_TYPES")
        return cls(access_key_id, access_key_secret, region, security_group_id, vswitch_id,
                   instance_types=instance_types, vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _aliyun(self, *args, product="ecs", **kwargs):
        """One `aliyun` CLI invocation, region/auth applied uniformly. Returns the parsed JSON
        stdout (or None for no output), raises RuntimeError with the real CLI stderr on a non-zero
        exit — same contract as the other cloud backends' own request helpers.

        `product` is the Alibaba Cloud product the action belongs to. Instances are "ecs"; an EIP is
        "vpc" (ensure_stable_address())."""
        cmd = ["aliyun", product] + list(args) + [
            "--region", self.region,
            "--access-key-id", self.access_key_id,
            "--access-key-secret", self.access_key_secret,
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("aliyun {} {} failed: {}".format(
                product, " ".join(args), result.stderr.strip()))
        return json.loads(result.stdout) if result.stdout.strip() else None

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("AlibabaBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: ECS CreateImage makes a custom image from an instance."""
        return True

    def image_import_supported(self) -> bool:
        """VMBackend.image_import_supported() override: ECS ImportImage reads a disk out of OSS."""
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this account's own custom image of that name, once usable."""
        found = self._aliyun("DescribeImages", "--ImageName", name, "--ImageOwnerAlias", "self",
                             "--Status", "Available")
        listed = ((found or {}).get("Images") or {}).get("Image") or []
        return str(listed[0].get("ImageId") or "") if listed else ""

    def _wait_for_image(self, name: str) -> str:
        """Wait until the custom image called `name` is Available, and return its id."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self.find_image(name)
            if found:
                return found
            if time.time() > deadline:
                die("Alibaba image '{}' was still not Available after {} s".format(name, self.IMAGE_WAIT))
            log("  - {} is still being created, waiting".format(name))
            time.sleep(self.IMAGE_INTERVAL)

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """VMBackend.image_from_vm() override: a custom image of this instance's disks."""
        instance = self._find_instance(vm_name)
        if not instance:
            die("no Alibaba instance for VM '{}' to make an image from".format(vm_name))
        created = self._aliyun("CreateImage", "--InstanceId", instance["InstanceId"], "--ImageName", name,
                               "--Description", "Built by lab-in-a-box from {}".format(vm_name))
        if not str((created or {}).get("ImageId") or ""):
            die("ECS CreateImage returned no image id for '{}'".format(vm_name))
        return self._wait_for_image(name)

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: import a raw disk already in OSS. `source` is its OSS location,
        "oss://<bucket>/<object>".
        """
        if not str(source).startswith("oss://"):
            die("Alibaba imports a disk from OSS: expected an oss://<bucket>/<object> source, got "
                "'{}'".format(source))
        bucket, _, obj = str(source)[len("oss://"):].partition("/")
        if not bucket or not obj:
            die("'{}' names no bucket and object".format(source))
        self._aliyun("ImportImage", "--ImageName", name,
                     "--DiskDeviceMapping.1.OSSBucket", bucket,
                     "--DiskDeviceMapping.1.OSSObject", obj,
                     "--DiskDeviceMapping.1.Format", "RAW")
        return self._wait_for_image(name)

    def _find_instance(self, vm_name):
        result = self._aliyun("DescribeInstances", "--InstanceName", vm_name)
        instances = ((result or {}).get("Instances") or {}).get("Instance", [])
        return instances[0] if instances else None

    def _pick_instance_type(self, vm_cpu, vm_mem_mb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.instance_types or self.INSTANCE_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("AlibabaBackend has no known InstanceType big enough for VM '{}' ({} vCPU / {} MiB) — "
            "extend AlibabaBackend.INSTANCE_TYPES or set ALIBABA_INSTANCE_TYPES in "
            "/etc/lab_creation.cfg".format(vm_name, vm_cpu, vm_mem_mb))

    # The disk category of each class of storage a lab asks for, and how many data disks one instance takes.
    SYSTEM_DISK_CLASSES = {"standard": "cloud_efficiency", "ssd": "cloud_ssd", "fast": "cloud_essd"}
    DATA_DISKS = True
    MAX_DATA_DISKS = 16

    def _system_disk_args(self, vm_dsk_gb) -> list:
        """The RunInstances and DescribePrice parameters of the system disk: its size, and its category when the lab
        asks for a class of storage."""
        args = ["--SystemDisk.Size", str(int(vm_dsk_gb))]
        if self.disk_type in self.SYSTEM_DISK_CLASSES:
            args += ["--SystemDisk.Category", self.SYSTEM_DISK_CLASSES[self.disk_type]]
        return args

    def _data_disk_args(self, data_disks) -> list:
        """The RunInstances and DescribePrice parameters of `data_disks` (see data_disks_of()): one DataDisk.N per
        entry, with its size and, when it names a class, its category. Alibaba Cloud releases them with the
        instance."""
        args = []
        for number, disk in enumerate(data_disks or [], 1):
            args += ["--DataDisk.{}.Size".format(number), str(disk["size"])]
            if disk["type"] in self.SYSTEM_DISK_CLASSES:
                args += ["--DataDisk.{}.Category".format(number), self.SYSTEM_DISK_CLASSES[disk["type"]]]
        return args

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: one line for all the disks together, the price DescribePrice
        itemises for the data disks of the instance type."""
        if not data_disks:
            return []

        def disks():
            instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem_mb, "cost estimate")
            return cloud_prices.alibaba_data_disks(self._aliyun(
                "DescribePrice", "--ResourceType", "instance", "--InstanceType", instance_type,
                *self._data_disk_args(data_disks), "--PriceUnit", "Hour"))

        return [cloud_prices.priced(cloud_prices.DISK, "{} data disk(s), {} GiB".format(
            len(data_disks), sum(disk["size"] for disk in data_disks)), disks)]

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: the pay-as-you-go price DescribePrice gives for the instance type with its
        system disk, in the currency of the account's site. A public address has no price of its own here: what it
        costs is the traffic through it.
        """
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem_mb, "cost estimate")
        try:
            answer = self._aliyun(
                "DescribePrice", "--ResourceType", "instance", "--InstanceType", instance_type,
                *self._system_disk_args(vm_dsk_gb), "--PriceUnit", "Hour")
            return cloud_prices.alibaba_lines(answer, instance_type, int(vm_dsk_gb))
        except (LookupError, RuntimeError, OSError, ValueError, TypeError) as e:
            return [cloud_prices.line(cloud_prices.COMPUTE, instance_type, note=str(e))]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IP of the instance, from PublicIpAddress.IpAddress in DescribeInstances. Falls back to the VPC
        private IP (VpcAttributes.PrivateIpAddress.IpAddress) when no public IP is assigned. Returns None if the instance does
        not exist or has no IP yet.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        public_ips = (instance.get("PublicIpAddress") or {}).get("IpAddress") or []
        if public_ips:
            return public_ips[0]
        private_ips = ((instance.get("VpcAttributes") or {}).get("PrivateIpAddress") or {}).get("IpAddress") or []
        return private_ips[0] if private_ips else None

    def list_used_macs(self):
        """ECS has no customer-assignable MAC-address concept — nothing to check against."""
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)  # ECS assigns its own networking — see _cloud_no_mac()'s docstring

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        """Same intent as the other backends': True = keep, False = destroy and recreate."""
        instance = self._find_instance(vm_name)
        status = (instance or {}).get("Status")
        if not instance or status != "Running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not Running on Alibaba Cloud (status: {}) — will "
                "recreate".format(_YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("Alibaba Cloud instance '{}' not found — cannot reboot".format(vm_name))
        try:
            self._aliyun("RebootInstance", "--InstanceId", instance["InstanceId"])
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance or {}).get("Status", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        self._instance_call(vm_name, "StartInstance")

    def stop_vm(self, vm_name):
        """
        Stop the instance in economical mode (StoppedMode=StopCharging), which suspends the charge for its vCPUs,
        memory, GPUs and image licence. A start brings it back, so nothing here is one-way, but two consequences
        are worth knowing: the compute is released, so a start fails while the zone has no capacity, and a
        system-assigned public address is released and comes back different (convert it to an EIP to keep it).
        The mode needs a pay-as-you-go instance in a VPC; ECS stops any other instance the ordinary way instead,
        without an error, and keeps charging for it.
        """
        self._instance_call(vm_name, "StopInstance", "--StoppedMode", "StopCharging")

    def stop_billing_note(self):
        return ("Alibaba Cloud: stopped in economical mode, so vCPUs, memory, GPUs and the image licence stop "
                "costing; the disks, their snapshots and any EIP still do. A pay-as-you-go instance in a VPC only "
                "— any other keeps charging. The public address changes on the next start unless it is an EIP.")

    def _instance_call(self, vm_name, call, *extra):
        instance = self._find_instance(vm_name)
        if not instance:
            die("Alibaba Cloud instance '{}' not found — cannot {}".format(vm_name, call))
        try:
            self._aliyun(call, "--InstanceId", instance["InstanceId"], *extra)
        except RuntimeError as e:
            die(str(e))

    def open_vm_ports(self, vm_name, ports):
        """
        Add ingress rules from anywhere to ALIBABA_SECURITY_GROUP_ID, which is shared by the lab's instances. Rules that
        already exist are left alone. The group is account-wide, so this needs nothing of `vm_name` and the work is
        ensure_ports_open()'s, as on AWS.
        """
        self.ensure_ports_open(ports)

    def ensure_ports_open(self, open_ports):
        """
        VMBackend.ensure_ports_open() override — the same ingress rules open_vm_ports() adds, with no VM named,
        because ALIBABA_SECURITY_GROUP_ID is shared by every instance of the account (see AWSBackend's own override).
        A rule that already exists is reported by the API as a duplicate and left alone.
        """
        for port, proto in parse_open_ports(open_ports):
            try:
                self._aliyun("AuthorizeSecurityGroup", "--SecurityGroupId", self.security_group_id,
                             "--IpProtocol", proto, "--PortRange", "{0}/{0}".format(port),
                             "--SourceCidrIp", "0.0.0.0/0")
            except RuntimeError as e:
                if "duplicate" not in str(e).lower():
                    die(str(e))

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the instance's VPC address, from
        VpcAttributes.PrivateIpAddress.IpAddress. None when the instance does not exist or reports none.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        addrs = ((instance.get("VpcAttributes") or {}).get("PrivateIpAddress") or {}).get("IpAddress") or []
        return addrs[0] if addrs else None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the CidrBlock of the VSwitch the lab's instances are on
        (ALIBABA_VSWITCH_ID, which this backend already requires), since that is the range another site routes to.
        `vm_name` is ignored: the account is configured with its VSwitch directly. None when it cannot be read.
        """
        if not self.vswitch_id:
            return None
        try:
            result = self._aliyun("DescribeVSwitches", "--VSwitchId", self.vswitch_id)
        except RuntimeError as e:
            _lc.warn("could not read Alibaba Cloud VSwitch '{}': {}".format(self.vswitch_id, e))
            return None
        switches = ((result or {}).get("VSwitches") or {}).get("VSwitch") or []
        return (switches[0].get("CidrBlock") or None) if switches else None

    def _find_eip(self, vm_name):
        """
        The EIP named after `vm_name` as its DescribeEipAddresses entry, or None. The list is filtered here rather
        than by the API, so the name of the filter parameter cannot drift out from under this.
        """
        try:
            result = self._aliyun("DescribeEipAddresses", product="vpc")
        except RuntimeError as e:
            _lc.warn("could not list EIPs for '{}': {}".format(vm_name, e))
            return None
        entries = ((result or {}).get("EipAddresses") or {}).get("EipAddress", [])
        return next((e for e in entries if e.get("Name") == vm_name), None)

    def ensure_stable_address(self, vm_name):
        """
        VMBackend.ensure_stable_address() override — an EIP, allocated once under the VM's own name and bound to the
        instance. A pay-as-you-go instance stopped in economical mode, the default for VPC instances, has its
        system-assigned public address released; an EIP is not, and binding one replaces the address the instance
        answers on.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("Alibaba Cloud instance '{}' not found — cannot reserve a stable address for it".format(vm_name))
        instance_id = instance["InstanceId"]

        existing = self._find_eip(vm_name)
        if existing and existing.get("InstanceId") == instance_id:
            return existing.get("IpAddress") or ""

        if existing:
            allocation_id, address = existing["AllocationId"], existing.get("IpAddress") or ""
        else:
            try:
                allocated = self._aliyun("AllocateEipAddress", "--Name", vm_name, product="vpc") or {}
            except RuntimeError as e:
                die(str(e))
            allocation_id, address = allocated.get("AllocationId"), allocated.get("EipAddress") or ""
            if not allocation_id:
                die("backend 'alibaba': AllocateEipAddress returned no AllocationId for '{}'".format(vm_name))
        try:
            self._aliyun("AssociateEipAddress", "--AllocationId", allocation_id,
                         "--InstanceId", instance_id, product="vpc")
        except RuntimeError as e:
            die(str(e))
        log("- Reserved EIP {} for \"{}{}{}\"".format(address, _RED, vm_name, _RESET))
        return address or (self.get_ip(vm_name) or "")

    def release_stable_address(self, vm_name):
        """
        VMBackend.release_stable_address() override — unbind and release this VM's EIP, which is billed for as long
        as it is allocated whether or not anything uses it.
        """
        existing = self._find_eip(vm_name)
        if not existing:
            return
        if existing.get("InstanceId"):
            try:
                self._aliyun("UnassociateEipAddress", "--AllocationId", existing["AllocationId"],
                             "--InstanceId", existing["InstanceId"], product="vpc")
            except RuntimeError as e:
                _lc.warn("could not unbind the EIP of '{}': {}".format(vm_name, e))
        try:
            self._aliyun("ReleaseEipAddress", "--AllocationId", existing["AllocationId"], product="vpc")
            log("- Released EIP {} of '{}'".format(existing.get("IpAddress") or "", vm_name))
        except RuntimeError as e:
            _lc.warn("could not release the EIP of '{}' ({}): it stays allocated and billed: {}".format(
                vm_name, existing.get("IpAddress") or existing["AllocationId"], e))

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        # Before the instance: an EIP outlives it and is billed on its own (see release_stable_address()).
        self.release_stable_address(vm_name)
        instance = self._find_instance(vm_name)
        if not instance:
            return  # already gone — idempotent, matches every other backend's delete_vm()
        try:
            self._aliyun("DeleteInstance", "--InstanceId", instance["InstanceId"], "--Force", "true")
        except RuntimeError as e:
            die(str(e))

    def public_images(self) -> list:
        """VMBackend.public_images() override: Alibaba Cloud's own (system) images in this region, by ImageId."""
        found = self._aliyun("DescribeImages", "--ImageOwnerAlias", "system", "--Status", "Available",
                             "--PageSize", "100")
        listed = ((found or {}).get("Images") or {}).get("Image") or []
        return [{"id": str(i.get("ImageId") or ""), "arch": str(i.get("Architecture") or ""),
                 "name": "{} {}".format(i.get("OSName") or "", i.get("ImageId") or "")}
                for i in listed if i.get("ImageId")]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        """No-op beyond validation — SOURCE_IMAGE is a real Alibaba Cloud ImageId here, not a file to
        copy anywhere (see this class's own docstring)."""
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'alibaba' backend — set it to a real "
                "Alibaba Cloud ImageId".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """
        Store this VM's generated cloud-init user-data, Base64-encoded, for create_vm() to send at launch. Alibaba Cloud's
        API requires Base64, while AWS and GCP accept raw text. This runs before create_vm(), as in setup_vm.py's
        provision_vm().
        """
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        raw = userdata_path.read_bytes()
        self._user_data_by_vm[vm_name] = base64.b64encode(raw).decode("ascii")

    def places(self) -> list:
        """VMBackend.places() override: Alibaba Cloud's regions, by RegionId ("eu-central-1")."""
        found = self._aliyun("DescribeRegions") or {}
        return [str(region["RegionId"]) for region in (found.get("Regions") or {}).get("Region") or []
                if region.get("RegionId")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", open_ports=None, data_disks=None,
        **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        if len(data_disks or []) > self.MAX_DATA_DISKS:
            die("VM '{}': extra_disks lists {} disks, and backend 'alibaba' attaches at most {} to one "
                "instance".format(vm_name, len(data_disks), self.MAX_DATA_DISKS))
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_instance_type() and uses
        # the given Alibaba Cloud InstanceType name verbatim.
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem, vm_name)
        user_data = self._user_data_by_vm.get(vm_name, "")

        log("Creating VM '{}' on Alibaba Cloud ECS (InstanceType={})".format(vm_name, instance_type))
        try:
            self._aliyun(
                "RunInstances",
                "--ImageId", iso_image,
                "--InstanceType", instance_type,
                "--InstanceName", vm_name,
                "--SecurityGroupId", self.security_group_id,
                "--VSwitchId", self.vswitch_id,
                *self._system_disk_args(vm_dsk_gb),
                *self._data_disk_args(data_disks),
                "--UserData", user_data,
            )
        except RuntimeError as e:
            die(str(e))

        # open_ports at create time, for a VM that never reaches setup_vm.py's own open_vm_ports() call: the
        # cloud DNS VM (backends._ensure_cloud_dns_vm(), port 53) and the overlay hub (overlay._create_gateway_vm(),
        # the WireGuard port) are created straight through create_vm(), and on this backend a port is closed until
        # a rule says otherwise. Idempotent, and a no-op when the lab asked for no ports.
        if open_ports:
            self.open_vm_ports(vm_name, open_ports)

        # RunInstances returns only an InstanceIdSets list, with no IP, so get_ip() polls
        # DescribeInstances.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        """
        Best-effort free-capacity signal for select_kvm_host()'s host-picking logic. ECS has no
        "cluster capacity" concept the way libvirt/Harvester do — a real constraint would be this
        account's own per-region instance quota, not queried here (a real follow-up, not
        implemented — see HetznerBackend/AWSBackend/GCPBackend's identical reasoning). Returns a
        large constant so an "alibaba" node is never wrongly treated as out of capacity.
        """
        return 9999, 999999, 999999


class ScalewayBackend(VMBackend):
    """
    Talks to the Scaleway Instance API (api.scaleway.com/instance/v1) directly with the stdlib
    urllib.request. This is the same Bearer-token REST shape as HetznerBackend. Scaleway's X-Auth-Token
    header needs no request signing, so no CLI is required.

    Auth: SCALEWAY_SECRET_KEY and SCALEWAY_PROJECT_ID are required. SCALEWAY_ZONE (e.g. "fr-par-1",
    "nl-ams-1", "pl-waw-1", "it-mil-1") is also required. Scaleway has no default region, unlike AWS and GCP.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method must be "cloud-init", which is sent in Scaleway's user_data server field.
      - SOURCE_IMAGE must be a Scaleway image ID or label.
      - vm_cpu and vm_mem are matched to the smallest sufficient fixed server_type in
        ScalewayBackend.SERVER_TYPES. Scaleway sells fixed-SKU instances, as Hetzner and AWS do.
      - vm_dsk_gb cannot be set independently at creation for most server_types. The local or block volume
        size is bundled with the plan, as on Hetzner. The backend does not attach a separate volume to make up
        a shortfall. It warns instead of silently under-provisioning.
      - MAC addresses are not a customer-assignable concept on Scaleway.
    """

    NAME = "scaleway"

    PLACE_SETTING = "SCALEWAY_ZONE"
    PLACE_PER_NODE = True

    API_BASE = "https://api.scaleway.com/instance/v1"

    # Used only when SCALEWAY_SERVER_TYPES isn't set — see resolve() and README's Compute
    # backends table for the override and the real URL to Scaleway's own current lineup.
    SERVER_TYPES = [
        ("DEV1-S", 2, 2), ("DEV1-M", 3, 4), ("DEV1-L", 4, 8), ("GP1-S", 8, 32),
    ]

    def __init__(self, secret_key, project_id, zone, server_types=None, vm_img_loc=None, lab_setup_path=None):
        self.secret_key = secret_key
        self.project_id = project_id
        self.zone = zone
        self.server_types = server_types  # SCALEWAY_SERVER_TYPES override, or None -> SERVER_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        secret_key = config.get("SCALEWAY_SECRET_KEY")
        project_id = config.get("SCALEWAY_PROJECT_ID")
        zone = config.get("SCALEWAY_ZONE")
        missing = [k for k, v in (("SCALEWAY_SECRET_KEY", secret_key), ("SCALEWAY_PROJECT_ID", project_id),
                                   ("SCALEWAY_ZONE", zone)) if not v]
        if missing:
            die("backend 'scaleway' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        # SCALEWAY_SERVER_TYPES: optional full override of the built-in SERVER_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "DEV1-S:2:2,DEV1-M:3:4". See _parse_sku_table() for the
        # exact format and the README for Scaleway's current commercial-type lineup.
        server_types = _parse_sku_table(config.get("SCALEWAY_SERVER_TYPES"), "SCALEWAY_SERVER_TYPES")
        return cls(secret_key, project_id, zone, server_types=server_types,
                   vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _api(self, method, path, body=None):
        """One JSON request against the Scaleway Instance API. Same contract as
        HetznerBackend._api() (its closest sibling among these backends)."""
        url = "{}/zones/{}{}".format(self.API_BASE, self.zone, path)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-Auth-Token": self.secret_key,
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("Scaleway API {} {} failed ({}): {}".format(method, path, e.code, detail))

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("ScalewayBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_server(self, vm_name):
        result = self._api("GET", "/servers?name={}".format(vm_name))
        servers = (result or {}).get("servers", [])
        return servers[0] if servers else None

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: a snapshot of the root volume becomes an image."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: a snapshot can be created from an object already in Object
        Storage (CreateSnapshot's own bucket and key fields), and that snapshot then becomes an image.
        """
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this project's own image of that name."""
        result = self._api("GET", "/images?name={}".format(name))
        images = [i for i in ((result or {}).get("images") or []) if i.get("name") == name]
        return str(images[0].get("id") or "") if images else ""

    def _wait_for_snapshot(self, snapshot_id: str, name: str) -> str:
        """Wait until snapshot `snapshot_id` is available, and return it."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._api("GET", "/snapshots/{}".format(snapshot_id))
            state = str(((found or {}).get("snapshot") or {}).get("state") or "")
            if state == "available":
                return snapshot_id
            if state == "error":
                die("Scaleway snapshot for image '{}' ended in error".format(name))
            if time.time() > deadline:
                die("Scaleway snapshot for image '{}' was still '{}' after {} s".format(
                    name, state or "unknown", self.IMAGE_WAIT))
            log("  - {} is {}, waiting".format(name, state or "snapshotting"))
            time.sleep(self.IMAGE_INTERVAL)

    def _image_from_snapshot(self, snapshot_id: str, name: str) -> str:
        """Register snapshot `snapshot_id` as the root volume of an image called `name`."""
        created = self._api("POST", "/images", {
            "name": name,
            "root_volume": snapshot_id,
            "arch": "x86_64",
        })
        image_id = str(((created or {}).get("image") or {}).get("id") or "")
        if not image_id:
            die("Scaleway returned no image id for '{}'".format(name))
        return image_id

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: snapshot this server's root volume, then make that snapshot the root
        volume of an image. Scaleway has no one-call equivalent; an image is always built on a snapshot.
        """
        server = self._find_server(vm_name)
        if not server:
            die("no Scaleway server for VM '{}' to make an image from".format(vm_name))
        volumes = server.get("volumes") or {}
        root = (volumes.get("0") or {}).get("id") or ""
        if not root:
            die("could not tell which volume of VM '{}' is its root volume".format(vm_name))
        created = self._api("POST", "/snapshots", {"name": name, "volume_id": root})
        snapshot_id = str(((created or {}).get("snapshot") or {}).get("id") or "")
        if not snapshot_id:
            die("Scaleway returned no snapshot id for '{}'".format(vm_name))
        return self._image_from_snapshot(self._wait_for_snapshot(snapshot_id, name), name)

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: import a disk already in Object Storage as a snapshot, then register
        that snapshot as an image. `source` is "s3://<bucket>/<key>", Scaleway's Object Storage being
        S3-compatible.
        """
        if not str(source).startswith("s3://"):
            die("Scaleway imports a disk from Object Storage: expected an s3://<bucket>/<key> source, got "
                "'{}'".format(source))
        bucket, _, key = str(source)[len("s3://"):].partition("/")
        if not bucket or not key:
            die("'{}' names no bucket and key".format(source))
        created = self._api("POST", "/snapshots", {"name": name, "bucket": bucket, "key": key})
        snapshot_id = str(((created or {}).get("snapshot") or {}).get("id") or "")
        if not snapshot_id:
            die("Scaleway returned no snapshot id for the import of '{}'".format(name))
        return self._image_from_snapshot(self._wait_for_snapshot(snapshot_id, name), name)

    def _pick_server_type(self, vm_cpu, vm_mem_mb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.server_types or self.SERVER_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("ScalewayBackend has no known server_type big enough for VM '{}' ({} vCPU / {} MiB) — "
            "extend ScalewayBackend.SERVER_TYPES or set SCALEWAY_SERVER_TYPES in "
            "/etc/lab_creation.cfg".format(vm_name, vm_cpu, vm_mem_mb))

    PRODUCTS_PER_PAGE = 100

    def _server_products(self):
        """Every server type of this zone with its prices, keyed by name, read page by page."""
        products, page = {}, 1
        while True:
            answer = self._api("GET", "/products/servers?per_page={}&page={}".format(
                self.PRODUCTS_PER_PAGE, page)) or {}
            found = answer.get("servers") or {}
            products.update(found)
            if len(found) < self.PRODUCTS_PER_PAGE:
                return products
            page += 1

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: the hourly price the products list gives for the server type, whose disk
        is part of it. The public address is an unknown line: Scaleway bills it and its API prices none.
        """
        server_type = cloud_instance_type or self._pick_server_type(vm_cpu, vm_mem_mb, "cost estimate")

        def compute():
            products = cloud_prices.cached(("scaleway-products", self.zone), self._server_products)
            return cloud_prices.scaleway_hourly(products, server_type), cloud_prices.SCALEWAY_CURRENCY

        return [cloud_prices.priced(cloud_prices.COMPUTE, server_type, compute),
                cloud_prices.line(cloud_prices.ADDRESS, "public IPv4",
                                  note="Scaleway's API gives no address price")]

    def vm_exists(self, vm_name):
        return self._find_server(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IP of the server, from public_ip.address. Returns None if the server does not exist or has no
        public IP yet, for example while booting, or on a private-network-only server.
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        return (server.get("public_ip") or {}).get("address") or None

    def list_used_macs(self):
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        server = self._find_server(vm_name)
        state = (server or {}).get("state")
        if not server or state != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on Scaleway (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        server = self._find_server(vm_name)
        if not server:
            die("Scaleway server '{}' not found — cannot reboot".format(vm_name))
        try:
            self._api("POST", "/servers/{}/action".format(server["id"]), {"action": "reboot"})
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        server = self._find_server(vm_name)
        return (server or {}).get("state", "unknown") if server else "not found"

    def start_vm(self, vm_name):
        self._server_action(vm_name, "poweron")

    def stop_vm(self, vm_name):
        self._server_action(vm_name, "poweroff")

    def stop_billing_note(self):
        return ("Scaleway: a powered-off Instance costs nothing for its compute; its local storage and any "
                "flexible IP still do. Archiving it instead would move that storage to a snapshot and cost less "
                "again, but the data has to be moved both ways, so this stops in place.")

    def _server_action(self, vm_name, action):
        server = self._find_server(vm_name)
        if not server:
            die("Scaleway server '{}' not found — cannot {}".format(vm_name, action))
        try:
            self._api("POST", "/servers/{}/action".format(server["id"]), {"action": action})
        except RuntimeError as e:
            die(str(e))

    def open_vm_ports(self, vm_name, ports):
        """Scaleway (default security group policy: accept) instances accept inbound traffic unless a firewall/security group
        you set up says otherwise — nothing for lab-in-a-box to open."""
        if ports:
            log("- open_ports: Scaleway (default security group policy: accept) lets inbound traffic in by default — nothing to "
                "open (add rules yourself if this project filters traffic)")

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — asked of the guest itself (guest_private_ip()), not of the Instance
        API. The server object's own private_ip field is deprecated and is reported as null whenever the instance has
        routed IP enabled, which is how Scaleway creates instances now; the address an instance actually holds on a
        Private Network is a lease on that network, reached through the VPC and IPAM APIs rather than this one, and
        a Private Network is not something this project attaches. None when the guest cannot be asked.
        """
        host = self.get_ip(vm_name)
        return (guest_private_ip(host) or None) if host else None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the prefix on the guest's own primary interface
        (guest_subnet_cidr()), for the same reason get_private_ip() asks the guest: the range is a property of a
        Private Network this project does not attach, and the interface the node is actually reached on is the one
        another site has to route to. None when `vm_name` is not given or the guest cannot be asked.
        """
        if not vm_name:
            return None
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None

    def _find_flexible_ip(self, vm_name):
        """The flexible IP tagged with `vm_name`, as its GET /ips entry, or None."""
        try:
            result = self._api("GET", "/ips")
        except RuntimeError as e:
            _lc.warn("could not list flexible IPs for '{}': {}".format(vm_name, e))
            return None
        return next((entry for entry in (result or {}).get("ips", [])
                     if vm_name in (entry.get("tags") or [])), None)

    def ensure_stable_address(self, vm_name):
        """
        VMBackend.ensure_stable_address() override — a flexible IP, created once with the VM's name as its tag and
        attached to the server. A dynamic IP, which is what a server gets when none is given, is released back to
        Scaleway's pool whenever the server is powered off; a flexible IP stays with the account, and attaching one
        replaces the address the server answers on.
        """
        server = self._find_server(vm_name)
        if not server:
            die("Scaleway server '{}' not found — cannot reserve a stable address for it".format(vm_name))

        existing = self._find_flexible_ip(vm_name)
        if existing and (existing.get("server") or {}).get("id") == server["id"]:
            return existing.get("address") or ""

        if not existing:
            try:
                created = self._api("POST", "/ips", {"project": self.project_id, "tags": [vm_name]})
            except RuntimeError as e:
                die(str(e))
            existing = (created or {}).get("ip") or {}
            if not existing.get("id"):
                die("backend 'scaleway': POST /ips returned no IP id for '{}'".format(vm_name))
        try:
            self._api("PATCH", "/ips/{}".format(existing["id"]), {"server": server["id"]})
        except RuntimeError as e:
            die(str(e))
        address = existing.get("address") or ""
        log("- Reserved flexible IP {} for \"{}{}{}\"".format(address, _RED, vm_name, _RESET))
        return address or (self.get_ip(vm_name) or "")

    def release_stable_address(self, vm_name):
        """
        VMBackend.release_stable_address() override — delete this VM's flexible IP, which is billed for as long as
        the account holds it, powered off server or not.
        """
        existing = self._find_flexible_ip(vm_name)
        if not existing:
            return
        try:
            self._api("DELETE", "/ips/{}".format(existing["id"]))
            log("- Released flexible IP {} of '{}'".format(existing.get("address") or "", vm_name))
        except RuntimeError as e:
            _lc.warn("could not delete the flexible IP of '{}' ({}): it stays reserved and billed: {}".format(
                vm_name, existing.get("address") or existing["id"], e))

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        # Before the server: a flexible IP outlives it and is billed on its own.
        self.release_stable_address(vm_name)
        server = self._find_server(vm_name)
        if not server:
            return
        try:
            self._api("DELETE", "/servers/{}".format(server["id"]))
        except RuntimeError as e:
            die(str(e))

    MARKETPLACE_URL = "https://api.scaleway.com/marketplace/v2/images?per_page=100"

    def public_images(self) -> list:
        """VMBackend.public_images() override: the Scaleway Marketplace's images, by label."""
        req = urllib.request.Request(self.MARKETPLACE_URL, headers={"X-Auth-Token": self.secret_key})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                listed = (json.loads(resp.read() or b"{}") or {}).get("images") or []
        except (urllib.error.URLError, ValueError) as e:
            raise RuntimeError("Scaleway Marketplace image list failed: {}".format(e))
        return [{"id": str(i.get("label") or ""), "arch": "",
                 "name": "{} {}".format(i.get("label") or "", i.get("name") or "")}
                for i in listed if i.get("label")]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'scaleway' backend — set it to a real "
                "Scaleway image ID/label".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_server_type() and uses the
        # given Scaleway commercial_type name verbatim.
        server_type = cloud_instance_type or self._pick_server_type(vm_cpu, vm_mem, vm_name)

        body = {
            "name": vm_name,
            "commercial_type": server_type,
            "project": self.project_id,
            "image": iso_image,
        }
        log("Creating VM '{}' on Scaleway (server_type={})".format(vm_name, server_type))
        try:
            result = self._api("POST", "/servers", body)
        except RuntimeError as e:
            die(str(e))
        server = (result or {}).get("server", {})
        server_id = server.get("id")
        user_data = self._user_data_by_vm.get(vm_name, "")
        if server_id and user_data:
            # user_data is set with a separate PATCH to /servers/{id}/user_data/cloud-init, not inline
            # in the create body as Hetzner and AWS do it.
            try:
                url = "{}/zones/{}/servers/{}/user_data/cloud-init".format(self.API_BASE, self.zone, server_id)
                req = urllib.request.Request(url, data=user_data.encode("utf-8"), method="PATCH", headers={
                    "X-Auth-Token": self.secret_key, "Content-Type": "text/plain",
                })
                urllib.request.urlopen(req, timeout=30)
            except urllib.error.HTTPError as e:
                die("failed to set cloud-init user_data for '{}': {}".format(
                    vm_name, e.read().decode("utf-8", errors="replace")))
        try:
            self._api("POST", "/servers/{}/action".format(server_id), {"action": "poweron"})
        except RuntimeError as e:
            die(str(e))

        # A public IP is not reported until poweron completes, so get_ip() polling is required.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        return 9999, 999999, 999999


class UpCloudBackend(VMBackend):
    """
    Talks to the UpCloud API (api.upcloud.com/1.3) directly with the stdlib urllib.request, using HTTP
    Basic Auth. This is UpCloud's simplest documented method. The token-based alternative is not supported, so
    the backend has one auth path, as HetznerBackend and ScalewayBackend do.

    Auth: UPCLOUD_USERNAME and UPCLOUD_PASSWORD are required. They belong to an UpCloud subaccount with API
    access enabled in the control panel. UPCLOUD_ZONE (e.g. "fi-hel1", "uk-lon1", "us-chi1") is also required.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend
    only consumes them:

      - config_method must be "cloud-init".
      - SOURCE_IMAGE must be an UpCloud storage or template UUID the operator can access. It is the clone source
        for storage_devices. It is never a qcow2 or ISO filename.
      - vm_cpu and vm_mem are matched to the smallest sufficient fixed plan in UpCloudBackend.PLANS. UpCloud
        names plans "NxCPU-MGB". This is the same fixed-SKU approach as Hetzner, AWS and Scaleway.
      - vm_dsk_gb maps directly to the storage device's size field, as in AWS and GCP.
      - MAC addresses are not a customer-assignable concept on UpCloud.
      - A server is found by name with a client-side filter over the full GET /server list. The list endpoint
        has no server-side name filter. This is adequate for a lab-sized account, but slow on an account with
        many servers.
    """

    NAME = "upcloud"

    PLACE_SETTING = "UPCLOUD_ZONE"
    PLACE_PER_NODE = True

    API_BASE = "https://api.upcloud.com/1.3"

    # Used only when UPCLOUD_PLANS isn't set — see resolve() and README's Compute backends table
    # for the override and the real URL to UpCloud's own current plan lineup.
    PLANS = [
        ("1xCPU-2GB", 1, 2), ("2xCPU-4GB", 2, 4), ("4xCPU-8GB", 4, 8), ("6xCPU-16GB", 6, 16),
    ]

    def __init__(self, username, password, zone, plans=None, vm_img_loc=None, lab_setup_path=None):
        self.username = username
        self.password = password
        self.zone = zone
        self.plans = plans  # UPCLOUD_PLANS override, or None -> PLANS
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        username = config.get("UPCLOUD_USERNAME")
        password = config.get("UPCLOUD_PASSWORD")
        zone = config.get("UPCLOUD_ZONE")
        missing = [k for k, v in (("UPCLOUD_USERNAME", username), ("UPCLOUD_PASSWORD", password),
                                   ("UPCLOUD_ZONE", zone)) if not v]
        if missing:
            die("backend 'upcloud' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        # UPCLOUD_PLANS: optional full override of the built-in PLANS table, in the form
        # "name:cores:mem_gb,...", e.g. "1xCPU-2GB:1:2,2xCPU-4GB:2:4". See _parse_sku_table() for the
        # exact format and the README for UpCloud's current plans.
        plans = _parse_sku_table(config.get("UPCLOUD_PLANS"), "UPCLOUD_PLANS")
        return cls(username, password, zone, plans=plans, vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _api(self, method, path, body=None):
        url = "{}{}".format(self.API_BASE, path)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        auth = base64.b64encode("{}:{}".format(self.username, self.password).encode("utf-8")).decode("ascii")
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Basic {}".format(auth),
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("UpCloud API {} {} failed ({}): {}".format(method, path, e.code, detail))

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("UpCloudBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_server(self, vm_name):
        """Client-side filter over the full server list — see this class's own docstring for why."""
        result = self._api("GET", "/server")
        servers = ((result or {}).get("servers") or {}).get("server", [])
        return next((s for s in servers if s.get("title") == vm_name), None)

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: a storage device is turned into a template."""
        return True

    def image_import_supported(self) -> bool:
        """VMBackend.image_import_supported() override: a storage can be imported from a URL or an upload."""
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this account's own template of that title, as its UUID."""
        result = self._api("GET", "/storage/template")
        listed = ((result or {}).get("storages") or {}).get("storage") or []
        found = [st for st in listed if st.get("title") == name]
        return str(found[0].get("uuid") or "") if found else ""

    def _wait_for_storage(self, uuid: str, name: str) -> str:
        """Wait until storage `uuid` is online, and return it. UpCloud reports "maintenance" while it works."""
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self._api("GET", "/storage/{}".format(uuid))
            state = str(((found or {}).get("storage") or {}).get("state") or "")
            if state == "online":
                return uuid
            if state == "error":
                die("UpCloud storage for image '{}' ended in error".format(name))
            if time.time() > deadline:
                die("UpCloud storage for image '{}' was still '{}' after {} s".format(
                    name, state or "unknown", self.IMAGE_WAIT))
            log("  - {} is {}, waiting".format(name, state or "maintenance"))
            time.sleep(self.IMAGE_INTERVAL)

    def _boot_storage(self, server: dict, vm_name: str) -> str:
        """The UUID of `server`'s own disk, read off the server rather than assumed."""
        detail = self._api("GET", "/server/{}".format(server.get("uuid")))
        devices = (((detail or {}).get("server") or {}).get("storage_devices") or {}).get("storage_device") or []
        disks = [d for d in devices if str(d.get("type") or "disk") == "disk"]
        if not disks:
            die("VM '{}' has no disk to make an image from".format(vm_name))
        return str(disks[0].get("storage") or "")

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """VMBackend.image_from_vm() override: templatize this server's own disk."""
        server = self._find_server(vm_name)
        if not server:
            die("no UpCloud server for VM '{}' to make an image from".format(vm_name))
        storage = self._boot_storage(server, vm_name)
        created = self._api("POST", "/storage/{}/templatize".format(storage), {
            "storage": {"title": name},
        })
        uuid = str(((created or {}).get("storage") or {}).get("uuid") or "")
        if not uuid:
            die("UpCloud returned no template uuid for '{}'".format(vm_name))
        return self._wait_for_storage(uuid, name)

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: create an empty storage, have UpCloud import the disk into it from
        `source`, an http:// or https:// URL, and keep it as a template.
        """
        if not str(source).startswith(("http://", "https://")):
            die("UpCloud imports a disk from a URL it can reach: expected http:// or https://, got "
                "'{}'".format(source))
        created = self._api("POST", "/storage", {"storage": {"title": name, "size": 10, "zone": self.zone}})
        uuid = str(((created or {}).get("storage") or {}).get("uuid") or "")
        if not uuid:
            die("UpCloud returned no storage uuid to import '{}' into".format(name))
        self._api("POST", "/storage/{}/import".format(uuid), {
            "storage_import": {"source": "http_import", "source_location": source},
        })
        return self._wait_for_storage(uuid, name)

    def _pick_plan(self, vm_cpu, vm_mem_mb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.plans or self.PLANS
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("UpCloudBackend has no known plan big enough for VM '{}' ({} vCPU / {} MiB) — extend "
            "UpCloudBackend.PLANS or set UPCLOUD_PLANS in /etc/lab_creation.cfg".format(
                vm_name, vm_cpu, vm_mem_mb))

    # The storage tier of each class of storage a lab asks for, and the tier of a disk of no class.
    SYSTEM_DISK_CLASSES = {"standard": "hdd", "ssd": "standard", "fast": "maxiops"}
    DATA_DISKS = True
    DEFAULT_TIER = "maxiops"

    def _tier(self, disk_class) -> str:
        """The storage tier of `disk_class`, DEFAULT_TIER for none."""
        return self.SYSTEM_DISK_CLASSES.get(disk_class, self.DEFAULT_TIER)

    def _storage_devices(self, vm_name, iso_image, vm_dsk_gb, data_disks) -> list:
        """
        The storage_device list of one server: its system disk, cloned from `iso_image`, on the tier of the class
        of storage the lab asks for, then one empty storage per entry of `data_disks` (see data_disks_of()), titled
        "<vm>-data<N>". delete_vm() removes them all with the server.
        """
        devices = [{
            "action": "clone",
            "storage": iso_image,
            "title": "{}-disk0".format(vm_name),
            "size": int(vm_dsk_gb),
            "tier": self._tier(self.disk_type),
        }]
        for number, disk in enumerate(data_disks or [], 1):
            devices.append({
                "action": "create",
                "title": "{}-data{}".format(vm_name, number),
                "size": disk["size"],
                "tier": self._tier(disk["type"]),
            })
        return devices

    def _zone_prices(self) -> dict:
        """This zone's entry of GET /price."""
        prices = cloud_prices.cached(("upcloud-price", self.username), lambda: self._api("GET", "/price"))
        return cloud_prices.upcloud_zone(prices, self.zone)

    def _currency(self) -> str:
        """The currency the account is billed in."""
        return cloud_prices.cached(("upcloud-currency", self.username),
                                   lambda: (self._api("GET", "/account") or {})["account"]["currency"])

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: each disk at the price GET /price gives its tier in this zone."""
        def storage(disk):
            return lambda: (cloud_prices.upcloud_hourly(
                self._zone_prices(), "storage_{}".format(self._tier(disk["type"]))) * disk["size"], self._currency())

        return [cloud_prices.priced(cloud_prices.DISK, "{} storage, {} GiB".format(
            self._tier(disk["type"]), disk["size"]), storage(disk)) for disk in data_disks or []]

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: the plan's price in this zone from GET /price, in the account's currency,
        and storage of the system disk's tier for what VM_DSK asks beyond the storage the plan includes. The public
        address is an unknown line: the price list does not say whether a plan includes it.
        """
        plan = cloud_instance_type or self._pick_plan(vm_cpu, vm_mem_mb, "cost estimate")
        zone_prices, currency, tier = self._zone_prices, self._currency, self._tier(self.disk_type)

        def compute():
            return cloud_prices.upcloud_hourly(zone_prices(), "server_plan_{}".format(plan)), currency()

        def disk():
            plans = cloud_prices.cached(("upcloud-plans", self.username), lambda: self._api("GET", "/plan"))
            extra_gb = max(0, int(vm_dsk_gb) - cloud_prices.upcloud_plan_storage_gb(plans, plan))
            return cloud_prices.upcloud_hourly(zone_prices(), "storage_{}".format(tier)) * extra_gb, currency()

        return [
            cloud_prices.priced(cloud_prices.COMPUTE, plan, compute),
            cloud_prices.priced(cloud_prices.DISK, "{} storage beyond the plan's own, of {} GiB".format(
                tier, vm_dsk_gb), disk),
            cloud_prices.line(cloud_prices.ADDRESS, "public IPv4",
                              note="UpCloud's price list does not say whether the plan includes it"),
        ]

    def vm_exists(self, vm_name):
        return self._find_server(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the server's IP address, preferring the public address from ip_addresses.ip_address (access="public"). Falls
        back to the first "private" address, for example on a private-network-only plan. Returns None if the server does not
        exist or reports no IP addresses yet.
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        addrs = ((server.get("ip_addresses") or {}).get("ip_address")) or []
        public = next((a["address"] for a in addrs if a.get("access") == "public" and a.get("address")), None)
        if public:
            return public
        private = next((a["address"] for a in addrs if a.get("address")), None)
        return private

    def list_used_macs(self):
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        server = self._find_server(vm_name)
        state = (server or {}).get("state")
        if not server or state != "started":
            log("  {}KEEP CHECK{} \"{}{}{}\": not started on UpCloud (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        server = self._find_server(vm_name)
        if not server:
            die("UpCloud server '{}' not found — cannot reboot".format(vm_name))
        try:
            self._api("POST", "/server/{}/restart".format(server["uuid"]), {"restart_server": {}})
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        server = self._find_server(vm_name)
        return (server or {}).get("state", "unknown") if server else "not found"

    def start_vm(self, vm_name):
        server = self._require_server(vm_name, "start")
        try:
            self._api("POST", "/server/{}/start".format(server["uuid"]))
        except RuntimeError as e:
            die(str(e))

    def stop_billing_note(self):
        return ("UpCloud: what a stopped server costs depends on its plan — a flexible, hourly plan stops "
                "charging for the compute, while a fixed plan is billed for the month either way, and its storage "
                "is billed in both cases. Check your own plan before counting on a saving.")

    def stop_vm(self, vm_name):
        server = self._require_server(vm_name, "stop")
        try:
            self._api("POST", "/server/{}/stop".format(server["uuid"]),
                      {"stop_server": {"stop_type": "soft", "timeout": "120"}})
        except RuntimeError as e:
            die(str(e))

    def _require_server(self, vm_name, action):
        server = self._find_server(vm_name)
        if not server:
            die("UpCloud server '{}' not found — cannot {}".format(vm_name, action))
        return server

    def open_vm_ports(self, vm_name, ports):
        """UpCloud (server firewall off by default) instances accept inbound traffic unless a firewall/security group
        you set up says otherwise — nothing for lab-in-a-box to open."""
        if ports:
            log("- open_ports: UpCloud (server firewall off by default) lets inbound traffic in by default — nothing to "
                "open (add rules yourself if this project filters traffic)")

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the server's first address whose access is "private", from
        ip_addresses.ip_address[]. Every UpCloud server has one on the zone's utility network. None when the server
        does not exist or reports no private address.
        """
        server = self._find_server(vm_name)
        if not server:
            return None
        addrs = ((server.get("ip_addresses") or {}).get("ip_address")) or []
        return next((a["address"] for a in addrs if a.get("access") == "private" and a.get("address")), None)

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the prefix on the guest's own primary interface
        (guest_subnet_cidr()). UpCloud records the range on the network (ip_networks[].address) rather than on the
        server, and resolving it from the API means the server's interfaces, then that network, for an answer the
        guest already holds. None when `vm_name` is not given or the guest cannot be asked.
        """
        if not vm_name:
            return None
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        server = self._find_server(vm_name)
        if not server:
            return
        try:
            self._api("DELETE", "/server/{}?storages=1".format(server["uuid"]))
        except RuntimeError as e:
            die(str(e))

    def public_images(self) -> list:
        """VMBackend.public_images() override: UpCloud's public templates, by UUID."""
        result = self._api("GET", "/storage/template")
        listed = ((result or {}).get("storages") or {}).get("storage") or []
        return [{"id": str(st.get("uuid") or ""), "name": str(st.get("title") or ""), "arch": ""}
                for st in listed if st.get("uuid") and str(st.get("access") or "public") == "public"]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'upcloud' backend — set it to a real "
                "UpCloud storage/template UUID".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def places(self) -> list:
        """VMBackend.places() override: UpCloud's zones, by id ("de-fra1")."""
        found = self._api("GET", "/zone") or {}
        return [str(zone["id"]) for zone in (found.get("zones") or {}).get("zone") or [] if zone.get("id")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_plan() and uses the given
        # UpCloud plan name verbatim.
        plan = cloud_instance_type or self._pick_plan(vm_cpu, vm_mem, vm_name)

        body = {
            "server": {
                "zone": self.zone,
                "title": vm_name,
                "hostname": vm_name,
                "plan": plan,
                "user_data": self._user_data_by_vm.get(vm_name, ""),
                "storage_devices": {
                    "storage_device": self._storage_devices(vm_name, iso_image, vm_dsk_gb, data_disks),
                },
            },
        }
        log("Creating VM '{}' on UpCloud (plan={})".format(vm_name, plan))
        try:
            self._api("POST", "/server", body)
        except RuntimeError as e:
            die(str(e))

        # UpCloud's create-server response may carry the assigned IP addresses inline, but get_ip() polls
        # regardless, so the response shape is not parsed separately, matching AWSBackend.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        return 9999, 999999, 999999


class OVHcloudBackend(VMBackend):
    """
    Talks to the OVHcloud API (Public Cloud instances, `{endpoint}/cloud/project/...`) directly with the
    stdlib urllib.request. OVHcloud signs requests itself, instead of using a bearer token or Basic Auth as the
    other raw-REST backends do.

    Auth, all required: OVH_APPLICATION_KEY and OVH_APPLICATION_SECRET come from an OVH API application created
    at https://api.ovh.com/createApp/. OVH_CONSUMER_KEY is a consumer key validated for that application and
    scoped to the /cloud/project/* routes. OVH uses this two-step application and consumer model. OVH_SERVICE_NAME
    (the Public Cloud project ID) and OVH_REGION (e.g. "GRA7", "SBG5", "BHS5") are required. OVH_ENDPOINT is
    optional and defaults to https://eu.api.ovh.com/1.0. Set it to the ca or us root for accounts registered
    outside the EU.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend only
    consumes them:

      - config_method must be "cloud-init".
      - SOURCE_IMAGE must be a region-scoped OVHcloud Public Cloud imageId (a UUID, looked up through OVH's image API
        or the console). It is not a qcow2 or ISO filename, and it is not a readable name.
      - vm_dsk_gb cannot be set at creation. The disk is bundled with the flavor, as on Hetzner and Scaleway. The
        backend warns instead of silently under-provisioning.
      - MAC addresses are not a customer-assignable concept on OVHcloud.
      - Flavor IDs are per-region UUIDs, not stable names, so the backend cannot ship a static vCPU and RAM table.
        _pick_flavor() calls GET .../flavor?region=<region> at create time and picks the smallest flavor whose
        vcpus and ram fields meet the request.

    Request signing follows OVH's documented scheme: X-Ovh-Application, X-Ovh-Consumer, X-Ovh-Timestamp and
    X-Ovh-Signature headers. The signature is "$1$" + SHA1_HEX(AppSecret+"+"+ConsumerKey+"+"+METHOD+"+"+URL+"+"+BODY+"+"+TIMESTAMP).
    The timestamp comes from the unauthenticated /auth/time endpoint, as in OVH's own SDKs, so local clock drift
    does not break signatures.
    """

    NAME = "ovhcloud"

    PLACE_SETTING = "OVH_REGION"

    def __init__(self, application_key, application_secret, consumer_key, service_name, region,
                 endpoint="https://eu.api.ovh.com/1.0", vm_img_loc=None, lab_setup_path=None):
        self.application_key = application_key
        self.application_secret = application_secret
        self.consumer_key = consumer_key
        self.service_name = service_name
        self.region = region
        self.endpoint = endpoint.rstrip("/")
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._user_data_by_vm = {}

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        application_key = config.get("OVH_APPLICATION_KEY")
        application_secret = config.get("OVH_APPLICATION_SECRET")
        consumer_key = config.get("OVH_CONSUMER_KEY")
        service_name = config.get("OVH_SERVICE_NAME")
        region = config.get("OVH_REGION")
        endpoint = config.get("OVH_ENDPOINT") or "https://eu.api.ovh.com/1.0"
        missing = [k for k, v in (
            ("OVH_APPLICATION_KEY", application_key), ("OVH_APPLICATION_SECRET", application_secret),
            ("OVH_CONSUMER_KEY", consumer_key), ("OVH_SERVICE_NAME", service_name), ("OVH_REGION", region),
        ) if not v]
        if missing:
            die("backend 'ovhcloud' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        return cls(application_key, application_secret, consumer_key, service_name, region,
                   endpoint=endpoint, vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _server_timestamp(self):
        """
        Return the current time from OVH's unauthenticated /auth/time endpoint. The signature timestamp comes from OVH's
        server, as in OVH's SDKs, so a drifted local clock does not break authentication.
        """
        req = urllib.request.Request("{}/auth/time".format(self.endpoint), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return int(resp.read().decode("utf-8").strip())
        except (urllib.error.URLError, ValueError):
            return int(time.time())

    def _sign(self, method, url, body_str, timestamp):
        to_sign = "+".join([self.application_secret, self.consumer_key, method, url, body_str, str(timestamp)])
        return "$1$" + hashlib.sha1(to_sign.encode("utf-8")).hexdigest()

    def _api(self, method, path, body=None):
        url = "{}{}".format(self.endpoint, path)
        body_str = json.dumps(body) if body is not None else ""
        timestamp = self._server_timestamp()
        signature = self._sign(method, url, body_str, timestamp)
        data = body_str.encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-Ovh-Application": self.application_key,
            "X-Ovh-Consumer": self.consumer_key,
            "X-Ovh-Timestamp": str(timestamp),
            "X-Ovh-Signature": signature,
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("OVHcloud API {} {} failed ({}): {}".format(method, path, e.code, detail))

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("OVHcloudBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_instance(self, vm_name):
        result = self._api("GET", "/cloud/project/{}/instance".format(self.service_name))
        instances = result or []
        return next((i for i in instances if i.get("name") == vm_name), None)

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: an instance can be snapshotted into an image."""
        return True

    def image_import_supported(self) -> bool:
        """
        VMBackend.image_import_supported() override: the OVHcloud API's image endpoint is read-only, with no
        import operation. Uploading a disk here means talking to the region's OpenStack Glance service directly,
        which is a different API from the one this backend speaks, so a product that can only be delivered as a
        prebuilt disk cannot be delivered on this backend.
        """
        return False

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this project's own image of that name, in this region."""
        listed = self._api("GET", "/cloud/project/{}/image?region={}".format(
            self.service_name, self.region)) or []
        found = [i for i in listed if i.get("name") == name and str(i.get("status") or "") == "active"]
        return str(found[0].get("id") or "") if found else ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: snapshot this instance into an image of that name.

        The call returns as soon as the snapshot is accepted, so the image is waited for by name: OVHcloud
        reports it as "queued" or "saving" until it is active.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            die("no OVHcloud instance for VM '{}' to make an image from".format(vm_name))
        self._api("POST", "/cloud/project/{}/instance/{}/snapshot".format(
            self.service_name, instance["id"]), {"snapshotName": name})
        deadline = time.time() + self.IMAGE_WAIT
        while True:
            found = self.find_image(name)
            if found:
                return found
            if time.time() > deadline:
                die("OVHcloud image '{}' was still not active after {} s".format(name, self.IMAGE_WAIT))
            log("  - {} is still being saved, waiting".format(name))
            time.sleep(self.IMAGE_INTERVAL)

    def _pick_flavor(self, vm_cpu, vm_mem_mb, vm_name):
        """No stable name/vCPU/RAM table is possible here — flavorId is a per-region UUID, so this
        does a real flavor-list call and picks the smallest one satisfying both constraints."""
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        flavors = self._api("GET", "/cloud/project/{}/flavor?region={}".format(
            self.service_name, self.region)) or []
        candidates = [f for f in flavors if f.get("vcpus", 0) >= int(vm_cpu)
                      and (f.get("ram", 0) / 1024.0) >= needed_mem_gb]
        if not candidates:
            die("OVHcloudBackend found no flavor in region '{}' big enough for VM '{}' ({} vCPU / "
                "{} MiB)".format(self.region, vm_name, vm_cpu, vm_mem_mb))
        candidates.sort(key=lambda f: (f.get("vcpus", 0), f.get("ram", 0)))
        return candidates[0]["id"]

    # extra_disks are Block Storage volumes of the type of their class, DATA_DISK_CLASS for a disk that names none.
    # A volume is attached once its status is "available" and deleted once it is "available" again after its detach;
    # that status is asked for this many times, this many seconds apart.
    DATA_DISKS = True
    DATA_DISK_TYPES = {"standard": "classic", "ssd": "high-speed", "fast": "high-speed-gen2"}
    DATA_DISK_CLASS = "ssd"
    VOLUME_WAIT_TRIES = 24
    VOLUME_WAIT_INTERVAL = 5

    def _volume_path(self, suffix="") -> str:
        """The API path of this project's volumes, followed by `suffix`."""
        return "/cloud/project/{}/volume{}".format(self.service_name, suffix)

    def _volume_available(self, volume_id) -> bool:
        """Wait for the volume to be "available". False when it did not become so in time."""
        for _attempt in range(self.VOLUME_WAIT_TRIES):
            if (self._api("GET", self._volume_path("/{}".format(volume_id))) or {}).get("status") == "available":
                return True
            time.sleep(self.VOLUME_WAIT_INTERVAL)
        return False

    def _data_volumes(self, vm_name) -> list:
        """The volumes create_vm() made for `vm_name`'s extra disks that still exist, found by name
        (data_disk_name())."""
        prefix = data_disk_name(vm_name, 1)[:-1]
        listed = self._api("GET", self._volume_path("?region={}".format(self.region))) or []
        return sorted((volume for volume in listed
                       if str(volume.get("name") or "").startswith(prefix)
                       and str(volume["name"])[len(prefix):].isdigit()), key=lambda volume: str(volume["name"]))

    def _create_data_disks(self, vm_name, data_disks) -> None:
        """Create one empty volume per entry of `data_disks` (see data_disks_of()) and attach it to the instance
        named `vm_name`. Raises RuntimeError or KeyError when a volume cannot be created or attached."""
        instance = self._find_instance(vm_name)
        for number, disk in enumerate(data_disks, 1):
            name = data_disk_name(vm_name, number)
            volume = self._api("POST", self._volume_path(), {
                "name": name, "region": self.region, "size": disk["size"],
                "type": self.DATA_DISK_TYPES[disk["type"] or self.DATA_DISK_CLASS]})
            if not self._volume_available(volume["id"]):
                raise RuntimeError("volume '{}' did not become available".format(name))
            self._api("POST", self._volume_path("/{}/attach".format(volume["id"])), {"instanceId": instance["id"]})

    def _delete_volume(self, volume) -> None:
        """Delete `volume` once it is available. A volume that stays is reported, since it keeps being billed."""
        problem = "it did not become available"
        try:
            if self._volume_available(volume["id"]):
                self._api("DELETE", self._volume_path("/{}".format(volume["id"])))
                return
        except RuntimeError as e:
            problem = str(e)
        _lc.warn("OVHcloud volume '{}' could not be deleted and is still billed — delete it by hand: {}".format(
            volume.get("name", volume["id"]), problem))

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: one unknown line per disk; the price of a volume type is not read
        from the order catalog."""
        return [cloud_prices.line(
            cloud_prices.DISK, "{} volume, {} GiB".format(
                self.DATA_DISK_TYPES.get(disk["type"] or self.DATA_DISK_CLASS, disk["type"]), disk["size"]),
            note="the price of OVHcloud volumes is not read") for disk in data_disks or []]

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """
        VMBackend.hourly_cost() override: the hourly price of the flavor's plan in the public cloud order catalog of
        the account's subsidiary, which sets the currency. Disk and public address are part of the flavor. The
        subsidiary is read from GET /me, so a consumer key limited to /cloud/project gives an unknown line.
        """
        flavor_id = cloud_instance_type or self._pick_flavor(vm_cpu, vm_mem_mb, "cost estimate")
        try:
            flavor = self._api("GET", "/cloud/project/{}/flavor/{}".format(self.service_name, flavor_id)) or {}
        except RuntimeError as e:
            return [cloud_prices.line(cloud_prices.COMPUTE, flavor_id, note=str(e))]

        def compute():
            plan_code = (flavor.get("planCodes") or {}).get("hourly")
            if not plan_code:
                raise LookupError("OVHcloud flavor {} has no hourly plan".format(flavor_id))
            subsidiary = cloud_prices.cached(("ovh-subsidiary", self.consumer_key),
                                             lambda: (self._api("GET", "/me") or {})["ovhSubsidiary"])
            catalog = cloud_prices.cached(
                ("ovh-catalog", self.endpoint, subsidiary),
                lambda: cloud_prices.http_json("{}/order/catalog/public/cloud?ovhSubsidiary={}".format(
                    self.endpoint, subsidiary)))
            return cloud_prices.ovh_hourly(catalog, plan_code)

        return [cloud_prices.priced(cloud_prices.COMPUTE, flavor.get("name") or flavor_id, compute)]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return an IPv4 public address from the instance's ipAddresses list (entries shaped {"ip": ..., "type": "public" or
        "private", "version": 4}). Falls back to a private address. Returns None if the instance does not exist or has no IP yet.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        addrs = instance.get("ipAddresses") or []
        public = next((a["ip"] for a in addrs if a.get("type") == "public" and a.get("version") == 4), None)
        if public:
            return public
        private = next((a["ip"] for a in addrs if a.get("ip")), None)
        return private

    def list_used_macs(self):
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        instance = self._find_instance(vm_name)
        status = (instance or {}).get("status")
        if not instance or status != "ACTIVE":
            log("  {}KEEP CHECK{} \"{}{}{}\": not ACTIVE on OVHcloud (status: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, status or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        instance = self._find_instance(vm_name)
        if not instance:
            die("OVHcloud instance '{}' not found — cannot reboot".format(vm_name))
        try:
            self._api("POST", "/cloud/project/{}/instance/{}/reboot".format(
                self.service_name, instance["id"]), {"type": "hard"})
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance or {}).get("status", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        """
        Bring the instance back: unshelve when stop_vm() shelved it (its status then starts with SHELVED), start
        otherwise. Unshelving restores the instance from the snapshot shelving made and deletes that snapshot.
        """
        action = "unshelve" if self.vm_state(vm_name).startswith("SHELVED") else "start"
        self._instance_action(vm_name, action)

    def stop_vm(self, vm_name):
        """
        Shelve the instance: OVHcloud keeps the disk as a snapshot and the instance's main address, and releases
        everything else. A plain stop would keep the whole instance on the bill, which is why this is the shelve
        and not the stop; start_vm() unshelves it again.
        """
        self._instance_action(vm_name, "shelve")

    def stop_billing_note(self):
        return ("OVHcloud: shelved rather than stopped, which bills the snapshot of its disk instead of the "
                "instance (a stop would bill in full). A monthly instance is only free of charge for a whole "
                "month shelved: unshelving it at all bills that month. Unshelving takes longer than a start.")

    def _instance_action(self, vm_name, action):
        instance = self._find_instance(vm_name)
        if not instance:
            die("OVHcloud instance '{}' not found — cannot {}".format(vm_name, action))
        try:
            self._api("POST", "/cloud/project/{}/instance/{}/{}".format(
                self.service_name, instance["id"], action))
        except RuntimeError as e:
            die(str(e))

    def open_vm_ports(self, vm_name, ports):
        """OVHcloud Public Cloud instances accept inbound traffic unless a firewall/security group
        you set up says otherwise — nothing for lab-in-a-box to open."""
        if ports:
            log("- open_ports: OVHcloud Public Cloud lets inbound traffic in by default — nothing to "
                "open (add rules yourself if this project filters traffic)")

    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — the first IPv4 entry in the instance's ipAddresses list whose type is
        "private". An instance has one only when it is attached to a private network (vRack). None otherwise.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        addrs = instance.get("ipAddresses") or []
        return next((a["ip"] for a in addrs
                     if a.get("type") == "private" and a.get("version") == 4 and a.get("ip")), None)

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the prefix on the guest's own primary interface
        (guest_subnet_cidr()). OVHcloud does publish a subnet CIDR (cloud.network.Subnet's cidr), but only for a
        private network in a region, which this project does not create; the interface the instance is actually
        reached on is what another site has to route to. None when `vm_name` is not given or the guest cannot be
        asked.
        """
        if not vm_name:
            return None
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None

    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        instance = self._find_instance(vm_name)
        volumes = self._data_volumes(vm_name)
        try:
            for volume in volumes:
                for instance_id in volume.get("attachedTo") or []:
                    self._api("POST", self._volume_path("/{}/detach".format(volume["id"])),
                              {"instanceId": instance_id})
            if instance:
                self._api("DELETE", "/cloud/project/{}/instance/{}".format(self.service_name, instance["id"]))
        except RuntimeError as e:
            die(str(e))
        for volume in volumes:
            self._delete_volume(volume)

    def public_images(self) -> list:
        """VMBackend.public_images() override: OVHcloud's public Linux images in this region, by image ID."""
        listed = self._api("GET", "/cloud/project/{}/image?region={}&osType=linux".format(
            self.service_name, self.region)) or []
        return [{"id": str(i.get("id") or ""), "name": str(i.get("name") or ""), "arch": ""}
                for i in listed if i.get("id") and str(i.get("visibility") or "public") == "public"]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'ovhcloud' backend — set it to a real "
                "OVHcloud Public Cloud imageId (UUID) for region '{}'".format(vm_name, self.region))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._user_data_by_vm[vm_name] = userdata_path.read_text()

    def places(self) -> list:
        """VMBackend.places() override: the regions of this Public Cloud project, by name ("DE1")."""
        return [str(region) for region in self._api("GET", "/cloud/project/{}/region".format(self.service_name)) or []]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", data_disks=None, **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_flavor()'s live API call and
        # uses the given OVHcloud flavorId verbatim. The flavorId is a per-region UUID; see this
        # class's docstring for why there is no stable name.
        flavor_id = cloud_instance_type or self._pick_flavor(vm_cpu, vm_mem, vm_name)

        body = {
            "name": vm_name,
            "flavorId": flavor_id,
            "imageId": iso_image,
            "region": self.region,
            "userData": self._user_data_by_vm.get(vm_name, ""),
        }
        log("Creating VM '{}' on OVHcloud (flavorId={}, region={})".format(vm_name, flavor_id, self.region))
        try:
            self._api("POST", "/cloud/project/{}/instance".format(self.service_name), body)
        except RuntimeError as e:
            die(str(e))

        # ipAddresses are not populated until well after BUILDING completes, so get_ip() polls.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        ip_address = _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)
        if data_disks:
            try:
                self._create_data_disks(vm_name, data_disks)
            except (RuntimeError, KeyError, TypeError) as e:
                die("VM '{}' was created, but not all of its extra disks: {}".format(vm_name, e))
        return ip_address

    def host_resources(self):
        return 9999, 999999, 999999


class ExoscaleBackend(VMBackend):
    """
    Talks to Exoscale by running the `exo` CLI (`exo compute instance ...`). This follows the convention
    AWSBackend, GCPBackend and AlibabaBackend use. Exoscale's IAM-key request signing is proprietary, so the CLI
    handles it.

    Auth: EXOSCALE_API_KEY and EXOSCALE_API_SECRET are passed as environment variables to the exo subprocess only,
    and are never written to disk. This is exo's non-interactive auth method, so no config profile is needed.
    EXOSCALE_ZONE (e.g. "ch-gva-2", "de-fra-1", "at-vie-1") is required. Exoscale is always zone-scoped.

    Mismatches with the KVM model. The operator provisions the cloud-native prerequisites, and this backend only
    consumes them:

      - config_method: only "cloud-init". It is passed to `exo compute instance create --cloud-init <file>`
        pointing at the generated cloud-init file. The CLI reads and encodes the file.
      - SOURCE_IMAGE must be an Exoscale template ID or name the operator can access. It is not a qcow2 or ISO filename.
      - vm_cpu and vm_mem are matched to the smallest sufficient fixed instance-type in
        ExoscaleBackend.INSTANCE_TYPES, which follows Exoscale's "standard.<size>" naming.
      - vm_dsk_gb maps directly to --disk-size.
      - MAC addresses are not a customer-assignable concept on Exoscale.
    """

    NAME = "exoscale"

    PLACE_SETTING = "EXOSCALE_ZONE"
    PLACE_PER_NODE = True

    # Smallest-to-largest by (cores, memory_gb), following Exoscale's standard family naming.
    # Used only when EXOSCALE_INSTANCE_TYPES is not set. resolve() and the README's Compute
    # backends table give the override and the catalog URL.
    INSTANCE_TYPES = [
        ("standard.tiny", 1, 1), ("standard.small", 1, 2), ("standard.medium", 2, 4),
        ("standard.large", 4, 8), ("standard.extra-large", 4, 16),
    ]

    def __init__(self, api_key, api_secret, zone, instance_types=None, vm_img_loc=None, lab_setup_path=None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.zone = zone
        self.instance_types = instance_types  # EXOSCALE_INSTANCE_TYPES override, or None -> INSTANCE_TYPES
        self.vm_img_loc = vm_img_loc
        self.lab_setup_path = lab_setup_path
        self._userdata_path_by_vm = {}  # populated by push_provisioning_files(), read by create_vm()

    @classmethod
    def resolve(cls, definition, vm_name, config, for_existing, vm_img_loc=None,
                iso_loc=None, lab_setup_path=None):
        api_key = config.get("EXOSCALE_API_KEY")
        api_secret = config.get("EXOSCALE_API_SECRET")
        zone = config.get("EXOSCALE_ZONE")
        missing = [k for k, v in (("EXOSCALE_API_KEY", api_key), ("EXOSCALE_API_SECRET", api_secret),
                                   ("EXOSCALE_ZONE", zone)) if not v]
        if missing:
            die("backend 'exoscale' requires {} to be set in /etc/lab_creation.cfg (VM '{}')".format(
                ", ".join(missing), vm_name))
        # EXOSCALE_INSTANCE_TYPES: optional full override of the built-in INSTANCE_TYPES table, in the
        # form "name:cores:mem_gb,...", e.g. "standard.tiny:1:1,standard.small:1:2". See
        # _parse_sku_table() for the exact format and the README for Exoscale's current catalog.
        instance_types = _parse_sku_table(config.get("EXOSCALE_INSTANCE_TYPES"), "EXOSCALE_INSTANCE_TYPES")
        return cls(api_key, api_secret, zone, instance_types=instance_types,
                   vm_img_loc=vm_img_loc, lab_setup_path=lab_setup_path)

    def _exo(self, *args, **kwargs):
        """One `exo` CLI invocation, zone/auth applied uniformly. Returns the parsed JSON stdout
        (or None for a command with no output), raises RuntimeError with the real CLI stderr on a
        non-zero exit — mirrors AWSBackend._aws()'s own contract."""
        env = dict(os.environ)
        env["EXOSCALE_API_KEY"] = self.api_key
        env["EXOSCALE_API_SECRET"] = self.api_secret
        cmd = ["exo"] + list(args) + ["--zone", self.zone, "-O", "json"]
        result = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 universal_newlines=True)
        if result.returncode != 0:
            raise RuntimeError("exo {} failed: {}".format(" ".join(args), result.stderr.strip()))
        return json.loads(result.stdout) if result.stdout.strip() else None

    IMAGE_WAIT = 5400
    IMAGE_INTERVAL = 30

    def images_supported(self) -> bool:
        """VMBackend.images_supported() override: a snapshot of an instance is promoted to a template."""
        return True

    def image_import_supported(self) -> bool:
        """VMBackend.image_import_supported() override: a template can be registered from a URL."""
        return True

    def find_image(self, name: str) -> str:
        """VMBackend.find_image() override: this account's own template of that name."""
        try:
            listed = self._exo("compute", "instance-template", "list", "--visibility", "private") or []
        except RuntimeError:
            return ""
        rows = listed if isinstance(listed, list) else listed.get("templates") or []
        found = [t for t in rows if t.get("name") == name]
        return str(found[0].get("id") or "") if found else ""

    def image_from_vm(self, vm_name: str, name: str) -> str:
        """
        VMBackend.image_from_vm() override: snapshot this instance, then promote that snapshot to a template.

        Exoscale keeps the two apart: a snapshot belongs to the instance it came from and cannot start a new one,
        while a template can. Promoting is what makes the result reusable.
        """
        snapshot = self._exo("compute", "instance", "snapshot", "create", vm_name)
        snapshot_id = str((snapshot or {}).get("id") or "")
        if not snapshot_id:
            die("Exoscale returned no snapshot id for '{}'".format(vm_name))
        promoted = self._exo("compute", "instance-snapshot", "promote", snapshot_id,
                             "--template-name", name)
        image_id = str((promoted or {}).get("id") or "")
        if not image_id:
            die("Exoscale returned no template id for '{}'".format(vm_name))
        return image_id

    def import_image(self, name: str, source: str) -> str:
        """
        VMBackend.import_image() override: register a template Exoscale fetches itself from `source`, an http://
        or https:// URL. Exoscale also requires the disk's MD5 checksum, published beside it as <source>.md5.
        """
        if not str(source).startswith(("http://", "https://")):
            die("Exoscale registers a template from a URL it fetches: expected http:// or https://, got "
                "'{}'".format(source))
        registered = self._exo("compute", "instance-template", "register", name,
                               "--url", source, "--checksum", "{}.md5".format(source))
        image_id = str((registered or {}).get("id") or "")
        if not image_id:
            die("Exoscale returned no template id for '{}'".format(name))
        return image_id

    def _require_cloud_init(self, config_method, vm_name):
        if config_method != "cloud-init":
            die("ExoscaleBackend only supports config_method=\"cloud-init\" (got '{}') for VM "
                "'{}'".format(config_method or "<empty>", vm_name))

    def _find_instance(self, vm_name):
        result = self._exo("compute", "instance", "list") or []
        return next((i for i in result if i.get("name") == vm_name), None)

    def _pick_instance_type(self, vm_cpu, vm_mem_mb, vm_name):
        needed_mem_gb = int(vm_mem_mb) / 1024.0
        table = self.instance_types or self.INSTANCE_TYPES
        for name, cores, mem_gb in table:
            if cores >= int(vm_cpu) and mem_gb >= needed_mem_gb:
                return name
        die("ExoscaleBackend has no known instance-type big enough for VM '{}' ({} vCPU / {} MiB) "
            "— extend ExoscaleBackend.INSTANCE_TYPES or set EXOSCALE_INSTANCE_TYPES in "
            "/etc/lab_creation.cfg".format(vm_name, vm_cpu, vm_mem_mb))

    # extra_disks are Block Storage volumes, of the one kind Exoscale has, so a disk's class and IOPS are not read.
    DATA_DISKS = True

    def data_disks_cost(self, data_disks, vm_cpu, vm_mem_mb, cloud_instance_type="") -> list:
        """VMBackend.data_disks_cost() override: one unknown line per disk, like hourly_cost()."""
        return [cloud_prices.line(cloud_prices.DISK, "Block Storage volume, {} GiB".format(disk["size"]),
                                  note="Exoscale documents no price API") for disk in data_disks or []]

    def _data_volume_names(self, vm_name) -> list:
        """The names of the Block Storage volumes create_vm() made for `vm_name`'s extra disks that still exist."""
        prefix = data_disk_name(vm_name, 1)[:-1]
        return sorted(str(volume.get("name")) for volume in self._exo("compute", "block-storage", "list") or []
                      if str(volume.get("name") or "").startswith(prefix)
                      and str(volume["name"])[len(prefix):].isdigit())

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        """VMBackend.hourly_cost() override: one unknown line, since Exoscale documents no price API."""
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem_mb, "cost estimate")
        return [cloud_prices.line(cloud_prices.COMPUTE, instance_type, note="Exoscale documents no price API")]

    def vm_exists(self, vm_name):
        return self._find_instance(vm_name) is not None

    def get_ip(self, vm_name):
        """
        Return the public IP from the instance-list entry's "public-ip" field, as printed by exo's JSON output. Returns None
        if the instance does not exist or has no public IP yet, for example a private-network-only instance or one still
        starting.
        """
        instance = self._find_instance(vm_name)
        if not instance:
            return None
        return instance.get("public-ip") or None

    def list_used_macs(self):
        return [], {}

    def check_or_generate_mac(self, vm_name, mymac, definition, bridge="br0", vm_net_model="virtio"):
        return _cloud_no_mac(mymac)

    def check_or_generate_ip(self, vm_name, myip, definition):
        return _cloud_no_ip(myip)  # the provider assigns the address — see _cloud_no_ip()

    def vm_is_reusable(self, vm_name, mymac, myip):
        instance = self._find_instance(vm_name)
        state = (instance or {}).get("state")
        if not instance or state != "running":
            log("  {}KEEP CHECK{} \"{}{}{}\": not running on Exoscale (state: {}) — will recreate".format(
                _YELLOW, _RESET, _RED, vm_name, _RESET, state or "not found"))
            return False
        return _cloud_reachable_for_keep(vm_name, self.get_ip(vm_name))

    def reboot_vm(self, vm_name):
        if not self.vm_exists(vm_name):
            die("Exoscale instance '{}' not found — cannot reboot".format(vm_name))
        try:
            self._exo("compute", "instance", "reboot", vm_name, "-f")
        except RuntimeError as e:
            die(str(e))

    def vm_state(self, vm_name):
        instance = self._find_instance(vm_name)
        return (instance or {}).get("state", "unknown") if instance else "not found"

    def start_vm(self, vm_name):
        try:
            self._exo("compute", "instance", "start", vm_name)
        except RuntimeError as e:
            die(str(e))

    def stop_vm(self, vm_name):
        try:
            self._exo("compute", "instance", "stop", vm_name, "--force")
        except RuntimeError as e:
            die(str(e))

    def stop_billing_note(self):
        return ("Exoscale: a stopped instance is billed for the storage it keeps, not for its compute. Its "
                "public address is released unless it is an Elastic IP, so it comes back different, which is why "
                "starting re-registers the lab's DNS.")

    def open_vm_ports(self, vm_name, ports):
        """
        Create a per-VM security group (lab-<vm>) with one ingress rule per port from anywhere, and attach it to the
        instance. Exoscale's default security group allows no inbound traffic. Existing rules or attachments are left alone.
        """
        if not ports:
            return
        name = _gce_name(vm_name.split(".")[0])
        try:
            groups = self._exo("compute", "security-group", "list") or []
            if not any(g.get("name") == name for g in groups):
                self._exo("compute", "security-group", "create", name)
        except RuntimeError as e:
            die(str(e))
        for port, proto in parse_open_ports(ports):
            try:
                self._exo("compute", "security-group", "rule", "add", name, "--flow", "ingress",
                          "--protocol", proto, "--port", str(port), "--network", "0.0.0.0/0")
            except RuntimeError as e:
                if "already" not in str(e).lower() and "duplicate" not in str(e).lower():
                    die(str(e))
        try:
            self._exo("compute", "instance", "security-group", "add", vm_name, name)
        except RuntimeError as e:
            if "already" not in str(e).lower():
                die(str(e))


    def get_private_ip(self, vm_name):
        """
        VMBackend.get_private_ip() override — asked of the guest itself (guest_private_ip()). An Exoscale instance's
        private address is a lease on a Private Network (the network object carries start-ip/end-ip/netmask and its
        leases, the instance carries none), and a Private Network is not something this project attaches, so the
        address the instance actually holds is the one the guest reports. None when the guest cannot be asked.
        """
        host = self.get_ip(vm_name)
        return (guest_private_ip(host) or None) if host else None

    def get_subnet_cidr(self, vm_name=""):
        """
        VMBackend.get_subnet_cidr() override — the prefix on the guest's own primary interface
        (guest_subnet_cidr()). Exoscale publishes no CIDR field at all: a Private Network states a netmask and an
        address range, which would have to be recombined, and only for a network this project does not create. None
        when `vm_name` is not given or the guest cannot be asked.
        """
        if not vm_name:
            return None
        host = self.get_ip(vm_name)
        return (guest_subnet_cidr(host) or None) if host else None
    def delete_vm(self, vm_name):
        log("Deleting VM '{}'".format(vm_name))
        try:
            if self.vm_exists(vm_name):
                self._exo("compute", "instance", "delete", vm_name, "-f")
            for name in self._data_volume_names(vm_name):
                self._exo("compute", "block-storage", "delete", name, "-f")
        except RuntimeError as e:
            die(str(e))

    def public_images(self) -> list:
        """VMBackend.public_images() override: Exoscale's public templates in this zone, by template ID."""
        listed = self._exo("compute", "instance-template", "list", "--visibility", "public") or []
        return [{"id": str(i.get("id") or ""), "name": str(i.get("name") or ""), "arch": ""}
                for i in listed if i.get("id")]

    def copy_vm_image(self, iso_image, vm_name, vm_dsk_gb, config_method="", source_sha256=""):
        self._require_cloud_init(config_method, vm_name)
        if not iso_image:
            die("SOURCE_IMAGE is required for VM '{}' on the 'exoscale' backend — set it to a real "
                "Exoscale template ID/name".format(vm_name))

    def push_provisioning_files(self, vm_name, config_method="", vm_img_loc=None):
        """Just validates the file exists — `exo`'s own `--cloud-init` flag reads the file path
        directly at create time, no stash/encode step needed (unlike Alibaba's Base64 requirement
        or Scaleway's separate PATCH call)."""
        self._require_cloud_init(config_method, vm_name)
        base = Path(self.lab_setup_path) / "cloud-init"
        userdata_path = base / "{}_user-data".format(vm_name)
        if not userdata_path.is_file():
            die("cloud-init user-data not found for '{}' at {}".format(vm_name, userdata_path))
        self._userdata_path_by_vm[vm_name] = str(userdata_path)

    def places(self) -> list:
        """VMBackend.places() override: Exoscale's zones, by name ("de-fra-1")."""
        return [str(zone["name"]) for zone in self._exo("zone") or [] if zone.get("name")]

    def create_vm(
        self, vm_name, vm_cpu, vm_mem, vm_dsk_gb, network,
        config_method="", iso_image="", mymac=None, cloud_instance_type="", open_ports=None, data_disks=None,
        **kwargs
    ):
        self._require_cloud_init(config_method, vm_name)
        # cloud_instance_type: explicit lab-JSON override. Bypasses _pick_instance_type() and uses
        # the given Exoscale instance-type name verbatim.
        instance_type = cloud_instance_type or self._pick_instance_type(vm_cpu, vm_mem, vm_name)
        userdata_path = self._userdata_path_by_vm.get(vm_name)

        log("Creating VM '{}' on Exoscale (instance-type={})".format(vm_name, instance_type))
        args = [
            "compute", "instance", "create", vm_name,
            "--template", iso_image,
            "--instance-type", instance_type,
            "--disk-size", str(int(vm_dsk_gb)),
        ]
        if userdata_path:
            args += ["--cloud-init", userdata_path]
        try:
            self._exo(*args)
            # extra_disks: one Block Storage volume each, created empty and attached to the instance.
            for number, disk in enumerate(data_disks or [], 1):
                name = data_disk_name(vm_name, number)
                self._exo("compute", "block-storage", "create", name, "--size", str(disk["size"]))
                self._exo("compute", "block-storage", "attach", name, vm_name)
        except RuntimeError as e:
            die(str(e))

        # open_ports at create time, for a VM that never reaches setup_vm.py's own open_vm_ports() call: the
        # cloud DNS VM (backends._ensure_cloud_dns_vm(), port 53) and the overlay hub (overlay._create_gateway_vm(),
        # the WireGuard port) are created straight through create_vm(), and on this backend a port is closed until
        # a rule says otherwise. Idempotent, and a no-op when the lab asked for no ports.
        if open_ports:
            self.open_vm_ports(vm_name, open_ports)

        # exo compute instance create is synchronous, but get_ip() still polls, matching AWSBackend.
        log("Waiting for '{}' to be assigned a real IP address".format(vm_name))
        return _poll_for_ip(lambda: self.get_ip(vm_name), vm_name)

    def host_resources(self):
        return 9999, 999999, 999999


BACKENDS = {backend_class.NAME: backend_class for backend_class in (
    LibvirtBackend, HarvesterBackend, HetznerBackend, AWSBackend, GCPBackend, AlibabaBackend, ScalewayBackend,
    UpCloudBackend, OVHcloudBackend, ExoscaleBackend)}


# Every non-libvirt, non-Harvester backend: dynamic-IP, no-MAC-concept cloud providers. Used to
# decide whether a node needs the cloud-DNS-VM treatment in setup_vm.py's provision_vm().
CLOUD_BACKEND_NAMES = frozenset(BACKENDS) - {"libvirt", "harvester"}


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


def marketplace_optin_message(image: str, vm_name: str, error: str) -> str:
    """
    The message for an AWS launch `error` that is a Marketplace opt-in refusal, or "" when it is not one.

    A Marketplace product does not launch until the account has accepted its terms once, in the console, which no
    API call can do for it. SUSE's pay-as-you-go SL Micro images are such a product: their name carries the "-ltd"
    billing-entity suffix. The bring-your-own-subscription build of the same release is not a Marketplace product,
    and an unregistered SUSE node is registered by this project itself (lab_creation.register_suse(), SUSE_regcode
    in lab_creation.cfg), so naming the "-byos" variant is usually quicker than the console detour.
    """
    if "OptInRequired" not in error:
        return ""
    return ("AWS refuses to launch image '{}' for VM '{}': this account has not accepted that image's AWS "
            "Marketplace terms (OptInRequired). Two ways out:\n"
            "  - name the bring-your-own-subscription image, which is not a Marketplace product: SOURCE_IMAGE "
            "\"<product>-byos\", e.g. \"slmicro6.1-byos\". It carries no repositories until it is registered, "
            "which this project does for an unregistered SUSE node with SUSE_regcode from lab_creation.cfg.\n"
            "  - or accept the terms once in the AWS console for this account, then re-run.\n{}"
            .format(image, vm_name, error))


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
        base image everywhere else. A product that is not downloadable keeps its name and is found by its file
        pattern when the VM is created.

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
        target = "kvm" if backend_name == "libvirt" else backend_name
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
        found = image_catalogue.kvm_image(product, arch) if backend_name == "libvirt" else None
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


def data_disk_name(vm_name: str, number: int) -> str:
    """The name of the volume a backend that creates volumes of its own gives extra disk `number` (from 1) of
    `vm_name`: "<vm, dots as dashes>-data<N>". delete_vm() finds a VM's volumes again by it."""
    return "{}-data{}".format(vm_name.replace(".", "-"), number)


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
            if name == "libvirt":
                missing = not locations.kvm_hosts(label)
            else:
                missing = bool(name in BACKENDS and BACKENDS[name].PLACE_SETTING
                               and not locations.cloud_place(label, name))
        except RuntimeError as e:
            return [str(e)]
        if missing:
            out.append("node '{}': location '{}' has no '{}' entry in {}".format(
                vm_name, label, locations.KVM if name == "libvirt" else name, locations.operator_path()))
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
