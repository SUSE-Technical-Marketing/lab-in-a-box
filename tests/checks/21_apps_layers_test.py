#!/usr/bin/env python3
# Unit tests for libs/layers.py and apps.py's add-on contract (describe, load_plugin_from_path, addon_files,
# attach_capabilities). No PATH/shutil.which lookups — fixture executables used directly by path. Run from
# 21_apps_layers.sh, in its own container — see tests/run_tests.sh.
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import apps  # noqa: E402
import layers  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# ── LAYER_* constants / DEFAULT_PLUGIN ─────────────────────────────────────────
check("three layer constants are distinct strings",
      len({layers.LAYER_OS_NATIVE, layers.LAYER_STANDALONE_CONTAINER, layers.LAYER_KUBERNETES}) == 3)
check("ALL_LAYERS lists all three", set(layers.ALL_LAYERS) ==
      {layers.LAYER_OS_NATIVE, layers.LAYER_STANDALONE_CONTAINER, layers.LAYER_KUBERNETES})
check("DEFAULT_PLUGIN declares kubernetes only (matches today's implicit assumption)",
      apps.DEFAULT_PLUGIN["layers"] == [layers.LAYER_KUBERNETES])


os.environ["LAB_ADDON_CACHE"] = os.path.join(tempfile.mkdtemp(), "addons.json")
_tmp = Path(tempfile.mkdtemp())


def _executable(name, body, mode=0o755):
    path = _tmp / name
    path.write_text(body)
    path.chmod(mode)
    return str(path)


_caps = {"targets": ["container"], "layers": ["kubernetes", "standalone-container"],
         "requires_kubernetes": ["rke2"], "aux_services": []}

# ── load_plugin_from_path(): capabilities from a non-Python add-on's own --schema json ──
bash_addon = _executable("install_fixture", "#!/bin/bash\n[ \"$1 $2\" = \"--schema json\" ] && echo '{}'\n".format(
    json.dumps({"section": "fixture", "fields": [], "capabilities": _caps})))
plugin = apps.load_plugin_from_path(bash_addon, name="fixture")
check("load_plugin_from_path reads the capabilities a bash add-on prints for --schema json",
      plugin.get("layers") == ["kubernetes", "standalone-container"] and plugin.get("requires_kubernetes") == ["rke2"]
      and plugin.get("name") == "fixture")
check("describe returns the add-on's whole --schema json output", apps.describe(bash_addon).get("section") == "fixture")
with open(os.environ["LAB_ADDON_CACHE"]) as f:
    check("describe caches the output", len(json.load(f)) == 1)
Path(bash_addon).write_text("#!/bin/bash\necho '{\"section\": \"changed\"}'\n")
check("describe runs the add-on again once the file changes", apps.describe(bash_addon).get("section") == "changed")

# ── load_plugin_from_path(): fallbacks ────────────────────────────────────────
plugin = apps.load_plugin_from_path("/nonexistent/install_bogus.py", name="bogus")
check("load_plugin_from_path falls back to DEFAULT_PLUGIN's layers for a missing file",
      plugin.get("layers") == [layers.LAYER_KUBERNETES])
for label, path in (
        ("a non-executable file", _executable("install_noexec", "#!/bin/bash\necho '{}'\n", mode=0o644)),
        ("an add-on printing no JSON", _executable("install_garbage", "#!/bin/bash\necho not json\n")),
        ("an add-on exiting non-zero", _executable("install_fails", "#!/bin/bash\necho '{\"section\": \"x\"}'; exit 3\n"))):
    plugin = apps.load_plugin_from_path(path, name="x")
    check("load_plugin_from_path falls back to DEFAULT_PLUGIN for {}".format(label),
          plugin.get("layers") == [layers.LAYER_KUBERNETES] and plugin.get("name") == "x")

# ── addon_files(): names without extension, the deployed file wins ─────────────
_dir = Path(tempfile.mkdtemp())
for fname in ("install_a.py", "install_b", "install_c.sh", "install_c", "install_c.py", "lab_schema", "notes.txt"):
    (_dir / fname).write_text("")
found = apps.addon_files(str(_dir))
check("addon_files lists add-ons by name without extension: {}".format(sorted(found)),
      sorted(found) == ["install_a", "install_b", "install_c"])
