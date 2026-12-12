#!/usr/bin/env python3.11
# Part of lab-in-a-box, it will setup a Lab
# Author/s: Raul Mahiques
# License: GPLv3
#
# Python equivalent of scripts/setup_lab.sh — calls the python libraries
# (lab_creation, k8s, primary) directly, in-process. No bash is sourced or
# executed by this script for the DNS/VM/Kubernetes/addon phases below.
# destroy_vm.py/setup_vm.py are still invoked as separate processes for VM
# create/destroy, matching bash's own architecture (setup_lab.sh always called
# destroy_vm.sh/setup_vm.sh as separate scripts too, never sourced them).
# install_<addon> scripts are likewise separate processes, exactly as in bash.

"""
setup_lab.py — provision all VMs defined in a lab definition file, set up
Kubernetes clusters, and install cluster-level and VM-level addons in order.

Usage:
    setup_lab.py [--keep] [--debug] [--parallel[=N]] [--cloud-account <name>] <lab.json>
    setup_lab.py [options] --example <name>
    setup_lab.py --list-examples [--json]
"""

__version__ = "__LABVERSION__"

import atexit
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

for _candidate in ("/usr/local/lib/lab_creation", str(Path(__file__).resolve().parent.parent / "libs")):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import primary  # noqa: E402
import migrations  # noqa: E402
import lab_creation as lc  # noqa: E402
import k8s  # noqa: E402
import targets  # noqa: E402
import addon_common as ac  # noqa: E402
import apps  # noqa: E402
import lab_cost  # noqa: E402
import lab_examples  # noqa: E402
import lab_registry  # noqa: E402
import lab_secrets  # noqa: E402
import qr_util  # noqa: E402
import spacecmd_common as sc  # noqa: E402
import services  # noqa: E402
import backends  # noqa: E402
import harvester  # noqa: E402
import images  # noqa: E402
import ipalloc  # noqa: E402
import ssh_keys  # noqa: E402
from destroy_vm import destroy_vm  # noqa: E402
from setup_vm import ensure_cloud_dns_ready, provision_vm, refresh_kept_node_dns  # noqa: E402

_HELP_TEXT = """\
Usage: setup_lab.py [--keep] [--debug] [--parallel[=N]] [--cloud-account <name>] <lab.json>
       setup_lab.py [same options] --example <name>
       setup_lab.py --list-examples [--json]

Provisions all VMs defined in the lab definition file, sets up Kubernetes
clusters, and installs cluster-level and VM-level addons in order.

Options:
  --help, -h
            Print this help and exit, wherever the option appears.
  --list-examples [--json]
            Print the example labs this installation offers as starting
            points, one per line with its VM and Kubernetes-cluster counts,
            its add-ons and its description, and exit. They come from two
            directories: the labs lab-in-a-box ships
            (/usr/share/lab_creation/examples) and this operator's own
            (lab_creation.cfg's EXAMPLE_LABS_DIR, by default
            /etc/lab_creation/examples), where a file of the same name
            replaces a shipped one. --json prints the same list as JSON,
            including the file each one was read from.
  --example <name>
            Build one of the example labs (--list-examples names them)
            instead of a file of your own. The definition is written to a
            temporary file for the run and removed afterwards, so nothing is
            left behind; tear the lab down again with destroy_lab.py
            --example <name>. An example that names a cloud account of its
            own, or none at all, follows the same rules as any lab:
            --cloud-account decides for this run, and with neither it is the
            one credentials file that matches the backend.
  --keep    Skip VMs that already exist, are running, match the defined IP and
            MAC address, and are accessible via SSH with default credentials.
            Without this flag (default) every VM is destroyed and recreated.
            A Harvester cluster that names no harvester_token is rebuilt whole
            even with this flag: its token is generated when it is created.
  --debug   Stream the full output of every command that is run. Without it
            (default) only lab-in-a-box's own messages are shown; a command's
            output is still shown if it fails or emits a warning/error. Also
            drops ssh/scp's -q so their own connection errors are shown, and
            exports LAB_DEBUG=1 so addon installers run by this command (or
            run by hand with LAB_DEBUG=1 set) behave the same. Always
            on, regardless of this flag, when LAB_STATUS_JOB/LAB_STATUS_TOKEN
            are set in the environment (a run launched behind the webui's
            live status page) — see _debug_wanted().
  --cloud-account <name>
            Use cloud account <name> (a credentials file under
            /etc/lab_creation/credentials/) for every cloud node of this run.
            Takes precedence over "cloud_account" in the lab definition, which
            lets one lab file be shared between operators with their own
            accounts. Required when several credentials files match a node's
            backend, since those are separate platforms with their own region,
            network, images and addresses, and there is no right one to guess.
  --parallel[=N]
            Create up to N VMs at once instead of one at a time (default
            without this flag: strictly sequential). Bare --parallel uses a
            default of 4 concurrent workers. Only the VM-CREATION phase runs
            in parallel — Kubernetes cluster setup and addon installation
            still run sequentially, in JSON declaration order, since several
            addons depend on another node's own addon having completed
            first (e.g. client_registration needs its server's own smlm/
            uyuni addon already installed).

The lab definition JSON must contain:
  nodes      — map of VM hostname → node config (myip, mymac, kcluster, …)
  common     — shared VM settings (SOURCE_IMAGE, VM_MEM, VM_DSK, VM_CPU, …)
  kclusters  — map of cluster name → cluster config (clu_type, addons, …)
  <addon>    — one section per addon listed in kclusters[x].addons or nodes[x].addons

Add-on scripts (install_<addon>) are taken from this program's own directory
first, so a repository checkout runs its own add-ons, then from PATH.
Run 'install_<addon> --help' for the options accepted by each addon section.
Run 'setup_lab.py --input-definition [json|yaml]' for the machine-readable schema.
"""


class _RunReport:
    """
    Collects the outcome of each node, cluster and addon during a setup_lab() run, so print_summary() can show what succeeded and what
    needs a fix. Without it, a failed node or addon appeared only as a warning in the middle of the run.

    Statuses: nodes are "created", "reused", "existing" or "FAILED". clusters are "ok" or "FAILED". addons are "ok" or "FAILED (exit N)".

    Warnings and errors are free-text lines from the preflight and from non-fatal failures. The summary repeats them, so the log need
    not be searched for what to fix. Secrets are what the add-ons generated (libs/lab_secrets.py), {label: value}, kept in
    secrets_file.
    """

    def __init__(self):
        self.nodes = []      # list of (name, status)
        self.clusters = []   # list of (name, status)
        self.addons = []     # list of (scope, name, status)
        self.warnings = []   # list of str
        self.errors = []     # list of str
        self.resources = None  # (cpu, mem_mib, disk_gib, node_count) or None
        self.cost = []         # lab_cost.render() lines; empty for a lab with no cloud node
        self.secrets = {}      # {label: value}
        self.secrets_file = ""

    def add_node(self, name, status):
        self.nodes.append((name, status))

    def add_cluster(self, name, status):
        self.clusters.append((name, status))

    def add_addon(self, scope, name, status):
        self.addons.append((scope, name, status))

    def add_warning(self, msg):
        self.warnings.append(msg)

    def add_error(self, msg):
        self.errors.append(msg)

    @property
    def failed(self):
        return (bool(self.errors)
                or any(s == "FAILED" for _, s in self.nodes)
                or any(s == "FAILED" for _, s in self.clusters)
                or any(s.startswith("FAILED") for _, _, s in self.addons))

    @property
    def pending(self):
        """True when some addon handed off to a background forever-retry worker instead of actually
        finishing (status "pending" — see _run_addon()'s caller). Distinct from `failed`: nothing is
        broken, but the lab is not fully usable yet either, so the final banner must not claim
        "everything OK" while this is true."""
        return any(s == "pending" for _, _, s in self.addons)


