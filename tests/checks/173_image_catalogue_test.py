#!/usr/bin/env python3
# Unit tests for libs/image_catalogue.py and what reads it: cloud_images' product list and AWS table,
# lab_creation's checksum and file-name helpers, and backends' resolution of a product name for a KVM node.
# Nothing here reaches a network or a hypervisor. Run from 173_image_catalogue.sh, in its own container — see
# tests/run_tests.sh.
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import image_catalogue as ic   # noqa: E402
import image_discovery as disc # noqa: E402
import cloud_images            # noqa: E402
import lab_creation as lc      # noqa: E402
import backends                # noqa: E402
from backend_patch import patch_backends  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# ── the shipped catalogue ──────────────────────────────────────────────────────────────────────────────────────────
shipped = json.loads((_REPO / "templates" / "images.json").read_text())
check("shipped: carries the schema version the library declares", shipped["schema_version"] == ic.SCHEMA_VERSION)
for name, entry in shipped["products"].items():
    check("shipped: '{}' has a label and a kvm block".format(name), bool(entry.get("label")) and "kvm" in entry)
    kvm = entry["kvm"]
    check("shipped: '{}' names an x86_64 file".format(name), bool(kvm["file"].get("x86_64")))
    check("shipped: '{}' is downloaded with a checksum, or says where it comes from".format(name),
          bool((kvm.get("url") or kvm.get("index")) and kvm.get("checksum")) or bool(kvm.get("obtain")))
    check("shipped: '{}' has an index only for a file pattern, over https".format(name),
          "index" not in kvm or all("*" in f for f in kvm["file"].values())
          and all(u.startswith("https://") for u in ([kvm["index"]] if isinstance(kvm["index"], str)
                                                     else kvm["index"].values())))
for name in ("sles15.7", "sles16", "slmicro6.1", "leap16", "rhel9", "rhel10", "centos7", "alma10", "rocky10",
             "ubuntu24.04", "debian13", "amazonlinux2023", "alinux3"):
    check("shipped: lists '{}'".format(name), name in shipped["products"])

# ── a product's image on a KVM hypervisor ──────────────────────────────────────────────────────────────────────────
deb = ic.kvm_image("debian13")
check("kvm_image: a downloadable product has its file, URL and checksum URL",
      deb.file == "debian-13-genericcloud-amd64.qcow2" and not deb.is_pattern
      and deb.url == "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2"
      and deb.checksum_url == "https://cloud.debian.org/images/cloud/trixie/latest/SHA512SUMS")
check("kvm_image: the architecture picks the file", ic.kvm_image("debian13", "arm64").file.endswith("arm64.qcow2"))
check("kvm_image: a URL per architecture", "/aarch64/" in ic.kvm_image("alma10", "arm64").url)
check("kvm_image: {file} in the checksum stands for the file name",
      ic.kvm_image("leap16").checksum_url.endswith("/Leap-16.0-Minimal-VM.x86_64-Cloud.qcow2.sha256"))
rhel = ic.kvm_image("rhel9")
check("kvm_image: a subscription product is a pattern with no download",
      rhel.is_pattern and rhel.url == "" and rhel.checksum_url == "" and "redhat" in rhel.obtain)
check("kvm_image: the cloud licensing suffix is ignored, in any case",
      ic.kvm_image("SLES16-byos").product == "sles16" and ic.kvm_image("slmicro6.1-payg").product == "slmicro6.1")
check("kvm_image: None for a file name, an image ID and a product without that architecture",
      ic.kvm_image("my.qcow2") is None and ic.kvm_image("ami-0123") is None and ic.kvm_image("centos7", "arm64") is None)

# ── the operator's file ────────────────────────────────────────────────────────────────────────────────────────────
with tempfile.TemporaryDirectory() as tmp:
    own = Path(tmp) / "images.yaml"
    own.write_text("schema_version: '1.0'\nproducts:\n"
                   "  RHEL9:\n    kvm:\n      file: {x86_64: site-rhel9.qcow2}\n"
                   "      url: https://mirror.example/rhel/\n      checksum: SHA256SUMS\n"
                   "  mylinux:\n    label: My Linux\n    kvm:\n      file: {x86_64: 'mylinux-*.qcow2'}\n")
    with mock.patch.dict(os.environ, {ic.OPERATOR_PATH_ENV: str(own)}):
        site = ic.kvm_image("rhel9")
        check("operator: a target it names replaces the shipped one",
              site.file == "site-rhel9.qcow2" and site.url == "https://mirror.example/rhel/site-rhel9.qcow2")
        check("operator: the targets and label it does not name are kept",
              "owner" in ic.target_products("aws")["rhel9"] and "Red Hat" in ic.product_names()["rhel9"])
        check("operator: a new product is added", ic.kvm_image("mylinux").is_pattern
              and ic.product_names()["mylinux"] == "My Linux")
    for text, expected in (("products: [1]\n", "no 'products' mapping"), ("products: {a: [\n", "not valid YAML")):
        own.write_text(text)
        ic._cache.clear()
        with mock.patch.dict(os.environ, {ic.OPERATOR_PATH_ENV: str(own)}):
            try:
                ic.products()
                check("operator: a broken file is refused ({})".format(expected), False)
            except RuntimeError as e:
                check("operator: a broken file is refused, naming it ({})".format(expected),
                      expected in str(e) and str(own) in str(e))