check("addon_files keeps the last file in sorted order for a duplicated name, as the installer deploys it",
      found["install_c"].endswith("install_c.sh"))

# ── offered_addons(): a checkout offers what git tracks ──────────────────────
import os  # noqa: E402
from unittest import mock  # noqa: E402


def git(*args):
    subprocess.run(["git", "-C", str(_checkout)] + list(args), check=True, stdout=subprocess.DEVNULL)


check("offered_addons offers everything where there is no checkout", apps.offered_addons(str(_dir)) == found)
_checkout = Path(tempfile.mkdtemp())
_scripts = _checkout / "scripts"
_scripts.mkdir()
for fname in ("install_a", "install_b", "install_b.sh", "install_new"):
    (_scripts / fname).write_text("#!/bin/sh\n")
    (_scripts / fname).chmod(0o755)
git("init", "-q")
check("offered_addons offers everything in a directory the checkout around it tracks nothing of",
      sorted(apps.offered_addons(str(_scripts))) == ["install_a", "install_b", "install_new"])
git("add", "scripts/install_a", "scripts/install_b")
offered = apps.offered_addons(str(_scripts))
check("offered_addons leaves out what git does not track: {}".format(sorted(offered)),
      sorted(offered) == ["install_a", "install_b"])
check("...and an untracked file does not hide the tracked one of the same add-on",
      offered["install_b"].endswith("/install_b"))
check("addon_files still lists every file", "install_new" in apps.addon_files(str(_scripts)))
with mock.patch.dict(os.environ, {"LAB_DEPLOY_UNTRACKED": "1"}):
    check("LAB_DEPLOY_UNTRACKED=1 offers it", "install_new" in apps.offered_addons(str(_scripts)))
with mock.patch.object(apps.subprocess, "run", side_effect=OSError("no git")):
    check("without git everything is offered", "install_new" in apps.offered_addons(str(_scripts)))
with mock.patch.object(apps.sys, "argv", [str(_scripts / "setup_lab.py")]), \
        mock.patch.object(apps.shutil, "which", return_value=None), mock.patch.object(apps, "warn") as warned:
    check("addon_installer does not run an untracked add-on",
          apps.addon_installer("new") is None and apps.addon_installer("new") is None)
    check("...and says why, once", warned.call_count == 1 and "git add" in warned.call_args[0][0]
          and "install_new" in warned.call_args[0][0])
    check("addon_installer runs a tracked one, without a word",
          apps.addon_installer("a") == str((_scripts / "install_a").resolve()) and warned.call_count == 1)
git("add", "scripts/install_new")
check("git add is enough for a new add-on to be offered", "install_new" in apps.offered_addons(str(_scripts)))

# ── attach_capabilities(): merge shape ────────────────────────────────────────
schema = {"section": "fixture", "fields": []}
apps.attach_capabilities(schema, {
    "targets": ["container"], "layers": ["kubernetes"],
    "requires_kubernetes": ["rke2", "k3s"], "aux_services": ["pxe"],
})
check("attach_capabilities adds a capabilities key without disturbing existing schema keys",
      schema["section"] == "fixture" and schema["fields"] == [])
check("attach_capabilities's capabilities dict has every field",
      schema["capabilities"] == {
          "targets": ["container"], "layers": ["kubernetes"],
          "requires_kubernetes": ["rke2", "k3s"], "requires_cluster": [], "provides_cluster": [],
          "aux_services": ["pxe"], "server_images": [], "versions": {},
          "check": False, "status": "stable", "status_note": "",
      })

schema2 = {}
apps.attach_capabilities(schema2, {})
check("attach_capabilities on an empty plugin dict fills in empty/None defaults, never KeyErrors",
      schema2["capabilities"] == {
          "targets": [], "layers": [], "requires_kubernetes": None, "requires_cluster": [],
          "provides_cluster": [], "aux_services": [], "server_images": [], "versions": {},
          "check": False, "status": "stable", "status_note": "",
      })


# ── every tracked add-on is executable and declares non-empty targets and layers ──
# This catches an add-on that falls back to DEFAULT_PLUGIN by accident. Each one must declare its own capabilities.
tracked = subprocess.run(["git", "-c", "safe.directory={}".format(_REPO), "-C", str(_REPO), "ls-files", "-s", "scripts/install_*"],
                         stdout=subprocess.PIPE, universal_newlines=True).stdout.split("\n")
