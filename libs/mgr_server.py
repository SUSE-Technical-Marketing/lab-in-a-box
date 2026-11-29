#!/usr/bin/env python3
# Part of lab-in-a-box: what a SUSE Multi-Linux Manager or Uyuni server installed with mgradm and podman gets once it runs.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/mgr_server.py: the steps install_smlm (smlm_deployment "podman") and install_uyuni share once mgradm has installed the
server. Both products are the same server code with the same mgradm, mgrctl and API, so every function here takes the
add-on's field prefix ("smlm" or "uyuni") and reads the same field names after it.

    server_cfg(cfg, prefix, admin, password)       cfg with the fields libs/spacecmd_common.py reads filled in
    mgradm_install_cmd(cfg, prefix, admin, password, email, org)
    rotate_admin_password(hostname, admin, password, previous, prefix)
    ensure_salt_auto_accept(hostname)
    ensure_bootstrap_scripts(hostname, scripts)
    requested_channels(cfg, prefix)                 <prefix>_channels, _beta_channels and every key's child channels
    add_mirror_credentials(hostname, admin, password, scc_user, scc_password)
    refresh_catalog(hostname), add_channels(hostname, channels)    mgr-sync
    add_common_channels(hostname, sections, archs, admin, password)  spacewalk-common-channels (Uyuni)
    ensure_sync_monitors(hostname, prefix, admin, password)
    provision(hostname, cfg, prefix, script, lab_file=None, only_step=None)
    run_trigger(flag, argument, hostname, cfg, prefix, exec_prefix, script, lab_file)
    validate(v, prefix)                             the checks the add-on schema cannot express

A provisioning step that still fails after its bounded retries is handed to a detached worker that retries it for ever
(libs/spacecmd_common.py, run_provisioning_step) when the lab file is known: the worker re-runs the add-on script with
--retry-step-worker <label>, and provision() then runs only that step. A label with a "/" is a content lifecycle action
(<project>/<environment>) instead, re-run by run_clm_actions().
"""

import json
import re
import shlex
import ssl
import sys
import time
import xmlrpc.client
from pathlib import Path

import addon_common as ac
import spacecmd_common as sc
from lab_creation import ssh_run, die
from mgradm_common import ensure_server_container_active

PODMAN_EXEC = "mgrctl exec --"

_PLAIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Fields whose value makes provision() run. <prefix>_mcp_server counts when present at all, since {} enables it with
# its defaults.
_PROVISIONING_FIELDS = (
    "activation_key", "sync_channels", "config_channels", "orgs", "access_groups", "ansible_paths", "content_projects",
    "activation_keys", "system_groups", "custom_info_keys", "system_tags", "environments", "distributions",
    "kickstart_profiles", "snippets", "image_stores", "image_profiles", "image_build_hosts", "virtual_host_managers",
    "recurring_actions", "maintenance_calendars", "maintenance_schedules", "action_chains", "custom_channels", "patches",
    "system_profiles", "system_custom_values", "org_system_transfers", "monitoring_enabled", "salt_states",
    "scap_content", "scap_policies", "ansible_control_nodes", "grafana_formulas",
)


def is_true(value) -> bool:
    """True for the JSON boolean true or the string "true" in any case."""
    return value is True or str(value).lower() == "true"


def server_cfg(cfg: dict, prefix: str, admin: str, password: str) -> dict:
    """
    A copy of the add-on section with <prefix>_admin_user, <prefix>_admin_pass and <prefix>_deployment set, the names
    libs/spacecmd_common.py reads. install_uyuni names its admin account uyuni_admin and uyuni_password and always deploys
    with podman, so without this its steps would fall back to SMLM's defaults.
    """
    out = dict(cfg)
    out["{}_admin_user".format(prefix)] = admin
    out["{}_admin_pass".format(prefix)] = password
    out.setdefault("{}_deployment".format(prefix), "podman")
    return out


def mgradm_install_cmd(cfg: dict, prefix: str, admin: str, password: str, email: str, org: str) -> str:
    """
    The `mgradm install podman` command line for this server. Every value is shell-quoted, so a value with spaces such as
    an organization "SUSE Test" stays one argument. <prefix>_ssl_country, _state, _city, _org and _ou become --ssl-<field>,
    and <prefix>_coco_replicas, _coco_image and _coco_tag the confidential-computing attestation flags, each only when set.
    """
    k = lambda suffix: cfg.get("{}_{}".format(prefix, suffix))  # noqa: E731
    cmd = ("mgradm install podman --admin-login {} --admin-password {} --email {} --ssl-password {} "
           "--organization {}".format(shlex.quote(admin), shlex.quote(password), shlex.quote(email),
                                      shlex.quote(k("ssl_password") or password), shlex.quote(org)))
    for field in ("country", "state", "city", "org", "ou"):
        if k("ssl_" + field):
            cmd += " --ssl-{} {}".format(field, shlex.quote(str(k("ssl_" + field))))
    if k("coco_replicas") is not None:
        cmd += " --coco-replicas {}".format(shlex.quote(str(k("coco_replicas"))))
    if k("coco_image"):
        cmd += " --coco-image {}".format(shlex.quote(k("coco_image")))
    if k("coco_tag"):
        cmd += " --coco-tag {}".format(shlex.quote(k("coco_tag")))
    return cmd


def _api_client(hostname: str):
    ctx = ssl._create_unverified_context()  # lab server, self-signed certificate
    return xmlrpc.client.ServerProxy("https://{}/rpc/api".format(hostname), context=ctx)


def api_login_ok(hostname: str, login: str, password: str) -> bool:
    """True if login/password authenticates against the server's XML-RPC API."""
    client = _api_client(hostname)
    try:
        client.auth.logout(client.auth.login(login, password))
        return True
    except xmlrpc.client.Fault:
        return False


def rotate_admin_password(hostname: str, admin: str, password: str, previous: str, prefix: str) -> None:
    """
    Make `password` the admin password of a server built from an image whose admin password was `previous`
    (<prefix>_image_admin_pass). No-op when `password` already works; dies when neither does.
    """
    if api_login_ok(hostname, admin, password):
        return
    if not previous or not api_login_ok(hostname, admin, previous):
        die("neither the lab's admin password nor {}_image_admin_pass log in as '{}' on '{}'".format(
            prefix, admin, hostname))
    print("- Replacing the image's admin password with this lab's")
    client = _api_client(hostname)
    key = client.auth.login(admin, previous)
    try:
        client.user.setDetails(key, admin, {"password": password})
    finally:
        client.auth.logout(key)