ic._cache.clear()
check("operator: without the file the shipped catalogue stands", ic.kvm_image("rhel9").is_pattern)

# ── what reads the catalogue ───────────────────────────────────────────────────────────────────────────────────────
names = cloud_images.product_names()
check("product_names: catalogue products and the SUSE licensing variants",
      all(n in names for n in ("alinux3", "leap16", "debian13", "sles16-payg", "slmicro6.1-byos")))
check("AWS table: every product with an aws block, with its label",
      set(cloud_images.AWS_PRODUCTS) == {n for n, e in shipped["products"].items() if "aws" in e}
      and cloud_images.AWS_PRODUCTS["rhel9"]["label"] == shipped["products"]["rhel9"]["label"])
check("kvm_image_file: a product's file, a product's pattern, and a file name as it is",
      lc.kvm_image_file("debian13") == ("debian-13-genericcloud-amd64.qcow2", False)
      and lc.kvm_image_file("rhel9") == ("rhel-9.*-x86_64-kvm.qcow2", True)
      and lc.kvm_image_file("mine.qcow2") == ("mine.qcow2", False))
check("checksum_algo: from the checksum file's name",
      lc.checksum_algo("https://x/SHA512SUMS") == "sha512" and lc.checksum_algo("https://x/CHECKSUM") == "sha256"
      and lc.checksum_algo("https://x/a.qcow2.sha256?x=sha512") == "sha256")
for needle in ('$2=="("n")" && $3=="="', "not enough space in"):
    check("fetch script: handles {}".format(needle), needle in lc._FETCH_IMAGE_SCRIPT)

# ── a product whose file is found on its publisher's index page ──────────────────────────────────────────────────
AMAZON_PAGE = """<html><body><table>
<tr><td><a href="../">../</a></td></tr>
<tr><td><a href="SHA256SUMS">SHA256SUMS</a></td></tr>
<tr><td><a href="SHA256SUMS.RSASSA_PKCS1_V1_5_SHA_256">signature</a></td></tr>
<tr><td><a href="al2023-kvm-2023.9.1-kernel-6.1-x86_64.xfs.gpt.qcow2">old</a></td></tr>
<tr><td><a href="al2023-kvm-2023.12.2-kernel-6.1-x86_64.xfs.gpt.qcow2">new</a></td></tr>
<tr><td><a href="http://plain.example/al2023-kvm-2099.1.1-kernel-6.1-x86_64.xfs.gpt.qcow2">not https</a></td></tr>
<tr><td><a href="al2023-kvm-2099;rm -rf-x86_64.xfs.gpt.qcow2">not a plain name</a></td></tr>
</table></body></html>"""
ALIBABA_PAGE = """<a target="_blank" href="https://files.example/aliyun_3_x64_20G_nocloud_alibase_20261119.vhd">vhd</a>
<a target="_blank" href="https://files.example/aliyun_3_x64_20G_nocloud_alibase_20261119.qcow2">qcow2</a>
<a target="_blank" href="https://files.example/aliyun_3_arm64_20G_nocloud_alibase_20261119.qcow2">arm</a>
<a href="https://files.example/ALINUX3-SHA256SUM-20261119">SHA256SUM</a>"""
read_pages = []


def _page(final_url, text):
    def read(url):
        read_pages.append(url)
        return final_url, text
    return read


def _error_of(call):
    try:
        call()
    except RuntimeError as e:
        return str(e)
    return ""


amazon = ic.kvm_image("amazonlinux2023")
check("kvm_image: an indexed product is a pattern with its index page and checksum name, and no URL yet",
      amazon.is_pattern and amazon.url == "" and amazon.checksum_url == "" and amazon.index_checksum == "SHA256SUMS"
      and amazon.index == "https://cdn.amazonlinux.com/al2023/os-images/latest/kvm/"
      and ic.kvm_image("amazonlinux2023", "arm64").index.endswith("/latest/kvm-arm64/"))
check("kvm_image: a product without an index has none",
      rhel.index == "" and deb.index == "" and deb.index_checksum == "")
