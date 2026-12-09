"""
Harvester / SUSE Virtualization clusters (kclusters entries with clu_type "harvester").

A Harvester node is an appliance: the OS, RKE2, KubeVirt and Longhorn come with it, and the cluster forms from a
Harvester configuration each node installs from. The first node of the cluster (in the lab definition's order) creates
it; the others join it through the cluster VIP. How a node gets Harvester depends on where it runs (methods_for(),
choose_method()): on a KVM hypervisor Harvester's own installer runs, by netboot or from the release ISO
(prepare_libvirt_node(), libs/netinstall.py); on a cloud the node boots a prebuilt Harvester image the user supplies,
named as SOURCE_IMAGE, with the configuration as user-data. On AWS that image is an AMI and nested virtualization has
to be on (github.com/jdreinhardt/harvester-on-aws documents building such an AMI; no code of it is used here).

clu_rel carries the Harvester version, the same field every other distribution takes its version from; empty
installs the newest stable release libs/releases.py lists.

kclusters.<name> fields read here (besides clu_type, clu_rel, mydomain):
  harvester_token          cluster token, shared by every node (default: generated when the cluster is created)
  harvester_password       password of each node's rancher user (default: the lab's ROOT_PWD_HASH)
  harvester_vip            cluster VIP; empty: a secondary private IP AWS picks on the create node
  harvester_mtu            management network MTU (default 1500; every node must use the same)
  harvester_replica_count  Longhorn replica count of the default StorageClass (create node only)
  harvester_device         install device (default /dev/nvme0n1p6, the community AMI's layout)
  harvester_ntp_servers    NTP servers (default 169.254.169.123, the AWS time service)
  harvester_config         mapping merged last into every node's Harvester configuration
  harvester_settings       name: value Harvester Settings applied once the cluster is up
  harvester_install_method on a KVM hypervisor, "pxe" (default) or "iso"; see choose_method()
  harvester_image_source   where the release's install files come from: empty for Harvester's community releases,
                           or the directory (an http(s) or file:// URL, or a path on the automation node) holding
                           the files of a SUSE Virtualization release downloaded from SCC. A netbooting node
                           downloads the ISO itself from an http(s) location; one on the automation node is served
nodes.<name> field: harvester_role (default, management, worker or witness).

On a KVM hypervisor (the libvirt backend) prepare_libvirt_node() installs each node by netboot or from the ISO,
through libs/netinstall.py, with a static address from the node's myip, mymask, mygw and mydns.

Harvester blocks root SSH: the automation node reaches the nodes as "rancher", which has passwordless sudo.
"""
import ipaddress
import json
import secrets
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import lab_secrets
import netinstall
import releases

from lab_creation import die, log, ssh_run, yaml_scalar

CLU_TYPE = "harvester"

# Where Harvester publishes a release's install assets: one directory per release tag, named
# harvester-<version>-<suffix>. The releases themselves are listed by libs/releases.py, which reads the project's
# git tags; the assets are not on GitHub, so they are addressed here.
ASSET_BASE = "https://releases.rancher.com/harvester"
ASSETS = ("amd64.iso", "vmlinuz-amd64", "initrd-amd64", "rootfs-amd64.squashfs")

# How a Harvester cluster's nodes get installed. Every method installs the same appliance from the same release
# assets and ends with the same cluster; they differ only in how a node reaches the installer.
#   pxe   : netboot, the installer fetched over HTTP by iPXE (libs/netinstall.py).
#   iso   : the release ISO attached to the VM, booted through its own kernel and initrd. No PXE, no DHCP
#           service; the node is served only its configuration, everything it installs comes off the ISO.
#   image : a prebuilt Harvester image already in a cloud, named as the node's SOURCE_IMAGE.
METHOD_PXE = netinstall.METHOD_PXE
METHOD_ISO = netinstall.METHOD_ISO
METHOD_IMAGE = "image"
METHODS = (METHOD_PXE, METHOD_ISO, METHOD_IMAGE)

# Backends that can netboot a VM, which is what makes pxe available and preferred there. A backend joins this
# list once it has been shown to netboot, not because it could in principle.
PXE_CAPABLE_BACKENDS = ("libvirt",)

