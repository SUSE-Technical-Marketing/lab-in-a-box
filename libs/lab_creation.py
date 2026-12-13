"""
lab_creation.py — VM management, DNS, Helm, SSH, templates, and variable loading.

Python equivalent of lab_creation.bash.

Typical usage:
    from lab_creation import (
        ssh_run, ssh_output, check_ssh_conn,
        load_vm_vars,
        add_to_dns, del_from_dns,
        setup_helm, helm_repo_add,
        process_template,
    )
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

import hashlib
import base64
import json
import math
import os
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import provisioning
from source_utils import is_url


# ── Output helpers ────────────────────────────────────────────────────────────

_RED    = "\033[1;91m"
_YELLOW = "\033[1;33m"
_ORANGE = "\033[1;38;5;208m"  # 256-colour orange; falls back to bold text on 16-colour terminals
_GREEN  = "\033[1;92m"
_WHITE  = "\033[1;97m"
_RESET  = "\033[0m"

_level = 0  # current indentation depth (mirrors $_lvl in bash)

# Log indentation uses a module-level level counter. Parallel VM creation runs several nodes on threads, and a shared
# counter updated from them races. A worker thread therefore sets a per-thread prefix, which log() uses in place of the
# shared level for that thread.
_thread_local = threading.local()


def set_log_prefix(prefix):
    """Sets (or clears, with None) a per-thread log prefix — see the module-level
    comment above _thread_local. Call at the start/end of a parallel worker's own
    per-node body; every log() call made from that thread (including deep inside
    provision_vm/destroy_vm/DNS registration) picks it up automatically."""
    _thread_local.prefix = prefix


def log(msg, level=None):
    """Print an indented message. Uses the module-level _level if level is None
    AND no per-thread prefix is set (see set_log_prefix())."""
    prefix = getattr(_thread_local, "prefix", None)
    if prefix is not None:
        print("{}{}".format(prefix, msg))
        return
    indent = "  " * (_level if level is None else level)
    print(indent + msg)


def warn(msg):
    """Print an orange warning to stderr."""
    print("{}WARNING:{} {}".format(_ORANGE, _RESET, msg), file=sys.stderr)


def error(msg):
    """Print a red error to stderr WITHOUT exiting — for a failure that is real
    (not a warning) but that the caller has deliberately chosen to continue past,
    e.g. one node failing in a multi-node setup_lab run. Use die() when the whole
    process must stop."""
    print("{}ERROR:{} {}".format(_RED, _RESET, msg), file=sys.stderr)


def die(msg):
    """Print a red error and exit (mirrors fail_with_error)."""
    print("{}ERROR:{} {}".format(_RED, _RESET, msg), file=sys.stderr)
    raise SystemExit(1)


# LAB_DEBUG=1 in the environment turns debug on for this process. set_debug() keeps it in sync, so every child
# process (addon installers, setup_vm.py) a debug run starts inherits the setting.
_DEBUG_ENV = "LAB_DEBUG"
_DEBUG = os.environ.get(_DEBUG_ENV) == "1"

_NOISY_RE = re.compile(
    r"(?i)\b(warn|warning|error|errno|fail|failed|denied|refused|"
    r"not found|no such|cannot|unable|traceback|fatal)\b")


def set_debug(on):
    """Turn debug output on/off (default off). When OFF, ssh_run() runs remote
    commands quietly and only prints their output if the command fails or the
    output looks like it contains a warning/error. When ON, every remote command
    streams its output live and ssh/scp run without -q, so their own connection
    errors are shown. Exports LAB_DEBUG to this process's environment so child
    processes inherit the setting."""
    global _DEBUG
    _DEBUG = bool(on)
    if _DEBUG:
        os.environ[_DEBUG_ENV] = "1"
    else:
        os.environ.pop(_DEBUG_ENV, None)


def _ssh_opts(base):
    """`base` (an ssh/scp argv prefix) without its quieting options (-q, -o LogLevel=ERROR) when debug is on,
    unchanged otherwise."""
    if not _DEBUG:
        return list(base)
    out = []
    for a in base:
        if a == "-q":
            continue
        if a == "LogLevel=ERROR" and out and out[-1] == "-o":
            out.pop()
            continue
        out.append(a)
    return out


def debug_enabled():
    return _DEBUG


def _looks_noisy(text):
    """True if `text` looks like it carries a warning or error worth showing
    even in non-debug mode."""
    return bool(text) and bool(_NOISY_RE.search(text))


# ── Lab definition preflight validation ───────────────────────────────────────

def _jq_or(value, default=""):
    """Mirrors jq's `//` operator: only None/False count as absent (empty string is truthy)."""
    return default if value is None or value is False else value


def _empty(value):
    """Mirrors bash `[[ -z "$val" ]]` applied to a jq `// ""`-defaulted value."""
    return value is None or value is False or value == ""