ic.forget()
with mock.patch.object(ic, "read_page", _page("https://cdn.example/os-images/2023.12.2/kvm/", AMAZON_PAGE)):
    newest = ic.published(amazon)
    ic.published(amazon)
check("published: the newest matching link, relative to where the index redirected, with the checksum file's link",
      newest.file == "al2023-kvm-2023.12.2-kernel-6.1-x86_64.xfs.gpt.qcow2" and not newest.is_pattern
      and newest.url == "https://cdn.example/os-images/2023.12.2/kvm/" + newest.file
      and newest.checksum_url == "https://cdn.example/os-images/2023.12.2/kvm/SHA256SUMS")
check("published: a link that is not https or not a plain file name is never taken", "2099" not in newest.file)
check("published: one request per index and process", read_pages == [amazon.index])
ic.forget()
with mock.patch.object(ic, "read_page", _page("https://mirror.example/alinux/3/image/", ALIBABA_PAGE)):
    ali = ic.published(ic.kvm_image("alinux3"))
    ali_arm = ic.published(ic.kvm_image("alinux3", "arm64"))
check("published: links to another host and a checksum file found by pattern",
      ali.url == "https://files.example/aliyun_3_x64_20G_nocloud_alibase_20261119.qcow2"
      and ali.checksum_url == "https://files.example/ALINUX3-SHA256SUM-20261119"
      and ali_arm.file == "aliyun_3_arm64_20G_nocloud_alibase_20261119.qcow2")
check("published: its result passes the checks every image download goes through",
      lc.image_source_issues("x", ali.file, ali.url, "", ali.checksum_url) == []
      and lc.image_source_issues("x", newest.file, newest.url, "", newest.checksum_url) == [])
for label, page, word in (("no image", "<a href='SHA256SUMS'>s</a>", "no image named like"),
                          ("no checksum file", "<a href='al2023-kvm-1-x86_64.xfs.gpt.qcow2'>i</a>",
                           "no checksum file named like SHA256SUMS")):
    ic.forget()
    with mock.patch.object(ic, "read_page", _page("https://cdn.example/kvm/", page)):
        message = _error_of(lambda: ic.published(amazon))
    check("published: a page with {} is an error naming what is missing".format(label), word in message)
ic.forget()
check("read_page: refuses an index that is not https",
      "https://" in _error_of(lambda: ic.read_page("http://cdn.example/kvm/")))


def _unreachable(url):
    raise RuntimeError("could not read the image index {}: timed out".format(url))


indexed_lab = {"common": {"SOURCE_IMAGE": "amazonlinux2023"}, "nodes": {"a": {}, "b": {"VM_ARCH": "arm64"}}}
warnings = []
with mock.patch.object(ic, "read_page", _page("https://cdn.example/os-images/2023.12.2/kvm/", AMAZON_PAGE)), \
        mock.patch.object(backends, "warn", warnings.append):
    backends.apply_image_catalogue(indexed_lab, {})
check("apply_image_catalogue: an indexed product becomes the published file's URL and checksum URL",
      indexed_lab["nodes"]["a"]["SOURCE_IMAGE"] == newest.url
      and indexed_lab["nodes"]["a"]["SOURCE_SHA256"] == newest.checksum_url)
check("apply_image_catalogue: an architecture the index lists no image for keeps the product name, with a warning",
      "SOURCE_IMAGE" not in indexed_lab["nodes"]["b"] and len(warnings) == 1
      and "nodes.b" in warnings[0] and "already on the hypervisor" in warnings[0])
ic.forget()
offline_lab = {"common": {"SOURCE_IMAGE": "alinux3"}, "nodes": {"a": {}}}
warnings = []
with mock.patch.object(ic, "read_page", _unreachable), mock.patch.object(backends, "warn", warnings.append):
    backends.apply_image_catalogue(offline_lab, {})
check("apply_image_catalogue: an index that cannot be read leaves the product to the file on the hypervisor",
      "SOURCE_IMAGE" not in offline_lab["nodes"]["a"] and "SOURCE_SHA256" not in offline_lab["nodes"]["a"]
      and len(warnings) == 1 and "timed out" in warnings[0])
ic.forget()

