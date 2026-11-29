#!/usr/bin/env python3
# Unit tests for libs/mgr_server.py and install_uyuni's use of it. Run from 158_mgr_server.sh.
import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "scripts"))

import addon_common as ac  # noqa: E402
import apps  # noqa: E402
import mgr_server as ms  # noqa: E402
import spacecmd_common as sc  # noqa: E402

iu = apps.load_addon_module("install_uyuni", str(_REPO / "scripts"))
ism = apps.load_addon_module("install_smlm", str(_REPO / "scripts"))

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


class FakeResult:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


class Died(Exception):
    pass


def _die(msg):
    raise Died(msg)


ms.die = _die
iu.die = _die
iu.time.sleep = lambda s: None

# Every sc.ensure_* records its call instead of reaching a server.
SC_CALLS = []
for _name in dir(sc):
    if _name.startswith("ensure_") or _name in ("import_images", "build_images", "provision_virtual_guests",
                                                 "list_systems_by_patch_status", "run_scap_scans"):
        setattr(sc, _name, (lambda n: lambda *a, **k: SC_CALLS.append((n, a, k)))(_name))


# ── requested_channels / server_cfg / mgradm_install_cmd ───────────────────
cfg = {"uyuni_channels": "a b", "uyuni_beta_channels": ["c"],
       "uyuni_activation_key_child_channels": "b d",
       "uyuni_activation_keys": [{"uyuni_activation_key_child_channels": "e a"}]}
check("requested_channels: channels, beta channels and every key's children, each once, in order",
      ms.requested_channels(cfg, "uyuni") == ["a", "b", "c", "d", "e"])

scfg = ms.server_cfg({"uyuni_org": "lab"}, "uyuni", "root", "pw")
check("server_cfg: fills the admin fields spacecmd_common reads, and podman as the deployment",
      scfg["uyuni_admin_user"] == "root" and scfg["uyuni_admin_pass"] == "pw" and scfg["uyuni_deployment"] == "podman")
check("server_cfg: keeps an explicit deployment",
      ms.server_cfg({"smlm_deployment": "kubernetes"}, "smlm", "a", "b")["smlm_deployment"] == "kubernetes")

cmd = ms.mgradm_install_cmd({"uyuni_ssl_country": "CH", "uyuni_coco_replicas": 1}, "uyuni", "admin", "p w",
                            "a@b", "SUSE Test")
check("mgradm_install_cmd: values are quoted, ssl and coco flags only when set",
      "--admin-password 'p w'" in cmd and "--organization 'SUSE Test'" in cmd and "--ssl-country CH" in cmd
      and "--coco-replicas 1" in cmd and "--ssl-city" not in cmd and "--coco-image" not in cmd)

# ── the monitors are valid bash once named ─────────────────────────────────
for _script in (ms._CHANNEL_SYNC_MONITOR_SCRIPT, ms._BOOTSTRAP_REPO_MONITOR_SCRIPT):
    _r = subprocess.run(["bash", "-n", "-c", _script.replace("__UNIT__", "uyuni-x")], stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, universal_newlines=True)
    check("monitor script passes bash -n: {}".format(_r.stderr.strip()), _r.returncode == 0)


# ── install_uyuni.setup_uyuni ──────────────────────────────────────────────
def run_uyuni(cfg, container_exists=False, preinstalled_ok=False):
    calls, inputs, guard = [], {}, []

    def fake_ssh_run(hostname, cmd, check=True, capture=False, input_text=None):
        calls.append(cmd)
        if input_text is not None:
            inputs[cmd] = input_text
        if "systemctl start uyuni-server.service" in cmd:
            return FakeResult(returncode=0 if preinstalled_ok else 1)
        if cmd == "podman container exists uyuni-server":
            return FakeResult(returncode=0 if container_exists else 1)
        if "mgr-sync list channels" in cmd:
            return FakeResult(stdout="some-channel\n")
        if "softwarechannel_list" in cmd:
            return FakeResult(stdout="a\n")
        return FakeResult()

    iu.ssh_run = fake_ssh_run
    ms.ssh_run = fake_ssh_run
    iu.install_packages = lambda host, pkgs, reboot=True: calls.append("INSTALL " + " ".join(pkgs))
    iu.reboot_vm = lambda virt_srv, hostname: calls.append("REBOOT")
    iu.check_ssh_conn = lambda hostname: None
    iu._run_install_with_pg_hba_guard = lambda hostname, c: guard.append(c)
    iu._ensure_server_container_active = lambda hostname: None
    del SC_CALLS[:]
    iu.setup_uyuni("uyuni.lab", "virt1", cfg, lab_file="lab.json")
    return calls, inputs, guard


calls, inputs, guard = run_uyuni({"uyuni_org": "SUSE Test"})
check("setup_uyuni: installs the tooling and runs mgradm with the shared command line",
      any(c.startswith("INSTALL mgradm") for c in calls) and len(guard) == 1
      and "--organization 'SUSE Test'" in guard[0])
check("setup_uyuni: nothing to configure leaves spacecmd untouched", SC_CALLS == [])