# Module-level: reset at the top of every setup_lab() run. The phase
# functions append to this as they go; main() reads .failed for its exit code.
_report = _RunReport()


_RULE = "═" * 64


def _node_access_lines(definition):
    """
    One line per node in `definition`: its current IP (resolved via DNS — the one address source that
    works the same way regardless of backend, since add_to_dns() records it there for every node once
    created) and an ssh command, with a password ONLY when one is explicitly configured (node-level or
    common VM_ROOT_PASS) — never guessed. A node whose IP doesn't resolve yet (not created, or DNS hasn't
    propagated) says so instead of showing a stale or made-up address.
    """
    import socket
    common = (definition or {}).get("common", {}) or {}
    lines = []
    for name, cfg in sorted(((definition or {}).get("nodes", {}) or {}).items()):
        cfg = cfg or {}
        try:
            ip = socket.gethostbyname(name)
        except OSError:
            ip = None
        pw = cfg.get("VM_ROOT_PASS") or common.get("VM_ROOT_PASS")
        if ip:
            line = "  {} — {}ssh root@{}{}".format(name, lc._WHITE, ip, lc._RESET)
            line += " (password: {})".format(pw) if pw else ""
        else:
            line = "  {} — IP not resolvable yet (DNS not propagated, or not created)".format(name)
        lines.append(line)
    if not any(cfg.get("VM_ROOT_PASS") or common.get("VM_ROOT_PASS") for cfg in
               (definition or {}).get("nodes", {}).values()):
        lines.append("  (no plaintext password is configured for any node — see ROOT_PWD_HASH/"
                      "ROOT_SSH_KEY in lab_creation.cfg, or this lab's own VM_ROOT_PASS, for how to log in)")
    return lines


def print_summary(definition=None):
    """Print a simple end-of-run summary of _report, grouped by outcome, with
    anything that FAILED in red so it stands out. Set apart from the execution
    log above by a full-width rule. Called once at the end of setup_lab() (and
    by main() if a preflight check aborts the run early). `definition`, when
    given, adds an Access section with each node's current IP and how to log in —
    omitted (not guessed) when not given, e.g. a preflight abort before it's loaded."""
    r = _report
    print("\n\n{}{}\n  LAB SUMMARY\n{}{}".format(lc._WHITE, _RULE, _RULE, lc._RESET))

    if r.resources:
        cpu, mem, disk, ncount = r.resources
        print("Resources: {} vCPU, {} MiB RAM, {} GiB disk across {} node(s)".format(
            cpu, mem, disk, ncount))

    for line in r.cost:
        print(line)

    if not (r.nodes or r.clusters or r.addons):
        print("  (nothing was provisioned)")

    def _grouped(pairs):
        out = {}
        for label, status in pairs:
            out.setdefault(status, []).append(label)
        return out

    if r.nodes:
        g = _grouped(r.nodes)
        print("Nodes ({}):".format(len(r.nodes)))
        seen = []
        for status in ("created", "reused", "existing", "FAILED"):
            if status in g:
                seen.append(status)
                col = lc._RED if status == "FAILED" else (lc._GREEN if status == "created" else "")
                rst = lc._RESET if col else ""
                print("  {}{:<8}{} {}".format(col, status, rst, ", ".join(sorted(g[status]))))
        for status in g:  # any unexpected status value, don't hide it
            if status not in seen:
                print("  {:<8} {}".format(status, ", ".join(sorted(g[status]))))

    if r.clusters:
        g = _grouped(r.clusters)
        print("Clusters ({}):".format(len(r.clusters)))
        for status in sorted(g):
            col = lc._RED if status == "FAILED" else lc._GREEN
            print("  {}{:<8}{} {}".format(col, status, lc._RESET, ", ".join(sorted(g[status]))))

    if r.addons:
        g = {}
        for scope, name, status in r.addons:
            g.setdefault(status, []).append("{} ({})".format(name, scope))
        print("Addons ({}):".format(len(r.addons)))
        for status in sorted(g):
            col = lc._GREEN if status == "ok" else (lc._ORANGE if status == "pending" else lc._RED)
            print("  {}{:<16}{} {}".format(col, status, lc._RESET, ", ".join(g[status])))

    if definition is not None and (definition.get("nodes") or {}):
        print("Access:")
        for line in _node_access_lines(definition):
            print(line)

    if r.secrets:
        for line in _secret_lines(r.secrets, r.secrets_file, bool(os.environ.get("LAB_STATUS_JOB"))):
            print(line)

    if r.warnings:
        print("{}Warnings ({}):{}".format(lc._ORANGE, len(r.warnings), lc._RESET))
        for w in r.warnings:
            print("  {}•{} {}".format(lc._ORANGE, lc._RESET, w))

    if r.errors:
        print("{}Errors ({}):{}".format(lc._RED, len(r.errors), lc._RESET))
        for e in r.errors:
            print("  {}•{} {}".format(lc._RED, lc._RESET, e))

    url = _status_page_url()
    if url:
        print("\nLive status page (share the link or QR code — no login needed, only whoever holds this "
              "exact link can open it, and only over HTTPS):")
        print("  " + url)
        art = qr_util.render_ascii(url)
        if art:
            print(art)

    print("")
    if r.failed:
        print("{}✗ Lab setup finished WITH FAILURES{} — see the Errors list and the entries "
              "marked FAILED above for what to fix.".format(lc._RED, lc._RESET))
    elif r.pending:
        print("{}… Lab setup finished, but it is NOT fully usable yet{} — one or more addons are still "
              "waiting on a background retry (see the "
              "\"pending\" entries above and their own log under /var/log/lab-in-a-box/forever-retry/). "
              "This is normal for a fresh deploy (SMLM channel sync can take hours); check back on the "
              "live status page.".format(lc._ORANGE, lc._RESET))
    elif r.warnings:
        print("{}✓ Lab setup finished — OK, with {} warning(s){} (see the Warnings list above).".format(
            lc._GREEN, len(r.warnings), lc._RESET))
    else:
        print("{}✓ Lab setup finished — everything OK{}.".format(lc._GREEN, lc._RESET))
    print("{}{}{}".format(lc._WHITE, _RULE, lc._RESET))


def _debug_wanted(args):
    """
    True when addon output should stream live (lc.set_debug()'s argument): either --debug was passed, or
    this run was launched behind the live status page (LAB_STATUS_JOB/LAB_STATUS_TOKEN — see
    lab_builder_helper.py's lab-create). The latter always streams, regardless of --debug: someone is
    actively watching that page, and _run_addon()'s normal quiet-by-default capture means the page would
    otherwise show nothing new for the entire length of a long addon (confirmed live 2026-11-03 —
    install_smlm ran 45+ minutes with zero new log lines while real work was happening). A bare CLI run
    with neither set keeps the original quiet default untouched.
    """
    return "--debug" in args or bool(os.environ.get("LAB_STATUS_JOB") and os.environ.get("LAB_STATUS_TOKEN"))


def _secret_lines(secrets, path, shared):
    """
    The summary's lines for the generated `secrets` ({label: value}) kept in `path`. In a lab-builder job (`shared`)
    the run's log is what the status page shows to whoever holds its link, so only the labels are listed and the
    values are left to the file and to the lab-builder, which shows them to the user who created the lab.
    """
    lines = ["Generated secrets ({}), kept in {} until the lab is destroyed:".format(len(secrets), path)]
    for label in sorted(secrets):
        lines.append("  {}".format(label) if shared else "  {}: {}".format(label, secrets[label]))
    if shared:
        lines.append("  (their values are shown in the lab-builder to the user who created this lab)")
    return lines


