#!/usr/bin/env python3
# Credential field names in every add-on's schema — see 161_credential_field_names.sh.
import importlib.util
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "scripts"))

import setup_credentials  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def _load(path):
    loader = SourceFileLoader(path.name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(path.name, loader))
    loader.exec_module(module)
    return module


_schema = _load(_REPO / "scripts" / "lab_schema")

# The kinds whose fields the credential tools know: each one's own field names, and <kind>_account for the file.
# A field ending in one of these names after a prefix of its own is the prefixed spelling of it.
KINDS = {kind: {name for name, *_ in fields} | {"{}_account".format(kind)}
         for kind, fields in setup_credentials.service_kinds().items()}


def prefixed(field):
    """
    The credential field `field` would be without an add-on prefix in front of it, or "" when it has none: a field
    that is itself one of a kind's own names (azure_openai_api_key) has none.
    """
    known = {f for names in KINDS.values() for f in names}
    if field in known:
        return ""
    for own in sorted(known, key=len, reverse=True):
        if field.endswith("_" + own) and field != own:
            return own
    return ""


check("the credential kinds were read", {"scc", "appcollection", "huggingface", "vhm_aws"} <= set(KINDS))
check("a prefixed field is told from the credential file's own name",
      prefixed("lh_appcollection_user") == "appcollection_user" and prefixed("appcollection_user") == ""
      and prefixed("vhm_aws_account") == "" and prefixed("smlm_scc_product") == ""
      and prefixed("azure_openai_api_key") == "" and prefixed("kagent_openai_api_key") == "openai_api_key")

addons = sorted(p for p in (_REPO / "scripts").glob("install_*") if p.is_file())
offenders, read = [], 0
for path in addons:
    try:
        fields = [f["name"] for f in _schema.parse_script(str(path))["fields"]]
    except Exception:  # noqa: BLE001 — a script lab_schema cannot read declares no fields to name
        continue
    read += 1
    for field in fields:
        own = prefixed(field)
        if own:
            offenders.append("{}: {} (name it {})".format(path.name, field, own))

check("the add-ons' schemas were read, so a pass is not an empty scan ({} of {})".format(read, len(addons)),
      read >= 80)
marked = []
for path in addons:
    try:
        schema = _schema.parse_script(str(path))
    except Exception:  # noqa: BLE001 — as above
        continue
    names = {f["name"] for f in schema["fields"]}
    for f in schema["fields"]:
        kind = f.get("credential")
        if kind and not (f["name"].startswith(kind + "_") and "{}_account".format(kind) in names):
            marked.append("{}: {} (credential: {})".format(path.name, f["name"], kind))
check("every field marked as a credential's is named <kind>_<field> beside a <kind>_account: " + "; ".join(marked),
      not marked)
check("no add-on puts its own prefix in front of a credential field: " + "; ".join(offenders), not offenders)

# ── the "(credential: <kind>)" annotation and the kinds built from it ──────────────────────────────────────────────
import tempfile  # noqa: E402
import credential_kinds  # noqa: E402

_tmp = Path(tempfile.mkdtemp()) / "install_demo"
_tmp.write_text("#!/bin/bash\n# Schema version: 1.0\n# JSON section: \"demo\" — demo\n"
                "#   demo_ns          : namespace (default: demo)\n"
                "#   acme_user        : (credential: acme) account at Acme\n"
                "#   acme_password    : (credential: acme, secret) its password\n"
                "#   acme_account     : name of an \"acme\" credential file\n")
_fields = {f["name"]: f for f in _schema.parse_script(str(_tmp))["fields"]}
check("lab_schema: (credential: <kind>) becomes the field's credential kind, and is not left in its description",
      _fields["acme_user"].get("credential") == "acme" and _fields["acme_user"].get("secret") is False
      and _fields["acme_user"]["description"] == "account at Acme")
check("lab_schema: (credential: <kind>, secret) also marks it secret",
      _fields["acme_password"].get("credential") == "acme" and _fields["acme_password"].get("secret") is True)
check("lab_schema: a field without the annotation has no credential", "credential" not in _fields["demo_ns"])

_kinds = credential_kinds.from_schemas(
    [{"fields": [{"name": "acme_user", "credential": "acme"}, {"name": "acme_token", "credential": "acme"}]},
     {"fields": [{"name": "acme_token", "credential": "acme", "secret": True}, {"name": "other_ns"}]}],
    core={"base": [{"name": "base_key", "secret": True}]})
check("from_schemas: the core kinds first, then each marked field once, secret when any schema says so",
      _kinds == {"base": [{"name": "base_key", "secret": True}],
                 "acme": [{"name": "acme_user", "secret": False}, {"name": "acme_token", "secret": True}]})

check("new_kind_problems: a new lowercase kind with <kind>_<field> fields is accepted",
      credential_kinds.new_kind_problems("acme_cloud", ["acme_cloud_token", "acme_cloud_user"], {"scc"}) == [])
check("new_kind_problems: an existing kind or cloud provider is refused",
      credential_kinds.new_kind_problems("aws", ["aws_key"], {"scc", "aws"}) != [])
check("new_kind_problems: a name that cannot be part of <kind>-<account>.yaml is refused",
      credential_kinds.new_kind_problems("acme-x", ["acme-x_key"]) != []
      and credential_kinds.new_kind_problems("Acme", ["Acme_key"]) != [])
_p = credential_kinds.new_kind_problems("acme", ["token", "acme_account", "acme_t", "acme_t"])
check("new_kind_problems: a field without the kind's prefix, <kind>_account and a repeated field are each refused",
      len(_p) == 3 and "acme_account" in _p[1])
check("new_kind_problems: a kind with no field is refused", credential_kinds.new_kind_problems("acme", []) != [])

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all credential field name checks passed")