# ── a publisher that keeps each release in a directory of its own, and the Harvester target ──────────────────────
DEBIAN_INDEX = """<a href="../">Parent</a> <a href="20260902-2100/">a</a> <a href="20261209-2687/">b</a>
<a href="daily/">daily</a> <a href="latest/">latest</a> <a href="https://elsewhere.example/20991231-9999/">x</a>"""
DEBIAN_RELEASE = """<a href="SHA512SUMS">sums</a>
<a href="debian-13-genericcloud-amd64-20261209-2687.qcow2">amd64</a>
<a href="debian-13-genericcloud-arm64-20261209-2687.qcow2">arm64</a>"""
UBUNTU_INDEX = '<a href="release/">r</a> <a href="release-20260926/">a</a> <a href="release-20261017/">b</a>'
UBUNTU_RELEASE = '<a href="SHA256SUMS">s</a> <a href="ubuntu-24.04-server-cloudimg-amd64.img">i</a>'
LEAP_PAGE = """<a href="./Leap-16.0-Minimal-VM.x86_64-Cloud.qcow2">latest</a>
<a href="./Leap-16.0-Minimal-VM.x86_64-Cloud-Build18.109.qcow2">build</a>
<a href="./Leap-16.0-Minimal-VM.x86_64-Cloud-Build18.109.qcow2.sha256">sum</a>
<a href="./Leap-16.0-Minimal-VM.x86_64-Cloud-Build9.20.qcow2">old</a>"""


def _pages(pages):
    def read(url):
        if url not in pages:
            raise RuntimeError("could not read the image index {}: not found".format(url))
        return url, pages[url]
    return read


for name, entry in shipped["products"].items():
    block = entry.get("harvester") or {}
    check("shipped: '{}' names no changing address for Harvester".format(name),
          "latest" not in json.dumps([block.get("file"), block.get("url")]))
    check("shipped: '{}' is configured with cloud-init on Harvester".format(name),
          not block or block["deploy"]["config_method"] == {"default": "cloud-init", "supported": ["cloud-init"]})
check("shipped: Harvester downloads every product that needs no account",
      all("harvester" in shipped["products"][n] for n in (
          "leap", "leap16", "ubuntu24.04", "debian13", "alma10", "rocky10", "centos7", "amazonlinux2023", "alinux3"))
      and not any("harvester" in shipped["products"][n] for n in ("sles16", "slmicro6.1", "rhel9", "rhel10")))
check("target_image: None for a product without that target, kvm_image is the kvm target",
      ic.target_image("rhel9", "harvester") is None and ic.kvm_image("debian13") == ic.target_image("debian13", "kvm"))
fixed = ic.target_image("centos7", "harvester")
check("target_image: a fixed file is its own release", fixed.release == "CentOS-7-x86_64-GenericCloud-2211.qcow2"
      and fixed.url == "https://cloud.centos.org/centos/7/images/CentOS-7-x86_64-GenericCloud-2211.qcow2"
      and fixed.index == "")
debian_hv = ic.target_image("debian13", "harvester")
check("target_image: a release directory pattern comes with the index",
      debian_hv.directory == "[0-9]*-[0-9]*" and debian_hv.release == "" and deb.directory == "")
ic.forget()
with mock.patch.object(ic, "read_page", _pages({
        "https://cloud.debian.org/images/cloud/trixie/": DEBIAN_INDEX,
        "https://cloud.debian.org/images/cloud/trixie/20261209-2687/": DEBIAN_RELEASE})):
    debian_now = ic.published(debian_hv)
check("published: the file of the newest release directory below the index, at that release's own address",
      debian_now.url == "https://cloud.debian.org/images/cloud/trixie/20261209-2687/"
                        "debian-13-genericcloud-amd64-20261209-2687.qcow2"
      and debian_now.release == "debian-13-genericcloud-amd64-20261209-2687.qcow2" and debian_now.checksum_url == "")
ic.forget()
with mock.patch.object(ic, "read_page", _pages({
        "https://cloud-images.ubuntu.com/releases/24.04/": UBUNTU_INDEX,
        "https://cloud-images.ubuntu.com/releases/24.04/release-20261017/": UBUNTU_RELEASE})):
    ubuntu_now = ic.published(ic.target_image("ubuntu24.04", "harvester"))
check("published: a file named the same in every release gets the release directory in its release name",
      ubuntu_now.url.endswith("/24.04/release-20261017/ubuntu-24.04-server-cloudimg-amd64.img")
      and ubuntu_now.release == "ubuntu-24.04-server-cloudimg-amd64-release-20261017.img")
ic.forget()
leap_page = _pages({"https://download.opensuse.org/distribution/leap/16.0/appliances/": LEAP_PAGE})
with mock.patch.object(ic, "read_page", leap_page):
    leap_now = ic.published(ic.target_image("leap16", "harvester"))
    leap_sum = ic.published(ic.target_image("leap16", "harvester")._replace(index_checksum="{file}.sha256"))
check("published: the build's own file beside the unversioned one, by number and not by spelling",
      leap_now.file == "Leap-16.0-Minimal-VM.x86_64-Cloud-Build18.109.qcow2")