def yaml_scalar(value):
    """
    Render a Python value as a YAML scalar for hand-built YAML configuration blocks. Booleans, ints and floats are unquoted.
    Everything else is double-quoted.

    Only flat scalars are supported. A string's backslash, quote and newline characters are escaped with YAML's double-quoted
    rules. Without escaping, an embedded quote corrupts the rendered YAML, and an embedded colon with a newline can add unrelated
    top-level keys.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    escaped = (str(value).replace("\\", "\\\\").replace('"', '\\"')
               .replace("\n", "\\n").replace("\r", "\\r"))
    return '"{}"'.format(escaped)


def resolve_install_type(install_type, iso_image):
    """
    Auto-detect the installer flavour from the ISO filename when install_type is
    blank. Mirrors _resolve_install_type (bash).
    """
    itype = install_type or ""
    if not itype:
        iso_lower = (iso_image or "").lower()
        if re.search(r"sles|suse|opensuse|sl-micro|sle-micro", iso_lower):
            itype = "autoyast"
        elif re.search(r"rhel|centos|rocky|almalinux|fedora", iso_lower):
            itype = "kickstart"
        elif re.search(r"ubuntu", iso_lower):
            itype = "autoinstall"
        elif re.search(r"debian", iso_lower):
            itype = "preseed"
        else:
            itype = "autoyast"
    return itype


# Known provisioning-method support per image family, matched against SOURCE_IMAGE by filename. It is used only to warn, never
# to block. An image that matches nothing is left alone, because this is a heuristic, as resolve_install_type() is.
#
# Families:
#   - SLES Minimal VM, kvm-and-xen variant: JeOS Firstboot, not cloud-init or Ignition. The OpenStack variant ships cloud-init,
#     so the pattern requires kvm-and-xen. openSUSE Leap's Minimal-VM kvm-and-xen image is covered by the same pattern.
#   - SLE Micro 5.x and 6.x: Ignition and Combustion.
#   - RHEL, CentOS, CentOS Stream, Rocky and AlmaLinux 8, 9 and 10 GenericCloud images: cloud-init, pre-installed and enabled.
#     The heuristic assumes the pre-built qcow2 image that config_method=cloud-init deploys. A plain ISO install has no cloud-init.
#   - CentOS and RHEL 7: no cloud-init confirmation either way. virt_customize is the method used for these.
#   - CentOS and RHEL 6: end of life, and cloud-init packages for el6 are no longer built.
#   - Debian 10 and later cloud images: the generic variant ships cloud-init. The nocloud variant does not run it, so it is
#     matched first. The pattern requires "debian" together with "nocloud", because Alibaba's own nocloud images do ship cloud-init.
#   - Fedora Cloud Base 28 and later: cloud-init.
#   - Ubuntu server and cloud images, 18.04 LTS and later: cloud-init.
#   - Alibaba Cloud Linux 2 and 3 alibase images: cloud-init.
#
# virt_customize edits the qcow2 filesystem directly and needs no agent in the guest, so it works on almost any image. It is
# included in every entry below and never causes a warning by itself.
_IMAGE_CONFIG_METHOD_SUPPORT = (
    (r"el6|rhel-?6|centos-?6", "RHEL/CentOS 6 (EOL — cloud-init not packaged upstream)", {"virt_customize"}),
    (r"el7|rhel-?7|centos-?7", "RHEL/CentOS 7", {"virt_customize"}),
    (r"sle?-?micro", "SLE Micro 5.x/6.x", {"", "virt_customize"}),
    (r"minimal-vm.*kvm-and-xen", "SLES 15/16 or openSUSE Leap 15.x Minimal VM (KVM/Xen)", {"virt_customize"}),
    (r"debian.*nocloud|nocloud.*debian", "Debian 10+ (nocloud variant)", {"virt_customize"}),
    (r"debian", "Debian 10+ (generic cloud image)", {"cloud-init", "virt_customize"}),
    (r"fedora", "Fedora 28+ (Cloud Base image)", {"cloud-init", "virt_customize"}),
    (r"rocky", "Rocky Linux 8/9/10 (GenericCloud image)", {"cloud-init", "virt_customize"}),
    (r"alma", "AlmaLinux 8/9/10 (GenericCloud image)", {"cloud-init", "virt_customize"}),
    (r"rhel|centos", "RHEL/CentOS(-Stream) 8/9/10", {"cloud-init", "virt_customize"}),
    (r"ubuntu", "Ubuntu 18.04+ (cloud/server image)", {"cloud-init", "install_iso", "virt_customize"}),
    (r"aliyun|alinux|alibaba", "Alibaba Cloud Linux 2/3 (alibase image)", {"cloud-init", "virt_customize"}),
)


def _is_image_file_name(iso_image) -> bool:
    """
    Whether `iso_image` names an image file, rather than a provider image ID ("ami-0123456789abcdef0",
    "img-…") or one of the product names a cloud backend resolves at create time (see
    libs/cloud_images.py's product_names()). A URL counts as a file name: it ends in one.
    """
    import cloud_images

    value = str(iso_image or "").strip()
    if not value:
        return False
    if re.match(r"^(ami|img|image|snap)-[0-9a-z]+$", value, re.IGNORECASE):
        return False
    return value.lower() not in cloud_images.product_names()


def _supported_config_methods(iso_image):
    """
    Best-effort (SOURCE_IMAGE filename) -> (label, supported config_methods)
    lookup — see _IMAGE_CONFIG_METHOD_SUPPORT's sources above. Patterns are
    checked in order (most specific first: the versioned RHEL/CentOS 6/7
    patterns and the SLE Micro/Debian-nocloud patterns before their broader
    families' rules), first match wins. Returns None when nothing matches —
    an unrecognized image is left alone, never warned about.

    Also None for anything that is not an image file name: a provider image
    ID or a product name names an image built for that provider, which takes
    cloud-init whatever the same product's downloadable file takes. The SL
    Micro qcow2 is provisioned with Ignition and Combustion while the SL
    Micro AMI of the same version is provisioned with cloud-init, so
    matching a product name against this table would warn about the one
    method that does work there.
    """
    if not _is_image_file_name(iso_image):
        return None
    iso_lower = (iso_image or "").lower()
    for pattern, label, supported in _IMAGE_CONFIG_METHOD_SUPPORT:
        if re.search(pattern, iso_lower):
            return label, supported
    return None


def _addon_version_issues(definition, addon_entry, node_names, clu_type="", clu_rel=""):
    """
    Version-matrix warnings (libs/versions.py) for one addons[] entry: its config (the shared section with the entry's
    own overrides), installed on the kcluster `clu_type`/`clu_rel` ("" for a VM add-on) and running on `node_names`.
    """
    import versions
    from apps import addon_entry_name, addon_entry_overrides, load_plugin
    addon = addon_entry_name(addon_entry)
    matrix = load_plugin(addon).get("versions") or {}
    if not matrix:
        return []
    cfg = dict(definition.get(addon) or {}, **addon_entry_overrides(addon_entry))
    common_os = (definition.get("common") or {}).get("VM_OSVARIANT") or ""
    os_variants = [((definition.get("nodes") or {}).get(n) or {}).get("VM_OSVARIANT") or common_os for n in node_names]
    return versions.issues(matrix, cfg, clu_type=clu_type or "", clu_rel=clu_rel or "",
                           os_variants=[v for v in os_variants if v])


def _template_state(path):
    """
    Whether `path` is an existing file: True, False, or None when it cannot be told apart — a directory on the way is
    not readable by this user. Path.is_file() raises in that case, which must not abort a whole validation run.
    """
    try:
        return Path(path).is_file()
    except OSError:
        return None


# Fields the preflight checks itself, with context the schema cannot carry, so schema_validate.py leaves them to it
# and one bad value is reported once: backend and cloud_account against the installed backends and credential files,
# config_method and install_type as the effective value a node ends up with after common's default.
# subprocess.run() keyword arguments that capture stdout and stderr as text. Not capture_output=/text=, which need
# Python 3.7: the lab-builder CGI runs this library under the host's own python3, which can be 3.6.
_CAPTURE_TEXT = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "universal_newlines": True}

_PREFLIGHT_OWN_FIELDS = ("backend", "cloud_account", "config_method", "install_type")


# The lab definition's own sections: a placeholder in one of them is never an add-on's credential field.
_LAB_SECTIONS = {"common", "nodes", "disabled_nodes", "kclusters", "cluster", "pxe"}


def placeholder_warnings(definition) -> list:
    """
    One warning for each "??name" placeholder of `definition` (the ones primary.drop_placeholders() took out, and any
    still in it) that is not in a field an add-on marks as an external credential's: nothing supplies such a value, so
    it is read as unset. A credential field's placeholder is the add-on's own --validate business.
    """
    import apps
    import primary

    found = dict(getattr(definition, "placeholders", None) or {})
    found.update(primary.placeholder_paths(definition))
    marked = {}
    out = []
    for path, value in sorted(found.items(), key=lambda item: [str(p) for p in item[0]]):
        nested = len(path) == 6 and path[0] == "nodes" and path[2] == "addons"
        section = path[4] if nested else path[0] if len(path) == 2 else None
        if section and section not in _LAB_SECTIONS:
            if section not in marked:
                exe = apps.addon_installer(section)
                schema = apps.describe_many([exe]).get(os.path.realpath(exe)) if exe else None
                marked[section] = {f.get("name") for f in (schema or {}).get("fields") or [] if f.get("credential")}
            if path[-1] in marked[section]:
                continue
        out.append("{}: {!r} is a placeholder, not a value, and only an external credential's field is filled from "
                   "the credential store: it is read as unset, so the default or a generated value is used".format(
                       ".".join(str(p) for p in path), value))
    return out


def validate_lab_definition(definition, config, iso_loc, lab_setup_path, target_node=None,
                            vm_img_loc=None, issues_out=None, host_checks=True, read_credentials=True,
                            warn_unused_fields=True):
    """
    Preflight-validate an already loaded lab definition. Prints a full report of errors and warnings, and returns True when
    there are no errors. Warnings never block.

    Call it before setup_lab.py or setup_vm.py starts work. A KVM host is resolved for each node, as creation would do.

    Args:
        definition     : the lab definition, loaded by the caller with primary.load_definition(). It carries source_path, which
                         the preflight banner shows and which the per-addon --validate subprocesses read.
        config         : lab_creation.cfg as a dict (REMOTE_HOST, VIRT_SRV, KVM_HOSTS and so on). Used to resolve each node's host.
        iso_loc        : source image directory on the hypervisor (ISO_LOC). The path is the same on every KVM host.
        lab_setup_path : template tree on the automation VM (LAB_SETUP_PATH) for ignition, combustion, cloud-init and install_iso.
        target_node    : optional single VM hostname. Limits the per-node and per-kcluster checks to that node.
        vm_img_loc     : passed to select_kvm_host() when KVM_HOSTS lists more than one host, for resource probing.
        host_checks    : when False, every check that needs a KVM host or the network is skipped: SSH reachability of
                         "existing" nodes, the VM-name collision and resource probes on the host, the informational IP
                         ping, and the source-image checks. Only the definition's own contents are then validated, so
                         callers without SSH access to the hypervisors (the lab-builder's CGI) can validate a lab.
        read_credentials : when False, cloud accounts are never read or decrypted: an account is only looked for, and its
                         type is taken from its <type>-<account> file name. For a caller that may not read the credential
                         files and cannot ask for a passphrase (the lab-builder's public Validate).
        warn_unused_fields : when False, advice about fields the lab sets and this run does not read is left out. For a
                         caller running a definition the operator did not write (setup_lab.py --example), where the
                         advice names fields they cannot act on.

    The function validates the definition's contents and does not re-read the file. Empty collections are skipped, so an empty
    nodes object is not reported as an error.
    """
    issues = []
    counts = {"errors": 0, "warnings": 0}

    def err(msg):
        issues.append("  {}[ERROR]{} {}".format(_RED, _RESET, msg))
        counts["errors"] += 1

    def warn(msg):
        issues.append("  {}[WARN]{}  {}".format(_ORANGE, _RESET, msg))
        counts["warnings"] += 1

    if target_node:
        print("{}── Preflight: validating '{}' for node '{}' ──{}".format(
            _WHITE, definition.source_path, target_node, _RESET))
    else:
        print("{}── Preflight: validating '{}' ──{}".format(_WHITE, definition.source_path, _RESET))

    # ── 1. Required top-level sections ────────────────────────────────────────
    if "nodes" not in definition:
        err("Missing required section: 'nodes'")
    if "common" not in definition:
        err("Missing required section: 'common'")

    common = definition.get("common") or {}
    nodes = definition.get("nodes") or {}
    kclusters = definition.get("kclusters") or {}

    # Every value against the schema that declares it — type, enum, pattern and bounds (libs/schema_validate.py).
    import lab_schema_base
    import schema_validate
    for finding in schema_validate.definition_findings(definition, lab_schema_base.base_lab_schema(),
                                                       skip=_PREFLIGHT_OWN_FIELDS):
        report = err if finding.severity == "error" else warn
        report("{}: {}".format(finding.where, finding.message))

    # ── 2. common: required fields ────────────────────────────────────────────
    # common.SOURCE_IMAGE is only required when some node doesn't supply its own
    # override (nodes.<name>.SOURCE_IMAGE) — a lab where every node pins its own
    # image is valid and never needs a common default at all.
    def _image(cfg):
        return image_name(cfg)

    # A Harvester node on a KVM hypervisor is filled by Harvester's own installer and boots no base image.
    import harvester as _harvester
    from backends import HYPERVISOR_BACKEND_NAMES

    def _installs_itself(vm, cfg):
        backend = _jq_or(cfg.get("backend")) or _jq_or(common.get("backend"))
        account = _jq_or(cfg.get("cloud_account")) or _jq_or(common.get("cloud_account"))
        return bool(_harvester.cluster_of(definition, vm)) and _empty(account) and (
            _empty(backend) or backend in HYPERVISOR_BACKEND_NAMES)

    iso = _image(common)
    if _empty(iso):
        nodes_missing_iso = [
            n for n, cfg in (definition.get("nodes") or {}).items()
            if _empty(_image(cfg or {})) and not _installs_itself(n, cfg or {})
        ]
        if nodes_missing_iso:
            err("common.SOURCE_IMAGE is required (or set SOURCE_IMAGE per-node) — missing for: {}".format(
                ", ".join(sorted(nodes_missing_iso))))

    for req in ("VM_MEM", "VM_DSK", "VM_CPU"):
        if _empty(_jq_or(common.get(req))):
            err("common.{} is required".format(req))

    if _empty(_jq_or(common.get("mydomain"))):
        from primary import node_name_domain
        try:
            node_name_domain(definition)
        except ValueError as e:
            err(str(e))

    # ssh_authorized_keys: the schema check above covers each entry's shape and user name; this covers its key. A file
    # is looked for only with host_checks, since the web UI's CGI may not read where the keys are kept.
    import ssh_keys
    for where, cfg in [("common", common)] + [("nodes." + n, c or {}) for n, c in nodes.items()]:
        listed = cfg.get(ssh_keys.FIELD) if isinstance(cfg, dict) else None
        for i, entry in enumerate(listed if isinstance(listed, list) else []):
            key = entry if isinstance(entry, str) else (entry.get("key") if isinstance(entry, dict) else None)
            problem = ssh_keys.source_problem(key.strip(), check_files=host_checks) if isinstance(key, str) else ""
            if problem:
                err("{}.{}[{}]: {}".format(where, ssh_keys.FIELD, i, problem))

    from backends import BACKENDS, CLOUD_BACKEND_NAMES
    from primary import cloud_account_not_found, cloud_account_path, credentials_dirs, try_load_cloud_account
    common_backend = _jq_or(common.get("backend"))
    if not _empty(common_backend) and common_backend not in BACKENDS:
        err("common.backend '{}' is invalid — must be one of: {}".format(
            common_backend, ", ".join(sorted(BACKENDS))))

    # cloud_account (common or per-node): multiple cloud accounts, like KVM_HOSTS
    # for hypervisors. Validated per node below; the effective cloudtype is cached
    # here so section 6's libvirt-vs-cloud split can reuse it.
    node_account_cloudtype = {}

    def _account_type(acct_name):
        """
        (cloudtype, error, note) for cloud account `acct_name`. With read_credentials, its file is loaded, which
        decrypts it. Without (the lab-builder's public Validate, whose user may not read the files), the file is
        only looked for and the cloudtype is the <type> of its <type>-<account> name; a name not of that form gives
        a note rather than a type.
        """
        if read_credentials:
            data, e = try_load_cloud_account(acct_name, config=config)
            return (data or {}).get("CLOUDTYPE") or "", e, ""
        if cloud_account_path(acct_name, config) is None:
            if any(os.path.isdir(d) and not os.access(d, os.X_OK) for d in credentials_dirs(config)):
                return None, None, ("cloud_account '{}': the credential files are not visible to this user; log in "
                                    "to validate it with its credentials".format(acct_name))
            return None, cloud_account_not_found(acct_name, config), ""
        prefix = acct_name.split("-", 1)[0]
        if prefix in CLOUD_BACKEND_NAMES:
            return prefix, None, ""
        return None, None, ("cloud_account '{}': its type cannot be told from its name (<type>-<account>) and its "
                            "file is not read here; log in to validate it with its credentials".format(acct_name))

    def _account_cloudtype_for(node):
        """The cloudtype a node's cloud_account resolves to, or None. Errors are
        reported once, in the per-node loop below — this only returns the type."""
        if node in node_account_cloudtype:
            return node_account_cloudtype[node]
        acct_name = _jq_or((nodes.get(node) or {}).get("cloud_account")) or _jq_or(common.get("cloud_account"))
        ct = None
        if not _empty(acct_name):
            ct = _account_type(acct_name)[0] or None
        node_account_cloudtype[node] = ct
        return ct

    # ── 3. Per-node checks ─────────────────────────────────────────────────────
    seen_ips = set()
    _previewed_ips = set()
    seen_macs = set()
    kclusters_defined = set(kclusters.keys())

    nodes_to_check = [target_node] if target_node else list(nodes.keys())

    # Resolved lazily per node and cached — section 7 (image checks) reuses
    # the same resolution. A die() from resolve_kvm_host()/select_kvm_host()
    # (no host has enough resources, or bad config) is caught here rather
    # than aborting validation outright, so it can be reported as one more
    # preflight error alongside everything else.
    node_hosts = {}

    def resolved_host_for(node):
        if node not in node_hosts:
            try:
                node_hosts[node] = resolve_kvm_host(definition, node, config, vm_img_loc)
            except SystemExit:
                node_hosts[node] = (None, None)
        return node_hosts[node]

    cloud_nodes, managed_network_nodes = [], []

    for node in nodes_to_check:
        node_cfg = nodes.get(node) or {}
        myip = _jq_or(node_cfg.get("myip"))
        mymac = _jq_or(node_cfg.get("mymac"))
        kcluster = _jq_or(node_cfg.get("kcluster"))

        # A cloud-backend node's real IP is assigned by the provider at create time. myip is left empty for such a node in the
        # JSON, which is valid. Every other backend requires it.
        # cloud_account: validate the referenced account file. Its cloudtype replaces the backend field, which becomes optional.
        cloud_account = _jq_or(node_cfg.get("cloud_account")) or _jq_or(common.get("cloud_account"))
        account_cloudtype = None
        if not _empty(cloud_account):
            account_cloudtype, acct_err, acct_note = _account_type(cloud_account)
            if acct_err:
                err("nodes.{}: {}".format(node, acct_err))
            elif acct_note:
                warn("nodes.{}: {}".format(node, acct_note))
            else:
                if account_cloudtype not in CLOUD_BACKEND_NAMES:
                    err("nodes.{}: cloud_account '{}' has cloudtype '{}' — must be one of: {}".format(
                        node, cloud_account, account_cloudtype, ", ".join(sorted(CLOUD_BACKEND_NAMES))))
                explicit_backend = _jq_or(node_cfg.get("backend")) or common_backend
                if not _empty(explicit_backend) and explicit_backend != account_cloudtype:
                    err("nodes.{}: cloud_account '{}' is cloudtype '{}' but backend is set to '{}' "
                        "— remove the backend field or make them agree".format(
                            node, cloud_account, account_cloudtype, explicit_backend))
        node_account_cloudtype[node] = account_cloudtype or None

        node_backend_eff = (account_cloudtype or _jq_or(node_cfg.get("backend")) or common_backend
                            or _jq_or(config.get("BACKEND")) or "libvirt")
        is_cloud_node = node_backend_eff in CLOUD_BACKEND_NAMES
        (cloud_nodes if is_cloud_node else managed_network_nodes).append(node)

        if _empty(myip) and not is_cloud_node:
            # A lab may leave myip out and let the run allocate one from the network it already describes
            # (libs/ipalloc.py). The choice is deterministic, so the address named here is the one the run will
            # use. A node with no mygw and mymask of its own or in common has its network read from its hypervisor
            # by setup_lab.py before this runs; without host checks that is still to come.
            import ipalloc
            node_net = ipalloc.node_network(definition, node)
            would_get = (ipalloc.allocate(node, definition, used=_previewed_ips,
                                          mydomain=str(common.get("mydomain") or ""), probe=False)
                         if node_net else None)
            if would_get:
                # Each node's address is held against the next one's, as the run itself does by writing each
                # allocation into the definition before moving on.
                _previewed_ips.add(would_get)
                warn("nodes.{}: no 'myip' — {} will be allocated from {}".format(node, would_get, node_net))
            elif node_net is None and not host_checks:
                warn("nodes.{}: no 'myip' — its network is read from its hypervisor when the lab is created, and "
                     "an address allocated from it".format(node))
            elif node_net is None:
                err("nodes.{}: 'myip' is required — neither the lab ('mygw' and 'mymask') nor its hypervisor's "
                    "bridge gives a network to allocate one from".format(node))
            else:
                err("nodes.{}: 'myip' is required — no free address is left in {}".format(node, node_net))

        if not _empty(myip):
            if myip in seen_ips:
                err("nodes.{}: IP {} is already assigned to another node".format(node, myip))
            else:
                seen_ips.add(myip)

        if not _empty(mymac):
            mymac_l = str(mymac).lower()
            if mymac_l in seen_macs:
                err("nodes.{}: MAC {} is duplicated within this JSON".format(node, mymac))
            else:
                seen_macs.add(mymac_l)

        if not _empty(kcluster) and kcluster not in kclusters_defined:
            err("nodes.{}: references kcluster '{}' which is not defined in 'kclusters'".format(node, kcluster))

        node_backend = _jq_or(node_cfg.get("backend"))
        if not _empty(node_backend) and node_backend not in BACKENDS:
            err("nodes.{}: backend '{}' is invalid — must be one of: {}".format(
                node, node_backend, ", ".join(sorted(BACKENDS))))

        # A per-node config_method set to "" is an explicit value that selects Ignition and Combustion, so it overrides a
        # non-empty common value. Key presence is checked, because an empty value and an absent key must be told apart.
        if "config_method" in node_cfg:
            eff_config_method = _jq_or(node_cfg.get("config_method"))
        else:
            eff_config_method = _jq_or(common.get("config_method"))

        # config_method must be one of the values in scripts/lab_schema's enum. An unknown value, such as virt-customize typed
        # with a hyphen, matches no branch in create_vm(), so the VM is never defined. There is no error for that case.
        if not _empty(eff_config_method) and eff_config_method not in (
                "cloud-init", "virt_customize", "install_iso"):
            err("nodes.{}: config_method '{}' is invalid — must be one of: "
                "\"\" (Ignition+Combustion), cloud-init, virt_customize, install_iso".format(
                    node, eff_config_method))

        node_iso = _image(node_cfg)
        eff_iso = node_iso if not _empty(node_iso) else iso

        # A SOURCE_IMAGE that ends in .iso is an installer medium, not a bootable disk. Every config_method except install_iso copies
        # SOURCE_IMAGE and resizes it with qemu-img, which fails on ISO9660 content. This is an error. It replaces the softer
        # image-compatibility warning below, which would only repeat it.
        iso_is_installer_medium = not _empty(eff_iso) and str(eff_iso).lower().endswith(".iso")
        if iso_is_installer_medium and (eff_config_method or "") != "install_iso":
            err("nodes.{}: SOURCE_IMAGE '{}' is an installer ISO but config_method is '{}' — "
                "only config_method=\"install_iso\" boots an ISO directly (--cdrom + a fresh "
                "disk); every other config_method copies/resizes it as if it were an existing "
                "disk image and will fail.".format(
                    node, eff_iso, eff_config_method or "\"\" (Ignition+Combustion)"))

        # Only run the image/method compatibility check when config_method
        # itself is one of the known-valid values — an already-invalid value
        # (caught above) would otherwise also get a redundant "unsupported"
        # warning on top of the "invalid" error. Same reasoning for the
        # installer-ISO mismatch just above.
        cm_valid = (_empty(eff_config_method) or eff_config_method in (
            "cloud-init", "virt_customize", "install_iso")) and not (
                iso_is_installer_medium and (eff_config_method or "") != "install_iso")
        match = _supported_config_methods(eff_iso) if (cm_valid and not _empty(eff_iso)) else None
        if match:
            label, supported = match
            cm_norm = eff_config_method if not _empty(eff_config_method) else ""
            if cm_norm not in supported:
                warn("nodes.{}: config_method '{}' is likely unsupported on SOURCE_IMAGE '{}' "
                     "(detected as {}) — the vendor-documented/confirmed method(s) for this "
                     "image family are: {}. This is a best-effort filename heuristic, not a "
                     "guarantee — some images may genuinely differ from their family's norm.".format(
                         node, cm_norm or "\"\" (Ignition+Combustion)", eff_iso, label,
                         ", ".join(sorted(m or "\"\" (Ignition+Combustion)" for m in supported))))

        # Existing (pre-provisioned) nodes are never created/destroyed by
        # this tool, so hypervisor-existence and image checks don't apply —
        # the only thing that matters is that the host is actually reachable.
        # See targets.py's module docstring for why "existing" covers both
        # baremetal and an already-running VM this tool didn't create.
        from targets import is_existing_node, check_ssh_only_reachability
        if is_existing_node(node_cfg):
            if host_checks and not _empty(myip) and not check_ssh_only_reachability(node):
                err("nodes.{}: marked \"existing\" but not reachable via SSH".format(node))
            continue

        # Hypervisor: VM name must not already exist on the host it would be
        # (re)created on. A cloud node has no KVM host: its VM is identified in the provider's own account, so
        # asking a hypervisor about it says nothing, and a name that an earlier libvirt lab left on that
        # hypervisor is not this node and must not be reported as it.
        node_host, node_virt_srv = (None, None) if (is_cloud_node or not host_checks) else resolved_host_for(node)
        if node_virt_srv:
            dominfo = run_libvirt_tool(
                "virsh", node_host, node_virt_srv, ["dominfo", node],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if dominfo.returncode == 0:
                warn("nodes.{}: a VM with this name already exists on KVM host '{}' "
                     "(will be destroyed and recreated)".format(node, node_host))

        # An address the lab states itself is held against the same things ipalloc.allocate() rules out for an
        # address it picks. The allocator refuses them outright; an address named by hand used to be trusted on the
        # grounds that the lab knows better, which is how two labs come to claim one address and the second one
        # takes the first one's name down with it. Not for a cloud node: its address comes from the provider at
        # create time, so any address in the JSON is not the one this node will have.
        if host_checks and not is_cloud_node and not _empty(myip):
            import ipalloc
            myip_s = str(myip)
            mydomain_s = str(common.get("mydomain") or "")
            # What the lab DNS already holds for THIS node. A rerun over an existing lab finds every node at its
            # own address, answering its own ping, which is not a clash with anything.
            own = ipalloc.dns_address(node, mydomain_s) if mydomain_s else ""
            holder = "" if myip_s == own else ipalloc.dns_name_at(myip_s, mydomain_s)
            if myip_s in ipalloc.local_ips():
                err("nodes.{}: IP {} is this automation node's own address — the node would take the address "
                    "every other node reaches DNS and the provisioning files on".format(node, myip_s))
            elif holder:
                err("nodes.{}: IP {} already has a DNS record under the name '{}' in '{}' — creating this node "
                    "would point that name at the wrong host. Give this node another address, or remove the "
                    "other record (destroy_vm.py, or dns_sync.py --prune)".format(
                        node, myip_s, holder, mydomain_s))
            elif myip_s != own and ipalloc.answers_ping(myip_s):
                warn("nodes.{}: IP {} is currently responding to ping — something may already be using it".format(
                    node, myip_s))

    # ── 4. kcluster checks ─────────────────────────────────────────────────────
    if target_node:
        node_kcluster = _jq_or((nodes.get(target_node) or {}).get("kcluster"))
        clusters_to_check = [] if _empty(node_kcluster) else [node_kcluster]
    else:
        clusters_to_check = list(kclusters.keys())

    for clu in clusters_to_check:
        clu_cfg = kclusters.get(clu) or {}
        ctype = _jq_or(clu_cfg.get("clu_type"))
        crel = _jq_or(clu_cfg.get("clu_rel"))
        cdomain = _jq_or(clu_cfg.get("mydomain")) or _jq_or(common.get("mydomain"))

        if _empty(ctype):
            err("kclusters.{}: 'clu_type' is required (rke2, k3s or harvester)".format(clu))
        if _empty(crel):
            err("kclusters.{}: 'clu_rel' is required (e.g. stable)".format(clu))
        if _empty(cdomain):
            err("kclusters.{}: 'mydomain' is required, here or in common".format(clu))

        from apps import addon_entry_name
        for addon_entry in clu_cfg.get("addons") or []:
            addon = addon_entry_name(addon_entry)
            from apps import addon_installer
            if addon_installer(addon) is None:
                err("kclusters.{}: addon '{}' — script 'install_{}' not found".format(clu, addon, addon))
                continue
            from apps import load_plugin, requirement_issue
            from targets import TARGET_CONTAINER
            import k8s as _k8s
            try:
                # An unknown clu_ingress/clu_storage value is reported by the schema check rather than from here,
                # where it would abort the whole preflight instead of being catalogued with everything else.
                provides = _k8s.cluster_provides(definition, clu)
            except SystemExit:
                provides = None
            issue = requirement_issue(load_plugin(addon), TARGET_CONTAINER, clu_type=ctype, provides=provides)
            if issue:
                err("kclusters.{}: addon '{}' {}".format(clu, addon, issue))
            members = [n for n, c in nodes.items() if (c or {}).get("kcluster") == clu]
            for w in _addon_version_issues(definition, addon_entry, members, ctype, crel):
                warn("kclusters.{}: addon '{}' {}".format(clu, addon, w))

    # common.mygw/mymask/mydns describe a network this toolkit addresses nodes on itself. A cloud provider assigns
    # the addresses instead, and the lab's own zone is served by the cloud DNS VM of each site, so no node of an
    # all-cloud lab reads them. Said only when the lab sets one and no node still on libvirt or Harvester uses them.
    if warn_unused_fields and cloud_nodes and not managed_network_nodes:
        unused = [f for f in ("mygw", "mymask", "mydns") if not _empty(_jq_or(common.get(f)))]
        if unused:
            warn("common: {} not read by this lab — every node is on a cloud backend, where the provider assigns "
                 "the addresses and each site's cloud DNS VM serves the zone. 'mydomain' is used.".format(
                     ", ".join("'{}'".format(f) for f in unused)))

    # Harvester clusters: what each node's backend needs to install it; see libs/harvester.py.
    import harvester
    from backends import effective_backend_name
    for problem in harvester.problems(definition, lambda vm: effective_backend_name(definition, config, vm)):
        err(problem)
    from backends import (arch_problems, data_disk_problems, disk_class_warnings, gpu_problems, location_problems,
                          nested_virtualization_problems)
    gpu_errors, gpu_warnings = gpu_problems(definition, config, nodes_to_check)
    for problem in (nested_virtualization_problems(definition, config, nodes_to_check)
                    + location_problems(definition, config, nodes_to_check)
                    + arch_problems(definition, config, nodes_to_check) + gpu_errors
                    + data_disk_problems(definition, config, nodes_to_check)):
        err(problem)
    for warning in gpu_warnings + disk_class_warnings(definition, config, nodes_to_check):
        warn(warning)

    # Per-VM addon scripts must also be present
    for node in nodes_to_check:
        node_cfg = nodes.get(node) or {}
        from apps import addon_entry_name
        for addon_entry in node_cfg.get("addons") or []:
            addon = addon_entry_name(addon_entry)
            from apps import addon_installer
            if addon_installer(addon) is None:
                err("nodes.{}: addon '{}' — script 'install_{}' not found".format(node, addon, addon))
                continue
            from apps import load_plugin, requirement_issue
            from targets import node_kind
            issue = requirement_issue(load_plugin(addon), node_kind(definition, node))
            if issue:
                err("nodes.{}: addon '{}' {}".format(node, addon, issue))
            for w in _addon_version_issues(definition, addon_entry, [node]):
                warn("nodes.{}: addon '{}' {}".format(node, addon, w))

    # ── 4c. The documented hardware minimums of what each node runs (libs/sizing.py) ──
    # A warning, never an error: a lab is free to run a product on less than its own documentation asks for, and
    # plenty of demo labs do. Nothing else in this preflight would say so, though, and the failure it leads to
    # arrives much later as a pod that will not schedule or a server that is killed for memory.
    import sizing
    from apps import addon_entry_name as _addon_name
    for node in nodes_to_check:
        node_cfg = nodes.get(node) or {}
        clu = _jq_or(node_cfg.get("kcluster"))
        clu_cfg = (kclusters.get(clu) or {}) if not _empty(clu) else {}
        products = []
        ctype = _jq_or(clu_cfg.get("clu_type"))
        # An agent is the one role either Kubernetes distribution documents on its own.
        if ctype == "k3s" and str(_jq_or(node_cfg.get("INSTALL_RKE2_TYPE")) or "").lower() == "agent":
            ctype = "k3s-agent"
        if sizing.known(ctype):
            products.append(ctype)
        for entry in list(clu_cfg.get("addons") or []) + list(node_cfg.get("addons") or []):
            name = _addon_name(entry)
            if sizing.known(name) and name not in products:
                products.append(name)
        if not products:
            continue
        wanted = sizing.combined(products)
        running = ", ".join(title for title, _note, _source in sizing.notes(products))
        for key, field in sizing.FIELDS:
            have = str(node_cfg.get(field, common.get(field, "")) or "").strip()
            if not have.isdigit() or int(have) >= wanted[key]:
                continue
            title, source = sizing.binding(products, key)
            warn("nodes.{}.{} is {} but {} asks for at least {} on a node running {}{}".format(
                node, field, have, title, wanted[key], running,
                " — see {}".format(source) if source else ""))

    # ── 5. Per-addon field validation — delegate to each install script ───────
    # Each install_* script supports --validate <json> and exits non-zero
    # with [ERROR] lines if its own fields are invalid or missing.
    from apps import addon_entry_name
    if target_node:
        node_kcluster = _jq_or((nodes.get(target_node) or {}).get("kcluster"))
        addon_list = list((nodes.get(target_node) or {}).get("addons") or [])
        if not _empty(node_kcluster):
            addon_list += list((kclusters.get(node_kcluster) or {}).get("addons") or [])
    else:
        addon_list = []
        for clu_cfg in kclusters.values():
            addon_list += list((clu_cfg or {}).get("addons") or [])
        for node_cfg in nodes.values():
            addon_list += list((node_cfg or {}).get("addons") or [])
    all_addons = sorted(set(addon_entry_name(e) for e in addon_list))

    from apps import addon_installer
    for addon in all_addons:
        exe = addon_installer(addon)
        if not exe:
            continue
        result = subprocess.run([exe, "--validate", str(definition.source_path)], **_CAPTURE_TEXT)
        if result.returncode != 0:
            combined = (result.stdout or "") + (result.stderr or "")
            # [WARNING] lines are version-matrix warnings, reported by section 4 with their placement.
            for line in combined.splitlines():
                if not line.startswith("[WARNING]"):
                    err("addon '{}': {}".format(addon, re.sub(r"^\[ERROR\]\s*", "", line)))

    # ── 5a. "??name" placeholders outside a credential field ──────────────────
    for line in placeholder_warnings(definition):
        warn(line)

    # ── 5b. Base image downloads (a URL in SOURCE_IMAGE) ──────────────────────
    for label, cfg in [("common", common)] + [("nodes.{}".format(n), nodes.get(n) or {}) for n in nodes_to_check]:
        source = image_source(cfg)
        if source:
            image, url, sha256, sha256_url = source
            for issue in image_source_issues(label, image or iso, url, sha256, sha256_url):
                err(issue)
    downloadable = {req[1] for req in image_download_requests(definition)}

    # ── 6. Hypervisor: source image exists ────────────────────────────────────
    # Skipped without host_checks: each of these reads the KVM host over SSH.
    if host_checks:
        # Per-node/per-host: with multiple KVM hosts a node's image needs to
        # exist on the specific host it resolves to (ISO_LOC is the same path on
        # every host by design, but the file itself only needs to be there via
        # setup_kvm_node's storage-sharing step — checked per host, not assumed).
        if _empty(iso_loc):
            err("ISO_LOC is not set — check /etc/lab_creation.defaults")

        hv_ssh_ok = {}  # host -> bool, cached so each distinct host is only SSH-tested once

        def hv_reachable(host):
            if host not in hv_ssh_ok:
                ssh_test = subprocess.run(
                    ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                     "-o", "ConnectTimeout=5", "-q", "root@{}".format(host), "echo ok"],
                    **_CAPTURE_TEXT,
                )
                ok = (ssh_test.stdout or "").strip() == "ok"
                if not ok:
                    err("Cannot reach KVM host '{}' via SSH — image checks skipped ({})".format(
                        host, ((ssh_test.stdout or "") + (ssh_test.stderr or "")).strip()))
                hv_ssh_ok[host] = ok
            return hv_ssh_ok[host]

        def check_image_on_hv(img, label, host, arch=""):
            if _empty(img) or _empty(iso_loc) or not host or not hv_reachable(host):
                return
            product = img
            img, is_pattern = kvm_image_file(img, arch)
            # A pattern is left unquoted for the host's shell to expand; it holds file-name characters only.
            probe = "ls {}/{} >/dev/null 2>&1".format(shlex.quote(iso_loc), img) if is_pattern \
                else "test -f '{}/{}'".format(iso_loc, img)
            test = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                 "-o", "ConnectTimeout=5", "-q", "root@{}".format(host), probe],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if test.returncode != 0 and is_pattern:
                import image_catalogue
                found = image_catalogue.kvm_image(product, arch or "x86_64")
                if found.index:
                    warn("{}: no image of '{}' yet at {}:{} — setup_lab.py downloads the newest from {}".format(
                        label, product, host, iso_loc, found.index))
                    return
                err("{}: no image of '{}' at {}:{} — put a file named like {} there (from {})".format(
                    label, product, host, iso_loc, img, found.obtain or "its vendor"))
                return
            if test.returncode != 0 and img in downloadable:
                warn("{}: image '{}' not yet at {}:{}/{} — setup_lab.py downloads it".format(
                    label, img, host, iso_loc, img))
                return
            if test.returncode != 0:
                avail_proc = subprocess.run(
                    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-q",
                     "root@{}".format(host),
                     "ls '{}/'*.qcow2 2>/dev/null | xargs -n1 basename".format(iso_loc)],
                    **_CAPTURE_TEXT,
                )
                avail = "  ".join((avail_proc.stdout or "").splitlines()[:10])
                suffix = " — available: {}".format(avail) if avail else ""
                err("{}: image '{}' not found at {}:{}/{}{}".format(label, img, host, iso_loc, img, suffix))

        from targets import is_existing_node as _is_existing_node

        def _uses_libvirt(node):
            # The SOURCE_IMAGE existence check applies only to libvirt backends, which use the hypervisor's ISO_LOC. Other backends
            # resolve images by name in their own environment, so the check is skipped for them.
            if _account_cloudtype_for(node):
                return False  # a cloud_account always means a cloud backend
            node_backend = _jq_or((nodes.get(node) or {}).get("backend")) or _jq_or(common.get("backend"))
            return _empty(node_backend) or node_backend in HYPERVISOR_BACKEND_NAMES

        created_nodes_to_check = [n for n in nodes_to_check if not _is_existing_node(nodes.get(n) or {})]
        libvirt_nodes_to_check = [n for n in created_nodes_to_check if _uses_libvirt(n)]

        if not _empty(iso_loc):
            hosts_used = {resolved_host_for(node)[0] for node in libvirt_nodes_to_check} - {None}
            if hosts_used:
                for host in hosts_used:
                    check_image_on_hv(iso, "common.SOURCE_IMAGE", host, common.get("VM_ARCH") or "")
            for node in libvirt_nodes_to_check:
                node_host, _ = resolved_host_for(node)
                node_iso = _image(nodes.get(node) or {})
                if not _empty(node_iso):
                    check_image_on_hv(node_iso, "nodes.{}.SOURCE_IMAGE".format(node), node_host,
                                      (nodes.get(node) or {}).get("VM_ARCH") or common.get("VM_ARCH") or "")

        # ── 6b. Hypervisor: VM_DSK must not be smaller than the source image ──────
        # `qemu-img resize` (run at copy time by every non-install_iso config_method)
        # fails outright if asked to shrink an image below its own virtual size —
        # qemu-img reports "Use the --shrink option to perform a shrink operation." as a hard
        # provisioning error for a node with a too-small VM_DSK.
        # Rather than let that surface mid-run, detect it here: bump the node's
        # VM_DSK up to the image's real virtual size (in memory only — the on-disk
        # lab file is untouched) and record a warning so the summary shows it.
        def check_min_disk_for_node(node):
            node_cfg = nodes.get(node) or {}
            img = _image(node_cfg) or iso
            host, _ = resolved_host_for(node)
            if _empty(img) or _empty(iso_loc) or not host or not hv_reachable(host):
                return
            try:
                req_gib = int(str(node_cfg.get("VM_DSK", common.get("VM_DSK", "")) or "").strip())
            except (TypeError, ValueError):
                return  # missing/invalid VM_DSK is already an [ERROR] from section 2
            info = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                 "-o", "ConnectTimeout=5", "-q", "root@{}".format(host),
                 "qemu-img info --output=json '{}/{}'".format(iso_loc, img)],
                **_CAPTURE_TEXT,
            )
            if info.returncode != 0:
                return  # can't introspect it (no qemu-img, odd format) — best-effort only
            try:
                vsize = int(json.loads(info.stdout).get("virtual-size", 0))
            except (ValueError, TypeError, AttributeError):
                return
            if vsize <= 0:
                return
            img_gib = int(math.ceil(vsize / (1024 ** 3)))
            if req_gib < img_gib:
                warn("nodes.{}.VM_DSK is {} GiB but its source image '{}' is {} GiB — "
                     "raising VM_DSK to {} GiB (a smaller disk would fail at qemu-img resize)".format(
                         node, req_gib, img, img_gib, img_gib))
                if isinstance(nodes.get(node), dict):
                    nodes[node]["VM_DSK"] = str(img_gib)

        if not _empty(iso_loc):
            for node in libvirt_nodes_to_check:
                check_min_disk_for_node(node)

    # ── 7. Local: provisioning templates ──────────────────────────────────────
    # Only check the config methods actually used in this definition
    needs_ign_cmb = False
    needs_cloud_init = False
    needs_install_iso = False
    for node_cfg in nodes.values():
        cm = _jq_or((node_cfg or {}).get("config_method"))
        if _empty(cm):
            cm = _jq_or(common.get("config_method"))
        if cm == "cloud-init":
            needs_cloud_init = True
        elif cm == "install_iso":
            needs_install_iso = True
        elif cm in ("virt_customize", "iso-cloud-init", "netboot", "kernel_iso"):
            pass
        else:
            needs_ign_cmb = True

    if needs_ign_cmb:
        for _name, _tpl in (("Ignition", "{}/ignition/template".format(lab_setup_path)),
                            ("Combustion", "{}/combustion/template".format(lab_setup_path))):
            _state = _template_state(_tpl)
            if _state is None:
                warn("{} template {} is not readable by this user — not checked".format(_name, _tpl))
            elif not _state:
                err("{} template not found: {}".format(_name, _tpl))

    if needs_cloud_init:
        for tpl in ("user-data", "network-config", "meta-data"):
            _tpl = "{}/cloud-init/template_{}".format(lab_setup_path, tpl)
            _state = _template_state(_tpl)
            if _state is None:
                warn("cloud-init template {} is not readable by this user — not checked".format(_tpl))
            elif not _state:
                err("cloud-init template not found: {}".format(_tpl))

    if needs_install_iso:
        itype = _jq_or(common.get("install_type"))
        if not _empty(itype) and itype not in ("autoyast", "kickstart", "preseed", "autoinstall"):
            err("common.install_type '{}' is invalid — must be: autoyast, kickstart, preseed, or autoinstall".format(itype))
        eff_itype = resolve_install_type("" if _empty(itype) else itype, iso)
        _tpl = "{}/install_iso/template_{}".format(lab_setup_path, eff_itype)
        _state = _template_state(_tpl)
        if _state is None:
            warn("install_iso template {} is not readable by this user — not checked".format(_tpl))
        elif not _state:
            err("install_iso template not found: {}".format(_tpl))

    # ── Report ─────────────────────────────────────────────────────────────────
    if issues:
        print("\n".join(issues))

    # Hand the raw issue lines back to a caller that wants to re-surface them
    # later (setup_lab.py folds these into its end-of-run summary).
    if issues_out is not None:
        issues_out.extend(issues)

    if counts["errors"] > 0:
        print("{}✗ Preflight FAILED{} — {} error(s), {} warning(s). Fix the above before proceeding.".format(
            _RED, _RESET, counts["errors"], counts["warnings"]))
        return False
    else:
        print("{}✓ Preflight passed{} — 0 errors, {} warning(s).".format(_GREEN, _RESET, counts["warnings"]))
        return True


# ── MAC address handling ────────────────────────────────────────────────────

def _generate_unused_mac(used_macs, vm_name=""):
    """
    A locally-administered unicast MAC not present in used_macs (an iterable of lower-case MAC strings). Mirrors
    _generate_unused_mac (bash).

    With `vm_name`, the address is derived from that name instead of being drawn at random, so a lab that does not
    write its MACs down resolves to the same ones on every run and keeps its DHCP reservations and its PXE entries
    (libs/ipalloc.py does the same for addresses). A collision walks to the next address derived from the same name
    rather than falling back to chance, so the answer stays reproducible.

    NOTE: the random path uses Python's random module rather than bash's $RANDOM — different PRNG, but the same
    algorithm (byte0 = random & 0xFC | 0x02, bytes 1-5 uniform random) and the same guarantee (result not in
    used_macs). Bit-exact output parity between bash and python runs was never possible here since they use
    unrelated PRNGs; functional parity (a valid, unused, locally-administered MAC) is what's preserved.
    """
    used = set(used_macs)
    if vm_name:
        for attempt in range(256):
            digest = hashlib.sha256("{}#{}".format(vm_name, attempt).encode("utf-8")).digest()
            candidate = "{:02x}:{:02x}:{:02x}:{:02x}:{:02x}:{:02x}".format(
                (digest[0] & 0xFC) | 0x02, digest[1], digest[2], digest[3], digest[4], digest[5])
            if candidate not in used:
                return candidate
    while True:
        b0 = "{:02x}".format((random.randint(0, 255) & 0xFC) | 0x02)
        candidate = "{}:{:02x}:{:02x}:{:02x}:{:02x}:{:02x}".format(
            b0, random.randint(0, 255), random.randint(0, 255),
            random.randint(0, 255), random.randint(0, 255), random.randint(0, 255),
        )
        if candidate not in used:
            return candidate


# ── SSH helpers ───────────────────────────────────────────────────────────────

# ConnectTimeout bounds how long a host that does not answer costs. Without it the connect waits for the TCP
# default, around two minutes, and a step that touches several hosts in a loop, such as writing a DNS record
# to every master, stalls for that long per host per record. It bounds reaching the host, not the command,
# so a long-running remote command is unaffected. Same value as the preflight's own probes.
# LogLevel=ERROR rather than -q: it hides host-key notices and login banners but keeps ssh's own errors
# ("Could not resolve hostname", "Permission denied"), which -q would also hide. Debug drops it (_ssh_opts()).
_SSH_BASE = ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR"]


def node_commands(definition: dict, vm_name: str, phase: str) -> list:
    """
    The commands a VM runs for `phase` ("pre" or "post"): its own pre_commands/post_commands, else common's. A node
    that declares the field replaces common's list rather than adding to it, so a VM can also opt out with [].
    """
    key = "{}_commands".format(phase)
    node_cfg = (definition.get("nodes") or {}).get(vm_name) or {}
    commands = node_cfg[key] if key in node_cfg else (definition.get("common") or {}).get(key)
    if _empty(commands):
        return []
    if isinstance(commands, str):
        return [commands]
    return [str(c) for c in commands if not _empty(c)]


def run_node_commands(definition: dict, vm_name: str, phase: str) -> list:
    """
    Run `vm_name`'s commands for `phase` on the VM itself, over SSH as root, in the order they are declared. Each
    command's own output is shown. Returns one message per command that failed; an empty list when all of them
    succeeded or there are none. A failure does not stop the commands after it: a lab author sees every one that
    needs fixing in a single run.
    """
    commands = node_commands(definition, vm_name, phase)
    if not commands:
        return []
    # The same precedence check_ssh_conn() is given: a cloud node is reached at the address its provider assigned,
    # not at a name whose resolution depends on this host serving the lab's domain.
    ssh_target = ((definition.get("nodes") or {}).get(vm_name) or {}).get("myip") or vm_name
    log("Running {} \"{}{}_commands{}\" on \"{}{}{}\"".format(
        len(commands), _RED, phase, _RESET, _RED, vm_name, _RESET))
    failures = []
    global _level
    _level += 1
    try:
        for command in commands:
            try:
                ssh_run(ssh_target, command)
            except RuntimeError as exc:
                message = "{}_commands on '{}': '{}' failed: {}".format(phase, vm_name, command, exc)
                error(message)
                failures.append(message)
    finally:
        _level -= 1
    return failures


def ssh_run(hostname, cmd, check=True, input_text=None, capture=False, user="root"):
    """
    Run a shell command on a remote host over SSH, as root by default.

    Args:
        hostname   : target host (IP or FQDN).
        cmd        : shell command string to run remotely.
        check      : raise RuntimeError on a non-zero exit code.
        input_text : text sent to the remote command's stdin.
        capture    : if True, capture stdout and stderr instead of streaming them.
        user       : remote SSH user. Override it when the target does not allow root login, for example Harvester's "rancher"
                     user, because Harvester disables root SSH by default.

    Returns:
        subprocess.CompletedProcess
    """
    args = _ssh_opts(_SSH_BASE) + ["{}@{}".format(user, hostname), cmd]

    # Quiet-by-default: when the caller isn't explicitly capturing and debug is
    # off, capture the output internally and only print it if the command fails
    # or looks like it emitted a warning/error. debug on -> stream live.
    # A caller that passes capture=True is unaffected (it reads .stdout itself).
    quiet = (not capture) and (not _DEBUG)
    result = subprocess.run(
        args,
        universal_newlines=True,
        input=input_text,
        stdout=subprocess.PIPE if (capture or quiet) else None,
        stderr=subprocess.STDOUT if quiet else (subprocess.PIPE if capture else None),
    )
    if quiet:
        out = (result.stdout or "").rstrip()
        if out and (result.returncode != 0 or _looks_noisy(out)):
            print(out)
    if check and result.returncode != 0:
        msg = "SSH command failed (rc={}) on {}:\n  {}".format(result.returncode, hostname, cmd)
        if result.returncode == SSH_NO_CONNECTION:
            msg += "\n  rc=255: ssh could not connect (name resolution, network, authentication or host key), " \
                   "or the remote command itself exited 255"
            if capture and (result.stderr or "").strip():
                msg += "\n  ssh: {}".format(result.stderr.strip())
        raise RuntimeError(msg)
    return result


def ssh_output(hostname, cmd):
    """Run a command on a remote host and return stripped stdout."""
    return ssh_run(hostname, cmd, capture=True).stdout.strip()


def detect_os(hostname):
    """
    Detect the remote OS family/version from /etc/os-release. Shared by every
    OS-native addon installer (install_postgresql, install_mariadb, ...)
    that has to branch on distro to pick a package manager — promoted here
    from install_postgresql's own former private pg_detect_os() once a
    second addon needed the identical logic.
    """
    raw = ssh_run(hostname, "source /etc/os-release 2>/dev/null && "
                  "printf '%s|%s|%s' \"${ID}\" \"${VERSION_ID}\" \"${ID_LIKE:-}\"",
                  capture=True).stdout
    parts = raw.split("|")
    os_id = parts[0] if len(parts) > 0 else ""
    os_ver_id = parts[1] if len(parts) > 1 else ""
    os_like = parts[2] if len(parts) > 2 else ""
    os_ver_major = os_ver_id.split(".")[0] if os_ver_id else ""
    print("# Detected remote OS on {}: id={} version={} like={}".format(hostname, os_id, os_ver_id, os_like))
    return {"id": os_id, "ver_id": os_ver_id, "like": os_like, "ver_major": os_ver_major}


def ensure_centos7_vault_repos(hostname):
    """
    CentOS 7 reached end-of-life in June 2024 and its mirrorlist infrastructure
    (mirrorlist.centos.org) was decommissioned along with it — every stock CentOS 7 repo file still
    points there, so a plain `yum install` now fails outright on ANY CentOS 7 system anywhere, not
    just this lab's: "Could not resolve host: mirrorlist.centos.org". This repoints the base/updates/
    extras repos at vault.centos.org (CentOS's own permanent EOL archive) instead — the standard,
    widely-documented fix for a CentOS 7 box post-EOL. No-op on anything that isn't CentOS 7, and
    idempotent (skips a repo file that's already pointed at the vault).

    Found live 2026-11-06: luna's client-registration bootstrap failed every single attempt with
    exactly this error — a permanent external fact the bootstrap script's own retries can never work
    around, so this runs once, ahead of it, instead.
    """
    os_info = detect_os(hostname)
    if os_info.get("id") != "centos" or os_info.get("ver_major") != "7":
        return True
    cmd = (
        "set -e\n"
        "grep -ql vault.centos.org /etc/yum.repos.d/CentOS-Base.repo 2>/dev/null && exit 0\n"
        "sed -i 's/^mirrorlist=/#mirrorlist=/; s/^#baseurl=http:\\/\\/mirror\\.centos\\.org/baseurl=http:\\/\\/vault.centos.org/' "
        "/etc/yum.repos.d/CentOS-*.repo\n"
        "yum clean all >/dev/null 2>&1 || true\n"
    )
    r = ssh_run(hostname, cmd, capture=True, check=False)
    if r.returncode != 0:
        warn("ensure_centos7_vault_repos: could not repoint '{}' at vault.centos.org: {}".format(
            hostname, (r.stderr or r.stdout or "").strip()))
        return False
    log("- '{}' is CentOS 7 (EOL) — repointed its repos at vault.centos.org".format(hostname))
    return True


def ensure_swap(hostname, min_total_mb=2048, swap_mb=1024):
    """
    Idempotently ensure `hostname` has at least `min_total_mb` of RAM+swap combined, adding a
    `swap_mb` swapfile at /var/lab-in-a-box-swapfile if it doesn't already. Never shrinks or
    touches existing swap; a no-op when the node already clears the threshold.

    Found live 2026-11-06: phobos (RHEL 9, common.VM_MEM's default 1024 MB, no override) got its
    `yum install` OOM-killed mid client-registration bootstrap every single attempt — confirmed via
    dmesg ("Out of memory: Killed process ... (yum)") — not a repo/subscription problem, despite a
    misleading "not registered with an entitlement server" line earlier in the same output. yum/dnf's
    dependency resolution is memory-hungry enough that a small cloud instance's bare RAM isn't
    enough; adding swap fixes it without resizing the instance (no stop/start, no AWS API call, no
    data at risk) or touching common.VM_MEM for every other node in the lab.

    Best effort: warns and returns False on any failure (e.g. a read-only root filesystem with no
    writable place for a swapfile) rather than dying — a registration step that already has its own
    retry logic should get a chance to fail on its own, more specific error instead of being masked
    by this safety net's.
    """
    mem_kb = ssh_run(hostname,
                      "awk '/^(MemTotal|SwapTotal):/{sum+=$2} END{print sum+0}' /proc/meminfo",
                      capture=True, check=False).stdout.strip()
    try:
        total_mb = int(mem_kb) // 1024
    except ValueError:
        warn("ensure_swap: could not read /proc/meminfo on '{}' — leaving swap as is".format(hostname))
        return False
    if total_mb >= min_total_mb:
        return True

    swapfile = "/var/lab-in-a-box-swapfile"
    log("- '{}' has only {} MiB RAM+swap (< {}) — ensuring a {} MiB swapfile".format(
        hostname, total_mb, min_total_mb, swap_mb))
    # dd, never fallocate: fallocate can leave holes that some kernel/filesystem combinations refuse
    # with "swapon: Invalid argument" (confirmed live on CentOS 7) — dd always writes real, contiguous
    # zeroed blocks, so swapon never rejects it. The "is it already active" check runs FIRST and on
    # its own, separate from the "is the file any good" probe below: swapon on an ALREADY-ACTIVE file
    # also fails (EBUSY, "device or resource busy"), same as it does on a bad one — telling those two
    # apart by swapon's exit code alone made this remove a swapfile that was actively in use
    # (confirmed live: "rm: cannot remove ...: Operation not permitted", rhel9), so "already active"
    # must be ruled out before a failed swapon is ever taken to mean "bad file, recreate it".
    cmd = (
        "set -e\n"
        "swapon --show=NAME --noheadings | grep -qxF {swapfile} && exit 0\n"
        "if test -f {swapfile} && ! swapon {swapfile} 2>/dev/null; then rm -f {swapfile}; fi\n"
        "swapon --show=NAME --noheadings | grep -qxF {swapfile} && exit 0\n"
        "dd if=/dev/zero of={swapfile} bs=1M count={swap_mb} status=none\n"
        "chmod 600 {swapfile}\n"
        "mkswap {swapfile} >/dev/null\n"
        "swapon {swapfile}\n"
        "grep -qF {swapfile} /etc/fstab || echo '{swapfile} none swap sw 0 0' >> /etc/fstab\n"
    ).format(swapfile=swapfile, swap_mb=int(swap_mb))
    r = ssh_run(hostname, cmd, capture=True, check=False)
    if r.returncode != 0:
        warn("ensure_swap: could not add a swapfile on '{}': {}".format(
            hostname, (r.stderr or r.stdout or "").strip()))
        return False
    return True


def scp_to(hostname, local_path, remote_path, user="root"):
    """
    Copies a local file to a remote host via real scp — binary-safe, unlike
    ssh_run()'s own input_text (that path runs subprocess.run with
    universal_newlines=True, which would corrupt a binary file such as an
    RPM). Same connection options as _SSH_BASE, so it behaves identically
    re: host-key handling. Returns the CompletedProcess; caller checks
    returncode (no `check` param here — every current caller wants to
    handle a transfer failure with its own message, not a generic one).
    """
    args = _ssh_opts(["scp", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=5",
                      "-o", "LogLevel=ERROR"]) + [
        local_path, "{}@{}:{}".format(user, hostname, remote_path)]
    return subprocess.run(args, **_CAPTURE_TEXT)


def purge_known_host(*names):
    """
    Remove stale SSH host-key entries for the given hostnames or IPs from this user's known_hosts, before the first connection
    to a newly created VM. Lab IPs are reused across VMs. With StrictHostKeyChecking=accept-new, ssh still refuses a new VM whose
    address was held by another VM before, so the old entry must be removed first.

    Best effort. A name with no entry is a silent no-op, and the function never raises.
    """
    known_hosts = str(Path.home() / ".ssh" / "known_hosts")
    for name in names:
        if not name:
            continue
        subprocess.run(["ssh-keygen", "-f", known_hosts, "-R", name],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def _has_local_binary(binary):
    """Thin shutil.which() wrapper so tests can force run_libvirt_tool()'s
    local-vs-SSH-fallback branch deterministically (patch this one name)
    instead of depending on whether the test container happens to have
    virsh/virt-install installed."""
    return shutil.which(binary) is not None


def reset_to_disk_boot(remote_host, virt_srv, vm_name, detach_disk=""):
    """
    Take a domain off the installer kernel it was created with and leave it booting its own disk, started and set
    to autostart. `detach_disk` is a disk path to remove at the same time, such as a seed or install medium that
    is now stale; "" detaches nothing. Returns True on success.

    A direct kernel/initrd boot is only valid for the installer's first boot: virt-install restarts the domain
    itself once the install finishes, reusing the same kernel, initrd and command line, which would run the
    installer again. The domain is destroyed first because virt-xml --edit on a running domain changes only the
    persistent definition, so the next start would still use the old one.
    """
    run_libvirt_tool("virsh", remote_host, virt_srv, ["destroy", vm_name], check=False)
    edit = run_libvirt_tool("virt-xml", remote_host, virt_srv,
                            [vm_name, "--edit", "--boot", "kernel=,initrd=,cmdline=,hd"], check=False)
    if edit.returncode != 0:
        return False
    if detach_disk:
        run_libvirt_tool("virt-xml", remote_host, virt_srv,
                         [vm_name, "--remove-device", "--disk", "path={}".format(detach_disk)], check=False)
    run_libvirt_tool("virsh", remote_host, virt_srv, ["autostart", vm_name], check=False)
    run_libvirt_tool("virsh", remote_host, virt_srv, ["start", vm_name], check=False)
    return True


def run_libvirt_tool(binary, remote_host, virt_srv, args, **kwargs):
    """
    Run `<binary> --connect <virt_srv> <args...>`, where binary is "virsh" or "virt-install". The local binary is used when it is
    installed, which is the case on the automation VM. When it is not installed, the command runs over SSH to `remote_host`,
    against the hypervisor's own libvirt socket, qemu:///system.

    A thin client, such as the MCP endpoint's container, cannot install libvirt-client and virt-install. Those pull a large GTK and
    libvirt-python tree that SUSE's minimal repositories do not carry. This lets such a client reach the hypervisor over SSH, as
    every other operation does.

    Accepts the same keyword arguments as subprocess.run (capture_output, text, stdout, check) and returns a
    subprocess.CompletedProcess, or the ssh_run equivalent. It can replace a subprocess.run([binary, "--connect", virt_srv, ...])
    call directly.
    """
    if _has_local_binary(binary):
        return subprocess.run([binary, "--connect", virt_srv] + list(args), **kwargs)
    if not remote_host:
        raise RuntimeError("no local {} and no remote_host to reach it via SSH".format(binary))
    capture = kwargs.pop("capture_output", False) or kwargs.pop("stdout", None) == subprocess.PIPE
    kwargs.pop("stderr", None)
    kwargs.pop("text", None)
    check = kwargs.pop("check", False)
    cmd = "{} --connect qemu:///system {}".format(binary, " ".join(shlex.quote(str(a)) for a in args))
    return ssh_run(remote_host, cmd, check=check, capture=capture)


_INSTALL_ISO_HTTP_PORT = 8890


def ensure_iso_install_tree(remote_host, iso_loc, iso_image):
    """
    Mount `iso_image`, which is at `{iso_loc}/{iso_image}` on `remote_host`, read-only, and serve it over HTTP from the
    hypervisor. The return value is the http:// URL to pass to virt-install's --location.

    A bare filesystem path fails with "Cannot access install tree on remote connection" whenever virt-install runs on a host other
    than the hypervisor. virt-install reads the path on its own filesystem to find the installer's kernel and initrd, not over the
    remote connection. This affects every --location install (kickstart, autoyast and preseed). Ubuntu's autoinstall uses --cdrom
    and does not need this.

    The mount and the HTTP server are idempotent and shared. One python3 -m http.server unit on the hypervisor serves
    {iso_loc}/.mounted-isos/, with a subdirectory for each mounted ISO. The mount is persisted in /etc/fstab with nofail, so it
    survives a reboot, and a missing ISO never blocks the boot.
    """
    mount_dir = "{}/.mounted-isos/{}".format(iso_loc, iso_image)
    iso_path = "{}/{}".format(iso_loc, iso_image)

    mounted = ssh_run(remote_host, "mountpoint -q {}".format(shlex.quote(mount_dir)), check=False)
    if mounted.returncode != 0:
        ssh_run(remote_host, "mkdir -p {}".format(shlex.quote(mount_dir)))
        r = ssh_run(remote_host, "mount -o loop,ro {} {}".format(
            shlex.quote(iso_path), shlex.quote(mount_dir)), check=False)
        if r.returncode != 0:
            die("could not loop-mount ISO '{}' on '{}': {}".format(iso_image, remote_host,
                                                                     (r.stderr or r.stdout or "").strip()))

    fstab_line = "{} {} iso9660 loop,ro,nofail 0 0".format(iso_path, mount_dir)
    ssh_run(remote_host, "grep -qxF {} /etc/fstab || echo {} >> /etc/fstab".format(
        shlex.quote(fstab_line), shlex.quote(fstab_line)))

    serve_root = "{}/.mounted-isos".format(iso_loc)
    active = ssh_run(remote_host, "systemctl is-active install-iso-server.service", check=False)
    if active.returncode != 0:
        unit = (
            "[Unit]\n"
            "Description=Install-tree HTTP server for lab-in-a-box install_iso "
            "(kickstart/autoyast/preseed) — shared across every mounted ISO\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            "WorkingDirectory={}\n"
            "ExecStart=/usr/bin/python3 -m http.server {}\n"
            "Restart=always\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        ).format(serve_root, _INSTALL_ISO_HTTP_PORT)
        ssh_run(remote_host, "cat > /etc/systemd/system/install-iso-server.service <<'EOF'\n{}EOF".format(unit))
        ssh_run(remote_host, "systemctl daemon-reload && systemctl enable --now install-iso-server.service")

    return "http://{}:{}/{}/".format(remote_host, _INSTALL_ISO_HTTP_PORT, iso_image)


def check_ssh_conn(vm_name, tcp_port=22, retry_interval=2, retry_limit=100):
    """
    Poll a host's TCP port until it accepts a connection. Mirrors check_ssh_conn (bash).

    Defaults match bash exactly: 2s between retries, 100 retries (~200s total),
    port 22 — i.e. _tcp_port/_retry_interval/_retry_limit's bash defaults.
    Calls die() (mirrors fail_with_error, which exits the whole process) if the
    retry limit is exceeded — this never returns a failure value, same as bash.

    NOTE: bash used `nc -z -w 2 host port` for the probe (2s connect timeout);
    here a raw socket connect with the same 2s timeout is used instead — same
    observable result without depending on netcat being installed. bash's
    'ERROR - Netcat(nc) not installed' branch (exit code 127) has no equivalent
    since this doesn't shell out to nc.
    """
    global _level
    _level += 1
    log("Waiting for {}{}{} to come online".format(_RED, vm_name, _RESET))
    count = 0
    _level += 1
    try:
        while True:
            count += 1
            time.sleep(retry_interval)
            try:
                s = socket.create_connection((vm_name, tcp_port), timeout=2)
                s.close()
                log("{}{}{} is online".format(_RED, vm_name, _RESET))
                return
            except OSError:
                pass
            if count > retry_limit:
                die("retry limit ( {} ) exceeded waiting for {}{}{} to boot.".format(
                    retry_limit, _RED, vm_name, _RESET))
    finally:
        _level -= 2



# The longest a single wait_for_ssh_command() attempt may take. ServerAliveInterval should end a dead session well
# inside it; this bounds the attempt even when ssh does not return at all.
_SSH_WAIT_ATTEMPT_TIMEOUT = 60


def wait_for_ssh_command(host: str, command: str, timeout: int = 300, interval: int = 5) -> bool:
    """
    Run `command` as root on `host` over SSH every `interval` seconds until it exits 0. Returns True once it does, or
    False when `timeout` seconds pass first. A refused or failed SSH connection counts as a failed attempt, so this also
    waits for a freshly created VM to accept root logins.

    Each attempt is bounded twice over, because `timeout` cannot be honoured otherwise: ConnectTimeout covers only
    the connection, so a session that is established and then loses its host — which is what waiting for a reboot
    does — leaves ssh waiting for data that never arrives. ServerAliveInterval makes ssh itself give up on a peer
    that has gone, and the subprocess timeout bounds the attempt whatever ssh does. An attempt that runs out of time
    is a failed attempt, like a refused connection.
    """
    deadline = time.monotonic() + timeout
    while True:
        attempt_timeout = max(interval, min(_SSH_WAIT_ATTEMPT_TIMEOUT, max(1, deadline - time.monotonic())))
        try:
            attempt = subprocess.run(
                ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
                 "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3",
                 "root@{}".format(host), command],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=attempt_timeout)
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                return False
            continue
        if attempt.returncode == 0:
            return True
        if time.monotonic() + interval > deadline:
            return False
        time.sleep(interval)


def boot_id(host: str) -> str:
    """The kernel's random boot ID of `host`, which changes on every boot; "" when SSH or the read fails."""
    r = ssh_run(host, "cat /proc/sys/kernel/random/boot_id", check=False, capture=True)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def wait_for_reboot(host: str, old_boot_id: str, timeout: int = 600) -> bool:
    """Wait until `host` accepts SSH with a boot ID other than `old_boot_id`. True once it does, False after `timeout`
    seconds."""
    return wait_for_ssh_command(host, "test \"$(cat /proc/sys/kernel/random/boot_id)\" != {}".format(
        shlex.quote(old_boot_id)), timeout=timeout)


def is_transactional(host: str) -> bool:
    """Whether `host` changes its root filesystem through transactional-update (SL Micro, MicroOS)."""
    return ssh_run(host, "[ -x /usr/sbin/transactional-update ]", check=False, capture=True).returncode == 0


def update_kernel(host: str) -> None:
    """
    Update the package of `host`'s running kernel into a new transactional-update snapshot, which
    reboot_into_pending_snapshot() then boots. Warns instead of failing when the update does not run, for example without
    reachable repositories.
    """
    r = ssh_run(host, "transactional-update -n pkg update "
                      "\"$(rpm -q --qf '%{NAME}' -f /usr/lib/modules/$(uname -r)/vmlinuz)\"", check=False, capture=True)
    if r.returncode != 0:
        warn("could not update the kernel on '{}': {}".format(host, (r.stderr or r.stdout or "").strip()[-300:]))


def pending_snapshot(host: str) -> bool:
    """Whether `host` is a transactional-update system whose next boot uses a snapshot other than the running one."""
    r = ssh_run(host, "[ -x /usr/sbin/transactional-update ] && "
                      "snapper --csvout list --columns active,default | grep -qx 'no,yes'", check=False, capture=True)
    return r.returncode == 0


def wait_for_transactional_update_lock(host: str, timeout: int = 600) -> None:
    """Wait until no running transactional-update holds its lock on `host` (a lock file whose PID is gone counts as free); dies
    after `timeout` seconds. Returns at once on a host without transactional-update."""
    lock = "/run/transactional-update.pid"
    if not wait_for_ssh_command(host, "[ ! -e {0} ] || ! kill -0 \"$(head -1 {0})\" 2>/dev/null".format(lock), timeout=timeout):
        die("transactional-update on '{}' was still locked after {}s".format(host, timeout))


def reboot_into_pending_snapshot(host: str, timeout: int = 600) -> bool:
    """
    Reboot `host` when a transactional-update snapshot is pending, and wait for the new boot. Packages installed with
    transactional-update are only in the running system after that reboot, and a later transaction started from the running
    snapshot discards the pending one. Returns True when it rebooted, False when nothing was pending; dies when the host does
    not come back within `timeout` seconds.
    """
    if not pending_snapshot(host):
        return False
    old = boot_id(host)
    log("Rebooting {}{}{} into its pending transactional-update snapshot".format(_RED, host, _RESET))
    ssh_run(host, "systemctl reboot", check=False, capture=True)
    if not wait_for_reboot(host, old, timeout=timeout):
        die("'{}' did not come back within {}s after rebooting into its pending snapshot".format(host, timeout))
    return True


# ─── Packages on a lab node ──────────────────────────────────────────────────
#
# The package manager of each family, flat and literal. "transactional-update" is zypper on a read-only root
# filesystem (SL Micro, MicroOS): it is the only way to install a package there, so it is a package manager like any
# other here, selected first because such a host has both it and zypper.
_PKG_MANAGERS = ("transactional-update", "zypper", "dnf", "yum", "apt-get")
_PKG_INSTALL = {
    "transactional-update": "transactional-update --quiet pkg install -y {pkgs}",
    "zypper": "zypper --non-interactive install -y {pkgs}",
    "dnf": "dnf install -y {pkgs}",
    "yum": "yum install -y {pkgs}",
    "apt-get": "DEBIAN_FRONTEND=noninteractive apt-get install -y {pkgs}",
}
# Whether one package name exists in the host's configured repositories, without installing it.
_PKG_AVAILABLE = {
    "transactional-update": "zypper --non-interactive search --match-exact {pkg}",
    "zypper": "zypper --non-interactive search --match-exact {pkg}",
    "dnf": "dnf --quiet list available {pkg} || dnf --quiet list installed {pkg}",
    "yum": "yum --quiet list available {pkg} || yum --quiet list installed {pkg}",
    "apt-get": "apt-cache show {pkg}",
}
_PKG_REFRESH = {
    "apt-get": "DEBIAN_FRONTEND=noninteractive apt-get update -qq",
}


def package_manager(host: str) -> str:
    """
    The package manager to install with on `host`: "transactional-update" on a read-only-root SUSE system, otherwise
    the first of zypper/dnf/yum/apt-get it has. Dies when it has none.
    """
    for manager in _PKG_MANAGERS:
        if ssh_run(host, "command -v {}".format(shlex.quote(manager)), check=False, capture=True).returncode == 0:
            return manager
    die("no supported package manager ({}) on '{}'".format(", ".join(_PKG_MANAGERS), host))


def package_available(host: str, pkg: str, manager: str = "") -> bool:
    """Whether `pkg` is in `host`'s configured repositories (or already installed). Read-only."""
    manager = manager or package_manager(host)
    refresh = _PKG_REFRESH.get(manager)
    if refresh:
        ssh_run(host, refresh, check=False, capture=True)
    return ssh_run(host, _PKG_AVAILABLE[manager].format(pkg=shlex.quote(pkg)),
                   check=False, capture=True).returncode == 0


def install_packages(host: str, pkgs, manager: str = "", reboot: bool = True, required: bool = True,
                     extra_args: str = "") -> str:
    """
    Install `pkgs` on `host` with its own package manager, whichever family it is. Returns the manager used, or "" when
    the install failed and `required` is False.

    On a transactional-update host the packages land in a new snapshot, which only becomes the running system after a
    reboot, so this reboots into it (`reboot=False` leaves that to the caller, which must then call
    reboot_into_pending_snapshot() itself before anything expects the packages to be there).

    `required=False` warns instead of dying when the install fails — for a package the caller can do without, or one
    whose absence it reports itself afterwards.

    `extra_args` passes one package manager's own flags through (e.g. zypper's --gpg-auto-import-keys on a node whose
    repository keys are not imported yet). It is manager-specific by nature, so a caller that sets it knows which
    manager the node has.

    Does not check availability: a caller that wants to report "this distribution does not ship X" rather than the
    package manager's own error calls package_available() first.
    """
    pkgs = [pkgs] if isinstance(pkgs, str) else list(pkgs)
    if not pkgs:
        return manager or package_manager(host)
    manager = manager or package_manager(host)
    refresh = _PKG_REFRESH.get(manager)
    if refresh:
        ssh_run(host, refresh, check=False, capture=True)
    if manager == "transactional-update":
        wait_for_transactional_update_lock(host)
    quoted = " ".join(shlex.quote(p) for p in pkgs)
    if extra_args:
        quoted = "{} {}".format(extra_args, quoted)
    r = ssh_run(host, _PKG_INSTALL[manager].format(pkgs=quoted), check=False, capture=True)
    if r.returncode != 0:
        msg = "could not install {} on '{}' with {}: {}".format(
            ", ".join(pkgs), host, manager, (r.stderr or r.stdout or "").strip())
        if required:
            die(msg)
        warn(msg)
        return ""
    log("- Installed {} on '{}' (via {})".format(", ".join(pkgs), host, manager))
    if manager == "transactional-update" and reboot:
        reboot_into_pending_snapshot(host)
    return manager


def ensure_podman(host: str) -> bool:
    """
    Idempotently make `host` able to run containers with podman: install it with the host's own package manager and
    enable podman.socket. A no-op when podman is already there. True once podman is present.

    Best effort, like the per-add-on command it replaces: a node whose distribution has no podman package warns here
    and fails on its own, more specific error when the add-on actually uses a container.
    """
    if ssh_run(host, "command -v podman >/dev/null 2>&1", check=False).returncode == 0:
        ssh_run(host, "systemctl enable --now podman.socket", check=False)
        return True
    install_packages(host, ["podman"], required=False)
    ssh_run(host, "systemctl enable --now podman.socket", check=False)
    return ssh_run(host, "command -v podman >/dev/null 2>&1", check=False).returncode == 0


def open_guest_port(host: str, port, proto: str = "tcp") -> None:
    """
    Open `port` in `host`'s own firewall, whichever of firewalld/ufw is running there. A no-op on a host running
    neither. Best effort: a firewall that refuses the rule warns rather than dying.

    The guest's own firewall only. A cloud backend filters in its security groups instead — see libs/backends.py's
    own per-backend port helpers.
    """
    cmd = (
        "if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then\n"
        "    firewall-cmd --permanent --add-port={port}/{proto} && firewall-cmd --reload\n"
        "elif command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q 'Status: active'; then\n"
        "    ufw allow {port}/{proto}\n"
        "fi\n"
    ).format(port=port, proto=proto)
    r = ssh_run(host, cmd, check=False, capture=True)
    if r.returncode != 0:
        warn("could not open {}/{} in '{}'s own firewall: {}".format(
            port, proto, host, (r.stderr or r.stdout or "").strip()))


# os-release IDs of the SUSE products whose package repositories come from a registration. openSUSE needs none.
_SUSE_REGISTERED_IDS = ("sles", "sles_sap", "sl-micro", "sle-micro")


def register_suse(host: str, regcode: str, email: str = "", url: str = "") -> bool:
    """
    Register `host` with SUSE Customer Center, or with the registration server `url`, when it is a SUSE Linux
    Enterprise or SUSE Linux Micro system whose base product SUSEConnect reports as "Not Registered", such as a BYOS
    cloud image, which has no package repositories until it is. A pay-as-you-go cloud image is registered by its
    provider, openSUSE needs no registration, and a system already registered is registered; all three are left alone.

    On a transactional-update system the registration goes into a new snapshot and `host` is rebooted into it. The
    code reaches `host` on stdin, never on a command line, so it shows in no process list and no error message.

    Returns True when it registered `host`. Without `regcode` it warns and returns False: the lab still builds, and
    what needs the repositories fails later on its own. Dies when the registration itself fails.
    """
    if detect_os(host).get("id") not in _SUSE_REGISTERED_IDS:
        return False
    status = ssh_run(host, "SUSEConnect --status", check=False, capture=True)
    try:
        base = (json.loads(status.stdout or "[]") or [{}])[0]
    except ValueError:
        base = {}
    if base.get("status") != "Not Registered":
        return False
    if not regcode:
        warn("- '{}' is an unregistered {} {} with no package repositories, and SUSE_regcode is not set in "
             "lab_creation.cfg to register it".format(host, base.get("identifier", "SUSE"), base.get("version", "")))
        return False

    options = "".join(" --{} {}".format(name, shlex.quote(value))
                      for name, value in (("email", email), ("url", url)) if value)
    transactional = is_transactional(host)
    command = "transactional-update -n register" if transactional else "SUSEConnect"
    log("- Registering {}{}{} ({} {})".format(_RED, host, _RESET, base.get("identifier", ""), base.get("version", "")))
    result = ssh_run(host, 'read -r code; {} --regcode "$code"{}'.format(command, options),
                     check=False, input_text=regcode + "\n", capture=True)
    if result.returncode != 0:
        output = "{}\n{}".format(result.stdout or "", result.stderr or "")
        detail = [line for line in output.splitlines() if "error" in line.lower()]
        die("registering '{}' failed (rc={}): {}".format(
            host, result.returncode, "; ".join(detail[-3:]) or "see SUSEConnect's own output on the node"))
    if transactional:
        reboot_into_pending_snapshot(host)
    return True


# The guest's own resolver configuration, per network stack, run by use_lab_dns() with the DNS server and the lab
# domain as $1 and $2. Each stack is told to ignore the DNS servers and domains the provider's DHCP hands out, which
# it would otherwise keep consulting for the lab's names. Every recipe survives a DHCP renewal, a reboot and
# `cloud-init clean`.
_LAB_DNS_SCRIPT = r'''
ip=$1 dom=$2
if systemctl is-active -q NetworkManager; then
    mkdir -p /etc/NetworkManager/conf.d
    printf '[global-dns]\nsearches=%s\n\n[global-dns-domain-*]\nservers=%s\n' "$dom" "$ip" \
        > /etc/NetworkManager/conf.d/90-lab-dns.conf
    nmcli general reload conf,dns-full || exit 1
elif systemctl is-active -q wicked; then
    f=/etc/sysconfig/network/config
    for kv in "NETCONFIG_DNS_POLICY=STATIC" "NETCONFIG_DNS_STATIC_SERVERS=$ip" "NETCONFIG_DNS_STATIC_SEARCHLIST=$dom"; do
        k=${kv%%=*}
        if grep -q "^$k=" "$f"; then sed -i "s|^$k=.*|$k=\"${kv#*=}\"|" "$f"; else echo "$k=\"${kv#*=}\"" >> "$f"; fi
    done
    netconfig update -f || exit 1
elif systemctl is-active -q systemd-resolved; then
    mkdir -p /etc/systemd/resolved.conf.d
    printf '[Resolve]\nDNS=%s\nDomains=%s\n' "$ip" "$dom" > /etc/systemd/resolved.conf.d/90-lab-dns.conf
    for link in $(networkctl list --no-legend | awk '$3 == "ether" {print $2}'); do
        file=$(networkctl status "$link" | awk -F': ' '/Network File/ {print $2}')
        [ -n "$file" ] && [ "$file" != "n/a" ] || continue
        mkdir -p "/etc/systemd/network/${file##*/}.d"
        printf '[DHCPv4]\nUseDNS=no\nUseDomains=no\n\n[DHCPv6]\nUseDNS=no\nUseDomains=no\n\n[IPv6AcceptRA]\nUseDNS=no\nUseDomains=no\n' \
            > "/etc/systemd/network/${file##*/}.d/90-lab-dns.conf"
    done
    networkctl reload || exit 1
    for link in $(networkctl list --no-legend | awk '$3 == "ether" {print $2}'); do networkctl reconfigure "$link"; done
    systemctl restart systemd-resolved || exit 1
else
    printf 'search %s\nnameserver %s\n' "$dom" "$ip" > /etc/resolv.conf
fi
if command -v nscd >/dev/null; then nscd -i hosts; fi
exit 0
'''


def use_lab_dns(host: str, dns_ip: str, mydomain: str, check_name: str = "") -> bool:
    """
    Point `host` at the lab's DNS server `dns_ip`, with `mydomain` as its search domain, from inside the guest, so it
    stops asking the resolver its provider's DHCP hands out, which does not know the lab's names. The recipe follows
    whichever of NetworkManager, wicked or systemd-resolved runs there, else /etc/resolv.conf is written directly.

    `check_name`, when given, is looked up afterwards; a name that does not resolve is reported. Returns True when the
    configuration was applied, False (with a warning) when it was not: the node stays up and reachable, and what
    needs the lab's names fails later on its own.
    """
    if not dns_ip:
        return False
    log("- Pointing {}{}{} at the lab DNS server {}".format(_RED, host, _RESET, dns_ip))
    result = ssh_run(host, "bash -s -- {} {}".format(shlex.quote(dns_ip), shlex.quote(mydomain or ".")),
                     input_text=_LAB_DNS_SCRIPT, check=False, capture=True)
    if result.returncode != 0:
        warn("- could not point '{}' at the lab DNS server {} (rc={}): {}".format(
            host, dns_ip, result.returncode, (result.stderr or result.stdout or "").strip()[-300:]))
        return False
    if check_name and ssh_run(host, "getent hosts {}".format(shlex.quote(check_name)), check=False,
                              capture=True).returncode != 0:
        warn("- '{}' uses the lab DNS server {} but does not resolve '{}' through it".format(host, dns_ip, check_name))
    return True

# ── Variable loading ──────────────────────────────────────────────────────────

def load_vm_vars(definition, vm_name, config=None):
    """
    Load variables for a specific VM (mirrors load_vm_vars in bash).

    Merges 'common' keys with per-node keys, resolves kcluster → clu_name,
    and auto-detects mydns, mygw, mydomain, mynet_reverse when absent. An absent mydomain is the domain
    the node names share (primary.node_name_domain()), else this host's own; names that do not share one
    are fatal.

    Args:
        definition : Loaded lab definition dict.
        vm_name    : The node key as it appears in definition["nodes"].
        config     : Optional lab_creation.cfg dict for additional context.

    Returns a dict of all variables for this VM.
    """
    vars = {}

    vars.update(definition.get("common", {}))

    node = definition.get("nodes", {}).get(vm_name, {})
    for key, val in node.items():
        if key == "kcluster":
            vars["clu_name"] = val
        else:
            vars[key] = val

    if not vars.get("mydns"):
        vars["mydns"] = _detect_dns()
    if not vars.get("mygw"):
        vars["mygw"] = _detect_gateway()
    if not vars.get("mydomain"):
        from primary import node_name_domain
        try:
            vars["mydomain"] = node_name_domain(definition) or _detect_domain()
        except ValueError as e:
            die(str(e))
    if not vars.get("mynet_reverse") and vars.get("myip"):
        vars["mynet_reverse"] = _reverse_ip(vars["myip"])
    if not vars.get("mymask"):
        vars["mymask"] = _detect_netmask()

    return vars


def total_lab_resources(definition):
    """
    Sums VM_CPU / VM_MEM (MiB) / VM_DSK (GiB) across every node in a lab
    definition — a per-node value overrides common's, exactly the
    common-then-per-node precedence every other field in this project
    follows, without load_vm_vars()'s auto-detection side effects (real
    gateway/DNS/domain lookups), which this has no use for. Pure function,
    no I/O.

    Two independent uses: sizing the USB-delivery lab-host VM (has to be
    big enough to nest every one of these VMs inside it), and an
    informational "this lab needs N vCPU / M MiB RAM / G GiB disk" message
    on an ordinary setup_lab.py run — unrelated to USB delivery.

    Returns (total_cpu, total_mem_mib, total_disk_gib) as ints. A node with
    neither its own value nor a common default contributes 0 for that field.
    """
    common = definition.get("common", {}) or {}
    total_cpu = 0
    total_mem = 0
    total_disk = 0
    for node in (definition.get("nodes", {}) or {}).values():
        node = node or {}
        total_cpu += int(node.get("VM_CPU", common.get("VM_CPU", 0)) or 0)
        total_mem += int(node.get("VM_MEM", common.get("VM_MEM", 0)) or 0)
        total_disk += int(node.get("VM_DSK", common.get("VM_DSK", 0)) or 0)
    return total_cpu, total_mem, total_disk


# ── Multi-host selection ───────────────────────────────────────────────────────
#
# New in the python port — bash only ever supported one hypervisor
# (REMOTE_HOST/VIRT_SRV as flat globals). KVM_HOSTS is an optional cfg key
# (space-separated, like REMOTE_DNS_SERVERS); when absent or single-valued,
# resolve_kvm_host() never calls select_kvm_host()'s SSH probing at all, so
# existing single-host setups are unaffected.

def _host_resources(host, vm_img_loc):
    """
    Query free vCPUs, free memory (MiB), and free disk (MiB) on vm_img_loc for
    one candidate KVM host, over SSH. Raises RuntimeError/ValueError on any
    query failure — the caller treats that host as disqualified rather than
    letting the whole selection blow up.

    Thin wrapper — body moved to backends.LibvirtBackend.host_resources().
    Used by select_kvm_host() to probe CANDIDATE hosts before one is chosen,
    so (unlike the other wrappers here) it builds its own throwaway backend
    from a host name rather than an already-resolved virt_srv.
    """
    from backends import LibvirtBackend
    virt_srv = "qemu+ssh://root@{}/system?keyfile=.ssh/id_rsa".format(host)
    return LibvirtBackend(virt_srv, remote_host=host, vm_img_loc=vm_img_loc).host_resources()


def select_kvm_host(hosts, vm_cpu, vm_mem, vm_dsk, vm_img_loc):
    """
    Pick a KVM host from `hosts` with enough free CPU/memory/disk for a VM
    requesting vm_cpu vCPUs, vm_mem MiB RAM, and vm_dsk GiB disk on
    vm_img_loc (identical path on every host by design — see
    resolve_kvm_host). Among hosts with enough of all three, picks the one
    with the most free memory — simplest single tiebreaker, since memory is
    the usual bottleneck for these labs.

    Dies (via die()) listing each host's shortfall if none qualify.
    """
    candidates = []
    shortfalls = []
    for host in hosts:
        try:
            free_cpu, free_mem, free_disk = _host_resources(host, vm_img_loc)
        except (RuntimeError, ValueError) as e:
            shortfalls.append("{}: could not query resources ({})".format(host, e))
            continue

        missing = []
        if free_cpu < int(vm_cpu):
            missing.append("{} free vCPUs < {} requested".format(free_cpu, vm_cpu))
        if free_mem < int(vm_mem):
            missing.append("{} MiB free RAM < {} requested".format(free_mem, vm_mem))
        if free_disk < int(vm_dsk) * 1024:
            missing.append("{} MiB free disk < {} GiB requested".format(free_disk, vm_dsk))

        if missing:
            shortfalls.append("{}: {}".format(host, "; ".join(missing)))
        else:
            candidates.append((free_mem, host))

    if not candidates:
        die("No KVM host in [{}] has enough free resources for this VM "
            "({} vCPU, {} MiB RAM, {} GiB disk):\n  {}".format(
                ", ".join(hosts), vm_cpu, vm_mem, vm_dsk, "\n  ".join(shortfalls)))

    candidates.sort(reverse=True)  # most free memory first
    return candidates[0][1]


_KVM_SPACE_SCRIPT = r"""
set -u
vm_free=$(df -B1 --output=avail __VM_LOC__ | tail -1 | tr -dc '0-9')
iso_free=$(df -B1 --output=avail __ISO_LOC__ 2>/dev/null | tail -1 | tr -dc '0-9')
shared=0
[ "$(df --output=source __VM_LOC__ | tail -1)" = "$(df --output=source __ISO_LOC__ 2>/dev/null | tail -1)" ] && shared=1
for disk in __DISKS__; do
  [ -f "${disk}" ] && echo "disk $(basename "${disk}") $(du -sB1 "${disk}" | cut -f1)"
done
while read -r file url; do
  [ -n "${file}" ] || continue
  [ -f __ISO_LOC__/"${file}" ] && continue
  size=$(curl -4 -fsSIL --max-time 60 "${url}" 2>/dev/null | tr -d '\r' \
         | awk 'tolower($1)=="content-length:" {n=$2} END {print n+0}')
  echo "image ${file} ${size}"
done <<'DOWNLOADS'
__DOWNLOADS__
DOWNLOADS
echo "free ${vm_free:-0} ${iso_free:-0} ${shared}"
"""


def kvm_host_space(host, iso_loc, vm_img_loc, vm_names, downloads):
    """
    What KVM host `host` has room for, read over SSH: {"vm_free", "iso_free"} in bytes for VM_IMG_LOC and ISO_LOC,
    "shared" (whether both are one filesystem), "disks" (VM name -> bytes its existing disk file occupies, for each
    of `vm_names` that has one) and "images" (file -> bytes still to download, for each (file, url) of `downloads`
    that is not in ISO_LOC yet; 0 when the server does not say). Raises RuntimeError when the host does not answer.
    """
    disks = " ".join(shlex.quote("{}/{}.{}".format(vm_img_loc.rstrip("/"), vm, ext))
                     for vm in vm_names for ext in ("qcow2", "raw"))
    script = _KVM_SPACE_SCRIPT.replace("__DISKS__", disks or "''")
    script = script.replace("__DOWNLOADS__", "\n".join("{} {}".format(f, u.split()[0]) for f, u in downloads))
    script = script.replace("__VM_LOC__", shlex.quote(vm_img_loc)).replace("__ISO_LOC__", shlex.quote(iso_loc))
    r = ssh_run(host, "bash -s", input_text=script, check=False, capture=True)
    space = {"vm_free": 0, "iso_free": 0, "shared": False, "disks": {}, "images": {}}
    for line in (r.stdout or "").splitlines():
        words = line.split()
        if len(words) == 3 and words[0] in ("disk", "image") and words[2].isdigit():
            key = words[1].rsplit(".", 1)[0] if words[0] == "disk" else words[1]
            space[words[0] + "s"][key] = space[words[0] + "s"].get(key, 0) + int(words[2])
        elif len(words) == 4 and words[0] == "free":
            space.update(vm_free=int(words[1]), iso_free=int(words[2]), shared=words[3] == "1")
    if r.returncode != 0 or "free " not in (r.stdout or ""):
        raise RuntimeError("could not read the free space of KVM host {}".format(host))
    return space


def kvm_space_shortfall(spaces, vm_disks_gib, keep=False):
    """
    Why the KVM hosts cannot hold a lab, as one sentence, or "" when they can. `spaces` maps each host to its
    kvm_host_space(); `vm_disks_gib` maps each VM the lab creates there to its disks in GiB, VM_DSK plus extra_disks.

    Needed: every VM's full disk, plus on each host the images it still has to download. Available: the free space
    of every host, plus what the lab's own existing disk files occupy, since those VMs are destroyed and recreated.
    With `keep`, a VM that already has a disk file is left out of both sides: it is reused or replaced in place.
    An image directory on its own filesystem is checked on its own, per host.
    """
    gib = 1024 ** 3
    existing = {vm for space in spaces.values() for vm in space["disks"]}
    counted = {vm: size for vm, size in vm_disks_gib.items() if not (keep and vm in existing)}
    needed = sum(counted.values()) * gib
    free = reclaimed = downloads = 0
    for host, space in spaces.items():
        images = sum(space["images"].values())
        if not space["shared"] and images > space["iso_free"]:
            return "not enough space for base images on {}: {:.1f} GiB to download, {:.1f} GiB free".format(
                host, images / gib, space["iso_free"] / gib)
        free += space["vm_free"]
        reclaimed += 0 if keep else sum(space["disks"].values())
        downloads += images if space["shared"] else 0
    if needed + downloads <= free + reclaimed:
        return ""
    return ("not enough disk space on {} for this lab: {} GiB for {} VM disk(s) and {:.1f} GiB of base images to "
            "download are needed, {:.1f} GiB are available ({:.1f} GiB free, {:.1f} GiB freed by recreating this "
            "lab's VMs)".format(", ".join(sorted(spaces)), needed // gib, len(counted), downloads / gib,
                                (free + reclaimed) / gib, free / gib, reclaimed / gib))


def _configured_hosts(config):
    """Returns (hosts, default_host): KVM_HOSTS split, or [REMOTE_HOST] when unset."""
    default_host = config.get("REMOTE_HOST", "")
    hosts_raw = config.get("KVM_HOSTS") or default_host
    hosts = hosts_raw.split() if hosts_raw else []
    return hosts, default_host


def _virt_srv_for_host(host, default_host, config):
    """
    libvirt connection URI for `host`. Reuses config["VIRT_SRV"] verbatim
    when `host` is the configured default REMOTE_HOST (preserving any
    customization — different keyfile, extra URI params — an existing
    single-host cfg might have); for any other host it's derived
    programmatically, since there's no per-host VIRT_SRV to reuse.
    """
    if host == default_host and config.get("VIRT_SRV"):
        return config["VIRT_SRV"]
    return "qemu+ssh://root@{}/system?keyfile=.ssh/id_rsa".format(host)


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IMAGE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


def image_file_name(url):
    """The file name a downloaded base image is stored under in ISO_LOC: the last path segment of its first URL."""
    first = (url.split() or [""])[0]
    return first.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def image_name(cfg):
    """
    The base image file of one common/node section: SOURCE_IMAGE; for a URL, the file name it is downloaded under
    (image_file_name()).
    """
    image = _jq_or(cfg.get("SOURCE_IMAGE"))
    return image_file_name(image) if is_url(image) else image


def source_checksum(value):
    """
    (sha256, sha256_url) from a SOURCE_SHA256 value: a URL publishing the digest, a local file holding
    it (read here, its first word), or the hex digest itself.
    """
    value = (value or "").strip()
    if is_url(value):
        return "", value
    if value and not re.match(r"^[0-9A-Fa-f]+$", value):
        try:
            words = Path(value).read_text().split()
        except OSError:
            return value, ""
        return (words[0].lower() if words else ""), ""
    return value.lower(), ""


def image_source(cfg):
    """
    (image, url, sha256, sha256_url) of the base image one common/node section downloads, or None when it downloads
    nothing. A URL in SOURCE_IMAGE downloads to image_file_name(), checked against SOURCE_SHA256.
    """
    url = _jq_or(cfg.get("SOURCE_IMAGE"))
    if not is_url(url):
        return None
    sha256, sha256_url = source_checksum(_jq_or(cfg.get("SOURCE_SHA256")))
    return image_name(cfg), url, sha256, sha256_url


# The digests a download can be verified against, by the length of their hex form. sha256 is what SOURCE_IMAGE
# publishes; sha512 is what the Harvester project publishes for its install assets.
DIGESTS = {"sha256": 64, "sha512": 128}


def checksum_algo(digest_url):
    """The checksum a published checksum file holds, from its name: "sha512" when it says so, else "sha256"."""
    name = (digest_url or "").split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1].lower()
    return "sha512" if "sha512" in name else "sha256"


def kvm_image_file(image, arch=""):
    """
    (file, is_pattern) of base image `image` in a KVM host's ISO_LOC: a product name's file or shell pattern from the
    image catalogue (libs/image_catalogue.py) for architecture `arch` (x86_64 when empty), else `image` itself as a
    plain file name.
    """
    import image_catalogue

    found = image_catalogue.kvm_image(image, arch or "x86_64")
    return (found.file, found.is_pattern) if found else (image, False)


def image_source_issues(label, image, url, digest, digest_url, algo="sha256"):
    """
    Problems with one base image download — image file name, URL(s), digest, digest URL — (an empty list when it
    is usable). The checksum is mandatory: a downloaded base image is only ever booted once it matches.
    """
    issues = []
    length = DIGESTS.get(algo)
    if not length:
        issues.append("{}: unknown checksum algorithm '{}', expected one of {}".format(
            label, algo, ", ".join(sorted(DIGESTS))))
        return issues
    if _empty(image) or not _IMAGE_FILE_RE.match(image):
        issues.append("{}: a downloaded image (SOURCE_IMAGE URL) needs a plain file name (got '{}')".format(
            label, image))
    urls = url.split()
    if not urls or not all(re.match(r"^(https?|ftp|file)://", u) for u in urls):
        issues.append("{}: each download URL in SOURCE_IMAGE must start with http://, https://, ftp:// or "
                      "file://".format(label))
    if digest and not re.match(r"^[0-9a-f]{%d}$" % length, digest.lower()):
        issues.append("{}: SOURCE_SHA256 must be a {}-character hex {}".format(label, length, algo))
    if not digest and not digest_url.startswith("https://"):
        issues.append("{}: a downloaded image needs SOURCE_SHA256: its {}, or an https:// URL publishing "
                      "it".format(label, algo))
    return issues


def image_download_requests(definition):
    """
    (vm_name, image, url, sha256, sha256_url) for every node whose base image
    is downloaded (image_source()), on the libvirt backend (cloud and Harvester nodes are skipped:
    they boot a provider image by name). A node's own download belongs to that node's image; the
    common one only to the common image (a node that sets its own
    SOURCE_IMAGE without its own download downloads nothing).
    """
    from backends import HYPERVISOR_BACKEND_NAMES
    common = definition.get("common") or {}
    requests = []
    for vm_name, node in (definition.get("nodes") or {}).items():
        node = node or {}
        backend = _jq_or(node.get("backend")) or _jq_or(common.get("backend"))
        cloud_account = _jq_or(node.get("cloud_account")) or _jq_or(common.get("cloud_account"))
        if cloud_account or (backend and backend not in HYPERVISOR_BACKEND_NAMES):
            continue  # cloud/Harvester nodes boot provider images, never a local qcow2
        source = image_source(node)
        if source is None and _empty(image_name(node)):
            source = image_source(common)
        if source is None:
            continue
        image, url, sha256, sha256_url = source
        requests.append((vm_name, image or image_name(common), url, sha256, sha256_url))
    return requests


def location_hosts(definition: dict, vm_name: str) -> list:
    """
    The KVM hypervisors node `vm_name` may be created on by its location (libs/locations.py): [] when the node and
    common name none. Dies when the location is a label of the locations file without any KVM hypervisor.
    """
    import locations

    label = locations.location_of(definition, vm_name)
    if not label:
        return []
    try:
        hosts = locations.kvm_hosts(label)
    except RuntimeError as e:
        die(str(e))
    if not hosts:
        die("VM '{}': location '{}' names no KVM hypervisor in {} (add a 'kvm' entry to it)".format(
            vm_name, label, locations.operator_path()))
    return hosts


def image_source_hosts(definition, vm_name, config):
    """
    Every KVM host `vm_name` could be created on: the hypervisors of its location, else
    all configured hosts (select_kvm_host() only picks one at creation time,
    so the image has to be on each candidate).
    """
    placed = location_hosts(definition, vm_name)
    if placed:
        return placed
    hosts, default_host = _configured_hosts(config)
    return list(hosts) or ([default_host] if default_host else [])


_FETCH_IMAGE_SCRIPT = r"""
set -eu
dest=__ISO_LOC__/__IMAGE__
marker="${dest}.__ALGO__-verified"
want=__SHA256__
if [ -z "${want}" ]; then
  want=$(curl -4 -fsSL --retry 3 --max-time 60 __SHA256_URL__          | awk -v n=__IMAGE__ '$2=="("n")" && $3=="=" {print tolower($4); exit} NF==1 || $2==n || $2=="*"n {print tolower($1); exit}')
fi
if ! printf '%s' "${want}" | grep -Eq '^[0-9a-f]{__HEXLEN__}$'; then
  echo "no __ALGO__ for __IMAGE__ in __SHA256_URL__" >&2; exit 3
fi
if [ -f "${dest}" ] && [ -f "${marker}" ] && [ "$(cat "${marker}")" = "${want} $(stat -c %s "${dest}")" ]; then
  echo "cached"; exit 0
fi
if [ -f "${dest}" ]; then
  got=$(__ALGO__sum "${dest}" | awk '{print $1}')
  if [ "${got}" != "${want}" ]; then
    echo "__IMAGE__ in __ISO_LOC__ is not the file published now: downloading it again" >&2
    rm -f "${dest}" "${dest}.part" "${marker}"
  fi
fi
mkdir -p __ISO_LOC__
if [ ! -f "${dest}" ]; then
  fetched=
  for url in __URLS__; do
    need=$(curl -4 -fsSIL --max-time 60 "${url}" 2>/dev/null | tr -d '\r' \
           | awk 'tolower($1)=="content-length:" {n=$2} END {print n+0}')
    free=$(df -B1 --output=avail __ISO_LOC__ | tail -1 | tr -dc '0-9')
    if [ "${need}" -gt 0 ] && [ "${free:-0}" -lt "${need}" ]; then
      echo "not enough space in __ISO_LOC__ for __IMAGE__: $((need / 1048576)) MiB needed, $((free / 1048576)) MiB free" >&2
      exit 6
    fi
    if curl -4 -fL --retry 5 --retry-delay 10 -C - -o "${dest}.part" "${url}"; then
      fetched=1; break
    fi
    echo "download from ${url} failed, trying the next source" >&2
  done
  [ -n "${fetched}" ] || { echo "no source could deliver __IMAGE__" >&2; exit 5; }
  mv "${dest}.part" "${dest}"
  got=$(__ALGO__sum "${dest}" | awk '{print $1}')
fi
if [ "${got}" != "${want}" ]; then
  mv "${dest}" "${dest}.corrupt"
  echo "__ALGO__ mismatch for __IMAGE__ (moved aside to ${dest}.corrupt)" >&2; exit 4
fi
echo "${want} $(stat -c %s "${dest}")" > "${marker}"
echo "downloaded"
"""


def fetch_source_image(host, iso_loc, image, url, digest="", digest_url="", algo="sha256"):
    """
    Make sure `image` is in ISO_LOC on KVM host `host`: download it from `url`
    — one URL, or several whitespace-separated mirrors tried in order — (IPv4,
    resumable) unless an already-verified copy is there, and check it
    against `digest` (or the one published at `digest_url`, in sha*sum's own
    two-column format or as "SHA256 (file) = digest"). `algo` names the checksum, one of DIGESTS; a `digest_url`
    whose file name contains "sha512" is a sha512 one whatever `algo` says. The download is refused when the
    image is larger than the free space in ISO_LOC. Idempotent —
    a verified copy is recorded in <image>.<algo>-verified and not fetched
    again while the checksum asked for stays the same. A copy that does not match that checksum, such as the
    previous release of an image its publisher replaced under the same name, is removed and downloaded again.
    Returns "cached" or "downloaded"; dies on any failure, also when what was just downloaded does not match.
    """
    algo = checksum_algo(digest_url) if not digest and digest_url else algo
    issues = image_source_issues("image '{}'".format(image), image, url, digest, digest_url, algo)
    if issues:
        die("; ".join(issues))
    script = _FETCH_IMAGE_SCRIPT
    script = script.replace("__URLS__", " ".join(shlex.quote(u) for u in url.split()))
    script = script.replace("__HEXLEN__", str(DIGESTS[algo]))
    for key, value in (("__ISO_LOC__", iso_loc.rstrip("/")), ("__IMAGE__", image),
                       ("__ALGO__", algo),
                       ("__SHA256__", digest.lower()), ("__SHA256_URL__", digest_url)):
        script = script.replace(key, shlex.quote(value))
    log("- Base image \"{}{}{}\" on {}".format(_RED, image, _RESET, host))
    r = ssh_run(host, "bash -s", input_text=script, check=False, capture=True)
    out = (r.stdout or "").strip()
    if r.returncode != 0:
        die("could not fetch base image '{}' onto {}: {}".format(image, host, out or "exit {}".format(r.returncode)))
    return out.splitlines()[-1] if out else "downloaded"


def resolve_kvm_host(definition, vm_name, config, vm_img_loc=None):
    """
    Resolve which KVM host a NEW VM should be created on, and its libvirt
    URI. For operations on an EXISTING VM (destroy, reboot), use
    locate_kvm_host() instead — see its docstring for why the two must not
    share one implementation.

    Precedence: the node's location (its own, else common's) limits the choice to that location's
    hypervisors; otherwise select_kvm_host() picks one from KVM_HOSTS. With one candidate (a location of
    one hypervisor, today's single-hypervisor setups, or KVM_HOSTS unset), no selection logic runs at
    all — the sole host is used directly.

    Returns (remote_host, virt_srv).
    """
    node_cfg = definition.get("nodes", {}).get(vm_name, {}) or {}

    hosts, default_host = _configured_hosts(config)
    hosts = location_hosts(definition, vm_name) or hosts

    if len(hosts) <= 1:
        host = hosts[0] if hosts else default_host
    else:
        common_cfg = definition.get("common", {}) or {}
        vm_cpu = node_cfg.get("VM_CPU", common_cfg.get("VM_CPU", 0))
        vm_mem = node_cfg.get("VM_MEM", common_cfg.get("VM_MEM", 0))
        vm_dsk = node_cfg.get("VM_DSK", common_cfg.get("VM_DSK", 0))
        host = select_kvm_host(hosts, vm_cpu, vm_mem, vm_dsk, vm_img_loc or "/var/lib/libvirt/images/")

    return host, _virt_srv_for_host(host, default_host, config)


def locate_kvm_host(definition, vm_name, config):
    """
    Find which KVM host an EXISTING VM currently lives on, for destroy/
    reboot/reusability-check operations. Deliberately NOT the same code
    path as resolve_kvm_host(): a VM's host is never recorded anywhere
    after creation (location is optional and the chosen host is not written
    back to the JSON), so re-running resource-based selection here could
    return a different host than the one the VM actually runs on — the
    only reliable way to find it again is to ask each host directly.

    Precedence: the node's location (its own, else common's) limits the search to that location's
    hypervisors; with zero or one candidate, no probing happens (same as
    resolve_kvm_host() in that case). Otherwise queries each host with
    `virsh dominfo <vm_name>` and returns the first one that has it. Dies
    if no candidate host has a domain by this name.
    """
    hosts, default_host = _configured_hosts(config)
    hosts = location_hosts(definition, vm_name) or hosts

    if len(hosts) <= 1:
        host = hosts[0] if hosts else default_host
        return host, _virt_srv_for_host(host, default_host, config)

    for host in hosts:
        virt_srv = _virt_srv_for_host(host, default_host, config)
        result = run_libvirt_tool(
            "virsh", host, virt_srv, ["dominfo", vm_name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            return host, virt_srv

    die("VM '{}' not found on any configured KVM host: {}".format(vm_name, ", ".join(hosts)))


# ── VM management ─────────────────────────────────────────────────────────────

# ssh's own exit code for "the connection never opened", as opposed to any code the remote command itself
# returned. Only this one is worth retrying: a command that ran and failed would simply run again.
SSH_NO_CONNECTION = 255

# The size of the small VMs this project creates for its own infrastructure rather than for a lab: the cloud DNS
# VM (backends.ensure_cloud_dns_vm) and the overlay hub and site gateways (overlay._create_gateway_vm). None of
# them is a node in a lab definition, so these are the only sizes they have.
#
# The memory floor is not what BIND or WireGuard needs to run. It is what a current cloud image needs to boot:
# below 1 GiB a UEFI image fails in the EFI stub with "Failed to decompress kernel" and never reaches sshd, which
# the callers can only observe as their SSH wait timing out. Raise CLOUD_INFRA_VM_MEM_MIB when a newer default
# image needs more; never lower it to what the service alone would use.
CLOUD_INFRA_VM_CPUS = 1
CLOUD_INFRA_VM_MEM_MIB = 1024
CLOUD_INFRA_VM_DSK_GIB = 8


def ssh_reachable(hostname, attempts=3, delay=2, user="root", probe=None):
    """
    Whether `hostname` answers SSH, retrying up to `attempts` times with `delay` seconds between tries.

    Only a failure to connect at all (ssh's exit code 255) is retried, so a host that is still booting or behind a
    momentary network fault is waited for, while a host that answered and refused is reported at once.

    `probe` runs one attempt against a host and returns its CompletedProcess; the default runs `true` over
    ssh_run(). A caller that reaches hosts through its own wrapper passes that wrapper, so every attempt goes the
    one way it reaches a host.

    Returns False rather than raising or exiting, because a caller such as the DNS master gate must carry on
    without the host. check_ssh_conn() is the wrong tool there: it exits the process when its retries run out.
    """
    if probe is None:
        def probe(host):
            return ssh_run(host, "true", check=False, capture=True, user=user)
    for attempt in range(max(1, attempts)):
        result = probe(hostname)
        if result.returncode == 0:
            return True
        if result.returncode != SSH_NO_CONNECTION:
            return False
        if attempt + 1 < max(1, attempts):
            time.sleep(delay)
    return False


def require_ssh(hostname, user="root"):
    """die() unless `hostname` answers SSH as `user` (ssh_reachable()'s retries), quoting ssh's own error."""
    last = []

    def probe(host):
        result = ssh_run(host, "true", check=False, capture=True, user=user)
        last[:] = [result]
        return result

    if ssh_reachable(hostname, user=user, probe=probe):
        return
    reason = ((last[0].stderr or last[0].stdout or "").strip() if last else "")
    die("cannot reach '{}' over SSH as {}{}".format(hostname, user, ": " + reason if reason else ""))


def clean_ssh_keys(vm_name, myip):
    """
    Remove stale SSH known-hosts entries for a VM (mirrors clean_ssh_keys).

    Best effort: a host with no ssh-keygen, such as a container running only this library, has no known_hosts worth
    pruning either, so its absence is not an error.
    """
    known = str(Path.home() / ".ssh" / "known_hosts")
    for host in (vm_name, myip):
        try:
            subprocess.run(["ssh-keygen", "-f", known, "-R", host],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except OSError:
            return


def ensure_lab_ssh_key(lab_host_ip, key_path="/root/.ssh/id_lab_ed25519", key_comment="lab-in-a-box"):
    """
    Idempotently generates ONE ed25519 SSH keypair ON lab_host_ip itself —
    never locally, never per-VM. A USB-delivered lab is meant to be reached
    entirely through its own lab-host VM, so one keypair, generated and
    kept there, is what makes "SSH into any VM in this lab" easy for
    whoever receives it: not the operator's own key, and not a separate key
    per node.

    Returns the public key's content (a single line: "ssh-ed25519 <b64> <comment>").
    """
    exists = ssh_run(lab_host_ip, "test -f {}.pub".format(shlex.quote(key_path)), check=False).returncode == 0
    if exists:
        log("- Lab-wide SSH keypair already exists on {} — reusing it".format(lab_host_ip))
    else:
        ssh_run(lab_host_ip, "ssh-keygen -t ed25519 -N '' -C {} -f {}".format(
            shlex.quote(key_comment), shlex.quote(key_path)))
        log("- Generated a new lab-wide SSH keypair on {}".format(lab_host_ip))
    return ssh_output(lab_host_ip, "cat {}.pub".format(shlex.quote(key_path)))


def distribute_lab_ssh_key(lab_host_ip, pubkey, target_ips):
    """
    Installs `pubkey` (from ensure_lab_ssh_key()) into every target VM's
    authorized_keys — idempotent (skips a target that already has the exact
    line).

    Run FROM lab_host_ip, not from wherever this function itself executes:
    the lab-host VM already has SSH access to each nested VM (it just
    created them), while the orchestrator has no direct network
    reachability into whatever internal NAT range those VMs live on. Each
    call is a two-hop SSH (lab_host_ip -> target_ip).

    The key content is passed through stdin at every hop rather than
    embedded in a quoted shell string — a pubkey is a single line with no
    shell metacharacters, but nesting it through two remote shells via
    string interpolation is exactly the kind of thing that's easy to get
    subtly wrong; piping it through avoids the question entirely. POSIX
    `sh`-compatible throughout (no bash-only `<<<`), matching this
    project's general portability stance.
    """
    for target_ip in target_ips:
        remote_cmd = (
            "key=$(cat); "
            "printf '%s' \"$key\" | ssh -o StrictHostKeyChecking=accept-new root@{ip} "
            "'key=$(cat); grep -qxF \"$key\" ~/.ssh/authorized_keys 2>/dev/null "
            "|| echo \"$key\" >> ~/.ssh/authorized_keys'"
        ).format(ip=shlex.quote(target_ip))
        ssh_run(lab_host_ip, remote_cmd, input_text=pubkey)
        log("- Lab SSH key installed on {}".format(target_ip))


def prepare_local_as_kubeclient():
    """Ensure ~/.kube exists for kubeconfig storage (mirrors prepare_local_as_kubeclient)."""
    (Path.home() / ".kube").mkdir(parents=True, exist_ok=True)


def copy_to_hypervisor(remote_host, lab_setup_path, vm_name, config_method="", vm_img_loc=None):
    """
    Copy the provisioning materials needed for the install to the hypervisor.
    Thin wrapper — body moved to backends.LibvirtBackend.push_provisioning_files().
    """
    from backends import LibvirtBackend
    backend = LibvirtBackend(None, remote_host=remote_host, lab_setup_path=lab_setup_path, vm_img_loc=vm_img_loc)
    backend.push_provisioning_files(vm_name, config_method=config_method, vm_img_loc=vm_img_loc)


# ── DNS management ────────────────────────────────────────────────────────────
#
# Bodies moved to services.DNSService — these are thin back-compat wrappers,
# a fresh DNSService() per call (it holds no state). Kept because 9 addon
# scripts + setup_vm.py/destroy_vm.py/k8s.py import these names directly.

def add_to_dns(vm_name, myip, mydomain, mynet_reverse, remote_dns_servers=None, site="", private_ip=""):
    """Add forward (A) and reverse (PTR) DNS records for a VM, at `private_ip` in its own `site`'s view."""
    from services import DNSService
    DNSService().add_to_dns(vm_name, myip, mydomain, mynet_reverse, remote_dns_servers=remote_dns_servers,
                            site=site, private_ip=private_ip)


def del_from_dns(vm_name, myip, mydomain, mynet_reverse, remote_dns_servers=None):
    """Remove forward and reverse DNS records for a VM."""
    from services import DNSService
    DNSService().del_from_dns(vm_name, myip, mydomain, mynet_reverse, remote_dns_servers=remote_dns_servers)


def add_service_dns(definition, clu_name, clu_type, dns_entry, mydomain, remote_dns_servers=None):
    """Add round-robin A records for a cluster service DNS entry."""
    from services import DNSService
    DNSService().add_service_dns(definition, clu_name, clu_type, dns_entry, mydomain,
                                  remote_dns_servers=remote_dns_servers)


def restart_named(remote_servers=None):
    """Restart the local BIND named service and optionally on remote servers."""
    from services import DNSService
    DNSService().restart_named(remote_servers=remote_servers)


def add_dns_to_named_rr(definition, dns_entry, node_name, mydomain, remote_dns_servers=None):
    """Add a single round-robin A record (dns_entry -> node_name's own myip)."""
    from services import DNSService
    DNSService().add_dns_to_named_rr(definition, dns_entry, node_name, mydomain,
                                      remote_dns_servers=remote_dns_servers)


# ── Provisioning files ────────────────────────────────────────────────────────

def prepare_ignition_combustion(
    vm_name, lab_setup_path, root_pwd_hash, root_ssh_key,
    mysource, sourcepath, mydns, myip, mymask, mygw,
    suse_email="", suse_regcode="", suse_url="",
):
    """
    Create Ignition + Combustion provisioning files for a VM. Mirrors
    prepare_ign_and_cmb (bash).

    NOTE: bash substitutes ROOT_SSH_KEY differently in the two output files —
    ignition.ign gets the LOCAL machine's own pubkey (`cat /root/.ssh/id_rsa.pub`,
    read fresh on every call), while combustion gets the `$ROOT_SSH_KEY` config
    variable (the `root_ssh_key` argument here). These can genuinely be
    different values, so both are preserved rather than collapsed into one.
    """
    base = Path(lab_setup_path)
    log("- Create ignition and combustion files for \"{}{}{}\"".format(_RED, vm_name, _RESET))

    root_pub_key = Path("/root/.ssh/id_rsa.pub").read_text().strip()

    ign_out = base / "ignition" / "{}.ign".format(vm_name)
    text = (base / "ignition" / "template").read_text()
    text = (text
            .replace("TEMPLATE_HN", vm_name)
            .replace("ROOT_PWD_HASH", root_pwd_hash)
            .replace("ROOT_SSH_KEY", root_pub_key))
    ign_out.write_text(text)

    cmb_out = base / "combustion" / vm_name
    text = (base / "combustion" / "template").read_text()
    inject = (
        "mysource={}\nsourcepath={}\nmydns={}\nmyip={}\n"
        "mymask={}\nmygw={}\nSUSE_email={}\nSUSE_regcode={}\nSUSE_url={}\n"
    ).format(mysource, sourcepath, mydns, myip, mymask, mygw,
             suse_email, suse_regcode, suse_url)
    text = text.replace("#local vars", "#local vars\n" + inject, 1)
    text = text.replace("ROOT_SSH_KEY", root_ssh_key)
    cmb_out.write_text(text)


def prepare_cloud_init(vm_name, lab_setup_path, variables):
    """
    Create the cloud-init user-data, network-config and meta-data files, with the same behaviour as the bash
    prepare_cloud-init.

    variables : dict of values available to the templates through process_template. ROOT_SSH_KEY is always replaced with the local
                machine's public key. network_renderer defaults to "NetworkManager", the default of SLE Micro, SLES and Leap. It is
                set from the lab JSON, because systemd-networkd is the default on Ubuntu, and a hardcoded value leaves the guest with
                no interfaces.

    An empty or omitted `myip` selects template_network-config-dhcp, instead of the static template. That is used for the
    USB-delivery lab-host VM, whose IP is not known when it is built.

    `_vm_name` is always set from the vm_name argument. It overrides any value the caller passed, so the templates' ${_vm_name}
    references resolve. Without it, the instance-id, local-hostname, fqdn and hostname render empty.
    """
    base = Path(lab_setup_path) / "cloud-init"
    log("- Create cloud-init files for \"{}{}{}\"".format(_RED, vm_name, _RESET))
    render_vars = dict(variables)
    render_vars["_vm_name"] = vm_name
    render_vars["ROOT_SSH_KEY"] = Path("/root/.ssh/id_rsa.pub").read_text().strip()
    render_vars["network_renderer"] = render_vars.get("network_renderer") or "NetworkManager"
    dhcp = not (render_vars.get("myip") or "").strip()
    # A cloud backend leaves both myip and mymac empty. template_network-config-dhcp matches its NIC by mac address, which an empty
    # value would not match. In that case a name-glob template is used instead. A node that has a mymac keeps the mac-matched template.
    no_mac = not (render_vars.get("mymac") or "").strip()
    for kind in ("user-data", "network-config", "meta-data"):
        if kind == "network-config" and dhcp:
            tmpl_name = "network-config-dhcp-nomac" if no_mac else "network-config-dhcp"
        else:
            tmpl_name = kind
        tmpl = base / "template_{}".format(tmpl_name)
        out  = base / "{}_{}".format(vm_name, kind)
        out.write_text(process_template(str(tmpl), render_vars))


# ── virt-customize ───────────────────────────────────────────────────────────
#
# The helper is a self-contained script. It embeds its own ls, cat and network-detection functions and runs entirely on the
# hypervisor over SSH, because virt-customize and virt-ls must run where the qcow2 image lives.

def prepare_virt_customize_for_vm(
    remote_host, vm_img_loc, vm_name, myip, mymask, mygw, mydns, mydomain, mymac,
    vm_root_pass=None, root_pwd_hash=None, root_ssh_key_path=None,
):
    """
    Resolve the root password and SSH pubkey, then delegate to
    prepare_virt_customize(). Mirrors the bash-level prepare_virt_customize
    function (bash:605-669), which only computed these derived values and
    bridged into this same python function via `python3 -c` + env vars +
    base64 — that bridge is unnecessary here since this already runs
    in-process.

    Password fallback chain (identical to bash):
      VM_ROOT_PASS set   → plain password
      else ROOT_PWD_HASH → crypted hash
      else               → plain password "linux" (with a warning)

    Pubkey fallback chain (identical to bash):
      ROOT_SSH_KEY set (a private-key PATH) and "<path>.pub" exists → that pubkey
      else ~/.ssh/id_rsa.pub if it exists
      else no key injected

    NOTE: bash's own `|| fail_with_error` around this call is redundant here —
    prepare_virt_customize() already calls die() itself on failure (same
    message, mentioning vm_name), so there's nothing left for this wrapper
    to catch.
    """
    img = "{}/{}.qcow2".format(vm_img_loc, vm_name)
    prefix = mymask or "24"

    if vm_root_pass:
        pass_type, pass_val = "plain", vm_root_pass
    elif root_pwd_hash:
        pass_type, pass_val = "crypted", root_pwd_hash
    else:
        pass_type, pass_val = "plain", "linux"
        log("WARNING: neither VM_ROOT_PASS nor ROOT_PWD_HASH is set — using default password 'linux'")

    pubkey = None
    if root_ssh_key_path and Path(root_ssh_key_path + ".pub").is_file():
        pubkey = Path(root_ssh_key_path + ".pub").read_text().strip()
    elif Path.home().joinpath(".ssh", "id_rsa.pub").is_file():
        pubkey = Path.home().joinpath(".ssh", "id_rsa.pub").read_text().strip()

    log("- Customising '{}' via virt-customize ({}/{})".format(vm_name, myip, prefix))

    prepare_virt_customize(
        remote_host=remote_host, img_path=img, vm_name=vm_name,
        ip=myip, prefix=prefix, gw=mygw or "", dns=mydns or "",
        domain=mydomain or "", mac=mymac or "",
        pass_type=pass_type, pass_val=pass_val, pubkey=pubkey,
    )


def prepare_virt_customize(
    remote_host, img_path, vm_name,
    ip, prefix, gw, dns, domain, mac,
    pass_type, pass_val,
    pubkey=None,
):
    """
    Configure a QCOW2 image on the hypervisor via virt-customize.

    All guest inspection (virt-ls / virt-cat) and the virt-customize invocation
    run over SSH on remote_host.  Sensitive values are base64-encoded so they
    survive the SSH argument list without word-splitting.

    pass_type : "plain" or "crypted"
    pass_val  : plaintext password or crypt hash (e.g. $6$salt$hash)
    pubkey    : SSH public key string (the full "ssh-rsa AAAA… user@host" line), or None
    """
    log("Customising '{}' via virt-customize ({}/{})".format(vm_name, ip, prefix))

    pass_b64   = base64.b64encode(pass_val.encode()).decode()
    pubkey_b64 = base64.b64encode(pubkey.encode()).decode() if pubkey else ""

    # Build the Python snippet that runs on the hypervisor.
    # Values are embedded using repr() — produces valid Python literals regardless
    # of content (dollar signs, spaces, quotes, newlines).  No env vars, no SSH
    # argument quoting, no word-splitting risk.
    script = """\
import base64, os, re, subprocess, sys, tempfile

img       = {img!r}
vmname    = {vmname!r}
ip        = {ip!r}
prefix    = {prefix!r}
gw        = {gw!r}
dns       = {dns!r}
domain    = {domain!r}
mac       = {mac!r}
pass_type = {pass_type!r}
pass_b64  = {pass_b64!r}
pk_b64    = {pubkey_b64!r}
""".format(
        img=img_path, vmname=vm_name, ip=ip, prefix=str(prefix),
        gw=gw or "", dns=dns or "", domain=domain or "", mac=mac or "",
        pass_type=pass_type, pass_b64=pass_b64, pubkey_b64=pubkey_b64,
    ) + '''

def vls(path):
    r = subprocess.run(["virt-ls", "-a", img, path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return r.stdout.decode("utf-8","replace").splitlines() if r.returncode == 0 else []

def vcat(path):
    r = subprocess.run(["virt-cat", "-a", img, path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return r.stdout.decode("utf-8","replace") if r.returncode == 0 else ""

def _virt_exists(path):
    return subprocess.run(["virt-cat","-a",img,path],stdout=subprocess.PIPE,stderr=subprocess.PIPE).returncode==0

def detect_net():
    # netplan: only if the binary is installed — some cloud images drop .yaml templates without netplan
    if any(f.endswith((".yaml",".yml")) for f in vls("/etc/netplan")):
        if _virt_exists("/usr/sbin/netplan") or _virt_exists("/usr/bin/netplan"):
            return "netplan"
    # network-scripts before nm-keyfile: CentOS 7 has NM installed but uses ifcfg as primary
    if any(f.startswith("ifcfg-") and f!="ifcfg-lo" for f in vls("/etc/sysconfig/network-scripts")):
        return "network-scripts"
    # wicked: binary exists AND its service is enabled (in wants dirs).
    # SLES 16 may have the wicked binary as a compat package but NM is primary —
    # in that case wicked.service is not in the wants symlinks.
    if _virt_exists("/usr/sbin/wicked"):
        wants = (vls("/etc/systemd/system/network.target.wants") +
                 vls("/etc/systemd/system/multi-user.target.wants"))
        if any("wicked" in f.lower() for f in wants):
            return "wicked"
    # cloud-init+NM: SLES 16 uses cloud-init to configure NetworkManager — don't disable it
    if subprocess.run(["virt-ls","-a",img,"/etc/NetworkManager"],stdout=subprocess.PIPE,stderr=subprocess.PIPE).returncode==0:
        if _virt_exists("/usr/bin/cloud-init") or _virt_exists("/usr/sbin/cloud-init"):
            return "cloud-init"
        return "nm-keyfile"
    # wicked binary exists but NM absent and service not in wants — treat as wicked anyway
    if _virt_exists("/usr/sbin/wicked"):
        return "wicked"
    if "interfaces" in vls("/etc/network"): return "ifupdown"
    if any(f.endswith(".network") for f in vls("/etc/systemd/network")): return "systemd-networkd"
    return "unknown"

def _iface_from_udev():
    """Search udev rules in the image for a NAME= assignment matching our MAC."""
    ml = mac.lower()
    if not ml:
        return None
    for rdir in ["/etc/udev/rules.d", "/lib/udev/rules.d", "/usr/lib/udev/rules.d"]:
        for rf in vls(rdir):
            if not rf.endswith(".rules"):
                continue
            for ln in vcat("{}/{}".format(rdir, rf)).splitlines():
                if ml in ln.lower() and "NAME=" in ln:
                    for part in ln.split(","):
                        part = part.strip()
                        if part.startswith("NAME="):
                            return part.split("=",1)[1].strip().strip('"').strip("'")
    return None

def detect_iface(nt):
    ml, mu = mac.lower(), mac.upper()
    if nt == "wicked":
        # Prefer a file that already matches our MAC (LLADDR)
        fs = [f for f in vls("/etc/sysconfig/network") if f.startswith("ifcfg-") and f!="ifcfg-lo"]
        if ml:
            for f in fs:
                c = vcat("/etc/sysconfig/network/"+f)
                if "LLADDR" in c.upper() and ml in c.lower(): return f[len("ifcfg-"):]
        if fs: return fs[0][len("ifcfg-"):]
        # No existing files: try udev rules, else "eth0" (a .link file pins the name at boot)
        return _iface_from_udev() or "eth0"
    if nt == "network-scripts":
        fs = [f for f in vls("/etc/sysconfig/network-scripts") if f.startswith("ifcfg-") and f!="ifcfg-lo"]
        if mu:
            for f in fs:
                c = vcat("/etc/sysconfig/network-scripts/"+f)
                if "HWADDR" in c.upper() and mu in c.upper(): return f[len("ifcfg-"):]
        if fs: return fs[0][len("ifcfg-"):]
        return _iface_from_udev() or "eth0"
    if nt in ("nm-keyfile", "cloud-init"):
        cs = [f for f in vls("/etc/NetworkManager/system-connections") if not f.startswith(".")]
        if not cs: return "eth0"
        c = cs[0]; return c[:-len(".nmconnection")] if c.endswith(".nmconnection") else c
    if nt == "ifupdown":
        for ln in vcat("/etc/network/interfaces").splitlines():
            p = ln.split()
            if p[:1]==["iface"] and len(p)>=2 and p[1]!="lo": return p[1]
        return "eth0"
    if nt == "systemd-networkd":
        ns = [f for f in vls("/etc/systemd/network") if f.endswith(".network")]
        if ns:
            for ln in vcat("/etc/systemd/network/"+ns[0]).splitlines():
                if ln.startswith("Name="): return ln.split("=",1)[1].strip()
        return "eth0"
    if nt == "netplan":
        ys = [f for f in vls("/etc/netplan") if f.endswith((".yaml",".yml"))]
        if ys:
            in_e = False
            for ln in vcat("/etc/netplan/"+ys[0]).splitlines():
                if "ethernets:" in ln: in_e=True; continue
                if in_e and ln.startswith("    ") and not ln.startswith("     "):
                    return ln.strip().rstrip(":")
        return "eth0"
    return "eth0"

def net_config(nt, iface):
    extra = []
    chmod = None
    if nt == "wicked":
        ls = ["STARTMODE='auto'","BOOTPROTO='static'","IPADDR='{}/{}'".format(ip,prefix)]
        if mac:    ls.append("LLADDR='{}'".format(mac))
        if domain: ls.append("DOMAIN='{}'".format(domain))
        if gw: extra.append(("/etc/sysconfig/network/routes","default {} - -\\n".format(gw)))
        return "/etc/sysconfig/network/ifcfg-{}".format(iface), "\\n".join(ls)+"\\n", None, extra
    if nt == "network-scripts":
        ls = ["DEVICE={}".format(iface),"TYPE=Ethernet","BOOTPROTO=none","ONBOOT=yes"]
        if mac:    ls.append("HWADDR={}".format(mac))
        ls += ["IPADDR={}".format(ip),"PREFIX={}".format(prefix)]
        if gw:     ls.append("GATEWAY={}".format(gw))
        if dns:    ls.append("DNS1={}".format(dns))
        if domain: ls.append("DOMAIN={}".format(domain))
        return "/etc/sysconfig/network-scripts/ifcfg-{}".format(iface), "\\n".join(ls)+"\\n", None, extra
    if nt == "nm-keyfile":
        # Use mac-address match only — no interface-name — so NM applies the profile
        # regardless of the predictable interface name (enp1s0, eth0, etc.)
        ls = ["[connection]","id=lab-static","type=ethernet","autoconnect=true","","[ethernet]"]
        if mac: ls.append("mac-address={}".format(mac))
        ls += ["","[ipv4]","method=manual","addresses={}/{}".format(ip,prefix)]
        if gw:     ls.append("gateway={}".format(gw))
        if dns:    ls.append("dns={};".format(dns))
        if domain: ls.append("dns-search={};".format(domain))
        ls += ["","[ipv6]","method=disabled",""]
        return "/etc/NetworkManager/system-connections/lab-static.nmconnection", "\\n".join(ls), "0600", extra
    # cloud-init: network config is written via a NoCloud seed in the vc block — no direct file here
    if nt == "ifupdown":
        ls = ["auto lo","iface lo inet loopback","",
              "auto {}".format(iface),"iface {} inet static".format(iface),
              "    address {}/{}".format(ip,prefix)]
        if gw:     ls.append("    gateway {}".format(gw))
        if dns:    ls.append("    dns-nameservers {}".format(dns))
        if domain: ls.append("    dns-search {}".format(domain))
        return "/etc/network/interfaces", "\\n".join(ls)+"\\n", None, extra
    if nt == "systemd-networkd":
        ls = ["[Match]","MACAddress={}".format(mac) if mac else "Name={}".format(iface),
              "","[Network]","Address={}/{}".format(ip,prefix)]
        if gw:     ls.append("Gateway={}".format(gw))
        if dns:    ls.append("DNS={}".format(dns))
        if domain: ls.append("Domains={}".format(domain))
        return "/etc/systemd/network/10-{}.network".format(iface), "\\n".join(ls)+"\\n", None, extra
    if nt == "netplan":
        ys = [f for f in vls("/etc/netplan") if f.endswith((".yaml",".yml"))]
        npf = ys[0] if ys else "50-lab.yaml"
        ls = ["network:","  version: 2","  ethernets:","    {}:".format(iface),
              "      dhcp4: no","      addresses:","        - {}/{}".format(ip,prefix)]
        if gw: ls.append("      gateway4: {}".format(gw))
        ls.append("      nameservers:")
        if dns:    ls.append("        addresses: [{}]".format(dns))
        if domain: ls.append("        search: [{}]".format(domain))
        return "/etc/netplan/{}".format(npf), "\\n".join(ls)+"\\n", None, extra
    return None, None, None, extra

with tempfile.TemporaryDirectory(prefix="vc_") as tmp:
    nt    = detect_net()
    iface = detect_iface(nt)
    print("    net config: {}, interface: {}".format(nt, iface), flush=True)

    pass_val = base64.b64decode(pass_b64).decode()
    cred_f = os.path.join(tmp, "root_cred")
    open(cred_f,"w").write(pass_val)

    vc = ["virt-customize","-a",img,"--hostname",vmname,
          "--upload","{}:/tmp/.vc_rc".format(cred_f)]

    # SLES 16 reads /etc/hostname (lowercase), but libguestfs --hostname writes the legacy /etc/HOSTNAME on this image. Without
    # /etc/hostname the static hostname stays unset, and systemd falls back to a name from reverse DNS. The file is written
    # directly, in addition to --hostname, because some distributions still read the legacy file.
    vc += ["--run-command", "echo {} > /etc/hostname".format(vmname)]

    if pass_type == "plain":
        vc += ["--run-command",
               r'printf "root:%s\\n" "$(cat /tmp/.vc_rc)" | chpasswd; rm -f /tmp/.vc_rc']
    else:
        vc += ["--run-command",
               r"""awk 'BEGIN{FS=OFS=":"; getline h < "/tmp/.vc_rc"; close("/tmp/.vc_rc")}"""
               r""" /^root:/{$2=h}1' /etc/shadow > /tmp/.vc_sh"""
               r""" && cat /tmp/.vc_sh > /etc/shadow && rm -f /tmp/.vc_sh /tmp/.vc_rc"""
               r""" && awk 'BEGIN{FS=OFS=":"} /^root:/ && $2!="x" && $2!=""{$2="x"}1'"""
               r""" /etc/passwd > /tmp/.vc_pw"""
               r""" && cat /tmp/.vc_pw > /etc/passwd && rm -f /tmp/.vc_pw"""]

    if pk_b64:
        pubkey = base64.b64decode(pk_b64).decode()
        ak_f = os.path.join(tmp, "authorized_keys")
        open(ak_f,"w").write(pubkey)
        vc += ["--ssh-inject","root:file:{}".format(ak_f)]

    if nt in ("wicked", "network-scripts") and mac:
        # Write a systemd .link file to pin the interface name by MAC.
        # NAME= in udev rules is not supported for net renaming in modern systemd;
        # .link files are the correct mechanism (processed by systemd-udevd before wicked starts).
        link_content = "[Match]\\nMACAddress={}\\n\\n[Link]\\nName={}\\n".format(mac.lower(), iface)
        link_f = os.path.join(tmp, "10-lab.link")
        open(link_f, "w").write(link_content)
        vc += ["--run-command", "mkdir -p /etc/systemd/network"]
        vc += ["--upload", "{}:/etc/systemd/network/10-lab.link".format(link_f)]

    if nt == "wicked":
        # Find DHCP ifcfg files in Python (avoids shell quoting issues with regex)
        # and remove them one by one with a simple rm command per file
        dhcp_pat = re.compile(r"BOOTPROTO\\s*=\\s*\\S*(dhcp|auto)", re.IGNORECASE)
        for _f in vls("/etc/sysconfig/network"):
            if not _f.startswith("ifcfg-") or _f == "ifcfg-lo":
                continue
            _content = vcat("/etc/sysconfig/network/" + _f)
            if dhcp_pat.search(_content):
                vc += ["--run-command", "rm -f /etc/sysconfig/network/{}".format(_f)]

    if nt in ("nm-keyfile", "cloud-init"):
        # Prevent NM from auto-generating "Wired connection 1" DHCP for unmatched interfaces
        nm_nodauto_f = os.path.join(tmp, "nm_no_auto")
        open(nm_nodauto_f, "w").write("[main]\\nno-auto-default=*\\n")
        vc += ["--run-command", "mkdir -p /etc/NetworkManager/conf.d /etc/NetworkManager/system-connections"]
        vc += ["--upload", "{}:/etc/NetworkManager/conf.d/99-no-auto-default.conf".format(nm_nodauto_f)]
        for _f in vls("/etc/NetworkManager/system-connections"):
            if _f.startswith("."): continue
            vc += ["--run-command", "rm -f '/etc/NetworkManager/system-connections/{}'".format(_f)]

    if nt == "cloud-init":
        # SLES 16 uses cloud-init + NetworkManager. Use cloud-init properly: write a NoCloud
        # seed with network-config v2 and force the NM renderer so netplan is never called.

        # Remove existing netplan YAMLs — they would trigger the netplan renderer whose
        # binary does not exist on SLES 16 (NM reads them directly without the CLI).
        for _yf in vls("/etc/netplan"):
            if _yf.endswith((".yaml", ".yml")):
                vc += ["--run-command", "rm -f '/etc/netplan/{}'".format(_yf)]
        # Remove legacy sysconfig routes — cloud-init fails parsing "default" as an IP address.
        vc += ["--run-command",
               "rm -f /etc/sysconfig/network/routes /etc/sysconfig/network/ifroute-* 2>/dev/null; true"]

        # Build network-config v2: use 0.0.0.0/0 (not "default") for the default route.
        _nc = ["version: 2", "ethernets:", "  id0:"]
        if mac:
            _nc += ["    match:", "      macaddress: \\"{}\\"".format(mac.lower())]
        _nc += ["    dhcp4: false", "    addresses:", "      - {}/{}".format(ip, prefix)]
        if gw:
            _nc += ["    routes:", "      - to: 0.0.0.0/0", "        via: {}".format(gw)]
        if dns or domain:
            _nc.append("    nameservers:")
            if dns:    _nc.append("      addresses: [{}]".format(dns))
            if domain: _nc.append("      search: [{}]".format(domain))

        _seed = "/var/lib/cloud/seed/nocloud"
        _nc_f  = os.path.join(tmp, "ci-network-config")
        open(_nc_f, "w").write("\\n".join(_nc) + "\\n")
        _meta_f = os.path.join(tmp, "ci-meta-data")
        open(_meta_f, "w").write("instance-id: lab-{}\\nlocal-hostname: {}\\n".format(vmname, vmname))
        _ud_f = os.path.join(tmp, "ci-user-data")
        open(_ud_f, "w").write("#cloud-config\\n")
        vc += ["--run-command", "mkdir -p {}".format(_seed)]
        vc += ["--upload", "{}:{}/network-config".format(_nc_f, _seed)]
        vc += ["--upload", "{}:{}/meta-data".format(_meta_f, _seed)]
        vc += ["--upload", "{}:{}/user-data".format(_ud_f, _seed)]

        # Force NoCloud datasource and NM renderer — prevents cloud-init from using netplan.
        _ci_f = os.path.join(tmp, "ci-lab-cfg")
        open(_ci_f, "w").write(
            "datasource_list: ['NoCloud', 'None']\\n"
            "system_info:\\n  network:\\n    renderers: ['network-manager']\\n"
        )
        vc += ["--run-command", "mkdir -p /etc/cloud/cloud.cfg.d"]
        vc += ["--upload", "{}:/etc/cloud/cloud.cfg.d/99-lab.cfg".format(_ci_f)]

    dest, content, chmod, extras = net_config(nt, iface)
    if dest and content:
        net_f = os.path.join(tmp, "net")
        open(net_f,"w").write(content)
        vc += ["--run-command","mkdir -p {}".format(os.path.dirname(dest))]
        vc += ["--upload","{}:{}".format(net_f,dest)]
        if chmod: vc += ["--chmod","{}:{}".format(chmod,dest)]

    for edest, econtent in extras:
        ef = os.path.join(tmp, os.path.basename(edest))
        open(ef,"w").write(econtent)
        vc += ["--upload","{}:{}".format(ef,edest)]

    if nt == "wicked" and (dns or domain):
        dl = []
        if dns:    dl.append("NETCONFIG_DNS_STATIC_SERVERS='{}'".format(dns))
        if domain: dl.append("NETCONFIG_DNS_STATIC_SEARCHLIST='{}'".format(domain))
        dns_f = os.path.join(tmp,"netconfig_dns")
        open(dns_f,"w").write("\\n".join(dl)+"\\n")
        vc += ["--upload","{}:/tmp/.vc_ncdns".format(dns_f)]
        vc += ["--run-command",
               r"""awk 'BEGIN{FS=OFS="="}"""
               r""" /^NETCONFIG_DNS_STATIC_SERVERS=/ || /^NETCONFIG_DNS_STATIC_SEARCHLIST=/ {next}"""
               r""" 1' /etc/sysconfig/network/config > /tmp/.vc_cfg"""
               r""" && cat /tmp/.vc_ncdns >> /tmp/.vc_cfg"""
               r""" && cat /tmp/.vc_cfg > /etc/sysconfig/network/config"""
               r""" && rm -f /tmp/.vc_cfg /tmp/.vc_ncdns"""]
        vc += ["--run-command","netconfig update -f 2>/dev/null || true"]

    fqdn = "{}.{}".format(vmname, domain) if domain else vmname
    vc += ["--run-command",
           "grep -qF ' {}' /etc/hosts || echo '{} {} {}' >> /etc/hosts".format(
               vmname, ip, vmname, fqdn)]
    vc += ["--run-command",
           "systemctl enable sshd 2>/dev/null || systemctl enable ssh 2>/dev/null || true"]
    vc += ["--run-command",
           r"""mkdir -p /etc/ssh/sshd_config.d"""
           r""" && printf 'PermitRootLogin yes\nPasswordAuthentication yes\n'"""
           r""" > /etc/ssh/sshd_config.d/99-lab.conf"""
           r""" ; sed -i -E"""
           r""" -e 's/^#?\\s*PermitRootLogin\\s+.*/PermitRootLogin yes/'"""
           r""" -e 's/^#?\\s*PasswordAuthentication\\s+.*/PasswordAuthentication yes/'"""
           r""" /etc/ssh/sshd_config 2>/dev/null; true"""]
    if nt != "cloud-init":
        # For non-cloud-init systems: disable cloud-init entirely so it doesn't interfere.
        ci_dis_f = os.path.join(tmp, "ci_disabled")
        open(ci_dis_f, "w").write("")
        vc += ["--run-command", "mkdir -p /etc/cloud"]
        vc += ["--upload", "{}:/etc/cloud/cloud-init.disabled".format(ci_dis_f)]

    # SUSE JeOS appliance images ship a jeos-firstboot wizard that runs on the console at first boot. Without a console it waits
    # forever, so the unit is disabled, as cloud-init is. The disable uses || true, so an image without the unit is unaffected.
    vc += ["--run-command",
           "systemctl disable jeos-firstboot.service jeos-firstboot-snapshot.service 2>/dev/null || true"]

    if "config" in vls("/etc/selinux"):
        vc += ["--selinux-relabel"]

    print("    running virt-customize...", flush=True)
    r = subprocess.run(vc)
    sys.exit(r.returncode)
'''

    # Pipe the script to the hypervisor — all values are already baked in as
    # repr() literals so the remote python3 needs no env vars or extra args.
    result = subprocess.run(
        ["ssh", "-o", "StrictHostKeyChecking=accept-new",
         "root@{}".format(remote_host), "python3 -"],
        input=script.encode(),
    )
    if result.returncode != 0:
        die("virt-customize failed for '{}'".format(vm_name))


def prepare_install_iso(
    vm_name, lab_setup_path, install_type, iso_image,
    mymac, myip, mymask, mygw, mydns, mydomain,
    root_pwd_hash, root_ssh_key=None,
):
    """
    Render the answer file for an install_iso VM: AutoYaST, Kickstart, Preseed or autoinstall. This matches the bash
    prepare_install_iso.

    The file is written to lab_setup_path/install_iso/, which the automation VM's web server already serves over HTTP, so nothing
    is copied to the hypervisor.

    ROOT_SSH_PUBKEY is used by all four install types. It defaults to the automation VM's own ~/.ssh/id_rsa.pub, unless root_ssh_key
    names an existing key file. ROOT_SSH_KEY is provided only as a render variable, for custom templates that refer
    to it. It is not written to authorized_keys, because it can differ from the real key.

    ROOT_PWD_HASH is used as it is. The hash contains '$', and it is not escaped.
    """
    itype = resolve_install_type(install_type, iso_image)

    root_ssh_pubkey = ""
    if root_ssh_key and Path(root_ssh_key + ".pub").is_file():
        root_ssh_pubkey = Path(root_ssh_key + ".pub").read_text().strip()
    elif Path.home().joinpath(".ssh", "id_rsa.pub").is_file():
        root_ssh_pubkey = Path.home().joinpath(".ssh", "id_rsa.pub").read_text().strip()

    log("- Rendering {} answer file for \"{}{}{}\"".format(itype, _RED, vm_name, _RESET))

    if itype == "autoinstall":
        # Ubuntu 22+ subiquity autoinstall — written directly (not via
        # process_template/eval) to keep this well away from any shell
        # re-interpretation of the password hash.
        out_dir = Path(lab_setup_path) / "install_iso" / vm_name
        out_dir.mkdir(parents=True, exist_ok=True)
        user_data = (
            "#cloud-config\n"
            "autoinstall:\n"
            "  version: 1\n"
            "  locale: en_US.UTF-8\n"
            "  keyboard:\n"
            "    layout: us\n"
            "  network:\n"
            "    network:\n"
            "      version: 2\n"
            "      ethernets:\n"
            "        id0:\n"
            "          match:\n"
            "            macaddress: {mymac}\n"
            "          set-name: eth0\n"
            "          dhcp4: no\n"
            "          addresses:\n"
            "            - {mycidr}\n"
            "          gateway4: {mygw}\n"
            "          nameservers:\n"
            "            addresses: [{mydns}]\n"
            "            search: [{mydomain}]\n"
            "  storage:\n"
            "    layout:\n"
            "      name: lvm\n"
            "  user-data:\n"
            "    disable_root: false\n"
            "    ssh_pwauth: true\n"
            "    users:\n"
            "      - name: root\n"
            "        lock_passwd: false\n"
            "        hashed_passwd: {root_pwd_hash}\n"
            "        ssh_authorized_keys:\n"
            "          - {root_ssh_pubkey}\n"
            "  ssh:\n"
            "    install-server: true\n"
            "    allow-pw: true\n"
            "  late-commands:\n"
            "    - mkdir -p /target/etc/ssh/sshd_config.d\n"
            "    - printf 'PermitRootLogin yes\\nPasswordAuthentication yes\\n' > /target/etc/ssh/sshd_config.d/99-lab.conf\n"
            # The autoinstall config has no identity section, because that would create a default user. identity is the only
            # autoinstall setting for /etc/hostname, so the hostname is set by this late command instead. meta-data's local-hostname
            # does not apply here, because the NoCloud seed is detached before the first real boot.
            # vm_name is quoted, because this late command runs as a shell command in the target.
            "    - echo \"{vm_name}\" > /target/etc/hostname\n"
        ).format(
            # The values of the hand-built #cloud-config document are escaped with yaml_scalar(), so a value containing a colon or
            # newline cannot add keys to the document.
            mymac=yaml_scalar(mymac), mycidr=yaml_scalar("{}/{}".format(myip, mymask)),
            mygw=yaml_scalar(mygw), mydns=yaml_scalar(mydns), mydomain=yaml_scalar(mydomain),
            root_pwd_hash=yaml_scalar(root_pwd_hash), root_ssh_pubkey=yaml_scalar(root_ssh_pubkey),
            vm_name=vm_name,
        )
        (out_dir / "user-data").write_text(user_data)
        (out_dir / "meta-data").write_text(
            "instance-id: {}\nlocal-hostname: {}\n".format(vm_name, vm_name))
    else:
        ext = {"autoyast": "xml", "kickstart": "ks", "preseed": "preseed"}.get(itype)
        tpl = Path(lab_setup_path) / "install_iso" / "template_{}".format(itype)
        out = Path(lab_setup_path) / "install_iso" / "{}.{}".format(vm_name, ext)
        if not tpl.is_file():
            die("install_iso template not found: {}".format(tpl))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(process_template(str(tpl), {
            "ROOT_PWD_HASH": root_pwd_hash,
            "ROOT_SSH_KEY": root_ssh_key or "",
            "ROOT_SSH_PUBKEY": root_ssh_pubkey,
            "_vm_name": vm_name,
            "myip": myip, "mymask": mymask, "mygw": mygw,
            "mydns": mydns, "mydomain": mydomain, "mymac": mymac,
        }))


# ── Helm ──────────────────────────────────────────────────────────────────────

def setup_helm(hostname, clu_name, online=False, automation_host="automation"):
    """
    Install Helm on a remote Kubernetes node, as the bash setup_helm does.

    online=True downloads directly from GitHub. online=False downloads from the automation VM. The default is False, which matches
    the bash behaviour when the `online` field is absent. The automation VM URL and certificate check follow lab_creation.cfg's
    PROVISIONING_BASE_URL and PROVISIONING_TLS_VERIFY (see libs/provisioning.py).
    """
    log("Setting up Helm on cluster '{}'".format(clu_name))
    # pipefail and curl -f: a script that cannot be fetched fails the command, instead of an empty one that bash
    # runs successfully.
    if online:
        ssh_run(hostname, "set -o pipefail; "
                          "curl -fsSL https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash")
    else:
        from primary import load_config
        config = load_config()
        base = provisioning.base_url(automation_host, config.get("PROVISIONING_BASE_URL", ""))
        tls = provisioning.curl_tls_option(base, provisioning.tls_verify(config.get("PROVISIONING_TLS_VERIFY", "")))
        fetch = " ".join(filter(None, ["curl", "-fsS", tls, "{}/helm/install_helm.sh".format(shlex.quote(base))]))
        ssh_run(hostname, "set -o pipefail; {} | LAB_PROVISIONING_URL={} LAB_CURL_TLS={} bash -".format(
            fetch, shlex.quote(base), tls))


def helm_repo_add(hostname, repo_name, repo_url):
    """Add and update a Helm repository on a remote node (mirrors helm_repo_add)."""
    log("Adding Helm repo '{}'".format(repo_name))
    ssh_run(hostname, "helm repo add {} {}".format(repo_name, repo_url))
    ssh_run(hostname, "helm repo update")


# ── Template processing ───────────────────────────────────────────────────────

def process_template(template_file, variables):
    """
    Render a template file exactly as bash's process_templates does:
    `eval "cat <<EOF\n$(cat template_file)\nEOF\n"` — i.e. full unquoted-heredoc
    expansion: $VAR / ${VAR} substitution AND $(...) / `...` command
    substitution, using the given variables as environment.

    Shells out to bash to run that exact construct rather than hand-porting
    heredoc/eval semantics in Python. This matters: some templates (e.g.
    cloud-init.template_user-data, install_iso.template_kickstart) use $(...)
    command substitution, which Python's string.Template cannot express at
    all — a previous version of this function used string.Template and would
    have silently left those command substitutions un-expanded. Shelling out
    is the only way to guarantee identical output without a way to test this
    live.

    Args:
        template_file : path to the template file.
        variables     : dict of variable name -> value, exported into the
                         subshell's environment for the expansion.

    Returns the expanded text.
    """
    script = 'eval "cat <<EOF\n$(cat {})\nEOF\n"'.format(shlex.quote(str(template_file)))
    env = os.environ.copy()
    env.update({k: "" if v is None else str(v) for k, v in variables.items()})
    # stdout=PIPE, stderr=PIPE and universal_newlines=True, because capture_output and text need Python 3.7 or later, and the
    # test suite runs on 3.6.
    result = subprocess.run(["bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, env=env)
    if result.returncode != 0:
        die("process_template failed on '{}': {}".format(template_file, result.stderr.strip()))
    return result.stdout


# ── Salt ──────────────────────────────────────────────────────────────────────

def setup_salt(vm_name, salt_states, lab_setup_path):
    """
    Create a salt-ssh roster and state files for a VM (mirrors setup_salt).

    salt_states : Space-separated list of state names.
    """
    salt_dir = Path.home() / "salt-ssh"
    (salt_dir / "states").mkdir(parents=True, exist_ok=True)

    (salt_dir / "roster").write_text(
        "managed:\n"
        "  host: {}\n"
        "  user: root\n"
        "  sudo: False\n"
        "  priv: {}/.ssh/id_rsa\n".format(vm_name, Path.home())
    )

    for state in salt_states.split():
        tmpl = Path(lab_setup_path) / "salt-ssh" / state
        out  = salt_dir / "states" / state
        out.write_text(process_template(str(tmpl), {"_vm_name": vm_name}))


# ── Misc ──────────────────────────────────────────────────────────────────────

def reboot_vm(virt_srv, vm_name, remote_host=None):
    """
    Reboot a VM, forcing a power cycle if it doesn't respond within 120s.
    Thin wrapper — body moved to backends.LibvirtBackend.reboot_vm().

    remote_host: optional; the KVM host that runs virsh for the fallback
    used when the guest is not reachable over SSH.
    """
    from backends import LibvirtBackend
    LibvirtBackend(virt_srv, remote_host=remote_host).reboot_vm(vm_name)


# ── Internal helpers ──────────────────────────────────────────────────────────

def _detect_dns():
    try:
        for line in Path("/etc/resolv.conf").read_text().splitlines():
            m = re.match(r'^nameserver\s+([\d.]+)', line)
            if m:
                return m.group(1)
    except IOError:
        pass
    return ""


def _detect_gateway():
    result = subprocess.run(
        ["ip", "route", "list", "to", "default"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        universal_newlines=True, check=False,
    )
    m = re.search(r'via\s+([\d.]+)', result.stdout)
    return m.group(1) if m else ""


def _detect_domain():
    import socket as _socket
    fqdn  = _socket.getfqdn()
    short = _socket.gethostname().split(".")[0]
    return fqdn[len(short) + 1:] if fqdn.startswith(short + ".") else ""


def _reverse_ip(ip):
    parts = ip.split(".")
    return ".".join(reversed(parts[:-1])) if len(parts) == 4 else ""


def _detect_netmask():
    """
    Return the CIDR prefix length of the default-route network device.
    Mirrors load_vm_vars' mymask auto-detect (bash used `ip -o -f inet addr
    show ${_default_dev} | egrep ... | ipcalc -p ... | cut -d= -f2` — same
    end result via a shorter path: the device is the same one carrying the
    default route, already needed for _detect_gateway, and its prefix length
    is directly in `ip -o addr show` output, no ipcalc round-trip needed).
    """
    route = subprocess.run(
        ["ip", "route", "list", "to", "default"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        universal_newlines=True, check=False,
    ).stdout
    dev_match = re.search(r"\bdev\s+(\S+)", route)
    if not dev_match:
        return ""
    addr = subprocess.run(
        ["ip", "-o", "-f", "inet", "addr", "show", dev_match.group(1)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        universal_newlines=True, check=False,
    ).stdout
    m = re.search(r"inet\s+[\d.]+/(\d{1,2})", addr)
    return m.group(1) if m else ""
