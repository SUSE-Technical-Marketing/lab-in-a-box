"""
addon_common.py — shared CLI scaffolding for install_<addon> scripts.

Every install_<addon> script (bash and now python) follows the same pattern:
--version/-v, --validate <json>, --help (prints the script's own "JSON
section:" doc comment), and --input-definition/--schema (delegates to
lab_schema, which parses that same comment block — language-agnostic, since
it just reads "#"-prefixed lines, so it works unchanged on these .py ports).
Extracted here once instead of duplicated in all 40 scripts, mirroring how
the bash versions duplicate ~30 lines of identical _vreq/_vns/_vver/_vurl/
_vbool/_vport function bodies in every single script.
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

import importlib.util
import json
import os
import posixpath
import re
import shlex
import shutil
import sys
import uuid
from importlib.machinery import SourceFileLoader
from pathlib import Path

import primary
import versions
from lab_creation import ssh_run, die, _RED, _RESET

# Exit code for "this addon's dependency on another addon in the SAME lab isn't satisfied YET, but
# might be once the rest of this cluster's/node's addon list finishes running" — sysexits.h's
# EX_TEMPFAIL, a real, pre-existing Unix convention, not an invented number. Distinct from a plain
# die()'s exit 1 (a genuine, non-retriable failure): the dispatch loops in scripts/setup_lab.py
# (_install_cluster_addons/phase_vm_addons) treat THIS exit code, and only this one, as "defer and
# retry once other addons have had a chance to run" rather than a hard stop. See die_not_ready()'s
# own docstring for the one safety rule every addon using it must follow.
DEPENDENCY_NOT_READY_EXIT_CODE = 75


def die_not_ready(msg):
    """
    Like lab_creation.die(), but signals "retry me later" to the orchestrator instead of a hard
    failure: prints `msg` and exits with DEPENDENCY_NOT_READY_EXIT_CODE. Use this — never a plain
    die() — when the real reason this addon can't proceed is that another addon in the SAME lab
    (e.g. "rancher" on this same kcluster) hasn't finished yet, but plausibly will, later in this
    same deploy. A real configuration error (missing credential, invalid field, genuinely absent
    dependency with nothing in this lab that could ever provide it) must still use die(): only use
    this for "not yet", never for "not ever".

    Mandatory safety rule for any caller: the check that decides whether to call this must be the
    FIRST thing the addon does, before any mutating action (anything beyond a read-only probe like
    `kubectl get` / `ssh_run(..., check=False)` to look at state). The orchestrator may call this
    addon again from scratch on a later pass, so any mutating work already done before a
    die_not_ready() call would otherwise silently repeat or half-apply on retry. See the
    "Dependencies between addons" section of docs/src/addons.html for the full contract — and
    tests/checks/119_dependency_check_first.sh, which best-effort lints new callers of this
    function for a call ordered before it in the same function (a heuristic, not a proof).
    """
    print("{}ERROR:{} {}".format(_RED, _RESET, msg), file=sys.stderr)
    sys.exit(DEPENDENCY_NOT_READY_EXIT_CODE)


def fetch_nfs_content(hostname, nfs_url):
    """
    Return the text content of a file reached via NFS, as read from `hostname` itself. `nfs_url` is
    "nfs://<server>/<path-to-file>", where everything up to the file's own directory is the NFS
    export to mount (e.g. "nfs://nfs1.mydemo.lab/exports/playbooks/deploy.yml" mounts
    "nfs1.mydemo.lab:/exports/playbooks" and reads "deploy.yml" from it) — a server exporting a finer-
    grained subtree than that parent directory is out of scope here.

    Mounts read-only at a throwaway temporary mountpoint and always unmounts afterward, even on
    failure, so a failed or successful fetch never leaves a stray mount on the target. Dies clearly on
    a malformed URL or if the mount/read itself fails.
    """
    m = re.match(r'^nfs://([^/]+)(/.+)$', nfs_url)
    if not m:
        die("'{}' is not a valid nfs:// URL (expected nfs://<server>/<path-to-file>)".format(nfs_url))
    server, remote_path = m.group(1), m.group(2)
    export_dir = posixpath.dirname(remote_path)
    filename = posixpath.basename(remote_path)
    mount_point = "/tmp/lab_nfs_{}".format(uuid.uuid4().hex[:8])
    script = (
        "set -e\n"
        "mkdir -p {mp}\n"
        "mount -t nfs -o ro {server}:{export} {mp}\n"
        "cat {mp}/{filename}\n"
    ).format(mp=shlex.quote(mount_point), server=shlex.quote(server), export=shlex.quote(export_dir),
             filename=shlex.quote(filename))
    cleanup = "umount {mp} 2>/dev/null; rmdir {mp} 2>/dev/null".format(mp=shlex.quote(mount_point))
    r = ssh_run(hostname, "{}\nrc=$?; {}; exit $rc".format(script, cleanup), check=False, capture=True)
    if r.returncode != 0:
        die("could not read '{}' via NFS on '{}': {}".format(
            nfs_url, hostname, (r.stderr or r.stdout or "").strip()))
    return r.stdout


def namespace_command(namespace):
    """
    The command that makes `namespace` exist whether it does already or not, for an add-on to run on its target.

    `kubectl create namespace` fails when the namespace is there, which makes a second run of an add-on die on its
    own namespace, and `create ... || true` hides every other reason it could fail. Applying it does neither.

    The command rather than the call, so the add-on runs it through its own ssh_run: that is the name its own tests
    stand in for, and a library that reached around them would be tested by nobody.
    """
    return "kubectl create namespace {} --dry-run=client -o yaml | kubectl apply -f -".format(
        shlex.quote(str(namespace)))


# ── Field validators ──────────────────────────────────────────────────────────
# Mirror bash's _vreq/_vns/_vver/_vurl/_vbool/_vport exactly (same jq `// ""`
# semantics via .get(key, ""), same regexes, same [ERROR] message text).

def given(value):
    """`value` as a lab sets it, or "" when it is unset or a "??name" placeholder, which stands for a value still to be
    supplied (an external credential), never for itself."""
    import schema_validate
    return "" if not value or schema_validate.is_placeholder(value) else value


class Validator:
    """
    Accumulates [ERROR] lines against a loaded definition dict, mirroring the
    bash _vf/_ve/_vreq/_vns/_vver/_vurl/_vbool/_vport closures.

    errors : list of "[ERROR] ..." strings printed by run_validate().
    """

    def __init__(self, definition):
        self.definition = definition
        self.errors = []

    def _get(self, section, field):
        return (self.definition.get(section, {}) or {}).get(field, "") or ""

    def vreq(self, section, field):
        """Mirrors _vreq: <section>.<field> is required (no default)."""
        if not self._get(section, field):
            self.errors.append("[ERROR] {}.{} is required (no default)".format(section, field))

    def vns(self, section):
        """Mirrors _vns: <section>.<section>_ns, if set, must be a valid k8s namespace."""
        v = self._get(section, "{}_ns".format(section))
        if v and not re.match(r'^[a-z0-9][a-z0-9-]{0,62}$', str(v)):
            self.errors.append(
                "[ERROR] {0}.{0}_ns='{1}': invalid namespace (lowercase, alphanumeric, hyphens only)".format(
                    section, v))

    def vver(self, section):
        """Mirrors _vver: <section>.<section>_version, if set, must look like X.Y…"""
        v = self._get(section, "{}_version".format(section))
        if v and not re.match(r'^[0-9]+\.[0-9]', versions.normalize(v)):
            self.errors.append(
                "[ERROR] {0}.{0}_version='{1}': not a valid version (expected X.Y…)".format(section, v))

    def vurl_field(self, section, field):
        """<section>.<field>, if set, must start with http(s)://"""
        v = self._get(section, field)
        if v and not re.match(r'^https?://', str(v)):
            self.errors.append(
                "[ERROR] {}.{}='{}': must start with https://".format(section, field, v))

    def vurl(self, section):
        """Mirrors _vurl: <section>.<section>_repo_url, if set, must start with http(s)://"""
        self.vurl_field(section, "{}_repo_url".format(section))

    def vbool(self, section, field):
        """Mirrors _vbool: <section>.<field>, if set, must be 'true' or 'false'."""
        v = self._get(section, field)
        if v and str(v) not in ("true", "false"):
            self.errors.append("[ERROR] {}.{}='{}': must be 'true' or 'false'".format(section, field, v))

    def vport(self, section, field):
        """Mirrors _vport: <section>.<field>, if set, must be a bare integer."""
        v = self._get(section, field)
        if v and not re.match(r'^[0-9]+$', str(v)):
            self.errors.append("[ERROR] {}.{}='{}': must be a port number".format(section, field, v))

    def vsize(self, section, field):
        """<section>.<field>, if set, must be a Kubernetes storage size in whole Mi, Gi or Ti (10Gi)."""
        v = self._get(section, field)
        if v and not re.match(r'^[1-9][0-9]*(Mi|Gi|Ti)$', str(v)):
            self.errors.append("[ERROR] {}.{}='{}': must be a whole number of Mi, Gi or Ti, e.g. 10Gi".format(
                section, field, v))

    def vreq_or_credential(self, section, field, kind, account_field=None):
        """
        Like vreq(), but also satisfied by the external-service credential store (see resolve_credential() below):
        passes when <section>.<field> is set to a value, else as vcredential() decides. A "??name" placeholder is
        no value: it asks for the credential.
        """
        if given(self._get(section, field)):
            return
        self.vcredential(section, field, kind, account_field)

    def vcredential(self, section, field, kind, account_field=None, cfg=None, where=None):
        """
        Whether a "<kind>" credential stands for <section>.<field>: <account_field> (default "<kind>_account") of
        `cfg` (default the section) names a credential file, trusted without decrypting it here (--validate never
        asks for a passphrase; a bad name still fails at run time), or the store holds exactly one file of the kind.
        Otherwise an error: several files, ambiguous without a name, or none, reported as the line
        "[ERROR] [NEED-CREDENTIAL] <kind> <where>: ..." (where defaults to <section>.<field>), which a caller can
        collect by its tag.
        """
        cfg = (self.definition.get(section) or {}) if cfg is None else cfg
        where = where or "{}.{}".format(section, field)
        account_field = account_field or "{}_account".format(kind)
        if given(cfg.get(account_field)):
            return
        _, matches = primary.find_service_credential_for_kind(kind)
        if len(matches) == 1:
            return
        if matches:
            line = "[ERROR] {}: several '{}' credentials are stored ({}): set {}.{} to the one to use".format(
                where, kind, ", ".join(matches), section, account_field)
        else:
            line = ("[ERROR] [NEED-CREDENTIAL] {0} {1}: needs a '{0}' credential and the store holds none: add one with "
                    "setup_credentials.py or the lab-builder's Credentials, set {2}.{3} to one, or set {1}".format(
                        kind, where, section, account_field))
        if line not in self.errors:
            self.errors.append(line)

    def vplaceholders(self, section, fields):
        """
        vcredential() for every "??name" placeholder in a field of `fields` (schema field dicts) marked with a
        credential kind, in the section and in each node's override of it: such a placeholder asks for that
        credential. Any other field's placeholder is left alone.
        """
        kinds = {f["name"]: f["credential"] for f in fields or [] if f.get("credential")}
        configs = [(self.definition.get(section), section)]
        for node, node_cfg in (self.definition.get("nodes") or {}).items():
            for entry in (node_cfg or {}).get("addons") or []:
                if isinstance(entry, dict):
                    configs.append((entry.get(section), "nodes.{}.addons.{}".format(node, section)))
        for cfg, where in configs:
            if not isinstance(cfg, dict):
                continue
            for name, kind in sorted(kinds.items()):
                if name in cfg and cfg[name] and not given(cfg[name]):
                    merged = dict(self.definition.get(section) or {}, **cfg)
                    self.vcredential(section, name, kind, cfg=merged, where="{}.{}".format(where, name))