modes = {line.split()[3]: line.split()[0] for line in tracked if line.strip()}
# Not a fixed number: an add-on is added now and then. What must hold is that every add-on git tracks is one
# apps.addon_files() discovers, so none is silently invisible to the loader, and that the glob found some at all.
discovered = apps.addon_files(str(_REPO / "scripts"))
check("there are add-ons to check at all", len(modes) > 50)
check("every tracked add-on is one addon_files() discovers: {}".format(
      sorted(set(Path(p).name for p in modes) - set(Path(p).name for p in discovered.values()))),
      set(Path(p).name for p in modes) <= set(Path(p).name for p in discovered.values()))
check("every tracked add-on has the executable bit in git: {}".format(
      sorted(p for p, m in modes.items() if m != "100755")), all(m == "100755" for m in modes.values()))
described = apps.describe_many(str(_REPO / p) for p in modes)
missing = sorted(Path(p).name for p, out in described.items()
                 if not (out.get("capabilities") or {}).get("targets") or not (out.get("capabilities") or {}).get("layers"))
check("every tracked add-on's --schema json has non-empty targets and layers: {}".format(missing), missing == [])



# ── load_plugin(): PATH lookup and cache; check_requirements(): hard stop ──────────────────────────────────────────
apps._cache.pop("zz_test", None)
with mock.patch.object(apps.shutil, "which", return_value=None) as which:
    p1 = apps.load_plugin("zz_test")
    p2 = apps.load_plugin("zz_test")
check("load_plugin: looks up install_<name> on PATH once, then serves the cache",
      which.call_args_list == [mock.call("install_zz_test")] and p1 is p2)
check("load_plugin: an add-on not on PATH gets the default capabilities with its name",
      p1 == dict(apps.DEFAULT_PLUGIN, name="zz_test"))
apps._cache.pop("zz_test", None)

# ── addon_installer(): the running program's directory first, then PATH ──────────────────────────────────────────
with tempfile.TemporaryDirectory() as d:
    local = os.path.join(d, "install_zz_test.py")
    with open(local, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(local, 0o755)
    with mock.patch.object(apps.sys, "argv", [os.path.join(d, "setup_lab.py")]), \
            mock.patch.object(apps.shutil, "which", return_value="/usr/local/bin/install_zz_test") as which:
        found = apps.addon_installer("zz_test")
    check("addon_installer: an executable install_<name> next to the program wins over PATH",
          found == local and not which.called)
    os.chmod(local, 0o644)
    with mock.patch.object(apps.sys, "argv", [os.path.join(d, "setup_lab.py")]), \
            mock.patch.object(apps.shutil, "which", return_value="/usr/local/bin/install_zz_test"):
        found = apps.addon_installer("zz_test")
    check("addon_installer: a non-executable local file is skipped and PATH is used",
          found == "/usr/local/bin/install_zz_test")
    os.chmod(local, 0o755)
    bare = os.path.join(d, "install_zz_test")
    with open(bare, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(bare, 0o755)
    with mock.patch.object(apps.sys, "argv", [os.path.join(d, "setup_lab.py")]):
        found = apps.addon_installer("zz_test")
    check("addon_installer: with install_<name> and install_<name> both present, the one addon_files() deploys wins",
          found == local)

vm_only = dict(apps.DEFAULT_PLUGIN, name="vmonly", targets=["vm"])
k3s_only = dict(apps.DEFAULT_PLUGIN, name="k3sonly", targets=["container"], requires_kubernetes=["k3s"])
with mock.patch.object(apps, "die", side_effect=SystemExit) as die:
    apps.check_requirements(vm_only, "vm")
    apps.check_requirements(k3s_only, "container", clu_type="k3s")
    check("check_requirements: a valid placement returns without dying", not die.called)
    for plugin, target, clu, word in ((vm_only, "container", None, "does not support"),
                                      (k3s_only, "container", "rke2", "requires a Kubernetes")):
        die.reset_mock()
        try:
            apps.check_requirements(plugin, target, clu_type=clu)
        except SystemExit:
            pass
        check("check_requirements: dies naming the add-on and the problem ({})".format(word),
              die.called and plugin["name"] in die.call_args[0][0] and word in die.call_args[0][0])

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all apps_layers checks passed")
