#!/usr/bin/env python3
# Part of lab-in-a-box — addon plugin-capability model.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/apps.py: the plugin registry for install_<addon> executables.

An add-on is any executable named install_<addon>, with or without a file extension (install_<addon>.sh, a compiled
binary, ...), written in any language. Its contract:

    install_<addon> --schema json      prints its schema as JSON, with a "capabilities" object:
                                       {"targets": [...], "layers": [...], "requires_kubernetes": null or [...],
                                        "requires_cluster": [...], "provides_cluster": [...], "aux_services": [...]}
    install_<addon> --capabilities     prints the same capabilities as JSON
    install_<addon> --validate <json>  exits non-zero, printing [ERROR] lines, when its config in the lab is invalid
    install_<addon> --check <json>     compares what is DEPLOYED with that config, on the target the install used
                                       ($_vm_name / $clu_name): 0 it matches, 1 it does not (printing [FAIL] lines),
                                       2 this add-on implements no check. "check": true in its capabilities says it
                                       does (libs/addon_common.py's Checker)
    install_<addon> --version | --help
    install_<addon> <lab-file>         installs it; the target VM is in $_vm_name, the cluster in $clu_name

Python add-ons get all of this from libs/addon_common.handle_common_args() and a module-level PLUGIN dict:

    PLUGIN = {
        "name": "mariadb",
        "targets": ["container"],               # subset of "container", "vm", "baremetal": where it may be placed (libs/targets.py)
        "layers": ["kubernetes"],               # subset of libs/layers.py's LAYER_*: how it can be installed (descriptive only)
        "requires_kubernetes": None,            # the clu_types it REQUIRES; None means any Kubernetes distribution
        "requires_cluster": ["ingress"],        # CLUSTER_NEEDS the kcluster must already have for it to work
        "provides_cluster": [],                 # CLUSTER_NEEDS it supplies to the kcluster itself
        "aux_services": [],                     # names from the services registry
        "versions": {...},                      # optional version matrix per version field (libs/versions.py)
        "status": "under-construction",         # optional; STATUSES; absent means "stable"
        "status_note": "...",                   # required with "under-construction": what does not work yet
    }

An add-on under construction is listed and runs like any other, but announces itself: a warning when it runs, at the lab
preflight and in --help, and a badge with the note in the web UI.

describe() runs `--schema json` and caches the output per file signature; load_plugin() returns the capabilities from it.
An add-on whose output is missing or invalid falls back to a conservative default, which still validates it as before the
registry existed.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from lab_creation import die, warn

# ── what an add-on needs from the cluster it is placed on ───────────────────
# A kcluster's distribution brings some of these itself (K3s brings both, RKE2 an ingress controller, vanilla
# neither); libs/k8s.py's cluster_provides() answers what a given kcluster will have, and the kcluster's clu_ingress
# and clu_storage fields choose what supplies the rest.
CLUSTER_INGRESS = "ingress"
CLUSTER_STORAGECLASS = "storageclass"
CLUSTER_NEEDS = (CLUSTER_INGRESS, CLUSTER_STORAGECLASS)

_NEEDS_TEXT = {
    CLUSTER_INGRESS: ("an ingress controller", "clu_ingress"),
    CLUSTER_STORAGECLASS: ("a default storage class", "clu_storage"),
}

DEFAULT_PLUGIN = {
    "name": None,
    "targets": ["container"],
    "layers": ["kubernetes"],
    "requires_kubernetes": None,
    "requires_cluster": [],
    "provides_cluster": [],
    "aux_services": [],
}

STATUS_STABLE = "stable"
STATUS_UNDER_CONSTRUCTION = "under-construction"
STATUSES = (STATUS_STABLE, STATUS_UNDER_CONSTRUCTION)


_cache = {}


_DESCRIBE_TIMEOUT = 120
_LIBS = os.path.dirname(os.path.abspath(__file__))


def addon_name(filename: str) -> str:
    """Return the add-on executable's name without its file extension: install_x.py -> install_x."""
    return os.path.basename(filename).split(".", 1)[0]


def addon_files(directory: str, skip: Iterable[str] = ()) -> Dict[str, str]:
    """
    Return {install_<addon>: path} for every add-on executable in directory, the file names in `skip` left out. When
    install_<addon> exists both with and without an extension, the last one in sorted order wins, the same file
    install_automation_node_scripts.sh deploys.
    """
    found = {}
    if not os.path.isdir(directory):
        return found
    for fname in sorted(os.listdir(directory)):
        path = os.path.join(directory, fname)
        if fname.startswith("install_") and fname not in skip and os.path.isfile(path):
            found[addon_name(fname)] = path
    return found


def untracked_addons(directory: str) -> List[str]:
    """
    The install_* file names in `directory` that git does not track, when it is a directory of a git checkout: what
    install_automation_node_scripts.sh does not deploy from there either. Empty for any other directory, and with
    LAB_DEPLOY_UNTRACKED=1 in the environment, which is for using an add-on before adding it to git.

    A directory none of whose files are tracked does not belong to the checkout around it and is left alone.
    """
    here = Path(directory).resolve()
    if os.environ.get("LAB_DEPLOY_UNTRACKED") == "1" or not any((d / ".git").exists() for d in [here, *here.parents]):
        return []
    try:
        listed = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(here), "ls-files", "-z"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
    except OSError:
        return []
    tracked = set(listed.stdout.split("\0")) - {""}
    if listed.returncode != 0 or not tracked:
        return []
    return sorted(name for name in os.listdir(str(here)) if name.startswith("install_") and name not in tracked)


def offered_addons(directory: str) -> Dict[str, str]:
    """addon_files() without untracked_addons(): the add-ons a program started from `directory` offers and runs."""
    return addon_files(directory, skip=untracked_addons(directory))


def _cache_file() -> str:
    """Return the describe() cache path: $LAB_ADDON_CACHE, else lab_creation/addons.json in the user's cache directory."""
    return os.environ.get("LAB_ADDON_CACHE") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "lab_creation", "addons.json")