def require_k8s_name(cfg, field, default):
    """
    Read an addon-config value used as (or interpolated into) a Kubernetes
    namespace/resource name, and validate it at RUNTIME against the same
    lowercase-alphanumeric-plus-hyphens shape Validator.vns() checks.

    Many install_<addon> scripts read a
    "*_ns" (or similarly-shaped resource-name) config value and interpolate
    it, unquoted, directly into remote kubectl/shell commands run over
    ssh_run() — and Validator.vns()'s own format check is never actually
    invoked by the real deploy pipeline (setup_lab.py only calls the
    VM-level validate_lab_definition(), never each addon's own --validate).
    A value containing a shell metacharacter would otherwise reach a real
    remote shell unescaped. Exits with a clear error instead of silently
    interpolating something dangerous — mirrors lab_creation.die()'s
    message style, but kept dependency-free here (addon_common has never
    imported lab_creation) rather than adding a new inter-lib coupling.
    """
    v = str(cfg.get(field) or default)
    if not re.match(r'^[a-z0-9][a-z0-9-]{0,62}$', v):
        print("[ERROR] {} = '{}' is invalid — must be a valid Kubernetes name "
              "(lowercase alphanumeric and hyphens only)".format(field, v), file=sys.stderr)
        sys.exit(1)
    return v