def existing_channels(hostname: str, admin: str, password: str) -> set:
    """Software channel labels already present on the server."""
    out = ssh_run(hostname, "mgrctl exec -- spacecmd -q -u {} -p {} -- softwarechannel_list".format(
        shlex.quote(admin), shlex.quote(password)), check=False, capture=True).stdout or ""
    return {line.strip() for line in out.splitlines() if line.strip()}


def ensure_salt_auto_accept(hostname: str) -> None:
    """Accept every new salt minion key: writes /etc/salt/master.d/zz-lab-auto-accept.conf and restarts salt-master."""
    print("- Enabling salt auto_accept for new minion keys")
    script = ("mkdir -p /etc/salt/master.d && "
              "printf 'auto_accept: True\\n' > /etc/salt/master.d/zz-lab-auto-accept.conf && "
              "systemctl restart salt-master")
    # mgrctl exec joins its arguments without quoting, so `sh -c '<script>'` would run only its first word: the
    # script goes in over stdin instead.
    ssh_run(hostname, "echo {} | mgrctl exec -i -- bash -s".format(shlex.quote(script)), check=False)


def ensure_bootstrap_scripts(hostname: str, scripts: list) -> None:
    """Download each {"name", "url"} on the server host and publish it as /pub/bootstrap/<name>, mode 0755."""
    for entry in scripts:
        name, url = entry["name"], entry["url"]
        print("- Publishing bootstrap script /pub/bootstrap/{}".format(name))
        tmp = "/tmp/lab-bootstrap-{}".format(name)
        dest = "/srv/www/htdocs/pub/bootstrap/{}".format(name)
        ssh_run(hostname, "curl -4 -fsSL --retry 5 -o {tmp} {url} && "
                          "mgrctl cp {tmp} server:{dest} && "
                          "mgrctl exec -- chmod 0755 {dest} && rm -f {tmp}".format(
                              tmp=shlex.quote(tmp), url=shlex.quote(url), dest=shlex.quote(dest)))


def _labels(value) -> list:
    """A channel list given as a JSON array or as one space-separated string."""
    return list(value.split()) if isinstance(value, str) else list(value or [])


def requested_channels(cfg: dict, prefix: str) -> list:
    """
    Every channel the server must sync, each once, in order: <prefix>_channels, <prefix>_beta_channels, then the child
    channels of the single activation key and of every <prefix>_activation_keys entry. A key's child channels, such as
    the client tools channel that provides venv-salt-minion, are otherwise never synced, and linking them fails with
    "Invalid channel".
    """
    channels = []
    sources = [_labels(cfg.get("{}_channels".format(prefix))), _labels(cfg.get("{}_beta_channels".format(prefix)))]
    for key_cfg in [cfg] + list(cfg.get("{}_activation_keys".format(prefix)) or []):
        sources.append(_labels(key_cfg.get("{}_activation_key_child_channels".format(prefix))))
    for source in sources:
        for label in source:
            if label not in channels:
                channels.append(label)
    return channels


def add_mirror_credentials(hostname: str, admin: str, password: str, scc_user: str, scc_password: str) -> None:
    """
    Register the SCC organization (mirror) credentials with mgr-sync, which needs them to see entitled channels.
    `mgr-sync add credentials` asks for the local admin's login and password, then the SCC user, password and its
    confirmation. mgrctl exec forwards stdin only with -i.
    """
    print("- Registering SCC organization (mirror) credentials with mgr-sync")
    ssh_run(hostname, "mgrctl exec -i -- mgr-sync add credentials",
            input_text="{}\n{}\n{}\n{}\n{}\n".format(admin, password, scc_user, scc_password, scc_password),
            check=False)


def has_auto_child_channels(cfg: dict, prefix: str) -> bool:
    """True when the single activation key or a <prefix>_activation_keys entry reads its child channels from the
    server (<prefix>_activation_key_auto_child_channels)."""
    field = "{}_activation_key_auto_child_channels".format(prefix)
    return any(is_true(k.get(field)) for k in [cfg] + list(cfg.get("{}_activation_keys".format(prefix)) or []))


