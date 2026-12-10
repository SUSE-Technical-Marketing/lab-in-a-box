#!/usr/bin/env python3
# Part of lab-in-a-box — what every VM backend shares.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/backend_base.py — VMBackend, the interface a compute backend implements to create, destroy and manage
the VMs a lab definition describes, and the helpers its implementations share. One backend_<name>.py per target
holds an implementation; libs/backends.py registers them and is what callers import.
"""


import ipaddress
import re
import socket
import subprocess
import sys
import threading
import time

import image_catalogue
import image_discovery
import locations
import cloud_prices
import ipalloc
import primary
import provisioning
from lab_creation import _RED, _YELLOW, _RESET, _empty, log, die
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

    # Whether this backend is a cloud provider: the provider gives its VMs their addresses, a VM has no MAC address
    # of the lab's choosing, and the lab's names are served by a cloud DNS VM of the account.
    CLOUD = False

    # Whether its VMs run on hypervisors this tool reaches itself: an image is a file on the hypervisor, and a
    # location is one of those hosts.
    HYPERVISOR = False

    # Whether a VM can be installed by booting it from the network, or from an ISO attached to it. A backend
    # declares it once it has been shown to netboot, not because it could in principle.
    NETBOOT = False

    # The name the image catalogue and the locations file have for this backend, when it is not NAME.
    CATALOGUE_NAME = ""

    # What an image of the account's own is on this backend: the prefix of its ID ("" when IDs have none) and
    # what the provider calls it.
    OWN_IMAGE_ID = ("", "image ID")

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


def data_disk_name(vm_name: str, number: int) -> str:
    """The name of the volume a backend that creates volumes of its own gives extra disk `number` (from 1) of
    `vm_name`: "<vm, dots as dashes>-data<N>". delete_vm() finds a VM's volumes again by it."""
    return "{}-data{}".format(vm_name.replace(".", "-"), number)