# Backends a VM boots from an image that already exists in the platform, which is every cloud backend: none of
# them hands a VM to a netboot or an attached ISO.
IMAGE_ONLY_METHODS = (METHOD_IMAGE,)

DEFAULT_MTU = 1500
DEFAULT_DEVICE = "/dev/nvme0n1p6"
AWS_NTP = "169.254.169.123"
# A KVM hypervisor's virtio disk, and the NTP servers of a node that is not on AWS.
LIBVIRT_DEVICE = "/dev/vda"
LIBVIRT_NTP = ("0.suse.pool.ntp.org", "1.suse.pool.ntp.org")
# The names a release's files carry, as <prefix>-<version>-<suffix>: SUSE Virtualization's (from SCC), then the
# community's. A location the lab names is searched for each in turn.
FILE_PREFIXES = ("suse-virtualization", "harvester")
# What each method installs from. A netbooting node also fetches the ISO itself, from install.iso_url: straight
# from an http(s) location, or served by this automation node when it is one of its own files.
PXE_FILES = ("vmlinuz-amd64", "initrd-amd64", "rootfs-amd64.squashfs", "amd64.iso")
ISO_FILES = ("amd64.iso", "vmlinuz-amd64", "initrd-amd64")
# One node is prepared at a time: the PXE service is rewritten with every node netbooted so far.
_prepare_lock = threading.Lock()
SSH_USER = "rancher"
KUBECONFIG_DIR = Path("/etc/lab_creation")
# Ports the cluster serves beyond SSH: HTTP redirect, UI/API, Kubernetes API, RKE2 supervisor.
OPEN_PORTS = ["80", "443", "6443", "9345"]


def asset_url(version: str, suffix: str) -> str:
    """The URL of one install asset of `version`, e.g. asset_url("v1.9.1", "amd64.iso")."""
    return "{}/{}/harvester-{}-{}".format(ASSET_BASE, version, version, suffix)


def methods_for(backend: str) -> tuple:
    """
    The install methods `backend` can do, the preferred one first.

    A backend that can netboot can also boot an attached ISO, and netboot is preferred there: it needs nothing
    staged on the hypervisor, where the ISO alone is over 8 GB. Every other backend is a cloud, which boots a VM
    only from an image already in the platform.
    """
    return (METHOD_PXE, METHOD_ISO) if str(backend or "").strip().lower() in PXE_CAPABLE_BACKENDS \
        else IMAGE_ONLY_METHODS


def choose_method(named: str, backend: str) -> tuple:
    """
    (method, warning) for a node on `backend`: the method `named`, or the one preferred on that backend when
    nothing is named.

    A method that backend cannot do is not an error. It is answered with the preferred method and a warning
    saying what was asked for, why it does not apply and what is being done instead, so a lab written for one
    target still builds on another.
    """
    usable = methods_for(backend)
    asked = str(named or "").strip().lower()
    if not asked:
        return usable[0], ""
    if asked in usable:
        return asked, ""
    if asked in METHODS:
        return usable[0], ("install method '{}' cannot be used on the {} backend; installing by '{}' "
                           "instead".format(asked, backend or "configured", usable[0]))
    return usable[0], ("unknown install method '{}', expected one of {}; installing by '{}' instead".format(
        asked, ", ".join(METHODS), usable[0]))


def iso_kernel_args(config_url: str, console: str = "tty1") -> str:
    """
    The kernel command line that installs Harvester unattended from an attached ISO, with the node's own
    configuration fetched from `config_url`.

    The live-medium arguments are the ones the ISO's own boot menu uses (package/harvester-os/iso/boot/grub2/
    grub.cfg in the Harvester source): the installer finds the ISO by its COS_LIVE volume label, so the squashfs
    comes off the ISO rather than over the network, which is the whole point of this method. automatic and
    skipchecks are the same two the netboot path passes. powerOff stops the installed node at the end of the
    install, so the domain can be taken off its installer kernel before it is started for real.
    """
    return (" ".join([
        "cdroot", "root=live:CDLABEL=COS_LIVE", "rd.live.dir=/", "rd.live.squashimg=rootfs.squashfs",
        "console={}".format(console), "rd.cos.disable", "net.ifnames=1",
        "harvester.install.automatic=true", "harvester.install.skipchecks=true",
        "harvester.install.powerOff=true",
        "harvester.install.config_url={}".format(config_url),
    ]))


