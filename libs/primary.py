"""
primary.py — Lab definition loading, config parsing, and validation.

Python equivalent of primary_functions.bash.

Typical usage:
    from primary import load_definition, load_config, load_defaults, validate_definition
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

import json
import os
import re
import secrets
import string
import sys
from pathlib import Path


# ── Definition loading ────────────────────────────────────────────────────────

class LabDefinition(dict):
    """
    A loaded lab definition. Behaves as a plain dict for every existing
    read access (.get()/["..."]/.items()/json.dumps()/isinstance(x, dict) —
    every one of the ~40 addons and every library function that reads a
    definition keeps working completely unchanged), but also carries where
    it came from and in what format, as plain instance attributes:

        .source_path  — the file path it was loaded from
        .fmt          — "json" or "yaml", whichever was actually used

    These are attributes, not dict keys, so they never show up in
    .items()/.keys()/iteration or get serialized by json.dumps()/
    yaml.safe_dump() — the dict's own content is always exactly what was
    on disk, nothing extra riding along in it.

    The point: anything holding a `definition` already has everything it
    needs to save a change back later (see save_definition() below) without
    a separate path/format argument threaded through every function in the
    call chain — logic that mutates a value (e.g. backends.py's MAC-
    conflict resolution) shouldn't need to know or care where the file
    lives or what format it's in; that's this object's job, not theirs.

    .placeholders holds the "??name" values drop_placeholders() took out of it, {path: value}, which save_definition()
    writes back.
    """

    def __init__(self, data, source_path, fmt):
        super().__init__(data)
        self.source_path = source_path
        self.fmt = fmt
        self.placeholders = {}


# A value starting with this stands for one supplied elsewhere ("??name"): rodeo-cli's secrets, an external credential.
PLACEHOLDER_PREFIX = "??"


def placeholder_paths(data, path=()) -> dict:
    """
    {path: value} of every "??name" value of a mapping in `data`, at any depth (lists included); a path is the tuple
    of keys and list indices that leads to it.
    """
    found = {}
    items = data.items() if isinstance(data, dict) else enumerate(data) if isinstance(data, list) else ()
    for key, value in items:
        if isinstance(data, dict) and isinstance(value, str) and value.strip().startswith(PLACEHOLDER_PREFIX):
            found[path + (key,)] = value
        elif isinstance(value, (dict, list)):
            found.update(placeholder_paths(value, path + (key,)))
    return found


def _parent(data, path):
    """The container `path` (see placeholder_paths()) ends in, or None when it no longer exists."""
    for key in path[:-1]:
        try:
            data = data[key]
        except (KeyError, IndexError, TypeError):
            return None
    return data if isinstance(data, dict) else None


def drop_placeholders(definition) -> None:
    """
    Take every "??name" value out of LabDefinition `definition`, into its .placeholders: what the lab leaves to be
    supplied elsewhere is unset for whatever reads it, so a placeholder is never used as the value itself. A
    credential's is then filled from the credential store (addon_common.resolve_credential()); any other field gets
    its default or a generated value.
    """
    found = placeholder_paths(definition)
    for path in found:
        del _parent(definition, path)[path[-1]]
    definition.placeholders.update(found)


def wants_help(argv: list) -> bool:
    """Whether --help or -h appears anywhere in argv, the arguments after the program name."""
    return "--help" in argv or "-h" in argv


def load_definition(path):
    """
    Load a lab definition from a JSON or YAML file. Dies (SystemExit) on any
    parse failure — for the graceful, non-dying equivalent used by preflight/
    --validate paths that need to fold a parse failure into their own issue
    list, see try_load_definition() below (this function is a thin wrapper
    around it).

    Returns a LabDefinition (see above) without its "??name" placeholders
    (drop_placeholders()); try_load_definition() keeps them, for a
    validation that reports them. YAML input requires pyyaml
    (pip install pyyaml). Falls back to YAML parsing if the file is not
    valid JSON.
    """
    definition, error = try_load_definition(path)
    if error:
        _die(error)
    drop_placeholders(definition)
    return definition


def try_load_definition(path):
    """
    Format-detecting lab-definition parse that never dies: returns
    (definition, error) where exactly one of the two is None/empty.
    `definition`, when present, is a LabDefinition (see above) — it already
    knows its own source path and format, so nothing downstream needs to
    re-derive or re-pass either.

    Detection mirrors load_definition(): a .yaml/.yml extension parses as
    YAML directly; anything else is tried as JSON first, falling back to
    YAML if that fails (so an extensionless or oddly-named file still works
    either way). YAML parsing (including the fallback) requires pyyaml.
    """
    p = Path(path)
    if not p.exists():
        return None, "Lab definition file '{}' not found".format(path)

    try:
        text = p.read_text()
    except OSError as e:
        return None, "could not read '{}': {}".format(path, e)

    is_yaml_ext = p.suffix.lower() in (".yaml", ".yml")

    json_error = None
    if not is_yaml_ext:
        try:
            return LabDefinition(json.loads(text), path, "json"), None
        except json.JSONDecodeError as e:
            json_error = e

    try:
        import yaml
    except ImportError:
        return None, (
            "PyYAML is required to parse '{}' as YAML.\n"
            "Install it with:  pip install pyyaml".format(path)
        )

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        if json_error is not None:
            return None, (
                "'{}' is not valid JSON ({}) or YAML ({})".format(path, json_error, e)
            )
        return None, "YAML syntax error in '{}': {}".format(path, e)

    if not isinstance(data, dict):
        return None, "'{}' does not contain a mapping at the top level".format(path)

    return LabDefinition(data, path, "yaml"), None


def node_name_domain(definition) -> str:
    """
    The domain the lab's node names share, used as mydomain by a lab that sets none: the part of each name after its
    first dot. Nodes that set their own mydomain are left out. Returns "" when no remaining name is an FQDN, so the
    caller falls back to the automation node's own domain. Raises ValueError when the names do not all share one
    domain, a mix of FQDNs and short names included.
    """
    names = [n for n, cfg in (definition.get("nodes") or {}).items() if not (cfg or {}).get("mydomain")]
    domains = {n.split(".", 1)[1] if "." in n else "" for n in names}
    if not domains - {""}:
        return ""
    if len(domains) == 1:
        return domains.pop()
    raise ValueError("cannot determine the default domain name: the node names use {}; please specify it with "
                     "mydomain".format(", ".join(sorted(d or "short names" for d in domains))))


def default_domain(definition, lab_name: str) -> str:
    """
    The common.mydomain a lab is given when it is written, or "" when it needs none. A lab that names a domain
    anywhere (common, a node or kcluster mydomain, FQDN node names) keeps resolving it as it does without one, so it
    needs none, unless one of its kclusters sets no mydomain and common sets none either. The value is the domain the
    node names share, else "<lab name>-<6 random characters>.lab" ("lab" for a lab without a usable name).
    A lab without nodes or kclusters needs none. Node names in different domains give "", so the preflight still
    reports them.
    """
    common = definition.get("common") or {}
    if common.get("mydomain"):
        return ""
    nodes = list((definition.get("nodes") or {}).values())
    kclusters = list((definition.get("kclusters") or {}).values())
    if not nodes and not kclusters:
        return ""
    try:
        shared = node_name_domain(definition)
    except ValueError:
        return ""
    named = bool(shared) or any((cfg or {}).get("mydomain") for cfg in nodes + kclusters)
    if named and all((cfg or {}).get("mydomain") for cfg in kclusters):
        return ""
    if shared:
        return shared
    label = re.sub(r"[^a-z0-9]+", "-", str(lab_name or "").lower()).strip("-")[:40].strip("-") or "lab"
    suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(6))
    return "{}-{}.lab".format(label, suffix)


def save_definition(definition):
    """
    Persist a change made to an in-memory `definition` (a LabDefinition, or
    any dict-like object carrying .source_path/.fmt attributes in the same
    shape). Returns the path actually written.

    Deliberately does NOT overwrite .source_path itself: this project's
    lab definitions are sometimes hand-edited (comments, specific
    formatting), and a plain json.dumps()/yaml.safe_dump() round-trip would
    silently discard all of that. Instead, writes to
    "<source_path>.system_modified.<fmt>" — a clearly-named sibling file the
    operator can review and merge back manually. The original file is never
    touched. A definition read from such a sibling file is saved back to it.

    This is the ONLY place a lab-definition-mutating change gets written to
    disk — a caller that needs to persist something (e.g. backends.py's
    MAC-conflict resolution, generating a new MAC) mutates the in-memory
    `definition` directly and calls this; there is no re-reading of the
    source file anywhere in that path, ever — the in-memory `definition` IS
    the current, authoritative state.

    Dies (SystemExit) if pyyaml is required and missing, same as
    load_definition().
    """
    path = definition.source_path
    fmt = definition.fmt
    suffix = ".system_modified.{}".format(fmt)
    data = json.loads(json.dumps(dict(definition)))
    for key_path, value in (getattr(definition, "placeholders", None) or {}).items():
        parent = _parent(data, key_path)
        if parent is not None:
            parent.setdefault(key_path[-1], value)
    output_path = path if str(path).endswith(suffix) else "{}{}".format(path, suffix)

    if fmt == "yaml":
        try:
            import yaml
        except ImportError:
            _die(
                "PyYAML is required to write '{}' as YAML.\n"
                "Install it with:  pip install pyyaml".format(output_path)
            )
        Path(output_path).write_text(yaml.safe_dump(data, sort_keys=False))
    else:
        Path(output_path).write_text(json.dumps(data, indent=2))

    return output_path


# ── Config / defaults loading ─────────────────────────────────────────────────

_DEFAULT_CFG_PATHS      = ["/etc/lab_creation.cfg", "lab_creation.cfg"]
_DEFAULT_DEFAULTS_PATHS = ["/etc/lab_creation.defaults", "lab_creation.defaults"]


def load_config(paths=None):
    """
    Load lab_creation.cfg (node-specific settings: REMOTE_HOST, ROOT_SSH_KEY, VIRT_SRV, …).

    Searches paths in order; uses system + local defaults when paths is None.
    Returns a dict of the parsed key-value pairs.
    Raises SystemExit if no config file is found.
    """
    return _load_shell_vars_file(paths or _DEFAULT_CFG_PATHS, "lab_creation.cfg")


def config_file_exists(paths=None):
    """
    True when a lab_creation.cfg exists in `paths` (the default search path when None) and this process can read
    it. Lets a caller for whom the file is optional skip load_config() rather than take its SystemExit, or, where
    the file is readable by root alone and the caller is not root (the lab-builder's web process), rather than
    take the PermissionError that opening it raises.
    """
    return any(Path(p).is_file() and os.access(str(p), os.R_OK) for p in (paths or _DEFAULT_CFG_PATHS))


def load_defaults(paths=None):
    """
    Load lab_creation.defaults (system-wide defaults: _lib_path, VM_IMG_LOC, delay_min, …).

    Parses only simple KEY=value assignments; skips bash arrays and expressions.
    Returns a dict.
    """
    return _load_shell_vars_file(paths or _DEFAULT_DEFAULTS_PATHS, "lab_creation.defaults")


def load_shell_vars(path):
    """
    Parse an arbitrary simple-shell-variable config file at an exact path
    (unlike load_config/load_defaults, which search a list of default
    locations for a specific filename). Used for config files outside the
    lab_creation.cfg/.defaults pair — e.g. setup_demo_server/automation.cfg or kvm_host.cfg.
    Returns a dict. Raises SystemExit if the file doesn't exist.
    """
    p = Path(path)
    if not p.exists():
        _die("Configuration file '{}' not found".format(path))
    return _parse_shell_vars(p.read_text())


_DEFAULT_CREDENTIALS_DIRS = ["/etc/lab_creation/credentials", "lab_creation-credentials"]
_CLOUD_ACCOUNT_EXTS = [".yaml", ".yml", ".json", ".cfg"]

# Passphrases live here ONLY — process memory, this run's lifetime, never
# written anywhere. Keyed by the resolved account file's absolute path so a
# multi-node setup_lab.py run prompts for a given account's passphrase once,
# not once per node. clear_passphrase_cache() is a test hook; normal code
# never needs to call it.
_PASSPHRASE_CACHE = {}


def clear_passphrase_cache():
    _PASSPHRASE_CACHE.clear()


def credential_file_extensions() -> list:
    """The extensions a credential or cloud-account file is read with, in the order they are tried."""
    return list(_CLOUD_ACCOUNT_EXTS)


def credentials_dirs(config=None):
    """
    Return the search path for credential and cloud-account files: config["CREDENTIALS_PATH"] if it is set, otherwise the
    built-in default and a local development fallback.
    """
    custom = (config or {}).get("CREDENTIALS_PATH")
    if custom:
        return [custom]
    return list(_DEFAULT_CREDENTIALS_DIRS)


def cloud_account_path(name, config=None):
    """First existing file for cloud account `name` — <dir>/<name>.<ext> across
    credentials_dirs(config) x _CLOUD_ACCOUNT_EXTS, or None."""
    for d in credentials_dirs(config):
        for ext in _CLOUD_ACCOUNT_EXTS:
            p = Path(d) / "{}{}".format(name, ext)
            if p.exists():
                return p
    return None


def cloud_account_not_found(name, config=None) -> str:
    """The message for cloud account `name` having no file in any of credentials_dirs(config)."""
    return "cloud account '{}' not found — looked for <name>.{{{}}} in: {}".format(
        name, ",".join(e.lstrip(".") for e in _CLOUD_ACCOUNT_EXTS), ", ".join(credentials_dirs(config)))


def list_cloud_accounts(config=None):
    """
    Return every parseable credentials file under credentials_dirs(config), as (name, cloudtype) pairs. cloudtype is always a
    plaintext top-level field, even in an otherwise encrypted file. This function therefore never decrypts anything and never prompts
    for a passphrase.

    It supports automatic account discovery (see find_cloud_account_for_cloudtype()). A cloud backend with no explicit cloud_account
    uses the matching file, and not the plaintext keys in lab_creation.cfg.

    A file that fails to parse, is not a mapping, or has no cloudtype is skipped. The function inventories the usable files and does
    not validate them. load_cloud_account() reports the real error for a file that is selected.
    """
    accounts = []
    seen = set()
    for d in credentials_dirs(config):
        dirp = Path(d)
        if not dirp.is_dir():
            continue
        for ext in _CLOUD_ACCOUNT_EXTS:
            for p in sorted(dirp.glob("*" + ext)):
                name = p.name[:-len(ext)]
                if name in seen:
                    continue
                try:
                    text = p.read_text()
                    if ext == ".json":
                        data = json.loads(text)
                    elif ext in (".yaml", ".yml"):
                        import yaml
                        data = yaml.safe_load(text)
                    else:
                        data = _parse_shell_vars(text)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                cloudtype = ""
                for k in data:
                    if k.lower() in ("cloudtype", "cloud_type"):
                        cloudtype = str(data[k] or "").strip()
                        break
                if cloudtype:
                    accounts.append((name, cloudtype))
                    seen.add(name)
    return accounts


def find_cloud_account_for_cloudtype(cloudtype, config=None):
    """
    Auto-discovery for backends.resolve_cloud_account()/effective_backend_name():
    when a cloud-backend node has no explicit "cloud_account" set, look for
    a credentials file matching `cloudtype` (e.g. "aws") instead of silently
    using plaintext lab_creation.cfg keys.

    Returns (name_or_None, all_matching_names):
      - exactly one match  -> (that name, [that name]): use it automatically.
      - no matches         -> (None, []): caller falls back to today's
        lab_creation.cfg behaviour — nothing changes for setups that never
        adopted the encrypted store.
      - more than one match -> (None, [name, ...]): genuinely ambiguous —
        the caller should die() with a clear message rather than guess
        which one was intended.
    """
    matches = sorted(name for name, ct in list_cloud_accounts(config) if ct == cloudtype)
    return (matches[0] if len(matches) == 1 else None), matches


def list_service_credentials(config=None):
    """
    Like list_cloud_accounts(), but for non-cloud external-service credentials, such as SCC and the SUSE Application Collection.
    Plaintext values in the lab JSON remain valid.

    Each file's credential_kind, or kind, is read. That marker differs from the cloud account marker, cloudtype. The two concepts share
    the directory, file format and encryption, and a file is one or the other. Unparseable files and files without a marker are
    skipped, as in list_cloud_accounts(). A file the caller may not read (they are root's) counts under the kind its
    <kind>-<account> name gives, so a caller without root, the lab-builder's public Validate, still sees what is stored.
    """
    creds = []
    seen = set()
    for d in credentials_dirs(config):
        dirp = Path(d)
        if not dirp.is_dir():
            continue
        for ext in _CLOUD_ACCOUNT_EXTS:
            for p in sorted(dirp.glob("*" + ext)):
                name = p.name[:-len(ext)]
                if name in seen:
                    continue
                try:
                    text = p.read_text()
                except PermissionError:
                    if "-" in name:
                        creds.append((name, name.split("-", 1)[0]))
                        seen.add(name)
                    continue
                except OSError:
                    continue
                try:
                    if ext == ".json":
                        data = json.loads(text)
                    elif ext in (".yaml", ".yml"):
                        import yaml
                        data = yaml.safe_load(text)
                    else:
                        data = _parse_shell_vars(text)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                kind = ""
                for k in data:
                    if k.lower() in ("credential_kind", "kind"):
                        kind = str(data[k] or "").strip()
                        break
                if kind:
                    creds.append((name, kind))
                    seen.add(name)
    return creds


def find_service_credential_for_kind(kind, config=None):
    """
    Auto-discovery for addon_common.resolve_credential(): when no explicit
    "<kind>_account" is set, look for a credentials file with this
    credential_kind instead of silently falling back to plaintext lab-JSON
    fields. Same (name_or_None, all_matching_names) contract as
    find_cloud_account_for_cloudtype() — exactly one match is used
    automatically, none falls back to plaintext, more than one is
    genuinely ambiguous and the caller should die() rather than guess.
    """
    matches = sorted(name for name, k in list_service_credentials(config) if k == kind)
    return (matches[0] if len(matches) == 1 else None), matches


def _decrypt_value(envelope, cache_key, label, passphrase_prompt, max_attempts=3):
    """
    Decrypt one crypto_store envelope dict, trying a cached passphrase for
    `cache_key` first, then prompting (via passphrase_prompt, defaulting to
    crypto_store.prompt_passphrase) up to max_attempts times. A passphrase
    that works is cached under cache_key for the rest of this process; a
    cached one that DOESN'T fit this particular envelope is evicted, not
    trusted blindly (lets one account's passphrase differ from another's
    even though both happen to be requested in the same run).

    Returns (plaintext_bytes, error) — exactly one is None. Never raises.
    """
    import crypto_store  # lazy: only needed once an ACTUALLY-encrypted value is hit
    prompt_fn = passphrase_prompt or crypto_store.prompt_passphrase

    if cache_key in _PASSPHRASE_CACHE:
        try:
            return crypto_store.decrypt_cascade(_PASSPHRASE_CACHE[cache_key], envelope), None
        except crypto_store.DecryptionError:
            del _PASSPHRASE_CACHE[cache_key]

    # A passphrase in the environment is for a run that cannot be asked (the web UI's "Create lab", a scheduled
    # run). It is tried once: trying the same value again would only waste the attempts. When there is no terminal
    # to fall back to, its failure is the answer.
    # A caller that passes its own passphrase_prompt can ask without a terminal; otherwise asking needs one.
    can_ask = passphrase_prompt is not None or sys.stdin.isatty()
    env_pw = crypto_store.passphrase_from_env()
    if env_pw:
        try:
            plaintext = crypto_store.decrypt_cascade(env_pw, envelope)
        except crypto_store.DecryptionError as e:
            if not can_ask:
                return None, "{}: {} (from ${})".format(label, e, crypto_store.PASSPHRASE_ENV)
            print("The passphrase in ${} does not fit {} — asking instead.".format(
                crypto_store.PASSPHRASE_ENV, label))
        else:
            _PASSPHRASE_CACHE[cache_key] = env_pw
            return plaintext, None
    elif not can_ask:
        return None, ("{}: it is encrypted and there is no terminal to ask for its passphrase — set ${} "
                      "for this run".format(label, crypto_store.PASSPHRASE_ENV))

    last_err = None
    for attempt in range(max_attempts):
        pw = prompt_fn("Passphrase for {}: ".format(label))
        try:
            plaintext = crypto_store.decrypt_cascade(pw, envelope)
        except crypto_store.DecryptionError as e:
            last_err = e
            if attempt < max_attempts - 1:
                print("Wrong passphrase for {} — {} attempt(s) left.".format(
                    label, max_attempts - attempt - 1))
            continue
        _PASSPHRASE_CACHE[cache_key] = pw
        return plaintext, None
    return None, "{}: {}".format(label, last_err)


def try_load_cloud_account(name, config=None, passphrase_prompt=None):
    """
    Load a per-account credentials file without exiting on error. Returns (data, error), where exactly one of the two is None.
    data is a flat dict, with the provider normalised to the key CLOUDTYPE. The preflight uses this, and it reports errors in its own
    issue list.

    Multiple cloud accounts work like multiple KVM hosts. The file is <name>.{yaml,yml,json,cfg} under credentials_dirs(config). It
    carries a cloudtype, such as aws, gcp or hetzner, and the connection keys that the provider's backend reads from lab_creation.cfg,
    for example AWS_REGION.

    Files are encrypted by default, and scripts/setup_credentials.py creates them. Two encrypted shapes are recognised:
      - Whole file: a top-level "encrypted: true" with the crypto_store envelope fields. The decrypted content is a YAML mapping of
        the fields.
      - Field level: some values are envelope dicts ({"encrypted": true, ...}), and the rest stays plain text, for example AWS_REGION.
    A file with a top-level "unencrypted: true" is read without a passphrase. A passphrase is requested only when encrypted content is
    present.
    """
    p = cloud_account_path(name, config)
    if p is None:
        return None, cloud_account_not_found(name, config)

    try:
        text = p.read_text()
    except OSError as e:
        return None, "cloud account '{}' ({}) cannot be read: {}".format(name, p, e.strerror or e)
    try:
        if p.suffix.lower() == ".json":
            data = json.loads(text)
        elif p.suffix.lower() in (".yaml", ".yml"):
            import yaml
            data = yaml.safe_load(text)
        else:
            data = _parse_shell_vars(text)
    except ImportError:
        return None, "cloud account '{}' ({}) needs PyYAML to parse — pip install pyyaml".format(name, p)
    except Exception as e:  # json.JSONDecodeError, yaml.YAMLError, …
        return None, "cloud account '{}' ({}) failed to parse as {}: {}".format(
            name, p, p.suffix.lstrip(".") or "config", e)

    if not isinstance(data, dict):
        return None, "cloud account '{}' ({}) must be a mapping of key: value".format(name, p)

    # Normalise the provider key: accept cloudtype / CLOUDTYPE / cloud_type.
    cloudtype = ""
    for k in list(data.keys()):
        if k.lower() in ("cloudtype", "cloud_type"):
            cloudtype = str(data.pop(k) or "").strip()
    if not cloudtype:
        return None, "cloud account '{}' ({}) has no 'cloudtype' — set it to aws, gcp, hetzner, …".format(name, p)

    data.pop("unencrypted", None)  # informational only — see docstring
    data.pop("schema_version", None)

    if data.get("encrypted") is True:
        plaintext, err = _decrypt_value(data, str(p), "cloud account '{}'".format(name), passphrase_prompt)
        if err:
            return None, err
        import yaml
        try:
            inner = yaml.safe_load(plaintext.decode("utf-8")) or {}
        except yaml.YAMLError as e:
            return None, "cloud account '{}' ({}) decrypted, but the plaintext isn't valid YAML: {}".format(
                name, p, e)
        if not isinstance(inner, dict):
            return None, "cloud account '{}' ({}) decrypted payload must be a mapping".format(name, p)
        data = inner
    else:
        # Field-level (mode B): any value that is itself an envelope dict
        # gets decrypted in place; everything else (region, profile name, …)
        # stays exactly as written.
        for key in list(data.keys()):
            val = data[key]
            if isinstance(val, dict) and val.get("encrypted") is True:
                plaintext, err = _decrypt_value(
                    val, "{}::{}".format(p, key), "{} ({})".format(key, name), passphrase_prompt)
                if err:
                    return None, err
                data[key] = plaintext.decode("utf-8")

    data["CLOUDTYPE"] = cloudtype
    return data, None


def load_cloud_account(name, config=None):
    """Dying wrapper over try_load_cloud_account() — used by get_backend()/
    effective_backend_name(), where a bad account reference (including a
    wrong passphrase after retries) is fatal."""
    data, error = try_load_cloud_account(name, config=config)
    if error:
        _die(error)
    return data


def try_load_service_credential(name, config=None, passphrase_prompt=None):
    """
    Non-dying load of a named external-service credential file (SCC,
    Application Collection, …) — the credential_kind-marked counterpart of
    try_load_cloud_account() above; see that function's own docstring for
    the two encrypted shapes this also recognises (whole-file vs
    field-level), the CREDENTIALS_PATH lookup, and the unencrypted:true
    opt-out — all identical here, just keyed off 'credential_kind'/'kind'
    instead of 'cloudtype'/'cloud_type'. Returns (data, error) where data,
    when present, is a flat dict with the kind normalised under the key
    "CREDENTIAL_KIND" and every other field exactly as the file (or its
    decrypted payload) defines it — no further translation: a kind's own
    canonical field names (e.g. "scc_user"/"scc_password" for kind "scc")
    are whatever the caller's field_map (see addon_common.resolve_credential())
    expects them to be.
    """
    p = cloud_account_path(name, config)
    if p is None:
        return None, ("credential '{}' not found — looked for <name>.{{{}}} in: {}".format(
            name, ",".join(e.lstrip(".") for e in _CLOUD_ACCOUNT_EXTS),
            ", ".join(credentials_dirs(config))))

    text = p.read_text()
    try:
        if p.suffix.lower() == ".json":
            data = json.loads(text)
        elif p.suffix.lower() in (".yaml", ".yml"):
            import yaml
            data = yaml.safe_load(text)
        else:
            data = _parse_shell_vars(text)
    except ImportError:
        return None, "credential '{}' ({}) needs PyYAML to parse — pip install pyyaml".format(name, p)
    except Exception as e:
        return None, "credential '{}' ({}) failed to parse as {}: {}".format(
            name, p, p.suffix.lstrip(".") or "config", e)

    if not isinstance(data, dict):
        return None, "credential '{}' ({}) must be a mapping of key: value".format(name, p)

    kind = ""
    for k in list(data.keys()):
        if k.lower() in ("credential_kind", "kind"):
            kind = str(data.pop(k) or "").strip()
    if not kind:
        return None, "credential '{}' ({}) has no 'credential_kind' — set it to scc, appcollection, …".format(
            name, p)

    data.pop("unencrypted", None)
    data.pop("schema_version", None)

    if data.get("encrypted") is True:
        plaintext, err = _decrypt_value(data, str(p), "credential '{}'".format(name), passphrase_prompt)
        if err:
            return None, err
        import yaml
        try:
            inner = yaml.safe_load(plaintext.decode("utf-8")) or {}
        except yaml.YAMLError as e:
            return None, "credential '{}' ({}) decrypted, but the plaintext isn't valid YAML: {}".format(
                name, p, e)
        if not isinstance(inner, dict):
            return None, "credential '{}' ({}) decrypted payload must be a mapping".format(name, p)
        data = inner
    else:
        for key in list(data.keys()):
            val = data[key]
            if isinstance(val, dict) and val.get("encrypted") is True:
                plaintext, err = _decrypt_value(
                    val, "{}::{}".format(p, key), "{} ({})".format(key, name), passphrase_prompt)
                if err:
                    return None, err
                data[key] = plaintext.decode("utf-8")

    data["CREDENTIAL_KIND"] = kind
    return data, None


def load_service_credential(name, config=None):
    """Dying wrapper over try_load_service_credential() — used by
    addon_common.resolve_credential(), where a bad account reference
    (including a wrong passphrase after retries) is fatal."""
    data, error = try_load_service_credential(name, config=config)
    if error:
        _die(error)
    return data


def _load_shell_vars_file(search_paths, name):
    for candidate in search_paths:
        p = Path(candidate)
        if p.exists():
            import migrations  # lazy: migrations.py imports primary at its own top, so this stays local to avoid a cycle
            lines = migrations.ensure_current_shell_config(p, "config:" + name)
            return _parse_shell_vars("\n".join(lines))
    _die("Configuration file '{}' not found in: {}".format(name, ", ".join(search_paths)))


_VAR_REF_RE = re.compile(r'\$\{(\w+)\}|\$(\w+)')


def _parse_shell_vars(text):
    """
    Parse KEY=value and KEY="value" assignments from a bash config file. Comments, declare statements, arrays and command
    substitutions are skipped.

    ${VAR} and $VAR references to keys parsed earlier in the same file are expanded, in order, as bash does with source. For example,
    lab_creation.cfg.example uses REMOTE_HOST inside VIRT_SRV. A reference that is not defined earlier falls back to the process
    environment. An unresolvable reference is left as it is. Returns a dict.
    """
    result = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if any(line.startswith(kw) for kw in ("declare", "export declare", "typeset")):
            continue
        match = re.match(r'^([A-Za-z_][A-Za-z0-9_]*)=(.*)', line)
        if not match:
            continue
        key, raw = match.group(1), match.group(2).strip()
        if raw.startswith("(") or "$(" in raw or "`" in raw:
            continue
        if raw and raw[0] in ('"', "'"):
            # Quoted value: the value ends at the matching closing quote —
            # anything after that (e.g. a trailing " # comment") is not part
            # of it. A naive "first char == last char" check breaks on lines
            # like `KEY='value' # comment`, since the line's last character
            # is then the comment's, not the closing quote.
            quote = raw[0]
            end = raw.find(quote, 1)
            raw = raw[1:end] if end != -1 else raw[1:]
        else:
            # Unquoted: bash treats " #" (space then hash) as the start of a
            # trailing comment.
            comment_at = raw.find(" #")
            if comment_at != -1:
                raw = raw[:comment_at].rstrip()

        def _expand(m):
            name = m.group(1) or m.group(2)
            if name in result:
                return result[name]
            return os.environ.get(name, m.group(0))

        raw = _VAR_REF_RE.sub(_expand, raw)
        result[key] = raw
    return result


# ── Validation ────────────────────────────────────────────────────────────────

def validate_definition(definition, path):
    """
    Check a loaded lab definition for obvious structural errors.
    Raises SystemExit on fatal problems; prints warnings for non-fatal issues.
    """
    if not definition.get("nodes"):
        _die("'{}' has no 'nodes' section".format(path))

    if "cluster" in definition and "kclusters" not in definition:
        _warn(
            "'{}' uses the legacy single-cluster 'cluster' format. "
            "K8s setup requires the 'kclusters' + per-node 'kcluster' format.".format(path)
        )

    kclusters = definition.get("kclusters", {})
    for vm_name, node_cfg in definition.get("nodes", {}).items():
        ref = node_cfg.get("kcluster", "")
        if ref and ref not in kclusters:
            _die(
                "Node '{}' references kcluster '{}' "
                "which is not defined in 'kclusters'".format(vm_name, ref)
            )


# ── Internal helpers ──────────────────────────────────────────────────────────

def _die(msg):
    print("\033[1;91mERROR:\033[0m {}".format(msg), file=sys.stderr)
    raise SystemExit(1)


def _warn(msg):
    print("\033[1;33mWARNING:\033[0m {}".format(msg), file=sys.stderr)
