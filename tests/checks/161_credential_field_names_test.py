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
         for kind, fields in setup_credentials.SERVICE_CREDENTIAL_FIELDS.items()}


def prefixed(field):
    """The credential field `field` would be without an add-on prefix in front of it, or "" when it has none."""
    for own in sorted({f for names in KINDS.values() for f in names}, key=len, reverse=True):
        if field.endswith("_" + own) and field != own:
            return own
    return ""


check("the credential kinds were read", {"scc", "appcollection", "huggingface", "vhm_aws"} <= set(KINDS))
check("a prefixed field is told from the credential file's own name",
      prefixed("lh_appcollection_user") == "appcollection_user" and prefixed("appcollection_user") == ""
      and prefixed("vhm_aws_account") == "" and prefixed("smlm_scc_product") == "")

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
check("no add-on puts its own prefix in front of a credential field: " + "; ".join(offenders), not offenders)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all credential field name checks passed")
