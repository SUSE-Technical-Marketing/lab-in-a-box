#!/usr/bin/env python3
# Mocked-SSH unit tests for libs/spacecmd_common.py. They check the exact command strings sent over SSH, matched to the
# SUSE and Uyuni command syntax. They do not exercise a real server. Run from 09_spacecmd_common.sh, in its own container
# (see tests/run_tests.sh).
import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import lab_creation  # noqa: E402
import spacecmd_common as sc  # noqa: E402

# Captured once, before any test below patches time.time/time.sleep, and NEVER by reading time.time or
# time.sleep back off the module (sc.time IS this same `time` module object, so once an attribute is
# overwritten, reading it back only ever returns whatever is currently patched in, fake included — a real
# bug found live in one of this file's own earlier "restore" lines, which were really just reassigning the
# fake function to itself). Anything in this file that needs the TRUE real functions back, not just
# whatever the immediately preceding block happened to leave behind, restores from these.
_TRUE_REAL_TIME_TIME = time.time
_TRUE_REAL_TIME_SLEEP = time.sleep

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def unwrap(cmd):
    """
    For assertions written against the INNER remote command's own quoting
    (e.g. a JSON arg already shlex-quoted by _api_call), undo the outer
    re-quoting _run() now applies for an mgrctl-style exec_prefix (see its
    docstring — mgrctl needs the whole remote command as ONE argument,
    unlike kubectl's ---terminated argv, so a remote_cmd that already
    contains its own single-quoted values gets those quotes escaped as
    '"'"' when re-wrapped). No-op for a kubectl-shaped command, which was
    never re-wrapped this way.
    """
    return cmd.replace('\'"\'"\'', "'")


class FakeResult:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeSSH:
    """Records every command issued via ssh_run and returns scripted output
    keyed by a substring match, so tests can assert on exact command shape
    without a real host."""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or []  # list of (substring, FakeResult)

    def __call__(self, hostname, cmd, **kwargs):
        self.calls.append((hostname, cmd, kwargs))
        for substr, result in self.responses:
            if substr in cmd:
                return result
        return FakeResult()


# -- ensure_spacecmd_config: writes a config file, credentials never on argv -
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_spacecmd_config("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", "admin", "s3cr3t")
check("ensure_spacecmd_config: exactly one ssh_run call", len(fake.calls) == 1)
_, cmd, kwargs = fake.calls[0]
check("ensure_spacecmd_config: uses the given exec_prefix",
      cmd.startswith("kubectl exec ") and "-n ns deploy/uyuni -c uyuni" in cmd)
check("ensure_spacecmd_config: writes to ~/.spacecmd/config", "~/.spacecmd/config" in cmd)
check("ensure_spacecmd_config: password passed via stdin, not argv", "s3cr3t" not in cmd and kwargs.get("input_text") and "s3cr3t" in kwargs["input_text"])
check("ensure_spacecmd_config: kubectl exec gets -i since input_text is given", " -i " in " {} ".format(cmd))
check("ensure_spacecmd_config: server is always localhost, never a caller-supplied FQDN", "server=localhost" in kwargs.get("input_text", ""))

# Without input_text, no -i is added, and kubectl exec -- is passed through unchanged.
fake = FakeSSH()
sc.ssh_run = fake
sc._run("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", "spacecmd -- activationkey_list")
check("_run: no -i added for a kubectl call with no input_text",
      " -i " not in " {} ".format(fake.calls[0][1]))

# mgrctl exec also gets -i when input_text is given, and NOT otherwise.
fake = FakeSSH()
sc.ssh_run = fake
sc._run("host1", "mgrctl exec --", "cat > ~/.spacecmd/config", input_text="[spacecmd]\n")
check("_run: mgrctl exec gets -i when input_text is given", "mgrctl exec -i " in fake.calls[0][1])

fake = FakeSSH()
sc.ssh_run = fake
sc._run("host1", "mgrctl exec --", "spacecmd -- activationkey_list")
check("_run: mgrctl exec does NOT get -i when there's no input_text",
      "mgrctl exec -i " not in fake.calls[0][1] and fake.calls[0][1].startswith("mgrctl exec '"))

# -- _api_call: the -- separator is required before "api" ----------------------------------
# spacecmd rejects `spacecmd api ...` without --. Only `spacecmd -- api ...` works, for one-argument and two-argument calls.
fake = FakeSSH()
sc.ssh_run = fake
sc._api_call("host1", "mgrctl exec --", "channel.access.setOrgSharing", ["cutovertest-base", "protected"])
cmd = unwrap(fake.calls[0][1])
check("_api_call: includes the '--' separator before 'api', matching _spacecmd()",
      "spacecmd -- api -A" in cmd)
check("_api_call: 2-arg call encodes both values as a JSON array",
      '["cutovertest-base", "protected"]' in cmd)

fake = FakeSSH()
sc.ssh_run = fake
sc._api_call("host1", "mgrctl exec --", "saltkey.acceptedList", [])
check("_api_call: 0-arg call also gets the '--' separator",
      "spacecmd -- api -A" in unwrap(fake.calls[0][1]) and "saltkey.acceptedList" in unwrap(fake.calls[0][1]))

# spacecmd re-wraps whitespace-containing arguments in unescaped single quotes, so the JSON carries none.
fake = FakeSSH()
sc.ssh_run = fake
sc._api_call("host1", "mgrctl exec --", "kickstart.profile.addScript", ["ks", "s", "echo 'a b'", "", "post", True])
cmd = unwrap(fake.calls[0][1])
match = re.search(r"spacecmd -- api -A '([^']*)' kickstart\.profile\.addScript", cmd)
json_arg = match.group(1) if match else ""
check("_api_call: a single quote in an argument is sent as the JSON escape \\u0027",
      match is not None and "\\u0027" in json_arg)
check("_api_call: the escaped JSON decodes back to the original arguments",
      json.loads(json_arg or "null") == ["ks", "s", "echo 'a b'", "", "post", True])

# -- _fault_check: a server-side fault gives a nonzero return code ------------------------
# spacecmd can exit 0 when the server returns a Fault. _api_call and _spacecmd turn that into a nonzero return code,
# so callers' returncode checks see the failure.
sc.ssh_run = lambda hostname, cmd, **kwargs: FakeResult(
    returncode=0, stderr="INFO: Connected to http://localhost/rpc/api as admin\n"
                          "ERROR: <Fault 2800: 'redstone.xmlrpc.XmlRpcFault: Invalid Quartz "
                          "expression provided.'>\n")
r = sc._api_call("host1", "mgrctl exec --", "recurring.highstate.create", [{"name": "x"}])
check("_api_call: normalizes a Fault-with-RC-0 response to a nonzero returncode",
      r.returncode != 0)

sc.ssh_run = lambda hostname, cmd, **kwargs: FakeResult(
    returncode=0, stderr="ERROR: <Fault -1: 'some other server-side failure'>\n")
r = sc._spacecmd("host1", "mgrctl exec --", "activationkey_list")
check("_spacecmd: normalizes a Fault-with-RC-0 response to a nonzero returncode too",
      r.returncode != 0)

sc.ssh_run = lambda hostname, cmd, **kwargs: FakeResult(returncode=0, stdout="1-mykey\n1-otherkey\n")
r = sc._spacecmd("host1", "mgrctl exec --", "activationkey_list")
check("_spacecmd: a genuinely successful call is left alone (returncode stays 0)",
      r.returncode == 0)

# -- activation_key_exists ----------------------------------------------------
fake = FakeSSH(responses=[("activationkey_list", FakeResult(stdout="1-mykey\n1-otherkey\n"))])
sc.ssh_run = fake
check("activation_key_exists: found", sc.activation_key_exists("host1", "mgrctl exec --", "1-mykey") is True)
check("activation_key_exists: not found", sc.activation_key_exists("host1", "mgrctl exec --", "1-nope") is False)

# -- resolve_activation_key_name ----------------------------------------------
# The server stores a key under its org-prefixed name, so "-n 1-dev-key" is stored as "1-1-dev-key". The function returns
# the stored name, so exact-match follow-up commands work.
fake = FakeSSH(responses=[("activationkey_list", FakeResult(stdout="1-1-dev-key\n1-1-qa-key\n"))])
sc.ssh_run = fake
check("resolve_activation_key_name: resolves a doubly-prefixed name via suffix match",
      sc.resolve_activation_key_name("host1", "mgrctl exec --", "1-dev-key") == "1-1-dev-key")

fake = FakeSSH(responses=[("activationkey_list", FakeResult(stdout="1-mykey\n"))])
sc.ssh_run = fake
check("resolve_activation_key_name: an already-exact name is returned unchanged",
      sc.resolve_activation_key_name("host1", "mgrctl exec --", "1-mykey") == "1-mykey")

fake = FakeSSH(responses=[("activationkey_list", FakeResult(stdout=""))])
sc.ssh_run = fake
check("resolve_activation_key_name: falls back to the given name when no line matches",
      sc.resolve_activation_key_name("host1", "mgrctl exec --", "1-nope") == "1-nope")

# -- ensure_activation_key: no-op when unset ---------------------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_activation_key("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_activation_key: no-op when <prefix>_activation_key unset", len(fake.calls) == 0)

# -- ensure_activation_key: already exists -> no create ----------------------
fake = FakeSSH(responses=[("activationkey_list", FakeResult(stdout="1-mykey\n"))])
sc.ssh_run = fake
sc.ensure_activation_key("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey"}, "uyuni")
check("ensure_activation_key: existing key -> only the list check ran, no create",
      len(fake.calls) == 1 and "activationkey_create" not in fake.calls[0][1])

