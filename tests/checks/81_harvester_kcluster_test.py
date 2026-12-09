#!/usr/bin/env python3
# libs/harvester.py — see 81_harvester_kcluster.sh.
import json
import subprocess
import sys
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import harvester  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


LAB = {
    "common": {"backend": "aws", "aws_nested_virtualization": "true", "SOURCE_IMAGE": "ami-0123"},
    "kclusters": {"hv": {"clu_type": "harvester", "harvester_token": "tok", "harvester_mtu": "9000",
                         "harvester_replica_count": "1", "harvester_config": {"os": {"dns_nameservers": ["1.1.1.1"]}}}},
    "nodes": {"h1": {"kcluster": "hv"}, "h2": {"kcluster": "hv", "harvester_role": "witness"}},
}

# ── node_config ────────────────────────────────────────────────────────────────────────────────────────────────────
create = harvester.node_config(LAB, "hv", "h1", "10.0.0.9", ["ssh-ed25519 K"], "$6$hash")
join = harvester.node_config(LAB, "hv", "h2", "10.0.0.9", ["ssh-ed25519 K"], "")
check("node_config: the first node creates the cluster with the VIP", create["install"]["mode"] == "create"
      and create["install"]["vip"] == "10.0.0.9" and create["install"]["vip_mode"] == "static")
check("node_config: the other nodes join through the VIP", join["install"]["mode"] == "join"
      and join["server_url"] == "https://10.0.0.9:443" and "vip" not in join["install"])
check("node_config: token, hostname, keys and the default AWS NTP server",
      create["token"] == "tok" and create["os"]["hostname"] == "h1" and create["os"]["ssh_authorized_keys"] == ["ssh-ed25519 K"]
      and create["os"]["ntp_servers"] == [harvester.AWS_NTP])
check("node_config: the password hash only when given", create["os"]["password"] == "$6$hash" and "password" not in join["os"])
check("node_config: MTU and the replica count (create node only)", create["install"]["management_interface"]["mtu"] == 9000
      and create["install"]["harvester"]["storage_class"]["replica_count"] == 1 and "harvester" not in join["install"])
check("node_config: harvester_role on the node", join["install"]["role"] == "witness" and "role" not in create["install"])
check("node_config: harvester_config merged in last, recursively",
      create["os"]["dns_nameservers"] == ["1.1.1.1"] and create["os"]["hostname"] == "h1")
check("user_data: the configuration as JSON", json.loads(harvester.user_data(create)) == create)
# ── a cluster that names no token generates one ────────────────────────────────────────────────────────────────────
NO_TOKEN = {"kclusters": {"gen": {"clu_type": "harvester"}},
            "nodes": {"g1": {"kcluster": "gen"}, "g2": {"kcluster": "gen"}}}
check("token_is_generated: only for a cluster that names none",
      harvester.token_is_generated(NO_TOKEN, "gen") and not harvester.token_is_generated(LAB, "hv"))
with mock.patch.object(harvester, "die", side_effect=SystemExit("no token")):
    try:
        harvester.node_config(NO_TOKEN, "gen", "g2", "v", [], "")
        check("cluster_token: a joining node installed before its create node stops the run", False)
    except SystemExit:
        pass
with mock.patch.object(harvester.lab_secrets, "report") as reported:
    first = harvester.node_config(NO_TOKEN, "gen", "g1", "v", [], "")["token"]
    again = harvester.node_config(NO_TOKEN, "gen", "g1", "v", [], "")["token"]
    joined = harvester.node_config(NO_TOKEN, "gen", "g2", "v", [], "")["token"]
check("cluster_token: generated on the create node and shared by every node", len(first) == 32 and first == again == joined)
check("cluster_token: reported once with the lab's generated secrets, and not written into the definition",
      reported.call_count == 1 and reported.call_args[0][1] == first and "harvester_token" not in NO_TOKEN["kclusters"]["gen"])