def refresh_catalog(hostname: str) -> None:
    """
    Refresh mgr-sync's product and channel catalog and wait until it lists channels, at most 10 minutes. The catalog is
    what `mgr-sync add channels` and sync.content.listProducts read.
    """
    print("- Refreshing mgr-sync's product/channel catalog")
    ssh_run(hostname, "mgrctl exec -- mgr-sync refresh", check=False)
    max_retries = 60
    print("- Waiting for channel list to sync")
    for count in range(1, max_retries + 1):
        time.sleep(10)
        print("Retry {}".format(count), end="\r")
        out = ssh_run(hostname, "mgrctl exec -- mgr-sync list channels 2>/dev/null",
                      check=False, capture=True).stdout or ""
        if any("no channels found." not in line.lower() for line in out.splitlines()):
            break
    else:
        die("channel list on '{}' is still empty after mgr-sync refresh and {} min — check 'mgrctl exec -- mgr-sync "
            "refresh' and 'mgrctl exec -- mgr-sync list channels' there".format(hostname, max_retries * 10 // 60))


def add_channels(hostname: str, channels: list) -> None:
    """Add `channels` with `mgr-sync add channels`, five minutes after refresh_catalog() so the catalog has settled."""
    time.sleep(300)
    ssh_run(hostname, "mgrctl exec -- mgr-sync add channels {}".format(" ".join(shlex.quote(c) for c in channels)))


def add_common_channels(hostname: str, sections, archs: str, admin: str, password: str) -> list:
    """
    Create the spacewalk-common-channels `sections` (Uyuni's /etc/rhn/spacewalk-common-channels.ini: a base channel
    labelled <section>-<arch>, or the label the section sets, with its repositories) for the comma-separated `archs`,
    and start syncing the channels this created. A channel that already exists is left as it is. Returns the labels
    created.
    """
    sections = _labels(sections)
    before = existing_channels(hostname, admin, password)
    print("- Creating common channels: {}".format(" ".join(sections)))
    ssh_run(hostname, "mgrctl exec -- spacewalk-common-channels -u {} -p {} -a {} {}".format(
        shlex.quote(admin), shlex.quote(password), shlex.quote(archs), " ".join(shlex.quote(s) for s in sections)))
    created = sorted(existing_channels(hostname, admin, password) - before)
    if created:
        sc.ensure_spacecmd_config(hostname, PODMAN_EXEC, admin, password)
        sc.api_json(hostname, PODMAN_EXEC, "channel.software.syncRepo", [created])
        print("  Syncing {} new channel(s): {}".format(len(created), " ".join(created)))
    return created


def ensure_sync_monitors(hostname: str, prefix: str, admin: str, password: str) -> None:
    """Install the channel-sync and bootstrap-repository monitors. A channel only queues its download when added, and
    that can take hours; install_client_registration retries a client until its channels are ready."""
    ensure_channel_sync_monitor(hostname, prefix, admin, password)
    ensure_bootstrap_repo_monitor(hostname, prefix)
    print("  NOTE: channel packages download in the background, one channel at a time, which can take several hours.")


_CHANNEL_SYNC_MONITOR_SCRIPT = """#!/bin/bash
# Installed by lab-in-a-box (libs/mgr_server.py, ensure_channel_sync_monitor). It checks every software channel on this
# server for a completed reposync, and re-triggers any channel that never synced, failed, or was interrupted, for
# example by a server restart. It runs periodically through __UNIT__.timer, with the .service unit next to this file.
#
# It triggers at most one resync per run. spacewalk-repo-sync allows a single instance on the server, and a second
# attempt exits with an error. Triggering every pending channel at once would make them race for that one slot, and the
# losers would wait a full cycle. One trigger per run, only when nothing is running, gives each one a real chance to run.
set -uo pipefail

LOG_DIR=/var/log/rhn/reposync
LOGFILE=/var/log/__UNIT__.log
ADMIN=__ADMIN__
PASSWORD=__PASSWORD__
ERRFILE=$(mktemp)
trap 'rm -f "$ERRFILE"' EXIT

log() {
    echo "$(date -Is) $*" >> "$LOGFILE"
}

# spacecmd_() captures stderr and checks it with check_spacecmd_error(), instead of discarding it. Errors such as a
# stale cached session or a failed connection are logged, and the run exits non-zero, so the failure shows in
# `systemctl status` or the journal. Routine INFO lines, for example the connection banner, do not match the error
# keywords and are ignored. The timer runs again at the next cycle, without retrying in a tight loop.
spacecmd_() {
    podman exec uyuni-server spacecmd -u "$ADMIN" -p "$PASSWORD" -- "$@" 2>"$ERRFILE"
}

check_spacecmd_error() {
    if [ -s "$ERRFILE" ] && grep -qiE 'error|invalid|traceback|denied|refused|fail' "$ERRFILE"; then
        log "spacecmd call failed: $(tr '\\n' ' ' < "$ERRFILE")"
        exit 1
    fi
}

if podman exec uyuni-server pgrep -f spacewalk-repo-sync >/dev/null 2>&1; then
    log "a reposync is already running -- nothing to trigger this cycle"
    exit 0
fi

CHANNELS=$(spacecmd_ softwarechannel_list)
check_spacecmd_error
if [ -z "$CHANNELS" ]; then
    log "no software channels found on the server -- nothing to check"
    exit 0
fi

for channel in $CHANNELS; do
    reposync_log="$LOG_DIR/$channel.log"
    reason=""

    if ! podman exec uyuni-server test -f "$reposync_log"; then
        reason="never synced (no reposync log)"
    else
        tail_lines=$(podman exec uyuni-server tail -n 20 "$reposync_log" 2>/dev/null)
        if echo "$tail_lines" | tail -n 3 | grep -qF "Sync completed."; then
            continue
        elif echo "$tail_lines" | grep -qiE 'error|traceback'; then
            reason="last reposync log shows an error"
        elif ! podman exec uyuni-server pgrep -f "spacewalk-repo-sync --channel $channel " >/dev/null 2>&1; then
            reason="incomplete reposync log with no active sync process (interrupted)"
        fi
    fi

    if [ -n "$reason" ]; then
        log "channel '$channel': $reason -- triggering resync"
        spacecmd_ softwarechannel_syncrepos "$channel" >/dev/null
        check_spacecmd_error
        exit 0
    fi
done
"""

_BOOTSTRAP_REPO_MONITOR_SCRIPT = """#!/bin/bash
# Installed by lab-in-a-box (libs/mgr_server.py, ensure_bootstrap_repo_monitor). It retries mgr-create-bootstrap-repo
# for each distribution whose bootstrap repository failed to build. The usual cause is venv-salt-minion, which is not
# yet in the locally synced client tools channel content. It runs periodically through __UNIT__.timer, with the
# .service unit next to this file.
#
# The script does not use the tool's --auto mode. Once --auto has attempted a distribution, even one that failed, a later
# --auto run reports "Nothing to do" for it and never retries it. The script uses --list for discovery, which is a
# metadata-only listing, and --create <label> for every build or retry.
#
# It makes one explicit build or retry per cycle. A label that still fails because its channel is not synced yet is
# retried next cycle, and a label that succeeds moves to DONE_DIR. The queue therefore converges with one attempt in
# flight at a time.
set -uo pipefail

LOGFILE=/var/log/__UNIT__.log
STATE_DIR=/var/lib/__UNIT__
PENDING_DIR=$STATE_DIR/pending
DONE_DIR=$STATE_DIR/done
mkdir -p "$PENDING_DIR" "$DONE_DIR"

log() {
    echo "$(date -Is) $*" >> "$LOGFILE"
}

mcbr() {
    podman exec uyuni-server mgr-create-bootstrap-repo "$@"
}

# Discovery: a distribution label the server knows that is neither DONE (built by an earlier cycle) nor PENDING
# (queued by an earlier cycle) is new, and is queued. This covers the first run and a product added later.
while IFS= read -r label; do
    [ -n "$label" ] || continue
    if [ ! -e "$DONE_DIR/$label" ] && [ ! -e "$PENDING_DIR/$label" ]; then
        touch "$PENDING_DIR/$label"
        log "distribution '$label': newly seen -- queued"
    fi
done < <(mcbr --list 2>/dev/null | sed -E 's/^[0-9]+\\.\\s*//')

# --list omits products that the tool considers not connected to the CDN, even when their channel content is fully
# synced. --create <label> builds those products correctly and only prints a warning. The discovery step therefore uses
# --auto --dryrun, which lists the same products without touching the disk, to catch these names. Each one is queued
# like any other label, and the build still goes through --create.
while IFS= read -r label; do
    [ -n "$label" ] || continue
    if [ ! -e "$DONE_DIR/$label" ] && [ ! -e "$PENDING_DIR/$label" ]; then
        touch "$PENDING_DIR/$label"
        log "distribution '$label': not connected to CDN per --list, but its own channel "
        log "distribution '$label': content may already be ready -- queued for an explicit --create attempt"
    fi
done < <(mcbr --auto --dryrun 2>&1 | sed -nE 's/^(WARNING: )?([A-Za-z0-9_.-]+) not connected to CDN\\.?.*/\\2/p')

# One pending distribution is built or retried per cycle, chosen by the oldest marker file (ls -tr). A failed retry
# touches its marker, which moves it to the back of the queue. The queue then rotates through every pending
# distribution, instead of retrying the first alphabetical one forever.
retry_label=$(ls -tr "$PENDING_DIR" 2>/dev/null | head -n1)
if [ -n "$retry_label" ]; then
    RETRY_OUT=$(mcbr --create "$retry_label" 2>&1)
    if [ $? -eq 0 ] && ! echo "$RETRY_OUT" | grep -q '^ERROR:'; then
        rm -f "$PENDING_DIR/$retry_label"
        touch "$DONE_DIR/$retry_label"
        log "distribution '$retry_label': bootstrap repo created successfully"
    else
        err_line=$(echo "$RETRY_OUT" | grep '^ERROR:' | head -n1)
        log "distribution '$retry_label': still failing -- ${err_line:-see the mgr-create-bootstrap-repo log for details}"
        touch "$PENDING_DIR/$retry_label"
    fi
fi
"""

_MONITOR_SERVICE = """[Unit]
Description={description}
After=uyuni-server.service
Wants=uyuni-server.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/{unit}.sh
"""

_MONITOR_TIMER = """[Unit]
Description=Periodically run {unit}

[Timer]
OnBootSec=10min
OnUnitActiveSec={interval}
Persistent=true

[Install]
WantedBy=timers.target
"""


def _install_monitor(hostname: str, unit: str, script: str, description: str, interval: str) -> None:
    """Write /usr/local/sbin/<unit>.sh and its systemd service and timer on the server host, and start the timer."""
    ssh_run(hostname, "cat > /usr/local/sbin/{}.sh <<'EOF'\n{}EOF".format(unit, script), check=False)
    ssh_run(hostname, "chmod 755 /usr/local/sbin/{}.sh".format(unit), check=False)
    ssh_run(hostname, "cat > /etc/systemd/system/{}.service <<'EOF'\n{}EOF".format(
        unit, _MONITOR_SERVICE.format(description=description, unit=unit)), check=False)
    ssh_run(hostname, "cat > /etc/systemd/system/{}.timer <<'EOF'\n{}EOF".format(
        unit, _MONITOR_TIMER.format(unit=unit, interval=interval)), check=False)
    ssh_run(hostname, "systemctl daemon-reload && systemctl enable --now {}.timer".format(unit), check=False)


def ensure_channel_sync_monitor(hostname: str, prefix: str, admin: str, password: str) -> None:
    """
    Install <prefix>-channel-sync-monitor, a host-level systemd service and timer (every 30 minutes) that re-triggers a
    software channel that never synced, failed, or was interrupted. A restart can leave a half-downloaded channel log
    with no "Sync completed." line and no error, and nothing else notices.

    It runs on the host, not in the uyuni-server container, which runs with --rm and is recreated on every restart; it
    reaches into the container with podman exec. Per channel it reads /var/log/rhn/reposync/<label>.log there: no log
    file is never synced, "error" or "traceback" in its last lines is failed, no "Sync completed." line and no
    spacewalk-repo-sync process for the channel is interrupted. A channel is re-triggered with
    'spacecmd softwarechannel_syncrepos <label>'; mgr-sync sync channel would need an interactive prompt.
    """
    unit = "{}-channel-sync-monitor".format(prefix)
    script = (_CHANNEL_SYNC_MONITOR_SCRIPT.replace("__UNIT__", unit).replace("__ADMIN__", shlex.quote(admin))
              .replace("__PASSWORD__", shlex.quote(password)))
    print("- Installing the channel-sync failure monitor (checks every 30 min)")
    _install_monitor(hostname, unit, script, "Retry software channels whose reposync failed or was interrupted",
                     "30min")


def ensure_bootstrap_repo_monitor(hostname: str, prefix: str) -> None:
    """
    Install <prefix>-bootstrap-repo-monitor, a host-level systemd service and timer (every 15 minutes) that retries
    mgr-create-bootstrap-repo for each distribution whose bootstrap repository still fails to build. A distribution
    fails with "package 'venv-salt-minion' not found" until its client tools channel has synced, and
    mgr-create-bootstrap-repo --auto never retries a distribution it already attempted. The monitor also runs
    --auto --dryrun to find the products --list leaves out as not connected to the CDN.
    """
    unit = "{}-bootstrap-repo-monitor".format(prefix)
    print("- Installing the bootstrap-repository failure monitor (checks every 15 min)")
    _install_monitor(hostname, unit, _BOOTSTRAP_REPO_MONITOR_SCRIPT.replace("__UNIT__", unit),
                     "Retry bootstrap repositories that failed to build", "15min")


def resolve_vhm_credentials(cfg: dict, prefix: str, virtual_host_managers: list) -> None:
    """
    Fill every "aws" entry of `virtual_host_managers` that has no access_key_id/secret_access_key of its own from the
    'vhm_aws' credential named by <prefix>_vhm_aws_account (or the only such file), or from
    <prefix>_vhm_aws_access_key_id/_secret_access_key. The gatherer polls for ever, so the key must not expire.
    """
    creds = ac.resolve_credential(
        cfg, "vhm_aws",
        {"vhm_aws_access_key_id": "{}_vhm_aws_access_key_id".format(prefix),
         "vhm_aws_secret_access_key": "{}_vhm_aws_secret_access_key".format(prefix)},
        account_key="{}_vhm_aws_account".format(prefix))
    for vhm in virtual_host_managers:
        if (vhm.get("type") or "aws") == "aws":
            vhm.setdefault("access_key_id", creds["vhm_aws_access_key_id"])
            vhm.setdefault("secret_access_key", creds["vhm_aws_secret_access_key"])


def step_retry_key(prefix: str, hostname: str, label: str) -> str:
    """The forever-retry key of one provisioning step, scoped to the product and the server."""
    return "{}:{}:{}".format(prefix, hostname, label)


def step_retry_argv(script: str, lab_file: str, label: str) -> list:
    """The argv a step's forever-retry worker runs: the add-on script, unbuffered, with --retry-step-worker <label>."""
    return [sys.executable, "-u", str(Path(script).resolve()), str(Path(lab_file).resolve()),
            "--retry-step-worker", label]


def needs_provisioning(cfg: dict, prefix: str) -> bool:
    """True when any field that provision() acts on is set."""
    return (cfg.get("{}_mcp_server".format(prefix)) is not None
            or any(cfg.get("{}_{}".format(prefix, f)) for f in _PROVISIONING_FIELDS))


def provision(hostname: str, cfg: dict, prefix: str, script: str, lab_file: str = None, only_step: str = None) -> None:
    """
    Configure the running server from the add-on section, one idempotent step per feature, in dependency order. `cfg`
    is server_cfg()'s result. Each step runs through sc.run_provisioning_step(), so a failing step does not skip the
    ones after it; with `lab_file` a step that exhausts its retries is handed to a forever-retry worker (`script` is
    the add-on script that worker re-runs).

    only_step: the worker mode of --retry-step-worker. Every step except the one named is skipped, and that one runs
    until it succeeds, then the process exits. Dies when no step has that label.
    """
    if not needs_provisioning(cfg, prefix):
        return
    sc.ensure_spacecmd_config(hostname, PODMAN_EXEC, cfg["{}_admin_user".format(prefix)],
                              cfg["{}_admin_pass".format(prefix)])
    matched = []

    if only_step:
        def rps(label, func, *args, **kwargs):
            if label != only_step:
                return
            matched.append(label)
            kwargs.pop("retries", None)
            kwargs.pop("retry_delay", None)
            sc.run_forever_retry_worker(step_retry_key(prefix, hostname, label), lambda: func(*args, **kwargs))
            sys.exit(0)
    else:
        def rps(label, func, *args, retries=1, retry_delay=15, **kwargs):
            sc.run_provisioning_step(
                label, func, *args, retries=retries, retry_delay=retry_delay, forever=bool(lab_file),
                retry_key=step_retry_key(prefix, hostname, label),
                retry_argv=step_retry_argv(script, lab_file, label) if lab_file else None, **kwargs)

    e, p = PODMAN_EXEC, prefix
    admin, password = cfg["{}_admin_user".format(p)], cfg["{}_admin_pass".format(p)]
    vhms = cfg.get("{}_virtual_host_managers".format(p)) or []
    if vhms:
        rps("vhm credentials", resolve_vhm_credentials, cfg, p, vhms)
    rps("channels sync", sc.ensure_channels_synced, hostname, e, (cfg.get("{}_sync_channels".format(p)) or "").split())
    rps("config channels", sc.ensure_config_channels, hostname, e, cfg, p)
    rps("salt states", sc.ensure_salt_states, hostname, e, cfg, p)
    rps("monitoring", sc.ensure_monitoring, hostname, e, cfg, p)
    # System groups come before any activation key: activationkey_addgroups fails on a group that does not exist yet.
    rps("system groups", sc.ensure_system_groups, hostname, e, cfg, p)
    # Snippets come before distributions and kickstart profiles, which can use them through $SNIPPET(...).
    rps("snippets", sc.ensure_snippets, hostname, e, cfg, p)
    rps("distributions", sc.ensure_distributions, hostname, e, cfg, p)
    rps("image stores", sc.ensure_image_stores, hostname, e, cfg, p)
    rps("image profiles", sc.ensure_image_profiles, hostname, e, cfg, p)
    # Before any --import-images run: an import's build host must already have the entitlement.
    rps("image build hosts", sc.ensure_container_build_hosts, hostname, e, cfg, p)
    rps("activation key", sc.ensure_activation_key, hostname, e, cfg, p, retries=3, retry_delay=15)
    rps("appstreams", sc.ensure_appstreams, hostname, e, cfg, p)
    rps("activation key packages", sc.ensure_activation_key_packages, hostname, e, cfg, p)
    rps("activation keys", sc.ensure_activation_keys, hostname, e, cfg, p, retries=3, retry_delay=15)
    # Kickstart profiles come after activation keys, which they can link to.
    rps("kickstart profiles", sc.ensure_kickstart_profiles, hostname, e, cfg, p, retries=3, retry_delay=15)
    rps("users", sc.ensure_users, hostname, e, cfg, p)
    rps("access groups", sc.ensure_access_groups, hostname, e, cfg, p)
    # The Ansible control node and its paths depend on a client that registers on its own schedule, so they get the
    # widest retry window: ten attempts, 60 seconds apart.
    rps("ansible control node", sc.ensure_ansible_control_node, hostname, e, cfg, p, retries=10, retry_delay=60)
    rps("ansible paths", sc.ensure_ansible_paths, hostname, e, cfg, p, retries=10, retry_delay=60)
    rps("content projects", sc.ensure_content_projects, hostname, e, cfg, p)
    # Content comes before the policies that name it.
    rps("SCAP content", sc.ensure_scap_content, hostname, e, cfg, p, admin, password)
    rps("SCAP policies", sc.ensure_scap_policies, hostname, e, cfg, p, admin, password)
    rps("custom info keys", sc.ensure_custom_info_keys, hostname, e, cfg, p)
    # Custom values come right after the key definitions: setCustomValues fails on an undefined key.
    rps("system custom values", sc.ensure_system_custom_values, hostname, e, cfg, p)
    rps("system tags", sc.ensure_system_tags, hostname, e, cfg, p)
    rps("environments", sc.ensure_environments, hostname, e, cfg, p)
    rps("grafana formula", sc.ensure_grafana_formula, hostname, e, cfg, p)
    rps("virtual host managers", sc.ensure_virtual_host_managers, hostname, e, cfg, p)
    rps("mcp server", sc.ensure_mcp_server, hostname, e, cfg, p)
    # Custom channels come before the patches created in them.
    rps("custom channels", sc.ensure_custom_channels, hostname, e, cfg, p)
    rps("patches", sc.ensure_patches, hostname, e, cfg, p)
    rps("recurring actions", sc.ensure_recurring_schedules, hostname, e, cfg, p)
    rps("maintenance calendars", sc.ensure_maintenance_calendars, hostname, e, cfg, p)
    rps("maintenance schedules", sc.ensure_maintenance_schedules, hostname, e, cfg, p)
    rps("action chains", sc.ensure_action_chains, hostname, e, cfg, p)
    rps("system profiles", sc.ensure_system_profiles, hostname, e, cfg, p)
    # Organizations run last; their own keys, groups and users depend on the same steps above.
    rps("organizations", sc.ensure_orgs, hostname, e, cfg, p, admin, password, retries=3, retry_delay=15)
    # Transfers need the destination organization and its trust, made by the step above.
    rps("org system transfers", sc.ensure_org_system_transfers, hostname, e, cfg, p)

    if only_step and not matched:
        die("--retry-step-worker: '{}' is not a provisioning step this lab's configuration reaches on '{}'".format(
            only_step, hostname))


# ─── Explicit triggers (never automatic) ─────────────────────────────────────

def clm_action_key(prefix: str, hostname: str, project: str, wait_env: str) -> str:
    """The forever-retry key of one content lifecycle action, scoped to the server, project and environment."""
    return "{}:{}:clm:{}/{}".format(prefix, hostname, project, wait_env)


def _trigger_clm_action(hostname: str, exec_prefix: str, project: str, action: str, action_cfg: dict) -> None:
    """Issue one build or promote call."""
    if action == "build":
        sc.build_content_project(hostname, exec_prefix, project, action_cfg.get("message"))
    else:
        from_env = action_cfg.get("from_env")
        if not from_env:
            die("content_lifecycle_actions: a 'promote' entry requires 'from_env'")
        sc.promote_content_project(hostname, exec_prefix, project, from_env)


def wait_for_clm_with_restart_retry(hostname: str, exec_prefix: str, project: str, action: str, action_cfg: dict,
                                    wait_env: str, timeout: int = 1800, stall_timeout: int = 300,
                                    max_restarts: int = 1) -> str:
    """
    Wait for `project`/`wait_env` to be built or failed, recovering from the server's content lifecycle align worker
    wedging: after `stall_timeout` seconds without a final status, restart uyuni-server.service, wait for it to be
    healthy, trigger the same action again and wait for what is left of `timeout`. After `max_restarts` recoveries the
    last wait dies on timeout. Returns the final status.
    """
    remaining = timeout
    restarts = 0
    while True:
        final_attempt = restarts >= max_restarts
        this_wait = remaining if final_attempt else min(stall_timeout, remaining)
        status = sc.wait_for_content_environment(hostname, exec_prefix, project, wait_env,
                                                  timeout=this_wait, die_on_timeout=final_attempt)
        if status in ("built", "failed"):
            return status
        remaining -= this_wait
        restarts += 1
        print("  Environment '{}/{}' still '{}' after {}s — restarting uyuni-server and retrying the {} (recovery "
              "attempt {}/{})".format(project, wait_env, status, this_wait, action, restarts, max_restarts))
        ssh_run(hostname, "systemctl restart uyuni-server.service", check=False)
        ensure_server_container_active(hostname)
        _trigger_clm_action(hostname, exec_prefix, project, action, action_cfg)


def run_clm_actions(hostname: str, cfg: dict, prefix: str, exec_prefix: str, script: str, lab_file: str = None,
                    only_label: str = None) -> None:
    """
    Run every <prefix>_content_lifecycle_actions entry (not idempotent). On a podman deployment each wait recovers a
    stuck build (wait_for_clm_with_restart_retry), and with `lab_file` an entry still not built after that is handed to
    a forever-retry worker that repeats trigger, wait and recovery. `only_label` (<project>/<wait_env>) is that worker:
    it runs just the one entry, until it succeeds. On Kubernetes the actions run through
    sc.run_content_lifecycle_actions, without the host-level restart.
    """
    actions = cfg.get("{}_content_lifecycle_actions".format(prefix)) or []
    if not actions:
        print("No {}_content_lifecycle_actions entries — nothing to run.".format(prefix))
        return
    if exec_prefix != PODMAN_EXEC:
        sc.run_content_lifecycle_actions(hostname, exec_prefix, cfg, prefix)
        return
    for a in actions:
        project, action = a.get("project"), a.get("action")
        if not project or action not in ("build", "promote"):
            die("{}_content_lifecycle_actions: an entry needs 'project' and action 'build' or 'promote'".format(prefix))
        wait_env = a.get("wait_env") if a.get("wait") else None
        if a.get("wait") and not wait_env:
            die("content_lifecycle_actions: 'wait' requires 'wait_env' (the environment to poll — the first stage "
                "for a build, the successor stage for a promote)")
        label = "{}/{}".format(project, wait_env) if wait_env else None
        if only_label and label != only_label:
            continue
        timeout = a.get("wait_timeout") or 1800

        if only_label:
            def attempt():
                _trigger_clm_action(hostname, exec_prefix, project, action, a)
                return wait_for_clm_with_restart_retry(hostname, exec_prefix, project, action, a, wait_env,
                                                       timeout=timeout)
            sc.run_forever_retry_worker(clm_action_key(prefix, hostname, project, wait_env), attempt)
            return

        _trigger_clm_action(hostname, exec_prefix, project, action, a)
        if not wait_env:
            continue
        try:
            status = wait_for_clm_with_restart_retry(hostname, exec_prefix, project, action, a, wait_env,
                                                     timeout=timeout)
            print("  Environment '{}/{}' reached status '{}'".format(project, wait_env, status))
        except SystemExit:
            if not lab_file:
                raise
            sc.launch_forever_retry(clm_action_key(prefix, hostname, project, wait_env),
                                    step_retry_argv(script, lab_file, label))
            print("  Environment '{}/{}' still not built after the stuck-build recovery — handed off to a background "
                  "retry that keeps trying until it succeeds.".format(project, wait_env))


def run_ansible_playbooks(hostname: str, cfg: dict, prefix: str, exec_prefix: str) -> None:
    """Schedule every <prefix>_ansible_playbooks entry once (not idempotent) and print each action id."""
    playbooks = cfg.get("{}_ansible_playbooks".format(prefix)) or []
    if not playbooks:
        print("No {}_ansible_playbooks entries — nothing to run.".format(prefix))
        return
    for pb in playbooks:
        if pb.get("control_node_id") is None or not pb.get("playbook_path") or not pb.get("inventory_path"):
            die("{}_ansible_playbooks: an entry needs 'control_node_id', 'playbook_path' and "
                "'inventory_path'".format(prefix))
        action_id = sc.schedule_ansible_playbook(
            hostname, exec_prefix, pb["control_node_id"], pb["playbook_path"], pb["inventory_path"],
            earliest=pb.get("earliest"), action_chain_label=pb.get("action_chain_label") or "",
            test_mode=bool(pb.get("test_mode")), extra_vars=pb.get("extra_vars"),
            flush_cache=bool(pb.get("flush_cache")))
        print("  Check status later with: spacecmd schedule_details {a} / schedule_getoutput {a}".format(a=action_id))


def _nothing_or(field: str, cfg: dict, func, *args) -> None:
    """Run func(*args) when cfg[field] has entries, else say there is nothing to run."""
    if not cfg.get(field):
        print("No {} entries — nothing to run.".format(field))
        return
    func(*args)


def export_config(hostname: str, cfg: dict, prefix: str, exec_prefix: str, output_path: str = None) -> None:
    """
    Print the live server's configuration as this add-on's JSON section (sc.export_config), or write it to
    `output_path`. Read-only. Passwords cannot be recovered, since the server keeps only hashes.
    """
    result = sc.export_config(hostname, exec_prefix, cfg["{}_admin_user".format(prefix)],
                              cfg["{}_admin_pass".format(prefix)], prefix)
    text = json.dumps(result, indent=2)
    if output_path:
        Path(output_path).write_text(text + "\n")
        print("# Wrote live config from '{}' to {}".format(hostname, output_path), file=sys.stderr)
        print("# Review the _export_note field(s) under {}_orgs before using this — passwords could not be recovered "
              "and must be filled in by hand.".format(prefix), file=sys.stderr)
    else:
        print(text)


# flag: (what it does, whether it takes an argument). Every one of them needs the server running.
TRIGGERS = {
    "--run-ansible-playbooks": ("schedule <prefix>_ansible_playbooks", False),
    "--run-clm-actions": ("build/promote <prefix>_content_lifecycle_actions", False),
    "--run-scap-scans": ("schedule <prefix>_scap_scans", False),
    "--sync-maintenance-calendars": ("push <prefix>_maintenance_calendars", False),
    "--run-recurring-schedules": ("create <prefix>_environments' recurring schedules", False),
    "--cve-audit": ("patch-status audit for one CVE (CVE-YYYY-NNNNN)", True),
    "--cve-audit-images": ("the same, for container and OS images", True),
    "--export-config": ("print the live configuration as JSON, or write it to the optional file", None),
    "--import-images": ("schedule <prefix>_image_imports", False),
    "--build-images": ("schedule <prefix>_image_builds", False),
    "--enable-sso": ("deploy Keycloak and enable <prefix>_sso", False),
    "--provision-guests": ("schedule <prefix>_virtual_guests", False),
    "--enable-ansible-control-nodes": ("enable <prefix>_ansible_control_nodes and register <prefix>_ansible_paths",
                                       False),
    "--retry-step-worker": ("internal: the forever-retry worker of one provisioning step or CLM action", True),
}


def trigger_usage(script_name: str, prefix: str) -> str:
    """The usage lines of every trigger flag, for the add-on's --help."""
    lines = []
    for flag, (what, arg) in TRIGGERS.items():
        arg_text = {True: " <argument>", False: "", None: " [<file>]"}[arg]
        lines.append("       {} <lab-file> {}{}   # {}".format(script_name, flag, arg_text,
                                                            what.replace("<prefix>", prefix)))
    return "\n".join(lines)


def run_trigger(flag: str, argument: str, hostname: str, cfg: dict, prefix: str, exec_prefix: str, script: str,
                lab_file: str) -> None:
    """
    Run trigger `flag` against the server on `hostname`. `cfg` is server_cfg()'s result; `argument` is the value a
    flag takes (a CVE id, a step label, an export file) or None. Dies on a flag that needs an argument without one.
    """
    if TRIGGERS[flag][1] and not argument:
        die("{} needs an argument".format(flag))
    if flag == "--retry-step-worker":
        if "/" in argument:
            run_clm_actions(hostname, cfg, prefix, exec_prefix, script, only_label=argument)
        else:
            provision(hostname, cfg, prefix, script, only_step=argument)
        return
    sc.ensure_spacecmd_config(hostname, exec_prefix, cfg["{}_admin_user".format(prefix)],
                              cfg["{}_admin_pass".format(prefix)])
    f = lambda suffix: "{}_{}".format(prefix, suffix)  # noqa: E731
    if flag == "--run-ansible-playbooks":
        run_ansible_playbooks(hostname, cfg, prefix, exec_prefix)
    elif flag == "--run-clm-actions":
        run_clm_actions(hostname, cfg, prefix, exec_prefix, script, lab_file=lab_file)
    elif flag == "--run-scap-scans":
        _nothing_or(f("scap_scans"), cfg, sc.run_scap_scans, hostname, exec_prefix, cfg, prefix)
    elif flag == "--sync-maintenance-calendars":
        _nothing_or(f("maintenance_calendars"), cfg, sc.ensure_maintenance_calendars, hostname, exec_prefix, cfg,
                    prefix)
    elif flag == "--run-recurring-schedules":
        if not any(env.get("recurring_schedule") for env in cfg.get(f("environments")) or []):
            print("No {} entries with a recurring_schedule — nothing to run.".format(f("environments")))
            return
        sc.run_environment_schedules(hostname, exec_prefix, cfg, prefix)
    elif flag == "--cve-audit":
        print(sc.list_systems_by_patch_status(hostname, exec_prefix, argument))
    elif flag == "--cve-audit-images":
        print(sc.list_images_by_patch_status(hostname, exec_prefix, argument))
    elif flag == "--export-config":
        export_config(hostname, cfg, prefix, exec_prefix, argument)
    elif flag == "--import-images":
        _nothing_or(f("image_imports"), cfg, sc.import_images, hostname, exec_prefix, cfg, prefix)
    elif flag == "--build-images":
        _nothing_or(f("image_builds"), cfg, sc.build_images, hostname, exec_prefix, cfg, prefix)
    elif flag == "--enable-sso":
        _nothing_or(f("sso"), cfg, sc.ensure_sso, hostname, exec_prefix, cfg, prefix)
    elif flag == "--provision-guests":
        _nothing_or(f("virtual_guests"), cfg, sc.provision_virtual_guests, hostname, exec_prefix, cfg, prefix)
    elif flag == "--enable-ansible-control-nodes":
        sc.ensure_ansible_control_node(hostname, exec_prefix, cfg, prefix)
        sc.ensure_ansible_paths(hostname, exec_prefix, cfg, prefix)


# ─── Validation ──────────────────────────────────────────────────────────────

def validate(v, prefix: str) -> None:
    """Report, on Validator `v`, what the schema cannot say about the shared server fields of section `prefix`."""
    cfg = v.definition.get(prefix, {}) or {}
    section = "{0}.{0}".format(prefix)
    v.vbool(prefix, "{}_salt_auto_accept".format(prefix))
    v.vbool(prefix, "{}_preinstalled".format(prefix))
    auto = "{}_activation_key_auto_child_channels".format(prefix)
    for key_cfg in [cfg] + [k for k in cfg.get("{}_activation_keys".format(prefix)) or [] if isinstance(k, dict)]:
        if is_true(key_cfg.get(auto)) and not key_cfg.get("{}_activation_key_base_channel".format(prefix)):
            v.errors.append("[ERROR] {}.{}: needs {}_activation_key_base_channel on the same key".format(
                prefix, auto, prefix))
    for entry in cfg.get("{}_salt_states".format(prefix)) or []:
        if not isinstance(entry, dict) or not _PLAIN_NAME_RE.match(str(entry.get("name", ""))):
            v.errors.append("[ERROR] {}_salt_states: every entry needs a 'name' of letters, digits, '.', '_' and '-' "
                            "(it is the directory under /srv/salt)".format(section))
            continue
        if bool(entry.get("url")) == bool(entry.get("rpm")):
            v.errors.append("[ERROR] {}_salt_states[{}]: set exactly one of 'url' and 'rpm'".format(
                section, entry.get("name")))
        for key in ("url", "rpm"):
            if entry.get(key) and not str(entry[key]).startswith(("http://", "https://")):
                v.errors.append("[ERROR] {}_salt_states[{}].{}: must be an http(s) URL".format(
                    section, entry.get("name"), key))
        if entry.get("sha256") and not re.match(r"^[0-9a-fA-F]{64}$", str(entry["sha256"])):
            v.errors.append("[ERROR] {}_salt_states[{}].sha256: must be 64 hex characters".format(
                section, entry.get("name")))
    for entry in cfg.get("{}_scap_content".format(prefix)) or []:
        if not isinstance(entry, dict) or not entry.get("name") or not (entry.get("datastream") or entry.get("url")):
            v.errors.append("[ERROR] {}_scap_content: every entry needs a 'name' and a 'datastream' or a "
                            "'url'".format(section))
            continue
        for key in ("url", "xccdf_url"):
            if entry.get(key) and not str(entry[key]).startswith(("http://", "https://")):
                v.errors.append("[ERROR] {}_scap_content[{}].{}: must be an http(s) URL".format(
                    section, entry["name"], key))
    for scan in cfg.get("{}_scap_scans".format(prefix)) or []:
        if not isinstance(scan, dict):
            continue
        kinds = [k for k in ("policy", "scap_content", "xccdf_path") if scan.get(k)]
        if len(kinds) != 1 or bool(scan.get("system")) == bool(scan.get("group")):
            v.errors.append("[ERROR] {}_scap_scans: every entry needs one of 'system' or 'group' and exactly one of "
                            "'policy', 'scap_content' or 'xccdf_path'".format(section))
        elif kinds == ["scap_content"] and not scan.get("xccdf_profile_id"):
            v.errors.append("[ERROR] {}_scap_scans: a 'scap_content' entry needs 'xccdf_profile_id'".format(section))
    for entry in cfg.get("{}_bootstrap_scripts".format(prefix)) or []:
        if not isinstance(entry, dict) or not entry.get("url") or not _PLAIN_NAME_RE.match(str(entry.get("name", ""))):
            v.errors.append("[ERROR] {}_bootstrap_scripts: every entry needs a plain file 'name' (letters, digits, "
                            "'.', '_', '-') and a 'url'".format(section))
    for dist in cfg.get("{}_distributions".format(prefix)) or []:
        for key in ("iso_url", "iso_checksum_url"):
            if isinstance(dist, dict) and dist.get(key) and not str(dist[key]).startswith(("http://", "https://")):
                v.errors.append("[ERROR] {}_distributions[{}].{}: must be an http(s) URL".format(
                    section, dist.get("name", "?"), key))
    for ks in cfg.get("{}_kickstart_profiles".format(prefix)) or []:
        if not isinstance(ks, dict):
            continue
        agama = ks.get("agama_profile")
        if agama is not None:
            if not isinstance(agama, dict) or not isinstance(agama.get("product"), dict) or not agama["product"].get("id"):
                v.errors.append("[ERROR] {}_kickstart_profiles[{}].agama_profile: must be an Agama profile object with "
                                "product.id".format(section, ks.get("name", "?")))
            extra = [k for k in ("root_password", "variables", "activation_keys", "child_channels", "scripts") if ks.get(k)]
            if extra:
                v.errors.append("[ERROR] {}_kickstart_profiles[{}]: {} do not apply to an agama_profile entry; put them "
                                "in the Agama profile".format(section, ks.get("name", "?"), ", ".join(extra)))
        for script in ks.get("scripts") or []:
            if (not isinstance(script, dict) or not script.get("name") or not script.get("contents")
                    or (script.get("type") or "post") not in ("pre", "post")):
                v.errors.append("[ERROR] {}_kickstart_profiles[{}].scripts: every script needs 'name', 'contents' and a "
                                "'type' of pre or post".format(section, ks.get("name", "?")))