def _signature(path: str) -> List[int]:
    """Return what invalidates a cached describe() result: the add-on file, and the lab_schema and libs it may use."""
    sig = []
    for p in (path, os.path.join(os.path.dirname(path), "lab_schema"),
              os.path.join(_LIBS, "addon_common.py"), os.path.join(_LIBS, "apps.py")):
        try:
            st = os.stat(p)
            sig += [st.st_mtime_ns, st.st_size]
        except OSError:
            sig += [0, 0]
    return sig


def _load_cache() -> dict:
    try:
        with open(_cache_file()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(data: dict) -> None:
    path = _cache_file()
    tmp = "{}.{}".format(path, os.getpid())
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


def _run_schema(path: str) -> dict:
    """Return the add-on's `--schema json` output, or {} when it is not executable, fails or prints no JSON object."""
    if not os.access(path, os.X_OK):
        return {}
    try:
        r = subprocess.run([path, "--schema", "json"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True, timeout=_DESCRIBE_TIMEOUT)
        out = json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return out if isinstance(out, dict) else {}


def describe_many(paths: Iterable[str]) -> Dict[str, dict]:
    """Return {path: describe(path)}, running the uncached add-ons in parallel."""
    paths = [os.path.realpath(p) for p in paths]
    cache = _load_cache()
    result, todo = {}, []
    for p in paths:
        key = hashlib.sha256(p.encode()).hexdigest()
        entry = cache.get(key)
        if entry and entry.get("sig") == _signature(p):
            result[p] = entry["out"]
        else:
            todo.append((p, key))
    if todo:
        with ThreadPoolExecutor(max_workers=min(len(todo), os.cpu_count() or 4)) as pool:
            outs = list(pool.map(lambda item: _run_schema(item[0]), todo))
        for (p, key), out in zip(todo, outs):
            result[p] = out
            if out:
                cache[key] = {"sig": _signature(p), "out": out}
        _save_cache(cache)
    return result


def _validates_blank(path: str, probe: str) -> bool:
    """Whether `path`'s own --validate accepts a lab that names none of its fields."""
    try:
        return subprocess.run([path, "--validate", probe], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=_DESCRIBE_TIMEOUT).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def accepts_blank_config(paths: Iterable[str]) -> Dict[str, bool]:
    """
    {path: whether this add-on can be added to a lab with no configuration of its own}, by asking each one's
    --validate against a lab that holds nothing but the fields every lab must have.

    An add-on refuses for reasons no metadata expresses — a required field, a credential account it cannot find,
    or a rule of its own such as "exactly one of these three" — so the only complete answer is to ask it. Cached
    like describe(), in the same file and against the same signature, because the answer only changes when the
    add-on does.
    """
    paths = [os.path.realpath(p) for p in paths]
    cache = _load_cache()
    result, todo = {}, []
    for p in paths:
        key = hashlib.sha256(("blank-config:" + p).encode()).hexdigest()
        entry = cache.get(key)
        if entry and entry.get("sig") == _signature(p):
            result[p] = bool(entry["out"])
        else:
            todo.append((p, key))
    if todo:
        import tempfile
        fd, probe = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump({"common": {"mydomain": "probe.lab", "VM_MEM": "4096", "VM_DSK": "60", "VM_CPU": "2",
                                  "SOURCE_IMAGE": "probe.qcow2"}, "nodes": {}}, f)
        try:
            with ThreadPoolExecutor(max_workers=min(len(todo), os.cpu_count() or 4)) as pool:
                outs = list(pool.map(lambda item: _validates_blank(item[0], probe), todo))
        finally:
            os.unlink(probe)
        for (p, key), out in zip(todo, outs):
            result[p] = out
            cache[key] = {"sig": _signature(p), "out": out}
        _save_cache(cache)
    return result


def describe(path: str) -> dict:
    """Return the add-on executable's `--schema json` output (cached), or {} when it provides none."""
    real = os.path.realpath(path)
    return describe_many([real])[real]


def load_addon_module(name: str, directory: Optional[str] = None):
    """
    Import add-on `name`'s script as a module and return it, for callers that need its functions rather than its
    capabilities (its own unit tests, mainly). `directory` defaults to where addon_installer() looks. An add-on file
    carries no .py extension, so a plain import statement cannot reach it; this loads it by path.

    Raises FileNotFoundError when there is no such add-on.
    """
    import importlib.util
    from importlib.machinery import SourceFileLoader

    key = "install_{}".format(name) if not name.startswith("install_") else name
    directory = directory or str(Path(sys.argv[0]).resolve().parent)
    path = addon_files(directory).get(key)
    if not path:
        raise FileNotFoundError("no add-on {} in {}".format(key, directory))
    loader = SourceFileLoader(key, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(key, loader))
    sys.modules.setdefault(key, mod)
    loader.exec_module(mod)
    return mod


def load_plugin_from_path(path: Optional[str], name: Optional[str] = None) -> dict:
    """
    Return the capabilities of the add-on executable at `path`, an explicit filesystem path, from its `--schema json`
    output. load_plugin() uses a PATH lookup instead, and every CLI call site uses that. In a development checkout the
    scripts are not on PATH, so webui/lib/discovery.py calls this function.

    Returns a copy of DEFAULT_PLUGIN, with "name" filled in, when the file does not exist or prints no capabilities.
    """
    plugin = dict(DEFAULT_PLUGIN, name=name)
    if not path or not os.path.isfile(str(path)):
        return plugin
    caps = describe(str(path)).get("capabilities")
    if isinstance(caps, dict) and caps:
        plugin.update(caps)
    return plugin


_warned_untracked = set()


def addon_installer(name: str) -> Optional[str]:
    """
    Path of add-on `name`'s install script: the executable install_<name> that offered_addons() picks in the running
    program's own directory (a repository checkout's scripts/, or the deployed bin directory), else install_<name> on PATH;
    None when there is none. Running from a checkout therefore uses that checkout's add-ons, not the deployed ones.
    Warns, once per add-on, when the checkout holds the file but git does not track it.
    """
    directory = str(Path(sys.argv[0]).resolve().parent)
    key = "install_{}".format(name)
    path = offered_addons(directory).get(key)
    if path and os.access(path, os.X_OK):
        return path
    ignored = addon_files(directory).get(key)
    if not path and ignored and ignored not in _warned_untracked:
        _warned_untracked.add(ignored)
        warn("{} is not used: git does not track it. Run git add on it, or set LAB_DEPLOY_UNTRACKED=1".format(ignored))
    return shutil.which("install_{}".format(name))


def load_plugin(name):
    """
    Return the PLUGIN dict for addon `name`, whose script addon_installer() finds. Thin wrapper around
    load_plugin_from_path() for the CLI/orchestration call sites (validate_lab_definition, setup_lab.py); discovery.py
    uses load_plugin_from_path() directly, since its own directory scan already has the file path.
    """
    if name in _cache:
        return _cache[name]

    exe = addon_installer(name)
    plugin = load_plugin_from_path(exe, name=name)
    _cache[name] = plugin
    return plugin


def addon_entry_name(entry):
    """
    Return the addon name from one addons[] entry. An entry is either a plain "<addon>" string, where the addon uses only the
    shared top-level config, or a single-key {"<addon>": {...}} mapping. The mapping gives one node its own override of that addon's
    config. For example, several nodes can register against one server, each with its own activation key.

    Every consumer of an addons[] list uses this function, so they agree on the shape. These are collect_addon_names(),
    k8s.addon_nodes(), k8s.addon_node_config() and phase_vm_addons() in setup_lab.py.
    """
    if isinstance(entry, dict):
        if len(entry) != 1:
            die("addons[] entry {!r} must have exactly one key (the addon name) — "
                "got {}".format(entry, len(entry)))
        return next(iter(entry))
    return entry


def addon_entry_overrides(entry):
    """The per-node override dict from one addons[] list entry — {} for a
    plain-string entry (nothing to override), or the entry's own single
    value for a {"<addon>": {...}} entry. See addon_entry_name()'s
    docstring for the full shape."""
    if isinstance(entry, dict):
        return entry[addon_entry_name(entry)] or {}
    return {}


def collect_addon_names(definition):
    """
    Every addon name referenced anywhere in a lab definition — both
    kclusters[x].addons (cluster-level) and nodes[x].addons (VM-level) —
    as a sorted list of uniques. setup_lab.py's own two addon-install
    loops (_install_cluster_addons/phase_vm_addons) walk these same two
    places independently, once addon-config validation needed to walk
    them too (--validate every addon up front, before any VM/cluster
    work starts) it made sense to have one shared place doing the
    walking rather than a third copy of the same two loops.
    """
    names = set()
    for clu_cfg in (definition.get("kclusters", {}) or {}).values():
        names.update(addon_entry_name(e) for e in (clu_cfg or {}).get("addons") or [])
    for node_cfg in (definition.get("nodes", {}) or {}).values():
        names.update(addon_entry_name(e) for e in (node_cfg or {}).get("addons") or [])
    return sorted(names)


def attach_capabilities(schema_dict, plugin_dict):
    """
    Merge an addon's PLUGIN capabilities into its --schema output (or any
    other dict), as a "capabilities" key — the single place both
    addon_common.py's --schema dispatch and webui/lib/discovery.py's
    schema()/discover() build this from, so the CLI and the webui can never
    disagree about the shape. Mutates and returns schema_dict.
    """
    schema_dict["capabilities"] = {
        "targets": plugin_dict.get("targets") or [],
        "layers": plugin_dict.get("layers") or [],
        "requires_kubernetes": plugin_dict.get("requires_kubernetes"),
        "requires_cluster": plugin_dict.get("requires_cluster") or [],
        "provides_cluster": plugin_dict.get("provides_cluster") or [],
        "aux_services": plugin_dict.get("aux_services") or [],
        "server_images": plugin_dict.get("server_images") or [],
        "versions": plugin_dict.get("versions") or {},
        "check": bool(plugin_dict.get("check")),
        "status": plugin_dict.get("status") or STATUS_STABLE,
        "status_note": plugin_dict.get("status_note") or "",
    }
    return schema_dict


def status_warning(plugin_dict: dict) -> str:
    """The warning an add-on under construction shows ("" for a stable one)."""
    if (plugin_dict.get("status") or STATUS_STABLE) != STATUS_UNDER_CONSTRUCTION:
        return ""
    return "addon '{}' is UNDER CONSTRUCTION and may not work: {}".format(
        plugin_dict.get("name") or "?", plugin_dict.get("status_note") or "no details given")


def supports(plugin, target_kind):
    """True when plugin declares support for target_kind ("container"/"vm"/"baremetal")."""
    return target_kind in (plugin.get("targets") or [])


def requirement_issue(plugin, target_kind, clu_type=None, provides=None):
    """
    Returns a human-readable problem string if placing `plugin` at
    `target_kind` (and, for a container placement, on a kcluster of
    `clu_type` that provides `provides`, an iterable of CLUSTER_NEEDS) is
    invalid — or None when the placement is fine. `provides` of None means
    the caller does not know what the cluster brings, and requires_cluster is
    then not checked.

    This is the non-raising half of check_requirements(), split out so
    validate_lab_definition() can catalog the problem as one more preflight
    [ERROR] alongside everything else, rather than depend on recovering a
    message from a caught SystemExit (die() only prints its message to
    stderr — the raised SystemExit itself carries no text, just an exit
    code, so catching it can't recover what went wrong).
    """
    if not supports(plugin, target_kind):
        return "does not support target '{}' — supported: {}".format(
            target_kind, ", ".join(plugin.get("targets") or []) or "none")

    if target_kind == "container":
        required = plugin.get("requires_kubernetes")
        if required and clu_type not in required:
            return "requires a Kubernetes distribution in {} — cluster is '{}'".format(required, clu_type)

        if provides is not None:
            for need in plugin.get("requires_cluster") or []:
                if need in provides:
                    continue
                what, field = _NEEDS_TEXT.get(need, (need, ""))
                return ("needs {} and this kcluster has none — set {} on it, or add an add-on that provides "
                        "'{}'".format(what, field or need, need))

    return None


def check_requirements(plugin, target_kind, clu_type=None, provides=None):
    """
    die() with a clear message if placing `plugin` at `target_kind` (and, for
    a container placement, on a kcluster of `clu_type`) is invalid. Returns
    normally when the placement is fine. For orchestration call sites
    (setup_lab.py) that want a hard stop; validate_lab_definition() uses
    requirement_issue() directly instead so it can catalog the problem
    rather than abort.
    """
    issue = requirement_issue(plugin, target_kind, clu_type=clu_type, provides=provides)
    if issue:
        die("Addon '{}' {}".format(plugin.get("name") or "?", issue))