# ── which install method a target gets ─────────────────────────────────────────────────────────────────────────────
# A backend that netboots is offered netboot first, because the ISO alone is over 8 GB and has to be staged on
# the hypervisor. Every other backend is a cloud, which boots a node only from an image already in it.
check("methods: a hypervisor can netboot or install from the ISO, netboot first",
      harvester.methods_for("libvirt") == ("pxe", "iso"))
check("methods: a cloud boots a prebuilt image only", harvester.methods_for("aws") == ("image",))
check("methods: naming nothing gets the preferred method of that target",
      harvester.choose_method("", "libvirt") == ("pxe", "") and harvester.choose_method("", "gcp") == ("image", ""))
check("methods: a method the target can do is used as asked",
      harvester.choose_method("iso", "libvirt") == ("iso", ""))
method, complaint = harvester.choose_method("pxe", "aws")
check("methods: a method the target cannot do falls back to one that works", method == "image")
check("methods: and says what was asked for, why it does not apply and what it did instead",
      "'pxe'" in complaint and "aws" in complaint and "'image'" in complaint)
method, complaint = harvester.choose_method("nonsense", "libvirt")
check("methods: an unknown method falls back too, listing the real ones",
      method == "pxe" and all(m in complaint for m in harvester.METHODS))

# ── the kernel command line of an ISO install ──────────────────────────────────────────────────────────────────────
args = harvester.iso_kernel_args("http://10.0.0.1/config-h1.yaml")
check("iso: the installer finds the medium by the ISO's own volume label, not over the network",
      "root=live:CDLABEL=COS_LIVE" in args and "http" not in args.split("config_url=")[0])
check("iso: it installs unattended",
      "harvester.install.automatic=true" in args and "harvester.install.skipchecks=true" in args)
check("iso: and powers the node off at the end, so it can be taken off the installer kernel",
      "harvester.install.powerOff=true" in args)
check("iso: the node's own configuration is fetched from where it was published",
      "harvester.install.config_url=http://10.0.0.1/config-h1.yaml" in args)
check("iso: the console is configurable", "console=ttyS0" in harvester.iso_kernel_args("http://x/c", "ttyS0"))
check("iso: the checksum published for a release is the sha512 of every asset",
      harvester.checksum_url("v1.9.1").endswith("/harvester-v1.9.1-amd64.sha512"))

# ── problems ───────────────────────────────────────────────────────────────────────────────────────────────────────
check("problems: none for a valid lab", harvester.problems(LAB, lambda vm: "aws") == [])
bad = {"kclusters": {"hv": {"clu_type": "harvester", "addons": ["rancher"]}, "e": {"clu_type": "harvester"}},
       "nodes": {"h1": {"kcluster": "hv", "SOURCE_IMAGE": "harvester.qcow2"}}}
out = harvester.problems(bad, lambda vm: "libvirt")
for expected in ("'e' has no node", "lists add-ons"):
    check("problems: reports " + expected, any(expected in p for p in out))
check("problems: a cluster without harvester_token is not refused", not any("harvester_token" in p for p in out))
check("problems: a node on a KVM hypervisor is installed there, so it needs no image and is not refused",
      not any("libvirt" in p or "image" in p for p in out))
check("problems: and is not told it must be on AWS, since any cloud will do",
      not any("must use the aws backend" in p for p in out))
check("problems: an image source must be an http(s) or file:// URL or a path",
      any("harvester_image_source" in p for p in harvester.problems(
          {"kclusters": {"hv": {"clu_type": "harvester", "harvester_token": "t", "harvester_image_source": "ftp://x/y"}},
           "nodes": {"h1": {"kcluster": "hv"}}}, lambda vm: "libvirt"))
      and harvester.problems({"kclusters": {"hv": {"clu_type": "harvester", "harvester_token": "t",
                                                   "harvester_image_source": "/srv/scc"}},
                              "nodes": {"h1": {"kcluster": "hv"}}}, lambda vm: "libvirt") == [])

# A cloud other than AWS needs a prebuilt image and nothing AWS-specific.
other = {"kclusters": {"hv": {"clu_type": "harvester", "mydomain": "x.lab", "harvester_token": "t"}},
         "nodes": {"h1": {"kcluster": "hv", "SOURCE_IMAGE": "harvester-v1.9.1"}}}