check("published: {file} in the checksum name stands for the file found",
      leap_sum.checksum_url.endswith("/appliances/Leap-16.0-Minimal-VM.x86_64-Cloud-Build18.109.qcow2.sha256"))
ic.forget()
with mock.patch.object(ic, "read_page", _pages({"https://cloud.debian.org/images/cloud/trixie/": "<a href='x/'>x</a>"})):
    check("published: an index without a release directory is an error naming the pattern",
          "no directory named like [0-9]*-[0-9]*" in _error_of(lambda: ic.published(debian_hv)))
ic.forget()

# ── a lab's nodes get what the catalogue knows ─────────────────────────────────────────────────────────────────────
check("deploy: a default with its supported values, a plain default, and nothing for an unknown product or target",
      ic.deploy("centos7", "kvm") == {"config_method": ("virt_customize", ("virt_customize",)),
                                      "VM_BOOT": ("bios", ("bios", "firmware=bios")), "VM_MACHINE": ("pc", ())}
      and ic.deploy("SLMicro6.1-byos", "kvm")["config_method"] == ("", ("", "virt_customize"))
      and ic.deploy("debian13", "aws") == {} and ic.deploy("mine.qcow2", "kvm") == {})
for name, entry in shipped["products"].items():
    check("shipped: '{}' says how it is configured on KVM".format(name), "config_method" in entry["kvm"].get("deploy", {}))

LAB = {"common": {"SOURCE_IMAGE": "debian13"},
       "nodes": {"deb": {}, "rhel": {"SOURCE_IMAGE": "rhel9"}, "file": {"SOURCE_IMAGE": "mine.qcow2"},
                 "micro": {"SOURCE_IMAGE": "slmicro6.1"}, "old": {"SOURCE_IMAGE": "centos7", "VM_BOOT": "firmware=bios"},
                 "cloud": {"backend": "aws"}, "there": {"existing": "true", "myip": "192.0.2.9"}}}
backends.apply_image_catalogue(LAB, {})
check("apply_image_catalogue: a downloadable product becomes its URL and checksum URL, with its deployment defaults",
      LAB["nodes"]["deb"] == {"SOURCE_IMAGE": deb.url, "SOURCE_SHA256": deb.checksum_url,
                              "config_method": "cloud-init", "network_renderer": "networkd"})
check("apply_image_catalogue: a pattern product keeps its name and gets its defaults",
      LAB["nodes"]["rhel"] == {"SOURCE_IMAGE": "rhel9", "config_method": "cloud-init"}
      and LAB["nodes"]["micro"] == {"SOURCE_IMAGE": "slmicro6.1", "config_method": ""})
check("apply_image_catalogue: a value the node sets is kept, the rest is filled in",
      LAB["nodes"]["old"]["VM_BOOT"] == "firmware=bios" and LAB["nodes"]["old"]["VM_MACHINE"] == "pc"
      and LAB["nodes"]["old"]["config_method"] == "virt_customize")
check("apply_image_catalogue: common, a file name and an existing node are left alone",
      LAB["common"] == {"SOURCE_IMAGE": "debian13"} and LAB["nodes"]["file"] == {"SOURCE_IMAGE": "mine.qcow2"}
      and LAB["nodes"]["there"] == {"existing": "true", "myip": "192.0.2.9"})
check("apply_image_catalogue: a cloud node keeps its product name and is configured with cloud-init",
      LAB["nodes"]["cloud"] == {"backend": "aws", "config_method": "cloud-init"})
check("apply_image_catalogue: the node then downloads like any image URL",
      [r for r in lc.image_download_requests(LAB) if r[0] == "deb"]
      == [("deb", deb.file, deb.url, "", deb.checksum_url)])
cloud_lab = {"common": {"SOURCE_IMAGE": "slmicro6.1"}, "nodes": {"n": {}}}
backends.apply_image_catalogue(cloud_lab, {"BACKEND": "aws"})
check("apply_image_catalogue: the same lab on a cloud is configured with cloud-init, not the KVM default",
      cloud_lab["nodes"]["n"] == {"config_method": "cloud-init"})
set_in_common = {"common": {"SOURCE_IMAGE": "debian13", "config_method": "virt_customize"}, "nodes": {"n": {}}}
backends.apply_image_catalogue(set_in_common, {})
check("apply_image_catalogue: a supported value set in common is kept",
      "config_method" not in set_in_common["nodes"]["n"])
bad = {"common": {"SOURCE_IMAGE": "centos7", "VM_BOOT": "uefi"}, "nodes": {"a": {}, "b": {"config_method": "cloud-init"}}}
with patch_backends("die", side_effect=SystemExit("refused")) as died:
    try:
        backends.apply_image_catalogue(bad, {})
        check("apply_image_catalogue: an unsupported value is refused", False)
    except SystemExit:
        message = died.call_args[0][0]
        check("apply_image_catalogue: every unsupported value is named with what is supported",
              "nodes.a: VM_BOOT 'uefi'" in message and "nodes.b: config_method 'cloud-init'" in message
              and "'bios'" in message and "on kvm" in message)