def checksum_url(version: str) -> str:
    """Where Harvester publishes the sha512 of every asset of `version`, in sha512sum's own two-column format."""
    return "{}/{}/harvester-{}-amd64.sha512".format(ASSET_BASE, version, version)


def pxe_kernel_args(squashfs_url: str, config_url: str, console: str = "tty1") -> str:
    """The kernel command line that netboots the Harvester installer with its live root image from
    `squashfs_url` and installs unattended from the node configuration at `config_url`."""
    return " ".join([
        "ip=dhcp", "rd.net.dhcp.retry=30", "rd.cos.disable", "rd.noverifyssl", "net.ifnames=1",
        "root=live:{}".format(squashfs_url), "console={}".format(console),
        "harvester.install.automatic=true", "harvester.install.skipchecks=true",
        "harvester.install.config_url={}".format(config_url),
    ])


def _location(source: str) -> str:
    """`source` as a URL: an http(s) or file:// URL as it is, a path on this node as a file:// URL."""
    return source if "://" in source else Path(source).resolve().as_uri()


def _readable(url: str) -> bool:
    """Whether `url` answers with content (an http(s) or file:// URL)."""
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            return bool(resp.read(1))
    except (OSError, ValueError):
        return False


def release_files(version: str, suffixes, source: str = "") -> tuple:
    """
    ([(file name, url), ...], checksum url) of `suffixes` of release `version`. With no `source` they are the
    community release's files (asset_url, checksum_url). Otherwise `source` is the directory holding them
    (harvester_image_source), and the first of FILE_PREFIXES whose sha512 file it holds names them; it dies when it
    holds none, since no file is booted unverified.
    """
    if not source:
        return [("harvester-{}-{}".format(version, s), asset_url(version, s)) for s in suffixes], \
            checksum_url(version)
    base = _location(source).rstrip("/")
    for prefix in FILE_PREFIXES:
        digest = "{}/{}-{}-amd64.sha512".format(base, prefix, version)
        if _readable(digest):
            return [("{}-{}-{}".format(prefix, version, s), "{}/{}-{}-{}".format(base, prefix, version, s))
                    for s in suffixes], digest
    die("harvester_image_source {} holds no {} checksum file for {}".format(
        source, " or ".join("{}-{}-amd64.sha512".format(p, version) for p in FILE_PREFIXES), version))


def cluster_cfg(definition: dict, clu_name: str) -> dict:
    """kclusters.<clu_name> as written in the lab definition ({} when absent)."""
    return (definition.get("kclusters") or {}).get(clu_name) or {}


def cluster_of(definition: dict, vm_name: str) -> str:
    """The Harvester cluster VM `vm_name` belongs to, or "" when it is not a Harvester node."""
    clu = ((definition.get("nodes") or {}).get(vm_name) or {}).get("kcluster") or ""
    return clu if clu and cluster_cfg(definition, clu).get("clu_type") == CLU_TYPE else ""


def cluster_nodes(definition: dict, clu_name: str) -> list:
    """The names of the nodes in cluster `clu_name`, in the lab definition's order; the first creates the cluster."""
    return [n for n, cfg in (definition.get("nodes") or {}).items() if (cfg or {}).get("kcluster") == clu_name]


def create_node(definition: dict, clu_name: str) -> str:
    """The node that creates cluster `clu_name`."""
    nodes = cluster_nodes(definition, clu_name)
    return nodes[0] if nodes else ""


# The cluster tokens generated by this process, by cluster name: every node of a cluster is installed with the same one.
_generated_tokens = {}


def token_is_generated(definition: dict, clu_name: str) -> bool:
    """
    Whether cluster `clu_name` names no harvester_token, so that one is generated each time the cluster is created.
    Such a cluster is rebuilt whole: a node kept from an earlier run holds a token no later run can learn.
    """
    return not cluster_cfg(definition, clu_name).get("harvester_token")