check("problems: a prebuilt image on another cloud is accepted",
      harvester.problems(other, lambda vm: "gcp") == [])
check("problems: nested virtualization is asked for on AWS only",
      any("aws_nested_virtualization" in p for p in harvester.problems(other, lambda vm: "aws"))
      and not any("aws_nested_virtualization" in p for p in harvester.problems(other, lambda vm: "gcp")))
no_image = {"kclusters": {"hv": {"clu_type": "harvester", "mydomain": "x.lab", "harvester_token": "t"}},
            "nodes": {"h1": {"kcluster": "hv"}}}
check("problems: a cloud node with no image at all is reported",
      any("needs a prebuilt Harvester image" in p for p in harvester.problems(no_image, lambda vm: "gcp")))
check("problems: on AWS the image still has to be an AMI",
      any("Harvester AMI ID" in p for p in harvester.problems(other, lambda vm: "aws")))

# ── wait_https ─────────────────────────────────────────────────────────────────────────────────────────────────────
answers = [urllib.error.URLError("refused"), OSError("reset"), None]


def urlopen(url, **kw):
    a = answers.pop(0)
    if a:
        raise a


with mock.patch.object(harvester.urllib.request, "urlopen", side_effect=urlopen) as opened, \
        mock.patch.object(harvester.time, "sleep") as slept:
    harvester.wait_https("10.0.0.5")
check("wait_https: retries until the node answers", opened.call_count == 3 and slept.call_count == 2
      and opened.call_args[0][0] == "https://10.0.0.5/")
with mock.patch.object(harvester.urllib.request, "urlopen",
                       side_effect=urllib.error.HTTPError("u", 401, "auth", {}, None)) as opened:
    harvester.wait_https("10.0.0.5")
check("wait_https: any HTTP status counts as an answer", opened.call_count == 1)
clock = iter([0, 0, 10, 10])
with mock.patch.object(harvester.urllib.request, "urlopen", side_effect=OSError("down")), \
        mock.patch.object(harvester.time, "time", side_effect=lambda: next(clock)), \
        mock.patch.object(harvester.time, "sleep"), \
        mock.patch.object(harvester, "die", side_effect=SystemExit("timeout")) as died:
    try:
        harvester.wait_https("10.0.0.5", timeout=5)
    except SystemExit:
        pass
check("wait_https: dies after the timeout", died.called)

# ── kubeconfig_path / fetch_kubeconfig ─────────────────────────────────────────────────────────────────────────────
check("kubeconfig_path: per cluster under /etc/lab_creation",
      harvester.kubeconfig_path("hv") == Path("/etc/lab_creation/harvester-hv.kubeconfig"))
remote = "clusters:\n- cluster:\n    server: https://127.0.0.1:6443\n  name: default\n"
# ── on a KVM hypervisor ────────────────────────────────────────────────────────────────────────────────────────────
KVM = {"common": {"mymask": "24", "mygw": "192.168.88.1", "mydns": "192.168.88.73", "mydomain": "lab"},
       "kclusters": {"hv": {"clu_type": "harvester", "clu_rel": "v1.9.1", "harvester_token": "tok",
                            "harvester_vip": "192.168.88.140"}},
       "nodes": {"h1.lab": {"kcluster": "hv", "myip": "192.168.88.141"},
                 "h2.lab": {"kcluster": "hv", "myip": "192.168.88.142"}}}
check("password_hash: no harvester_password keeps the lab's ROOT_PWD_HASH",
      harvester.password_hash(KVM, "hv", "$6$lab") == "$6$lab")
_pw = json.loads(json.dumps(KVM))
_pw["kclusters"]["hv"]["harvester_password"] = "s3cret"
with mock.patch.object(harvester.subprocess, "run",
                       return_value=subprocess.CompletedProcess([], 0, "$6$salt$hash\n", "")) as _run:
    _hashed = harvester.password_hash(_pw, "hv", "$6$lab")