def _status_page_url():
    """
    The public live-status page for this run, or None when there isn't one.

    Only set when this run was launched as a lab-builder-helper job (LAB_STATUS_JOB/LAB_STATUS_TOKEN in
    the environment — see scripts/lab_builder_helper.py's lab_create()); a bare CLI run has no such page
    to point to. The job id and token are already URL-safe (job: NAME_RE in lab_builder_helper.py; token:
    secrets.token_urlsafe()), so no extra quoting is needed.
    """
    job = os.environ.get("LAB_STATUS_JOB")
    token = os.environ.get("LAB_STATUS_TOKEN")
    if not job or not token:
        return None
    import socket
    return "https://{}/lab-builder/status.html?job={}&token={}".format(socket.getfqdn(), job, token)


def _lab_resources(definition):
    """(cpu, mem_mib, disk_gib, node_count) for the whole lab — thin wrapper over
    lc.total_lab_resources() that also carries the node count, for the summary."""
    try:
        cpu, mem, disk = lc.total_lab_resources(definition)
    except Exception:
        cpu, mem, disk = 0, 0, 0
    return (cpu, mem, disk, len(definition.get("nodes", {}) or {}))


def _addon_status(rc, started_at):
    """
    "ok", "pending" or "FAILED (exit N)" for an addon that exited `rc`, launched at `started_at`
    (time.time()-style, taken right before running it). "pending" — a real status distinct from both —
    is when the addon exited 0 but, while it ran, handed some step off to a background forever-retry
    worker instead of actually finishing (sc.forever_retry_handoff_since()); print_summary() colors it
    orange and the final banner stops short of claiming "everything OK" when any addon is in this state.
    """
    if rc != 0:
        return "FAILED (exit {})".format(rc)
    if sc.forever_retry_handoff_since(started_at):
        return "pending"
    return "ok"


def _run_addon(cmd, env):
    """
    Run an addon installer (`install_<addon> [--validate] <lab-file>`).

    Default (no --debug): its stdout/stderr are captured and only printed if it
    exits non-zero or its output looks like it contains a warning/error — so a
    clean run shows only lab-in-a-box's own progress lines. With --debug the
    output streams through live. Returns the CompletedProcess either way.
    """
    if lc.debug_enabled():
        return subprocess.run(cmd, env=env)
    r = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       universal_newlines=True)
    out = (r.stdout or "").rstrip()
    if out and (r.returncode != 0 or lc._looks_noisy(out)):
        print(out)
    return r


def _dispatch_addons_with_retry(addon_list, attempt):
    """
    Run every entry of `addon_list` via `attempt(entry) -> real exit code`, retrying any that
    signalled addon_common.DEPENDENCY_NOT_READY_EXIT_CODE once every other entry in the SAME pass
    has had its own turn — so an addon listed before the one it depends on (e.g. "appcollection"
    before "rancher" on the same kcluster) still succeeds once the dependency catches up, instead
    of requiring the lab author to get the array order exactly right.

    Stops once either nothing is left pending, or a full pass makes no further progress (nothing
    newly resolved — succeeded or hard-failed) at all; what's still pending at that point is
    returned, in original order, for the caller to report as failed (its dependency never showed
    up, even after everything else got a chance to run). `attempt()` is responsible for its own
    success/hard-failure reporting as a side effect each time it's actually called; this function
    never reports anything itself — a still-pending entry at the end was NOT reported by attempt()
    (it only reports resolved outcomes), so the caller must report those itself.
    """
    pending = list(addon_list)
    while pending:
        deferred = [entry for entry in pending if attempt(entry) == ac.DEPENDENCY_NOT_READY_EXIT_CODE]
        if not deferred or len(deferred) == len(pending):
            return deferred
        pending = deferred
    return []


def _merged_env(definition, config, defaults, vm_name):
    """
    Merge defaults + cfg + per-VM JSON vars, in bash's actual precedence
    order (JSON wins — load_vm_vars runs last in the bash pipeline).
    """
    env = {}
    env.update(defaults)
    env.update(config)
    env.update(lc.load_vm_vars(definition, vm_name))
    return env