# ── the libvirt backend finds a product's file ─────────────────────────────────────────────────────────────────────
hv = backends.LibvirtBackend.__new__(backends.LibvirtBackend)
hv.remote_host, hv.iso_loc = "kvm1", "/images"
with mock.patch.object(backends._lc, "fetch_source_image", return_value="cached") as fetch:
    check("_product_image_file: a downloadable product is fetched and verified first",
          hv._product_image_file("debian13") == deb.file
          and fetch.call_args[0] == ("kvm1", "/images", deb.file, deb.url, "", deb.checksum_url))
with patch_backends("ssh_run", return_value=mock.Mock(stdout="rhel-9.6-x86_64-kvm.qcow2\n")) as ssh:
    check("_product_image_file: a pattern product is the newest matching file",
          hv._product_image_file("rhel9") == "rhel-9.6-x86_64-kvm.qcow2"
          and "ls -t rhel-9.*-x86_64-kvm.qcow2" in ssh.call_args[0][1])
with patch_backends("ssh_run", return_value=mock.Mock(stdout="")), \
        patch_backends("die", side_effect=SystemExit("none")) as died:
    try:
        hv._product_image_file("rhel9")
        check("_product_image_file: dies when the hypervisor has no such file", False)
    except SystemExit:
        check("_product_image_file: the message names the pattern and where the file comes from",
              "rhel-9.*-x86_64-kvm.qcow2" in died.call_args[0][0] and "redhat" in died.call_args[0][0])

# ── room on the KVM hosts for a lab ────────────────────────────────────────────────────────────────────────────────
GIB = 1024 ** 3
out = "disk a.qcow2 {}\nimage deb.qcow2 {}\nimage unknown.qcow2 0\nfree {} {} 1\n".format(3 * GIB, 2 * GIB, 50 * GIB, 50 * GIB)
with mock.patch.object(lc, "ssh_run", return_value=mock.Mock(stdout=out, returncode=0)) as ssh:
    space = lc.kvm_host_space("kvm1", "/images/sources", "/images", ["a", "b"], [("deb.qcow2", "https://x/deb.qcow2 https://y/")])
script = ssh.call_args[1]["input_text"]
check("kvm_host_space: free space, existing disks by VM name and images still to download",
      space == {"vm_free": 50 * GIB, "iso_free": 50 * GIB, "shared": True, "disks": {"a": 3 * GIB},
                "images": {"deb.qcow2": 2 * GIB, "unknown.qcow2": 0}})
check("kvm_host_space: asks about each VM's qcow2 and raw disk and each image's first URL",
      "/images/a.qcow2 /images/a.raw /images/b.qcow2 /images/b.raw" in script and "deb.qcow2 https://x/deb.qcow2\n" in script)
with mock.patch.object(lc, "ssh_run", return_value=mock.Mock(stdout="", returncode=255)):
    try:
        lc.kvm_host_space("kvm1", "/i", "/v", [], [])
        check("kvm_host_space: a host that does not answer raises", False)
    except RuntimeError as e:
        check("kvm_host_space: the error names the host", "kvm1" in str(e))


def _space(vm_free, disks=None, images=None, shared=True, iso_free=0):
    return {"vm_free": vm_free * GIB, "iso_free": iso_free * GIB, "shared": shared,
            "disks": {k: v * GIB for k, v in (disks or {}).items()},
            "images": {k: v * GIB for k, v in (images or {}).items()}}


check("kvm_space_shortfall: fits", lc.kvm_space_shortfall({"h": _space(100, images={"i": 2})}, {"a": 40, "b": 40}) == "")
short = lc.kvm_space_shortfall({"h": _space(80, images={"i": 2})}, {"a": 40, "b": 40})
check("kvm_space_shortfall: images plus VM disks over the free space is refused with the figures",
      "80 GiB for 2 VM disk(s)" in short and "2.0 GiB of base images" in short and "80.0 GiB are available" in short)
check("kvm_space_shortfall: space held by the lab's own VMs counts, since they are recreated",
      lc.kvm_space_shortfall({"h": _space(60, disks={"a": 25})}, {"a": 40, "b": 40}) == "")
check("kvm_space_shortfall: with keep, a VM that has a disk is on neither side",
      lc.kvm_space_shortfall({"h": _space(45, disks={"a": 25})}, {"a": 40, "b": 40}, keep=True) == ""
      and lc.kvm_space_shortfall({"h": _space(35, disks={"a": 25})}, {"a": 40, "b": 40}, keep=True) != "")