check("password_hash: harvester_password is hashed by openssl passwd -6, the password on stdin only",
      _hashed == "$6$salt$hash" and _run.call_args[0][0] == ["openssl", "passwd", "-6", "-stdin"]
      and _run.call_args[1]["input"] == "s3cret\n" and "s3cret" not in " ".join(_run.call_args[0][0]))
with mock.patch.object(harvester.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "boom")), \
        mock.patch.object(harvester, "die", side_effect=SystemExit("die")):
    try:
        harvester.password_hash(_pw, "hv", "$6$lab")
        check("password_hash: a hash that cannot be made dies", False)
    except SystemExit:
        pass
net = harvester.static_network(KVM, "h1.lab", "52:54:00:00:00:01")
check("static_network: the node's address, a dotted mask from the prefix, gateway and DNS, the NIC by MAC",
      net == {"mac": "52:54:00:00:00:01", "ip": "192.168.88.141", "netmask": "255.255.255.0",
              "gateway": "192.168.88.1", "dns": ["192.168.88.73"]})
kvm = harvester.node_config(KVM, "hv", "h1.lab", "192.168.88.140", ["k"], "$6$h", network=net, iso_url="http://a/i.iso")
mgmt = kvm["install"]["management_interface"]
check("node_config on a hypervisor: a static address on the NIC with that MAC, in the netboot install's spellings",
      mgmt["interfaces"] == [{"hwAddr": "52:54:00:00:00:01"}] and mgmt["method"] == "static"
      and mgmt["ip"] == "192.168.88.141" and mgmt["subnetmask"] == "255.255.255.0" and mgmt["gateway"] == "192.168.88.1")
check("node_config on a hypervisor: the virtio disk, the ISO URL, DNS servers and the SUSE NTP pool",
      kvm["install"]["device"] == "/dev/vda" and kvm["install"]["iso_url"] == "http://a/i.iso"
      and kvm["os"]["dns_nameservers"] == ["192.168.88.73"] and kvm["os"]["ntp_servers"] == list(harvester.LIBVIRT_NTP))
check("node_config on a cloud is unchanged: eth0 by DHCP, the AMI's device",
      create["install"]["management_interface"]["interfaces"] == [{"name": "eth0"}]
      and create["install"]["device"] == harvester.DEFAULT_DEVICE and "iso_url" not in create["install"])

check("release_files: the community release by default, with its published checksum",
      harvester.release_files("v1.9.1", ("amd64.iso",)) == (
          [("harvester-v1.9.1-amd64.iso", harvester.asset_url("v1.9.1", "amd64.iso"))], harvester.checksum_url("v1.9.1")))
scc = Path(tempfile.mkdtemp())
(scc / "suse-virtualization-v1.9.1-amd64.sha512").write_text("x" * 128 + "  suse-virtualization-v1.9.1-amd64.iso\n")
files, digest = harvester.release_files("v1.9.1", ("amd64.iso", "vmlinuz-amd64"), str(scc))
check("release_files: a directory of SCC files, found by SUSE Virtualization's own names, as file:// URLs",
      files == [("suse-virtualization-v1.9.1-amd64.iso", (scc / "suse-virtualization-v1.9.1-amd64.iso").as_uri()),
                ("suse-virtualization-v1.9.1-vmlinuz-amd64",
                 (scc / "suse-virtualization-v1.9.1-vmlinuz-amd64").as_uri())]
      and digest == (scc / "suse-virtualization-v1.9.1-amd64.sha512").as_uri())
with mock.patch.object(harvester, "die", side_effect=SystemExit("none")):
    try:
        harvester.release_files("v1.9.1", ("amd64.iso",), tempfile.mkdtemp())
        check("release_files: a source with no checksum file dies", False)
    except SystemExit:
        pass
check("pxe_kernel_args: the live root image and the node configuration",
      "root=live:http://a/r.squashfs" in harvester.pxe_kernel_args("http://a/r.squashfs", "http://a/c.yaml")
      and "harvester.install.config_url=http://a/c.yaml" in harvester.pxe_kernel_args("http://a/r", "http://a/c.yaml"))