calls, _, guard = run_uyuni({}, container_exists=True)
check("setup_uyuni: an existing uyuni-server container is not installed again", guard == [])

calls, _, guard = run_uyuni({"uyuni_preinstalled": "true"}, container_exists=True, preinstalled_ok=True)
check("setup_uyuni: uyuni_preinstalled skips the repository and the tooling install",
      not any("zypper" in c or c.startswith("INSTALL") for c in calls) and guard == [])

calls, inputs, _ = run_uyuni({
    "uyuni_password": "pw", "uyuni_salt_auto_accept": "true",
    "uyuni_bootstrap_scripts": [{"name": "b.sh", "url": "https://e/b.sh"}],
    "uyuni_scc_user": "su", "uyuni_scc_password": "sp", "uyuni_channels": ["chan-a"],
    "uyuni_activation_keys": [{"uyuni_activation_key": "k", "uyuni_activation_key_base_channel": "chan-a",
                               "uyuni_activation_key_child_channels": "tools"}],
    "uyuni_image_stores": [{"label": "s"}], "uyuni_mcp_server": {}})
check("setup_uyuni: salt auto_accept and bootstrap scripts, as install_smlm",
      any("zz-lab-auto-accept.conf" in c for c in calls)
      and any("/srv/www/htdocs/pub/bootstrap/b.sh" in c for c in calls))
check("setup_uyuni: SCC mirror credentials are registered when given",
      inputs.get("mgrctl exec -i -- mgr-sync add credentials") == "admin\npw\nsu\nsp\nsp\n")
check("setup_uyuni: the keys' child channels are synced with uyuni_channels",
      "mgrctl exec -- mgr-sync add channels chan-a tools" in calls)
check("setup_uyuni: the monitors are named after uyuni",
      any("systemctl enable --now uyuni-channel-sync-monitor.timer" in c for c in calls)
      and any("systemctl enable --now uyuni-bootstrap-repo-monitor.timer" in c for c in calls))
names = [n for n, _, _ in SC_CALLS]
check("setup_uyuni: SMLM's provisioning steps run with the uyuni prefix",
      "ensure_image_stores" in names and "ensure_mcp_server" in names and "ensure_activation_keys" in names
      and all(a[-1] == "uyuni" for n, a, _ in SC_CALLS if n in ("ensure_image_stores", "ensure_mcp_server")))
mcp_cfg = next(a[2] for n, a, _ in SC_CALLS if n == "ensure_mcp_server")
check("setup_uyuni: the steps see uyuni_admin_user/_pass and a podman deployment",
      mcp_cfg["uyuni_admin_user"] == "admin" and mcp_cfg["uyuni_admin_pass"] == "pw"
      and mcp_cfg["uyuni_deployment"] == "podman")

calls, inputs, _ = run_uyuni({"uyuni_channels": "x"})
check("setup_uyuni: no SCC credentials registered when none are given",
      "mgrctl exec -i -- mgr-sync add credentials" not in inputs)


# ── uyuni_common_channels and keys with server-read child channels ────────
_listed = iter(["a\n", "a\nalmalinux10-x86_64\nalmalinux10-appstream-x86_64\n"])
_cmds = []


def _common_ssh(hostname, cmd, **kw):
    _cmds.append(cmd)
    if "softwarechannel_list" in cmd:
        return FakeResult(stdout=next(_listed))
    return FakeResult()


ms.ssh_run = _common_ssh
_sync = []
sc.api_json = lambda h, e, method, args: _sync.append((method, args))
created = ms.add_common_channels("uyuni.lab", "almalinux10 almalinux10-appstream", "x86_64", "admin", "pw")
check("add_common_channels: runs spacewalk-common-channels for the sections and architectures",
      any("spacewalk-common-channels -u admin -p pw -a x86_64 almalinux10 almalinux10-appstream" in c for c in _cmds))
check("add_common_channels: syncs only the channels it created",
      created == ["almalinux10-appstream-x86_64", "almalinux10-x86_64"]
      and _sync == [("channel.software.syncRepo", [created])])

check("has_auto_child_channels: on the single key or any listed key",
      ms.has_auto_child_channels({"uyuni_activation_keys": [{"uyuni_activation_key_auto_child_channels": "true"}]},
                                 "uyuni")
      and not ms.has_auto_child_channels({"uyuni_activation_key": "k"}, "uyuni"))

_common = []
ms.add_common_channels = lambda h, sections, archs, a, p: _common.append((sections, archs))
calls, _, _ = run_uyuni({"uyuni_common_channels": ["almalinux10"],
                         "uyuni_activation_keys": [{"uyuni_activation_key": "alma10",
                                                    "uyuni_activation_key_base_channel": "almalinux10-x86_64",
                                                    "uyuni_activation_key_auto_child_channels": "true"}]})
check("setup_uyuni: uyuni_common_channels are created, for x86_64 and Debian/Ubuntu by default",
      _common == [(["almalinux10"], "x86_64,amd64-deb")])