def schema_value_errors(script_path, definition, schema=None):
    """
    The "[ERROR]"/"[WARNING]" lines for this add-on's own values in `definition` — its section and the per-node
    overrides of it — against the types, enums, patterns and bounds its "JSON section:" block declares
    (libs/schema_validate.py). Returns (errors, warnings); an add-on whose block declares no section gives neither.
    `schema` is that block parsed, when the caller has it already.
    """
    import schema_validate

    schema = schema or _lab_schema(script_path).parse_script(script_path)
    section = schema.get("section")
    if not section:
        return [], []
    errors, warnings = [], []
    for finding in schema_validate.addon_findings(definition, section, schema.get("fields")):
        line = "{}: {}".format(finding.where, finding.message)
        (errors if finding.severity == "error" else warnings).append(line)
    return errors, warnings


# ── --check: does the DEPLOYED add-on match the lab definition? ───────────────
# --validate reads the lab file before a deploy; --check looks at what is actually running afterwards. The exit codes
# are the contract: 0 it matches, 1 it does not (with [FAIL] lines), 2 this add-on implements no check.
CHECK_OK, CHECK_MISMATCH, CHECK_UNSUPPORTED = 0, 1, 2


class Checker:
    """
    Accumulates the differences between an add-on's configuration in the lab definition and what is deployed on the
    target. An add-on's check_fn(Checker) does the looking — over SSH, kubectl, helm, an HTTP request, whatever it
    installed with — and reports through these.

    definition : the loaded lab definition.
    vm_name    : the target VM ($_vm_name, as the install gets it), "" when the caller set none.
    clu_name   : the target Kubernetes cluster ($clu_name), "" when there is none.
    problems   : "[FAIL] ..." lines, printed by run_check(); each one is a difference that needs fixing.
    notes      : "[OK] ..." lines, printed too, so a passing check says what it actually looked at.
    """

    def __init__(self, definition, vm_name="", clu_name=""):
        self.definition = definition
        self.vm_name = vm_name
        self.clu_name = clu_name
        self.problems = []
        self.notes = []

    def get(self, section, field, default=""):
        """<section>.<field> from the lab definition, `default` when it is unset — the value the deployment should match."""
        value = (self.definition.get(section, {}) or {}).get(field, "")
        return value if value not in ("", None) else default

    def ok(self, what):
        """Record that `what` matches the definition."""
        self.notes.append("[OK] {}".format(what))

    def fail(self, what, expected=None, found=None):
        """Record that `what` does not match. With `expected`/`found`, the line says both."""
        if expected is None and found is None:
            self.problems.append("[FAIL] {}".format(what))
        else:
            self.problems.append("[FAIL] {}: expected {!r}, found {!r}".format(what, expected, found))

    def helm_release(self, hostname, release, namespace, version="", pods=True):
        """
        The three things nearly every Kubernetes add-on's check wants to know about what it installed: that the Helm
        release is there, that its chart version is the one the lab asked for, and that its pods are running.

        hostname  : the node to ask, which is the one the install ran on (self.vm_name).
        release   : the Helm release name.
        namespace : where it was installed.
        version   : the version the lab asked for, "" when it asked for none (then nothing is compared).
        pods      : check that every pod in `namespace` is Running or Succeeded.

        Returns the release's chart ("name-version") when it is deployed, "" when it is not, so a caller can add
        whatever else only it knows how to look at.
        """
        listed = ssh_run(hostname, "helm -n {} list -o json".format(shlex.quote(namespace)),
                         check=False, capture=True)
        try:
            entries = [e for e in json.loads((listed.stdout or "").strip() or "[]")
                       if e.get("name") == release]
        except ValueError:
            entries = []
        if not entries:
            self.fail("there is no '{}' Helm release in namespace {}".format(release, namespace))
            return ""
        chart = str(entries[0].get("chart", ""))
        status = str(entries[0].get("status", ""))
        if status and status != "deployed":
            self.fail("the '{}' Helm release in {} is {}, not deployed".format(release, namespace, status))
        else:
            self.ok("the '{}' Helm release is deployed in {} ({})".format(release, namespace, chart or "?"))

        if version:
            self.expect("the chart version of '{}'".format(release),
                        str(version).lstrip("v"), chart.rsplit("-", 1)[-1])

        if pods:
            # Readiness, not the pod's phase: a pod is Running from the moment its containers start, so phase alone
            # calls a workload healthy while its own readiness probe is still failing. Confirmed live on
            # 2026-10-17, when every NeuVector pod was Running and both controllers were not ready.
            # awk is POSIX ERE and has no backreferences, so "ready out of total" is compared by splitting the
            # field rather than matched with a pattern.
            bad = ssh_run(hostname, "kubectl -n {} get pods --no-headers 2>/dev/null "
                                    "| awk '$3 == \"Completed\" || $3 == \"Succeeded\" {{next}} "
                                    "{{split($2, a, \"/\"); if (a[1] != a[2] || a[2] == 0) "
                                    "print $1\"(\"$2\",\"$3\")\"}}'".format(
                                        shlex.quote(namespace)), check=False, capture=True)
            not_ready = (bad.stdout or "").split()
            if not_ready:
                self.fail("{} pod(s) in {} are not ready: {}".format(
                    len(not_ready), namespace, ", ".join(not_ready[:6])))
            else:
                self.ok("every pod in {} is ready".format(namespace))
        return chart

    def expect(self, what, expected, found):
        """ok() when `found` equals `expected`, fail() otherwise. Values are compared as text, trimmed."""
        if str(expected).strip() == str(found).strip():
            self.ok("{} is {!r}".format(what, expected))
        else:
            self.fail(what, expected, found)
        return not self.problems