# prepare_libvirt_node: PXE publishes the files, writes the node's configuration and iPXE script, configures PXE
web = Path(tempfile.mkdtemp())
published, configured = [], []
svc = mock.Mock()
svc.configure.side_effect = lambda d, c: configured.append(d)
with mock.patch.object(harvester.netinstall, "publish_assets", side_effect=lambda f, w, d: published.append((f, w, d))), \
        mock.patch.object(harvester.netinstall, "interface_towards", return_value="eth1"), \
        mock.patch("services.get", return_value=svc):
    args = harvester.prepare_libvirt_node(KVM, {"mysource": "192.168.88.73"}, {"LAB_SETUP_PATH": str(web)},
                                          "h1.lab", "52:54:00:00:00:01", ["k"], "$6$h", "kvm1")
check("prepare_libvirt_node pxe: netboot, with the release files published under harvester/<version>",
      args == {"config_method": "netboot"} and KVM["kclusters"]["hv"]["clu_rel"]
      and published[0][1] == web / "harvester" / KVM["kclusters"]["hv"]["clu_rel"])
check("prepare_libvirt_node pxe: the community ISO is not published, only the kernel, initrd and root image",
      [name for name, _ in published[0][0]] == ["harvester-v1.9.1-vmlinuz-amd64", "harvester-v1.9.1-initrd-amd64",
                                                "harvester-v1.9.1-rootfs-amd64.squashfs"])
ipxe = (web / "harvester" / "hv" / "ipxe-h1.lab").read_text()
check("prepare_libvirt_node pxe: the iPXE script boots the kernel with the node's configuration URL",
      ipxe.startswith("#!ipxe\ndhcp\nkernel http://192.168.88.73/lab_creation/harvester/")
      and "harvester.install.config_url=http://192.168.88.73/lab_creation/harvester/hv/config-h1.lab.yaml" in ipxe)
check("prepare_libvirt_node pxe: the PXE service answers this node, in proxy mode on the lab's network",
      configured[0]["nodes"] == {"h1.lab": {"mymac": "52:54:00:00:00:01",
                                            "pxe_ipxe_url": "http://192.168.88.73/lab_creation/harvester/hv/ipxe-h1.lab"}}
      and configured[0]["pxe"] == {"pxe_mode": "ipxe-uefi", "pxe_bridge": "eth1", "pxe_dhcp_mode": "proxy",
                                   "pxe_dhcp_proxy_subnet": "192.168.88.0"})
written = json.loads((web / "harvester" / "hv" / "config-h1.lab.yaml").read_text())
check("prepare_libvirt_node pxe: the configuration creates the cluster on the VIP, its ISO from the release's URL",
      written["install"]["mode"] == "create" and written["install"]["vip"] == "192.168.88.140"
      and written["install"]["iso_url"] == harvester.asset_url("v1.9.1", "amd64.iso"))
check("iso_location: an http(s) ISO is downloaded by the node, a file:// one is served by this automation node",
      harvester.iso_location("https://a/h.iso") == "https://a/h.iso"
      and harvester.iso_location("http://a/h.iso") == "http://a/h.iso"
      and harvester.iso_location("file:///s/h.iso") == "")
_local = json.loads(json.dumps(KVM))
_local["kclusters"]["hv"]["harvester_image_source"] = str(scc)
published.clear()
with mock.patch.object(harvester.netinstall, "publish_assets",
                       side_effect=lambda f, w, d: published.append((f, w, d))), \
        mock.patch.object(harvester.netinstall, "interface_towards", return_value="eth1"), \
        mock.patch("services.get", return_value=svc):
    harvester.prepare_libvirt_node(_local, {"mysource": "192.168.88.73"}, {"LAB_SETUP_PATH": str(web)},
                                   "h1.lab", "52:54:00:00:00:01", ["k"], "$6$h", "kvm1")
check("prepare_libvirt_node pxe: an ISO in a directory on this node is published and served from here",
      "suse-virtualization-v1.9.1-amd64.iso" in [name for name, _ in published[0][0]]
      and json.loads((web / "harvester" / "hv" / "config-h1.lab.yaml").read_text())["install"]["iso_url"]
      == "http://192.168.88.73/lab_creation/harvester/v1.9.1/suse-virtualization-v1.9.1-amd64.iso")