check("kvm_space_shortfall: several hosts are added up",
      lc.kvm_space_shortfall({"h1": _space(50), "h2": _space(50)}, {"a": 40, "b": 40}) == "")
check("kvm_space_shortfall: an image directory on its own filesystem is checked on its own",
      "base images on h" in lc.kvm_space_shortfall({"h": _space(500, images={"i": 5}, shared=False, iso_free=1)}, {"a": 4})
      and lc.kvm_space_shortfall({"h": _space(4, images={"i": 5}, shared=False, iso_free=9)}, {"a": 4}) == "")

# ── a product's image on a cloud ───────────────────────────────────────────────────────────────────────────────────
check("cloud_image: per architecture, and '' when the catalogue has none",
      ic.cloud_image("debian13", "gcp") == "projects/debian-cloud/global/images/family/debian-13"
      and ic.cloud_image("Debian13", "gcp", "arm64").endswith("/debian-13-arm64")
      and ic.cloud_image("debian13", "hetzner") == "" and ic.cloud_image("mine.qcow2", "gcp") == "")
for name, entry in shipped["products"].items():
    check("shipped: '{}' says how a provider's image is recognised".format(name),
          bool(entry.get("match")) and all(isinstance(g, list) and g for g in entry["match"]))

PROVIDER = [
    {"id": "ubuntu-24.04", "name": "ubuntu-24.04 Ubuntu 24.04", "arch": "x86_64"},
    {"id": "ubuntu-24.04", "name": "ubuntu-24.04 Ubuntu 24.04", "arch": "arm64"},
    {"id": "ubuntu-22.04", "name": "ubuntu-22.04 Ubuntu 22.04", "arch": "x86_64"},
    {"id": "debian-13", "name": "debian-13 Debian 13", "arch": "x86_64"},
    {"id": "rhel-9-gpu", "name": "RHEL 9 with GPU drivers", "arch": ""},
    {"id": "rhel-9", "name": "Red Hat Enterprise Linux 9", "arch": ""},
    {"id": "rhel-9.6", "name": "rhel 9.6", "arch": ""},
    {"id": "rocky-10", "name": "Rocky Linux 10", "arch": ""},
    {"id": "rocky-10-0", "name": "Rocky Linux 100", "arch": ""},
]
check("candidates: every match group must be in the name, for the architecture asked",
      [i["id"] for i in disc.candidates("ubuntu24.04", PROVIDER)] == ["ubuntu-24.04"]
      and [i["arch"] for i in disc.candidates("ubuntu24.04", PROVIDER, "arm64")] == ["arm64"])
check("candidates: whole words only, the plain image before its variants",
      [i["id"] for i in disc.candidates("rhel9", PROVIDER)] == ["rhel-9", "rhel-9-gpu"]
      and [i["id"] for i in disc.candidates("rocky10", PROVIDER)] == ["rocky-10"])
check("candidates: none for a product the provider does not have, or a name that is no product",
      disc.candidates("centos7", PROVIDER) == [] and disc.candidates("mine.qcow2", PROVIDER) == [])
suggested = disc.suggestions("hetzner", PROVIDER)
check("suggestions: every product without that target that has a candidate",
      set(suggested) == {"ubuntu24.04", "debian13", "rhel9", "rocky10"})
check("suggestions: a product the catalogue already has on that target is left out",
      "debian13" not in disc.suggestions("gcp", PROVIDER) and "rhel9" not in disc.suggestions("gcp", PROVIDER))
message = disc.no_image_message("ubuntu24.04", "hetzner", "x86_64", PROVIDER)
check("no_image_message: names the closest images and where to write the right one",
      "ubuntu-24.04 (ubuntu-24.04 Ubuntu 24.04)" in message and "products.ubuntu24.04.hetzner.image.x86_64" in message
      and "discover --write" in message)
check("no_image_message: says so when nothing the provider lists looks like the product",
      "none of the 9 image(s)" in disc.no_image_message("centos7", "hetzner", "x86_64", PROVIDER))

with tempfile.TemporaryDirectory() as tmp:
    own = Path(tmp) / "images.yaml"
    own.write_text("products:\n  debian13:\n    hetzner:\n      image: my-debian\n")
    with mock.patch.dict(os.environ, {ic.OPERATOR_PATH_ENV: str(own)}):
        ic.forget()
        written = disc.record("hetzner", {"ubuntu24.04": "ubuntu-24.04", "debian13": "debian-13"})
        disc.record("hetzner", {"ubuntu24.04": "ubuntu-24.04-arm"}, "arm64")
        check("record: writes the discovered file beside the operator's, never the operator's",
              written == Path(str(own) + ".system_modified.yaml") and "my-debian" in own.read_text()
              and "ubuntu" not in own.read_text())
        check("record: a discovered image is used, per architecture",
              ic.cloud_image("ubuntu24.04", "hetzner") == "ubuntu-24.04"
              and ic.cloud_image("ubuntu24.04", "hetzner", "arm64") == "ubuntu-24.04-arm")
        check("record: the operator's own line wins over a discovered one",
              ic.cloud_image("debian13", "hetzner") == "my-debian")
        check("record: the shipped targets of a discovered product are kept", ic.kvm_image("ubuntu24.04") is not None)