def cluster_token(definition: dict, clu_name: str, vm_name: str) -> str:
    """
    The token node `vm_name` of cluster `clu_name` is installed with: harvester_token, or one generated when the
    create node is installed, reported with the lab's generated secrets, and given to every node installed after it
    by this process. A joining node installed without its create node cannot learn a generated token, which stops
    the run.
    """
    token = cluster_cfg(definition, clu_name).get("harvester_token")
    if token:
        return str(token)
    first = create_node(definition, clu_name)
    if vm_name == first and clu_name not in _generated_tokens:
        _generated_tokens[clu_name] = secrets.token_hex(16)
        lab_secrets.report("harvester cluster token ({})".format(clu_name), _generated_tokens[clu_name])
    return _generated_tokens.get(clu_name) or die(
        "Harvester cluster '{}' names no harvester_token, so its token is generated when its first node '{}' is "
        "created: build the whole cluster in one setup_lab.py run, or set harvester_token".format(clu_name, first))


def _merge(base: dict, extra: dict) -> dict:
    """`base` with mapping `extra` merged in recursively (extra wins)."""
    out = dict(base)
    for k, v in (extra or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def password_hash(definition: dict, clu_name: str, fallback: str) -> str:
    """
    The crypt (SHA-512) hash of cluster `clu_name`'s harvester_password, made by `openssl passwd -6` with the
    password on stdin, or `fallback` (the lab's ROOT_PWD_HASH) when the cluster sets none.
    """
    password = str(cluster_cfg(definition, clu_name).get("harvester_password") or "")
    if not password:
        return fallback
    r = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=password + "\n", stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    if r.returncode != 0 or not r.stdout.startswith("$6$"):
        die("could not hash harvester_password of cluster '{}': {}".format(clu_name, r.stderr.strip()))
    return r.stdout.strip()


def static_network(definition: dict, vm_name: str, mymac: str) -> dict:
    """
    The management network of a node with a static address, from its myip, mymask, mygw and mydns (its own, else
    common's): the interface is found by its MAC address `mymac`, which the installer looks up itself, so the
    hypervisor's device naming does not matter.
    """
    node = (definition.get("nodes") or {}).get(vm_name) or {}
    common = definition.get("common") or {}

    def field(name):
        return str(node.get(name) or common.get(name) or "").strip()

    mask = field("mymask")
    return {"mac": mymac, "ip": field("myip") or die("Harvester node '{}' has no myip".format(vm_name)),
            "netmask": str(ipaddress.ip_network("0.0.0.0/{}".format(mask)).netmask) if mask.isdigit() else mask,
            "gateway": field("mygw"), "dns": [d for d in field("mydns").replace(",", " ").split() if d]}


def iso_location(url: str) -> str:
    """The URL a netbooting node downloads the release ISO at `url` from itself: `url` when it is http(s), else empty,
    since a file:// URL names a file on this automation node, which serves it instead."""
    return url if url.startswith(("http://", "https://")) else ""


def node_config(definition: dict, clu_name: str, vm_name: str, vip: str, ssh_keys: list, password_hash: str,
                network: dict = None, iso_url: str = "") -> dict:
    """
    The Harvester configuration (scheme_version 1) of node `vm_name`: create mode for the first node, join mode
    through `vip` for the others. Without `network` the node takes its address by DHCP on eth0, as on a cloud; with
    a static_network() it is installed on a KVM hypervisor, on LIBVIRT_DEVICE unless harvester_device says
    otherwise, from `iso_url` when it netboots.
    """
    clu = cluster_cfg(definition, clu_name)
    node = (definition.get("nodes") or {}).get(vm_name) or {}
    token = cluster_token(definition, clu_name, vm_name)
    creating = vm_name == create_node(definition, clu_name)
    mgmt = {
        "interfaces": [{"name": "eth0"}],
        "method": "dhcp",
        "bond_options": {"mode": "active-backup", "miimon": 100},
        "mtu": int(clu.get("harvester_mtu") or DEFAULT_MTU),
        "default_route": True,
    }
    if network:
        # The key spellings are the ones the netboot install was proven with.
        mgmt.update({"interfaces": [{"hwAddr": network["mac"]}], "method": "static", "ip": network["ip"],
                     "subnetmask": network["netmask"], "gateway": network["gateway"]})
    install = {
        "automatic": True,
        "mode": "create" if creating else "join",
        "device": clu.get("harvester_device") or (LIBVIRT_DEVICE if network else DEFAULT_DEVICE),
        "management_interface": mgmt,
    }
    if iso_url:
        install["iso_url"] = iso_url
    if node.get("harvester_role"):
        install["role"] = node["harvester_role"]
    cfg = {"scheme_version": 1, "token": token}
    if creating:
        install.update({"vip": vip, "vip_mode": "static"})
        if clu.get("harvester_replica_count") not in (None, ""):
            install["harvester"] = {"storage_class": {"replica_count": int(clu["harvester_replica_count"])}}
    else:
        cfg["server_url"] = "https://{}:443".format(vip)
    cfg["os"] = {
        "hostname": vm_name,
        "ssh_authorized_keys": list(ssh_keys),
        "ntp_servers": list(clu.get("harvester_ntp_servers") or (LIBVIRT_NTP if network else [AWS_NTP])),
    }
    if network:
        # The installer refuses a static address without DNS servers.
        cfg["os"]["dns_nameservers"] = network["dns"] or die("Harvester node '{}' has no mydns".format(vm_name))
    if password_hash:
        cfg["os"]["password"] = password_hash
    cfg["install"] = install
    return _merge(cfg, clu.get("harvester_config") or {})


def cluster_vip(definition: dict, clu_name: str) -> str:
    """
    The VIP of cluster `clu_name` on a KVM hypervisor: harvester_vip, or a free address of the lab's network picked
    once (libs/ipalloc.py) and written into the definition, so every node of the cluster joins the same one.
    """
    import ipalloc
    clu = (definition.get("kclusters") or {}).get(clu_name)
    if not clu.get("harvester_vip"):
        clu["harvester_vip"] = ipalloc.allocate("{}-vip".format(clu_name), definition,
                                                mydomain=clu.get("mydomain") or
                                                (definition.get("common") or {}).get("mydomain") or "")
    return clu["harvester_vip"]


def prepare_libvirt_node(definition: dict, config: dict, defaults: dict, vm_name: str, mymac: str, ssh_keys: list,
                         password_hash: str, remote_host: str) -> dict:
    """
    Everything Harvester node `vm_name` (MAC `mymac`) on a KVM hypervisor needs before it is created, and the
    create_vm() arguments that install it. The release is clu_rel (the newest stable one when empty), its files come
    from harvester_image_source (release_files()) and the method is harvester_install_method (choose_method()):

      pxe  the files are published in LAB_SETUP_PATH/harvester/<version>, the node's configuration and iPXE script
           in LAB_SETUP_PATH/harvester/<cluster>, all served over HTTP by this automation node ("mysource"), and the
           PXE service is configured for every node netbooted so far; config_method "netboot". An ISO at an
           http(s) location is not published: the node's installer downloads it from there (iso_location()).
      iso  the ISO, kernel and initrd are staged in ISO_LOC on `remote_host`, the node's configuration is served
           over HTTP; config_method "kernel_iso".
    """
    import services
    clu_name = cluster_of(definition, vm_name)
    clu = (definition.get("kclusters") or {}).get(clu_name)
    with _prepare_lock:
        version = str(clu.get("clu_rel") or "").strip() or releases.newest(CLU_TYPE)
        clu["clu_rel"] = version
        method, warning = choose_method(clu.get("harvester_install_method"), "libvirt")
        if warning:
            log("WARNING: Harvester cluster '{}': {}".format(clu_name, warning))
        source = str(clu.get("harvester_image_source") or "").strip()
        vip = cluster_vip(definition, clu_name)
        lab_setup_path = defaults.get("LAB_SETUP_PATH", "/srv/www/htdocs/lab_creation")
        host = config.get("mysource") or die("lab_creation.cfg has no 'mysource', the address a Harvester node "
                                             "fetches its installer and configuration from")
        http_base = "http://{}/lab_creation/harvester".format(host)
        configs = Path(lab_setup_path) / "harvester" / clu_name
        configs.mkdir(parents=True, exist_ok=True)
        config_url = "{}/{}/config-{}.yaml".format(http_base, clu_name, vm_name)
        network = static_network(definition, vm_name, mymac)

        if method == METHOD_ISO:
            files, digest = release_files(version, ISO_FILES, source)
            iso, kernel, initrd = netinstall.stage_assets(remote_host, defaults.get("ISO_LOC", "/var/lib/libvirt/"
                                                                                    "images/sources"),
                                                          files, digest)
            (configs / "config-{}.yaml".format(vm_name)).write_text(user_data(node_config(
                definition, clu_name, vm_name, vip, ssh_keys, password_hash, network=network)))
            return {"config_method": "kernel_iso", "boot_kernel": kernel, "boot_initrd": initrd,
                    "boot_cmdline": iso_kernel_args(config_url), "boot_media": iso}

        files, digest = release_files(version, PXE_FILES, source)
        iso_url = iso_location(files[PXE_FILES.index("amd64.iso")][1])
        netinstall.publish_assets([f for f in files if f[1] != iso_url], Path(lab_setup_path) / "harvester" / version,
                                  digest)
        names = {suffix: "{}/{}/{}".format(http_base, version, name) for suffix, (name, _) in zip(PXE_FILES, files)}
        (configs / "config-{}.yaml".format(vm_name)).write_text(user_data(node_config(
            definition, clu_name, vm_name, vip, ssh_keys, password_hash, network=network,
            iso_url=iso_url or names["amd64.iso"])))
        (configs / "ipxe-{}".format(vm_name)).write_text(netinstall.ipxe_script(
            names["vmlinuz-amd64"], names["initrd-amd64"],
            pxe_kernel_args(names["rootfs-amd64.squashfs"], config_url)))
        node = definition["nodes"][vm_name]
        node["mymac"] = mymac
        node["pxe_ipxe_url"] = "{}/{}/ipxe-{}".format(http_base, clu_name, vm_name)
        netbooted = {n: {"mymac": c["mymac"], "pxe_ipxe_url": c["pxe_ipxe_url"]}
                     for n, c in definition["nodes"].items() if (c or {}).get("pxe_ipxe_url")}
        svc = services.get("pxe", lab_setup_path=lab_setup_path)
        svc.install()
        svc.configure({"nodes": netbooted,
                       "pxe": netinstall.pxe_section(definition, network["gateway"], network["netmask"])}, config)
        svc.enable()
        return {"config_method": "netboot"}


def user_data(cfg: dict) -> str:
    """Harvester configuration `cfg` as user-data text (JSON, which the installer reads as YAML)."""
    return json.dumps(cfg, indent=2) + "\n"


def problems(definition: dict, backend_name_of) -> list:
    """What prevents the lab's Harvester clusters from being created, as sentences. `backend_name_of(vm_name)` gives a
    node's effective backend name. A node on a KVM hypervisor is installed by Harvester's own installer; a node on a
    cloud needs a prebuilt Harvester image as SOURCE_IMAGE."""
    out = []
    nodes = definition.get("nodes") or {}
    for clu_name, clu in (definition.get("kclusters") or {}).items():
        if (clu or {}).get("clu_type") != CLU_TYPE:
            continue
        members = cluster_nodes(definition, clu_name)
        if not members:
            out.append("Harvester cluster '{}' has no node".format(clu_name))
        if clu.get("addons"):
            out.append("Harvester cluster '{}' lists add-ons; add-ons are not installed on a Harvester cluster "
                       "yet".format(clu_name))
        # Only what the definition names is checked, by shape alone: resolving the default would read the
        # release list, and this runs in the public Validate endpoint, which must make no outbound request.
        named = str(clu.get("clu_rel") or "").strip()
        if named and not releases.is_version(CLU_TYPE, named):
            out.append("Harvester cluster '{}' names clu_rel '{}', which is not a Harvester release tag; "
                       "name one of https://github.com/harvester/harvester/releases, e.g. v1.9.1".format(
                           clu_name, named))
        source = str(clu.get("harvester_image_source") or "").strip()
        if source.startswith(("ftp:", "sftp:")) or ("://" in source and not source.startswith(
                ("http://", "https://", "file://"))):
            out.append("Harvester cluster '{}': harvester_image_source must be an http(s) or file:// URL, or a "
                       "path on the automation node".format(clu_name))
        for vm in members:
            cfg = nodes.get(vm) or {}
            common = definition.get("common") or {}
            backend = backend_name_of(vm)
            # A backend that can netboot installs the node with Harvester's own installer and needs no image.
            if choose_method("", backend)[0] != METHOD_IMAGE:
                continue
            if backend == "aws":
                nested = cfg.get("aws_nested_virtualization", common.get("aws_nested_virtualization"))
                if str(nested).lower() != "true":
                    out.append("Harvester node '{}' needs aws_nested_virtualization: \"true\"".format(vm))
            image = str(cfg.get("SOURCE_IMAGE") or common.get("SOURCE_IMAGE") or "")
            if not image:
                out.append("Harvester node '{}' needs a prebuilt Harvester image as SOURCE_IMAGE".format(vm))
            elif backend == "aws" and not image.startswith("ami-"):
                out.append("Harvester node '{}' needs its Harvester AMI ID as SOURCE_IMAGE".format(vm))
    return out


def wait_https(host: str, timeout: int = 2400, interval: int = 15) -> None:
    """Wait until https://`host`/ answers (any HTTP status; the certificate is self-signed); die after `timeout` s."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    deadline = time.time() + timeout
    while True:
        try:
            urllib.request.urlopen("https://{}/".format(host), context=ctx, timeout=10)
            return
        except urllib.error.HTTPError:
            return
        except (urllib.error.URLError, OSError):
            pass
        if time.time() > deadline:
            die("Harvester on {} did not answer on HTTPS within {} s".format(host, timeout))
        time.sleep(interval)


def kubeconfig_path(clu_name: str) -> Path:
    """Where the kubeconfig of Harvester cluster `clu_name` is kept on the automation node."""
    return KUBECONFIG_DIR / "harvester-{}.kubeconfig".format(clu_name)


def fetch_kubeconfig(host: str, dest: Path, server: str, tls_server_name: str = "") -> Path:
    """
    Copy the RKE2 kubeconfig of the Harvester node at `host` (read as "rancher" with sudo) to `dest` (mode 0600), with
    its server set to `server` (e.g. "https://<ip>:6443"). `tls_server_name` names the certificate to expect when
    `server` is an address the certificate does not cover (e.g. a public IP in front of the VIP).
    """
    text = ssh_run(host, "sudo cat /etc/rancher/rke2/rke2.yaml", user=SSH_USER, capture=True).stdout
    text = text.replace("https://127.0.0.1:6443", server)
    if tls_server_name:
        text = text.replace("    server: {}\n".format(server),
                            "    server: {}\n    tls-server-name: {}\n".format(server, tls_server_name))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text)
    dest.chmod(0o600)
    return dest


def wait_nodes_ready(kubeconfig: Path, count: int, timeout: int = 3600, interval: int = 30) -> None:
    """Wait until the cluster reached through `kubeconfig` has `count` Ready nodes; die after `timeout` s."""
    deadline = time.time() + timeout
    while True:
        r = subprocess.run(["kubectl", "--kubeconfig", str(kubeconfig), "get", "nodes", "--no-headers"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
        ready = sum(1 for line in r.stdout.splitlines() if len(line.split()) > 1 and line.split()[1] == "Ready")
        if r.returncode == 0 and ready >= count:
            return
        if time.time() > deadline:
            die("Harvester cluster has {} of {} nodes Ready after {} s".format(ready, count, timeout))
        time.sleep(interval)


def apply_settings(kubeconfig: Path, settings: dict) -> None:
    """Apply `settings` (name: value) as harvesterhci.io/v1beta1 Setting objects through `kubeconfig`."""
    for name, value in (settings or {}).items():
        manifest = (
            "apiVersion: harvesterhci.io/v1beta1\n"
            "kind: Setting\n"
            "metadata:\n"
            "  name: {}\n"
            "value: {}\n"
        ).format(name, yaml_scalar(value))
        log("- applying Harvester Setting '{}'".format(name))
        r = subprocess.run(["kubectl", "--kubeconfig", str(kubeconfig), "apply", "-f", "-"],
                           input=manifest, universal_newlines=True)
        if r.returncode != 0:
            die("failed to apply Harvester Setting '{}'".format(name))