def run_check(json_path, check_fn, plugin=None):
    """
    Load json_path and run `check_fn(Checker)` against what is deployed, printing its [OK] and [FAIL] lines.

    Returns CHECK_OK when everything it looked at matches, CHECK_MISMATCH when something does not (or the file does
    not load), and CHECK_UNSUPPORTED when this add-on implements no check. The target comes from the environment the
    install uses: $_vm_name and $clu_name.
    """
    if check_fn is None:
        print("[SKIP] {}: no --check implemented".format((plugin or {}).get("name") or "this add-on"))
        return CHECK_UNSUPPORTED
    definition, parse_error = primary.try_load_definition(json_path)
    if parse_error:
        print("[FAIL] {}".format(parse_error))
        return CHECK_MISMATCH
    primary.drop_placeholders(definition)
    checker = Checker(definition, os.environ.get("_vm_name", ""), os.environ.get("clu_name", ""))
    try:
        check_fn(checker)
    except Exception as exc:                      # a check must report, never crash the caller
        checker.fail("the check itself failed: {}: {}".format(type(exc).__name__, exc))
    for line in checker.notes:
        print(line)
    for line in checker.problems:
        print(line)
    return CHECK_MISMATCH if checker.problems else CHECK_OK


def run_validate(json_path, check_fn, plugin=None, script_path=None):
    """
    Load json_path (JSON or YAML, auto-detected — see primary.try_load_definition),
    run check_fn(Validator) to populate errors, print them, and return the
    error count as an exit code — mirrors bash's `exit ${_ve}`. check_fn may be
    None (no field checks). With `plugin`, also prints [WARNING] lines for
    versions outside its version matrix (libs/versions.py); warnings do not
    count as errors. With `script_path`, every value this add-on declares is
    also checked against its own schema (schema_value_errors()).
    """
    definition, parse_error = primary.try_load_definition(json_path)
    if parse_error:
        print("[ERROR] {}".format(parse_error))
        return 1
    v = Validator(definition)
    if check_fn is not None:
        check_fn(v)
    if script_path:
        schema = _lab_schema(script_path).parse_script(script_path)
        if schema.get("section"):
            v.vplaceholders(schema["section"], schema.get("fields"))
        schema_errors, schema_warnings = schema_value_errors(script_path, definition, schema)
        v.errors.extend("[ERROR] " + line for line in schema_errors)
        for line in schema_warnings:
            print("[WARNING] " + line)
    for line in v.errors:
        print(line)
    if plugin and plugin.get("versions"):
        import versions
        section = plugin.get("name") or ""
        for w in versions.issues(plugin["versions"], definition.get(section) or {}):
            print("[WARNING] {}: {}".format(section, w))
    return len(v.errors)