KVM["kclusters"]["hv"]["harvester_install_method"] = "iso"
with mock.patch.object(harvester.netinstall, "stage_assets", return_value=["/s/h.iso", "/s/vmlinuz", "/s/initrd"]) as st:
    args = harvester.prepare_libvirt_node(KVM, {"mysource": "192.168.88.73"}, {"LAB_SETUP_PATH": str(web)},
                                          "h2.lab", "52:54:00:00:00:02", ["k"], "", "kvm1")
check("prepare_libvirt_node iso: the files staged on the node's hypervisor, booted through the release kernel",
      st.call_args[0][0] == "kvm1" and args["config_method"] == "kernel_iso" and args["boot_media"] == "/s/h.iso"
      and args["boot_kernel"] == "/s/vmlinuz" and args["boot_initrd"] == "/s/initrd"
      and "harvester.install.config_url=http://192.168.88.73/lab_creation/harvester/hv/config-h2.lab.yaml"
      in args["boot_cmdline"])
check("prepare_libvirt_node iso: the joining node's configuration has no ISO URL",
      "iso_url" not in json.loads((web / "harvester" / "hv" / "config-h2.lab.yaml").read_text())["install"])

dest = Path(tempfile.mkdtemp()) / "sub" / "hv.kubeconfig"
with mock.patch.object(harvester, "ssh_run", return_value=subprocess.CompletedProcess([], 0, remote, "")) as ssh:
    got = harvester.fetch_kubeconfig("10.0.0.5", dest, "https://10.0.0.5:6443", tls_server_name="localhost")
check("fetch_kubeconfig: reads rke2.yaml as rancher with sudo",
      ssh.call_args[0] == ("10.0.0.5", "sudo cat /etc/rancher/rke2/rke2.yaml") and ssh.call_args[1]["user"] == "rancher")
check("fetch_kubeconfig: sets the server and the TLS server name, mode 0600",
      got == dest and "server: https://10.0.0.5:6443\n    tls-server-name: localhost\n" in dest.read_text()
      and oct(dest.stat().st_mode & 0o777) == "0o600")

# ── wait_nodes_ready ───────────────────────────────────────────────────────────────────────────────────────────────
outputs = ["h1 NotReady control-plane\n", "h1 Ready control-plane\nh2 NotReady <none>\n",
           "h1 Ready control-plane\nh2 Ready <none>\n"]
with mock.patch.object(harvester.subprocess, "run",
                       side_effect=lambda *a, **k: subprocess.CompletedProcess(a, 0, outputs.pop(0), "")) as run, \
        mock.patch.object(harvester.time, "sleep"):
    harvester.wait_nodes_ready(Path("/k"), 2)
check("wait_nodes_ready: polls kubectl until every node is Ready",
      run.call_count == 3 and run.call_args[0][0] == ["kubectl", "--kubeconfig", "/k", "get", "nodes", "--no-headers"])

# ── apply_settings ─────────────────────────────────────────────────────────────────────────────────────────────────
with mock.patch.object(harvester.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
    harvester.apply_settings(Path("/k"), {"ntp-servers": "pool.ntp.org", "auto-disk-provision-paths": ""})
check("apply_settings: one Setting per entry, applied through the kubeconfig", run.call_count == 2
      and run.call_args_list[0][0][0] == ["kubectl", "--kubeconfig", "/k", "apply", "-f", "-"]
      and "kind: Setting\nmetadata:\n  name: ntp-servers\n" in run.call_args_list[0][1]["input"])
with mock.patch.object(harvester.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)), \
        mock.patch.object(harvester, "die", side_effect=SystemExit("apply")) as died:
    try:
        harvester.apply_settings(Path("/k"), {"x": "1"})
    except SystemExit:
        pass
check("apply_settings: dies when kubectl apply fails", died.called)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all harvester kcluster checks passed")
