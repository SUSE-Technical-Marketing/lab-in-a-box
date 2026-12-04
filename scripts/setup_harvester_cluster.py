#!/usr/bin/env python3.11
# Part of lab-in-a-box — stands up a Harvester HCI cluster on a KVM hypervisor from a standalone cluster file.
# Author/s: Raul Mahiques
# License: GPLv3
#
# A Harvester cluster is a kcluster (clu_type "harvester") and is normally written in a lab definition. This script
# builds the same cluster from a standalone file instead (templates/harvester-cluster.json.example): it turns that
# file into the lab definition it describes (lab_definition()) and installs each node exactly as setup_lab.py does,
# through libs/harvester.py and libs/netinstall.py, by netboot or from the release ISO.
#
# Usage:
#   setup_harvester_cluster.py <cluster.json>
__version__ = "__LABVERSION__"

import sys
from pathlib import Path

for _candidate in ("/usr/local/lib/lab_creation", str(Path(__file__).resolve().parent.parent / "libs")):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import backends  # noqa: E402
import harvester  # noqa: E402
import migrations  # noqa: E402
import primary  # noqa: E402
from lab_creation import check_ssh_conn, die, log, purge_known_host, warn  # noqa: E402

# Keys of the cluster file that the shared install no longer reads, and why.
IGNORED_KEYS = {
    "management_interface": "the interface is found by the node's MAC",
    "web_root": "the files are served from LAB_SETUP_PATH/harvester",
    "http_base": "the files are served from LAB_SETUP_PATH/harvester, at this node's 'mysource' or 'automation_ip'",
    "ovmf_code": "the firmware is netinstall.OVMF_CODE",
    "ovmf_vars": "the firmware is netinstall.OVMF_VARS",
    "console": "the installer's console is tty1",
}


def lab_definition(cluster_cfg: dict) -> dict:
    """
    The lab definition a cluster file describes: one kcluster "harvester" whose nodes are the file's nodes, the
    'create' node first, and the PXE settings the file names. Optional install keys of the file become
    harvester_config, its post_install_settings become harvester_settings.
    """
    nodes = sorted(cluster_cfg.get("nodes") or [], key=lambda n: n.get("role") != "create")
    if not nodes or nodes[0].get("role") != "create":
        die("cluster config has no node with role 'create' — exactly one is required to bootstrap the cluster")
    install = {k: cluster_cfg[k] for k in ("data_disk", "cluster_pod_cidr", "cluster_service_cidr", "cluster_dns")
               if cluster_cfg.get(k)}
    if "wipe_all_disks" in cluster_cfg:
        install["wipe_all_disks"] = bool(cluster_cfg["wipe_all_disks"])
    if cluster_cfg.get("persistent_partition_size"):
        install["persistentpartitionsize"] = cluster_cfg["persistent_partition_size"]
    extra = {"install": install} if install else {}
    if cluster_cfg.get("os_environment"):
        extra["os"] = {"environment": cluster_cfg["os_environment"]}
    if cluster_cfg.get("system_settings"):
        extra["system_settings"] = cluster_cfg["system_settings"]
    clu = {"clu_type": harvester.CLU_TYPE, "clu_rel": str(cluster_cfg.get("harvester_version") or "").strip(),
           "harvester_token": cluster_cfg.get("token") or die("cluster config has no 'token'"),
           "harvester_vip": cluster_cfg.get("vip") or die("cluster config has no 'vip'"),
           "harvester_install_method": cluster_cfg.get("install_method") or "",
           "harvester_image_source": cluster_cfg.get("image_source") or "",
           "harvester_device": cluster_cfg.get("device") or harvester.LIBVIRT_DEVICE,
           "harvester_config": extra, "harvester_settings": cluster_cfg.get("post_install_settings") or {}}
    if cluster_cfg.get("ntp_servers"):
        clu["harvester_ntp_servers"] = list(cluster_cfg["ntp_servers"])
    if cluster_cfg.get("storage_class_replica_count") is not None:
        clu["harvester_replica_count"] = int(cluster_cfg["storage_class_replica_count"])
    pxe = {key: cluster_cfg[src] for key, src in (
        ("pxe_bridge", "pxe_bridge"), ("pxe_dhcp_mode", "dhcp_mode"), ("pxe_dhcp_range_start", "dhcp_range_start"),
        ("pxe_dhcp_range_end", "dhcp_range_end"), ("pxe_dhcp_proxy_subnet", "dhcp_proxy_subnet")) if cluster_cfg.get(src)}
    common = {"mygw": cluster_cfg.get("gateway") or "", "mymask": cluster_cfg.get("netmask") or "",
              "mydns": " ".join(cluster_cfg.get("dns_nameservers") or []),
              "VM_MEM": cluster_cfg.get("vm_mem", 36864), "VM_CPU": cluster_cfg.get("vm_cpu", 12),
              "VM_DSK": cluster_cfg.get("vm_dsk", 260), "VM_OSVARIANT": cluster_cfg.get("os_variant", "generic")}
    return {"common": common, "pxe": pxe, "kclusters": {"harvester": clu},
            "nodes": {n["name"]: dict({"kcluster": "harvester", "myip": n["ip"], "mymac": n["mac"]},
                                      **({"harvester_role": n["harvester_role"]} if n.get("harvester_role") else {}))
                      for n in nodes}}