def validate_addon_configs(definition, lab_file, issues_out=None):
    """
    Run `install_<addon> --validate <lab_file>` for every addon in the lab definition: kclusters[x].addons and nodes[x].addons,
    collected by apps.collect_addon_names(). This happens before any VM or cluster work starts.

    Each addon's validators check its configuration values, such as a namespace. Without this step, the checks run only when an operator
    runs them by hand, and an invalid value surfaces after VMs and clusters already exist. The issues are collected and reported once,
    as validate_lab_definition() does. One bad addon configuration does not leave a half-deployed lab.

    An addon with nothing to validate exits 0, as it does when run by hand.

    Returns True if every addon validates. Raw issue lines are appended to issues_out when it is given. setup_lab.py adds them to the
    Errors list of the summary.
    """
    addon_names = apps.collect_addon_names(definition)
    if not addon_names:
        return True

    issues = []
    for addon in addon_names:
        installer = apps.addon_installer(addon)
        if not installer:
            issues.append("  {}[ERROR]{} addon '{}': install_{} not found".format(
                lc._RED, lc._RESET, addon, addon))
            continue
        status = apps.status_warning(apps.load_plugin(addon))
        if status:
            lc.warn(status)
        r = subprocess.run([installer, "--validate", lab_file],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        if r.returncode != 0:
            for line in (r.stdout or "").splitlines():
                issues.append("  addon '{}': {}".format(addon, line))

    if issues_out is not None:
        issues_out.extend(issues)

    if issues:
        print("\n".join(issues))
        print("{}✗ Addon-config preflight FAILED{} — fix the above before proceeding.".format(
            lc._RED, lc._RESET))
        return False
    print("{}✓ Addon-config preflight passed{} — {} addon(s) checked.".format(
        lc._GREEN, lc._RESET, len(addon_names)))
    return True


def phase_check_kvm_space(definition, config, iso_loc, vm_img_loc, keep):
    """
    Stop before anything is created when the KVM hosts cannot hold the lab: the disks of every VM it creates there
    (VM_DSK and extra_disks) plus the base images still to download, against the hosts' free space
    (lc.kvm_space_shortfall()). A host that does not answer is skipped with a warning; the preflight reports it.
    """
    common = definition.get("common") or {}
    vm_disks, hosts = {}, set()
    for vm_name, node in (definition.get("nodes") or {}).items():
        node = node or {}
        try:
            on_kvm = (backends.effective_backend_name(definition, config, vm_name)
                      in backends.HYPERVISOR_BACKEND_NAMES)
        except SystemExit:
            on_kvm = False
        if not on_kvm or targets.is_existing_node(node):
            continue
        size = str(node.get("VM_DSK") or common.get("VM_DSK") or "").strip()
        vm_disks[vm_name] = (int(size) if size.isdigit() else 0) + sum(
            disk["size"] for disk in backends.data_disks_of(definition, vm_name))
        hosts.update(lc.image_source_hosts(definition, vm_name, config))
    if not vm_disks or not hosts:
        return
    downloads = sorted({(image, url) for _, image, url, _, _ in lc.image_download_requests(definition)})
    spaces = {}
    for host in sorted(hosts):
        try:
            spaces[host] = lc.kvm_host_space(host, iso_loc, vm_img_loc, sorted(vm_disks), downloads)
        except RuntimeError as e:
            lc.warn("{}; the disk space check leaves it out".format(e))
    shortfall = lc.kvm_space_shortfall(spaces, vm_disks, keep) if spaces else ""
    if shortfall:
        lc.die(shortfall)


def phase_fetch_images(definition, config, iso_loc):
    """
    Download every base image a node declares as a URL in SOURCE_IMAGE
    (see lc.image_download_requests()) into ISO_LOC on each KVM host that node can be created on,
    before the preflight looks for it there. Already-verified copies are kept;
    see lc.fetch_source_image().
    """
    requests = lc.image_download_requests(definition)
    if not requests:
        return
    lc.log("Fetching base images")
    lc._level += 1
    done = set()
    for vm_name, image, url, sha256, sha256_url in requests:
        for host in lc.image_source_hosts(definition, vm_name, config):
            if (host, image) in done:
                continue
            state = lc.fetch_source_image(host, iso_loc, image, url, sha256, sha256_url)
            lc.log("  {} on {}: {}".format(image, host, state))
            done.add((host, image))
    lc._level -= 1


def phase_services(definition, config, defaults):
    """
    Configure+enable every service listed in common.services (optional;
    absent means today's implicit default of nothing new — DNS/HTTP are
    already running from the automation VM's own bootstrap). Order runs
    before phase_create_vms so PXE/DHCP infrastructure is ready before any
    node might try to boot from it.
    """
    service_names = definition.get("common", {}).get("services") or []
    if not service_names:
        return
    lc.log("Configuring lab services")
    lc._level += 1
    for name in service_names:
        svc = services.get(name, lab_setup_path=defaults.get("LAB_SETUP_PATH", "/srv/www/htdocs/lab_creation"))
        lc.log("Service \"{}{}{}\"".format(lc._RED, name, lc._RESET))
        svc.install()
        svc.configure(definition, config)
        svc.enable()
    lc._level -= 1


def phase_dns(definition, remote_dns_servers):
    lc.log("Add Kubernetes cluster DNS entries")
    lc._level += 1
    for clu_name in k8s.list_kclusters(definition):
        clu_cfg = k8s.load_kclu_vars(definition, clu_name)
        k8s.add_kclu_dns(definition, clu_name, clu_cfg.get("clu_type", ""), clu_cfg.get("mydomain", ""),
                          remote_dns_servers=remote_dns_servers)
    lc._level -= 1


def _create_one_vm(definition, config, defaults, lab_file, keep, vm_name, node_cfg, log_prefix=None):
    """
    Create one node's VM: check an existing host, check --keep reusability, destroy the VM if it must be recreated, then provision
    it. phase_create_vms() runs this sequentially or in parallel, so both paths share one implementation.

    log_prefix, when given, is the per-thread log prefix for the duration of the call (see lab_creation.set_log_prefix()). It keeps the
    output of concurrent workers attributable. The sequential path passes None.
    """
    if log_prefix is not None:
        lc.set_log_prefix(log_prefix)
    try:
        lc.log("Node: \"{}{}{}\"".format(lc._RED, vm_name, lc._RESET))

        if targets.is_existing_node(node_cfg):
            lc.log("  Using existing host \"{}{}{}\" — not creating a VM for it".format(
                lc._RED, vm_name, lc._RESET))
            lc.check_ssh_conn(vm_name)
            _report.add_node(vm_name, "existing")
            return

        env = _merged_env(definition, config, defaults, vm_name)
        # The --keep reusability check asks the backend that owns the VM, through get_backend(for_existing=True). It does not assume
        # libvirt. A backend that cannot reach its own API is a failure for that node. It is never read as "VM does not exist", because
        # that could destroy a running VM. The node is skipped, as in the provisioning error handling below.
        keep_reusable = False
        keep_backend_error = None
        harv_clu = harvester.cluster_of(definition, vm_name)
        if keep and harv_clu and harvester.token_is_generated(definition, harv_clu):
            lc.log("  Recreating \"{}\": Harvester cluster '{}' generates its token, so --keep rebuilds the whole "
                   "cluster".format(vm_name, harv_clu))
        elif keep:
            try:
                keep_backend = backends.get_backend(definition, config, vm_name, for_existing=True)
                keep_reusable = keep_backend.vm_is_reusable(
                    vm_name, env.get("mymac", ""), env.get("myip", ""))
            except SystemExit:
                keep_reusable = False  # genuinely not found anywhere (e.g. no configured host has it)
            except RuntimeError as e:
                keep_backend_error = e

        if keep_reusable:
            lc.log("  Skipping \"{}{}{}\" — existing VM matches definition".format(lc._RED, vm_name, lc._RESET))
            _report.add_node(vm_name, "reused")
            # Its records are written again, so a kept node is in the DNS views that exist now, as a new one is.
            try:
                refresh_kept_node_dns(definition, config, defaults, vm_name)
            except (SystemExit, RuntimeError) as e:
                msg = "refreshing the DNS records of kept node '{}' failed (continuing): {}".format(vm_name, e)
                lc.error(msg)
                _report.add_error(msg)
            return

        if keep_backend_error is not None:
            msg = "--keep check for '{}' could not reach its backend (leaving it untouched, " \
                  "continuing with the remaining nodes): {}".format(vm_name, keep_backend_error)
            lc.error(msg)
            _report.add_node(vm_name, "FAILED")
            _report.add_error(msg)
            return

        # Before the node is destroyed, not after: a cloud node resolves through its site's DNS VM, which is shared
        # infrastructure this lab does not own. If it cannot be brought up, provisioning cannot finish, and
        # destroying a working node first would leave the lab with neither the old VM nor a usable new one.
        try:
            ensure_cloud_dns_ready(definition, config, defaults, vm_name)
        except (SystemExit, RuntimeError) as e:
            msg = "'{}' was left untouched: its site's DNS VM is not available{}".format(
                vm_name, ": {}".format(e) if str(e) else "")
            lc.error(msg)
            _report.add_node(vm_name, "FAILED")
            _report.add_error(msg)
            return

        lc.purge_known_host(vm_name)
        # bash's `destroy_vm.sh "${inputFile}" "${_vm_name}"` here has no `||`
        # error check — a failed/no-op destroy (e.g. the VM never existed on
        # a first run) must NOT stop the pipeline. Mirror that explicitly,
        # since the python destroy_vm() raises on real ssh/virsh failures.
        try:
            destroy_vm(definition, config, defaults, vm_name)
        except SystemExit:
            # destroy_vm() called die() — a refusal ("existing" node) or a
            # nothing-to-do no-op on a first run. Not an error, don't record it.
            pass
        except RuntimeError as e:
            # A genuine command/API failure in the pre-recreate destroy (e.g.
            # expired cloud credentials) — real enough to flag as an ERROR and
            # fail the run's exit code, even though the remaining nodes still
            # get their turn.
            msg = "destroy before recreate failed for '{}' (continuing): {}".format(vm_name, e)
            lc.error(msg)
            _report.add_error(msg)

        # A boot-wait timeout on one node is logged as an error for that node, and the run continues with the other nodes.
        # Like destroy_vm() above, the error handling logs and moves on.
        try:
            for msg in provision_vm(definition, config, defaults, vm_name):
                _report.add_error(msg)
            _report.add_node(vm_name, "created")
        except SystemExit:
            msg = "provisioning '{}' failed (continuing with the remaining nodes)".format(vm_name)
            lc.error(msg)
            _report.add_node(vm_name, "FAILED")
            _report.add_error(msg)
        except RuntimeError as e:
            msg = "provisioning '{}' failed (continuing with the remaining nodes): {}".format(vm_name, e)
            lc.error(msg)
            _report.add_node(vm_name, "FAILED")
            _report.add_error(msg)
    finally:
        if log_prefix is not None:
            lc.set_log_prefix(None)



def phase_default_domain(definition, lab_file):
    """
    Give a lab that sets no domain its common.mydomain (primary.default_domain()) and save it, so every later run and
    every add-on, which reads the lab from disk, uses the same domain. Returns the path the rest of the run must use:
    the sibling file the domain was saved to, or `lab_file` unchanged when the lab needed none.
    """
    domain = primary.default_domain(definition, lab_registry.lab_name(lab_file))
    if not domain:
        return lab_file
    definition["common"] = dict(definition.get("common") or {}, mydomain=domain)
    saved = str(primary.save_definition(definition))
    lc.log("The lab sets no mydomain: it is '{}' from now on, saved in '{}'".format(domain, saved))
    return saved


def phase_vm_network(definition, config, lab_file):
    """
    Give every node that has no myip and no network to allocate one from (ipalloc.node_network()) the mygw and mymask
    of the bridge it attaches to (BRIDGE, br0 by default), read on the hypervisor it resolves to
    (backend.vm_network()). The values go into common when common has neither and every such node is on the same
    network, else onto each node, and are saved like an allocated address. A node with a myip, or with a network
    already, is left as it is.

    Returns the path the rest of the run must use: the sibling file the values were saved to, or `lab_file`
    unchanged when nothing was filled.
    """
    common = definition.get("common") or {}
    found = {}
    seen = {}
    for vm_name, cfg in (definition.get("nodes") or {}).items():
        cfg = cfg or {}
        if str(cfg.get("myip") or "").strip() or ipalloc.node_network(definition, vm_name) is not None:
            continue
        backend = backends.get_backend(definition, config, vm_name, for_existing=False)
        bridge = str(cfg.get("BRIDGE") or common.get("BRIDGE") or "br0")
        key = (type(backend).__name__, getattr(backend, "remote_host", None), getattr(backend, "virt_srv", None), bridge)
        if key not in seen:
            seen[key] = backend.vm_network(bridge)
        if seen[key]:
            found[vm_name] = seen[key]
    if not found:
        return lab_file
    networks = {(net["mygw"], net["mymask"]) for net in found.values()}
    if len(networks) == 1 and not common.get("mygw") and not common.get("mymask"):
        definition["common"] = dict(common, **next(iter(found.values())))
        lc.log("Network of the lab's VMs read from their hypervisor: mygw {mygw}, mymask {mymask}".format(
            **definition["common"]))
    else:
        for vm_name, net in found.items():
            definition["nodes"][vm_name] = dict(definition["nodes"][vm_name] or {}, **net)
            lc.log("Network of \"{}\" read from its hypervisor: mygw {mygw}, mymask {mymask}".format(vm_name, **net))
    return str(primary.save_definition(definition))


def phase_allocate_ips(definition, config, lab_file):
    """
    Give every node that has no myip one, from the network the definition already describes. A cloud node is left
    alone, since its provider assigns the address; so is a node whose lab has no mygw and mymask to take one from.

    Returns the path the rest of the run must use as the lab definition: the sibling file the allocation was saved
    to, or `lab_file` unchanged when nothing needed allocating. Every add-on runs as its own process and reads this
    file from disk, so a run that kept using the original would hand them a definition with no addresses in it, and
    anything reading myip there (a service's DNS records, for one) would quietly do nothing.
    """
    missing = [name for name, cfg in (definition.get("nodes") or {}).items()
               if not str((cfg or {}).get("myip") or "").strip()]
    if not missing:
        return lab_file
    for vm_name in missing:
        backend = backends.get_backend(definition, config, vm_name, for_existing=False)
        backend.check_or_generate_ip(vm_name, "", definition)
    allocated = str(primary.save_definition(definition))
    lc.log("The run continues with '{}', which holds the allocated addresses".format(allocated))
    return allocated

def phase_create_vms(definition, config, defaults, lab_file, keep, parallel=0):
    """
    Create the VMs for all nodes.

    parallel=0, the default, creates one node at a time, in the order of the JSON file.

    parallel=N runs up to N nodes at once, through a thread pool. These are I/O-bound SSH and subprocess calls, so threads are enough. The
    shared state that the workers touch is protected. DNS zone-file writes use libs/services.py's _dns_lock, and MAC generation and conflict
    resolution use libs/backend_base.py's _mac_lock. Each lock is held for the whole critical section. Each worker has its own log prefix (see
    _create_one_vm()).

    The result list is not locked. list.append is atomic under the GIL, so no lock is needed there.
    """
    lc.log("Creating VMs")
    lc._level += 1
    nodes = list(definition.get("nodes", {}).items())

    if not parallel:
        for vm_name, node_cfg in nodes:
            _create_one_vm(definition, config, defaults, lab_file, keep, vm_name, node_cfg)
    else:
        # A Harvester cluster's create node goes first: its VIP is in the other nodes' user-data.
        creators = {harvester.create_node(definition, c) for c, cfg in (definition.get("kclusters") or {}).items()
                    if (cfg or {}).get("clu_type") == harvester.CLU_TYPE}
        for vm_name, node_cfg in nodes:
            if vm_name in creators:
                _create_one_vm(definition, config, defaults, lab_file, keep, vm_name, node_cfg)
        nodes = [(n, cfg) for n, cfg in nodes if n not in creators]
        with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
            futures = [
                pool.submit(_create_one_vm, definition, config, defaults, lab_file, keep,
                            vm_name, node_cfg, log_prefix="[{}] ".format(vm_name))
                for vm_name, node_cfg in nodes
            ]
            for future in concurrent.futures.as_completed(futures):
                future.result()  # re-raise anything _create_one_vm's own try/except didn't already catch

    lc._level -= 1


def phase_reboot_and_wait_kept_nodes(definition, config, keep):
    # bash gates both of these loops on the GLOBAL --keep flag alone (not on
    # whether any given node was actually reused vs. recreated in phase 2) —
    # matched literally here, even though it means a just-recreated node
    # (which setup_vm.py already rebooted once) gets rebooted again.
    if not keep:
        return

    lc.log("Rebooting kept cluster nodes")
    lc._level += 1
    # Each node's boot id before it is rebooted, so the wait below has evidence the reboot happened rather than a
    # guess at how long a node takes to stop answering.
    boot_ids = {}
    for vm_name, node_cfg in definition.get("nodes", {}).items():
        if not node_cfg.get("kcluster"):
            continue
        if targets.is_existing_node(node_cfg) or harvester.cluster_of(definition, vm_name):
            # Not a VM this tool owns, or a Harvester appliance — nothing to reboot.
            continue
        lc.log("Restart node {}{}{} (cluster {}{}{})".format(
            lc._RED, vm_name, lc._RESET, lc._RED, node_cfg["kcluster"], lc._RESET))
        # A kept VM is rebooted by the backend that owns it, found the way the --keep check found it: libvirt
        # on whichever KVM host runs it, a cloud through its own provider.
        boot_ids[vm_name] = lc.boot_id(vm_name)
        backends.get_backend(definition, config, vm_name, for_existing=True).reboot_vm(vm_name)
    lc._level -= 1

    lc.log("Waiting for cluster nodes to come back online")
    lc._level += 1
    for vm_name, node_cfg in definition.get("nodes", {}).items():
        if not node_cfg.get("kcluster"):
            continue
        # The node's own boot id is the evidence that it has rebooted; the port alone answered on the way down,
        # which is why this used to sleep first and then poll. Without a boot id to compare (it could not be read
        # before the reboot), the port is still the only thing left to wait for.
        if boot_ids.get(vm_name):
            lc.wait_for_reboot(vm_name, boot_ids[vm_name])
        lc.check_ssh_conn(vm_name)
    lc._level -= 1


def _install_k8s_on_cluster(definition, clu_name, clu_type, clu_cfg):
    lc.log("Installing \"{}{}{}\" cluster \"{}{}{}\"".format(
        lc._RED, clu_type, lc._RESET, lc._RED, clu_name, lc._RESET))
    lc._level += 1
    k8s.get_distro(clu_type).install_cluster(definition, clu_name, clu_cfg)
    lc._level -= 1


def _install_cluster_addons(definition, config, defaults, lab_file, clu_name, clu_cfg):
    # The cluster addons list is read from the definition, not from clu_cfg. load_kclu_vars() keeps only scalar fields, so a list is
    # dropped there. Per-node addons use phase_vm_addons() instead.
    addons = (definition.get("kclusters", {}).get(clu_name, {}) or {}).get("addons", []) or []
    # The ingress controller and storage class the cluster's own distribution does not bring (clu_ingress,
    # clu_storage) are add-ons like any other, installed before the ones that need them.
    services = k8s.cluster_services(definition, clu_name)
    if services:
        lc.log("Cluster \"{}{}{}\" needs ( {} ) before its addons".format(
            lc._RED, clu_name, lc._RESET, " ".join(services)))
    addons = services + list(addons)
    if not addons:
        lc.log("No Kubernetes cluster addons for \"{}{}{}\"".format(lc._RED, clu_name, lc._RESET))
        return

    mgm_node = clu_cfg.get("mgm_node", "")
    vm_name = mgm_node
    if not vm_name:
        for name, node_cfg in definition.get("nodes", {}).items():
            if node_cfg.get("kcluster") == clu_name:
                vm_name = name
                break

    clu_type = clu_cfg.get("clu_type", "")

    lc.log("Installing cluster \"{}{}{}\" addon/s ( {} ) from \"{}{}{}\"".format(
        lc._RED, clu_name, lc._RESET, " ".join(addons), lc._RED, vm_name, lc._RESET))
    lc._level += 1

    def _attempt(addon):
        installer = apps.addon_installer(addon)
        if not installer:
            lc.die("FAILED! Addon script \"install_{}\" not found".format(addon))
        apps.check_requirements(apps.load_plugin(addon), targets.TARGET_CONTAINER, clu_type=clu_type,
                                provides=k8s.cluster_provides(definition, clu_name))
        lc.log("Running addon \"{}{}{}\" on \"{}{}{}\" for cluster \"{}{}{}\"".format(
            lc._RED, addon, lc._RESET, lc._RED, vm_name, lc._RESET, lc._RED, clu_name, lc._RESET))
        env = dict(os.environ)
        env["_vm_name"] = vm_name
        env["clu_name"] = clu_name
        # bash never checks this call's exit code (no `||` on either addon
        # invocation in setup_lab.sh) — a failing addon does not stop the
        # pipeline. Matched exactly: run it, move on — but record the exit
        # code so the end-of-run summary can flag an addon that failed.
        started_at = time.time()
        r = _run_addon([installer, lab_file], env)
        rc = getattr(r, "returncode", 0)
        if rc == ac.DEPENDENCY_NOT_READY_EXIT_CODE:
            lc.log("Addon \"{}{}{}\" on cluster \"{}{}{}\" isn't ready yet — will retry once every "
                    "other addon here has had its own turn".format(
                        lc._RED, addon, lc._RESET, lc._RED, clu_name, lc._RESET))
        else:
            status = _addon_status(rc, started_at)
            _report.add_addon("cluster:{}".format(clu_name), addon, status)
            if status == "ok":
                lc.log("Installed addon \"{}{}{}\" on cluster \"{}{}{}\"".format(
                    lc._RED, addon, lc._RESET, lc._RED, clu_name, lc._RESET))
            if rc != 0:
                msg = "cluster addon '{}' on '{}' exited {}".format(addon, clu_name, rc)
                lc.error(msg)
                _report.add_error(msg)
        return rc

    # De-duplicate exact repeats up front (same as the old "installed" set) before the retry
    # dispatch, which otherwise has no reason to know about duplicates at all.
    unique_addons = list(dict.fromkeys(addons))
    never_ready = _dispatch_addons_with_retry(unique_addons, _attempt)
    for addon in never_ready:
        _report.add_addon("cluster:{}".format(clu_name), addon, "FAILED (dependency never became ready)")
        msg = ("cluster addon '{}' on '{}' never became ready — its dependency was still not "
               "satisfied even after every other addon on this cluster had run".format(addon, clu_name))
        lc.error(msg)
        _report.add_error(msg)

    lc._level -= 1
    # bash prints its "No more addons" message from inside the per-addon loop
    # (bash:209), so it fires after every addon rather than once at the end —
    # clearly a misplaced statement, not intentional per-addon behaviour.
    # Fixed here to print once, after all of this cluster's addons are done.
    lc.log("No more addons for cluster \"{}{}{}\"".format(lc._RED, clu_name, lc._RESET))


def phase_install_k8s_and_addons(definition, config, defaults, lab_file):
    delay_min = int(definition.get("common", {}).get("delay_min", defaults.get("delay_min", 2)))
    # A node whose VM creation failed has no VM, and install_cluster() reaches every node of a cluster by its
    # hostname. Installing Kubernetes on such a cluster would SSH to whatever that name currently resolves to,
    # which for a name left in DNS by an earlier lab is a machine this run never created. There is no safe subset:
    # the cluster's membership comes from the definition, so one unprovisioned node is one unintended target.
    failed_nodes = {name for name, status in _report.nodes if status == "FAILED"}
    for clu_name in k8s.list_kclusters(definition):
        clu_cfg = k8s.load_kclu_vars(definition, clu_name)
        clu_type = clu_cfg.get("clu_type", "")

        missing = sorted(name for name, node_cfg in (definition.get("nodes") or {}).items()
                         if (node_cfg or {}).get("kcluster") == clu_name and name in failed_nodes)
        if missing:
            msg = ("Kubernetes install for cluster '{}' skipped (skipping its addons too): its node(s) {} were "
                   "never provisioned, so the cluster cannot be built and nothing is installed over whatever "
                   "their names resolve to".format(clu_name, ", ".join(missing)))
            lc.error(msg)
            _report.add_cluster(clu_name, "FAILED")
            _report.add_error(msg)
            continue

        # Same resilience as phase_create_vms' per-node handling: one cluster's
        # Kubernetes install blowing up should be recorded and skipped, not take
        # the whole run (and its end-of-run summary) down with it.
        try:
            _install_k8s_on_cluster(definition, clu_name, clu_type, clu_cfg)
            _report.add_cluster(clu_name, "ok")
        except (SystemExit, RuntimeError) as e:
            msg = "Kubernetes install for cluster '{}' failed (skipping its addons): {}".format(clu_name, e)
            lc.error(msg)
            _report.add_cluster(clu_name, "FAILED")
            _report.add_error(msg)
            continue

        # Wait for what "stabilise" means rather than for a number of minutes: install_cluster() has already waited
        # for every node to report Ready, and what the add-ons actually need is the cluster's own system workloads
        # up. delay_min is the patience, in minutes, instead of the sleep it used to be.
        server = k8s.kcluster_node(definition, clu_name)
        if server:
            k8s.wait_system_ready(k8s.get_distro(clu_type), server, timeout=60 * (2 + delay_min))
        else:
            lc.warn("cluster '{}' has no node to ask whether it has settled".format(clu_name))

        _install_cluster_addons(definition, config, defaults, lab_file, clu_name, clu_cfg)


def phase_vm_addons(definition, lab_file):
    # A node whose VM creation failed has no host, so its addons are skipped. Each addon would otherwise fail with a misleading error.
    # The creation failure is already listed in the Errors section of the summary.
    failed_nodes = {name for name, status in _report.nodes if status == "FAILED"}
    for vm_name, node_cfg in definition.get("nodes", {}).items():
        addons = node_cfg.get("addons", [])
        if not addons:
            continue
        if vm_name in failed_nodes:
            lc.log("Skipping \"{}{}{}\" addons — its own VM creation failed (see the Errors above)".format(
                lc._RED, vm_name, lc._RESET))
            continue
        lc.log("Installing VM \"{}{}{}\" addons".format(lc._RED, vm_name, lc._RESET))
        lc._level += 1
        node_target = targets.node_kind(definition, vm_name)
        # addon_entry is a plain "<addon>" string, or a single-key {"<addon>": {...}} mapping
        # carrying this node's own override of that addon's config (read by the addon script
        # itself, via k8s.addon_node_config() — only the name is needed here).
        addon_names = [apps.addon_entry_name(entry) for entry in addons]

        def _attempt(addon):
            installer = apps.addon_installer(addon)
            if not installer:
                lc.die("Addon script \"install_{}\" not found".format(addon))
            apps.check_requirements(apps.load_plugin(addon), node_target)
            lc.log("Running addon \"{}{}{}\" on \"{}{}{}\"".format(
                lc._RED, addon, lc._RESET, lc._RED, vm_name, lc._RESET))
            env = dict(os.environ)
            env["_vm_name"] = vm_name
            # Same as the cluster-addon loop: bash never checks this call's
            # exit code either, so a failing addon must not stop the pipeline —
            # but record it for the end-of-run summary.
            started_at = time.time()
            r = _run_addon([installer, lab_file], env)
            rc = getattr(r, "returncode", 0)
            if rc == ac.DEPENDENCY_NOT_READY_EXIT_CODE:
                lc.log("Addon \"{}{}{}\" on \"{}{}{}\" isn't ready yet — will retry once every "
                        "other addon on this node has had its own turn".format(
                            lc._RED, addon, lc._RESET, lc._RED, vm_name, lc._RESET))
            else:
                _report.add_addon("node:{}".format(vm_name), addon, _addon_status(rc, started_at))
                if rc != 0:
                    msg = "node addon '{}' on '{}' exited {}".format(addon, vm_name, rc)
                    lc.error(msg)
                    _report.add_error(msg)
            return rc

        never_ready = _dispatch_addons_with_retry(addon_names, _attempt)
        for addon in never_ready:
            _report.add_addon("node:{}".format(vm_name), addon, "FAILED (dependency never became ready)")
            msg = ("node addon '{}' on '{}' never became ready — its dependency was still not "
                   "satisfied even after every other addon on this node had run".format(addon, vm_name))
            lc.error(msg)
            _report.add_error(msg)
        lc._level -= 1


def phase_ssh_keys(definition):
    """
    Add every node's ssh_authorized_keys (libs/ssh_keys.py) to it, for the nodes this run created or reused: an
    existing host is not the lab's to change, and a clu_type harvester node has no root SSH. A key that cannot be
    added is a warning in the run summary.
    """
    for vm_name, status in list(_report.nodes):
        if status not in ("created", "reused") or harvester.cluster_of(definition, vm_name):
            continue
        for msg in ssh_keys.install_node_keys(definition, vm_name):
            _report.add_warning(msg)


def phase_keep_images(definition, config, defaults):
    """
    Capture every node that keeps a reusable image of a product (keep_image) and has no image yet, now that the
    lab has finished with it: its add-ons are installed, its cluster is joined and its post_commands have run,
    so this is the last moment at which the node is what a later lab wants to start from.

    A node whose image is already there is skipped, which is also what makes this idempotent: that node was
    built from the image in the first place, and a second lab adds nothing by capturing it again. A backend that
    cannot keep images is skipped too, with a warning, so a lab that asks for one on a hypervisor still
    finishes.
    """
    failed_nodes = {name for name, status in _report.nodes if status == "FAILED"}
    for vm_name in definition.get("nodes", {}):
        product, version = images.product_of(definition, vm_name)
        if not product or vm_name in failed_nodes:
            continue
        backend = backends.get_backend(definition, config, vm_name, for_existing=True,
                                       vm_img_loc=defaults.get("VM_IMG_LOC"),
                                       iso_loc=defaults.get("ISO_LOC"),
                                       lab_setup_path=defaults.get("LAB_SETUP_PATH"))
        if not backend.images_supported():
            lc.warn("'{}' asks to keep a {} image, which the {} backend cannot do; it will be installed "
                    "again next time".format(vm_name, product, type(backend).__name__))
            continue
        if images.existing(backend, product, version):
            continue
        lc.log("Keeping a reusable \"{}{}{}\" image of \"{}{}{}\"".format(
            lc._RED, product, lc._RESET, lc._RED, vm_name, lc._RESET))
        try:
            image = images.capture(backend, vm_name, product, version)
        except SystemExit as e:
            # Capturing is the last thing a run does and the lab itself is already up, so a provider refusing
            # here is an error in the summary rather than the end of the run.
            msg = "could not keep an image of '{}': {}".format(vm_name, e)
            lc.error(msg)
            _report.add_error(msg)
            continue
        lc.log("  {} is now {}, and the next lab will start from it".format(
            images.name(product, version), image))


def phase_post_commands(definition):
    """
    Run every node's post_commands, now that its Kubernetes join and its own add-ons are done. A node whose VM
    creation failed is skipped — there is nothing to run them on. Failures are errors in the run summary.
    """
    failed_nodes = {name for name, status in _report.nodes if status == "FAILED"}
    for vm_name in definition.get("nodes", {}):
        if vm_name in failed_nodes:
            continue
        for msg in lc.run_node_commands(definition, vm_name, "post"):
            _report.add_error(msg)


def setup_lab(definition, config, defaults, lab_file, keep=False, fresh=True, parallel=0):
    # fresh=False is used by main(), which builds _report itself and seeds it
    # with the preflight's warnings/errors before this runs.
    global _report
    if fresh:
        _report = _RunReport()
    if _report.resources is None:
        _report.resources = _lab_resources(definition)

    lab_name = definition.get("common", {}).get("lab_name") or Path(lab_file).name
    has_k8s = bool(definition.get("kclusters"))
    kind = "VMs + Kubernetes clusters" if has_k8s else "VMs only"
    lc.log("\nSetup lab \"{}{}{}\" ({})".format(lc._RED, lab_name, lc._RESET, kind))

    remote_dns_servers = config.get("REMOTE_DNS_SERVERS", "").split() or None

    phase_services(definition, config, defaults)

    if has_k8s:
        phase_dns(definition, remote_dns_servers)

    phase_create_vms(definition, config, defaults, lab_file, keep, parallel=parallel)
    phase_ssh_keys(definition)

    if has_k8s:
        phase_reboot_and_wait_kept_nodes(definition, config, keep)
        phase_install_k8s_and_addons(definition, config, defaults, lab_file)

    phase_vm_addons(definition, lab_file)
    phase_post_commands(definition)
    phase_keep_images(definition, config, defaults)

    lc.log("LAB setup completed")
    if os.environ.get(lab_secrets.ENV):
        lab = lab_registry.lab_name(lab_file)
        _report.secrets = lab_secrets.save(lab)
        _report.secrets_file = str(lab_secrets.lab_path(lab))
    print_summary(definition)


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _fold_issues_into_report(lines):
    """Sort raw preflight / addon-validate issue lines into _report.warnings
    and _report.errors so print_summary() can re-surface them at the end."""
    for raw in lines:
        s = _ANSI_RE.sub("", raw).strip()
        if not s:
            continue
        if "[ERROR]" in s:
            _report.add_error(s.replace("[ERROR]", "").strip())
        elif "[WARN]" in s:
            _report.add_warning(s.replace("[WARN]", "").strip())
        else:
            # e.g. an addon --validate continuation line with no tag of its own
            _report.add_error(s)


def _list_examples(as_json: bool) -> int:
    """
    Print the example labs this installation offers (libs/lab_examples.py) and return the exit code. `as_json`
    prints the catalogue as JSON, including each one's file; the plain form is one block per example.
    """
    config = lab_examples.config_values()
    labs = lab_examples.catalogue(config)
    if as_json:
        print(json.dumps(labs, indent=1, sort_keys=True))
        return 0
    if not labs:
        print("No example lab was found in: {}".format(
            ", ".join(d for _source, d in lab_examples.directories(config))))
        return 0
    for lab in labs:
        parts = ["{} VM{}".format(lab["nodes"], "" if lab["nodes"] == 1 else "s")]
        if lab["kclusters"]:
            parts.append("{} Kubernetes cluster{}".format(lab["kclusters"],
                                                          "" if lab["kclusters"] == 1 else "s"))
        if lab["addons"]:
            parts.append(", ".join(lab["addons"]))
        print("{}  [{}]".format(lab["name"], lab["source"]))
        print("  {}".format(" \u00b7 ".join(parts)))
        print("  {}".format(lab["description"] or "(no description)"))
    return 0


def main():
    global _report
    args = sys.argv[1:]

    if args and args[0] in ("--version", "-v"):
        print("{} {}".format(Path(sys.argv[0]).name, __version__))
        sys.exit(0)

    if primary.wants_help(args):
        print(_HELP_TEXT)
        sys.exit(0)

    if args and args[0] in ("--input-definition", "--schema"):
        fmt = args[1] if len(args) > 1 else "json"
        sys.exit(subprocess.run(["lab_schema", "--base", fmt]).returncode)

    if "--list-examples" in args:
        sys.exit(_list_examples("--json" in args))

    # Applied and stripped before anything else parses args, so the option reads the same on every command
    # that creates or destroys a cloud node.
    args = backends.take_cloud_account_option(args)

    try:
        args, example = lab_examples.take_example_option(args)
    except ValueError as e:
        lc.die(str(e))

    keep = "--keep" in args
    debug = _debug_wanted(args)
    lc.set_debug(debug)

    # --parallel / --parallel=N: bare form defaults to 4 concurrent workers.
    # 0 (no flag at all) means the original strictly-sequential behavior —
    # see phase_create_vms()'s own docstring for exactly what this does and
    # doesn't parallelize.
    parallel = 0
    for a in args:
        if a == "--parallel":
            parallel = 4
        elif a.startswith("--parallel="):
            try:
                parallel = int(a.split("=", 1)[1])
            except ValueError:
                lc.die("--parallel=N: '{}' is not a valid integer".format(a.split("=", 1)[1]))
            if parallel < 1:
                lc.die("--parallel=N: N must be at least 1 (got {})".format(parallel))

    unknown = [a for a in args if a.startswith("-") and a not in ("--keep", "--debug", "--parallel")
               and not a.startswith("--parallel=")]
    if unknown:
        lc.die("unknown option(s): {}. Usage: "
               "setup_lab.py [--keep] [--debug] [--parallel[=N]] [--cloud-account <name>] <lab.json>".format(
            " ".join(unknown)))
    positional = [a for a in args if not a.startswith("-")]
    if example and positional:
        lc.die("--example {} builds that example — pass it or a lab file, not both ('{}')".format(
            example, positional[0]))
    if not example and not positional:
        lc.die("Usage: setup_lab.py [--keep] [--debug] [--parallel[=N]] [--cloud-account <name>] <lab.json>")
    if example:
        # The run needs the definition on disk (every add-on re-reads it). Nothing of it is kept: the directory
        # goes when this process ends, however it ends, and destroy_lab.py --example writes the same file again.
        example_dir = tempfile.mkdtemp(prefix="lab-example-")
        atexit.register(shutil.rmtree, example_dir, True)
        try:
            lab_file = lab_examples.materialise(example, directory=example_dir)
        except (ValueError, FileNotFoundError) as e:
            lc.die("{} — setup_lab.py --list-examples lists the example labs".format(e))
        lc.log("Example lab '{}' — building it from '{}'".format(example, lab_file))
    else:
        lab_file = positional[0]

    defaults = primary.load_defaults()
    config = primary.load_config()
    definition = primary.load_definition(lab_file)
    lab_file = migrations.ensure_current(definition, lab_file)

    iso_loc        = defaults.get("ISO_LOC", "/var/lib/libvirt/images/sources")
    lab_setup_path = defaults.get("LAB_SETUP_PATH", "/srv/www/htdocs/lab_creation")
    vm_img_loc     = defaults.get("VM_IMG_LOC", "/var/lib/libvirt/images/").rstrip("/")

    # One report for the whole run, seeded here so the preflight's own
    # warnings/errors (including the VM_DSK auto-raise warning) show up in the
    # end-of-run summary alongside anything that fails during provisioning.
    _report = _RunReport()
    _report.resources = _lab_resources(definition)

    # Resource total up front, too — same numbers, shown before the run starts.
    cpu, mem, disk, ncount = _report.resources
    lc.log("This lab needs {} vCPU, {} MiB RAM, {} GiB disk in total across {} node(s)".format(
        cpu, mem, disk, ncount))

    backends.apply_image_catalogue(definition, config)
    phase_check_kvm_space(definition, config, iso_loc, vm_img_loc, keep)
    phase_fetch_images(definition, config, iso_loc)

    # A node with no myip gets one before anything is validated, so the preflight sees the addresses the run will
    # actually use and the lab's own file can be written without any (see libs/ipalloc.py). Deterministic, so the
    # same definition always resolves to the same addresses.
    lab_file = phase_default_domain(definition, lab_file)
    lab_file = phase_vm_network(definition, config, lab_file)
    lab_file = phase_allocate_ips(definition, config, lab_file)

    preflight_issues = []
    # An example is a file the operator did not write, so advice about fields in it is left out.
    ok = lc.validate_lab_definition(definition, config, iso_loc, lab_setup_path,
                                    vm_img_loc=vm_img_loc, issues_out=preflight_issues,
                                    warn_unused_fields=not example)
    _fold_issues_into_report(preflight_issues)
    if not ok:
        print_summary(definition)
        sys.exit(1)

    addon_issues = []
    if not validate_addon_configs(definition, lab_file, issues_out=addon_issues):
        _fold_issues_into_report(addon_issues)
        print_summary(definition)
        sys.exit(1)

    # Shown before anything is created, and again in the summary: what the cloud nodes cost while they run.
    _report.cost = lab_cost.render(lab_cost.estimate(definition, config, defaults), lab_file)
    for line in _report.cost:
        lc.log(line)

    # Recorded before anything is built, not after: a run that fails halfway has still created VMs, and a lab
    # nothing knows about is one no scheduled reconcile walks and no operator finds again.
    lab_registry.record(definition, lab_file, config)
    # What the add-ons generate is collected for the summary and kept until destroy_lab.py removes it.
    try:
        os.environ[lab_secrets.ENV] = str(lab_secrets.run_path(lab_registry.lab_name(lab_file)))
    except OSError as e:
        _report.add_warning("generated secrets cannot be kept ({}): each add-on prints its own instead".format(e))

    setup_lab(definition, config, defaults, lab_file, keep=keep, fresh=False, parallel=parallel)

    # Non-zero exit if any node / cluster / addon failed (or the preflight
    # raised an error), so a scripted caller (or a glance at $?) can tell a
    # clean run from one that needs a fix — the human-readable breakdown is
    # print_summary()'s "Lab summary" block above.
    sys.exit(1 if _report.failed else 0)


if __name__ == "__main__":
    main()
