#!/usr/bin/env python3
# scripts/setup_harvester_cluster.py — see 30_setup_harvester_cluster.sh.
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "scripts"))

import migrations  # noqa: E402
import setup_harvester_cluster as shc  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


CLUSTER = {
    "harvester_version": "v1.7.1", "token": "tok", "vip": "192.168.88.142", "install_method": "iso",
    "image_source": "/srv/scc", "ssh_authorized_keys": ["ssh-rsa A"], "password_hash": "$6$h",
    "netmask": "255.255.255.0", "gateway": "192.168.88.1", "dns_nameservers": ["192.168.88.73", "192.168.88.1"],
    "pxe_bridge": "eth1", "dhcp_mode": "proxy", "dhcp_proxy_subnet": "192.168.88.0",
    "hypervisor_bridge": "br5", "hypervisor_host": "kvm9", "hypervisor_virt_srv": "qemu+ssh://root@kvm9/system",
    "vm_mem": 32768, "vm_cpu": 8, "vm_dsk": 250, "storage_class_replica_count": 1, "data_disk": "/dev/vdb",
    "wipe_all_disks": False, "persistent_partition_size": "150Gi", "os_environment": {"HTTP_PROXY": "http://p:3128"},
    "system_settings": {"log-level": "debug"}, "post_install_settings": {"ntp-servers": "pool"},
    "nodes": [{"name": "h2.lab", "mac": "52:54:00:00:00:02", "ip": "192.168.88.144", "role": "join",
               "harvester_role": "witness"},
              {"name": "h1.lab", "mac": "52:54:00:00:00:01", "ip": "192.168.88.143", "role": "create"}],
}

# ── the lab definition a cluster file describes ────────────────────────────────────────────────────────────────────
lab = shc.lab_definition(CLUSTER)
clu = lab["kclusters"]["harvester"]
check("lab_definition: one Harvester kcluster whose create node comes first",
      list(lab["nodes"]) == ["h1.lab", "h2.lab"] and clu["clu_type"] == "harvester"
      and lab["nodes"]["h1.lab"] == {"kcluster": "harvester", "myip": "192.168.88.143", "mymac": "52:54:00:00:00:01"}
      and lab["nodes"]["h2.lab"]["harvester_role"] == "witness")
check("lab_definition: version, token, VIP, method, image source, device and replica count",
      clu["clu_rel"] == "v1.7.1" and clu["harvester_token"] == "tok" and clu["harvester_vip"] == "192.168.88.142"
      and clu["harvester_install_method"] == "iso" and clu["harvester_image_source"] == "/srv/scc"
      and clu["harvester_device"] == "/dev/vda" and clu["harvester_replica_count"] == 1)
check("lab_definition: the optional install keys become harvester_config, post_install_settings harvester_settings",
      clu["harvester_config"] == {"install": {"data_disk": "/dev/vdb", "wipe_all_disks": False,
                                              "persistentpartitionsize": "150Gi"},
                                  "os": {"environment": {"HTTP_PROXY": "http://p:3128"}},
                                  "system_settings": {"log-level": "debug"}}
      and clu["harvester_settings"] == {"ntp-servers": "pool"})
check("lab_definition: the network, sizes and PXE settings",
      lab["common"]["mygw"] == "192.168.88.1" and lab["common"]["mymask"] == "255.255.255.0"
      and lab["common"]["mydns"] == "192.168.88.73 192.168.88.1" and lab["common"]["VM_MEM"] == 32768
      and lab["pxe"] == {"pxe_bridge": "eth1", "pxe_dhcp_mode": "proxy", "pxe_dhcp_proxy_subnet": "192.168.88.0"})
with mock.patch.object(shc, "die", side_effect=SystemExit("die")):
    try:
        shc.lab_definition(dict(CLUSTER, nodes=[{"name": "a", "mac": "m", "ip": "i", "role": "join"}]))
        check("lab_definition: a file with no create node dies", False)
    except SystemExit:
        pass

backend = shc.hypervisor_backend(CLUSTER, {"VIRT_SRV": "qemu:///system", "REMOTE_HOST": "other"})
check("hypervisor_backend: the file's hypervisor keys win over lab_creation.cfg",
      backend.remote_host == "kvm9" and backend.virt_srv == "qemu+ssh://root@kvm9/system")