check("setup_uyuni: common channels alone need no mgr-sync catalog, and get the sync monitors",
      not any("mgr-sync" in c for c in calls)
      and any("systemctl enable --now uyuni-channel-sync-monitor.timer" in c for c in calls))

v = ac.Validator({"uyuni": {"uyuni_activation_keys": [{"uyuni_activation_key": "k",
                                                      "uyuni_activation_key_auto_child_channels": "true"}]}})
iu._validate(v)
check("validate: auto child channels without a base channel are refused",
      any("uyuni_activation_key_auto_child_channels" in e for e in v.errors))


# ── SCAP content before the policies that name it ─────────────────────────
src = (_REPO / "libs" / "mgr_server.py").read_text()
check("provision: the SCAP content step runs before the SCAP policies step",
      0 < src.index('rps("SCAP content"') < src.index('rps("SCAP policies"'))
v = ac.Validator({"uyuni": {"uyuni_scap_content": [{"name": "x"}, {"name": "y", "url": "ftp://h/y.xml"}],
                            "uyuni_scap_scans": [{"system": "a", "policy": "p", "xccdf_path": "/x"},
                                                 {"group": "g", "scap_content": "c"}]}})
iu._validate(v)
check("validate: SCAP content needs a datastream or url, and an http(s) url",
      any("needs a 'name' and a 'datastream'" in e for e in v.errors) and any("http(s) URL" in e for e in v.errors))
check("validate: a scan names one kind, and a content scan its profile",
      any("exactly one of 'policy'" in e for e in v.errors) and any("needs 'xccdf_profile_id'" in e for e in v.errors))


# ── triggers ───────────────────────────────────────────────────────────────
def run_flag(module, definition, argv):
    module.primary.load_definition = lambda path: definition
    module.primary.load_config = lambda: {"VIRT_SRV": "virt1"}
    module.ac.handle_common_args = lambda *a, **k: None
    del SC_CALLS[:]
    old = sys.argv
    sys.argv = ["install"] + argv
    try:
        module.main()
    except SystemExit as e:
        return e.code
    finally:
        sys.argv = old
    return None


uyuni_def = {"uyuni": {"uyuni_image_imports": [{"name": "i"}], "uyuni_action_chains": [{"label": "c"}]},
             "nodes": {"srv.lab": {"addons": ["uyuni"]}}}
iu.setup_uyuni = lambda *a, **k: SC_CALLS.append(("INSTALL", a, k))
run_flag(iu, uyuni_def, ["lab.json", "--import-images"])
check("install_uyuni --import-images: schedules the imports with the uyuni prefix, without installing",
      [n for n, _, _ in SC_CALLS] == ["ensure_spacecmd_config", "import_images"]
      and SC_CALLS[1][1][-1] == "uyuni")

_forever = []
sc.run_forever_retry_worker = lambda key, attempt: (_forever.append(key), attempt())
code = run_flag(iu, uyuni_def, ["lab.json", "--retry-step-worker", "action chains"])
names = [n for n, _, _ in SC_CALLS]
check("install_uyuni --retry-step-worker <step>: runs that step only, under a uyuni-scoped key",
      code == 0 and _forever == ["uyuni:srv.lab:action chains"] and "ensure_action_chains" in names
      and "INSTALL" not in names)

try:
    run_flag(iu, uyuni_def, ["lab.json", "--cve-audit"])
    check("install_uyuni --cve-audit without a CVE dies", False)
except Died as e:
    check("install_uyuni --cve-audit without a CVE names the missing argument", "needs an argument" in str(e))

ism.die = _die
smlm_k8s = {"smlm": {"smlm_fqdn": "s", "smlm_scc_user": "u", "smlm_scc_password": "p"},
            "nodes": {"srv.lab": {"kcluster": "c1", "KUBERNETES_NODE_TYPE": "server", "myip": "10.0.0.1"}},
            "kclusters": {"c1": {"clu_type": "rke2", "mydomain": "lab"}}, "common": {}}
try:
    run_flag(ism, smlm_k8s, ["lab.json", "--import-images"])
    check("install_smlm on Kubernetes refuses a podman-only trigger", False)
except Died as e:
    check("install_smlm on Kubernetes names the podman requirement", "smlm_deployment 'podman'" in str(e))

usage = ms.trigger_usage("install_uyuni", "uyuni")
check("trigger_usage: every flag, with the prefix filled in",
      all(flag in usage for flag in ms.TRIGGERS) and "<prefix>" not in usage and "uyuni_image_imports" in usage)

# ── validate ───────────────────────────────────────────────────────────────
v = ac.Validator({"uyuni": {"uyuni_bootstrap_scripts": [{"name": "../x", "url": "https://e"}],
                            "uyuni_salt_auto_accept": "maybe"}})
iu._validate(v)
check("install_uyuni _validate: a bootstrap script name with a path is rejected",
      any("uyuni.uyuni_bootstrap_scripts" in e for e in v.errors))
check("install_uyuni _validate: uyuni_salt_auto_accept must be true/false",
      any("uyuni_salt_auto_accept" in e for e in v.errors))

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all mgr_server checks passed")