ic.forget()

# ── a cloud backend resolves a product name ────────────────────────────────────────────────────────────────────────
gcp = backends.GCPBackend.__new__(backends.GCPBackend)
check("resolve_image_name: the catalogue's image for that backend",
      gcp.resolve_image_name("debian13") == "projects/debian-cloud/global/images/family/debian-13")
check("resolve_image_name: anything that is not a product name is unchanged",
      gcp.resolve_image_name("my-own-image") == "my-own-image")
hetzner = backends.HetznerBackend.__new__(backends.HetznerBackend)
with mock.patch.object(hetzner, "public_images", return_value=PROVIDER), \
        patch_backends("die", side_effect=SystemExit("no image")) as died:
    try:
        hetzner.resolve_image_name("ubuntu24.04")
        check("resolve_image_name: a product with no image on that backend stops the run", False)
    except SystemExit:
        check("resolve_image_name: the message carries what the provider lists",
              "SOURCE_IMAGE 'ubuntu24.04'" in died.call_args[0][0] and "ubuntu-24.04 (" in died.call_args[0][0])
with mock.patch.object(hetzner, "_api", return_value={"images": [
        {"name": "debian-13", "description": "Debian 13", "architecture": "x86"},
        {"name": "debian-13", "description": "Debian 13", "architecture": "arm"}, {"name": None}]}):
    check("public_images (Hetzner): name as id, architecture in this project's words",
          hetzner.public_images() == [{"id": "debian-13", "arch": "x86_64", "name": "debian-13 Debian 13"},
                                      {"id": "debian-13", "arch": "arm64", "name": "debian-13 Debian 13"}])
with mock.patch.object(gcp, "_gcloud", return_value=[
        {"family": "debian-13", "architecture": "X86_64", "description": "Debian 13",
         "selfLink": "https://www.googleapis.com/compute/v1/projects/debian-cloud/global/images/debian-13-v1"},
        {"family": "debian-13", "architecture": "X86_64",
         "selfLink": "https://www.googleapis.com/compute/v1/projects/debian-cloud/global/images/debian-13-v2"},
        {"name": "no-family", "selfLink": "https://x/projects/p/global/images/no-family"}]):
    check("public_images (GCP): one entry per family, as the family's resource path",
          [(i["id"], i["arch"]) for i in gcp.public_images()]
          == [("projects/debian-cloud/global/images/family/debian-13", "x86_64")])
check("public_images: nothing for a backend without a public catalogue",
      backends.LibvirtBackend.__new__(backends.LibvirtBackend).public_images() == [])

# ── the command ────────────────────────────────────────────────────────────────────────────────────────────────────
import importlib.util   # noqa: E402
_spec = importlib.util.spec_from_file_location("lab_image_catalogue", str(_REPO / "scripts" / "lab_image_catalogue.py"))
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)
check("deploy_block: Ignition wins, UEFI and NetworkManager are a lab's own defaults and are not named",
      tool.deploy_block({"ignition": True, "cloud_init": True, "network_manager": True}, "/dev/sda2: vfat\n")
      == {"config_method": {"default": "", "supported": ["", "virt_customize"]}})
check("deploy_block: cloud-init, no EFI partition, netplan",
      tool.deploy_block({"cloud_init": True, "netplan": True}, "/dev/sda1: ext4\n")
      == {"config_method": {"default": "cloud-init", "supported": ["cloud-init", "virt_customize"]},
          "VM_BOOT": {"default": "bios", "supported": ["bios", "firmware=bios"]}, "network_renderer": "networkd"})
check("deploy_block: neither agent means configured from outside; network-scripts alone is sysconfig",
      tool.deploy_block({"sysconfig": True}, "/dev/sda1: vfat")
      == {"config_method": {"default": "virt_customize", "supported": ["virt_customize"]},
          "network_renderer": "sysconfig"})
check("command: no subcommand prints the help", tool.main([]) == 0 and tool.main(["--help"]) == 0)

if failures:
    print("{} image-catalogue check(s) failed".format(len(failures)))
    sys.exit(1)
print("all image-catalogue checks passed")