# ── build: every node prepared and created as setup_lab.py does, then the VIP waited for ────────────────────────────
prepared, created, warned, settings = [], [], [], []
fake_backend = mock.Mock(remote_host="kvm9")
fake_backend.create_vm.side_effect = lambda *a, **k: created.append((a, k))
with mock.patch.object(shc.harvester, "prepare_libvirt_node",
                       side_effect=lambda d, c, df, n, mac, keys, h, host: prepared.append((n, mac, keys, h, host, c))
                       or {"config_method": "kernel_iso", "boot_media": "/s/h.iso"}), \
        mock.patch.object(shc, "hypervisor_backend", return_value=fake_backend), \
        mock.patch.object(shc, "purge_known_host"), mock.patch.object(shc, "check_ssh_conn") as waited, \
        mock.patch.object(shc, "warn", side_effect=warned.append), \
        mock.patch.object(shc.harvester, "fetch_kubeconfig", return_value=Path("/k")) as kube, \
        mock.patch.object(shc.harvester, "apply_settings", side_effect=lambda k, s: settings.append((k, s))):
    shc.build(dict(CLUSTER, management_interface="ens3", automation_ip="192.168.88.73"),
              {"mysource": "elsewhere"}, {"ISO_LOC": "/iso"})
check("build: each node prepared with its MAC, the keys and password, on the file's hypervisor, at automation_ip",
      [p[:5] for p in prepared] == [("h1.lab", "52:54:00:00:00:01", ["ssh-rsa A"], "$6$h", "kvm9"),
                                    ("h2.lab", "52:54:00:00:00:02", ["ssh-rsa A"], "$6$h", "kvm9")]
      and prepared[0][5]["mysource"] == "192.168.88.73")
check("build: each node created on the file's bridge with what its preparation returned",
      created[0][0] == ("h1.lab", 8, 32768, 250, "bridge=br5,mac.address=52:54:00:00:00:01,model=virtio")
      and created[0][1] == {"os_variant": "generic", "config_method": "kernel_iso", "boot_media": "/s/h.iso"})
check("build: a key no longer read is reported", any("management_interface" in w for w in warned))
check("build: the VIP is waited for on HTTPS, then the post-install settings applied through it",
      waited.call_args[0] == ("192.168.88.142",) and waited.call_args[1]["tcp_port"] == 443
      and kube.call_args[0][0] == "192.168.88.143" and kube.call_args[0][2] == "https://192.168.88.142:6443"
      and settings == [(Path("/k"), {"ntp-servers": "pool"})])
created.clear()
with mock.patch.object(shc.harvester, "prepare_libvirt_node", return_value={"config_method": "netboot"}), \
        mock.patch.object(shc, "hypervisor_backend", return_value=fake_backend), \
        mock.patch.object(shc, "check_ssh_conn"):
    shc.build(dict(CLUSTER, create_vms=False, post_install_settings={}), {}, {})
check("build: create_vms false prepares the nodes and creates none", created == [])

# ── migration to 2.0 ───────────────────────────────────────────────────────────────────────────────────────────────
old = {"schema_version": "1.0", "management_interface": "ens3", "token": "t"}
check("harvester_cluster_2_0: management_interface is dropped and said so",
      migrations.harvester_cluster_2_0(old) and "management_interface" not in old and old["token"] == "t")
check("harvester_cluster_2_0: a file without it is unchanged", migrations.harvester_cluster_2_0({"token": "t"}) == [])
example = json.loads((_REPO / "templates" / "harvester-cluster.json.example").read_text())
check("the example is a 2.0 file with image_source and no management_interface",
      example["schema_version"] == "2.0" and "image_source" in example and "management_interface" not in example)

out = subprocess.run([sys.executable, str(_REPO / "scripts" / "setup_harvester_cluster.py"), "--help"],
                     stdout=subprocess.PIPE, universal_newlines=True)
check("--help names both install methods and the SCC source",
      out.returncode == 0 and "pxe" in out.stdout and "iso" in out.stdout and "image_source" in out.stdout)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all setup_harvester_cluster checks passed")