# ── --help (self-documenting from the script's own header comment) ──────────

def print_help(script_path, usage=None):
    """
    Mirrors bash's --help: prints a usage line, then re-emits this script's
    own "# JSON section: ..." comment block verbatim (same block lab_schema
    parses for --input-definition/--schema).
    """
    name = Path(script_path).name
    print(usage or "Usage: {} <lab-file> [<vm_name>]".format(name))
    print()
    text = Path(script_path).read_text(errors="replace")
    in_block = False
    for line in text.splitlines():
        if not in_block:
            if line.lstrip().startswith("#") and "JSON section:" in line:
                in_block = True
            else:
                continue
        elif not line.lstrip().startswith("#"):
            break
        # The line that triggers in_block is deliberately printed too (falls
        # through here rather than `continue`), matching bash's awk rule
        # ordering exactly (`/pattern/{p=1}` doesn't skip the rest of that
        # line's rules, including the final `p{print}`).
        print(re.sub(r'^#\s?', '', line))


_lab_schema_mod = None


def _lab_schema(script_path=None):
    """
    lab_schema, loaded in-process: the copy next to script_path when there is one (a repo checkout's scripts/, or the
    deployed /usr/local/bin), else the one on PATH. An explicit SourceFileLoader is required since a deployed lab_schema
    has no .py suffix. Cached like apps.py's own describe() results.
    """
    global _lab_schema_mod
    if _lab_schema_mod is None:
        exe = None
        if script_path:
            beside = Path(script_path).resolve().parent / "lab_schema"
            exe = str(beside) if beside.is_file() else None
        exe = exe or shutil.which("lab_schema")
        if not exe:
            print("[ERROR] lab_schema not found next to {} or in PATH".format(script_path), file=sys.stderr)
            sys.exit(1)
        loader = SourceFileLoader("lab_schema", exe)
        spec = importlib.util.spec_from_loader("lab_schema", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        _lab_schema_mod = mod
    return _lab_schema_mod


def print_schema(script_path, fmt, plugin=None):
    """
    Mirrors bash's --input-definition/--schema: parses script_path's schema
    via lab_schema (in-process, not a subprocess — needed so plugin's
    capabilities can be merged in before printing), attaches plugin's
    capabilities (targets/layers/requires_kubernetes/aux_services — see
    apps.attach_capabilities()) alongside the schema's own fields, then
    emits in the requested format exactly as lab_schema's own CLI would.
    """
    import apps  # deferred: avoids a hard dependency for callers that never hit --schema

    ls = _lab_schema(script_path)
    schema = ls.parse_script(script_path)
    apps.attach_capabilities(schema, plugin or {})
    ls._emit(schema, fmt)
    return 0


# ── Top-level dispatch ────────────────────────────────────────────────────────

def handle_common_args(script_path, version, validate_fn=None, usage=None, plugin=None, check_fn=None):
    """
    Handle --version/-v, --validate <json>, --check <json>,
    --input-definition/--schema and
    --capabilities when they are sys.argv[1], and --help/-h anywhere in the
    arguments (mirrors the identical
    dispatch block at the top of every install_<addon> script). Exits the
    process if one of these matched; otherwise returns None so the caller
    proceeds normally.

    validate_fn : callable(Validator) used for --validate; if None, --validate
                  runs only the checks the add-on's own schema declares
                  (schema_value_errors()) — several addons have no checks of
                  their own, e.g. install_uyuni, install_wordpress.
    check_fn    : callable(Checker) used for --check, which compares what is
                  deployed with this add-on's configuration in the lab
                  (run_check()). If None, --check exits CHECK_UNSUPPORTED
                  saying so; an add-on that passes one declares "check": True
                  in its PLUGIN so a caller knows to ask.
    plugin      : this script's PLUGIN dict (see apps.py), printed as JSON by
                  --capabilities. Pass explicitly rather than having this
                  module go looking for it on the caller's module — every
                  addon already imports addon_common and calls this at the
                  top of main(), so it has PLUGIN in scope to pass. Scripts
                  that don't pass one (not yet classified) print "{}".
    """
    argv = sys.argv[1:]
    if argv and argv[0] in ("--version", "-v"):
        print("{} {}".format(Path(script_path).name, version))
        sys.exit(0)

    if argv and argv[0] == "--validate":
        if len(argv) < 2:
            print("[ERROR] --validate requires a lab file path")
            sys.exit(1)
        sys.exit(run_validate(argv[1], validate_fn, plugin=plugin, script_path=script_path))

    if argv and argv[0] == "--check":
        if len(argv) < 2:
            print("[FAIL] --check requires a lab file path")
            sys.exit(CHECK_MISMATCH)
        sys.exit(run_check(argv[1], check_fn, plugin=plugin))

    import apps  # deferred, as in print_schema()
    status = apps.status_warning(dict(plugin or {}, name=(plugin or {}).get("name") or Path(script_path).stem[8:]))

    if primary.wants_help(argv):
        if status:
            print("STATUS: " + status + "\n")
        print_help(script_path, usage=usage)
        sys.exit(0)

    if argv and argv[0] in ("--input-definition", "--schema"):
        fmt = argv[1] if len(argv) > 1 else "json"
        sys.exit(print_schema(script_path, fmt, plugin=plugin))

    if argv and argv[0] == "--capabilities":
        print(json.dumps(plugin or {}, indent=2))
        sys.exit(0)

    if status:
        from lab_creation import warn
        warn(status)


# ── External-service credentials ────────────────────────────────────────────

def resolve_credential(cfg, kind, field_map, account_key=None, config=None):
    """
    Resolves a named external-service credential (SCC, SUSE Application
    Collection, …) from /etc/lab_creation/credentials/ the same way
    backends.resolve_cloud_account() already does for cloud providers. An addon's own plaintext
    lab-JSON fields remain fully valid and are the fallback whenever no
    matching credentials file is used; this is purely additive.

    Resolution order:
      1. cfg.get(account_key) (default "<kind>_account") names a real
         credentials file with credential_kind == kind -> use it.
      2. No explicit name, but exactly one such file exists -> auto-use it
         (mirrors resolve_cloud_account()'s own auto-discovery).
      3. No explicit name and more than one matching file exists ->
         genuinely ambiguous, die() rather than guess.
      4. Otherwise (no explicit name, zero matching files) -> every field
         comes straight from cfg via field_map.

    kind      : credential_kind to look for, e.g. "scc", "appcollection".
    field_map : {canonical_field: cfg_key} — canonical_field is the kind's
                own credential-file field name (e.g. "scc_user"), cfg_key is
                this addon's own lab-JSON field (e.g. "scc_user") that
                a plaintext fallback (or a mismatched/missing credential
                file's own field) reads. One credential file's canonical
                fields work unchanged across every addon that needs that
                kind, regardless of each addon's own JSON-field prefix.
    account_key : JSON field naming an explicit account (default
                "<kind>_account"). Only meaningful if the caller's own
                schema documents it.

    Returns {canonical_field: value} — every field_map key present, ""
    where genuinely unset everywhere.
    """
    from lab_creation import die

    account_key = account_key or "{}_account".format(kind)
    name = given(cfg.get(account_key))
    if not name:
        found, matches = primary.find_service_credential_for_kind(kind, config)
        if len(matches) > 1:
            die("multiple '{}' credential files match ({}) — set '{}' explicitly".format(
                kind, ", ".join(matches), account_key))
        name = found

    if name:
        data = primary.load_service_credential(name, config)
        return {canon: (given(data.get(canon)) or given(cfg.get(cfg_key)))
                for canon, cfg_key in field_map.items()}
    return {canon: given(cfg.get(cfg_key)) for canon, cfg_key in field_map.items()}


def with_credential(cfg: dict, kind: str, fields) -> dict:
    """
    A copy of an add-on's section `cfg` with each of `fields`, a credential's own field names (scc_user, ...),
    resolved by resolve_credential(): from the "<kind>" credential file cfg's <kind>_account names, or the only one
    in the store, else as the section sets it.
    """
    return dict(cfg, **resolve_credential(cfg, kind, {field: field for field in fields}))


# ── Service DNS ──────────────────────────────────────────────────────────────

def register_service_dns(definition: dict, clu_name: str, fqdn: str) -> None:
    """
    Point `fqdn`, a hostname an add-on exposes under the kcluster's mydomain, at that kcluster's nodes: round-robin A records
    written by add_service_dns() to the local BIND zone and to every REMOTE_DNS_SERVERS server of lab_creation.cfg. A name
    outside mydomain is not registered; a warning names it.

    On a cloud backend, the cluster's own DNS VM (backends.ensure_cloud_dns_vm(), already created by setup_vm.py
    when the node was provisioned) is added to that remote list too — the same server external clients are told
    to use (see the lab's own access instructions), not just automation.mydemo.lab's on-prem BIND, which a cloud
    node's own home network can't reach anyway. Found live 2026-11-06: ollama/open_webui's ingress hostnames were
    only ever written to the on-prem zone, invisible to anyone actually using the AWS-hosted DNS server.
    """
    import k8s
    import backends
    from lab_creation import add_service_dns, warn
    from pathlib import Path

    clu_cfg = k8s.load_kclu_vars(definition, clu_name)
    mydomain = clu_cfg.get("mydomain", "")
    suffix = ".{}".format(mydomain)
    if not mydomain or not fqdn.endswith(suffix) or fqdn == suffix:
        warn("'{}' is not under the lab domain '{}': add its DNS record yourself".format(fqdn, mydomain))
        return
    config = primary.load_config()
    remote = (config.get("REMOTE_DNS_SERVERS") or "").split()

    cluster_nodes = [name for name, cfg in (definition.get("nodes") or {}).items()
                      if cfg.get("kcluster") == clu_name]
    if cluster_nodes:
        vm_name = cluster_nodes[0]
        backend_name = backends.effective_backend_name(definition, config, vm_name)
        if backend_name in backends.CLOUD_BACKEND_NAMES:
            backend = backends.get_backend(definition, config, vm_name, for_existing=True)
            node_cfg = definition.get("nodes", {}).get(vm_name, {}) or {}
            dns_vm_ip = backends.ensure_cloud_dns_vm(
                backend, backend_name, Path("/root/.ssh/id_rsa.pub").read_text().strip(), mydomain,
                node_cfg.get("SOURCE_IMAGE") or node_cfg.get("ISO_IMAGE", ""),
                config.get("LAB_SETUP_PATH", "/srv/www/htdocs/lab_creation"),
                preferred_image=backends.cloud_dns_image(definition, config, vm_name))
            if dns_vm_ip:
                remote.append(dns_vm_ip)

    add_service_dns(definition, clu_name, clu_cfg.get("clu_type", ""), fqdn[:-len(suffix)], mydomain,
                    remote_dns_servers=remote or None)