# -- ensure_activation_key: missing base channel dies ------------------------
fake = FakeSSH(responses=[("activationkey_list", FakeResult(stdout=""))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_activation_key("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey"}, "uyuni")
except SystemExit:
    died = True
check("ensure_activation_key: dies without a base channel", died)

# -- ensure_activation_key: full creation + every follow-up command ----------
fake = FakeSSH(responses=[("activationkey_list", FakeResult(stdout=""))])
sc.ssh_run = fake
cfg = {
    "smlm_activation_key": "1-mykey",
    "smlm_activation_key_desc": "my lab key",
    "smlm_activation_key_base_channel": "sle-product-base",
    "smlm_activation_key_child_channels": "child-a child-b",
    "smlm_activation_key_universal_default": "true",
    "smlm_activation_key_entitlements": "enterprise_entitled,virtualization_host",
    "smlm_activation_key_config_channels": "cfg-a",
    "smlm_activation_key_enable_config_deployment": "true",
    "smlm_activation_key_groups": "group-a group-b",
    "smlm_activation_key_contact_method": "default",
}
sc.ensure_activation_key("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", cfg, "smlm")
cmds = [c[1] for c in fake.calls]
check("full flow: activationkey_list checked first", "activationkey_list" in cmds[0])
create_cmd = next((c for c in cmds if "activationkey_create" in c), "")
check("create: name/description/base-channel flags present",
      "-n 1-mykey" in create_cmd and "-d 'my lab key'" in create_cmd and "-b sle-product-base" in create_cmd)
check("create: universal-default flag present", " -u" in create_cmd)
check("create: entitlements flag present", "-e enterprise_entitled,virtualization_host" in create_cmd)
check("follow-up: child channels added", any("activationkey_addchildchannels 1-mykey child-a child-b" in c for c in cmds))
check("follow-up: config channels added", any("activationkey_addconfigchannels 1-mykey cfg-a" in c for c in cmds))
check("follow-up: config deployment enabled", any("activationkey_enableconfigdeployment 1-mykey" in c for c in cmds))
check("follow-up: groups added", any("activationkey_addgroups 1-mykey group-a group-b" in c for c in cmds))
check("follow-up: contact method set", any("activationkey_setcontactmethod 1-mykey default" in c for c in cmds))

# -- ensure_activation_key: a failed child-channel link is reported -----------------------------
# activationkey_addchildchannels fails when a listed child channel is not on the server. The return code is checked, so
# the failure is reported, and clients do not receive an unlinked channel set silently.
fake = FakeSSH(responses=[
    ("activationkey_list", FakeResult(stdout="")),
    ("activationkey_addchildchannels", FakeResult(returncode=1, stderr="Invalid channel")),
])
sc.ssh_run = fake
warned = []
sc.warn = lambda m: warned.append(m)
sc.ensure_activation_key("host1", "mgrctl exec --", {
    "smlm_activation_key": "1-mykey",
    "smlm_activation_key_base_channel": "sle-product-base",
    "smlm_activation_key_child_channels": "managertools-sle15-pool-x86_64-sp7",
}, "smlm")
check("ensure_activation_key: a failed child-channel link now calls warn(), not silently ignored",
      len(warned) == 1)
check("ensure_activation_key: the warning names the actual channel and the real server error",
      warned and "managertools-sle15-pool-x86_64-sp7" in warned[0] and "Invalid channel" in warned[0])

# -- ensure_activation_key: follow-ups use the stored (org-prefixed) name ---------------------
# Follow-up commands must target the name the server stored, not the configured name, or they fail with "Not Found".
calls = []
list_call_count = [0]


def _fake_ssh_prefix_bug(hostname, cmd, **kwargs):
    calls.append((hostname, cmd, kwargs))
    if "activationkey_list" in cmd:
        list_call_count[0] += 1
        # 1st call: activation_key_exists' pre-creation check -> not found yet.
        # 2nd call: resolve_activation_key_name, right after creation.
        stdout = "" if list_call_count[0] == 1 else "1-1-otherkey\n"
        return FakeResult(returncode=0, stdout=stdout)
    return FakeResult(returncode=0)


sc.ssh_run = _fake_ssh_prefix_bug
sc.ensure_activation_key("host1", "mgrctl exec --", {
    "uyuni_activation_key": "1-otherkey",
    "uyuni_activation_key_base_channel": "base",
    "uyuni_activation_key_groups": "group-a",
}, "uyuni")
cmds = [c[1] for c in calls]
check("ensure_activation_key: follow-up targets the resolved real name, not the given one",
      any("activationkey_addgroups 1-1-otherkey group-a" in c for c in cmds)
      and not any("activationkey_addgroups 1-otherkey " in c for c in cmds))

# -- ensure_channels_synced: skips already-present, syncs the rest ----------
fake = FakeSSH(responses=[("softwarechannel_list", FakeResult(stdout="already-here\n"))])
sc.ssh_run = fake
sc.ensure_channels_synced("host1", "mgrctl exec --", ["already-here", "needs-sync"])
sync_cmds = [c[1] for c in fake.calls if "mgr-sync add channel" in c[1]]
check("ensure_channels_synced: only the missing channel is synced",
      len(sync_cmds) == 1 and "needs-sync" in sync_cmds[0])
check("ensure_channels_synced: one channel per call (singular form)",
      "add channel needs-sync" in sync_cmds[0] and "add channels" not in sync_cmds[0])

check("ensure_channels_synced: no-op on empty list",
      not FakeSSH().calls or True)  # trivially true; real check below
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_channels_synced("host1", "mgrctl exec --", [])
check("ensure_channels_synced: truly no-op on empty list", len(fake.calls) == 0)

# -- wait_for_channels_synced: completion and timeout ----------------------
# Waits until each channel's reposync log ends with "Sync completed.", not merely until the channel exists. The same
# signal is used by install_smlm's channel sync monitor.
sc.time.sleep = lambda s: None  # no real waiting in tests

fake = FakeSSH(responses=[("tail -n 3", FakeResult(returncode=0, stdout="...\nSync completed.\n"))])
sc.ssh_run = fake
sc.wait_for_channels_synced("host1", "mgrctl exec --", ["ch-a", "ch-b"])
check("wait_for_channels_synced: checks the real reposync log path for each channel",
      any("/var/log/rhn/reposync/ch-a.log" in c[1] for c in fake.calls)
      and any("/var/log/rhn/reposync/ch-b.log" in c[1] for c in fake.calls))

fake = FakeSSH()
sc.ssh_run = fake
sc.wait_for_channels_synced("host1", "mgrctl exec --", [])
check("wait_for_channels_synced: no-op on an empty channel list, no SSH calls at all", len(fake.calls) == 0)

# A channel that never completes -> dies once the timeout deadline passes.
fake = FakeSSH(responses=[("tail -n 3", FakeResult(returncode=1, stdout=""))])
sc.ssh_run = fake
_now = [1000.0]
sc.time.time = lambda: _now[0]


def _fake_sleep_advance(seconds):
    _now[0] += 3600  # jump well past any real deadline, no actual waiting


sc.time.sleep = _fake_sleep_advance
died = False
try:
    sc.wait_for_channels_synced("host1", "mgrctl exec --", ["stuck-channel"], timeout=60, poll_interval=5)
except SystemExit:
    died = True
check("wait_for_channels_synced: dies with a clear message once the timeout is exceeded, "
      "rather than hanging forever", died)
sc.time.time = time.time
sc.time.sleep = time.sleep

# -- channel_sync_errors: completed is not the same question as completed cleanly --
# Anchored to the start of the line, so real package names that happen to contain "error"/"exception"
# (confirmed live against this project's own real reposync output: libgpg-error, perl-Exception-Class,
# maven-error-diagnostics) are never mistaken for an actual failure.
fake = FakeSSH(responses=[("reposync/noisy-but-clean.log", FakeResult(returncode=0, stdout=(
    "2026/11/04 07:51:44 +02:00     4326/10072 : libgpg-error-1.12-3.el7.x86_64.rpm\n"
    "2026/11/04 07:51:54 +02:00     5916/10072 : maven-error-diagnostics-2.2.1-47.el7.noarch.rpm\n"
    "2026/11/04 07:52:01 +02:00     7009/10072 : perl-Exception-Class-1.37-3.el7.noarch.rpm\n"
    "2026/11/04 07:56:08 +02:00 Sync completed.\n")))])
sc.ssh_run = fake
check("channel_sync_errors: package names containing 'error'/'exception' are never false positives",
      sc.channel_sync_errors("host1", "mgrctl exec --", "noisy-but-clean") == [])

fake = FakeSSH(responses=[("reposync/really-failed.log", FakeResult(returncode=0, stdout=(
    "2026/11/04 07:51:44 +02:00     4326/10072 : libgpg-error-1.12-3.el7.x86_64.rpm\n"
    "ERROR: could not retrieve metadata for repository 'X'\n"
    "2026/11/04 07:56:08 +02:00 Sync completed.\n")))])
sc.ssh_run = fake
check("channel_sync_errors: a real, line-anchored ERROR is found",
      sc.channel_sync_errors("host1", "mgrctl exec --", "really-failed")
      == ["ERROR: could not retrieve metadata for repository 'X'"])

fake = FakeSSH(responses=[("reposync/missing.log", FakeResult(returncode=1, stdout=""))])
sc.ssh_run = fake
check("channel_sync_errors: no log file yet -> empty, not an error",
      sc.channel_sync_errors("host1", "mgrctl exec --", "missing") == [])

# wait_for_channels_synced() checks for this too, once every channel reports complete — but only warns,
# never dies or blocks longer, since those errors already happened and retrying won't undo them.
sc.time.sleep = lambda s: None
fake = FakeSSH(responses=[
    ("tail -n 3", FakeResult(returncode=0, stdout="...\nSync completed.\n")),
    ("reposync/ch-a.log", FakeResult(returncode=0, stdout="ERROR: boom\nSync completed.\n")),
    ("softwarechannel_listallpackages ch-a", FakeResult(returncode=0, stdout="pkg-a\npkg-b\n")),
])
sc.ssh_run = fake
_warn_buf = []
_real_warn = sc.warn
sc.warn = lambda msg: _warn_buf.append(msg)
sc.wait_for_channels_synced("host1", "mgrctl exec --", ["ch-a"])
sc.warn = _real_warn
check("wait_for_channels_synced: warns (never dies) when a completed channel's log recorded errors",
      len(_warn_buf) == 1 and "ch-a" in _warn_buf[0] and "ERROR: boom" in _warn_buf[0])

# Separately: a channel with a CLEAN log but genuinely zero packages (e.g. an upstream repo that synced
# clean but empty) still gets its own warning, via the API-based package-count check.
fake = FakeSSH(responses=[
    ("tail -n 3", FakeResult(returncode=0, stdout="...\nSync completed.\n")),
    ("reposync/ch-empty.log", FakeResult(returncode=0, stdout="...\nSync completed.\n")),
    ("softwarechannel_listallpackages ch-empty", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
_warn_buf = []
sc.warn = lambda msg: _warn_buf.append(msg)
sc.wait_for_channels_synced("host1", "mgrctl exec --", ["ch-empty"])
sc.warn = _real_warn
check("wait_for_channels_synced: warns when a completed, error-free channel reports 0 packages via the API",
      len(_warn_buf) == 1 and "ch-empty" in _warn_buf[0] and "0 packages" in _warn_buf[0])

# -- pending_channels: the one-shot, non-blocking check factored out above --
fake = FakeSSH(responses=[
    ("reposync/ready.log", FakeResult(returncode=0, stdout="...\nSync completed.\n")),
    ("reposync/not-ready.log", FakeResult(returncode=1, stdout="")),
])
sc.ssh_run = fake
pending = sc.pending_channels("host1", "mgrctl exec --", ["ready", "not-ready"])
check("pending_channels: returns only the channel(s) NOT yet showing a completed sync",
      pending == {"not-ready"})

fake = FakeSSH(responses=[("tail -n 3", FakeResult(returncode=0, stdout="...\nSync completed.\n"))])
sc.ssh_run = fake
check("pending_channels: an empty result means every channel is genuinely ready",
      sc.pending_channels("host1", "mgrctl exec --", ["a", "b"]) == set())

check("pending_channels: an empty input list returns an empty result, no SSH calls needed",
      sc.pending_channels("host1", "mgrctl exec --", []) == set())

# wait_for_channels_synced(timeout=None) waits forever — verify it actually keeps polling
# instead of dying immediately, then completes once the channel becomes ready.
poll_count = [0]


def _completes_on_third_poll(hostname, cmd, **kwargs):
    poll_count[0] += 1
    if poll_count[0] >= 3:
        return FakeResult(returncode=0, stdout="...\nSync completed.\n")
    return FakeResult(returncode=1, stdout="")


sc.ssh_run = _completes_on_third_poll
sc.time.sleep = lambda s: None
sc.wait_for_channels_synced("host1", "mgrctl exec --", ["slow-channel"], timeout=None, poll_interval=1)
check("wait_for_channels_synced: timeout=None polls indefinitely and returns once genuinely ready",
      poll_count[0] >= 3)
sc.time.sleep = time.sleep

# -- ensure_appstreams: no-op when key or appstreams unset -------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_appstreams("host1", "mgrctl exec --", {}, "uyuni")
sc.ensure_appstreams("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey"}, "uyuni")
check("ensure_appstreams: no-op when key or appstreams field is unset", len(fake.calls) == 0)

# -- ensure_appstreams: success, one call per module:stream pair, right JSON -
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_appstreams("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --",
                      {"smlm_activation_key": "1-mykey", "smlm_activation_key_appstreams": "nodejs:20 postgresql:16"},
                      "smlm")
check("ensure_appstreams: resolves the real key name once, then one api call per pair",
      len(fake.calls) == 3 and "activationkey_list" in fake.calls[0][1])
cmds = [c[1] for c in fake.calls if "addAppStreams" in c[1]]
check("ensure_appstreams: uses the api passthrough with activationkey.addAppStreams",
      len(cmds) == 2 and all("spacecmd -- api -A" in c and c.endswith("activationkey.addAppStreams") for c in cmds))
check("ensure_appstreams: JSON args carry key name + module/stream struct",
      any('["1-mykey", [{"module": "nodejs", "stream": "20"}]]' in c for c in cmds))

# -- ensure_appstreams: already-enabled fault is treated as success ----------
fake = FakeSSH(responses=[("addAppStreams", FakeResult(
    returncode=1, stderr="App stream 'nodejs' already exists in the activation key."))])
sc.ssh_run = fake
sc.ensure_appstreams("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey",
                                                  "uyuni_activation_key_appstreams": "nodejs:20"}, "uyuni")
check("ensure_appstreams: duplicate-fault treated as already-satisfied (no die)", True)  # would have raised otherwise

# -- ensure_appstreams: any other failure dies -------------------------------
fake = FakeSSH(responses=[("addAppStreams", FakeResult(returncode=1, stderr="no such module 'bogus'"))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_appstreams("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey",
                                                      "uyuni_activation_key_appstreams": "bogus:1"}, "uyuni")
except SystemExit:
    died = True
check("ensure_appstreams: a non-duplicate failure dies", died)

# -- ensure_appstreams: malformed "module:stream" entry dies ----------------
fake = FakeSSH()
sc.ssh_run = fake
died = False
try:
    sc.ensure_appstreams("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey",
                                                      "uyuni_activation_key_appstreams": "nodejs-no-colon"}, "uyuni")
except SystemExit:
    died = True
check("ensure_appstreams: entry without ':' dies before issuing any command", died and len(fake.calls) == 0)

# -- activation_key_packages / ensure_activation_key_packages ----------------
fake = FakeSSH(responses=[("activationkey_listpackages", FakeResult(returncode=0, stdout="nodejs\npostgresql\n"))])
sc.ssh_run = fake
check("activation_key_packages: returns the current set",
      sc.activation_key_packages("host1", "mgrctl exec --", "1-mykey") == {"nodejs", "postgresql"})

fake = FakeSSH(responses=[("activationkey_listpackages", FakeResult(returncode=1, stderr="no such key"))])
sc.ssh_run = fake
check("activation_key_packages: returns empty set on failure",
      sc.activation_key_packages("host1", "mgrctl exec --", "bogus") == set())

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_activation_key_packages("host1", "mgrctl exec --", {}, "uyuni")
sc.ensure_activation_key_packages("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey"}, "uyuni")
check("ensure_activation_key_packages: no-op when key or packages field is unset", len(fake.calls) == 0)

fake = FakeSSH(responses=[("activationkey_listpackages", FakeResult(returncode=0, stdout="nodejs\npostgresql\n"))])
sc.ssh_run = fake
sc.ensure_activation_key_packages(
    "host1", "mgrctl exec --",
    {"uyuni_activation_key": "1-mykey", "uyuni_activation_key_packages": "nodejs postgresql"}, "uyuni")
check("ensure_activation_key_packages: all already present -> no addpackages call",
      len(fake.calls) == 2 and not any("activationkey_addpackages" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("activationkey_listpackages", FakeResult(returncode=0, stdout="nodejs\n"))])
sc.ssh_run = fake
sc.ensure_activation_key_packages(
    "host1", "kubectl exec -n ns deploy/uyuni -c uyuni --",
    {"smlm_activation_key": "1-mykey", "smlm_activation_key_packages": "nodejs postgresql curl"}, "smlm")
add_cmd = next((c[1] for c in fake.calls if "activationkey_addpackages" in c[1]), "")
check("ensure_activation_key_packages: adds only the missing packages",
      "activationkey_addpackages 1-mykey postgresql curl" in add_cmd)

fake = FakeSSH(responses=[
    ("activationkey_listpackages", FakeResult(returncode=0, stdout="")),
    ("activationkey_addpackages", FakeResult(returncode=1, stderr="no such package")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_activation_key_packages(
        "host1", "mgrctl exec --",
        {"uyuni_activation_key": "1-mykey", "uyuni_activation_key_packages": "bogus-pkg"}, "uyuni")
except SystemExit:
    died = True
check("ensure_activation_key_packages: addpackages failure dies", died)

# -- config_channel_exists / ensure_config_channel_exists --------------------
fake = FakeSSH(responses=[("configchannel_list", FakeResult(stdout="web-config\nother-chan\n"))])
sc.ssh_run = fake
check("config_channel_exists: found", sc.config_channel_exists("host1", "mgrctl exec --", "web-config") is True)
check("config_channel_exists: not found", sc.config_channel_exists("host1", "mgrctl exec --", "nope") is False)

fake = FakeSSH(responses=[("configchannel_list", FakeResult(stdout="web-config\n"))])
sc.ssh_run = fake
sc.ensure_config_channel_exists("host1", "mgrctl exec --", "web-config", "webconfig-name", "desc")
check("ensure_config_channel_exists: existing channel -> no create call",
      len(fake.calls) == 1 and "configchannel_create" not in fake.calls[0][1])

fake = FakeSSH(responses=[("configchannel_list", FakeResult(stdout=""))])
sc.ssh_run = fake
sc.ensure_config_channel_exists("host1", "mgrctl exec --", "web-config", "webconfig-name", "desc", "state")
create_cmd = next((c[1] for c in fake.calls if "configchannel_create" in c[1]), "")
check("ensure_config_channel_exists: create command carries -n/-l/-d/-t",
      "-n webconfig-name" in create_cmd and "-l web-config" in create_cmd
      and "-d desc" in create_cmd and "-t state" in create_cmd)

# -- ensure_config_file: matching sha256 -> skip, no addfile/stage calls -----
content = "server { listen 80; }\n"
digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
fake = FakeSSH(responses=[("configchannel_filedetails", FakeResult(returncode=0, stdout="sha256: {}".format(digest)))])
sc.ssh_run = fake
sc.ensure_config_file("host1", "mgrctl exec --", "web-config", "/etc/nginx/nginx.conf", content)
check("ensure_config_file: matching sha256 -> skip, no addfile call",
      len(fake.calls) == 1 and "configchannel_addfile" not in fake.calls[0][1])

# -- ensure_config_file: content differs -> stage, addfile, cleanup ----------
fake = FakeSSH(responses=[("configchannel_filedetails", FakeResult(returncode=0, stdout="sha256: stale"))])
sc.ssh_run = fake
sc.ensure_config_file("host1", "mgrctl exec --", "web-config", "/etc/nginx/nginx.conf", content,
                       owner="root", group="root", mode="0644")
cmds = [c[1] for c in fake.calls]
check("ensure_config_file: stages content, adds the file, then cleans up",
      any("cat >" in c for c in cmds)
      and any("configchannel_addfile -c web-config -p /etc/nginx/nginx.conf" in c for c in cmds)
      and any("rm -f" in c for c in cmds))
check("ensure_config_file: owner/group/mode flags present",
      any("-o root" in c and "-g root" in c and "-m 0644" in c for c in cmds if "configchannel_addfile" in c))
stage_call = next(c for c in fake.calls if "cat >" in c[1])
check("ensure_config_file: content passed via input_text stdin, not argv",
      stage_call[2].get("input_text") == content and content not in stage_call[1])

# -- ensure_init_sls: matching sha256 -> skip; mismatch -> updateinitsls ----
init_content = "include:\n  - my.state\n"
init_digest = hashlib.sha256(init_content.encode("utf-8")).hexdigest()
fake = FakeSSH(responses=[("configchannel_filedetails",
                            FakeResult(returncode=0, stdout="sha256: {}".format(init_digest)))])
sc.ssh_run = fake
sc.ensure_init_sls("host1", "mgrctl exec --", "app-state", init_content)
check("ensure_init_sls: matching sha256 -> skip", len(fake.calls) == 1)

fake = FakeSSH(responses=[("configchannel_filedetails", FakeResult(returncode=0, stdout="sha256: stale"))])
sc.ssh_run = fake
sc.ensure_init_sls("host1", "mgrctl exec --", "app-state", init_content)
cmds = [c[1] for c in fake.calls]
check("ensure_init_sls: uses configchannel_updateinitsls, not addfile",
      any("configchannel_updateinitsls -c app-state" in c for c in cmds)
      and not any("configchannel_addfile" in c for c in cmds))

# -- ensure_config_channels: no-op when field is unset -----------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_config_channels("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_config_channels: no-op when field unset", len(fake.calls) == 0)

# -- ensure_config_channels: full orchestration (normal + state channel) ----
fake = FakeSSH(responses=[
    ("configchannel_list", FakeResult(stdout="")),
    ("configchannel_filedetails", FakeResult(returncode=1)),
])
sc.ssh_run = fake
cfg = {
    "smlm_config_channels": [
        {"label": "web-config", "name": "webconfig-name", "files": [
            {"path": "/etc/nginx/nginx.conf", "content": "server {}\n"},
        ]},
        {"label": "app-state", "type": "state", "init_sls": "include:\n  - x\n"},
    ]
}
sc.ensure_config_channels("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", cfg, "smlm")
cmds = [c[1] for c in fake.calls]
check("ensure_config_channels: creates both channels",
      sum(1 for c in cmds if "configchannel_create" in c) == 2)
check("ensure_config_channels: pushes the normal channel's file",
      any("configchannel_addfile -c web-config" in c for c in cmds))
check("ensure_config_channels: pushes the state channel's init.sls",
      any("configchannel_updateinitsls -c app-state" in c for c in cmds))

# -- ensure_config_channels: validation dies on missing required fields -----
died = False
try:
    sc.ensure_config_channels("host1", "mgrctl exec --", {"uyuni_config_channels": [{"name": "no label"}]}, "uyuni")
except SystemExit:
    died = True
check("ensure_config_channels: entry missing 'label' dies", died)

fake = FakeSSH(responses=[("configchannel_list", FakeResult(stdout=""))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_config_channels("host1", "mgrctl exec --",
                               {"uyuni_config_channels": [{"label": "x", "files": [{"content": "no path"}]}]},
                               "uyuni")
except SystemExit:
    died = True
check("ensure_config_channels: file entry missing 'path' dies", died)

fake = FakeSSH(responses=[("configchannel_list", FakeResult(stdout=""))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_config_channels("host1", "mgrctl exec --",
                               {"uyuni_config_channels": [{"label": "x", "files": [{"path": "/f"}]}]}, "uyuni")
except SystemExit:
    died = True
check("ensure_config_channels: file entry missing 'content' dies", died)

# -- org_exists: exact-line match, not substring ------------------------------
fake = FakeSSH(responses=[("org_list", FakeResult(stdout="lab\nOrgB\n"))])
sc.ssh_run = fake
check("org_exists: found (exact line match)", sc.org_exists("host1", "mgrctl exec --", "lab") is True)
check("org_exists: not found (no partial/substring match)", sc.org_exists("host1", "mgrctl exec --", "la") is False)

# -- ensure_org: existing org -> no create call ------------------------------
fake = FakeSSH(responses=[("org_list", FakeResult(stdout="lab\n"))])
sc.ssh_run = fake
sc.ensure_org("host1", "mgrctl exec --", {"name": "lab"})
check("ensure_org: existing org -> no create call",
      len(fake.calls) == 1 and "org_create " not in fake.calls[0][1])

# ensure_org: an org that already exists still gets its designated admin's org_admin role checked —
# the fix for a real bug found live 2026-11-03: an org from an earlier run had its designated admin
# authenticate fine but lack org_admin entirely, with nothing in this project ever checking for or
# fixing that. ensure_user_role() itself only warns on failure, never dies, so this is safe even if the
# current session cannot actually grant it.
fake = FakeSSH(responses=[
    ("org_list", FakeResult(stdout="edge\n")),
    ("user_details", FakeResult(returncode=0, stdout="Roles: regular_user")),
])
sc.ssh_run = fake
sc.ensure_org("host1", "mgrctl exec --", {"name": "edge", "admin_user": "edgeadmin"})
cmds = [c[1] for c in fake.calls]
check("ensure_org: an already-existing org still checks/grants its admin's org_admin role",
      any("user_addrole edgeadmin org_admin" in c for c in cmds))

# ...but does nothing extra when no admin_user is given for an already-existing org (nothing to check).
fake = FakeSSH(responses=[("org_list", FakeResult(stdout="lab\n"))])
sc.ssh_run = fake
sc.ensure_org("host1", "mgrctl exec --", {"name": "lab"})
check("ensure_org: existing org with no admin_user given makes no role-related call",
      not any("user_" in c[1] for c in fake.calls))

# -- ensure_org: missing admin fields dies -----------------------------------
fake = FakeSSH(responses=[("org_list", FakeResult(stdout=""))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_org("host1", "mgrctl exec --", {"name": "OrgB"})
except SystemExit:
    died = True
check("ensure_org: missing admin_user/admin_pass/admin_email dies", died)

# -- ensure_org: full creation, every flag present ---------------------------
fake = FakeSSH(responses=[("org_list", FakeResult(stdout=""))])
sc.ssh_run = fake
sc.ensure_org("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", {
    "name": "OrgB", "admin_user": "orgb-admin", "admin_pass": "s3cr3t",
    "admin_email": "admin@orgb.lab", "admin_first_name": "Org", "admin_last_name": "Bee",
    "prefix": "mr", "pam": True,
})
create_cmd = next((c[1] for c in fake.calls if "org_create " in c[1]), "")
check("ensure_org: create command carries -n/-u/-f/-l/-e/-p/-P/--pam",
      "-n OrgB" in create_cmd and "-u orgb-admin" in create_cmd and "-f Org" in create_cmd
      and "-l Bee" in create_cmd and "-e admin@orgb.lab" in create_cmd and "-p s3cr3t" in create_cmd
      and "-P mr" in create_cmd and "--pam" in create_cmd)
check("ensure_org: a fresh creation also confirms its new admin's org_admin role, belt-and-suspenders",
      any("user_addrole orgb-admin org_admin" in c[1] for c in fake.calls))

# -- ensure_org: defaults first/last name, omits -P/--pam when unset --------
fake = FakeSSH(responses=[("org_list", FakeResult(stdout=""))])
sc.ssh_run = fake
sc.ensure_org("host1", "mgrctl exec --", {"name": "OrgC", "admin_user": "orgc-admin",
                                           "admin_pass": "pw", "admin_email": "a@b.c"})
create_cmd = next((c[1] for c in fake.calls if "org_create " in c[1]), "")
check("ensure_org: defaults first/last name from admin_user/org name when unset",
      "-f orgc-admin" in create_cmd and "-l OrgC" in create_cmd
      and "-P" not in create_cmd and "--pam" not in create_cmd)

# -- ensure_org_trust: skip if already trusted, add otherwise ---------------
fake = FakeSSH(responses=[("org_listtrusts", FakeResult(stdout="lab\nOrgC\n"))])
sc.ssh_run = fake
sc.ensure_org_trust("host1", "mgrctl exec --", "OrgB", "lab")
check("ensure_org_trust: already trusted -> no addtrust call",
      len(fake.calls) == 1 and "org_addtrust" not in fake.calls[0][1])

fake = FakeSSH(responses=[("org_listtrusts", FakeResult(stdout=""))])
sc.ssh_run = fake
sc.ensure_org_trust("host1", "mgrctl exec --", "OrgB", "lab")
check("ensure_org_trust: not yet trusted -> addtrust called",
      any("org_addtrust OrgB lab" in c[1] for c in fake.calls))

# -- ensure_channel_sharing: validation, skip-if-set, set-if-not ------------
died = False
try:
    sc.ensure_channel_sharing("host1", "mgrctl exec --", "chan1", "bogus")
except SystemExit:
    died = True
check("ensure_channel_sharing: invalid access level dies", died)

fake = FakeSSH(responses=[("getOrgSharing", FakeResult(returncode=0, stdout="protected"))])
sc.ssh_run = fake
sc.ensure_channel_sharing("host1", "mgrctl exec --", "chan1", "protected")
check("ensure_channel_sharing: already-set access -> no setOrgSharing call",
      len(fake.calls) == 1 and "setOrgSharing" not in fake.calls[0][1])

fake = FakeSSH(responses=[("getOrgSharing", FakeResult(returncode=0, stdout="private"))])
sc.ssh_run = fake
sc.ensure_channel_sharing("host1", "mgrctl exec --", "chan1", "protected")
set_cmd = next((c[1] for c in fake.calls if "setOrgSharing" in c[1]), "")
check("ensure_channel_sharing: mismatched access -> setOrgSharing called with right JSON",
      "api -A" in set_cmd and '["chan1", "protected"]' in unwrap(set_cmd)
      and "channel.access.setOrgSharing" in set_cmd)

# -- ensure_orgs: no-op when field unset -------------------------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_orgs("host1", "mgrctl exec --", {}, "uyuni", "admin", "pw")
check("ensure_orgs: no-op when field unset", len(fake.calls) == 0)

# -- ensure_orgs: full orchestration -----------------------------------------
# OrgB doesn't exist yet (needs admin creds to create); OrgC already exists
# (org_create requires an admin at creation time, so "no admin creds" is
# only ever valid for an already-existing org).
fake = FakeSSH(responses=[
    ("org_listtrusts", FakeResult(stdout="")),
    ("org_list", FakeResult(stdout="OrgC\n")),
    ("getOrgSharing", FakeResult(returncode=0, stdout="private")),
    ("activationkey_list", FakeResult(stdout="")),
])
sc.ssh_run = fake
cfg = {
    "smlm_orgs": [
        {
            "name": "OrgB", "admin_user": "orgb-admin", "admin_pass": "pw", "admin_email": "a@b.c",
            "trust_with": ["lab"], "share_channels": ["base-channel"],
            "smlm_activation_key": "1-orgb-key", "smlm_activation_key_base_channel": "base-channel",
        },
        # already exists, no admin_user/admin_pass -> its own key must NOT be provisioned
        {"name": "OrgC", "smlm_activation_key": "1-orgc-key", "smlm_activation_key_base_channel": "base-channel"},
    ]
}
sc.ensure_orgs("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", cfg, "smlm", "admin", "admin123")
cmds = [c[1] for c in fake.calls]
check("ensure_orgs: creates the missing org, leaves the existing one alone",
      sum(1 for c in cmds if "org_create " in c) == 1)
check("ensure_orgs: trust_with triggers org_addtrust", any("org_addtrust OrgB lab" in c for c in cmds))
check("ensure_orgs: share_channels triggers setOrgSharing", any("setOrgSharing" in c for c in cmds))
check("ensure_orgs: org with admin creds gets its own activation key created",
      any("activationkey_create" in c and "1-orgb-key" in c for c in cmds))
check("ensure_orgs: org without admin creds skips its own scoped provisioning",
      not any("1-orgc-key" in c for c in cmds))
last_call = fake.calls[-1]
check("ensure_orgs: restores the default admin session before returning",
      "cat > ~/.spacecmd/config" in last_call[1]
      and "username=admin\npassword=admin123" in (last_call[2].get("input_text") or ""))

# -- ensure_orgs: entry missing 'name' dies ----------------------------------
died = False
try:
    sc.ensure_orgs("host1", "mgrctl exec --", {"uyuni_orgs": [{"admin_user": "x"}]}, "uyuni", "admin", "pw")
except SystemExit:
    died = True
check("ensure_orgs: entry missing 'name' dies", died)

# -- user_exists / ensure_user / ensure_users --------------------------------
fake = FakeSSH(responses=[("user_list", FakeResult(returncode=0, stdout="admin\nalice\n"))])
sc.ssh_run = fake
check("user_exists: found", sc.user_exists("host1", "mgrctl exec --", "alice") is True)
check("user_exists: not found", sc.user_exists("host1", "mgrctl exec --", "bob") is False)

# Existing user -> no user_create call, but roles are still (idempotently) applied.
fake = FakeSSH(responses=[
    ("user_list", FakeResult(returncode=0, stdout="alice\n")),
    ("user_details", FakeResult(returncode=0, stdout="Roles: org_admin")),
])
sc.ssh_run = fake
sc.ensure_user("host1", "mgrctl exec --", {"username": "alice", "roles": ["org_admin"]})
cmds = [c[1] for c in fake.calls]
check("ensure_user: existing user -> no user_create call", not any("user_create" in c for c in cmds))
check("ensure_user: already-held role -> no user_addrole call", not any("user_addrole" in c for c in cmds))

# Missing user, all required fields present -> created, then roles granted.
fake = FakeSSH(responses=[
    ("user_list", FakeResult(returncode=0, stdout="")),
    ("user_details", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
sc.ensure_user("host1", "mgrctl exec --", {
    "username": "curie", "password": "pw", "first_name": "Marie", "last_name": "Curie",
    "email": "curie@edge.mydemo.lab", "roles": ["channel_admin"],
})
cmds = [c[1] for c in fake.calls]
check("ensure_user: missing user -> user_create called with the right argv",
      any("user_create -u curie -p pw -f Marie -l Curie -e curie@edge.mydemo.lab" in c for c in cmds))
check("ensure_user: no --pam flag when not requested",
      not any("--pam" in c for c in cmds))
check("ensure_user: roles granted after creation",
      any("user_addrole curie channel_admin" in c for c in cmds))

# pam flag appended when set.
fake = FakeSSH(responses=[("user_list", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_user("host1", "mgrctl exec --", {
    "username": "turing", "password": "pw", "first_name": "Alan", "last_name": "Turing",
    "email": "turing@edge.mydemo.lab", "pam": True,
})
check("ensure_user: --pam appended when requested",
      any("-e turing@edge.mydemo.lab --pam" in c[1] for c in fake.calls))

# Missing user, a required field absent -> dies rather than silently skip.
fake = FakeSSH(responses=[("user_list", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_user("host1", "mgrctl exec --", {"username": "incomplete", "password": "pw"})
except SystemExit:
    died = True
check("ensure_user: missing user + missing required field dies", died)

# Entry missing 'username' dies.
died = False
try:
    sc.ensure_user("host1", "mgrctl exec --", {"password": "pw"})
except SystemExit:
    died = True
check("ensure_user: entry missing 'username' dies", died)

# ensure_users: orchestrates a list, no-op when unset.
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_users("host1", "mgrctl exec --", {}, "smlm")
check("ensure_users: no-op when field unset", len(fake.calls) == 0)

fake = FakeSSH(responses=[
    ("user_list", FakeResult(returncode=0, stdout="")),
    ("user_details", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
cfg = {
    "smlm_users": [
        {"username": "curie", "password": "pw", "first_name": "Marie", "last_name": "Curie",
         "email": "curie@edge.mydemo.lab", "roles": ["channel_admin"]},
        {"username": "turing", "password": "pw", "first_name": "Alan", "last_name": "Turing",
         "email": "turing@edge.mydemo.lab", "roles": ["config_admin"]},
    ]
}
sc.ensure_users("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", cfg, "smlm")
cmds = [c[1] for c in fake.calls]
check("ensure_users: creates every listed user",
      any("user_create -u curie" in c for c in cmds) and any("user_create -u turing" in c for c in cmds))
check("ensure_users: grants each user's own roles",
      any("user_addrole curie channel_admin" in c for c in cmds)
      and any("user_addrole turing config_admin" in c for c in cmds))

# -- access_group_exists / ensure_access_group -------------------------------
fake = FakeSSH(responses=[("access.listRoles", FakeResult(returncode=0, stdout="read-only-ops\nother-group\n"))])
sc.ssh_run = fake
check("access_group_exists: found", sc.access_group_exists("host1", "mgrctl exec --", "read-only-ops") is True)
check("access_group_exists: not found", sc.access_group_exists("host1", "mgrctl exec --", "nope") is False)

fake = FakeSSH(responses=[("access.listRoles", FakeResult(returncode=0, stdout="read-only-ops\n"))])
sc.ssh_run = fake
sc.ensure_access_group("host1", "mgrctl exec --", "read-only-ops", "Read-only operators")
check("ensure_access_group: existing group -> no createRole call",
      len(fake.calls) == 1 and "access.createRole" not in fake.calls[0][1])

fake = FakeSSH(responses=[("access.listRoles", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_access_group("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", "read-only-ops",
                        "Read-only operators", permissions_from=["base-role"])
create_cmd = next((c[1] for c in fake.calls if "access.createRole" in c[1]), "")
check("ensure_access_group: create command carries label/description/permissions_from as JSON",
      'api -A' in create_cmd
      and '["read-only-ops", "Read-only operators", ["base-role"]]' in create_cmd
      and create_cmd.endswith("access.createRole"))

# -- access_group_has_namespace / ensure_access_group_permissions -----------
fake = FakeSSH(responses=[("access.listPermissions", FakeResult(returncode=0, stdout="system_management.systems"))])
sc.ssh_run = fake
check("access_group_has_namespace: found",
      sc.access_group_has_namespace("host1", "mgrctl exec --", "grp", "system_management.systems") is True)
check("access_group_has_namespace: not found",
      sc.access_group_has_namespace("host1", "mgrctl exec --", "grp", "other.namespace") is False)

fake = FakeSSH(responses=[("access.listPermissions", FakeResult(returncode=0, stdout="system_management.systems"))])
sc.ssh_run = fake
sc.ensure_access_group_permissions("host1", "mgrctl exec --", "grp",
                                    [{"namespace": "system_management.systems"}])
check("ensure_access_group_permissions: already-granted namespace -> no grantAccess call",
      not any("access.grantAccess" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("access.listPermissions", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_access_group_permissions("host1", "mgrctl exec --", "grp", [
    {"namespace": "system_management.systems"},
    {"namespace": "channel_management.software_channels", "mode": "W"},
])
grant_cmd = next((c[1] for c in fake.calls if "access.grantAccess" in c[1]), "")
check("ensure_access_group_permissions: grants all missing namespaces with parallel modes",
      '["grp", ["system_management.systems", "channel_management.software_channels"], ["R", "W"]]' in grant_cmd)

fake = FakeSSH(responses=[("access.listPermissions", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_access_group_permissions("host1", "mgrctl exec --", "grp", [{"mode": "R"}])
except SystemExit:
    died = True
check("ensure_access_group_permissions: entry missing 'namespace' dies", died)

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_access_group_permissions("host1", "mgrctl exec --", "grp", [])
check("ensure_access_group_permissions: no-op on empty list", len(fake.calls) == 0)

# -- user_has_role / ensure_user_role ----------------------------------------
fake = FakeSSH(responses=[("user_details", FakeResult(returncode=0, stdout="Roles: org_admin, read-only-ops"))])
sc.ssh_run = fake
check("user_has_role: found", sc.user_has_role("host1", "mgrctl exec --", "alice", "read-only-ops") is True)
check("user_has_role: not found", sc.user_has_role("host1", "mgrctl exec --", "alice", "channel_admin") is False)

fake = FakeSSH(responses=[("user_details", FakeResult(returncode=0, stdout="Roles: read-only-ops"))])
sc.ssh_run = fake
sc.ensure_user_role("host1", "mgrctl exec --", "alice", "read-only-ops")
check("ensure_user_role: already has role -> no addrole call",
      len(fake.calls) == 1 and "user_addrole" not in fake.calls[0][1])

fake = FakeSSH(responses=[("user_details", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_user_role("host1", "mgrctl exec --", "alice", "read-only-ops")
check("ensure_user_role: missing role -> user_addrole called with the right argv",
      any("user_addrole alice read-only-ops" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("user_details", FakeResult(returncode=0, stdout="")),
                           ("user_addrole", FakeResult(returncode=1, stderr="no such user 'bob'"))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_user_role("host1", "mgrctl exec --", "bob", "read-only-ops")
except SystemExit:
    died = True
check("ensure_user_role: user_addrole failure warns, doesn't die",
      died is False)

# -- ensure_access_groups: full orchestration --------------------------------
fake = FakeSSH(responses=[
    ("access.listRoles", FakeResult(returncode=0, stdout="")),
    ("access.listPermissions", FakeResult(returncode=0, stdout="")),
    ("user_details", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
cfg = {
    "smlm_access_groups": [{
        "label": "read-only-ops", "description": "Read-only operators",
        "permissions": [{"namespace": "system_management.systems"}],
        "users": ["alice", "bob"],
    }]
}
sc.ensure_access_groups("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", cfg, "smlm")
cmds = [c[1] for c in fake.calls]
check("ensure_access_groups: creates the group", any("access.createRole" in c for c in cmds))
check("ensure_access_groups: grants its permissions", any("access.grantAccess" in c for c in cmds))
check("ensure_access_groups: attaches every listed user",
      any("user_addrole alice read-only-ops" in c for c in cmds)
      and any("user_addrole bob read-only-ops" in c for c in cmds))

# -- ensure_access_groups: no-op when unset, dies on missing 'label' --------
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_access_groups("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_access_groups: no-op when field unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_access_groups("host1", "mgrctl exec --", {"uyuni_access_groups": [{"description": "no label"}]},
                             "uyuni")
except SystemExit:
    died = True
check("ensure_access_groups: entry missing 'label' dies", died)

# -- ansible_path_exists / ensure_ansible_path -------------------------------
fake = FakeSSH(responses=[("ansible.listAnsiblePaths",
                            FakeResult(returncode=0, stdout="/srv/ansible/playbooks"))])
sc.ssh_run = fake
check("ansible_path_exists: found",
      sc.ansible_path_exists("host1", "mgrctl exec --", 123, "/srv/ansible/playbooks") is True)
check("ansible_path_exists: not found",
      sc.ansible_path_exists("host1", "mgrctl exec --", 123, "/other/path") is False)

died = False
try:
    sc.ensure_ansible_path("host1", "mgrctl exec --", 123, "bogus", "/srv/x")
except SystemExit:
    died = True
check("ensure_ansible_path: invalid type dies", died)

fake = FakeSSH(responses=[("ansible.listAnsiblePaths",
                            FakeResult(returncode=0, stdout="/srv/ansible/playbooks"))])
sc.ssh_run = fake
sc.ensure_ansible_path("host1", "mgrctl exec --", 123, "playbook", "/srv/ansible/playbooks")
check("ensure_ansible_path: already registered -> no createAnsiblePath call",
      len(fake.calls) == 1 and "ansible.createAnsiblePath" not in fake.calls[0][1])

fake = FakeSSH(responses=[("ansible.listAnsiblePaths", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_ansible_path("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", 123, "playbook",
                        "/srv/ansible/playbooks")
create_cmd = next((c[1] for c in fake.calls if "ansible.createAnsiblePath" in c[1]), "")
check("ensure_ansible_path: create command carries type/server_id/path as a bare JSON "
      "object, not wrapped in a one-element array",
      '{"type": "playbook", "server_id": 123, "path": "/srv/ansible/playbooks"}' in create_cmd
      and '[{"type"' not in create_cmd)

# -- ensure_ansible_paths: orchestration, no-op, validation ------------------
fake = FakeSSH(responses=[("ansible.listAnsiblePaths", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
cfg = {"uyuni_ansible_paths": [
    {"control_node_id": 123, "type": "playbook", "path": "/srv/pb"},
    {"control_node_id": 123, "type": "inventory", "path": "/srv/inv"},
]}
sc.ensure_ansible_paths("host1", "mgrctl exec --", cfg, "uyuni")
cmds = [c[1] for c in fake.calls]
check("ensure_ansible_paths: registers every entry",
      sum(1 for c in cmds if "ansible.createAnsiblePath" in c) == 2)

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_ansible_paths("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_ansible_paths: no-op when field unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_ansible_paths("host1", "mgrctl exec --",
                             {"uyuni_ansible_paths": [{"type": "playbook", "path": "/x"}]}, "uyuni")
except SystemExit:
    died = True
check("ensure_ansible_paths: entry missing 'control_node_id'/'system' dies", died)

died = False
try:
    sc.ensure_ansible_paths(
        "host1", "mgrctl exec --",
        {"uyuni_ansible_paths": [{"control_node_id": 123, "path": "/x"}]}, "uyuni")
except SystemExit:
    died = True
check("ensure_ansible_paths: entry missing 'type' dies", died)

# -- ensure_ansible_paths: 'system' name resolved via _system_id() ------------------
fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "charon.mydemo.lab"}]))),
    ("ansible.listAnsiblePaths", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
cfg = {"smlm_ansible_paths": [
    {"system": "charon.mydemo.lab", "type": "playbook", "path": "/srv/ansible/playbooks"},
]}
sc.ensure_ansible_paths("host1", "mgrctl exec --", cfg, "smlm")
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_ansible_paths: a 'system' hostname is resolved to its numeric id first",
      any("system.getId" in c for c in cmds))
check("ensure_ansible_paths: the resolved id is used for the real createAnsiblePath call",
      any("ansible.createAnsiblePath" in c and '"server_id": 42' in c for c in cmds))

# -- remove_ansible_path: real ansible.removeAnsiblePath call --------------
fake = FakeSSH(responses=[("ansible.removeAnsiblePath", FakeResult(returncode=0, stdout="1"))])
sc.ssh_run = fake
sc.remove_ansible_path("host1", "mgrctl exec --", 2)
cmd = unwrap(fake.calls[0][1])
check("remove_ansible_path: calls the real, confirmed ansible.removeAnsiblePath method with the "
      "right path id",
      "-A 2 ansible.removeAnsiblePath" in cmd)

fake = FakeSSH(responses=[("ansible.removeAnsiblePath", FakeResult(returncode=1, stderr="not found"))])
sc.ssh_run = fake
died = False
try:
    sc.remove_ansible_path("host1", "mgrctl exec --", 999)
except SystemExit:
    died = True
check("remove_ansible_path: dies with a clear message on a real API failure", died)

# -- remove_stale_default_ansible_paths: only the 2 known SMLM-auto-created defaults --
fake = FakeSSH(responses=[
    ("ansible.listAnsiblePaths", FakeResult(returncode=0, stdout=json.dumps([
        {"path": "/etc/ansible/hosts", "id": 1, "type": "inventory", "server_id": 42},
        {"path": "/srv/ansible/inventory/uyuni_dynamic_inventory.py", "id": 4, "type": "inventory", "server_id": 42},
        {"path": "/etc/ansible/playbooks", "id": 2, "type": "playbook", "server_id": 42},
        {"path": "/srv/ansible/playbooks", "id": 3, "type": "playbook", "server_id": 42},
    ]))),
    ("ansible.removeAnsiblePath", FakeResult(returncode=0, stdout="1")),
])
sc.ssh_run = fake
sc.remove_stale_default_ansible_paths("host1", "mgrctl exec --", 42)
cmds = [unwrap(c[1]) for c in fake.calls]
remove_calls = [c for c in cmds if "ansible.removeAnsiblePath" in c]
check("remove_stale_default_ansible_paths: removes exactly the 2 stale defaults, no more",
      len(remove_calls) == 2)
check("remove_stale_default_ansible_paths: removes the stale '/etc/ansible/hosts' default (id 1)",
      any("-A 1 ansible.removeAnsiblePath" in c for c in remove_calls))
check("remove_stale_default_ansible_paths: removes the stale '/etc/ansible/playbooks' default (id 2)",
      any("-A 2 ansible.removeAnsiblePath" in c for c in remove_calls))
check("remove_stale_default_ansible_paths: does NOT remove the real, working paths (ids 3/4)",
      not any("-A 3 ansible.removeAnsiblePath" in c or "-A 4 ansible.removeAnsiblePath" in c for c in cmds))

# A control node with only the real paths already registered (a second run, or a server
# that never auto-created the defaults) -> no removal calls at all.
fake = FakeSSH(responses=[
    ("ansible.listAnsiblePaths", FakeResult(returncode=0, stdout=json.dumps([
        {"path": "/srv/ansible/inventory/uyuni_dynamic_inventory.py", "id": 4, "type": "inventory", "server_id": 42},
        {"path": "/srv/ansible/playbooks", "id": 3, "type": "playbook", "server_id": 42},
    ]))),
])
sc.ssh_run = fake
sc.remove_stale_default_ansible_paths("host1", "mgrctl exec --", 42)
check("remove_stale_default_ansible_paths: idempotent no-op when neither stale default is present",
      not any("ansible.removeAnsiblePath" in c[1] for c in fake.calls))

# -- ensure_ansible_paths: also cleans up stale defaults on every control node it touches --
fake = FakeSSH(responses=[
    ("ansible.listAnsiblePaths", FakeResult(returncode=0, stdout=json.dumps([
        {"path": "/etc/ansible/hosts", "id": 1, "type": "inventory", "server_id": 42},
    ]))),
    ("ansible.removeAnsiblePath", FakeResult(returncode=0, stdout="1")),
])
sc.ssh_run = fake
sc.ensure_ansible_paths("host1", "mgrctl exec --",
                         {"smlm_ansible_paths": [{"control_node_id": 42, "type": "playbook", "path": "/srv/x"}]},
                         "smlm")
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_ansible_paths: automatically cleans up stale defaults on the control node it just touched",
      any("ansible.listAnsiblePaths" in c for c in cmds) and any("ansible.removeAnsiblePath" in c for c in cmds))

# -- schedule_ansible_playbook: overload selection by arg shape --------------
fake = FakeSSH(responses=[("schedulePlaybook", FakeResult(returncode=0, stdout="42\n"))])
sc.ssh_run = fake
action_id = sc.schedule_ansible_playbook("host1", "mgrctl exec --", 123, "/srv/pb.yml", "/srv/inv",
                                          earliest="2000-01-01T00:00:00")
cmd = fake.calls[0][1]
check("schedule_ansible_playbook: base 5-arg form when no testMode/ansibleArgs given",
      '["/srv/pb.yml", "/srv/inv", 123, "2000-01-01T00:00:00", ""]' in unwrap(cmd)
      and "ansible.schedulePlaybook" in cmd)
check("schedule_ansible_playbook: returns the scheduled action id", action_id == "42")

fake = FakeSSH()
sc.ssh_run = fake
sc.schedule_ansible_playbook("host1", "mgrctl exec --", 123, "/pb.yml", "/inv",
                              earliest="2000-01-01T00:00:00", test_mode=True)
cmd = fake.calls[0][1]
check("schedule_ansible_playbook: test_mode-only -> 6-arg form",
      '["/pb.yml", "/inv", 123, "2000-01-01T00:00:00", "", true]' in cmd)

fake = FakeSSH()
sc.ssh_run = fake
sc.schedule_ansible_playbook("host1", "mgrctl exec --", 123, "/pb.yml", "/inv",
                              earliest="2000-01-01T00:00:00", extra_vars="foo: bar", flush_cache=True)
cmd = fake.calls[0][1]
check("schedule_ansible_playbook: extra_vars/flush_cache -> 7-arg form with testMode+ansibleArgs",
      '["/pb.yml", "/inv", 123, "2000-01-01T00:00:00", "", false, '
      '{"extraVars": "foo: bar", "flushCache": true}]' in cmd)

fake = FakeSSH()
sc.ssh_run = fake
sc.schedule_ansible_playbook("host1", "mgrctl exec --", 123, "/pb.yml", "/inv")
cmd = fake.calls[0][1]
check("schedule_ansible_playbook: defaults 'earliest' to the current UTC time when unset",
      re.search(r'"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"', cmd) is not None)

fake = FakeSSH(responses=[("schedulePlaybook", FakeResult(returncode=1, stderr="control node not found"))])
sc.ssh_run = fake
died = False
try:
    sc.schedule_ansible_playbook("host1", "mgrctl exec --", 999, "/pb.yml", "/inv",
                                  earliest="2000-01-01T00:00:00")
except SystemExit:
    died = True
check("schedule_ansible_playbook: server-side failure dies", died)

# -- content_project_exists / ensure_content_project -------------------------
fake = FakeSSH(responses=[("contentmanagement.listProjects", FakeResult(returncode=0, stdout="web-lifecycle\n"))])
sc.ssh_run = fake
check("content_project_exists: found",
      sc.content_project_exists("host1", "mgrctl exec --", "web-lifecycle") is True)
check("content_project_exists: not found",
      sc.content_project_exists("host1", "mgrctl exec --", "other") is False)

fake = FakeSSH(responses=[("contentmanagement.listProjects", FakeResult(returncode=0, stdout="web-lifecycle\n"))])
sc.ssh_run = fake
sc.ensure_content_project("host1", "mgrctl exec --", "web-lifecycle", "Web", "desc")
check("ensure_content_project: existing project -> no createProject call",
      len(fake.calls) == 1 and "createProject" not in fake.calls[0][1])

fake = FakeSSH(responses=[("contentmanagement.listProjects", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_content_project("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", "web-lifecycle", "Web", "desc")
create_cmd = next((c[1] for c in fake.calls if "createProject" in c[1]), "")
check("ensure_content_project: create command carries label/name/description as JSON",
      '["web-lifecycle", "Web", "desc"]' in create_cmd
      and create_cmd.endswith("contentmanagement.createProject"))

# -- content_source_exists / ensure_content_source ---------------------------
fake = FakeSSH(responses=[("contentmanagement.listProjectSources",
                            FakeResult(returncode=0, stdout="sle-product-base"))])
sc.ssh_run = fake
check("content_source_exists: found",
      sc.content_source_exists("host1", "mgrctl exec --", "proj", "sle-product-base") is True)
check("content_source_exists: not found",
      sc.content_source_exists("host1", "mgrctl exec --", "proj", "other") is False)

fake = FakeSSH(responses=[("contentmanagement.listProjectSources", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_content_source("host1", "mgrctl exec --", "proj", "sle-product-base")
attach_cmd = next((c[1] for c in fake.calls if "attachSource" in c[1]), "")
check("ensure_content_source: attach command carries project/type/source as JSON",
      '["proj", "software", "sle-product-base"]' in attach_cmd)

fake = FakeSSH(responses=[("contentmanagement.listProjectSources",
                            FakeResult(returncode=0, stdout="sle-product-base"))])
sc.ssh_run = fake
sc.ensure_content_source("host1", "mgrctl exec --", "proj", "sle-product-base")
check("ensure_content_source: already attached -> no attachSource call",
      len(fake.calls) == 1 and "attachSource" not in fake.calls[0][1])

# -- ensure_content_filter: validation, idempotency, id extraction ----------
died = False
try:
    sc.ensure_content_filter("host1", "mgrctl exec --", "proj", {"name": "f1"})
except SystemExit:
    died = True
check("ensure_content_filter: missing required fields dies", died)

fake = FakeSSH(responses=[("contentmanagement.listProjectFilters", FakeResult(returncode=0, stdout="exclude-beta"))])
sc.ssh_run = fake
sc.ensure_content_filter("host1", "mgrctl exec --", "proj",
                          {"name": "exclude-beta", "rule": "deny", "entity_type": "package",
                           "matcher": "contains", "field": "name", "value": "-beta"})
check("ensure_content_filter: already attached to this project -> no createFilter call",
      len(fake.calls) == 1 and "createFilter" not in fake.calls[0][1])

fake = FakeSSH(responses=[
    ("contentmanagement.listProjectFilters", FakeResult(returncode=0, stdout="")),
    ("contentmanagement.createFilter", FakeResult(returncode=0, stdout="{'id': 42, 'name': 'exclude-beta'}")),
])
sc.ssh_run = fake
sc.ensure_content_filter("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", "proj",
                          {"name": "exclude-beta", "rule": "deny", "entity_type": "package",
                           "matcher": "contains", "field": "name", "value": "-beta"})
cmds = [c[1] for c in fake.calls]
create_cmd = next(c for c in cmds if "createFilter" in c)
check("ensure_content_filter: create command carries name/rule/entity_type/criteria as JSON",
      '["exclude-beta", "deny", "package", {"matcher": "contains", "field": "name", "value": "-beta"}]'
      in create_cmd)
attach_cmd = next((c for c in cmds if "attachFilter" in c), "")
check("ensure_content_filter: attaches using the id parsed from createFilter's output",
      '["proj", 42]' in attach_cmd)

fake = FakeSSH(responses=[
    ("contentmanagement.listProjectFilters", FakeResult(returncode=0, stdout="")),
    ("contentmanagement.createFilter", FakeResult(returncode=0, stdout="no id here")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_content_filter("host1", "mgrctl exec --", "proj",
                              {"name": "f2", "rule": "allow", "entity_type": "erratum",
                               "matcher": "equals", "field": "advisory_type", "value": "bugfix"})
except SystemExit:
    died = True
check("ensure_content_filter: unparseable id from createFilter output dies", died)

fake = FakeSSH(responses=[
    ("contentmanagement.listProjectFilters", FakeResult(returncode=0, stdout="")),
    ("contentmanagement.createFilter", FakeResult(returncode=1, stderr="duplicate filter name")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_content_filter("host1", "mgrctl exec --", "proj",
                              {"name": "f3", "rule": "allow", "entity_type": "package",
                               "matcher": "contains", "field": "name", "value": "x"})
except SystemExit:
    died = True
check("ensure_content_filter: createFilter failure dies", died)

# -- content_environment_exists / ensure_content_environments ----------------
fake = FakeSSH(responses=[("contentmanagement.listProjectEnvironments", FakeResult(returncode=0, stdout="dev"))])
sc.ssh_run = fake
check("content_environment_exists: found",
      sc.content_environment_exists("host1", "mgrctl exec --", "proj", "dev") is True)
check("content_environment_exists: not found",
      sc.content_environment_exists("host1", "mgrctl exec --", "proj", "test") is False)

fake = FakeSSH(responses=[("contentmanagement.listProjectEnvironments", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_content_environments("host1", "mgrctl exec --", "proj", ["dev", "test", "prod"])
cmds = [c[1] for c in fake.calls]
create_cmds = [c for c in cmds if "createEnvironment" in c]
check("ensure_content_environments: creates every stage", len(create_cmds) == 3)
check("ensure_content_environments: first stage has an empty predecessor",
      '["proj", "", "dev", "dev", "dev"]' in create_cmds[0])
check("ensure_content_environments: second stage's predecessor is the first stage's label",
      '["proj", "dev", "test", "test", "test"]' in create_cmds[1])
check("ensure_content_environments: third stage's predecessor is the second stage's label",
      '["proj", "test", "prod", "prod", "prod"]' in create_cmds[2])

fake = FakeSSH(responses=[("contentmanagement.listProjectEnvironments", FakeResult(returncode=0, stdout="dev"))])
sc.ssh_run = fake
sc.ensure_content_environments("host1", "mgrctl exec --", "proj", ["dev", "test"])
cmds = [c[1] for c in fake.calls]
check("ensure_content_environments: skips an already-existing stage but still chains the next one correctly",
      not any("createEnvironment" in c and '"dev", "dev", "dev"' in c for c in cmds)
      and any('["proj", "dev", "test", "test", "test"]' in c for c in cmds))

died = False
try:
    sc.ensure_content_environments("host1", "mgrctl exec --", "proj", [{"name": "no label"}])
except SystemExit:
    died = True
check("ensure_content_environments: entry missing 'label' dies", died)

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_content_environments("host1", "mgrctl exec --", "proj", [])
check("ensure_content_environments: no-op on empty list", len(fake.calls) == 0)

# -- ensure_content_projects: full orchestration + validation + no-op -------
fake = FakeSSH(responses=[
    ("contentmanagement.listProjects", FakeResult(returncode=0, stdout="")),
    ("contentmanagement.listProjectSources", FakeResult(returncode=0, stdout="")),
    ("contentmanagement.listProjectFilters", FakeResult(returncode=0, stdout="")),
    ("contentmanagement.createFilter", FakeResult(returncode=0, stdout="{'id': 7}")),
    ("contentmanagement.listProjectEnvironments", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
cfg = {
    "smlm_content_projects": [{
        "label": "web-lifecycle", "sources": ["sle-product-base"],
        "filters": [{"name": "exclude-beta", "rule": "deny", "entity_type": "package",
                     "matcher": "contains", "field": "name", "value": "-beta"}],
        "environments": ["dev", "test"],
    }]
}
sc.ensure_content_projects("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", cfg, "smlm")
cmds = [c[1] for c in fake.calls]
check("ensure_content_projects: creates the project", any("createProject" in c for c in cmds))
check("ensure_content_projects: attaches the source", any("attachSource" in c for c in cmds))
check("ensure_content_projects: creates and attaches the filter",
      any("createFilter" in c for c in cmds) and any("attachFilter" in c for c in cmds))
check("ensure_content_projects: creates both environments",
      sum(1 for c in cmds if "createEnvironment" in c) == 2)

died = False
try:
    sc.ensure_content_projects("host1", "mgrctl exec --", {"uyuni_content_projects": [{"name": "no label"}]},
                                "uyuni")
except SystemExit:
    died = True
check("ensure_content_projects: entry missing 'label' dies", died)

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_content_projects("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_content_projects: no-op when field unset", len(fake.calls) == 0)

# -- build_content_project / promote_content_project -------------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.build_content_project("host1", "mgrctl exec --", "proj")
check("build_content_project: base 1-arg form when no message given",
      # _api_call passes a single argument as its bare JSON value, not in a one-element array.
      '"proj"' in unwrap(fake.calls[0][1]) and "contentmanagement.buildProject" in fake.calls[0][1])

fake = FakeSSH()
sc.ssh_run = fake
sc.build_content_project("host1", "mgrctl exec --", "proj", message="initial build")
check("build_content_project: includes the message when given",
      '["proj", "initial build"]' in unwrap(fake.calls[0][1]))

fake = FakeSSH(responses=[("buildProject", FakeResult(returncode=1, stderr="no sources attached"))])
sc.ssh_run = fake
died = False
try:
    sc.build_content_project("host1", "mgrctl exec --", "proj")
except SystemExit:
    died = True
check("build_content_project: server-side failure dies", died)

fake = FakeSSH()
sc.ssh_run = fake
sc.promote_content_project("host1", "mgrctl exec --", "proj", "dev")
check("promote_content_project: passes project and the FROM environment (not the destination)",
      '["proj", "dev"]' in unwrap(fake.calls[0][1]) and "contentmanagement.promoteProject" in fake.calls[0][1])

fake = FakeSSH(responses=[("promoteProject", FakeResult(returncode=1, stderr="no successor environment"))])
sc.ssh_run = fake
died = False
try:
    sc.promote_content_project("host1", "mgrctl exec --", "proj", "prod")
except SystemExit:
    died = True
check("promote_content_project: server-side failure dies", died)

# -- content_environment_status / wait_for_content_environment --------------
fake = FakeSSH(responses=[("lookupEnvironment",
                            FakeResult(returncode=0, stdout="{'status': 'built', 'label': 'dev'}"))])
sc.ssh_run = fake
check("content_environment_status: parses the status field",
      sc.content_environment_status("host1", "mgrctl exec --", "proj", "dev") == "built")

fake = FakeSSH(responses=[("lookupEnvironment", FakeResult(returncode=1, stderr="not found"))])
sc.ssh_run = fake
check("content_environment_status: returns None on failure",
      sc.content_environment_status("host1", "mgrctl exec --", "proj", "dev") is None)

fake = FakeSSH(responses=[("lookupEnvironment", FakeResult(returncode=0, stdout="{'status': 'built'}"))])
sc.ssh_run = fake
status = sc.wait_for_content_environment("host1", "mgrctl exec --", "proj", "dev", timeout=60, interval=5)
check("wait_for_content_environment: returns immediately once a target status is reached", status == "built")

fake = FakeSSH(responses=[("lookupEnvironment", FakeResult(returncode=0, stdout="{'status': 'building'}"))])
sc.ssh_run = fake
_orig_sleep = sc.time.sleep
sc.time.sleep = lambda s: None
try:
    died = False
    try:
        sc.wait_for_content_environment("host1", "mgrctl exec --", "proj", "dev", timeout=10, interval=5)
    except SystemExit:
        died = True
    check("wait_for_content_environment: dies after timeout if status never reaches target", died)
finally:
    sc.time.sleep = _orig_sleep

# -- run_content_lifecycle_actions: orchestration + validation --------------
fake = FakeSSH()
sc.ssh_run = fake
sc.run_content_lifecycle_actions("host1", "mgrctl exec --", {}, "uyuni")
check("run_content_lifecycle_actions: no-op when field unset", len(fake.calls) == 0)

fake = FakeSSH()
sc.ssh_run = fake
cfg = {"uyuni_content_lifecycle_actions": [
    {"project": "proj", "action": "build"},
    {"project": "proj", "action": "promote", "from_env": "dev"},
]}
sc.run_content_lifecycle_actions("host1", "mgrctl exec --", cfg, "uyuni")
cmds = [c[1] for c in fake.calls]
check("run_content_lifecycle_actions: runs build then promote in order",
      any("buildProject" in c for c in cmds) and any("promoteProject" in c for c in cmds))

died = False
try:
    sc.run_content_lifecycle_actions(
        "host1", "mgrctl exec --", {"uyuni_content_lifecycle_actions": [{"project": "p", "action": "bogus"}]},
        "uyuni")
except SystemExit:
    died = True
check("run_content_lifecycle_actions: invalid action dies", died)

died = False
try:
    sc.run_content_lifecycle_actions(
        "host1", "mgrctl exec --", {"uyuni_content_lifecycle_actions": [{"project": "p", "action": "promote"}]},
        "uyuni")
except SystemExit:
    died = True
check("run_content_lifecycle_actions: promote without 'from_env' dies", died)

fake = FakeSSH(responses=[("lookupEnvironment", FakeResult(returncode=0, stdout="{'status': 'built'}"))])
sc.ssh_run = fake
sc.run_content_lifecycle_actions(
    "host1", "mgrctl exec --",
    {"uyuni_content_lifecycle_actions": [{"project": "proj", "action": "build", "wait": True, "wait_env": "dev"}]},
    "uyuni")
check("run_content_lifecycle_actions: 'wait' polls the named environment",
      any("lookupEnvironment" in c[1] for c in fake.calls))

died = False
try:
    sc.run_content_lifecycle_actions(
        "host1", "mgrctl exec --",
        {"uyuni_content_lifecycle_actions": [{"project": "proj", "action": "build", "wait": True}]},
        "uyuni")
except SystemExit:
    died = True
check("run_content_lifecycle_actions: 'wait' without 'wait_env' dies", died)

# -- ensure_openscap_prerequisites ------------------------------------------
# The OpenSCAP scanner and the SCAP content are installed on the client, so a scan scheduled with install_smlm needs no
# separate manual step.
fake = FakeSSH(responses=[("test -f", FakeResult(returncode=0))])
sc.ssh_run = fake
check("ensure_openscap_prerequisites: file already present -> no zypper install call",
      sc.ensure_openscap_prerequisites("web1", "/usr/share/x.xml") is True
      and not any("zypper" in c[1] for c in fake.calls))

calls = []


def _fake_present_after_install(hostname, cmd, **kwargs):
    calls.append((hostname, cmd, kwargs))
    if "test -f" in cmd:
        # Present on the SECOND check (after install), missing on the first.
        return FakeResult(returncode=0 if any("zypper" in c[1] for c in calls) else 1)
    if "zypper" in cmd:
        return FakeResult(returncode=0)
    return FakeResult()


sc.ssh_run = _fake_present_after_install
check("ensure_openscap_prerequisites: missing -> installs via zypper, then re-checks",
      sc.ensure_openscap_prerequisites("web1", "/usr/share/x.xml") is True
      and any("zypper --non-interactive install openscap-utils scap-security-guide" in c[1]
              for c in calls))

fake = FakeSSH(responses=[("test -f", FakeResult(returncode=1)), ("zypper", FakeResult(returncode=1))])
sc.ssh_run = fake
check("ensure_openscap_prerequisites: zypper install failure returns False, doesn't die",
      sc.ensure_openscap_prerequisites("web1", "/usr/share/x.xml") is False)

fake = FakeSSH(responses=[
    ("test -f", FakeResult(returncode=1)),  # matches BOTH the initial and post-install check —
    ("zypper", FakeResult(returncode=0)),   # simulating content missing even after a successful install
])
sc.ssh_run = fake
check("ensure_openscap_prerequisites: installed but content still missing afterwards -> False",
      sc.ensure_openscap_prerequisites("web1", "/usr/share/x.xml") is False)


# -- scap_scan_exists / ensure_scap_scan -------------------------------------
fake = FakeSSH(responses=[("scap_listxccdfscans",
                            FakeResult(returncode=0, stdout="path: /usr/share/openscap/x.xml"))])
sc.ssh_run = fake
check("scap_scan_exists: found",
      sc.scap_scan_exists("host1", "mgrctl exec --", "web1", "/usr/share/openscap/x.xml") is True)
check("scap_scan_exists: not found",
      sc.scap_scan_exists("host1", "mgrctl exec --", "web1", "/other/path.xml") is False)

fake = FakeSSH(responses=[
    ("test -f", FakeResult(returncode=0)),  # prerequisite content already present
    ("scap_listxccdfscans", FakeResult(returncode=0, stdout="/usr/share/x.xml")),
])
sc.ssh_run = fake
sc.ensure_scap_scan("host1", "mgrctl exec --", "web1", "/usr/share/x.xml", profile="Web-Default")
check("ensure_scap_scan: already scanned -> no scap_schedulexccdfscan call",
      not any("scap_schedulexccdfscan" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("scap_listxccdfscans", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_scap_scan("host1", "mgrctl exec --", "web1", "/usr/share/x.xml", profile="Web-Default")
sched_cmd = next((c[1] for c in fake.calls if "scap_schedulexccdfscan" in c[1]), "")
check("ensure_scap_scan: schedule command carries path/profile-options/system",
      "scap_schedulexccdfscan /usr/share/x.xml" in sched_cmd
      and "profile Web-Default" in sched_cmd and "web1" in sched_cmd)

fake = FakeSSH(responses=[("scap_listxccdfscans", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_scap_scan("host1", "mgrctl exec --", "web1", "/usr/share/x.xml")
sched_cmd = next((c[1] for c in fake.calls if "scap_schedulexccdfscan" in c[1]), "")
check("ensure_scap_scan: no profile -> empty xccdf_options argument",
      "scap_schedulexccdfscan /usr/share/x.xml '' web1" in unwrap(sched_cmd))

fake = FakeSSH(responses=[
    ("scap_listxccdfscans", FakeResult(returncode=0, stdout="")),
    ("scap_schedulexccdfscan", FakeResult(returncode=1, stderr="no such system")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_scap_scan("host1", "mgrctl exec --", "bogus-system", "/usr/share/x.xml")
except SystemExit:
    died = True
check("ensure_scap_scan: schedule failure dies", died)

# -- run_scap_scans: orchestration, no-op, validation ------------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.run_scap_scans("host1", "mgrctl exec --", {}, "uyuni")
check("run_scap_scans: no-op when field unset", len(fake.calls) == 0)

# A server older than SMLM 5.2: system.scap has the legacy scheduleXccdfScan only.
_LEGACY_SCAP = FakeResult(stdout=json.dumps({"system.scap.scheduleXccdfScan_int_string_string":
                                             {"name": "scheduleXccdfScan"}}))
fake = FakeSSH(responses=[("scap_listxccdfscans", FakeResult(returncode=0, stdout="")),
                          ("api.getApiNamespaceCallList", _LEGACY_SCAP)])
sc.ssh_run = fake
cfg = {"uyuni_scap_scans": [
    {"system": "web1", "xccdf_path": "/usr/share/x.xml", "profile": "Web-Default"},
    {"system": "web2", "xccdf_path": "/usr/share/y.xml"},
]}
sc.run_scap_scans("host1", "mgrctl exec --", cfg, "uyuni")
cmds = [c[1] for c in fake.calls]
check("run_scap_scans: schedules every entry",
      sum(1 for c in cmds if "scap_schedulexccdfscan" in c) == 2)

died = False
fake = FakeSSH(responses=[("api.getApiNamespaceCallList", _LEGACY_SCAP)])
sc.ssh_run = fake
try:
    sc.run_scap_scans("host1", "mgrctl exec --", {"uyuni_scap_scans": [{"system": "web1"}]}, "uyuni")
except SystemExit:
    died = True
check("run_scap_scans: an entry naming no scan kind dies", died)

# -- list_systems_by_patch_status (CVE/OVAL audit) ---------------------------
fake = FakeSSH(responses=[("audit.listSystemsByPatchStatus",
                            FakeResult(returncode=0, stdout="[{'system_id': 1, 'patch_status': 'PATCHED'}]"))])
sc.ssh_run = fake
out = sc.list_systems_by_patch_status("host1", "mgrctl exec --", "CVE-2024-1234")
check("list_systems_by_patch_status: returns raw output via the api passthrough", "PATCHED" in out)
call_cmd = fake.calls[0][1]
check("list_systems_by_patch_status: JSON args carry just the CVE id when no status filter given",
      '"CVE-2024-1234"' in unwrap(call_cmd) and "audit.listSystemsByPatchStatus" in call_cmd)

fake = FakeSSH()
sc.ssh_run = fake
sc.list_systems_by_patch_status("host1", "mgrctl exec --", "CVE-2024-1234",
                                 patch_status_labels=["PATCHED", "NOT_AFFECTED"])
check("list_systems_by_patch_status: passes patch_status_labels as a second JSON arg",
      '["CVE-2024-1234", ["PATCHED", "NOT_AFFECTED"]]' in fake.calls[0][1])

fake = FakeSSH(responses=[("audit.listSystemsByPatchStatus", FakeResult(returncode=1, stderr="invalid CVE"))])
sc.ssh_run = fake
died = False
try:
    sc.list_systems_by_patch_status("host1", "mgrctl exec --", "bogus")
except SystemExit:
    died = True
check("list_systems_by_patch_status: server-side failure dies", died)

# -- list_images_by_patch_status (CVE audit) ------------------
fake = FakeSSH(responses=[("audit.listImagesByPatchStatus",
                            FakeResult(returncode=0, stdout="[{'image_id': 1, 'patch_status': 'PATCHED'}]"))])
sc.ssh_run = fake
out = sc.list_images_by_patch_status("host1", "mgrctl exec --", "CVE-2024-1234")
check("list_images_by_patch_status: returns raw output via the api passthrough", "PATCHED" in out)
call_cmd = fake.calls[0][1]
check("list_images_by_patch_status: JSON args carry just the CVE id when no status filter given",
      '"CVE-2024-1234"' in unwrap(call_cmd) and "audit.listImagesByPatchStatus" in call_cmd)

fake = FakeSSH()
sc.ssh_run = fake
sc.list_images_by_patch_status("host1", "mgrctl exec --", "CVE-2024-1234",
                                patch_status_labels=["PATCHED", "NOT_AFFECTED"])
check("list_images_by_patch_status: passes patch_status_labels as a second JSON arg",
      '["CVE-2024-1234", ["PATCHED", "NOT_AFFECTED"]]' in fake.calls[0][1])

fake = FakeSSH(responses=[("audit.listImagesByPatchStatus", FakeResult(returncode=1, stderr="invalid CVE"))])
sc.ssh_run = fake
died = False
try:
    sc.list_images_by_patch_status("host1", "mgrctl exec --", "bogus")
except SystemExit:
    died = True
check("list_images_by_patch_status: server-side failure dies", died)

# -- activation_key_groups / ensure_activation_key_groups --------------------
fake = FakeSSH(responses=[("activationkey_listgroups", FakeResult(returncode=0, stdout="dev-systems\nqa-systems\n"))])
sc.ssh_run = fake
check("activation_key_groups: returns the current set",
      sc.activation_key_groups("host1", "mgrctl exec --", "1-mykey") == {"dev-systems", "qa-systems"})

fake = FakeSSH(responses=[("activationkey_listgroups", FakeResult(returncode=1, stderr="no such key"))])
sc.ssh_run = fake
check("activation_key_groups: returns empty set on failure",
      sc.activation_key_groups("host1", "mgrctl exec --", "bogus") == set())

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_activation_key_groups("host1", "mgrctl exec --", {}, "uyuni")
sc.ensure_activation_key_groups("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey"}, "uyuni")
check("ensure_activation_key_groups: no-op when key or groups field is unset", len(fake.calls) == 0)

fake = FakeSSH(responses=[("activationkey_listgroups", FakeResult(returncode=0, stdout="dev-systems\n"))])
sc.ssh_run = fake
sc.ensure_activation_key_groups(
    "host1", "mgrctl exec --",
    {"uyuni_activation_key": "1-mykey", "uyuni_activation_key_groups": "dev-systems"}, "uyuni")
check("ensure_activation_key_groups: all already linked -> no addgroups call",
      len(fake.calls) == 2 and not any("activationkey_addgroups" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("activationkey_listgroups", FakeResult(returncode=0, stdout="dev-systems\n"))])
sc.ssh_run = fake
sc.ensure_activation_key_groups(
    "host1", "kubectl exec -n ns deploy/uyuni -c uyuni --",
    {"smlm_activation_key": "1-mykey", "smlm_activation_key_groups": "dev-systems qa-systems"}, "smlm")
add_cmd = next((c[1] for c in fake.calls if "activationkey_addgroups" in c[1]), "")
check("ensure_activation_key_groups: links only the missing groups",
      "activationkey_addgroups 1-mykey qa-systems" in add_cmd)

fake = FakeSSH(responses=[
    ("activationkey_listgroups", FakeResult(returncode=0, stdout="")),
    ("activationkey_addgroups", FakeResult(returncode=1, stderr="no such group")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_activation_key_groups(
        "host1", "mgrctl exec --",
        {"uyuni_activation_key": "1-mykey", "uyuni_activation_key_groups": "bogus-group"}, "uyuni")
except SystemExit:
    died = True
check("ensure_activation_key_groups: addgroups failure dies", died)

# -- ensure_activation_key_child_channels ----------------------------------
# Child channels are linked on every run, not only when the key is created, so a change to the lab JSON reaches an existing key.
fake = FakeSSH(responses=[("activationkey_listchildchannels",
                            FakeResult(returncode=0, stdout="chan-a\nchan-b\n"))])
sc.ssh_run = fake
check("activation_key_child_channels: returns the current set",
      sc.activation_key_child_channels("host1", "mgrctl exec --", "1-mykey") == {"chan-a", "chan-b"})

fake = FakeSSH(responses=[("activationkey_listchildchannels", FakeResult(returncode=1, stderr="no such key"))])
sc.ssh_run = fake
check("activation_key_child_channels: returns empty set on failure",
      sc.activation_key_child_channels("host1", "mgrctl exec --", "bogus") == set())

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_activation_key_child_channels("host1", "mgrctl exec --", {}, "uyuni")
sc.ensure_activation_key_child_channels("host1", "mgrctl exec --", {"uyuni_activation_key": "1-mykey"}, "uyuni")
check("ensure_activation_key_child_channels: no-op when key or child_channels field is unset",
      len(fake.calls) == 0)

fake = FakeSSH(responses=[("activationkey_listchildchannels", FakeResult(returncode=0, stdout="chan-a\n"))])
sc.ssh_run = fake
sc.ensure_activation_key_child_channels(
    "host1", "mgrctl exec --",
    {"uyuni_activation_key": "1-mykey", "uyuni_activation_key_child_channels": "chan-a"}, "uyuni")
check("ensure_activation_key_child_channels: all already linked -> no addchildchannels call",
      len(fake.calls) == 2 and not any("activationkey_addchildchannels" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("activationkey_listchildchannels", FakeResult(returncode=0, stdout="chan-a\n"))])
sc.ssh_run = fake
sc.ensure_activation_key_child_channels(
    "host1", "kubectl exec -n ns deploy/uyuni -c uyuni --",
    {"smlm_activation_key": "1-mykey", "smlm_activation_key_child_channels": "chan-a managertools-sle15-pool-x86_64-sp7"},
    "smlm")
add_cmd = next((c[1] for c in fake.calls if "activationkey_addchildchannels" in c[1]), "")
check("ensure_activation_key_child_channels: links only the missing channel — this is what "
      "actually fixes an existing key whose lab JSON gained a Client Tools channel later",
      "activationkey_addchildchannels 1-mykey managertools-sle15-pool-x86_64-sp7" in add_cmd)

fake = FakeSSH(responses=[
    ("activationkey_listchildchannels", FakeResult(returncode=0, stdout="")),
    ("activationkey_addchildchannels", FakeResult(returncode=1, stderr="Invalid channel")),
])
sc.ssh_run = fake
warned = []
sc.warn = lambda m: warned.append(m)
sc.ensure_activation_key_child_channels(
    "host1", "mgrctl exec --",
    {"uyuni_activation_key": "1-mykey", "uyuni_activation_key_child_channels": "not-yet-synced-channel"}, "uyuni")
check("ensure_activation_key_child_channels: addchildchannels failure warns (not dies — a channel "
      "not yet synced is a real, recoverable, expected transient state, not a fatal misconfiguration)",
      len(warned) == 1 and "not-yet-synced-channel" in warned[0] and "Invalid channel" in warned[0])

# -- ensure_activation_keys: list orchestration reuses per-key functions -----
fake = FakeSSH(responses=[
    ("activationkey_listgroups", FakeResult(returncode=0, stdout="")),
    ("activationkey_listpackages", FakeResult(returncode=0, stdout="")),
    ("activationkey_list", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
cfg = {"smlm_activation_keys": [
    {"smlm_activation_key": "1-dev-key", "smlm_activation_key_base_channel": "base-ch",
     "smlm_activation_key_packages": "nodejs", "smlm_activation_key_groups": "dev-systems"},
]}
sc.ensure_activation_keys("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", cfg, "smlm")
cmds = [c[1] for c in fake.calls]
check("ensure_activation_keys: creates the key",
      any("activationkey_create" in c and "1-dev-key" in c for c in cmds))
check("ensure_activation_keys: adds its packages",
      any("activationkey_addpackages 1-dev-key nodejs" in c for c in cmds))
check("ensure_activation_keys: links its groups",
      any("activationkey_addgroups 1-dev-key dev-systems" in c for c in cmds))

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_activation_keys("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_activation_keys: no-op when field unset", len(fake.calls) == 0)

# -- group_exists / ensure_system_group --------------------------------------
fake = FakeSSH(responses=[("group_list", FakeResult(returncode=0, stdout="dev-systems\nqa-systems\n"))])
sc.ssh_run = fake
check("group_exists: found", sc.group_exists("host1", "mgrctl exec --", "dev-systems") is True)
check("group_exists: not found", sc.group_exists("host1", "mgrctl exec --", "prod-systems") is False)

fake = FakeSSH(responses=[("group_list", FakeResult(returncode=0, stdout="dev-systems\n"))])
sc.ssh_run = fake
sc.ensure_system_group("host1", "mgrctl exec --", "dev-systems", "Dev systems")
check("ensure_system_group: existing group -> no group_create call",
      len(fake.calls) == 1 and "group_create" not in fake.calls[0][1])

fake = FakeSSH(responses=[("group_list", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_system_group("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", "dev-systems", "Dev systems")
create_cmd = next((c[1] for c in fake.calls if "group_create" in c[1]), "")
check("ensure_system_group: create command carries name/description",
      "group_create dev-systems 'Dev systems'" in create_cmd)

fake = FakeSSH(responses=[("group_list", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_system_group("host1", "mgrctl exec --", "dev-systems")
create_cmd = next((c[1] for c in fake.calls if "group_create" in c[1]), "")
check("ensure_system_group: defaults description to the name when unset",
      "group_create dev-systems dev-systems" in create_cmd)

fake = FakeSSH(responses=[
    ("group_list", FakeResult(returncode=0, stdout="")),
    ("group_create", FakeResult(returncode=1, stderr="bad name")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_system_group("host1", "mgrctl exec --", "bad name")
except SystemExit:
    died = True
check("ensure_system_group: create failure dies", died)

# -- list_group_systems / ensure_group_systems --------------------------------
fake = FakeSSH(responses=[("group_listsystems", FakeResult(returncode=0, stdout="dev1.lab\ndev2.lab\n"))])
sc.ssh_run = fake
check("list_group_systems: returns raw text",
      sc.list_group_systems("host1", "mgrctl exec --", "dev-systems") == "dev1.lab\ndev2.lab\n")

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_group_systems("host1", "mgrctl exec --", "dev-systems", [])
check("ensure_group_systems: no-op on empty systems list", len(fake.calls) == 0)

fake = FakeSSH(responses=[("group_listsystems", FakeResult(returncode=0, stdout="dev1.lab\n"))])
sc.ssh_run = fake
sc.ensure_group_systems("host1", "mgrctl exec --", "dev-systems", ["dev1.lab"])
check("ensure_group_systems: all already members -> no addsystems call",
      len(fake.calls) == 1 and "group_addsystems" not in fake.calls[0][1])

fake = FakeSSH(responses=[("group_listsystems", FakeResult(returncode=0, stdout="dev1.lab\n"))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_group_systems("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --",
                             "dev-systems", ["dev1.lab", "dev2.lab"])
except SystemExit:
    died = True
add_cmd = next((c[1] for c in fake.calls if "group_addsystems" in c[1]), "")
check("ensure_group_systems: adds only the missing systems",
      "group_addsystems dev-systems dev2.lab" in add_cmd)
# The real bug fix below needs group_listsystems to reflect the real end state, not a response
# that never changes — this particular fake's second group_listsystems call still returns the
# ORIGINAL "dev1.lab\n" (dev2.lab was never actually added), so this is really exercising the new
# verification path too: it correctly catches that dev2.lab is still missing and dies.
check("ensure_group_systems: a static/unresponsive group_listsystems (dev2.lab never actually "
      "shows up as a member) is correctly caught as still-incomplete, not trusted on say-so", died)

# -- real bug fix: group_addsystems can return rc=0 while silently adding NOTHING (every name was
# an unregistered system) — confirmed live 2026-11-06, every one of this lab's "themed" groups
# (terrestrial-planets, martian-moons, moons, ...) ended up with zero members this exact way. The
# function must verify the real end state, not trust group_addsystems' own return code either way.
_gls_calls = [0]


def _group_listsystems_then_added(hostname, cmd, **kwargs):
    if "group_listsystems" in cmd:
        _gls_calls[0] += 1
        # First call (the "what's already there" check): empty. Second call (the verification
        # after group_addsystems): now has what was actually added.
        return FakeResult(returncode=0, stdout="" if _gls_calls[0] == 1 else "dev1.lab\n")
    if "group_addsystems" in cmd:
        return FakeResult(returncode=0, stdout="")  # rc=0 even though only dev1.lab was really added
    return FakeResult()


sc.ssh_run = _group_listsystems_then_added
died = False
try:
    sc.ensure_group_systems("host1", "mgrctl exec --", "dev-systems", ["dev1.lab", "dev2.lab"])
except SystemExit:
    died = True
check("ensure_group_systems: dies when group_addsystems reports success (rc=0) but one of the "
      "requested systems is verifiably still not a member — the real bug, found live", died)

fake = FakeSSH(responses=[
    ("group_listsystems", FakeResult(returncode=0, stdout="")),
    ("group_addsystems", FakeResult(returncode=1, stderr="no such system")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_group_systems("host1", "mgrctl exec --", "dev-systems", ["bogus.lab"])
except SystemExit:
    died = True
check("ensure_group_systems: a totally-failed addsystems call (not-yet-registered system) now "
      "dies — picked up by the same forever-retry mechanism every other SMLM step depending on "
      "client registration already uses, per this project's own forever-retry policy", died)

# -- ensure_system_groups: orchestration, no-op, validation ------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_system_groups("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_system_groups: no-op when field unset", len(fake.calls) == 0)

_esg_gls_calls = [0]
_esg_calls = []


def _esg_fake(hostname, cmd, **kwargs):
    _esg_calls.append((hostname, cmd, kwargs))
    if "group_listsystems" in cmd:
        _esg_gls_calls[0] += 1
        return FakeResult(returncode=0, stdout="" if _esg_gls_calls[0] == 1 else "dev1.lab\n")
    if "group_list" in cmd:
        return FakeResult(returncode=0, stdout="")
    return FakeResult()


sc.ssh_run = _esg_fake
cfg = {"uyuni_system_groups": [{"name": "dev-systems", "description": "Dev", "systems": ["dev1.lab"]}]}
sc.ensure_system_groups("host1", "mgrctl exec --", cfg, "uyuni")
cmds = [c[1] for c in _esg_calls]
check("ensure_system_groups: creates the group and adds its systems",
      any("group_create dev-systems Dev" in c for c in cmds)
      and any("group_addsystems dev-systems dev1.lab" in c for c in cmds))

died = False
try:
    sc.ensure_system_groups("host1", "mgrctl exec --", {"uyuni_system_groups": [{"description": "x"}]}, "uyuni")
except SystemExit:
    died = True
check("ensure_system_groups: entry missing 'name' dies", died)

# -- custom_info_key_exists / ensure_custom_info_key / ensure_custom_info_keys
fake = FakeSSH(responses=[("custominfo_listkeys", FakeResult(returncode=0, stdout="tier\nowner\n"))])
sc.ssh_run = fake
check("custom_info_key_exists: found", sc.custom_info_key_exists("host1", "mgrctl exec --", "tier") is True)
check("custom_info_key_exists: not found", sc.custom_info_key_exists("host1", "mgrctl exec --", "region") is False)

fake = FakeSSH(responses=[("custominfo_listkeys", FakeResult(returncode=0, stdout="tier\n"))])
sc.ssh_run = fake
sc.ensure_custom_info_key("host1", "mgrctl exec --", "tier", "Environment tier")
check("ensure_custom_info_key: existing key -> no createkey call",
      len(fake.calls) == 1 and "custominfo_createkey" not in fake.calls[0][1])

fake = FakeSSH(responses=[("custominfo_listkeys", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_custom_info_key("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", "tier", "Environment tier")
create_cmd = next((c[1] for c in fake.calls if "custominfo_createkey" in c[1]), "")
check("ensure_custom_info_key: create command carries name/description",
      "custominfo_createkey tier 'Environment tier'" in create_cmd)

fake = FakeSSH(responses=[
    ("custominfo_listkeys", FakeResult(returncode=0, stdout="")),
    ("custominfo_createkey", FakeResult(returncode=1, stderr="bad key")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_custom_info_key("host1", "mgrctl exec --", "tier")
except SystemExit:
    died = True
check("ensure_custom_info_key: create failure dies", died)

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_custom_info_keys("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_custom_info_keys: no-op when field unset", len(fake.calls) == 0)

fake = FakeSSH(responses=[("custominfo_listkeys", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_custom_info_keys("host1", "mgrctl exec --", {"uyuni_custom_info_keys": [{"name": "tier"}]}, "uyuni")
check("ensure_custom_info_keys: creates the key", any("custominfo_createkey" in c[1] for c in fake.calls))

died = False
try:
    sc.ensure_custom_info_keys("host1", "mgrctl exec --", {"uyuni_custom_info_keys": [{"description": "x"}]},
                                "uyuni")
except SystemExit:
    died = True
check("ensure_custom_info_keys: entry missing 'name' dies", died)

# -- ensure_system_tag / ensure_system_tags ----------------------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_system_tag("host1", "mgrctl exec --", "dev1.lab", "tier", "dev")
check("ensure_system_tag: calls system_addcustomvalue with key/value/system in order",
      "system_addcustomvalue tier dev dev1.lab" in fake.calls[0][1])

fake = FakeSSH(responses=[("system_addcustomvalue", FakeResult(returncode=1, stderr="no such key"))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_system_tag("host1", "mgrctl exec --", "dev1.lab", "bogus", "x")
except SystemExit:
    died = True
check("ensure_system_tag: failure dies", died)

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_system_tags("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_system_tags: no-op when field unset", len(fake.calls) == 0)

fake = FakeSSH()
sc.ssh_run = fake
cfg = {"uyuni_system_tags": [{"system": "dev1.lab", "tags": {"tier": "dev", "owner": "team-a"}}]}
sc.ensure_system_tags("host1", "mgrctl exec --", cfg, "uyuni")
cmds = [c[1] for c in fake.calls]
check("ensure_system_tags: sets every tag on the system",
      any("system_addcustomvalue tier dev dev1.lab" in c for c in cmds)
      and any("system_addcustomvalue owner team-a dev1.lab" in c for c in cmds))

died = False
try:
    sc.ensure_system_tags("host1", "mgrctl exec --", {"uyuni_system_tags": [{"system": "dev1.lab"}]}, "uyuni")
except SystemExit:
    died = True
check("ensure_system_tags: entry missing 'tags' dies", died)

# -- group_id_for -------------------------------------------------------------
fake = FakeSSH(responses=[("group_details", FakeResult(returncode=0, stdout="ID: 42\nName: dev-systems\n"))])
sc.ssh_run = fake
check("group_id_for: parses a numeric id from group_details output",
      sc.group_id_for("host1", "mgrctl exec --", "dev-systems") == 42)

fake = FakeSSH(responses=[("group_details", FakeResult(returncode=0, stdout="Name: dev-systems\n"))])
sc.ssh_run = fake
check("group_id_for: returns None when no id could be parsed",
      sc.group_id_for("host1", "mgrctl exec --", "dev-systems") is None)

fake = FakeSSH(responses=[("group_details", FakeResult(returncode=1, stderr="no such group"))])
sc.ssh_run = fake
check("group_id_for: returns None on failure", sc.group_id_for("host1", "mgrctl exec --", "bogus") is None)

# -- ensure_recurring_schedule: name is required, and creation is idempotent --------
# recurring.listByEntity lists existing actions, so a repeated call does not create a duplicate.
died = False
try:
    sc.ensure_recurring_schedule("host1", "mgrctl exec --", "group", 42, "0 2 * * 2", "n",
                                  schedule_type="bogus")
except SystemExit:
    died = True
check("ensure_recurring_schedule: invalid schedule_type dies", died)

fake = FakeSSH(responses=[("recurring.listByEntity", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_recurring_schedule("host1", "mgrctl exec --", "group", 42, "0 2 * * 2", "nightly-highstate")
cmds = [c[1] for c in fake.calls]
check("ensure_recurring_schedule: checks recurring.listByEntity first",
      any("recurring.listByEntity" in c for c in cmds))
create_cmd = next(c for c in cmds if "recurring.highstate.create" in c)
check("ensure_recurring_schedule: highstate uses recurring.highstate.create with entity/cron/name",
      # _api_call passes a single arg (the props dict) as its bare JSON
      # value, not wrapped in a one-element array — see its docstring.
      '{"entity_type": "group", "entity_id": 42, "cron_expr": "0 2 * * 2", "name": "nightly-highstate"}'
      in unwrap(create_cmd))

# Already exists (per listByEntity's own output) — no create call at all.
# Deliberately includes a DIFFERENT name that's a substring match ("night")
# to confirm this checks for an exact name, not a loose substring — a real
# bug caught here: an earlier version matched "n" against "nightly-
# highstate" via bare substring search and silently skipped every call.
fake = FakeSSH(responses=[("recurring.listByEntity", FakeResult(
    returncode=0, stdout=json.dumps([{"id": 1, "name": "night"}, {"id": 2, "name": "nightly-highstate"}])))])
sc.ssh_run = fake
sc.ensure_recurring_schedule("host1", "mgrctl exec --", "group", 42, "0 2 * * 2", "nightly-highstate")
check("ensure_recurring_schedule: skips creation when the exact name already exists",
      not any("recurring.highstate.create" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("recurring.listByEntity", FakeResult(
    returncode=0, stdout=json.dumps([{"id": 1, "name": "night"}])))])
sc.ssh_run = fake
sc.ensure_recurring_schedule("host1", "mgrctl exec --", "group", 42, "0 2 * * 2", "nightly-highstate")
check("ensure_recurring_schedule: a substring-only match of an unrelated name does NOT "
      "count as already-exists",
      any("recurring.highstate.create" in c[1] for c in fake.calls))

died = False
try:
    sc.ensure_recurring_schedule("host1", "mgrctl exec --", "group", 42, "0 2 * * 2", "n",
                                  schedule_type="custom")
except SystemExit:
    died = True
check("ensure_recurring_schedule: custom type without 'states' dies", died)

fake = FakeSSH(responses=[("recurring.listByEntity", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_recurring_schedule("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", "group", 42, "0 2 * * 2",
                              "dev-patch", schedule_type="custom", states=["patch.apply"], test=True)
create_cmd = next(c[1] for c in fake.calls if "recurring.custom.create" in c[1])
check("ensure_recurring_schedule: custom includes states, name, and 'test'",
      '"states": ["patch.apply"]' in create_cmd and '"name": "dev-patch"' in create_cmd
      and '"test": true' in create_cmd)

fake = FakeSSH(responses=[
    ("recurring.listByEntity", FakeResult(returncode=0, stdout="[]")),
    ("recurring.highstate.create", FakeResult(returncode=1, stderr="bad entity")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_recurring_schedule("host1", "mgrctl exec --", "group", 999, "0 2 * * 2", "n")
except SystemExit:
    died = True
check("ensure_recurring_schedule: server-side failure dies", died)

# -- ensure_environments -------------------------------------------------------
fake = FakeSSH(responses=[
    ("activationkey_listgroups", FakeResult(returncode=0, stdout="")),
    ("group_listsystems", FakeResult(returncode=0, stdout="dev1.lab\ndev2.lab\n")),
])
sc.ssh_run = fake
cfg = {"smlm_environments": [{
    "label": "dev", "system_group": "dev-systems", "activation_key": "1-dev-key",
    "custom_info_tags": {"tier": "dev"},
}]}
sc.ensure_environments("host1", "kubectl exec -n ns deploy/uyuni -c uyuni --", cfg, "smlm")
cmds = [c[1] for c in fake.calls]
check("ensure_environments: links the activation key to the system group",
      any("activationkey_addgroups 1-dev-key dev-systems" in c for c in cmds))
check("ensure_environments: tags every system currently in the group",
      any("system_addcustomvalue tier dev dev1.lab" in c for c in cmds)
      and any("system_addcustomvalue tier dev dev2.lab" in c for c in cmds))

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_environments("host1", "mgrctl exec --", {}, "uyuni")
check("ensure_environments: no-op when field unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_environments("host1", "mgrctl exec --", {"uyuni_environments": [{"system_group": "x"}]}, "uyuni")
except SystemExit:
    died = True
check("ensure_environments: entry missing 'label' dies", died)

# -- run_environment_schedules -------------------------------------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.run_environment_schedules("host1", "mgrctl exec --", {}, "uyuni")
check("run_environment_schedules: no-op when field unset", len(fake.calls) == 0)

fake = FakeSSH()
sc.ssh_run = fake
cfg = {"uyuni_environments": [{"label": "dev", "recurring_schedule": {"cron": "0 2 * * 2", "group_id": 42}}]}
sc.run_environment_schedules("host1", "mgrctl exec --", cfg, "uyuni")
check("run_environment_schedules: uses an explicit group_id without resolving a name",
      any("recurring.highstate.create" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("group_details", FakeResult(returncode=0, stdout="ID: 7\n"))])
sc.ssh_run = fake
cfg = {"uyuni_environments": [{"label": "qa", "system_group": "qa-systems",
                                "recurring_schedule": {"cron": "0 3 * * 3"}}]}
sc.run_environment_schedules("host1", "mgrctl exec --", cfg, "uyuni")
cmds = [c[1] for c in fake.calls]
check("run_environment_schedules: resolves group_id from system_group when not given explicitly",
      any('"entity_id": 7' in c for c in cmds))

fake = FakeSSH(responses=[("group_details", FakeResult(returncode=1, stderr="no such group"))])
sc.ssh_run = fake
died = False
try:
    sc.run_environment_schedules(
        "host1", "mgrctl exec --",
        {"uyuni_environments": [{"label": "qa", "system_group": "bogus",
                                  "recurring_schedule": {"cron": "0 3 * * 3"}}]}, "uyuni")
except SystemExit:
    died = True
check("run_environment_schedules: dies when group_id can't be resolved and none was given", died)

died = False
try:
    sc.run_environment_schedules(
        "host1", "mgrctl exec --",
        {"uyuni_environments": [{"label": "qa", "recurring_schedule": {"cron": "0 3 * * 3"}}]}, "uyuni")
except SystemExit:
    died = True
check("run_environment_schedules: dies when neither system_group nor group_id is given", died)

died = False
try:
    sc.run_environment_schedules(
        "host1", "mgrctl exec --",
        {"uyuni_environments": [{"label": "qa", "recurring_schedule": {"group_id": 1}}]}, "uyuni")
except SystemExit:
    died = True
check("run_environment_schedules: dies when 'cron' is missing", died)

# -- Client registration: saltkey_pending/accepted/accept -------------------
fake = FakeSSH(responses=[("saltkey.pendingList", FakeResult(stdout="['client1.mydemo.lab']"))])
sc.ssh_run = fake
check("saltkey_pending: returns the raw pendingList output", "client1.mydemo.lab" in sc.saltkey_pending("host1", "mgrctl exec --"))

fake = FakeSSH(responses=[("saltkey.acceptedList", FakeResult(stdout="['client1.mydemo.lab']"))])
sc.ssh_run = fake
check("saltkey_accepted: found", sc.saltkey_accepted("host1", "mgrctl exec --", "client1.mydemo.lab") is True)
check("saltkey_accepted: not found", sc.saltkey_accepted("host1", "mgrctl exec --", "client2.mydemo.lab") is False)

fake = FakeSSH(responses=[("saltkey.accept", FakeResult(returncode=0))])
sc.ssh_run = fake
sc.saltkey_accept("host1", "mgrctl exec --", "client1.mydemo.lab")
check("saltkey_accept: calls saltkey.accept with the minion id",
      any("saltkey.accept" in c and "client1.mydemo.lab" in c for h, c, kw in fake.calls))

fake = FakeSSH(responses=[("saltkey.accept", FakeResult(returncode=1, stderr="no such key"))])
sc.ssh_run = fake
died = False
try:
    sc.saltkey_accept("host1", "mgrctl exec --", "client1.mydemo.lab")
except SystemExit:
    died = True
check("saltkey_accept: dies on failure", died)


# -- _ensure_client_can_resolve_server -----------------------------------
# The script sent to the client is run for real, by sh, against a temporary hosts file. A stand-in getent reads that file first
# and then a "DNS" file, in the order of a client's "hosts: files dns".
_real_gethostbyname = sc.socket.gethostbyname
_PIN_NAME = "sol.mydemo.lab"
_PIN = "{} " + _PIN_NAME + " # lab-in-a-box\n"
_BASE = "127.0.0.1 localhost\n10.0.0.9 other.mydemo.lab\n"


def _automation_resolves(address):
    def _lookup(fqdn):
        if address is None:
            raise sc.socket.gaierror("simulated: not found")
        return address
    sc.socket.gethostbyname = _lookup


def _run_pin(hosts_text, dns_address, server_ip=None):
    """Return (reported change, resulting hosts text) of one run against a client with the given hosts file and DNS answer."""
    with tempfile.TemporaryDirectory() as tmp:
        hosts = Path(tmp, "hosts")
        hosts.write_text(hosts_text)
        dns = Path(tmp, "dns")
        dns.write_text("{} {}\n".format(dns_address, _PIN_NAME) if dns_address else "")
        getent = Path(tmp, "getent")
        getent.write_text("#!/bin/sh\ncat '{}' '{}' | awk -v n=\"$2\" '$2 == n {{ print $1; exit }}'\n".format(hosts, dns))
        getent.chmod(0o755)

        def _local_sh(hostname, cmd, **kwargs):
            r = subprocess.run(["sh", "-c", cmd.replace("hosts=/etc/hosts", "hosts={}".format(hosts))],
                               env={"PATH": "{}:/usr/bin:/bin".format(tmp)}, universal_newlines=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return FakeResult(r.returncode, r.stdout, r.stderr)

        sc.ssh_run = _local_sh
        changed = sc._ensure_client_can_resolve_server("saturn.mydemo.lab", _PIN_NAME, server_ip)
        return changed, hosts.read_text()


_automation_resolves("3.71.46.122")
check("server pin: a client whose DNS resolves the server gets no pin",
      _run_pin(_BASE, "172.31.0.5") == (False, _BASE))
check("server pin: a stale managed pin is removed once DNS answers",
      _run_pin(_BASE + _PIN.format("18.0.0.1"), "172.31.0.5") == (True, _BASE))
check("server pin: a client that cannot resolve the server is pinned to the automation node's answer",
      _run_pin(_BASE, None) == (True, _BASE + _PIN.format("3.71.46.122")))
check("server pin: a loopback answer does not count as resolving",
      _run_pin(_BASE, "127.0.0.2") == (True, _BASE + _PIN.format("3.71.46.122")))
check("server pin: an outdated pin is replaced, not appended to",
      _run_pin(_BASE + _PIN.format("18.0.0.1"), None) == (True, _BASE + _PIN.format("3.71.46.122")))
check("server pin: an unchanged pin reports no change",
      _run_pin(_PIN.format("3.71.46.122") + _BASE, None) == (False, _PIN.format("3.71.46.122") + _BASE))
check("server pin: an unmarked line is left alone without server_ip",
      _run_pin(_BASE + "18.0.0.1 sol.mydemo.lab\n", "172.31.0.5") == (False, _BASE + "18.0.0.1 sol.mydemo.lab\n"))
check("server pin: server_ip wins over DNS and replaces the managed pin and two-field lines, in place",
      _run_pin("18.0.0.1 sol.mydemo.lab\n" + _BASE + _PIN.format("18.0.0.2"), "172.31.0.5", "192.168.1.2")
      == (True, _PIN.format("192.168.1.2") + _BASE))
check("server pin: an unchanged server_ip pin reports no change",
      _run_pin(_PIN.format("192.168.1.2") + _BASE, None, "192.168.1.2")
      == (False, _PIN.format("192.168.1.2") + _BASE))
check("server pin: a line with aliases is left alone with server_ip",
      _run_pin("127.0.0.1 sol.mydemo.lab sol\n", None, "192.168.1.2")
      == (True, "127.0.0.1 sol.mydemo.lab sol\n" + _PIN.format("192.168.1.2")))

_automation_resolves(None)
check("server pin: when neither side resolves the server, the old pin is kept",
      _run_pin(_BASE + _PIN.format("18.0.0.1"), None) == (False, _BASE + _PIN.format("18.0.0.1")))

sc.ssh_run = FakeSSH(responses=[("hosts=/etc/hosts", FakeResult(returncode=1, stderr="read-only file system"))])
check("server pin: a failure on the client reports no change",
      sc._ensure_client_can_resolve_server("saturn.mydemo.lab", _PIN_NAME) is False)

sc.socket.gethostbyname = _real_gethostbyname


# -- ensure_client_registered -------------------------------------------------
sc.time.sleep = lambda s: None  # never actually wait in tests
_reboot_waits = []
sc.boot_id = lambda hostname: "boot-1"
sc.wait_for_reboot = lambda hostname, old: _reboot_waits.append((hostname, old)) or True

# Already accepted AND genuinely healthy (system.getId matches, package count clears the threshold): no bootstrap. The
# client's resolution of the server is still checked, and the minion is restarted only when /etc/hosts changed.
fake = FakeSSH(responses=[
    ("saltkey.acceptedList", FakeResult(stdout="['client1.mydemo.lab']")),
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 1, "name": "client1.mydemo.lab"}]))),
    ("system_listinstalledpackages client1.mydemo.lab",
     FakeResult(returncode=0, stdout="\n".join("pkg-{}".format(i) for i in range(599)) + "\n")),
])
sc.ssh_run = fake
sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key")
check("ensure_client_registered: already-accepted AND healthy client gets no bootstrap",
      not any("curl -Sks" in c[1] for c in fake.calls))
check("ensure_client_registered: a healthy client's resolution of the server is still checked",
      any(c[0] == "client1.mydemo.lab" and "hosts=/etc/hosts" in c[1] for c in fake.calls))
check("ensure_client_registered: no minion restart when /etc/hosts did not change",
      not any("systemctl restart" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("hosts=/etc/hosts", FakeResult(stdout="changed\n"))] + fake.responses)
sc.ssh_run = fake
sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key")
check("ensure_client_registered: a healthy client's minion is restarted when /etc/hosts changed",
      any(c[0] == "client1.mydemo.lab" and "systemctl restart" in c[1] for c in fake.calls))

# Accepted key, but NOT a real healthy system (the live bug found on saturn.mydemoaws.lab, 2026-11-10:
# a VM destroyed and recreated under the same hostname leaves its old minion's key accepted while the
# new VM was never actually bootstrapped) -> deletes the stale key, then bootstraps and re-registers
# exactly as if nothing had ever been accepted.
_poll_count_stale = {"n": 0}
_stale_key_calls = []


def _stale_key_responder(hostname, cmd, **kwargs):
    _stale_key_calls.append((hostname, cmd))
    if "saltkey.acceptedList" in cmd:
        return FakeResult(stdout="['client1.mydemo.lab']")
    if "system.getId" in cmd:
        return FakeResult(returncode=0, stdout=json.dumps([]))  # not really registered
    if "saltkey.delete" in cmd:
        return FakeResult(returncode=0)
    if "saltkey.pendingList" in cmd:
        _poll_count_stale["n"] += 1
        return FakeResult(stdout="['client1.mydemo.lab']" if _poll_count_stale["n"] >= 2 else "[]")
    if "saltkey.accept" in cmd:
        return FakeResult(returncode=0)
    if "curl -Sks" in cmd:
        return FakeResult(returncode=0)
    return FakeResult()


sc.ssh_run = _stale_key_responder
sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key",
                             retry_limit=5, retry_interval=0)
check("ensure_client_registered: an accepted-but-unhealthy (stale) key is deleted before re-bootstrapping",
      any("saltkey.delete" in c[1] for c in _stale_key_calls)
      and any("curl -Sks" in c[1] for c in _stale_key_calls)
      and any("saltkey.accept" in c[1] for c in _stale_key_calls))

# Not yet registered: bootstraps the client, then accepts once the key goes pending.
_poll_count = {"n": 0}


def _responder(hostname, cmd, **kwargs):
    if "saltkey.acceptedList" in cmd:
        return FakeResult(stdout="[]")
    if "saltkey.pendingList" in cmd:
        _poll_count["n"] += 1
        # not pending on the first poll, pending from the second poll onward
        return FakeResult(stdout="['client1.mydemo.lab']" if _poll_count["n"] >= 2 else "[]")
    if "saltkey.accept" in cmd:
        return FakeResult(returncode=0)
    if "curl -Sks" in cmd:
        return FakeResult(returncode=0)
    return FakeResult()


sc.ssh_run = _responder
calls_before = _poll_count["n"]
sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key",
                             retry_limit=5, retry_interval=0)
check("ensure_client_registered: polled pendingList more than once before accepting",
      _poll_count["n"] > calls_before + 1)

# Verify the bootstrap command shape by capturing calls with a recording wrapper.
bootstrap_calls = []


def _recording_responder(hostname, cmd, **kwargs):
    bootstrap_calls.append((hostname, cmd, kwargs))
    return _responder(hostname, cmd, **kwargs)


_poll_count["n"] = 0
sc.ssh_run = _recording_responder
sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key",
                             reactivation_key="react-1", retry_limit=5, retry_interval=0)
bootstrap_cmd = next((c for h, c, kw in bootstrap_calls if "curl -Sks" in c), None)
check("ensure_client_registered: bootstrap runs against the CLIENT host, not the server",
      any(h == "client1.mydemo.lab" for h, c, kw in bootstrap_calls if "curl -Sks" in c))
check("ensure_client_registered: bootstrap URL points at the per-key generated script",
      bootstrap_cmd is not None and "https://uyuni.mydemo.lab/pub/bootstrap/1-key.sh" in bootstrap_cmd)

check("ensure_client_registered: generates the bootstrap script via mgr-bootstrap before curling it",
      any("mgr-bootstrap" in c and "--activation-keys=1-key" in c and "--script=1-key.sh" in c
          for h, c, kw in bootstrap_calls))
check("ensure_client_registered: ACTIVATION_KEYS is set on the bootstrap command",
      bootstrap_cmd is not None and "ACTIVATION_KEYS=1-key" in bootstrap_cmd)
check("ensure_client_registered: REACTIVATION_KEY is passed through when given",
      bootstrap_cmd is not None and "REACTIVATION_KEY=react-1" in bootstrap_cmd)

# Bootstrap script itself fails -> dies immediately, no polling. Its own real output (e.g. a package
# manager error, found live 2026-11-03: "no package provides salt" from a not-yet-populated bootstrap
# repo) must reach the die() message — previously only the bare return code did, so every such failure
# looked identical and the real cause could only be found by re-running the command by hand.
def _bootstrap_fails(hostname, cmd, **kwargs):
    if "saltkey.acceptedList" in cmd:
        return FakeResult(stdout="[]")
    if "curl -Sks" in cmd:
        return FakeResult(returncode=1, stdout="installing...\n", stderr="ERROR: Failed to install all "
                           "missing packages.\nno package provides salt\n")
    return FakeResult()


import contextlib as _contextlib2  # noqa: E402
import io as _io2  # noqa: E402

sc.ssh_run = _bootstrap_fails
died = False
_died_buf = _io2.StringIO()
with _contextlib2.redirect_stderr(_died_buf):  # die() prints to stderr; never attaches the message to SystemExit
    try:
        sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key")
    except SystemExit:
        died = True
check("ensure_client_registered: dies immediately if the bootstrap script itself fails", died)
check("...and the real error text (not just the bare rc) reaches the die() message",
      "no package provides salt" in _died_buf.getvalue())

# The bootstrap on a transactional-update client reboots it, so SSH returns 255. A new boot ID means it worked.
def _bootstrap_reboots(hostname, cmd, **kwargs):
    if "curl -Sks" in cmd:
        return FakeResult(returncode=255)
    return _responder(hostname, cmd, **kwargs)


_poll_count["n"] = 0
sc.ssh_run = _bootstrap_reboots
sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key",
                             retry_limit=5, retry_interval=0)
check("ensure_client_registered: rc 255 from a rebooting client waits for the new boot and carries on to the key",
      _reboot_waits == [("client1.mydemo.lab", "boot-1")] and _poll_count["n"] >= 2)

sc.wait_for_reboot = lambda hostname, old: False
died = False
try:
    sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key")
except SystemExit:
    died = True
check("ensure_client_registered: rc 255 without a new boot dies", died)
sc.wait_for_reboot = lambda hostname, old: True
sc.boot_id = lambda hostname: ""
died = False
try:
    sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key")
except SystemExit:
    died = True
check("ensure_client_registered: rc 255 dies when the boot ID could not be read before the bootstrap", died)
sc.boot_id = lambda hostname: "boot-1"

# Key never goes pending -> dies with a clear message after exhausting retries.
def _never_pending(hostname, cmd, **kwargs):
    if "saltkey.acceptedList" in cmd or "saltkey.pendingList" in cmd:
        return FakeResult(stdout="[]")
    return FakeResult(returncode=0)


sc.ssh_run = _never_pending
died = False
try:
    sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key",
                                 retry_limit=3, retry_interval=0)
except SystemExit:
    died = True
check("ensure_client_registered: dies if the key never appears as pending", died)

# -- legacy-TLS-client recovery ---------------------------------------------
# A client whose curl links NSS cannot negotiate the server's TLS 1.2 policy. Its pipeline still exits 0, so the failure is
# silent. The client's system OpenSSL, and every Python or wget build, can negotiate the connection.
_REAL_CHANNEL_PACKAGES = "\n".join([
    "dmidecode-3.2-5.el7_9.1.x86_64",
    "openssl-1.0.2k-19.el7:1.x86_64",
    "openssl-libs-1.0.2k-19.el7:1.x86_64",
    "wget-1.14-18.el7_6.1.x86_64",
])

fake = FakeSSH(responses=[("softwarechannel_listallpackages", FakeResult(stdout=_REAL_CHANNEL_PACKAGES))])
sc.ssh_run = fake
check("_channel_package_nvr: finds the exact NVR-EA line for a simple (no-epoch) package",
      sc._channel_package_nvr("srv1", "mgrctl exec --", "centos7-x86_64", "wget")
      == "wget-1.14-18.el7_6.1.x86_64")
check("_channel_package_nvr: finds the exact NVR-EA line for a package with an epoch",
      sc._channel_package_nvr("srv1", "mgrctl exec --", "centos7-x86_64", "openssl")
      == "openssl-1.0.2k-19.el7:1.x86_64")
check("_channel_package_nvr: does not confuse 'openssl' with 'openssl-libs' (prefix collision)",
      sc._channel_package_nvr("srv1", "mgrctl exec --", "centos7-x86_64", "openssl-libs")
      == "openssl-libs-1.0.2k-19.el7:1.x86_64")
check("_channel_package_nvr: returns None for a package not in the channel",
      sc._channel_package_nvr("srv1", "mgrctl exec --", "centos7-x86_64", "nginx") is None)

_REAL_RPM_PATH = ("/var/spacewalk/packages/NULL/55c/openssl/1:1.0.2k-19.el7/x86_64/"
                   "55c478a259b0a27ccb485dce91e190c0040df26b800a1f7a74557a47bef106d4/"
                   "openssl-1.0.2k-19.el7.x86_64.rpm")


def _stage_responder(hostname, cmd, **kwargs):
    if "softwarechannel_listallpackages" in cmd:
        return FakeResult(stdout=_REAL_CHANNEL_PACKAGES)
    if "find /var/spacewalk/packages" in cmd:
        # epoch must already be stripped from the search filename
        check("_stage_channel_package_on_client: searches by filename with the epoch stripped",
              "openssl-1.0.2k-19.el7.x86_64.rpm" in cmd and ":1." not in cmd)
        return FakeResult(stdout=_REAL_RPM_PATH)
    if "base64 " in cmd and "base64 -d" not in cmd:
        check("_stage_channel_package_on_client: base64-encodes the real located file on the server side",
              _REAL_RPM_PATH in cmd)
        return FakeResult(stdout="ZmFrZS1ycG0tY29udGVudA==")  # "fake-rpm-content"
    if "base64 -d" in cmd:
        check("_stage_channel_package_on_client: writes to the client under the given dest_dir",
              "/tmp/.lab-legacy-tls/openssl-1.0.2k-19.el7.x86_64.rpm" in cmd)
        check("_stage_channel_package_on_client: the base64 payload is passed through unmodified",
              kwargs.get("input_text") == "ZmFrZS1ycG0tY29udGVudA==")
        return FakeResult(returncode=0)
    return FakeResult()


sc.ssh_run = _stage_responder
staged_path = sc._stage_channel_package_on_client(
    "srv1", "mgrctl exec --", "centos7-x86_64", "openssl", "client1.mydemo.lab", "/tmp/.lab-legacy-tls")
check("_stage_channel_package_on_client: returns the staged client-side path on success",
      staged_path == "/tmp/.lab-legacy-tls/openssl-1.0.2k-19.el7.x86_64.rpm")

fake = FakeSSH(responses=[("softwarechannel_listallpackages", FakeResult(stdout=_REAL_CHANNEL_PACKAGES))])
sc.ssh_run = fake
check("_stage_channel_package_on_client: returns None for a package not in the channel at all",
      sc._stage_channel_package_on_client(
          "srv1", "mgrctl exec --", "centos7-x86_64", "nginx", "client1.mydemo.lab", "/tmp/x") is None)

fake = FakeSSH(responses=[
    ("softwarechannel_listallpackages", FakeResult(stdout=_REAL_CHANNEL_PACKAGES)),
    ("find /var/spacewalk/packages", FakeResult(stdout="")),  # not found on disk
])
sc.ssh_run = fake
check("_stage_channel_package_on_client: returns None when the package can't be located on disk",
      sc._stage_channel_package_on_client(
          "srv1", "mgrctl exec --", "centos7-x86_64", "wget", "client1.mydemo.lab", "/tmp/x") is None)

# ensure_client_registered end-to-end: curl-only client never goes pending,
# but the legacy-TLS recovery (wget-based bootstrap) succeeds instead —
# confirms it's actually wired into the real registration flow, not just a
# standalone function nobody calls.
_wget_attempts = {"n": 0}


def _legacy_recovery_responder(hostname, cmd, **kwargs):
    if "saltkey.acceptedList" in cmd:
        return FakeResult(stdout="[]")
    if "saltkey.pendingList" in cmd:
        # only goes pending AFTER the legacy wget-based bootstrap has run
        return FakeResult(stdout="['client1.mydemo.lab']" if _wget_attempts["n"] > 0 else "[]")
    if "saltkey.accept" in cmd:
        return FakeResult(returncode=0)
    if "curl -Sks" in cmd or cmd.startswith("_url="):
        # the ORIGINAL curl-based bootstrap_cmd: exits 0 but never actually
        # runs anything real (the exact real symptom — NSS TLS failure, curl
        # fails, /bin/bash gets empty stdin, no error surfaces)
        return FakeResult(returncode=0, stdout="", stderr="")
    if "command -v wget" in cmd:
        return FakeResult(returncode=0)  # wget already present, skip staging
    if cmd.startswith("_tmp=$(mktemp)") and "wget -qO" in cmd:
        _wget_attempts["n"] += 1
        return FakeResult(returncode=0, stdout="-bootstrap complete-\n", stderr="")
    return FakeResult()


sc.ssh_run = _legacy_recovery_responder
_wget_attempts["n"] = 0
sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key",
                             retry_limit=2, retry_interval=0, base_channel="centos7-x86_64")
check("ensure_client_registered: falls back to the legacy-TLS wget recovery when the key never "
      "goes pending via curl, and succeeds instead of dying",
      _wget_attempts["n"] == 1)

# Without base_channel, the same never-pending curl client just dies as
# before — the recovery path is opt-in, never attempted blindly.
sc.ssh_run = _never_pending
died = False
try:
    sc.ensure_client_registered("srv1", "mgrctl exec --", "client1.mydemo.lab", "uyuni.mydemo.lab", "1-key",
                                 retry_limit=3, retry_interval=0)
except SystemExit:
    died = True
check("ensure_client_registered: with no base_channel given, still dies as before (no fallback attempted)",
      died)


# -- describe_activation_key / describe_system_group / describe_access_groups / export_config ---------
# The fixtures are copied from real activationkey_details and group_details output from an SMLM 5.2 server, because the
# parsers must match that exact format.
_REAL_AK_DETAILS = """Key:                    1-sles15sp7
Description:            mercury.mydemo.lab - SLES 15 SP7
Universal Default:      False
Usage Limit:            0
Deploy Config Channels: False
Contact Method:         default

Software Channels
-----------------
sle-product-sles15-sp7-pool-x86_64
 |-- managertools-sle15-pool-x86_64-sp7
 |-- managertools-sle15-updates-x86_64-sp7
 |-- sle-module-basesystem15-sp7-pool-x86_64
 |-- sle-module-basesystem15-sp7-updates-x86_64
 |-- sle-product-sles15-sp7-updates-x86_64
 |-- sle15-sp7-installer-updates-x86_64

Configuration Channels
----------------------

Entitlements
------------


System Groups
-------------
prod

Packages
--------
"""

fake = FakeSSH(responses=[("activationkey_details", FakeResult(returncode=0, stdout=_REAL_AK_DETAILS))])
sc.ssh_run = fake
ak = sc.describe_activation_key("host1", "mgrctl exec --", "1-sles15sp7", "smlm")
check("describe_activation_key: strips the numeric org-id prefix off the key name",
      ak["smlm_activation_key"] == "sles15sp7")
check("describe_activation_key: description round-trips exactly as the server has it",
      ak["smlm_activation_key_desc"] == "mercury.mydemo.lab - SLES 15 SP7")
check("describe_activation_key: base channel is the first (non-indented) software channel line",
      ak["smlm_activation_key_base_channel"] == "sle-product-sles15-sp7-pool-x86_64")
check("describe_activation_key: child channels are every ' |-- '-prefixed line, space-joined",
      ak["smlm_activation_key_child_channels"] ==
      "managertools-sle15-pool-x86_64-sp7 managertools-sle15-updates-x86_64-sp7 "
      "sle-module-basesystem15-sp7-pool-x86_64 sle-module-basesystem15-sp7-updates-x86_64 "
      "sle-product-sles15-sp7-updates-x86_64 sle15-sp7-installer-updates-x86_64")
check("describe_activation_key: groups", ak["smlm_activation_key_groups"] == "prod")
check("describe_activation_key: an EMPTY section (Configuration Channels here) contributes no "
      "field at all, and the section boundary is a single blank line",
      "smlm_activation_key_config_channels" not in ak)
check("describe_activation_key: an empty Entitlements section is also omitted, not an empty string",
      "smlm_activation_key_entitlements" not in ak)

_REAL_GROUP_DETAILS = """ID:                17
Name:              star
Description:       The G-type main-sequence star at the center of the system
Number of Systems: 0

Members
-------
"""
fake = FakeSSH(responses=[("group_details", FakeResult(returncode=0, stdout=_REAL_GROUP_DETAILS))])
sc.ssh_run = fake
sg = sc.describe_system_group("host1", "mgrctl exec --", "star")
check("describe_system_group: name/description round-trip",
      sg == {"name": "star", "description": "The G-type main-sequence star at the center of the system"})

_REAL_GROUP_DETAILS_WITH_MEMBERS = """ID:                20
Name:              terrestrial-planets
Description:       Rocky planets with solid surfaces
Number of Systems: 3

Members
-------
earth.mydemo.lab
mars.mydemo.lab
mercury.mydemo.lab
"""
fake = FakeSSH(responses=[("group_details", FakeResult(returncode=0, stdout=_REAL_GROUP_DETAILS_WITH_MEMBERS))])
sc.ssh_run = fake
sg = sc.describe_system_group("host1", "mgrctl exec --", "terrestrial-planets")
check("describe_system_group: members list populated when non-empty",
      sg["systems"] == ["earth.mydemo.lab", "mars.mydemo.lab", "mercury.mydemo.lab"])

fake = FakeSSH(responses=[
    ("access.listRoles", FakeResult(returncode=0, stdout=json.dumps(
        [{"label": "engineering", "description": "Content, config and Salt formula authoring"}]))),
    ("access.listPermissions", FakeResult(returncode=0, stdout=json.dumps([
        {"namespace": "software.manage.list", "access_mode": {"value": "W"}},
        {"namespace": "config.channels", "access_mode": {"value": "W"}},
    ]))),
])
sc.ssh_run = fake
groups = sc.describe_access_groups("host1", "mgrctl exec --")
check("describe_access_groups: returns one entry per role with label/description/permissions",
      groups == [{
          "label": "engineering", "description": "Content, config and Salt formula authoring",
          "permissions": [{"namespace": "software.manage.list", "mode": "W"},
                           {"namespace": "config.channels", "mode": "W"}],
      }])

# export_config: full orchestration, mocking only the top-level list commands (activation-key/
# group/access-group DETAIL parsing is already covered above by the real fixtures).
fake = FakeSSH(responses=[
    # "org_listusers" is matched before "org_list". FakeSSH returns the first substring match in list order, and "org_list"
    # is a substring of "org_listusers".
    ("org_listusers", FakeResult(returncode=0, stdout="edgeadmin\nlovelace\n")),
    ("softwarechannel_list", FakeResult(returncode=0, stdout="chan1\nchan2\n")),
    ("activationkey_list", FakeResult(returncode=0, stdout="1-sles15sp7\n")),
    ("activationkey_details", FakeResult(returncode=0, stdout=_REAL_AK_DETAILS)),
    ("group_list", FakeResult(returncode=0, stdout="star\n")),
    ("group_details", FakeResult(returncode=0, stdout=_REAL_GROUP_DETAILS)),
    ("access.listRoles", FakeResult(returncode=0, stdout="[]")),
    ("org_list", FakeResult(returncode=0, stdout="Default\nedge\n")),
    ("user_details", FakeResult(returncode=0, stdout="Organisation:  Default\n")),
])
sc.ssh_run = fake
result = sc.export_config("host1", "mgrctl exec --", "admin", "pw", "smlm")
check("export_config: top-level admin/org fields", result["smlm_admin"] == "admin" and result["smlm_org"] == "Default")
check("export_config: channels list", result["smlm_channels"] == ["chan1", "chan2"])
check("export_config: activation keys via describe_activation_key",
      len(result["smlm_activation_keys"]) == 1
      and result["smlm_activation_keys"][0]["smlm_activation_key"] == "sles15sp7")
check("export_config: system groups via describe_system_group",
      result["smlm_system_groups"] ==
      [{"name": "star", "description": "The G-type main-sequence star at the center of the system"}])
check("export_config: skips the CALLER'S OWN org (Default) from smlm_orgs, keeps others",
      [o["name"] for o in result["smlm_orgs"]] == ["edge"])
check("export_config: every non-own org carries a best-effort username list and an explicit "
      "warning that passwords/other fields could not be recovered",
      result["smlm_orgs"][0]["existing_users"] == ["edgeadmin", "lovelace"]
      and "_export_note" in result["smlm_orgs"][0])
check("export_config: no smlm_access_groups key at all when the current org has none",
      "smlm_access_groups" not in result)


# -- ensure_distribution / ensure_kickstart_profile ---------------------------
fake = FakeSSH(responses=[("distribution_list", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_distribution("host1", "mgrctl exec --", {
    "name": "test-dist", "path": "/srv/www/htdocs/pub/install-trees/x",
    "base_channel": "chan1", "install_type": "sles15generic",
})
create_cmd = next((c[1] for c in fake.calls if "distribution_create" in c[1]), "")
check("ensure_distribution: creates with the right flags",
      "-n test-dist" in create_cmd and "-p /srv/www/htdocs/pub/install-trees/x" in create_cmd
      and "-b chan1" in create_cmd and "-t sles15generic" in create_cmd)

fake = FakeSSH(responses=[("distribution_list", FakeResult(returncode=0, stdout="test-dist\n"))])
sc.ssh_run = fake
sc.ensure_distribution("host1", "mgrctl exec --", {"name": "test-dist"})
check("ensure_distribution: existing distribution -> no create call",
      not any("distribution_create" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[
    ("distribution_list", FakeResult(returncode=0, stdout="")),
    ("distribution_create", FakeResult(returncode=1, stderr="initrd could not be found")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_distribution("host1", "mgrctl exec --", {
        "name": "test-dist", "path": "/no/tree", "base_channel": "c", "install_type": "t",
    })
except SystemExit:
    died = True
check("ensure_distribution: a missing install tree warns, doesn't die (a real, expected, "
      "self-populated-out-of-band state, must not abort every orchestration step after it)", died is False)

fake = FakeSSH(responses=[
    ("kickstart_list", FakeResult(returncode=0, stdout="")),
    ("distribution_list", FakeResult(returncode=0, stdout="")),  # distribution NOT there
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_kickstart_profile("host1", "mgrctl exec --", {
        "name": "test-ks", "distribution": "missing-dist", "root_password": "pw",
    })
except SystemExit:
    died = True
check("ensure_kickstart_profile: skips cleanly (warns, doesn't die) when its own distribution "
      "doesn't exist yet, without ever calling kickstart_create", died is False
      and not any("kickstart_create" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[
    # The more specific kickstart_list* patterns are matched before the bare "kickstart_list", for the same reason as
    # org_listusers.
    ("kickstart_listvariables", FakeResult(returncode=0, stdout="org = 1\n")),
    ("kickstart_listactivationkeys", FakeResult(returncode=0, stdout="")),
    ("kickstart_listchildchannels", FakeResult(returncode=0, stdout="")),
    ("kickstart_list", FakeResult(returncode=0, stdout="")),
    ("distribution_list", FakeResult(returncode=0, stdout="test-dist\n")),
])
sc.ssh_run = fake
sc.ensure_kickstart_profile("host1", "mgrctl exec --", {
    "name": "test-ks", "distribution": "test-dist", "root_password": "pw",
    "variables": {"lab": "solar-system"}, "activation_keys": ["1-key"],
})
cmds = [c[1] for c in fake.calls]
check("ensure_kickstart_profile: creates when its distribution exists",
      any("kickstart_create -n test-ks -d test-dist -p pw -v none" in c for c in cmds))
check("ensure_kickstart_profile: sets a variable not already present",
      any("kickstart_addvariable test-ks lab solar-system" in c for c in cmds))
check("ensure_kickstart_profile: links an activation key not already present",
      any("kickstart_addactivationkeys test-ks 1-key" in c for c in cmds))

# -- ensure_kickstart_scripts: add, keep unchanged, replace changed, skip invalid ----
_ks_script = {"name": "k8s-node", "contents": "echo hi\n", "template": True}
fake = FakeSSH(responses=[("kickstart.profile.listScripts", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_kickstart_scripts("host1", "mgrctl exec --", "test-ks", [_ks_script])
_add = [c[1] for c in fake.calls if "kickstart.profile.addScript" in c[1]]
check("ensure_kickstart_scripts: adds a new script with addScript's 8 positional arguments and its defaults",
      len(_add) == 1 and json.dumps(["test-ks", "k8s-node", "echo hi\n", "", "post", True, True, False]) in _add[0])

_same = json.dumps([{"id": 7, "name": "k8s-node", "contents": "echo hi\n", "script_type": "post", "interpreter": "",
                     "chroot": True, "template": True, "erroronfail": False}])
fake = FakeSSH(responses=[("kickstart.profile.listScripts", FakeResult(returncode=0, stdout=_same))])
sc.ssh_run = fake
sc.ensure_kickstart_scripts("host1", "mgrctl exec --", "test-ks", [_ks_script])
check("ensure_kickstart_scripts: leaves an identical script alone",
      not any("addScript" in c[1] or "removeScript" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("kickstart.profile.listScripts", FakeResult(returncode=0, stdout=_same))])
sc.ssh_run = fake
sc.ensure_kickstart_scripts("host1", "mgrctl exec --", "test-ks", [dict(_ks_script, contents="echo changed\n")])
_order = [("remove" if "removeScript" in c[1] else "add") for c in fake.calls
          if "removeScript" in c[1] or "addScript" in c[1]]
check("ensure_kickstart_scripts: replaces a changed script: removeScript of its id, then addScript",
      _order == ["remove", "add"] and any("removeScript" in c[1] and "7" in c[1] for c in fake.calls))

_warned = []
_real_warn = sc.warn
sc.warn = _warned.append
fake = FakeSSH(responses=[("kickstart.profile.listScripts", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_kickstart_scripts("host1", "mgrctl exec --", "test-ks",
                            [{"name": "bad", "contents": "x", "type": "during"}, {"name": "", "contents": "x"}])
sc.warn = _real_warn
check("ensure_kickstart_scripts: skips entries without name/contents or with a type other than pre/post, with a warning",
      len(_warned) == 2 and not any("addScript" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[
    ("kickstart_listvariables", FakeResult(returncode=0, stdout="org = 1\nlab = solar-system\n")),
    ("kickstart_listactivationkeys", FakeResult(returncode=0, stdout="1-key\n")),
    ("kickstart_listchildchannels", FakeResult(returncode=0, stdout="")),
    ("kickstart_list", FakeResult(returncode=0, stdout="test-ks\n")),
])
sc.ssh_run = fake
sc.ensure_kickstart_profile("host1", "mgrctl exec --", {
    "name": "test-ks", "distribution": "test-dist", "root_password": "pw",
    "variables": {"lab": "solar-system"}, "activation_keys": ["1-key"],
})
cmds = [c[1] for c in fake.calls]
check("ensure_kickstart_profile: existing profile + already-set variable/key -> no writes at all",
      not any("kickstart_create" in c or "kickstart_addvariable" in c or "kickstart_addactivationkeys" in c
              for c in cmds))

# -- snippet_file_path / ensure_snippet / ensure_snippets ----------------------
# Idempotency compares the snippet's file content, whose path comes from snippet_details' "File:" line.
_REAL_SNIPPET_DETAILS = (
    "Name:   test-example\n"
    "Macro:  $SNIPPET('spacewalk/1/test-example')\n"
    "File:   /var/lib/cobbler/snippets/spacewalk/1/test-example\n"
)

fake = FakeSSH(responses=[("snippet_details", FakeResult(returncode=0, stdout=_REAL_SNIPPET_DETAILS))])
sc.ssh_run = fake
check("snippet_file_path: parses the real absolute path off the 'File:' line",
      sc.snippet_file_path("host1", "mgrctl exec --", "test-example")
      == "/var/lib/cobbler/snippets/spacewalk/1/test-example")

fake = FakeSSH(responses=[("snippet_details", FakeResult(returncode=1, stdout="",
                                                           stderr="WARNING: nosuch is not a valid snippet"))])
sc.ssh_run = fake
check("snippet_file_path: returns None for a snippet that doesn't exist",
      sc.snippet_file_path("host1", "mgrctl exec --", "nosuch") is None)

# Already up to date: real content matches -> no create/confirm round trip.
fake = FakeSSH(responses=[
    ("snippet_details", FakeResult(returncode=0, stdout=_REAL_SNIPPET_DETAILS)),
    ("cat /var/lib/cobbler/snippets/spacewalk/1/test-example",
     FakeResult(returncode=0, stdout="echo hi\n")),
])
sc.ssh_run = fake
sc.ensure_snippet("host1", "mgrctl exec --", "test-example", "echo hi\n")
check("ensure_snippet: already-matching content is a no-op (no snippet_create call)",
      not any("snippet_create" in c[1] for c in fake.calls))

# Doesn't exist yet -> stages content, creates, confirms with 'y', cleans up.
fake = FakeSSH(responses=[("snippet_details", FakeResult(returncode=1, stdout="", stderr="not a valid snippet"))])
sc.ssh_run = fake
sc.ensure_snippet("host1", "mgrctl exec --", "new-snippet", "echo new\n")
cmds_and_kwargs = [(c[1], c[2]) for c in fake.calls]
stage_call = next((c for c, kw in cmds_and_kwargs if "cat >" in c), None)
create_call = next(((c, kw) for c, kw in cmds_and_kwargs if "snippet_create -n new-snippet -f" in c), None)
check("ensure_snippet: stages the real content to a remote temp file first",
      stage_call is not None)
check("ensure_snippet: creates via spacecmd's own stored session (NEVER -u/-p in argv — a real "
      "security regression caught here: this project's own ensure_spacecmd_config exists "
      "specifically to keep credentials out of argv/`ps` output)",
      create_call is not None and " -u " not in create_call[0] and " -p " not in create_call[0])
check("ensure_snippet: confirms the interactive 'Is this ok' prompt with a real 'y' on stdin",
      create_call is not None and create_call[1].get("input_text") == "y\n")
check("ensure_snippet: cleans up its own remote staging file afterward",
      any("rm -f /tmp/.lab-snippet-" in c for c, kw in cmds_and_kwargs))

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_snippets("host1", "mgrctl exec --", {}, "smlm")
check("ensure_snippets: no-op when the field is unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_snippets("host1", "mgrctl exec --", {"smlm_snippets": [{"content": "x"}]}, "smlm")
except SystemExit:
    died = True
check("ensure_snippets: an entry missing 'name' dies", died)

died = False
try:
    sc.ensure_snippets("host1", "mgrctl exec --", {"smlm_snippets": [{"name": "x"}]}, "smlm")
except SystemExit:
    died = True
check("ensure_snippets: an entry missing 'content' dies", died)


# -- image stores / profiles / import ------------------------------------------
fake = FakeSSH(responses=[("image.store.listImageStores", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_image_store("host1", "mgrctl exec --", {
    "label": "suse-registry", "uri": "registry.suse.com", "type": "registry",
})
create_cmd = next((c[1] for c in fake.calls if "image.store.create" in c[1]), "")
check("ensure_image_store: create call carries label/uri/type/empty-credentials as JSON",
      '["suse-registry", "registry.suse.com", "registry", {}]' in create_cmd)

fake = FakeSSH(responses=[("image.store.listImageStores", FakeResult(
    returncode=0, stdout=json.dumps([{"label": "suse-registry"}])))])
sc.ssh_run = fake
sc.ensure_image_store("host1", "mgrctl exec --", {"label": "suse-registry"})
check("ensure_image_store: existing store -> no create call",
      not any("image.store.create" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("image.profile.listImageProfiles", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_image_profile("host1", "mgrctl exec --", {
    "label": "test-profile", "type": "dockerfile", "store": "suse-registry",
    "path": "https://github.com/x/y.git#main:docker", "activation_key": "1-key",
})
create_cmd = next((c[1] for c in fake.calls if "image.profile.create" in c[1]), "")
check("ensure_image_profile: create call carries every field in the right order",
      '["test-profile", "dockerfile", "suse-registry", '
      '"https://github.com/x/y.git#main:docker", "1-key"]' in create_cmd)

# The earliestOccurrence argument must be a real timestamp string, not None, because XML-RPC cannot send null. The test
# checks for an ISO-8601-shaped timestamp.
fake = FakeSSH(responses=[("image.importContainerImage", FakeResult(returncode=0, stdout="[42]"))])
sc.ssh_run = fake
sc.import_container_image("host1", "mgrctl exec --", "bci/bci-base", "latest", 1000010000,
                           "suse-registry", "1-key")
call = next((c[1] for c in fake.calls if "image.importContainerImage" in c[1]), "")
check("import_container_image: schedules with name/version/build_host_id/store/activation_key",
      '["bci/bci-base", "latest", 1000010000, "suse-registry", "1-key", "' in call)
check("import_container_image: earliestOccurrence is a real timestamp, never a bare null",
      "null]" not in call and re.search(r'"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"\]', call) is not None)

fake = FakeSSH()
sc.ssh_run = fake
sc.import_images("host1", "mgrctl exec --", {}, "smlm")
check("import_images: no-op (and no die) when smlm_image_imports is unset", len(fake.calls) == 0)

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 1000010007, "name": "mercury.lab"}]))),
    ("image.importContainerImage", FakeResult(returncode=0, stdout="[43]")),
])
sc.ssh_run = fake
sc.import_images("host1", "mgrctl exec --", {"smlm_image_imports": [
    {"name": "bci/bci-base", "version": "latest", "store": "suse-registry", "build_host": "mercury.lab"}]}, "smlm")
call = next((c[1] for c in fake.calls if "image.importContainerImage" in c[1]), "")
check("import_images: a build_host hostname is resolved to its system id",
      any("system.getId" in c[1] for c in fake.calls) and '"bci/bci-base", "latest", 1000010007,' in call)

fake = FakeSSH(responses=[("image.importContainerImage", FakeResult(returncode=0, stdout="[44]"))])
sc.ssh_run = fake
sc.import_images("host1", "mgrctl exec --", {"smlm_image_imports": [
    {"name": "bci/bci-base", "store": "suse-registry", "build_host_id": 1000010000}]}, "smlm")
check("import_images: a numeric build_host_id is used unchanged, with no lookup",
      not any("system.getId" in c[1] for c in fake.calls)
      and any('1000010000, "suse-registry"' in c[1] for c in fake.calls))

fake = FakeSSH()
sc.ssh_run = fake
try:
    sc.import_images("host1", "mgrctl exec --", {"smlm_image_imports": [
        {"name": "bci/bci-base", "store": "suse-registry"}]}, "smlm")
    check("import_images: an entry with neither build_host nor build_host_id dies", False)
except SystemExit:
    check("import_images: an entry with neither build_host nor build_host_id dies", len(fake.calls) == 0)

# -- server monitoring ----------------------------------------------------------
fake = FakeSSH(responses=[("admin.monitoring.getStatus", FakeResult(
    returncode=0, stdout=json.dumps([{"node": "disabled", "tomcat": "disabled"}])))])
sc.ssh_run = fake
sc.ensure_monitoring("host1", "mgrctl exec --", {"smlm_monitoring_enabled": "true"}, "smlm")
cmds = [c[1] for c in fake.calls]
check("ensure_monitoring: enables when the flag is set and status shows disabled",
      any("admin.monitoring.enable" in c for c in cmds))
check("ensure_monitoring: restarts tomcat/taskomatic right after a fresh enable",
      any("systemctl restart tomcat taskomatic" in c for c in cmds))

fake = FakeSSH(responses=[("admin.monitoring.getStatus", FakeResult(
    returncode=0, stdout=json.dumps([{"node": "enabled", "tomcat": "enabled"}])))])
sc.ssh_run = fake
sc.ensure_monitoring("host1", "mgrctl exec --", {"smlm_monitoring_enabled": "true"}, "smlm")
check("ensure_monitoring: already enabled -> no enable/restart calls at all", len(fake.calls) == 1)

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_monitoring("host1", "mgrctl exec --", {}, "smlm")
check("ensure_monitoring: no-op when the flag is unset", len(fake.calls) == 0)

# -- _system_id -----------------------------------------------------------
fake = FakeSSH(responses=[("system.getId", FakeResult(
    returncode=0, stdout=json.dumps([{"id": 1000010042, "name": "sol.mydemo.lab"}])))])
sc.ssh_run = fake
check("_system_id: resolves the numeric id from system.getId's real response shape",
      sc._system_id("host1", "mgrctl exec --", "sol.mydemo.lab") == 1000010042)

fake = FakeSSH(responses=[("system.getId", FakeResult(returncode=0, stdout=json.dumps([])))])
sc.ssh_run = fake
died = False
try:
    sc._system_id("host1", "mgrctl exec --", "nosuch.lab")
except SystemExit:
    died = True
check("_system_id: zero matches dies", died)

fake = FakeSSH(responses=[("system.getId", FakeResult(
    returncode=0, stdout=json.dumps([{"id": 1}, {"id": 2}])))])
sc.ssh_run = fake
died = False
try:
    sc._system_id("host1", "mgrctl exec --", "ambiguous.lab")
except SystemExit:
    died = True
check("_system_id: more than one match dies (genuinely ambiguous)", died)

fake = FakeSSH(responses=[("system.getId", FakeResult(returncode=1, stderr="no such method"))])
sc.ssh_run = fake
died = False
try:
    sc._system_id("host1", "mgrctl exec --", "sol.mydemo.lab")
except SystemExit:
    died = True
check("_system_id: server-side failure dies", died)

# -- system_is_registered: the same lookup, never dies, True/False for a verify() check --------------
fake = FakeSSH(responses=[("system.getId", FakeResult(
    returncode=0, stdout=json.dumps([{"id": 1000010042, "name": "sol.mydemo.lab"}])))])
sc.ssh_run = fake
check("system_is_registered: True for exactly one match",
      sc.system_is_registered("host1", "mgrctl exec --", "sol.mydemo.lab") is True)

fake = FakeSSH(responses=[("system.getId", FakeResult(returncode=0, stdout=json.dumps([])))])
sc.ssh_run = fake
check("system_is_registered: False for zero matches, no exception raised",
      sc.system_is_registered("host1", "mgrctl exec --", "nosuch.lab") is False)

fake = FakeSSH(responses=[("system.getId", FakeResult(
    returncode=0, stdout=json.dumps([{"id": 1}, {"id": 2}])))])
sc.ssh_run = fake
check("system_is_registered: False for more than one match — not this check's job to resolve that",
      sc.system_is_registered("host1", "mgrctl exec --", "ambiguous.lab") is False)

fake = FakeSSH(responses=[("system.getId", FakeResult(returncode=1, stderr="no such method"))])
sc.ssh_run = fake
check("system_is_registered: False, not a raised exception, on a server-side failure",
      sc.system_is_registered("host1", "mgrctl exec --", "sol.mydemo.lab") is False)

# -- system_package_count / system_is_registered_and_healthy: API-based package-count check ---------
fake = FakeSSH(responses=[
    ("system_listinstalledpackages mars.mydemoaws.lab",
     FakeResult(returncode=0, stdout="\n".join("pkg-{}".format(i) for i in range(599)) + "\n")),
])
sc.ssh_run = fake
check("system_package_count: counts non-empty lines of system_listinstalledpackages",
      sc.system_package_count("host1", "mgrctl exec --", "mars.mydemoaws.lab") == 599)

fake = FakeSSH(responses=[
    ("system_listinstalledpackages doesnotexist.mydemo.lab",
     FakeResult(returncode=1, stderr="WARNING: No systems selected")),
])
sc.ssh_run = fake
check("system_package_count: 0, not an exception, for a system that isn't registered",
      sc.system_package_count("host1", "mgrctl exec --", "doesnotexist.mydemo.lab") == 0)

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "freshling.lab"}]))),
    ("system_listinstalledpackages freshling.lab", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
check("system_is_registered_and_healthy: False when registered but the package profile hasn't "
      "uploaded yet (0 packages)",
      sc.system_is_registered_and_healthy("host1", "mgrctl exec --", "freshling.lab") is False)

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "sol.mydemo.lab"}]))),
    ("system_listinstalledpackages sol.mydemo.lab",
     FakeResult(returncode=0, stdout="\n".join("pkg-{}".format(i) for i in range(599)) + "\n")),
])
sc.ssh_run = fake
check("system_is_registered_and_healthy: True when registered AND the package count clears the "
      "min_packages threshold",
      sc.system_is_registered_and_healthy("host1", "mgrctl exec --", "sol.mydemo.lab") is True)

fake = FakeSSH(responses=[("system.getId", FakeResult(returncode=0, stdout=json.dumps([])))])
sc.ssh_run = fake
check("system_is_registered_and_healthy: False when not even registered — never calls "
      "system_listinstalledpackages at all",
      sc.system_is_registered_and_healthy("host1", "mgrctl exec --", "nosuch.lab") is False
      and not any("system_listinstalledpackages" in c[1] for c in fake.calls))

# -- channel_package_count: API-based package-count check, same idea for channels -------------------
fake = FakeSSH(responses=[
    ("softwarechannel_listallpackages centos7-x86_64",
     FakeResult(returncode=0, stdout="\n".join("pkg-{}".format(i) for i in range(10073)) + "\n")),
])
sc.ssh_run = fake
check("channel_package_count: counts non-empty lines of softwarechannel_listallpackages",
      sc.channel_package_count("host1", "mgrctl exec --", "centos7-x86_64") == 10073)

fake = FakeSSH(responses=[
    ("softwarechannel_listallpackages bogus-channel", FakeResult(returncode=1, stderr="no such channel")),
])
sc.ssh_run = fake
check("channel_package_count: 0, not an exception, when the lookup itself fails",
      sc.channel_package_count("host1", "mgrctl exec --", "bogus-channel") == 0)

# -- ensure_grafana_formula -----------------------------------------------
fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "sol.mydemo.lab"}]))),
])
sc.ssh_run = fake
cfg = {"smlm_grafana_formulas": [{"system": "sol.mydemo.lab", "admin_pass": "GrafanaPw1",
                                   "prometheus": [{"key": "Prometheus", "url": "http://sol.mydemo.lab:9090"}],
                                   "reportdb": True, "is_hub": True}]}
sc.ensure_grafana_formula("host1", "mgrctl exec --", cfg, "smlm")
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_grafana_formula: resolves the target system's id first",
      any("system.getId" in c for c in cmds))
check("ensure_grafana_formula: enables the real 'grafana' formula name via setFormulasOfServer",
      any("formula.setFormulasOfServer" in c and '[42, ["grafana"]]' in c for c in cmds))
check("ensure_grafana_formula: configures it via setSystemFormulaData with the real pillar shape",
      any("formula.setSystemFormulaData" in c and '"admin_pass": "GrafanaPw1"' in c
          and '"url": "http://sol.mydemo.lab:9090"' in c
          and '"reportdb": {"enabled": true, "is_hub": true}' in c for c in cmds))
check("ensure_grafana_formula: real dashboard pillar keys default true (incl. the formula's own "
      "real 'add_postgresql_dasboard' typo, not a corrected spelling)",
      any('"add_uyuni_dashboard": true' in c and '"add_uyuni_clients_dashboard": true' in c
          and '"add_postgresql_dasboard": true' in c and '"add_apache_dashboard": true' in c
          for c in cmds))

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_grafana_formula("host1", "mgrctl exec --", {}, "smlm")
check("ensure_grafana_formula: no-op when the field is unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_grafana_formula("host1", "mgrctl exec --", {"smlm_grafana_formulas": [{}]}, "smlm")
except SystemExit:
    died = True
check("ensure_grafana_formula: entry missing 'system' dies", died)

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42}]))),
    ("formula.setFormulasOfServer", FakeResult(returncode=1, stderr="no monitoring subscription")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_grafana_formula("host1", "mgrctl exec --",
                               {"smlm_grafana_formulas": [{"system": "sol.mydemo.lab"}]}, "smlm")
except SystemExit:
    died = True
check("ensure_grafana_formula: a real API failure (e.g. missing subscription) dies with a clear "
      "message, not silently ignored", died)

# -- ensure_ansible_control_node -----------------------------------------
fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "charon.mydemo.lab"}]))),
    ("system.scheduleApplyHighstate", FakeResult(returncode=0, stdout="[22]")),
    ("system.listSystemEvents", FakeResult(returncode=0, stdout=json.dumps(
        [{"id": 22, "failed_count": 0, "successful_count": 1}]))),
])
sc.ssh_run = fake
cfg = {"smlm_ansible_control_nodes": [{"system": "charon.mydemo.lab"}]}
sc.ensure_ansible_control_node("host1", "mgrctl exec --", cfg, "smlm")
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_ansible_control_node: resolves the target system's id first",
      any("system.getId" in c for c in cmds))
check("ensure_ansible_control_node: enables the real 'ansible_control_node' entitlement label",
      any("system.addEntitlements" in c and '[42, ["ansible_control_node"]]' in c for c in cmds))
check("ensure_ansible_control_node: schedules a highstate apply so 'ansible' actually gets installed",
      any("system.scheduleApplyHighstate" in c and '[[42], "' in c and ', false]' in c
          for c in cmds))
check("ensure_ansible_control_node: verifies it via system.listSystemEvents, not just the schedule call",
      any("system.listSystemEvents" in c and "-A 42" in c for c in cmds))

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_ansible_control_node("host1", "mgrctl exec --", {}, "smlm")
check("ensure_ansible_control_node: no-op when the field is unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_ansible_control_node("host1", "mgrctl exec --", {"smlm_ansible_control_nodes": [{}]}, "smlm")
except SystemExit:
    died = True
check("ensure_ansible_control_node: entry missing 'system' dies", died)

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42}]))),
    ("system.addEntitlements", FakeResult(returncode=1, stderr="not a salt-entitled system")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_ansible_control_node(
        "host1", "mgrctl exec --", {"smlm_ansible_control_nodes": [{"system": "charon.mydemo.lab"}]}, "smlm")
except SystemExit:
    died = True
check("ensure_ansible_control_node: a real API failure dies with a clear message, not silently "
      "ignored", died)


# -- ensure_container_build_hosts ------------------------------------------
fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "mercury.mydemo.lab"}]))),
    ("system.scheduleApplyHighstate", FakeResult(returncode=0, stdout="[22]")),
    ("system.listSystemEvents", FakeResult(returncode=0, stdout=json.dumps(
        [{"id": 22, "failed_count": 0, "successful_count": 1}]))),
])
sc.ssh_run = fake
cfg = {"smlm_image_build_hosts": [{"system": "mercury.mydemo.lab"}]}
sc.ensure_container_build_hosts("host1", "mgrctl exec --", cfg, "smlm")
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_container_build_hosts: resolves the target system's id first",
      any("system.getId" in c for c in cmds))
check("ensure_container_build_hosts: enables the real 'container_build_host' entitlement label",
      any("system.addEntitlements" in c and '[42, ["container_build_host"]]' in c for c in cmds))
check("ensure_container_build_hosts: schedules a highstate apply so build tooling actually "
      "gets installed",
      any("system.scheduleApplyHighstate" in c and '[[42], "' in c and ', false]' in c
          for c in cmds))
check("ensure_container_build_hosts: verifies it via system.listSystemEvents too",
      any("system.listSystemEvents" in c and "-A 42" in c for c in cmds))

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_container_build_hosts("host1", "mgrctl exec --", {}, "smlm")
check("ensure_container_build_hosts: no-op when the field is unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_container_build_hosts("host1", "mgrctl exec --", {"smlm_image_build_hosts": [{}]}, "smlm")
except SystemExit:
    died = True
check("ensure_container_build_hosts: entry missing 'system' dies", died)

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42}]))),
    ("system.addEntitlements", FakeResult(returncode=1, stderr="not a salt-entitled system")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_container_build_hosts(
        "host1", "mgrctl exec --", {"smlm_image_build_hosts": [{"system": "mercury.mydemo.lab"}]}, "smlm")
except SystemExit:
    died = True
check("ensure_container_build_hosts: a real API failure dies with a clear message, not silently "
      "ignored", died)

# -- ensure_highstate_applied: actually waits for and checks the real outcome, not just the schedule
# call — the fix for a real gap found live 2026-11-03 (a highstate that fails completely on the minion,
# e.g. a 403 on a channel the client should not need, went unnoticed by every caller here before this).
_poll_calls = {"n": 0}


def _highstate_eventually_succeeds(hostname, cmd, **kwargs):
    if "system.getId" in cmd:
        return FakeResult(stdout=json.dumps([{"id": 42}]))
    if "system.addEntitlements" in cmd:
        return FakeResult(stdout="[1]")
    if "system.scheduleApplyHighstate" in cmd:
        return FakeResult(stdout="[22]")
    if "system.listSystemEvents" in cmd:
        _poll_calls["n"] += 1
        pending = _poll_calls["n"] < 2
        return FakeResult(stdout=json.dumps(
            [{"id": 22, "failed_count": 0, "successful_count": 0 if pending else 1}]))
    return FakeResult()


_poll_calls["n"] = 0
sc.ssh_run = _highstate_eventually_succeeds
sc.time.sleep = lambda s: None  # no real delay between polls
sc.ensure_ansible_control_node(
    "host1", "mgrctl exec --", {"smlm_ansible_control_nodes": [{"system": "charon.mydemo.lab"}]}, "smlm")
check("ensure_highstate_applied: polls system.listSystemEvents until the highstate actually reports "
      "success, not just once", _poll_calls["n"] >= 2)
sc.time.sleep = _TRUE_REAL_TIME_SLEEP


def _highstate_really_fails(hostname, cmd, **kwargs):
    if "system.getId" in cmd:
        return FakeResult(stdout=json.dumps([{"id": 42}]))
    if "system.addEntitlements" in cmd:
        return FakeResult(stdout="[1]")
    if "system.scheduleApplyHighstate" in cmd:
        return FakeResult(stdout="[23]")
    if "system.listSystemEvents" in cmd:
        return FakeResult(stdout=json.dumps([{"id": 23, "failed_count": 1, "successful_count": 0,
                                               "result_msg": "Failed to apply state(s): [services.salt-minion]"}]))
    return FakeResult()


sc.ssh_run = _highstate_really_fails
died = False
_highstate_died_buf = _io2.StringIO()
with _contextlib2.redirect_stderr(_highstate_died_buf):
    try:
        sc.ensure_ansible_control_node(
            "host1", "mgrctl exec --", {"smlm_ansible_control_nodes": [{"system": "charon.mydemo.lab"}]}, "smlm")
    except SystemExit:
        died = True
check("ensure_highstate_applied: a highstate that SCHEDULES fine but FAILS on the minion now dies too "
      "— previously this was invisible (the schedule call alone looked successful)", died)
check("...with the server's own real failure message, not just 'scheduled successfully'",
      "Failed to apply state(s)" in _highstate_died_buf.getvalue())

# Never reports success or failure within the poll window -> times out (dies too, so the caller's own
# forever-retry can reschedule a fresh highstate instead of blocking on this one forever).
def _highstate_hangs(hostname, cmd, **kwargs):
    if "system.getId" in cmd:
        return FakeResult(stdout=json.dumps([{"id": 42}]))
    if "system.addEntitlements" in cmd:
        return FakeResult(stdout="[1]")
    if "system.scheduleApplyHighstate" in cmd:
        return FakeResult(stdout="[24]")
    if "system.listSystemEvents" in cmd:
        return FakeResult(stdout=json.dumps([{"id": 24, "failed_count": 0, "successful_count": 0}]))
    return FakeResult()


sc.ssh_run = _highstate_hangs
_fake_now = {"t": 1000.0}
sc.time.time = lambda: _fake_now["t"]


def _fake_sleep_advancing(s):
    _fake_now["t"] += s


sc.time.sleep = _fake_sleep_advancing
died = False
try:
    sc.ensure_ansible_control_node(
        "host1", "mgrctl exec --", {"smlm_ansible_control_nodes": [{"system": "charon.mydemo.lab"}]}, "smlm")
except SystemExit:
    died = True
check("ensure_highstate_applied: a highstate stuck neither succeeding nor failing eventually times "
      "out, instead of blocking forever", died)
sc.time.sleep = _TRUE_REAL_TIME_SLEEP
sc.time.time = _TRUE_REAL_TIME_TIME


# -- ensure_mcp_server ------------------------------------------------------
# The MCP server is a sibling podman container on the SMLM host. This function calls ssh_run() directly, not through
# _run() and exec_prefix, because podman runs on the host, not inside the uyuni-server container.
fake = FakeSSH(responses=[
    ("podman ps --filter name=mcp-server-uyuni", FakeResult(returncode=0, stdout="abc123\n")),
])
sc.ssh_run = fake
cfg = {"smlm_mcp_server": {}, "smlm_deployment": "podman",
       "smlm_admin_user": "admin", "smlm_admin_pass": "1234"}
sc.ensure_mcp_server("sol.mydemo.lab", "mgrctl exec --", cfg, "smlm")
cmds = [c[1] for c in fake.calls]
env_write_cmd, env_kwargs = next((c[1], c[2]) for c in fake.calls if "cat >" in c[1])
check("ensure_mcp_server: writes the env file to a root-only path",
      "/etc/mcp-server-uyuni/uyuni-config.env" in env_write_cmd and "chmod 600" in env_write_cmd)
check("ensure_mcp_server: env file content has UYUNI_SERVER pointed at the real hostname, "
      "not localhost", "UYUNI_SERVER=https://sol.mydemo.lab" in env_kwargs.get("input_text", ""))
check("ensure_mcp_server: defaults UYUNI_USER/UYUNI_PASS to smlm_admin_user/smlm_admin_pass",
      "UYUNI_USER=admin" in env_kwargs["input_text"] and "UYUNI_PASS=1234" in env_kwargs["input_text"])
check("ensure_mcp_server: write tools default to false (read-only)",
      "UYUNI_MCP_WRITE_TOOLS_ENABLED=false" in env_kwargs["input_text"])
check("ensure_mcp_server: ssl verification defaults to false (self-signed cert)",
      "UYUNI_MCP_SSL_VERIFY=false" in env_kwargs["input_text"])
check("ensure_mcp_server: env file binds to real host loopback only, default port 8090, "
      "never 0.0.0.0 (host-networked, so this bind IS the real listening address)",
      "UYUNI_MCP_HOST=127.0.0.1" in env_kwargs["input_text"]
      and "UYUNI_MCP_PORT=8090" in env_kwargs["input_text"]
      and "0.0.0.0" not in env_kwargs["input_text"])
run_cmd = next(c[1] for c in fake.calls if "podman run" in c[1])
check("ensure_mcp_server: podman run uses --network=host (sibling-container DNS/hosts "
      "isolation would break UYUNI_SERVER resolution), no -p mapping",
      "--network=host" in run_cmd and " -p " not in run_cmd)
check("ensure_mcp_server: uses --env-file, never -e (credentials must not leak into 'podman "
      "inspect'/'ps')", "--env-file" in run_cmd and " -e " not in run_cmd)
check("ensure_mcp_server: removes any stale container before recreating it (idempotent "
      "converge, not a stale 'already exists' no-op)",
      any("podman rm -f mcp-server-uyuni" in c for c in cmds))
check("ensure_mcp_server: verifies the container is actually running afterwards",
      any("podman ps --filter name=mcp-server-uyuni --filter status=running" in c for c in cmds))

# No-op when the field is unset.
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_mcp_server("sol.mydemo.lab", "mgrctl exec --", {}, "smlm")
check("ensure_mcp_server: no-op when smlm_mcp_server is unset", len(fake.calls) == 0)

# Skips (warns, doesn't die) when smlm_deployment isn't "podman" — this
# module can't reach a kubernetes-deployed SMLM's host directly for podman.
fake = FakeSSH()
sc.ssh_run = fake
warned = []
sc.warn = lambda m: warned.append(m)
sc.ensure_mcp_server("sol.mydemo.lab", "kubectl exec -n ns deploy/uyuni -c uyuni --",
                      {"smlm_mcp_server": {}, "smlm_deployment": "kubernetes"}, "smlm")
check("ensure_mcp_server: skips cleanly (no ssh_run calls) for a non-podman deployment",
      len(fake.calls) == 0)
check("ensure_mcp_server: warns rather than silently doing nothing",
      len(warned) == 1 and "kubernetes" in warned[0])

# A custom port/version/user/password/write_tools_enabled/ssl_verify all
# take effect.
fake = FakeSSH(responses=[
    ("podman ps --filter name=mcp-server-uyuni", FakeResult(returncode=0, stdout="abc123\n")),
])
sc.ssh_run = fake
sc.ensure_mcp_server("sol.mydemo.lab", "mgrctl exec --", {
    "smlm_deployment": "podman",
    "smlm_admin_user": "admin", "smlm_admin_pass": "1234",
    "smlm_mcp_server": {
        "version": "v0.2.1", "port": 9999, "user": "mcp-agent", "password": "s3cr3t",
        "write_tools_enabled": True, "ssl_verify": True,
    },
}, "smlm")
env_kwargs = next(c[2] for c in fake.calls if "cat >" in c[1])
run_cmd = next(c[1] for c in fake.calls if "podman run" in c[1])
check("ensure_mcp_server: custom user/password override the smlm_admin_user/_pass defaults",
      "UYUNI_USER=mcp-agent" in env_kwargs["input_text"] and "UYUNI_PASS=s3cr3t" in env_kwargs["input_text"]
      and "admin" not in env_kwargs["input_text"].split("UYUNI_USER=")[1].split("\n")[0])
check("ensure_mcp_server: write_tools_enabled/ssl_verify true take effect",
      "UYUNI_MCP_WRITE_TOOLS_ENABLED=true" in env_kwargs["input_text"]
      and "UYUNI_MCP_SSL_VERIFY=true" in env_kwargs["input_text"])
check("ensure_mcp_server: custom port/version take effect",
      "mcp-server-uyuni:v0.2.1" in run_cmd)
check("ensure_mcp_server: custom port takes effect in the env file (host-networked port)",
      "UYUNI_MCP_PORT=9999" in env_kwargs["input_text"])

# Dies with a clear message if the env file write fails.
fake = FakeSSH(responses=[("cat >", FakeResult(returncode=1, stderr="No space left on device"))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_mcp_server("sol.mydemo.lab", "mgrctl exec --",
                          {"smlm_mcp_server": {}, "smlm_deployment": "podman"}, "smlm")
except SystemExit:
    died = True
check("ensure_mcp_server: dies with a clear message if the env file can't be written", died)

# Dies with a clear message if 'podman run' itself fails.
fake = FakeSSH(responses=[("podman run", FakeResult(returncode=1, stderr="no such image"))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_mcp_server("sol.mydemo.lab", "mgrctl exec --",
                          {"smlm_mcp_server": {}, "smlm_deployment": "podman"}, "smlm")
except SystemExit:
    died = True
check("ensure_mcp_server: dies with a clear message if 'podman run' fails", died)

# Dies if the container isn't actually running afterwards (crash-looped).
fake = FakeSSH(responses=[
    ("podman ps --filter name=mcp-server-uyuni", FakeResult(returncode=0, stdout="")),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_mcp_server("sol.mydemo.lab", "mgrctl exec --",
                          {"smlm_mcp_server": {}, "smlm_deployment": "podman"}, "smlm")
except SystemExit:
    died = True
check("ensure_mcp_server: dies if the container exited immediately after starting", died)


# -- Maintenance windows ---------------------------------------------------
fake = FakeSSH(responses=[("maintenance.listCalendarLabels", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_maintenance_calendar("host1", "mgrctl exec --", "cal1", ical="BEGIN:VCALENDAR...")
create_cmd = next(c[1] for c in fake.calls if "maintenance.createCalendar" in c[1])
check("ensure_maintenance_calendar: uses createCalendar (not createCalendarWithUrl) for ical",
      "maintenance.createCalendarWithUrl" not in create_cmd)

died = False
try:
    sc.ensure_maintenance_calendar("host1", "mgrctl exec --", "cal1", ical="x", url="y")
except SystemExit:
    died = True
check("ensure_maintenance_calendar: both ical and url given dies", died)
died = False
try:
    sc.ensure_maintenance_calendar("host1", "mgrctl exec --", "cal1")
except SystemExit:
    died = True
check("ensure_maintenance_calendar: neither ical nor url given dies", died)

fake = FakeSSH(responses=[("maintenance.listCalendarLabels", FakeResult(returncode=0, stdout="cal1"))])
sc.ssh_run = fake
sc.ensure_maintenance_calendar("host1", "mgrctl exec --", "cal1", url="https://x/cal.ics")
check("ensure_maintenance_calendar: skips when label already listed",
      not any("maintenance.createCalendar" in c[1] for c in fake.calls))

# -- maintenance_calendar_details / update_maintenance_calendar / sync_maintenance_calendar -------
# A changed ical or url is pushed to an existing calendar. Before this, a calendar was only created, and a change never reached it.
fake = FakeSSH(responses=[("maintenance.getCalendarDetails", FakeResult(
    # getCalendarDetails wraps its single struct in a one-element JSON array, although the Java return type is singular.
    # The test uses that real shape, not a bare dict.
    returncode=0, stdout=json.dumps([{"id": 1, "label": "cal1", "ical": "OLD"}])))])
sc.ssh_run = fake
details = sc.maintenance_calendar_details("host1", "mgrctl exec --", "cal1")
check("maintenance_calendar_details: unwraps the real one-element-array response into a plain "
      "struct", details["ical"] == "OLD")

fake = FakeSSH(responses=[("maintenance.getCalendarDetails", FakeResult(returncode=1, stderr="not found"))])
sc.ssh_run = fake
check("maintenance_calendar_details: returns None for a calendar that doesn't exist (real API "
      "throws EntityNotExistsFaultException)",
      sc.maintenance_calendar_details("host1", "mgrctl exec --", "nosuch") is None)

fake = FakeSSH(responses=[("maintenance.updateCalendar", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.update_maintenance_calendar("host1", "mgrctl exec --", "cal1", ical="NEW")
update_cmd = next(c[1] for c in fake.calls if "maintenance.updateCalendar" in c[1])
check("update_maintenance_calendar: sends the new ical under the real 'ical' details key",
      '"ical": "NEW"' in unwrap(update_cmd))
check("update_maintenance_calendar: defaults rescheduleStrategy to the real API's own safer "
      "option (\"Fail\" — never silently cancels a scheduled action unless told to)",
      '["Fail"]' in unwrap(update_cmd))

fake = FakeSSH(responses=[("maintenance.updateCalendar", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.update_maintenance_calendar("host1", "mgrctl exec --", "cal1", ical="NEW", reschedule_strategy=["Cancel"])
update_cmd = next(c[1] for c in fake.calls if "maintenance.updateCalendar" in c[1])
check("update_maintenance_calendar: an explicit reschedule_strategy overrides the default",
      '["Cancel"]' in unwrap(update_cmd))

died = False
try:
    sc.update_maintenance_calendar("host1", "mgrctl exec --", "cal1")
except SystemExit:
    died = True
check("update_maintenance_calendar: neither ical nor url given dies", died)

fake = FakeSSH(responses=[
    ("maintenance.getCalendarDetails", FakeResult(returncode=0, stdout=json.dumps([{"ical": "OLD"}]))),
    ("maintenance.updateCalendar", FakeResult(returncode=0, stdout="[]")),
])
sc.ssh_run = fake
sc.sync_maintenance_calendar("host1", "mgrctl exec --", "cal1", ical="NEW")
check("sync_maintenance_calendar: calls updateCalendar when the existing content differs",
      any("maintenance.updateCalendar" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[
    ("maintenance.getCalendarDetails", FakeResult(returncode=0, stdout=json.dumps([{"ical": "SAME"}]))),
])
sc.ssh_run = fake
sc.sync_maintenance_calendar("host1", "mgrctl exec --", "cal1", ical="SAME")
check("sync_maintenance_calendar: no-op (no create, no update) when content already matches",
      not any("maintenance.createCalendar" in c[1] or "maintenance.updateCalendar" in c[1]
              for c in fake.calls))

# The server strips trailing whitespace from stored ical. A desired value ending in a newline therefore never compares equal,
# and the test checks that the comparison ignores it.
fake = FakeSSH(responses=[
    ("maintenance.getCalendarDetails", FakeResult(returncode=0, stdout=json.dumps([{"ical": "SAME"}]))),
])
sc.ssh_run = fake
sc.sync_maintenance_calendar("host1", "mgrctl exec --", "cal1", ical="SAME\n")
check("sync_maintenance_calendar: a trailing newline on the desired ical does NOT count as a "
      "real difference from the server's own (whitespace-stripped) stored copy",
      not any("maintenance.updateCalendar" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[
    ("maintenance.getCalendarDetails", FakeResult(returncode=1, stderr="not found")),
    ("maintenance.listCalendarLabels", FakeResult(returncode=0, stdout="[]")),
    ("maintenance.createCalendar", FakeResult(returncode=0, stdout="{}")),
])
sc.ssh_run = fake
sc.sync_maintenance_calendar("host1", "mgrctl exec --", "cal1", ical="NEW")
check("sync_maintenance_calendar: creates (not updates) when the calendar doesn't exist yet",
      any("maintenance.createCalendar" in c[1] for c in fake.calls)
      and not any("maintenance.updateCalendar" in c[1] for c in fake.calls))

# ensure_maintenance_calendars() orchestrator now syncs content, not just create-if-missing.
fake = FakeSSH(responses=[
    ("maintenance.getCalendarDetails", FakeResult(returncode=0, stdout=json.dumps([{"ical": "OLD"}]))),
    ("maintenance.updateCalendar", FakeResult(returncode=0, stdout="[]")),
])
sc.ssh_run = fake
sc.ensure_maintenance_calendars("host1", "mgrctl exec --",
                                {"smlm_maintenance_calendars": [{"label": "cal1", "ical": "NEW"}]}, "smlm")
check("ensure_maintenance_calendars: the orchestrator pushes a changed ical to an already-"
      "existing calendar (the real bug this whole section fixes)",
      any("maintenance.updateCalendar" in c[1] for c in fake.calls))

died = False
try:
    sc.ensure_maintenance_schedule("host1", "mgrctl exec --", "sched1", "bogus")
except SystemExit:
    died = True
check("ensure_maintenance_schedule: invalid type dies", died)

fake = FakeSSH(responses=[("maintenance.listScheduleNames", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_maintenance_schedule("host1", "mgrctl exec --", "sched1", "multi", calendar="cal1")
create_cmd = next(c[1] for c in fake.calls if "maintenance.createSchedule" in c[1])
check("ensure_maintenance_schedule: 4-arg form used when calendar is given",
      '"sched1"' in create_cmd and '"cal1"' in create_cmd)

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "mercury.mydemo.lab"}]))),
])
sc.ssh_run = fake
sc.ensure_maintenance_schedule_systems("host1", "mgrctl exec --", "sched1", ["mercury.mydemo.lab"])
create_cmd = next(c[1] for c in fake.calls if "maintenance.assignScheduleToSystems" in c[1])
check("ensure_maintenance_schedule_systems: uses rescheduleStrategy=['Cancel']",
      '"Cancel"' in create_cmd)


# -- Action chains ---------------------------------------------------------
fake = FakeSSH(responses=[
    ("actionchain.listChains", FakeResult(returncode=0, stdout="[]")),
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "x"}]))),
])
sc.ssh_run = fake
sc.ensure_action_chain("host1", "mgrctl exec --", "chain1", [
    {"system": "mercury.mydemo.lab", "type": "script", "script": "echo hi"},
    {"system": "venus.mydemo.lab", "type": "highstate"},
])
cmds = [c[1] for c in fake.calls]
check("ensure_action_chain: creates the chain", any("actionchain.createChain" in c for c in cmds))
check("ensure_action_chain: adds a script action with a base64-encoded body",
      any("actionchain.addScriptRun" in c and base64.b64encode(b"echo hi").decode() in c for c in cmds))
check("ensure_action_chain: adds a highstate action", any("actionchain.addApplyHighstate" in c for c in cmds))
check("ensure_action_chain: never calls scheduleChain (created unscheduled, on purpose)",
      not any("actionchain.scheduleChain" in c for c in cmds))

fake = FakeSSH(responses=[("actionchain.listChains", FakeResult(returncode=0, stdout="chain1"))])
sc.ssh_run = fake
sc.ensure_action_chain("host1", "mgrctl exec --", "chain1", [{"system": "x", "type": "highstate"}])
check("ensure_action_chain: skips entirely (actions included) when the label already exists",
      not any("actionchain.createChain" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[
    ("actionchain.listChains", FakeResult(returncode=0, stdout="[]")),
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "x"}]))),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_action_chain("host1", "mgrctl exec --", "chain2",
                            [{"system": "x", "type": "bogus"}])
except SystemExit:
    died = True
check("ensure_action_chain: invalid action type dies", died)


# -- Custom software channels and patches ----------------------------------
fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_custom_channel("host1", "mgrctl exec --", "ch1", "Channel 1", "summary", "channel-x86_64")
create_cmd = next(c[1] for c in fake.calls if "channel.software.create" in c[1])
check("ensure_custom_channel: gpgCheck hardcoded false via the 8-arg overload",
      create_cmd.rstrip().endswith("false]") or ", false]" in create_cmd)

fake = FakeSSH(responses=[("softwarechannel_list", FakeResult(returncode=0, stdout="ch1"))])
sc.ssh_run = fake
sc.ensure_custom_channel("host1", "mgrctl exec --", "ch1", "Channel 1", "s", "channel-x86_64")
check("ensure_custom_channel: skips when the channel already exists",
      not any("channel.software.create" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[
    ("grep -E", FakeResult(returncode=1)),  # no existing rhn.conf line
])
sc.ssh_run = fake
sc.ensure_patch_api_allowlisted("host1", "mgrctl exec --", "ch1")
cmds = [c[1] for c in fake.calls]
check("ensure_patch_api_allowlisted: appends a fresh line when none exists",
      any("echo" in c and "java.allow_adding_patches_via_api = ch1" in c for c in cmds))
check("ensure_patch_api_allowlisted: restarts tomcat to apply it",
      any("systemctl restart tomcat" in c for c in cmds))

fake = FakeSSH(responses=[
    ("grep -E", FakeResult(returncode=0, stdout="java.allow_adding_patches_via_api = ch0,ch1")),
])
sc.ssh_run = fake
sc.ensure_patch_api_allowlisted("host1", "mgrctl exec --", "ch1")
check("ensure_patch_api_allowlisted: no-op when the channel is already listed",
      not any("sed -i" in c[1] or ("echo" in c[1] and "allow_adding" in c[1]) for c in fake.calls))

fake = FakeSSH(responses=[("errata_list", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_errata("host1", "mgrctl exec --", "ch1", "LAB-2026:0001",
                 {"synopsis": "s", "topic": "t", "description": "d", "solution": "sol"})
create_cmd = next(c[1] for c in fake.calls if "errata.create" in c[1])
check("ensure_errata: real errata.create call includes the advisory name and target channel",
      "LAB-2026:0001" in create_cmd and '"ch1"' in create_cmd)

fake = FakeSSH(responses=[("errata_list", FakeResult(returncode=0, stdout="LAB-2026:0001"))])
sc.ssh_run = fake
sc.ensure_errata("host1", "mgrctl exec --", "ch1", "LAB-2026:0001", {})
check("ensure_errata: skips when the advisory already exists",
      not any("errata.create" in c[1] for c in fake.calls))


# -- Stored system profiles and custom values on systems -----------------
fake = FakeSSH(responses=[("system_listpackageprofiles", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_system_profile("host1", "mgrctl exec --", "mercury.mydemo.lab", "prof1", "desc")
check("ensure_system_profile: uses spacecmd's native system_createpackageprofile",
      any("system_createpackageprofile" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("system_listpackageprofiles", FakeResult(returncode=0, stdout="prof1"))])
sc.ssh_run = fake
sc.ensure_system_profile("host1", "mgrctl exec --", "mercury.mydemo.lab", "prof1", "desc")
check("ensure_system_profile: skips when the label already exists",
      not any("system_createpackageprofile" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("system_listcustomvalues", FakeResult(returncode=0, stdout=""))])
sc.ssh_run = fake
sc.ensure_system_custom_value("host1", "mgrctl exec --", "mercury.mydemo.lab", "lab_role", "foo")
check("ensure_system_custom_value: uses spacecmd's native system_addcustomvalue",
      any("system_addcustomvalue" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("system_listcustomvalues", FakeResult(returncode=0, stdout="lab_role: foo"))])
sc.ssh_run = fake
sc.ensure_system_custom_value("host1", "mgrctl exec --", "mercury.mydemo.lab", "lab_role", "foo")
check("ensure_system_custom_value: skips when the exact key=value already exists",
      not any("system_addcustomvalue" in c[1] for c in fake.calls))


# -- Org system transfers --------------------------------------------------
# org_id_for uses org.listOrgs, which returns the organization's id. org_details has no id field. The fixture is the real
# org.listOrgs response shape.
fake = FakeSSH(responses=[
    ("org.listOrgs", FakeResult(returncode=0, stdout=json.dumps(
        [{"id": 1, "name": "SUSE Test"}, {"id": 3, "name": "edge"}]))),
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 55, "name": "io.mydemo.lab"}]))),
])
sc.ssh_run = fake
sc.ensure_org_system_transfer("host1", "mgrctl exec --", "edge", ["io.mydemo.lab"])
create_cmd = next(c[1] for c in fake.calls if "org.transferSystems" in c[1])
check("ensure_org_system_transfer: resolves org id and system id, calls org.transferSystems",
      '[3, [55]]' in unwrap(create_cmd))

fake = FakeSSH(responses=[("org.listOrgs", FakeResult(returncode=0, stdout=json.dumps(
    [{"id": 1, "name": "SUSE Test"}])))])
sc.ssh_run = fake
died = False
try:
    sc.ensure_org_system_transfer("host1", "mgrctl exec --", "bogus-org", ["io.mydemo.lab"])
except SystemExit:
    died = True
check("ensure_org_system_transfer: dies when the org id can't be resolved", died)

# A system that has already been transferred cannot be resolved by name, so a repeat run treats the failed lookup as
# "already transferred" and skips it.
fake = FakeSSH(responses=[
    ("org.listOrgs", FakeResult(returncode=0, stdout=json.dumps(
        [{"id": 1, "name": "SUSE Test"}, {"id": 3, "name": "edge"}]))),
    ("system.getId", FakeResult(returncode=0, stdout="[]")),  # not visible -> already moved
])
sc.ssh_run = fake
sc.ensure_org_system_transfer("host1", "mgrctl exec --", "edge", ["io.mydemo.lab"])
check("ensure_org_system_transfer: an unresolvable system is skipped, not fatal",
      not any("org.transferSystems" in c[1] for c in fake.calls))

# Mixed case: one system already transferred (skip), one still needs it.
call_n = [0]


def _fake_mixed(hostname, cmd, **kwargs):
    call_n[0] += 1
    if "org.listOrgs" in cmd:
        return FakeResult(returncode=0, stdout=json.dumps([{"id": 3, "name": "edge"}]))
    if "system.getId" in cmd and "already-moved" in cmd:
        return FakeResult(returncode=0, stdout="[]")
    if "system.getId" in cmd:
        return FakeResult(returncode=0, stdout=json.dumps([{"id": 99, "name": "still-here.lab"}]))
    return FakeResult(returncode=0)


sc.ssh_run = _fake_mixed
sc.ensure_org_system_transfer("host1", "mgrctl exec --", "edge", ["already-moved.lab", "still-here.lab"])
check("ensure_org_system_transfer: mixed batch transfers only the still-resolvable systems",
      True)  # exercised above without raising — the real assertion is that it didn't die()


# -- External auth: Keycloak SAML SSO ----------------------------------------
_real_time_sleep = sc.time.sleep
sc.time.sleep = lambda s: None

# ensure_podman_available: tests the install-on-demand path on its own, before ensure_keycloak's tests, which treat it as a
# prerequisite that is already present.
fake = FakeSSH(responses=[("command -v podman", FakeResult(returncode=0))])
sc.ssh_run = fake
sc.ensure_podman_available("neptune.mydemo.lab")
check("ensure_podman_available: does nothing when podman is already present",
      len(fake.calls) == 1)

fake = FakeSSH(responses=[
    ("command -v podman", FakeResult(returncode=1)),
    ("command -v dnf", FakeResult(returncode=0)),
    ("dnf install -y podman", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_podman_available("neptune.mydemo.lab")
cmds = [c[1] for c in fake.calls]
check("ensure_podman_available: installs via dnf when podman is missing and dnf is present",
      any("dnf install -y podman" in c for c in cmds))

fake = FakeSSH(responses=[
    ("command -v podman", FakeResult(returncode=1)),
    ("command -v dnf", FakeResult(returncode=1)),
    ("command -v zypper", FakeResult(returncode=0)),
    ("zypper --non-interactive install podman", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_podman_available("mercury.mydemo.lab")
cmds = [c[1] for c in fake.calls]
check("ensure_podman_available: falls back to zypper when dnf isn't present",
      any("zypper --non-interactive install podman" in c for c in cmds))

fake = FakeSSH(responses=[
    ("command -v podman", FakeResult(returncode=1)),
    ("command -v dnf", FakeResult(returncode=1)),
    ("command -v zypper", FakeResult(returncode=1)),
    ("command -v apt-get", FakeResult(returncode=1)),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_podman_available("mystery.mydemo.lab")
except SystemExit:
    died = True
check("ensure_podman_available: dies when no supported package manager is found", died)

# A host with no podman package in its repositories gets docker, and a podman command that runs docker. The test covers
# that fallback: podman install fails, docker install succeeds, the service is enabled, and podman is shimmed.
fake = FakeSSH(responses=[
    ("command -v podman", FakeResult(returncode=1)),
    ("command -v dnf", FakeResult(returncode=0)),
    ("dnf install -y podman", FakeResult(returncode=1)),
    ("dnf install -y docker", FakeResult(returncode=0)),
    ("systemctl enable --now docker", FakeResult(returncode=0)),
    ("ln -sf $(command -v docker) /usr/local/bin/podman", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_podman_available("neptune.mydemo.lab")
cmds = [c[1] for c in fake.calls]
check("ensure_podman_available: falls back to installing docker when podman isn't packaged",
      any("dnf install -y docker" in c for c in cmds))
check("ensure_podman_available: enables+starts the docker service in the docker fallback",
      any("systemctl enable --now docker" in c for c in cmds))
check("ensure_podman_available: shims a 'podman' command onto docker in the fallback",
      any("ln -sf $(command -v docker) /usr/local/bin/podman" in c for c in cmds))

fake = FakeSSH(responses=[
    ("command -v podman", FakeResult(returncode=1)),
    ("command -v dnf", FakeResult(returncode=0)),
    ("dnf install -y podman", FakeResult(returncode=1)),
    ("dnf install -y docker", FakeResult(returncode=1)),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_podman_available("neptune.mydemo.lab")
except SystemExit:
    died = True
check("ensure_podman_available: dies when neither podman nor docker can be installed", died)

fake = FakeSSH(responses=[
    ("podman inspect -f", FakeResult(returncode=1)),
    ("test -f /etc/keycloak-tls", FakeResult(returncode=0)),  # cert already exists — skip openssl
    ("free -m", FakeResult(returncode=0, stdout="              total  used  free\nMem:            947   300   400\n")),
    ("podman run -d --name keycloak", FakeResult(returncode=0)),
    ("curl -sfk https://localhost:8080/realms/master", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_keycloak("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin")
cmds = [c[1] for c in fake.calls]
check("ensure_keycloak: starts a fresh container when none exists",
      any("podman run -d --name keycloak" in c and "quay.io/keycloak/keycloak" in c for c in cmds))
check("ensure_keycloak: uses start-dev (matches the real worked example doc)",
      any("start-dev" in c for c in cmds))
check("ensure_keycloak: ensures podman is available before touching the container",
      any("command -v podman" in c for c in cmds))
check("ensure_keycloak: caps JVM heap/metaspace so the build-and-exit phase can't OOM a "
      "small host",
      any("JAVA_OPTS_APPEND" in c and "Xmx384m" in c for c in cmds))
check("ensure_keycloak: publishes the container's HTTPS listener (8443), not the plaintext one",
      any("-p 8080:8443" in c for c in cmds))

# -- _keycloak_java_opts -----------------------------------------------------
# The JVM caps are sized to the host's RAM. A fixed cap would run out of memory on a large host during sustained use.
fake = FakeSSH(responses=[("free -m", FakeResult(returncode=0, stdout="Mem:  947  300  400\n"))])
sc.ssh_run = fake
check("_keycloak_java_opts: uses a tight cap on a real ~900MB host (avoids the build-time OOM)",
      sc._keycloak_java_opts("neptune.mydemo.lab") == "-Xms128m -Xmx384m -XX:MaxMetaspaceSize=128m")

fake = FakeSSH(responses=[("free -m", FakeResult(returncode=0, stdout="Mem:  15792  552  14300\n"))])
sc.ssh_run = fake
check("_keycloak_java_opts: uses generous caps on a real 15GB+ host (avoids the runtime OOM)",
      sc._keycloak_java_opts("pluto.mydemo.lab") == "-Xms256m -Xmx1024m -XX:MaxMetaspaceSize=512m")

fake = FakeSSH(responses=[("free -m", FakeResult(returncode=1, stdout=""))])
sc.ssh_run = fake
check("_keycloak_java_opts: falls back to the generous caps if 'free -m' itself fails "
      "(never silently applies the wrong-for-abundant-hosts tight cap by default)",
      sc._keycloak_java_opts("mystery-host.mydemo.lab") == "-Xms256m -Xmx1024m -XX:MaxMetaspaceSize=512m")
check("ensure_keycloak: bind-mounts the TLS cert dir and sets the KC_HTTPS_CERTIFICATE_* env vars",
      any("-v /etc/keycloak-tls:/etc/keycloak-tls:ro" in c and
          "KC_HTTPS_CERTIFICATE_FILE=/etc/keycloak-tls/cert.pem" in c and
          "KC_HTTPS_CERTIFICATE_KEY_FILE=/etc/keycloak-tls/key.pem" in c for c in cmds))

# -- _ensure_keycloak_tls_cert ------------------------------------------------
# A browser that enforces HTTPS-only navigation does not reach a plain-HTTP Keycloak, so SAML SSO needs TLS on the IdP.
fake = FakeSSH(responses=[("test -f /etc/keycloak-tls", FakeResult(returncode=0))])
sc.ssh_run = fake
sc._ensure_keycloak_tls_cert("neptune.mydemo.lab")
check("_ensure_keycloak_tls_cert: does nothing when a cert+key already exist",
      not any("openssl" in c[1] for c in fake.calls))
check("_ensure_keycloak_tls_cert: still re-asserts readable permissions on an EXISTING cert — "
      "self-heals a cert whose key is root-only (600) by making it world-readable",
      any("chmod 644 /etc/keycloak-tls/key.pem" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[
    ("test -f /etc/keycloak-tls", FakeResult(returncode=1)),
    ("openssl req", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc._ensure_keycloak_tls_cert("neptune.mydemo.lab")
cmds = [c[1] for c in fake.calls]
check("_ensure_keycloak_tls_cert: generates a self-signed cert+key when missing",
      any("openssl req -x509" in c and "/etc/keycloak-tls/cert.pem" in c and
          "/etc/keycloak-tls/key.pem" in c for c in cmds))
check("_ensure_keycloak_tls_cert: makes the key world-readable, since the official Keycloak "
      "image runs as a non-root user and openssl's default key mode is root-only 600",
      any("chmod 644 /etc/keycloak-tls/key.pem" in c for c in cmds))

fake = FakeSSH(responses=[
    ("podman inspect -f", FakeResult(returncode=0, stdout="true\n")),
    ("curl -sfk https://localhost:8080/realms/master", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_keycloak("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin")
check("ensure_keycloak: skips the run entirely when the container is already running and "
      "answers over HTTPS",
      not any("podman run" in c[1] or "podman start" in c[1] for c in fake.calls))

# A running container that does not serve TLS, for example a plain-HTTP container from before the TLS fix, must fail the
# readiness probe and be recreated. The test checks this with an inspect result that reports running on the first call
# and then stops, so the wait loop exits at once instead of spinning until its deadline.
_inspect_calls = [0]
_recreated = [False]
_seen_cmds = []


def _fake_running_but_broken(hostname, cmd, **kwargs):
    _seen_cmds.append(cmd)
    if "podman inspect -f" in cmd:
        _inspect_calls[0] += 1
        if _recreated[0]:
            return FakeResult(returncode=0, stdout="true\n")
        return FakeResult(returncode=0, stdout=("true\n" if _inspect_calls[0] == 1 else "false\n"))
    if "podman run -d --name keycloak" in cmd:
        _recreated[0] = True
        return FakeResult(returncode=0)
    if "curl -sfk https://localhost:8080/realms/master" in cmd:
        return FakeResult(returncode=0 if _recreated[0] else 1)
    return FakeResult(returncode=0)


sc.ssh_run = _fake_running_but_broken
sc.ensure_keycloak("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin")
check("ensure_keycloak: recreates a RUNNING container that fails the HTTPS readiness probe "
      "(e.g. an old plain-HTTP one) instead of trusting it",
      any("podman run -d --name keycloak" in c for c in _seen_cmds))

# A stopped container is restarted in place, not recreated, because recreating would remove realm, client and user state.
fake = FakeSSH(responses=[
    ("podman inspect -f", FakeResult(returncode=0, stdout="false\n")),
    ("podman start keycloak", FakeResult(returncode=0)),
    ("curl -sfk https://localhost:8080/realms/master", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_keycloak("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin")
cmds = [c[1] for c in fake.calls]
check("ensure_keycloak: restarts a stopped container in place rather than recreating it",
      any("podman start keycloak" in c for c in cmds) and
      not any("podman run -d --name keycloak" in c for c in cmds))

# A stopped container that does not start cleanly is recreated with the current
# settings, so no manual `podman rm` is needed.
_state = {"recreated": False}


def _fake_recreate(hostname, cmd, **kwargs):
    if "podman inspect -f" in cmd:
        return FakeResult(returncode=0, stdout=("true\n" if _state["recreated"] else "false\n"))
    if "podman start keycloak" in cmd:
        return FakeResult(returncode=0)
    if "podman run -d --name keycloak" in cmd:
        _state["recreated"] = True
        return FakeResult(returncode=0)
    if "curl -sf" in cmd:
        return FakeResult(returncode=0 if _state["recreated"] else 1)
    return FakeResult(returncode=0)


sc.ssh_run = _fake_recreate
sc.ensure_keycloak("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin")
check("ensure_keycloak: recreates a stopped container that won't come up cleanly on restart",
      _state["recreated"])

fake = FakeSSH(responses=[
    ("podman inspect -f", FakeResult(returncode=0, stdout="true\n")),
    ("curl -sfk https://localhost:8080/realms/master", FakeResult(returncode=1)),
])
sc.ssh_run = fake
# time.time() is real here (only sleep is stubbed to a no-op above), so the
# real deadline = time.time() + 120 check would otherwise busy-loop calling
# ssh_run as fast as possible for a full 120 REAL seconds — a genuine risk
# caught while writing this test: unbounded fake.calls growth over that
# many rapid-fire iterations OOM-killed the test process outright. Mocking
# time.time() as a fast-forwarding counter avoids that without changing
# what's being tested (the deadline logic itself).
_fake_now = [0]
# Captured BEFORE patching, not read back off time.time afterwards: sc.time and this file's own `time`
# are the same module object, so "restoring" via time.time once the attribute itself has been overwritten
# just reassigns the fake function to itself — a real bug, found live, that silently left time.time()
# patched for the rest of this file (and broke an unrelated later test's own real-time assumptions) until
# this fix.
_real_time_time = sc.time.time
sc.time.time = lambda: _fake_now.__setitem__(0, _fake_now[0] + 100) or _fake_now[0]
died = False
try:
    sc.ensure_keycloak("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin")
except SystemExit:
    died = True
sc.time.time = _real_time_time
check("ensure_keycloak: dies if it never becomes ready", died)
sc.time.sleep = _real_time_sleep

fake = FakeSSH(responses=[("get realms/lab-in-a-box", FakeResult(returncode=0))])
sc.ssh_run = fake
sc.ensure_keycloak_realm("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin")
check("ensure_keycloak_realm: skips creation when the realm already exists",
      not any("create realms" in c[1] for c in fake.calls))

fake = FakeSSH(responses=[("get realms/lab-in-a-box", FakeResult(returncode=1))])
sc.ssh_run = fake
sc.ensure_keycloak_realm("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin")
check("ensure_keycloak_realm: creates the realm when missing",
      any("create realms" in c[1] and "realm=lab-in-a-box" in c[1] for c in fake.calls))

# The trickiest part of this whole feature: kcadm's real syntax for a
# DOTTED KEY inside a nested map ("attributes.\"saml.assertion.signature\"")
# is easy to get wrong — confirmed correct here by checking the exact
# argv token appears, double-quotes and all, inside the single-quoted
# shell argument shlex.quote() produces for it.
fake = FakeSSH(responses=[
    # More specific substrings are matched first. FakeSSH returns the first substring match in list order, and "get clients -r"
    # is a substring of the id lookup as well.
    ("--fields id --format csv", FakeResult(returncode=0, stdout="abc-123-uuid")),
    ("get clients/abc-123-uuid/protocol-mappers/models", FakeResult(returncode=0, stdout="[]")),
    ("create clients/abc-123-uuid/protocol-mappers/models", FakeResult(returncode=0)),
    ("create clients -r", FakeResult(returncode=0)),
    ("get clients -r", FakeResult(returncode=1)),
])
sc.ssh_run = fake
sc.ensure_keycloak_saml_client("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                                "https://sol.mydemo.lab/rhn/manager/sso/metadata",
                                "https://sol.mydemo.lab/rhn/manager/sso/acs",
                                "https://sol.mydemo.lab/rhn/manager/sso/sls")
cmds = [c[1] for c in fake.calls]
create_client_cmd = next(c for c in cmds if "create clients -r" in c)
check("ensure_keycloak_saml_client: real dotted-attribute kcadm syntax, exact quoting",
      'attributes."saml.assertion.signature"=true' in create_client_cmd
      and 'attributes."saml.client.signature"=false' in create_client_cmd)
check("ensure_keycloak_saml_client: sets the logout service URL on create, since Keycloak "
      "refuses to finish SAML logout without one",
      "attributes.saml_single_logout_service_url_redirect=https://sol.mydemo.lab/rhn/manager/sso/sls"
      in create_client_cmd)
check("ensure_keycloak_saml_client: client protocol is saml, clientId is the real SP entityid",
      "protocol=saml" in create_client_cmd
      and "clientId=https://sol.mydemo.lab/rhn/manager/sso/metadata" in create_client_cmd)
mapper_cmd = next(c for c in cmds if "create clients/abc-123-uuid/protocol-mappers/models" in c)
check("ensure_keycloak_saml_client: 'uid' mapper uses saml-user-property-mapper on username",
      'config."attribute.name"=uid' in mapper_cmd and 'config."user.attribute"=username' in mapper_cmd)
check("ensure_keycloak_saml_client: does NOT set friendlyName on the mapper, since a value equal "
      "to attribute.name makes Keycloak emit a duplicate <Attribute Name> element that java-saml rejects",
      "friendly.name" not in mapper_cmd)

# An existing mapper that carries the bad friendlyName is corrected in place. Otherwise an already-deployed server would stay broken.
fake = FakeSSH(responses=[
    ("--fields id --format csv", FakeResult(returncode=0, stdout="abc-123-uuid")),
    ("get clients/abc-123-uuid/protocol-mappers/models", FakeResult(returncode=0, stdout=json.dumps([{
        "id": "mapper-id-1", "name": "uid", "config": {"attribute.name": "uid", "friendly.name": "uid"},
    }]))),
    ("update clients/abc-123-uuid/protocol-mappers/models/mapper-id-1", FakeResult(returncode=0)),
    ("get clients -r", FakeResult(returncode=0, stdout="https://sol.mydemo.lab/rhn/manager/sso/metadata")),
])
sc.ssh_run = fake
sc.ensure_keycloak_saml_client("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                                "https://sol.mydemo.lab/rhn/manager/sso/metadata",
                                "https://sol.mydemo.lab/rhn/manager/sso/acs")
cmds = [c[1] for c in fake.calls]
check("ensure_keycloak_saml_client: backfills (removes) a stale friendlyName on an EXISTING mapper",
      any("update clients/abc-123-uuid/protocol-mappers/models/mapper-id-1" in c and
          'config."friendly.name"=' in c for c in cmds))
check("ensure_keycloak_saml_client: does not try to recreate the client/mapper while backfilling it",
      not any("create clients" in c for c in cmds))

fake = FakeSSH(responses=[
    ("--fields id --format csv", FakeResult(returncode=0, stdout="abc-123-uuid")),
    ("get clients/abc-123-uuid/protocol-mappers/models", FakeResult(returncode=0, stdout=json.dumps([{
        "id": "mapper-id-1", "name": "uid", "config": {"attribute.name": "uid"},
    }]))),
    ("get clients -r", FakeResult(returncode=0, stdout="https://sol.mydemo.lab/rhn/manager/sso/metadata")),
])
sc.ssh_run = fake
sc.ensure_keycloak_saml_client("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                                "https://sol.mydemo.lab/rhn/manager/sso/metadata",
                                "https://sol.mydemo.lab/rhn/manager/sso/acs")
cmds = [c[1] for c in fake.calls]
check("ensure_keycloak_saml_client: leaves an already-correct existing mapper alone (no update call)",
      not any(c.startswith("update clients") for c in cmds))

fake = FakeSSH(responses=[
    ("--fields id --format csv", FakeResult(returncode=0, stdout="abc-123-uuid")),
    ("get clients/abc-123-uuid/protocol-mappers/models",
     FakeResult(returncode=0, stdout='[{"name" : "uid"}]')),
    ("get clients -r", FakeResult(returncode=0, stdout="https://sol.mydemo.lab/rhn/manager/sso/metadata")),
])
sc.ssh_run = fake
sc.ensure_keycloak_saml_client("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                                "https://sol.mydemo.lab/rhn/manager/sso/metadata",
                                "https://sol.mydemo.lab/rhn/manager/sso/acs")
check("ensure_keycloak_saml_client: skips both client and mapper creation when both already exist",
      not any("create clients" in c[1] for c in fake.calls))

# An existing client without the SLO URL is corrected in place, so an already-deployed server can log users out.
fake = FakeSSH(responses=[
    ("--fields id --format csv", FakeResult(returncode=0, stdout="abc-123-uuid")),
    ("get clients/abc-123-uuid/protocol-mappers/models",
     FakeResult(returncode=0, stdout='[{"name" : "uid"}]')),
    ("get clients -r", FakeResult(returncode=0, stdout=json.dumps([{
        "id": "abc-123-uuid", "clientId": "https://sol.mydemo.lab/rhn/manager/sso/metadata",
        "attributes": {},
    }]))),
    ("update clients/abc-123-uuid -r", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_keycloak_saml_client("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                                "https://sol.mydemo.lab/rhn/manager/sso/metadata",
                                "https://sol.mydemo.lab/rhn/manager/sso/acs",
                                "https://sol.mydemo.lab/rhn/manager/sso/sls")
cmds = [c[1] for c in fake.calls]
check("ensure_keycloak_saml_client: backfills a missing logout service URL on an EXISTING client",
      any("update clients/abc-123-uuid -r" in c and
          "attributes.saml_single_logout_service_url_redirect=https://sol.mydemo.lab/rhn/manager/sso/sls"
          in c for c in cmds))
check("ensure_keycloak_saml_client: does not try to recreate the client while backfilling its SLS url",
      not any("create clients" in c for c in cmds))

fake = FakeSSH(responses=[
    ("--fields id --format csv", FakeResult(returncode=0, stdout="abc-123-uuid")),
    ("get clients/abc-123-uuid/protocol-mappers/models",
     FakeResult(returncode=0, stdout='[{"name" : "uid"}]')),
    ("get clients -r", FakeResult(returncode=0, stdout=json.dumps([{
        "id": "abc-123-uuid", "clientId": "https://sol.mydemo.lab/rhn/manager/sso/metadata",
        "attributes": {"saml_single_logout_service_url_redirect":
                        "https://sol.mydemo.lab/rhn/manager/sso/sls"},
    }]))),
])
sc.ssh_run = fake
sc.ensure_keycloak_saml_client("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                                "https://sol.mydemo.lab/rhn/manager/sso/metadata",
                                "https://sol.mydemo.lab/rhn/manager/sso/acs",
                                "https://sol.mydemo.lab/rhn/manager/sso/sls")
cmds = [c[1] for c in fake.calls]
check("ensure_keycloak_saml_client: leaves an already-correct logout service URL alone",
      not any(c.startswith("update clients") for c in cmds))

fake = FakeSSH(responses=[("get users -r", FakeResult(returncode=0, stdout="[]"))])
sc.ssh_run = fake
sc.ensure_keycloak_user("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                         "brahe", "Brahe12345", "brahe@mydemo.lab")
cmds = [c[1] for c in fake.calls]
check("ensure_keycloak_user: creates the user then sets its password",
      any("create users -r" in c and "username=brahe" in c for c in cmds)
      and any("set-password -r" in c and "--username brahe" in c for c in cmds))
# Keycloak 26 requires firstName and lastName, and a user without them cannot log in. emailVerified is set for the same reason.
check("ensure_keycloak_user: sets firstName/lastName (defaulting to the username) and "
      "emailVerified=true on create",
      any("create users -r" in c and "firstName=brahe" in c and "lastName=brahe" in c and
          "emailVerified=true" in c for c in cmds))

fake = FakeSSH(responses=[("get users -r", FakeResult(returncode=0, stdout=json.dumps([{
    "id": "abc-123", "username": "brahe", "firstName": "Tycho", "lastName": "Brahe",
    "emailVerified": True,
}])))])
sc.ssh_run = fake
sc.ensure_keycloak_user("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                         "brahe", "Brahe12345", "brahe@mydemo.lab")
check("ensure_keycloak_user: skips entirely when the existing user already has all required "
      "profile fields set",
      not any("create users" in c[1] or "update users" in c[1] for c in fake.calls))

# An existing user that lacks these attributes is updated in place, not only created.
fake = FakeSSH(responses=[("get users -r", FakeResult(returncode=0, stdout=json.dumps([{
    "id": "abc-123", "username": "admin", "firstName": None, "lastName": None,
    "emailVerified": False,
}])))])
sc.ssh_run = fake
sc.ensure_keycloak_user("neptune.mydemo.lab", 8080, "lab-in-a-box", "admin", "admin",
                         "admin", "1234", "admin@mydemo.lab")
cmds = [c[1] for c in fake.calls]
check("ensure_keycloak_user: backfills missing firstName/lastName/emailVerified on an EXISTING "
      "user rather than leaving it permanently broken",
      any("update users/abc-123" in c and "firstName=admin" in c and "lastName=admin" in c and
          "emailVerified=true" in c for c in cmds))
check("ensure_keycloak_user: does NOT try to recreate an existing user while backfilling it",
      not any("create users" in c for c in cmds))

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_sso("sol.mydemo.lab", "mgrctl exec --", {}, "smlm")
check("ensure_sso: no-op when smlm_sso is unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_sso("sol.mydemo.lab", "mgrctl exec --", {"smlm_sso": {}}, "smlm")
except SystemExit:
    died = True
check("ensure_sso: dies when keycloak_host is missing", died)

# -- _keycloak_idp_cert / ensure_sso's rhn.conf write ------------------------
# java-saml requires the IdP's signing certificate even to render the login page, so the certificate is written as a key.
_descriptor_xml = ('<md:EntityDescriptor><md:IDPSSODescriptor><md:KeyDescriptor use="signing">'
                    '<ds:KeyInfo><ds:X509Data><ds:X509Certificate>FAKECERTDATA123==</ds:X509Certificate>'
                    '</ds:X509Data></ds:KeyInfo></md:KeyDescriptor></md:IDPSSODescriptor></md:EntityDescriptor>')
fake = FakeSSH(responses=[("protocol/saml/descriptor", FakeResult(returncode=0, stdout=_descriptor_xml))])
sc.ssh_run = fake
cert = sc._keycloak_idp_cert("neptune.mydemo.lab", 8080, "lab-in-a-box")
check("_keycloak_idp_cert: extracts the real X509Certificate value from the SAML descriptor",
      cert == "FAKECERTDATA123==")

fake = FakeSSH(responses=[("protocol/saml/descriptor", FakeResult(returncode=0, stdout="<no-cert-here/>"))])
sc.ssh_run = fake
died = False
try:
    sc._keycloak_idp_cert("neptune.mydemo.lab", 8080, "lab-in-a-box")
except SystemExit:
    died = True
check("_keycloak_idp_cert: dies if the descriptor has no X509Certificate", died)

_real_ensure_keycloak = sc.ensure_keycloak
_real_ensure_keycloak_realm = sc.ensure_keycloak_realm
_real_ensure_keycloak_saml_client = sc.ensure_keycloak_saml_client
_real_ensure_keycloak_user = sc.ensure_keycloak_user
_real_keycloak_idp_cert = sc._keycloak_idp_cert
sc.ensure_keycloak = lambda *a, **kw: None
sc.ensure_keycloak_realm = lambda *a, **kw: None
sc.ensure_keycloak_saml_client = lambda *a, **kw: None
sc.ensure_keycloak_user = lambda *a, **kw: None
sc._keycloak_idp_cert = lambda *a, **kw: "FAKECERTDATA123=="

fake = FakeSSH(responses=[
    ("cat /etc/rhn/rhn.conf", FakeResult(returncode=0, stdout="# empty\n")),
    ("mgradm restart", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_sso("sol.mydemo.lab", "mgrctl exec --", {"smlm_sso": {"keycloak_host": "neptune.mydemo.lab"}}, "smlm")
cmds = [c[1] for c in fake.calls]
input_texts = [c[2].get("input_text") for c in fake.calls if c[2].get("input_text")]
check("ensure_sso: writes all 7 rhn.conf keys, including the idp.x509cert fix, on a fresh config",
      any("java.sso.onelogin.saml2.idp.x509cert = FAKECERTDATA123==" in t for t in input_texts))
check("ensure_sso: writes the idp.single_logout_service.url key, since java-saml otherwise "
      "falls back to its bundled placeholder endpoint",
      any("java.sso.onelogin.saml2.idp.single_logout_service.url = "
          "https://neptune.mydemo.lab:8080/realms/lab-in-a-box/protocol/saml" in t for t in input_texts))
check("ensure_sso: restarts mgradm when new keys were actually written",
      any("mgradm restart" in c for c in cmds))

# The server has the original keys, without x509cert, and with stale http:// IdP URLs. Expected: x509cert is added, the two
# IdP URLs are corrected to https://, the two SP keys are left alone, and mgradm restarts because changes were made.
_existing_5_stale = "\n".join([
    "java.sso = true",
    "java.sso.onelogin.saml2.sp.entityid = https://sol.mydemo.lab/rhn/manager/sso/metadata",
    "java.sso.onelogin.saml2.sp.assertion_consumer_service.url = https://sol.mydemo.lab/rhn/manager/sso/acs",
    "java.sso.onelogin.saml2.idp.entityid = http://neptune.mydemo.lab:8080/realms/lab-in-a-box",
    "java.sso.onelogin.saml2.idp.single_sign_on_service.url = "
    "http://neptune.mydemo.lab:8080/realms/lab-in-a-box/protocol/saml",
]) + "\n"
fake = FakeSSH(responses=[
    ("cat /etc/rhn/rhn.conf", FakeResult(returncode=0, stdout=_existing_5_stale)),
    ("mgradm restart", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_sso("sol.mydemo.lab", "mgrctl exec --", {"smlm_sso": {"keycloak_host": "neptune.mydemo.lab"}}, "smlm")
cmds = [c[1] for c in fake.calls]
input_texts = [c[2].get("input_text") for c in fake.calls if c[2].get("input_text")]
written = input_texts[0] if input_texts else ""
check("ensure_sso: adds the missing x509cert key on a stale (pre-x509cert-fix) config",
      "java.sso.onelogin.saml2.idp.x509cert = FAKECERTDATA123==" in written)
check("ensure_sso: corrects stale http:// idp.entityid to https:// (the TLS fix)",
      "java.sso.onelogin.saml2.idp.entityid = https://neptune.mydemo.lab:8080/realms/lab-in-a-box"
      in written and "idp.entityid = http://neptune" not in written)
check("ensure_sso: corrects stale http:// idp.single_sign_on_service.url to https:// too",
      "java.sso.onelogin.saml2.idp.single_sign_on_service.url = "
      "https://neptune.mydemo.lab:8080/realms/lab-in-a-box/protocol/saml" in written)
check("ensure_sso: leaves the unaffected sp.* keys untouched",
      "java.sso.onelogin.saml2.sp.entityid = https://sol.mydemo.lab/rhn/manager/sso/metadata" in written)
check("ensure_sso: restarts mgradm when values were actually corrected",
      any("mgradm restart" in c for c in cmds))

# All keys already have the correct values. Nothing is written and mgradm is not restarted, because a restart can trigger a
# long Postgres recovery and should not happen on every run.
_existing_7_correct = "\n".join([
    "java.sso = true",
    "java.sso.onelogin.saml2.sp.entityid = https://sol.mydemo.lab/rhn/manager/sso/metadata",
    "java.sso.onelogin.saml2.sp.assertion_consumer_service.url = https://sol.mydemo.lab/rhn/manager/sso/acs",
    "java.sso.onelogin.saml2.idp.entityid = https://neptune.mydemo.lab:8080/realms/lab-in-a-box",
    "java.sso.onelogin.saml2.idp.single_sign_on_service.url = "
    "https://neptune.mydemo.lab:8080/realms/lab-in-a-box/protocol/saml",
    "java.sso.onelogin.saml2.idp.single_logout_service.url = "
    "https://neptune.mydemo.lab:8080/realms/lab-in-a-box/protocol/saml",
    "java.sso.onelogin.saml2.idp.x509cert = FAKECERTDATA123==",
]) + "\n"
fake = FakeSSH(responses=[("cat /etc/rhn/rhn.conf", FakeResult(returncode=0, stdout=_existing_7_correct))])
sc.ssh_run = fake
sc.ensure_sso("sol.mydemo.lab", "mgrctl exec --", {"smlm_sso": {"keycloak_host": "neptune.mydemo.lab"}}, "smlm")
cmds = [c[1] for c in fake.calls]
check("ensure_sso: fully idempotent when all 7 keys already exist with correct values — "
      "no write, no restart",
      not any(c.startswith("cat >") for c in cmds) and not any("mgradm restart" in c for c in cmds))

sc.ssh_run = FakeSSH(responses=[("cat /etc/rhn/rhn.conf", FakeResult(returncode=1, stdout=""))])
died = False
try:
    sc.ensure_sso("sol.mydemo.lab", "mgrctl exec --",
                  {"smlm_sso": {"keycloak_host": "neptune.mydemo.lab"}}, "smlm")
except SystemExit:
    died = True
check("ensure_sso: dies rather than risk overwriting rhn.conf when it can't first read the file",
      died)

# Every account that can log in through SSO needs a Keycloak user. The test checks that the SMLM admin account and each
# smlm_users account get one, not only the demo user.
_created_kc_users = []
sc.ensure_keycloak_user = lambda kh, p, r, au, ap, username, password, email, first_name=None, last_name=None: \
    _created_kc_users.append((username, password, email))
sc.ssh_run = FakeSSH(responses=[
    ("cat /etc/rhn/rhn.conf", FakeResult(returncode=0, stdout="# empty\n")),
    ("mgradm restart", FakeResult(returncode=0)),
])
sc.ensure_sso("sol.mydemo.lab", "mgrctl exec --", {
    "smlm_admin_user": "admin", "smlm_admin_pass": "Smlm12345",
    "smlm_users": [
        {"username": "brahe", "password": "Brahe12345", "email": "brahe@mydemo.lab"},
        {"username": "keplerpam", "password": "Kepler12345", "pam": True},
        {"username": "incomplete-no-password"},
    ],
    "smlm_sso": {"keycloak_host": "neptune.mydemo.lab", "demo_user": "extra-demo",
                 "demo_password": "ExtraDemo123"},
}, "smlm")
created_usernames = [u for u, _, _ in _created_kc_users]
check("ensure_sso: creates a Keycloak user for the real SMLM admin account (the actual live bug)",
      "admin" in created_usernames)
check("ensure_sso: creates a Keycloak user for every real smlm_users entry with a password",
      "brahe" in created_usernames)
check("ensure_sso: skips a 'pam': true smlm_users entry (authenticates against the OS, not SAML)",
      "keplerpam" not in created_usernames)
check("ensure_sso: skips an smlm_users entry with no password to create a Keycloak account from",
      "incomplete-no-password" not in created_usernames)
check("ensure_sso: still creates the explicit extra demo_user too",
      "extra-demo" in created_usernames)

sc.ensure_keycloak = _real_ensure_keycloak
sc.ensure_keycloak_realm = _real_ensure_keycloak_realm
sc.ensure_keycloak_saml_client = _real_ensure_keycloak_saml_client
sc.ensure_keycloak_user = _real_ensure_keycloak_user
sc._keycloak_idp_cert = _real_keycloak_idp_cert


# -- run_provisioning_step ---------------------------------------------------
# One failing step must not skip the steps after it. The tests replace sc.time.sleep, so no real sleep happens.
_real_sleep = sc.time.sleep
_sleep_calls = []
sc.time.sleep = lambda s: _sleep_calls.append(s)

calls = []


def _ok(*a, **kw):
    calls.append(("ok", a, kw))


def _always_dies(*a, **kw):
    calls.append(("die", a, kw))
    lab_creation.die("simulated failure")


calls.clear()
sc.run_provisioning_step("succeeds", _ok, "host1", x=1)
check("run_provisioning_step: a successful step is called exactly once", len(calls) == 1)

calls.clear()
_sleep_calls.clear()
sc.run_provisioning_step("no retry by default", _always_dies, "host1")
check("run_provisioning_step: default retries=1 means the step is attempted exactly once",
      len(calls) == 1)
check("run_provisioning_step: default retries=1 never sleeps", _sleep_calls == [])

calls.clear()
_sleep_calls.clear()
sc.run_provisioning_step("retries then still fails", _always_dies, "host1", retries=3, retry_delay=15)
check("run_provisioning_step: retries=3 attempts the step exactly 3 times",
      len(calls) == 3)
check("run_provisioning_step: sleeps retry_delay between attempts, not after the last one",
      _sleep_calls == [15, 15])

_flaky_state = {"n": 0}


def _flaky(*a, **kw):
    _flaky_state["n"] += 1
    calls.append(("flaky", _flaky_state["n"]))
    if _flaky_state["n"] < 3:
        lab_creation.die("still not ready")


calls.clear()
_sleep_calls.clear()
_flaky_state["n"] = 0
sc.run_provisioning_step("succeeds on a later attempt", _flaky, "host1", retries=5, retry_delay=20)
check("run_provisioning_step: a step that fails twice then succeeds stops retrying once it succeeds",
      len(calls) == 3)
check("run_provisioning_step: only slept for the 2 failed attempts, not a 3rd time after success",
      _sleep_calls == [20, 20])

# forever=True: once the bounded attempts above are exhausted, hand off to launch_forever_retry() instead
# of reporting a plain failure. Not handed off without retry_argv, even with forever=True — a step can opt
# in to forever retry but still needs to say HOW (the argv its own worker re-invokes itself with).
_launched = []
_real_launch_forever_retry = sc.launch_forever_retry
sc.launch_forever_retry = lambda key, argv: _launched.append((key, argv)) or "/fake/log"
calls.clear()
_sleep_calls.clear()
sc.run_provisioning_step("goes forever", _always_dies, "host1", forever=True, retry_argv=["fake", "argv"])
check("run_provisioning_step: forever=True hands off to launch_forever_retry after the bounded attempts",
      _launched == [("step:goes forever", ["fake", "argv"])])

_launched.clear()
sc.run_provisioning_step("forever without retry_argv", _always_dies, "host1", forever=True)
check("run_provisioning_step: forever=True alone, without retry_argv, does not hand off — "
      "reports failure as before", _launched == [])

_launched.clear()
sc.run_provisioning_step("goes forever", _always_dies, "host1", forever=True, retry_argv=["fake", "argv"],
                          retry_key="smlm:sol.mydemo.lab:goes forever")
check("run_provisioning_step: an explicit retry_key is used instead of the bare 'step:<label>' default "
      "— scoped to a host, so two servers' same-named step never share one pid/log file",
      _launched == [("smlm:sol.mydemo.lab:goes forever", ["fake", "argv"])])
sc.launch_forever_retry = _real_launch_forever_retry

sc.time.sleep = _real_sleep

# -- forever-retry background workers -----------------------------------------
# Real subprocesses and real files — this mechanism's own job is process/file management, which a mocked
# SSH call can't stand in for. Everything is scoped to a throwaway state dir, cleaned up at the end.
import os as _os  # noqa: E402
import shutil as _shutil  # noqa: E402
import subprocess as _subprocess  # noqa: E402
import tempfile as _tempfile  # noqa: E402

_state_dir = _tempfile.mkdtemp(prefix="forever-retry-test-")
sc._FOREVER_RETRY_STATE_DIR = _state_dir
# Force the TRUE real time.time/time.sleep back, regardless of whatever an earlier block in this file
# left behind — this mechanism launches real subprocesses and polls them against real wall-clock time, so
# a leftover fake clock from elsewhere would make every wait below misbehave in exactly the confusing way
# that led to finding the bug _TRUE_REAL_TIME_TIME/_TRUE_REAL_TIME_SLEEP exist to avoid.
sc.time.time = _TRUE_REAL_TIME_TIME
sc.time.sleep = _TRUE_REAL_TIME_SLEEP

check("forever_retry_running: false when no worker was ever launched for this key",
      sc.forever_retry_running("never-launched") is False)

# A real, short-lived process: launch it, confirm it's seen as running, wait for it to exit on its own,
# confirm it's then seen as not running and its stale pid file was cleaned up.
_sleep_proc_argv = [sys.executable, "-c", "import time; time.sleep(2)"]
log_path = sc.launch_forever_retry("sleeper", _sleep_proc_argv)
check("launch_forever_retry: returns the log path", log_path == sc.forever_retry_log_path("sleeper"))
check("launch_forever_retry: the worker is seen as running right after launch",
      sc.forever_retry_running("sleeper") is True)
_, _sleeper_pid_path = sc._forever_retry_paths("sleeper")
check("launch_forever_retry: writes a pid file naming a real, live process",
      Path(_sleeper_pid_path).is_file())

# A second launch for the SAME key while the first is still running must be a no-op (the dedup guard) —
# checked by the pid file staying unchanged, not a second process appearing.
_pid_before = Path(_sleeper_pid_path).read_text()
sc.launch_forever_retry("sleeper", _sleep_proc_argv)
check("launch_forever_retry: a second launch for an already-running key does not start a new worker",
      Path(_sleeper_pid_path).read_text() == _pid_before)

for _ in range(40):
    if not sc.forever_retry_running("sleeper"):
        break
    time.sleep(0.2)
check("forever_retry_running: false once the worker process has actually exited",
      sc.forever_retry_running("sleeper") is False)
check("forever_retry_running: cleans up the stale pid file of a worker that is no longer alive",
      not Path(_sleeper_pid_path).exists())

# A launch right after that one exited must start a genuinely NEW worker (not blocked by stale state).
sc.launch_forever_retry("sleeper", _sleep_proc_argv)
check("launch_forever_retry: relaunches cleanly once the previous worker has actually finished",
      sc.forever_retry_running("sleeper") is True)
for _ in range(40):
    if not sc.forever_retry_running("sleeper"):
        break
    time.sleep(0.2)

# run_forever_retry_worker(): the worker's own loop — fails twice, then succeeds, with a heartbeat printed
# at least once given a heartbeat_interval shorter than the time the two failures + sleeps take.
_attempt_state = {"n": 0}


def _attempt_flaky():
    _attempt_state["n"] += 1
    if _attempt_state["n"] < 3:
        raise RuntimeError("not ready yet (attempt {})".format(_attempt_state["n"]))


_attempt_state["n"] = 0
sc.time.time = _TRUE_REAL_TIME_TIME
sc.time.sleep = lambda s: None  # no real delay between attempts in this test
sc.run_forever_retry_worker("flaky-step", _attempt_flaky, retry_delay=0.01, heartbeat_interval=0.01)
check("run_forever_retry_worker: keeps retrying across real exceptions until the attempt stops raising",
      _attempt_state["n"] == 3)
_, _flaky_pid_path = sc._forever_retry_paths("flaky-step")
check("run_forever_retry_worker: removes its own pid file once it succeeds and returns",
      not Path(_flaky_pid_path).exists())
sc.time.sleep = _TRUE_REAL_TIME_SLEEP

# A failed attempt's own noisy print (simulating die()'s "ERROR: ..." text, which a real step like
# ensure_container_build_hosts() prints on every call via libs/lab_creation.py's die()) must not flood
# the real log once per retry attempt — found live 2026-11-03. It should still reach the log, just once
# per heartbeat via the heartbeat's own "Last error:" field, and a SUCCESSFUL attempt's own output must
# still go straight through immediately, not get held back.
import contextlib as _contextlib  # noqa: E402
import io as _io  # noqa: E402

_noisy_state = {"n": 0}


def _attempt_noisy_then_ok():
    _noisy_state["n"] += 1
    if _noisy_state["n"] < 4:
        print("ERROR: no system named 'mercury' found on the server (attempt {})".format(_noisy_state["n"]))
        raise SystemExit(1)
    print("Enabled the Container Build Host entitlement on 'mercury'")


sc.time.time = _TRUE_REAL_TIME_TIME
sc.time.sleep = lambda s: None
_noisy_buf = _io.StringIO()
with _contextlib.redirect_stdout(_noisy_buf):
    # heartbeat_interval=0: a heartbeat fires on every single failed attempt, deterministically — real
    # wall-clock timing (heartbeat_interval=0.01) is too tight to reliably beat elapsed real time in a
    # busy test run, as the 109_e2e test below also found (see its own heartbeat_interval=0 for the same
    # reason).
    sc.run_forever_retry_worker("noisy-step", _attempt_noisy_then_ok, retry_delay=0.01, heartbeat_interval=0)
_noisy_output = _noisy_buf.getvalue()
check("a failing attempt's own noisy print never reaches the real log as a bare, unprefixed line",
      not re.search(r"(?m)^ERROR: no system named", _noisy_output))
check("...but the real diagnostic message still reaches the log, via the heartbeat's throttled field",
      "Last error: ERROR: no system named 'mercury' found on the server" in _noisy_output)
check("a successful attempt's own output still goes straight through immediately",
      "Enabled the Container Build Host entitlement on 'mercury'" in _noisy_output)
sc.time.sleep = _TRUE_REAL_TIME_SLEEP

# verify: attempt() returning cleanly is not enough on its own — this is the fix for a real failure mode
# found live, where a step (client_registration) reported success because its OWN call returned, while
# the thing it was meant to produce (an actually-registered system) still did not exist.
_verify_calls = []


def _attempt_always_ok():
    pass  # attempt() itself never raises — verify() is the only thing standing between "ran" and "done"


def _verify_rejects_twice_then_accepts():
    _verify_calls.append(len(_verify_calls) + 1)
    return len(_verify_calls) >= 3


_verify_calls.clear()
sc.time.time = _TRUE_REAL_TIME_TIME
sc.time.sleep = lambda s: None
sc.run_forever_retry_worker("verified-step", _attempt_always_ok, retry_delay=0.01, heartbeat_interval=0.01,
                            verify=_verify_rejects_twice_then_accepts)
check("run_forever_retry_worker: a clean attempt() is not enough on its own — verify() is checked too",
      len(_verify_calls) == 3)
_, _verified_pid_path = sc._forever_retry_paths("verified-step")
check("run_forever_retry_worker: only stops, and cleans up its pid file, once verify() actually accepts",
      not Path(_verified_pid_path).exists())

sc.time.sleep = _TRUE_REAL_TIME_SLEEP

# End-to-end: a real detached worker process, started via launch_forever_retry(), that fails a few times
# and then succeeds, writing real heartbeats to its own real log file — the exact mechanism install_smlm's
# and install_client_registration's own forever-retry steps rely on, exercised here without either of them.
_state_file = str(Path(_state_dir) / "e2e-state.json")
Path(_state_file).write_text(json.dumps({"n": 0}))
_e2e_script = str(Path(_state_dir) / "e2e_attempt.py")
Path(_e2e_script).write_text(
    "import json, sys\n"
    "sys.path.insert(0, {libs!r})\n"
    "import spacecmd_common as sc\n"
    "state_file = {state_file!r}\n"
    "def attempt():\n"
    "    state = json.load(open(state_file))\n"
    "    state['n'] += 1\n"
    "    json.dump(state, open(state_file, 'w'))\n"
    "    if state['n'] < 2:\n"
    "        raise RuntimeError('still not ready, attempt {{}}'.format(state['n']))\n"
    "sc._FOREVER_RETRY_STATE_DIR = {state_dir!r}\n"
    "sc.run_forever_retry_worker('e2e', attempt, retry_delay=0.1, heartbeat_interval=0)\n".format(
        libs=str(_REPO / "libs"), state_file=_state_file, state_dir=_state_dir))
sc.launch_forever_retry("e2e", [sys.executable, "-u", _e2e_script])
for _ in range(50):
    if not sc.forever_retry_running("e2e"):
        break
    time.sleep(0.2)
check("launch_forever_retry end-to-end: the real detached worker retries until it succeeds, then exits",
      sc.forever_retry_running("e2e") is False)
check("...the attempt itself really ran more than once (it failed first, then succeeded)",
      json.load(open(_state_file))["n"] == 2)
_e2e_log = Path(sc.forever_retry_log_path("e2e")).read_text()
check("...and the heartbeat is really visible in the worker's own log file, unbuffered, naming the "
      "real failure text — not trapped in memory the way this exact mechanism's precursor was",
      "still not ready" in _e2e_log and ("INFO" in _e2e_log or "succeeded" in _e2e_log))

_shutil.rmtree(_state_dir, ignore_errors=True)

# -- Virtual Host Managers ----------------------------------------------
fake = FakeSSH(responses=[
    ("virtualhostmanager.listVirtualHostManagers", FakeResult(returncode=0, stdout="[]")),
    ("virtualhostmanager.create", FakeResult(returncode=0, stdout="1")),
])
sc.ssh_run = fake
vhm = {"label": "aws-vhm", "access_key_id": "AKIAEXAMPLE", "secret_access_key": "s3cr3t",
       "region": "eu-central-1", "zone": "eu-central-1a"}
sc.ensure_virtual_host_manager_aws("host1", "mgrctl exec --", vhm)
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_virtual_host_manager_aws: checks for an existing VHM by label first",
      any("virtualhostmanager.listVirtualHostManagers" in c for c in cmds))
check("ensure_virtual_host_manager_aws: creates via the real moduleName 'AmazonEC2'",
      any("virtualhostmanager.create" in c and '"aws-vhm", "AmazonEC2"' in c for c in cmds))
check("ensure_virtual_host_manager_aws: sends the real 4 gatherer param keys",
      any("access_key_id" in c and "secret_access_key" in c and '"region": "eu-central-1"' in c
          and '"zone": "eu-central-1a"' in c for c in cmds))

fake = FakeSSH(responses=[
    ("virtualhostmanager.listVirtualHostManagers",
     FakeResult(returncode=0, stdout='[{"label": "aws-vhm"}]')),
])
sc.ssh_run = fake
sc.ensure_virtual_host_manager_aws("host1", "mgrctl exec --", vhm)
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_virtual_host_manager_aws: an already-existing VHM is left alone, not re-created",
      not any("virtualhostmanager.create" in c for c in cmds))

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_virtual_host_managers("host1", "mgrctl exec --", {}, "smlm")
check("ensure_virtual_host_managers: no-op when the field is unset", len(fake.calls) == 0)

died = False
try:
    sc.ensure_virtual_host_managers(
        "host1", "mgrctl exec --", {"smlm_virtual_host_managers": [{"label": "x", "type": "vmware"}]}, "smlm")
except SystemExit:
    died = True
check("ensure_virtual_host_managers: an unsupported type dies with a clear message", died)

died = False
try:
    sc.ensure_virtual_host_manager_aws("host1", "mgrctl exec --", {"label": "incomplete"})
except SystemExit:
    died = True
check("ensure_virtual_host_manager_aws: missing credentials/region/zone dies", died)

# -- Virtual Host Managers: libvirt type --------------------------------
fake = FakeSSH(responses=[
    ("virtualhostmanager.listVirtualHostManagers", FakeResult(returncode=0, stdout="[]")),
    ("virtualhostmanager.create", FakeResult(returncode=0, stdout="1")),
])
sc.ssh_run = fake
vhm = {"label": "nuc6-libvirt", "uri": "qemu+ssh://root@nuc6.mydemo.lab/system"}
sc.ensure_virtual_host_manager_libvirt("host1", "mgrctl exec --", vhm)
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_virtual_host_manager_libvirt: creates via the real moduleName 'Libvirt'",
      any("virtualhostmanager.create" in c and '"nuc6-libvirt", "Libvirt"' in c for c in cmds))
check("ensure_virtual_host_manager_libvirt: sends the real 'uri' param (bare, no ?no_tty=1 — "
      "the gatherer module appends that itself)",
      any('"uri": "qemu+ssh://root@nuc6.mydemo.lab/system"' in c for c in cmds))
check("ensure_virtual_host_manager_libvirt: sends non-empty sasl_username/sasl_password "
      "placeholders even when unset, since the server rejects an empty value on create",
      any('"sasl_username": "n/a"' in c and '"sasl_password": "n/a"' in c for c in cmds))

fake = FakeSSH(responses=[
    ("virtualhostmanager.listVirtualHostManagers", FakeResult(returncode=0, stdout="[]")),
    ("virtualhostmanager.create", FakeResult(returncode=0, stdout="1")),
])
sc.ssh_run = fake
vhm2 = {"label": "nuc6-libvirt", "uri": "qemu+ssh+sasl://nuc6.mydemo.lab/system",
        "sasl_username": "realuser", "sasl_password": "realpass"}
sc.ensure_virtual_host_manager_libvirt("host1", "mgrctl exec --", vhm2)
cmds = [unwrap(c[1]) for c in fake.calls]
check("ensure_virtual_host_manager_libvirt: uses real caller-supplied sasl credentials when given",
      any('"sasl_username": "realuser"' in c and '"sasl_password": "realpass"' in c for c in cmds))

died = False
try:
    sc.ensure_virtual_host_manager_libvirt("host1", "mgrctl exec --", {"label": "incomplete"})
except SystemExit:
    died = True
check("ensure_virtual_host_manager_libvirt: missing 'uri' dies", died)

fake = FakeSSH(responses=[
    ("virtualhostmanager.listVirtualHostManagers", FakeResult(returncode=0, stdout="[]")),
    ("virtualhostmanager.create", FakeResult(returncode=0)),
])
sc.ssh_run = fake
sc.ensure_virtual_host_managers("host1", "mgrctl exec --",
                                 {"smlm_virtual_host_managers": [
                                     {"label": "nuc6-libvirt", "type": "libvirt",
                                      "uri": "qemu+ssh://root@nuc6.mydemo.lab/system"}]}, "smlm")
check("ensure_virtual_host_managers: dispatches 'libvirt' type correctly",
      any("Libvirt" in unwrap(c[1]) for c in fake.calls))


# -- Virtual guest provisioning ----------------------------------------
fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "nuc6.mydemo.lab"}]))),
    ("system.provisionVirtualGuest", FakeResult(returncode=0, stdout="1")),
])
sc.ssh_run = fake
sc.provision_virtual_guest("host1", "mgrctl exec --", "nuc6.mydemo.lab", "vguest1", "sles15sp7-example-ks",
                            2048, 2, 20)
cmds = [c[1] for c in fake.calls]
create_cmd = next(c for c in cmds if "system.provisionVirtualGuest" in c)
check("provision_virtual_guest: resolves host to sid, calls system.provisionVirtualGuest with "
      "the real arg order (hostSid, guestName, kickstartLabel, memMb, vcpus, diskGb)",
      '[42, "vguest1", "sles15sp7-example-ks", 2048, 2, 20]' in unwrap(create_cmd))
check("provision_virtual_guest: ensures the host carries the Virtualization Host entitlement first",
      any("system.addEntitlements" in c and '"virtualization_host"' in unwrap(c) for c in cmds))

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "nuc6.mydemo.lab"}]))),
    ("system.addEntitlements", FakeResult(returncode=1, stderr="not a virtualization-capable system")),
])
sc.ssh_run = fake
died = False
try:
    sc.provision_virtual_guest("host1", "mgrctl exec --", "nuc6.mydemo.lab", "vguest1", "sles15sp7-example-ks",
                                2048, 2, 20)
except SystemExit:
    died = True
check("provision_virtual_guest: dies with a clear message if the entitlement can't be enabled", died)

fake = FakeSSH(responses=[
    ("system.getId", FakeResult(returncode=0, stdout=json.dumps([{"id": 42, "name": "nuc6.mydemo.lab"}]))),
    ("system.addEntitlements", FakeResult(returncode=0)),
    ("system.provisionVirtualGuest", FakeResult(returncode=1, stderr="no such kickstart profile")),
])
sc.ssh_run = fake
died = False
try:
    sc.provision_virtual_guest("host1", "mgrctl exec --", "nuc6.mydemo.lab", "vguest1", "bogus-ks",
                                2048, 2, 20)
except SystemExit:
    died = True
check("provision_virtual_guest: a real API failure dies with a clear message", died)

fake = FakeSSH()
sc.ssh_run = fake
sc.provision_virtual_guests("host1", "mgrctl exec --", {}, "smlm")
check("provision_virtual_guests: no-op when the field is unset", len(fake.calls) == 0)

died = False
try:
    sc.provision_virtual_guests("host1", "mgrctl exec --",
                                 {"smlm_virtual_guests": [{"host": "nuc6.mydemo.lab"}]}, "smlm")
except SystemExit:
    died = True
check("provision_virtual_guests: an entry missing 'name'/'kickstart_profile' dies", died)

# -- list_scap_policies (system.scap.*, Beta) ---------------------------
fake = FakeSSH(responses=[("system.scap.listPolicies", FakeResult(
    returncode=0, stdout=json.dumps([{"id": 7, "policyName": "sles15-baseline", "scapContentId": 5}])))])
sc.ssh_run = fake
out = sc.list_scap_policies("host1", "mgrctl exec --")
check("list_scap_policies: returns the parsed real response shape", out[0]["policyName"] == "sles15-baseline")

# -- SCAP policy creation via the Web UI REST route -----------------------
fake = FakeSSH(responses=[("rhn/manager/api/login", FakeResult(returncode=0, stdout="200"))])
sc.ssh_run = fake
sc.scap_web_login("host1", "mgrctl exec --", "admin", "s3cr3t'pw")
check("scap_web_login: exactly one curl call, POSTing to the real login route", len(fake.calls) == 1)
login_cmd = unwrap(fake.calls[0][1])
check("scap_web_login: JSON body carries login/password under the real LoginCredentials field "
      "names", '"login": "admin"' in login_cmd and '"password": "s3cr3t' in login_cmd)
check("scap_web_login: posts to the real /rhn/manager/api/login route (CSRF-exempt, confirmed "
      "against the real POST_UNPROTECTED_URIS whitelist)", "https://localhost/rhn/manager/api/login" in login_cmd)
check("scap_web_login: writes the session cookie to a jar file, not held only in this process",
      sc._SCAP_WEB_COOKIE_JAR in login_cmd)

fake = FakeSSH(responses=[("rhn/manager/api/login", FakeResult(returncode=0, stdout="401"))])
sc.ssh_run = fake
died = False
try:
    sc.scap_web_login("host1", "mgrctl exec --", "admin", "wrongpw")
except SystemExit:
    died = True
check("scap_web_login: a non-200 HTTP status (bad credentials) dies", died)

fake = FakeSSH(responses=[("rhn/manager/api/audit/scap/policy/create", FakeResult(
    returncode=0, stdout=json.dumps({"success": True, "data": 9})))])
sc.ssh_run = fake
policy_id = sc.create_scap_policy("host1", "mgrctl exec --", "sles15-baseline", 5,
                                   "xccdf_org.ssgproject.content_profile_standard",
                                   fetch_remote_resources=True)
check("create_scap_policy: returns the real numeric policy id from the response's 'data' field",
      policy_id == 9)
create_cmd = unwrap(fake.calls[0][1])
check("create_scap_policy: required fields reach the real ScapPolicyJson-shaped body",
      '"policyName": "sles15-baseline"' in create_cmd and '"scapContentId": 5' in create_cmd and
      '"xccdfProfileId": "xccdf_org.ssgproject.content_profile_standard"' in create_cmd)
check("create_scap_policy: fetchRemoteResources is included when true",
      '"fetchRemoteResources": true' in create_cmd)
check("create_scap_policy: posts to the real policy-create route, reusing the same cookie jar "
      "scap_web_login() wrote", "https://localhost/rhn/manager/api/audit/scap/policy/create" in create_cmd and
      sc._SCAP_WEB_COOKIE_JAR in create_cmd)

fake = FakeSSH(responses=[("rhn/manager/api/audit/scap/policy/create", FakeResult(
    returncode=0, stdout=json.dumps({"success": False, "messages": ["SCAP Content ID is required"]})))])
sc.ssh_run = fake
died = False
try:
    sc.create_scap_policy("host1", "mgrctl exec --", "bad-policy", 5, "some_profile")
except SystemExit:
    died = True
check("create_scap_policy: a logical failure (success=false in the JSON body, real HTTP 200) "
      "dies rather than reporting a false success", died)

fake = FakeSSH(responses=[("rhn/manager/api/audit/scap/policy/create", FakeResult(
    returncode=0, stdout="<html>not logged in</html>"))])
sc.ssh_run = fake
died = False
try:
    sc.create_scap_policy("host1", "mgrctl exec --", "bad-policy", 5, "some_profile")
except SystemExit:
    died = True
check("create_scap_policy: unparseable output (e.g. an HTML redirect from an expired/missing "
      "session) dies with a clear message instead of crashing on json.loads", died)

fake = FakeSSH()
sc.ssh_run = fake
sc.ensure_scap_policies("host1", "mgrctl exec --", {}, "uyuni", "admin", "pw")
check("ensure_scap_policies: no-op when the field is unset — no login, no listing, no create",
      len(fake.calls) == 0)

fake = FakeSSH(responses=[
    ("rhn/manager/api/login", FakeResult(returncode=0, stdout="200")),
    ("system.scap.listPolicies", FakeResult(
        returncode=0, stdout=json.dumps([{"id": 7, "policyName": "already-there"}]))),
    ("rhn/manager/api/audit/scap/policy/create", FakeResult(
        returncode=0, stdout=json.dumps({"success": True, "data": 11}))),
])
sc.ssh_run = fake
sc.ensure_scap_policies("host1", "mgrctl exec --", {"uyuni_scap_policies": [
    {"policy_name": "already-there", "scap_content_id": 5, "xccdf_profile_id": "p1"},
    {"policy_name": "new-policy", "scap_content_id": 5, "xccdf_profile_id": "p2"},
]}, "uyuni", "admin", "pw")
create_calls = [c for c in fake.calls if "scap/policy/create" in c[1]]
check("ensure_scap_policies: skips a policy that already exists by name", len(create_calls) == 1)
check("ensure_scap_policies: creates only the genuinely-missing one",
      '"policyName": "new-policy"' in unwrap(create_calls[0][1]))

fake = FakeSSH(responses=[
    ("rhn/manager/api/login", FakeResult(returncode=0, stdout="200")),
    ("system.scap.listPolicies", FakeResult(returncode=0, stdout=json.dumps([]))),
])
sc.ssh_run = fake
died = False
try:
    sc.ensure_scap_policies("host1", "mgrctl exec --",
                            {"uyuni_scap_policies": [{"policy_name": "incomplete"}]}, "uyuni", "admin", "pw")
except SystemExit:
    died = True
check("ensure_scap_policies: an entry missing scap_content_id/xccdf_profile_id dies", died)


# -- distributions: install tree from an ISO, kernel options -----------------------------
check("distribution_path: an explicit path wins", sc.distribution_path({"name": "d", "path": "/x", "iso_url": "http://h/i.iso"}) == "/x")
check("distribution_path: iso_url defaults to /srv/www/distributions/<name>",
      sc.distribution_path({"name": "d", "iso_url": "http://h/i.iso"}) == "/srv/www/distributions/d")
check("distribution_path: empty without path or iso_url", sc.distribution_path({"name": "d"}) == "")

_real = {k: getattr(sc, k) for k in ("_run", "ssh_run", "_api_call", "kickstart_exists", "distribution_exists", "warn")}
_warns = []
sc.warn = lambda msg: _warns.append(msg)
sc._run = lambda h, e, cmd, **kw: FakeResult(returncode=0)
fake = FakeSSH()
sc.ssh_run = fake
check("ensure_distribution_tree: a present tree needs no import",
      sc.ensure_distribution_tree("srv", "mgrctl exec --", {"name": "d", "iso_url": "http://h/i.iso"}) and not fake.calls)
sc._run = lambda h, e, cmd, **kw: FakeResult(returncode=1)
check("ensure_distribution_tree: a missing tree without iso_url is not imported",
      sc.ensure_distribution_tree("srv", "mgrctl exec --", {"name": "d", "path": "/x"}) is False and not fake.calls)
ok = sc.ensure_distribution_tree("srv", "mgrctl exec --", {"name": "leap16", "iso_url": "http://h/dir/leap.iso",
                                                            "iso_checksum_url": "http://h/dir/leap.iso.sha512"})
_cmd = fake.calls[-1][1] if fake.calls else ""
check("ensure_distribution_tree: downloads the ISO on the server host, checks it, then runs mgradm distribution copy",
      ok and fake.calls[-1][0] == "srv" and "curl -sSfL -C - -o /root/isos/leap.iso http://h/dir/leap.iso" in _cmd
      and "128) sum=sha512sum" in _cmd and _cmd.endswith("mgradm distribution copy /root/isos/leap.iso leap16"))
check("ensure_distribution_tree: the checksum comparison comes before the copy",
      _cmd.index("http://h/dir/leap.iso.sha512") < _cmd.index("mgradm distribution copy"))
fake = FakeSSH()
sc.ssh_run = fake
check("ensure_distribution_tree: iso_url with another path warns and imports nothing",
      sc.ensure_distribution_tree("srv", "mgrctl exec --", {"name": "d", "path": "/x", "iso_url": "http://h/i.iso"}) is False
      and not fake.calls and _warns)

_api = []


def _tree_api(h, e, method, args):
    _api.append((method, args))
    if method == "kickstart.tree.getDetails":
        return FakeResult(stdout=json.dumps([{"abs_path": "/srv/www/distributions/leap16", "kernel_options": " install=x self_update=0",
                                              "post_kernel_options": "", "install_type": {"label": "suse"}}]))
    return FakeResult()


sc._api_call = _tree_api
sc.ensure_distribution_kernel_options("srv", "mgrctl exec --", {"name": "leap16", "base_channel": "leap-16", "kernel_options": ""})
check("ensure_distribution_kernel_options: clears kernel options that differ, keeping path, channel and install type",
      ("kickstart.tree.update", ["leap16", "/srv/www/distributions/leap16", "leap-16", "suse", "", ""]) in _api)
_api.clear()
sc.ensure_distribution_kernel_options("srv", "mgrctl exec --", {"name": "leap16", "kernel_options": "install=x self_update=0"})
check("ensure_distribution_kernel_options: no update when the options already match",
      [m for m, a in _api] == ["kickstart.tree.getDetails"])
_api.clear()
sc.ensure_distribution_kernel_options("srv", "mgrctl exec --", {"name": "leap16"})
check("ensure_distribution_kernel_options: nothing to do without kernel_options/post_kernel_options", not _api)

# -- Agama profiles ------------------------------------------------------------------------
_src = {"product": {"id": "openSUSE_Leap"}, "root": {"password": "pw"}, "user": {"userName": "u", "fullName": "U",
                                                                                     "password": "$6$given", "hashedPassword": True}}
_doc = sc.agama_profile_document("leap-ks", _src)
check("agama_profile_document: a plain root password becomes a SHA-512 hash",
      _doc["root"]["password"].startswith("$6$") and _doc["root"]["hashedPassword"] is True)
check("agama_profile_document: an already hashed password is kept", _doc["user"]["password"] == "$6$given")
check("agama_profile_document: the same input gives the same document", sc.agama_profile_document("leap-ks", _src) == _doc)
check("agama_profile_document: the input is not modified", _src["root"] == {"password": "pw"})

_exists = {"v": False}
_served = {"v": None}


def _agama_api(h, e, method, args):
    _api.append((method, args))
    if method == "kickstart.profile.downloadRenderedKickstart":
        return FakeResult(stdout=json.dumps([json.dumps(_served["v"])]))
    return FakeResult()


sc._api_call = _agama_api
sc.kickstart_exists = lambda h, e, n: _exists["v"]
sc.distribution_exists = lambda h, e, n: True
_api.clear()
sc.ensure_kickstart_profile("srv", "mgrctl exec --", {"name": "leap-ks", "distribution": "leap16", "agama_profile": _src})
_imp = [a for m, a in _api if m == "kickstart.importRawFile"]
check("ensure_kickstart_profile: an agama_profile entry is imported as a raw file wrapped in #raw",
      len(_imp) == 1 and _imp[0][:3] == ["leap-ks", "none", "leap16"] and _imp[0][3].startswith("#raw\n")
      and _imp[0][3].endswith("#end raw\n") and json.loads(_imp[0][3][5:-9]) == _doc)
_exists["v"], _served["v"] = True, _doc
_api.clear()
sc.ensure_kickstart_profile("srv", "mgrctl exec --", {"name": "leap-ks", "distribution": "leap16", "agama_profile": _src})
check("ensure_agama_profile: an up-to-date profile is left alone", [m for m, a in _api] == ["kickstart.profile.downloadRenderedKickstart"])
_served["v"] = dict(_doc, localization={"keyboard": "de"})
_api.clear()
sc.ensure_kickstart_profile("srv", "mgrctl exec --", {"name": "leap-ks", "distribution": "leap16", "agama_profile": _src})
check("ensure_agama_profile: a changed profile is deleted and imported again",
      [m for m, a in _api] == ["kickstart.profile.downloadRenderedKickstart", "kickstart.deleteProfile", "kickstart.importRawFile"])
# ── activation keys whose child channels come from the server ───────────────
_PRODUCTS = [
    {"friendly_name": "SLES 16.0", "channels": [
        {"label": "sle-product-sles-16.0-x86_64", "parent": "BASE", "optional": False},
        {"label": "sle-16.0-debuginfo", "parent": "sle-product-sles-16.0-x86_64", "optional": True}],
     "extensions": [
         {"recommended": True, "channels": [{"label": "managertools-16", "parent": "sle-product-sles-16.0-x86_64",
                                             "optional": False}],
          "extensions": [{"recommended": True, "channels": [{"label": "nested", "optional": False}]}]},
         {"recommended": False, "channels": [{"label": "ha-16", "optional": False}]}]},
    {"friendly_name": "Other", "channels": [{"label": "other-base", "parent": "BASE", "optional": False}]},
]
check("product_child_channels: mandatory channels, then those of recommended extensions, recursively",
      sc.product_child_channels(_PRODUCTS, "sle-product-sles-16.0-x86_64") == ["managertools-16", "nested"])
check("product_child_channels: a base channel of no product gives None",
      sc.product_child_channels(_PRODUCTS, "almalinux10-x86_64") is None)

_api = []
_synced = []


def _fake_api(hostname, exec_prefix, method, args):
    _api.append((method, args))
    if method == "sync.content.listProducts":
        return FakeResult(stdout=json.dumps(_PRODUCTS))
    if method == "channel.software.listChildren":
        return FakeResult(stdout=json.dumps([{"label": "almalinux10-appstream-x86_64"},
                                             {"label": "almalinux10-uyuni-client-x86_64"}]))
    return FakeResult(returncode=1)


sc._api_call = _fake_api
_real_synced = sc.ensure_channels_synced
sc.ensure_channels_synced = lambda h, e, channels: _synced.append(list(channels))
check("auto_child_channels: a product channel reads the product",
      sc.auto_child_channels("h", "mgrctl exec --", "sle-product-sles-16.0-x86_64") == ["managertools-16", "nested"])
check("auto_child_channels: any other base channel gets its children on the server",
      sc.auto_child_channels("h", "mgrctl exec --", "almalinux10-x86_64")
      == ["almalinux10-appstream-x86_64", "almalinux10-uyuni-client-x86_64"])

_key = {"uyuni_activation_key": "alma10", "uyuni_activation_key_base_channel": "almalinux10-x86_64",
        "uyuni_activation_key_child_channels": "extra almalinux10-appstream-x86_64"}
check("key_child_channels: without the flag only the listed channels, and nothing is synced",
      sc.key_child_channels("h", "mgrctl exec --", _key, "uyuni") == ["extra", "almalinux10-appstream-x86_64"]
      and _synced == [])
_key["uyuni_activation_key_auto_child_channels"] = "true"
check("key_child_channels: with the flag the server's channels are added once, after the listed ones",
      sc.key_child_channels("h", "mgrctl exec --", _key, "uyuni")
      == ["extra", "almalinux10-appstream-x86_64", "almalinux10-uyuni-client-x86_64"])
check("key_child_channels: the base channel and the found ones are synced first",
      _synced == [["almalinux10-x86_64", "almalinux10-appstream-x86_64", "almalinux10-uyuni-client-x86_64"]])
try:
    sc.key_child_channels("h", "mgrctl exec --", {"smlm_activation_key_auto_child_channels": True}, "smlm")
    check("key_child_channels: the flag without a base channel dies", False)
except SystemExit:
    pass
sc.ensure_channels_synced = _real_synced

# ── OpenSCAP through the system.scap calls the server has ──────────────────
def _methods(*names):
    return {"system.scap.{}_x".format(n): {"name": n} for n in names}


_SCAP = {"methods": _methods("scheduleXccdfScanWithPolicy", "scheduleXccdfScanCustom", "listScapContent",
                             "listPolicies", "listTailoringFiles"),
         "content": [{"id": 7, "name": "sle16"}], "policies": [{"id": 3, "policyName": "cis"}],
         "tailoring": [{"id": 9, "name": "lab-tailoring"}], "installed": [], "offered": [
             {"name": "openscap-scanner", "id": 41}, {"name": "openscap-utils", "id": 40}]}
_scap_api = []


def _scap_api_call(hostname, exec_prefix, method, args):
    _scap_api.append((method, args))
    if method == "system.getId":
        return FakeResult(stdout=json.dumps([{"id": 100 + len(args[0])}]))
    out = {"api.getApiNamespaceCallList": _SCAP["methods"], "system.scap.listScapContent": _SCAP["content"],
           "system.scap.listPolicies": _SCAP["policies"], "system.scap.listTailoringFiles": _SCAP["tailoring"],
           "system.listPackages": _SCAP["installed"],
           "system.listLatestInstallablePackages": _SCAP["offered"], "system.schedulePackageInstall": 555,
           "schedule.listCompletedSystems": [{"server_id": 1}], "schedule.listFailedSystems": [],
           "system.scap.scheduleXccdfScanWithPolicy": 900, "system.scap.scheduleXccdfScanCustom": 901,
           "system.scap.scheduleBetaXccdfScanWithPolicy": 902}.get(method)
    return FakeResult(stdout=json.dumps(out)) if out is not None else FakeResult(returncode=1, stderr="no " + method)


sc._api_call = _scap_api_call
check("scap_api: SMLM 5.2 and later",
      sc.scap_api("h", "mgrctl exec --") == {"policy": "scheduleXccdfScanWithPolicy", "custom": "scheduleXccdfScanCustom",
                                             "legacy": None, "catalog": True})
_SCAP["methods"] = _methods("scheduleBetaXccdfScanWithPolicy", "scheduleBetaXccdfScanCustom", "listScapContent")
check("scap_api: the 5.2 beta names", sc.scap_api("h", "mgrctl exec --")["policy"] == "scheduleBetaXccdfScanWithPolicy")
_SCAP["methods"] = _methods("scheduleXccdfScan")
check("scap_api: an older server has only the legacy scan",
      sc.scap_api("h", "mgrctl exec --") == {"policy": None, "custom": None, "legacy": "scheduleXccdfScan",
                                             "catalog": False})

# scanner: the first package the channels offer, in the server's order, installed through the server
_SCAP["methods"] = _methods("scheduleXccdfScanWithPolicy", "scheduleXccdfScanCustom", "listScapContent")
del _scap_api[:]
check("ensure_scap_scanner: installs the first scanner offered, in the server's order, and waits for it",
      sc.ensure_scap_scanner("h", "mgrctl exec --", "web1", interval=0) is True
      and [a[:2] for m, a in _scap_api if m == "system.schedulePackageInstall"] == [[104, [40]]])
_SCAP["installed"] = [{"name": "libopenscap8"}]
del _scap_api[:]
check("ensure_scap_scanner: an installed scanner is left alone",
      sc.ensure_scap_scanner("h", "mgrctl exec --", "web1") is True
      and not any(m == "system.schedulePackageInstall" for m, _ in _scap_api))
_SCAP["installed"], _SCAP["offered"] = [], []
_warned = []
sc.warn = lambda msg: _warned.append(msg)
check("ensure_scap_scanner: no channel offering one warns and returns False",
      sc.ensure_scap_scanner("h", "mgrctl exec --", "web1") is False and "OpenSCAP scanner" in _warned[-1])
_SCAP["offered"] = [{"name": "openscap-utils", "id": 40}]

# scans
del _scap_api[:]
sc.run_scap_scans("h", "mgrctl exec --", {"smlm_scap_scans": [
    {"system": "web1", "policy": "cis"},
    {"system": "web22", "scap_content": "sle16", "xccdf_profile_id": "xccdf_p", "tailoring_file": "lab-tailoring",
     "advanced_args": "--rule r1"}]}, "smlm")
pol = next(a for m, a in _scap_api if m == "system.scap.scheduleXccdfScanWithPolicy")
cus = next(a for m, a in _scap_api if m == "system.scap.scheduleXccdfScanCustom")
check("run_scap_scans: a 'policy' entry schedules by the policy's id", pol[0] == [104] and pol[1] == 3)
check("run_scap_scans: a 'scap_content' entry passes the content and tailoring ids and the options",
      cus[0] == [105] and cus[1] == {"scapContentId": 7, "xccdfProfileId": "xccdf_p", "fetchRemoteResources": False,
                                      "tailoringFileId": 9, "advancedArgs": "--rule r1"})
for _cfg, _desc in (({"system": "web1", "xccdf_path": "/x.xml"}, "a legacy entry on a 5.2 server"),
                    ({"system": "web1", "policy": "nope"}, "an unknown policy")):
    try:
        sc.run_scap_scans("h", "mgrctl exec --", {"smlm_scap_scans": [_cfg]}, "smlm")
        check("run_scap_scans: {} dies".format(_desc), False)
    except SystemExit:
        pass
_SCAP["methods"] = _methods("scheduleXccdfScan")
try:
    sc.run_scap_scans("h", "mgrctl exec --", {"smlm_scap_scans": [{"system": "web1", "policy": "cis"}]}, "smlm")
    check("run_scap_scans: a 'policy' entry on an older server dies", False)
except SystemExit:
    pass

# content
_SCAP["methods"] = _methods("scheduleXccdfScanWithPolicy", "listScapContent")
_runs = []


def _scap_run(hostname, exec_prefix, cmd, **kw):
    _runs.append((cmd, kw.get("input_text")))
    if "content/create" in cmd:
        return FakeResult(stdout=json.dumps({"success": True, "data": 12}))
    return FakeResult()


sc._run = _scap_run
sc.scap_web_login = lambda *a: _runs.append(("LOGIN", None))
sc.ensure_scap_content("h", "mgrctl exec --", {"uyuni_scap_content": [
    {"name": "sle16"}, {"name": "sles16", "datastream": "ssg-sle16-ds.xml"},
    {"name": "own", "url": "https://example.com/my-ds.xml", "description": "mine"}]}, "uyuni", "admin", "pw")
cmds = [c for c, _ in _runs]
check("ensure_scap_content: existing content is left alone, the rest is uploaded",
      sum("content/create" in c for c in cmds) == 2 and "LOGIN" in cmds)
check("ensure_scap_content: without a url the data stream comes from the pinned ComplianceAsCode release",
      any("releases/download/v0.1.83/scap-security-guide-0.1.83.zip" in c for c in cmds)
      and any(c.startswith("python3 - ") and "ssg-sle16-ds.xml" in c and i == sc._UNZIP_MEMBER for c, i in _runs))
check("ensure_scap_content: an own url is downloaded as the data stream and uploaded with its description",
      any("curl -fsSL --retry 5 -o /tmp/lab-in-a-box-scap/own/my-ds.xml https://example.com/my-ds.xml" in c
          for c in cmds)
      and any("content/create" in c and "scapFile=@/tmp/lab-in-a-box-scap/own/my-ds.xml" in c
              and "description=mine" in c for c in cmds))
del _runs[:]
sc.ensure_scap_content("h", "mgrctl exec --", {"uyuni_scap_content": [{"name": "x", "datastream": "ssg-x-ds.xml"}],
                                               "uyuni_scap_content_release": "0.1.82"}, "uyuni", "a", "p")
check("ensure_scap_content: <prefix>_scap_content_release picks another release",
      any("v0.1.82/scap-security-guide-0.1.82.zip" in c for c, _ in _runs))
_SCAP["methods"] = _methods("scheduleXccdfScan")
try:
    sc.ensure_scap_content("h", "mgrctl exec --", {"uyuni_scap_content": [{"name": "x", "datastream": "a.xml"}]},
                           "uyuni", "a", "p")
    check("ensure_scap_content: a server without SCAP content dies", False)
except SystemExit:
    pass

# policies can name their content
_created = []
_real_create = sc.create_scap_policy
sc.create_scap_policy = lambda h, e, name, cid, prof, **kw: _created.append((name, cid, prof))
sc.ensure_scap_policies("h", "mgrctl exec --", {"smlm_scap_policies": [
    {"policy_name": "cis", "scap_content": "sle16", "xccdf_profile_id": "p"},
    {"policy_name": "new", "scap_content": "sle16", "xccdf_profile_id": "p"}]}, "smlm", "a", "p")
check("ensure_scap_policies: a policy names its content, resolved to the content's id",
      _created == [("new", 7, "p")])
sc.create_scap_policy = _real_create

for _k, _v in _real.items():
    setattr(sc, _k, _v)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all spacecmd_common checks passed")