def hypervisor_backend(cluster_cfg: dict, config: dict) -> backends.LibvirtBackend:
    """The KVM hypervisor the nodes are created on: the file's hypervisor_* keys, else lab_creation.cfg's."""
    return backends.LibvirtBackend(
        cluster_cfg.get("hypervisor_virt_srv") or config.get("VIRT_SRV", "qemu:///system"),
        remote_host=cluster_cfg.get("hypervisor_host") or config.get("REMOTE_HOST", ""),
        iso_loc=cluster_cfg.get("iso_loc") or config.get("ISO_LOC", "/var/lib/libvirt/images/sources"),
        vm_img_loc=cluster_cfg.get("vm_img_loc") or config.get("VM_IMG_LOC", "/var/lib/libvirt/images"))


def build(cluster_cfg: dict, config: dict, defaults: dict) -> None:
    """Install every node of the cluster file and wait for the cluster, as setup_lab.py does for a kcluster."""
    for key, why in IGNORED_KEYS.items():
        if cluster_cfg.get(key):
            warn("cluster config key '{}' is no longer read: {}".format(key, why))
    definition = lab_definition(cluster_cfg)
    config = dict(config, mysource=cluster_cfg.get("automation_ip") or config.get("mysource", ""))
    defaults = dict(defaults, ISO_LOC=cluster_cfg.get("iso_loc") or defaults.get("ISO_LOC",
                                                                                  "/var/lib/libvirt/images/sources"))
    backend = hypervisor_backend(cluster_cfg, config)
    common = definition["common"]
    keys = list(cluster_cfg.get("ssh_authorized_keys") or [])
    for name, node in definition["nodes"].items():
        args = harvester.prepare_libvirt_node(definition, config, defaults, name, node["mymac"], keys,
                                              cluster_cfg.get("password_hash") or "", backend.remote_host)
        if not cluster_cfg.get("create_vms", True):
            continue
        purge_known_host(node["myip"], name)
        log("- Creating {} ({})".format(name, args["config_method"]))
        backend.create_vm(name, common["VM_CPU"], common["VM_MEM"], common["VM_DSK"],
                          "bridge={},mac.address={},model=virtio".format(cluster_cfg.get("hypervisor_bridge", "br0"),
                                                                         node["mymac"]),
                          os_variant=common["VM_OSVARIANT"], **args)
    vip = definition["kclusters"]["harvester"]["harvester_vip"]
    log("Waiting for the cluster VIP ({}) — install and first boot take 15-30+ minutes".format(vip))
    check_ssh_conn(vip, tcp_port=443, retry_interval=15, retry_limit=240)
    log("Harvester VIP is responding — https://{}/".format(vip))
    settings = definition["kclusters"]["harvester"]["harvester_settings"]
    if settings:
        create = next(iter(definition["nodes"].values()))
        dest = Path(cluster_cfg.get("kubeconfig_path") or "/etc/lab_creation/harvester-{}.kubeconfig".format(
            definition["kclusters"]["harvester"]["clu_rel"]))
        harvester.apply_settings(harvester.fetch_kubeconfig(create["myip"], dest, "https://{}:6443".format(vip)),
                                 settings)


_HELP_TEXT = """\
Usage: setup_harvester_cluster.py <cluster.json>

Stands up a Harvester HCI cluster on a KVM hypervisor from a standalone cluster file; templates/harvester-cluster.json.example
lists every key. The same cluster can be written as a kcluster with clu_type "harvester" in a lab definition, which
setup_lab.py builds the same way.

Its "install_method" key chooses how each node is installed:
  pxe   Netboot (the default). The installer is served over HTTP and nothing is staged on the hypervisor.
  iso   The release ISO attached to the node. No PXE or DHCP service is needed, but the ISO, kernel and initrd are
        staged in ISO_LOC on the hypervisor; the ISO alone is over 8 GB.
A method that cannot be used here is reported and replaced with one that can. "image_source" names a directory of
SUSE Virtualization files downloaded from SCC (an http(s) or file:// URL, or a path); empty uses the community releases.

Options:
  --help, -h  Print this help and exit.
"""


def main():
    if primary.wants_help(sys.argv[1:]):
        print(_HELP_TEXT, end="")
        sys.exit(0)
    if len(sys.argv) < 2:
        print("Usage: {} <cluster.json>".format(Path(sys.argv[0]).name))
        sys.exit(1)
    primary.load_definition(sys.argv[1])
    cluster_cfg = migrations.ensure_current_json_config(Path(sys.argv[1]), "config:harvester-cluster.json")
    build(cluster_cfg, primary.load_config(), primary.load_defaults())


if __name__ == "__main__":
    main()
