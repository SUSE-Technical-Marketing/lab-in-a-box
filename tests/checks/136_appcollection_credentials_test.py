#!/usr/bin/env python3.11
# Every add-on that installs from the SUSE Application Collection resolves its account the same way, and that way
# actually works against a credential file — see 136_appcollection_credentials.sh.
import importlib.util
import sys
import tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import addon_common as ac  # noqa: E402
import appco_common as appco  # noqa: E402
import primary  # noqa: E402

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


def credentials_in(directory, cfg):
    """appco.credentials() with `directory` as the only credential store there is."""
    with mock.patch.object(primary, "_DEFAULT_CREDENTIALS_DIRS", [str(directory)]):
        return appco.credentials(cfg)


# ── the contract resolve_credential() is called under ────────────────────────
# This is the root of the bug these checks exist for: the field map's key is looked up in the credential file and
# its value in the lab definition, so a map written the other way round resolves to "" from both.

store = Path(tempfile.mkdtemp())
(store / "appcollection-lab.yaml").write_text(
    "credential_kind: appcollection\nappcollection_user: file-user\nappcollection_password: file-token\n")

with mock.patch.object(primary, "_DEFAULT_CREDENTIALS_DIRS", [str(store)]):
    right = ac.resolve_credential({}, "appcollection", {"appcollection_user": "x_appcollection_user"})
    wrong = ac.resolve_credential({"x_appcollection_user": "inline"}, "appcollection",
                                  {"x_appcollection_user": "appcollection_user"})
check("resolve_credential reads the credential file by the file's own field name",
      right["appcollection_user"] == "file-user")
check("a field map written the other way round resolves to nothing, from the file and from the lab definition "
      "alike — which is why no add-on builds one by hand any more",
      wrong["x_appcollection_user"] == "")

# ── every add-on that offers the Collection ──────────────────────────────────

addons = sorted(p for p in (_REPO / "scripts").glob("install_*")
                if "appco.credentials(" in p.read_text(errors="replace")
                or "appco_common.credentials(" in p.read_text(errors="replace"))
check("the add-ons that install from the Collection were found", len(addons) >= 10)

for path in addons:
    name = path.name
    documented = set(f["name"] for f in _schema.parse_script(str(path))["fields"])
    for field in ("appcollection_user", "appcollection_password", "appcollection_account"):
        check("{}: documents {}, the credential file's own name for it".format(name, field), field in documented)
    check("{}: documents no prefixed Collection credential field".format(name),
          not [f for f in documented if f.endswith(("_appcollection_user", "_appcollection_password",
                                                     "_appcollection_account"))])

user, password = credentials_in(store, {})
check("a single credential file in the store is used on its own", (user, password) == ("file-user", "file-token"))
check("the account the lab names is read",
      credentials_in(store, {"appcollection_account": "appcollection-lab"}) == ("file-user", "file-token"))
empty = Path(tempfile.mkdtemp())
inline = {"appcollection_user": "inline-user", "appcollection_password": "inline-token"}
check("the add-on's own fields are used when there is no credential file",
      credentials_in(empty, inline) == ("inline-user", "inline-token"))
check("nothing set anywhere gives two empty strings, not an exception", credentials_in(empty, {}) == ("", ""))
check("a value the lab definition sets wins over the credential file",
      credentials_in(store, inline) == ("inline-user", "inline-token"))
check("a field the lab definition leaves unset still comes from the credential file",
      credentials_in(store, {"appcollection_user": "inline-user"}) == ("inline-user", "file-token"))

check("no add-on builds an \"appcollection\" field map of its own any more",
      not [p.name for p in (_REPO / "scripts").glob("install_*")
           if '"appcollection", {' in p.read_text(errors="replace")
           and "credentials(" not in p.read_text(errors="replace")
           and p.name not in ("install_rancher", "install_appcollection")])

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all Application Collection credential checks passed")
