#!/usr/bin/env python3
# "??name" placeholders in credential fields — see 163_credential_placeholders.sh.
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import addon_common as ac  # noqa: E402
import primary  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def store(*names):
    """A credential store holding an unencrypted file of each "<kind>-<account>" name, with <kind>_key: from-file."""
    d = Path(tempfile.mkdtemp())
    for name in names:
        kind = name.split("-", 1)[0]
        (d / "{}.json".format(name)).write_text(json.dumps(
            {"credential_kind": kind, "unencrypted": True, "{}_key".format(kind): "from-file"}))
    return mock.patch.object(primary, "_DEFAULT_CREDENTIALS_DIRS", [str(d)])


def errors(definition, section="demo", field="acme_key", kind="acme"):
    v = ac.Validator(definition)
    v.vreq_or_credential(section, field, kind)
    return v.errors


check("given: a value is itself, unset and a placeholder are empty",
      ac.given("x") == "x" and ac.given("") == "" and ac.given(None) == "" and ac.given("??acme_key") == "")

with store():
    e = errors({"demo": {"acme_key": "??acme_key"}})
check("a placeholder is no value: with no credential of the kind, the kind is reported",
      len(e) == 1 and e[0].startswith("[ERROR] [NEED-CREDENTIAL] acme demo.acme_key: "))
with store("acme-lab"):
    check("the only credential of the kind stands for a placeholder", errors({"demo": {"acme_key": "??acme_key"}}) == [])
with store("acme-a", "acme-b"):
    e = errors({"demo": {"acme_key": "??acme_key"}})
check("several credentials of the kind and no name: ambiguous, the account field named",
      len(e) == 1 and "NEED-CREDENTIAL" not in e[0] and "demo.acme_account" in e[0] and "acme-a, acme-b" in e[0])
with store("acme-a", "acme-b"):
    check("an account named in the lab settles it", errors({"demo": {"acme_key": "??x", "acme_account": "acme-b"}}) == [])
with store():
    e = errors({"demo": {"acme_account": "??acme_account"}})
check("a placeholder account names no file", len(e) == 1 and e[0].startswith("[ERROR] [NEED-CREDENTIAL]"))
with store():
    check("a real value needs no credential", errors({"demo": {"acme_key": "k"}}) == [])

with store("acme-lab"):
    check("resolve_credential: a placeholder takes the credential's value",
          ac.with_credential({"acme_key": "??acme_key"}, "acme", ("acme_key",))["acme_key"] == "from-file")
with store():
    check("resolve_credential: with no credential, a placeholder resolves to nothing, never to its own text",
          ac.with_credential({"acme_key": "??acme_key"}, "acme", ("acme_key",))["acme_key"] == "")

# ── vplaceholders: every credential field the schema marks, in the section and in node overrides ────────────────
fields = [{"name": "acme_key", "credential": "acme"}, {"name": "demo_password"}]
definition = {"demo": {"acme_key": "??acme_key", "demo_password": "??demo_password"},
              "nodes": {"n1": {"addons": [{"demo": {"acme_key": "??acme_key"}}, "other"]}}}
with store():
    v = ac.Validator(definition)
    v.vplaceholders("demo", fields)
check("vplaceholders: each credential placeholder is reported where it is, the section's and the node's",
      sorted(line.split(":")[0] for line in v.errors)
      == ["[ERROR] [NEED-CREDENTIAL] acme demo.acme_key", "[ERROR] [NEED-CREDENTIAL] acme nodes.n1.addons.demo.acme_key"])
with store():
    v = ac.Validator({"demo": {"acme_account": "acme-x"},
                      "nodes": {"n1": {"addons": [{"demo": {"acme_key": "??acme_key"}}]}}})
    v.vplaceholders("demo", fields)
check("vplaceholders: a node override uses the section's account", v.errors == [])

# ── end to end: an add-on's --validate on a lab with a placeholder ────────────────────────────────────────────────
lab = Path(tempfile.mkdtemp()) / "lab.json"
lab.write_text(json.dumps({"buffer": {"buffer_api_key": "??buffer_api_key"}}))
script = str(_REPO / "scripts" / "install_buffer")
out = io.StringIO()
with store(), redirect_stdout(out):
    rc = ac.run_validate(str(lab), None, script_path=script)
check("--validate: a buffer placeholder with no 'buffer' credential fails, naming the kind",
      rc == 1 and "[NEED-CREDENTIAL] buffer buffer.buffer_api_key" in out.getvalue())
out = io.StringIO()
with store("buffer-lab"), redirect_stdout(out):
    rc = ac.run_validate(str(lab), None, script_path=script)
check("--validate: the same lab passes once the store holds a 'buffer' credential", rc == 0)

# ── at run time a placeholder is unset; any outside a credential field is warned about ────────────────────────────
import lab_creation  # noqa: E402

lab = Path(tempfile.mkdtemp()) / "lab.json"
lab.write_text(json.dumps({"common": {"VM_ROOT_PASS": "??root"}, "rancher": {"rancher_initial_pwd": "??pwd", "x": 1},
                           "buffer": {"buffer_api_key": "??buffer_api_key"},
                           "nodes": {"n1": {"addons": [{"rancher": {"rancher_initial_pwd": "??p"}}]}}}))
loaded = primary.load_definition(str(lab))
check("load_definition: no placeholder is left for an add-on to read as its value",
      primary.placeholder_paths(loaded) == {} and loaded["rancher"] == {"x": 1}
      and loaded["nodes"]["n1"]["addons"][0] == {"rancher": {}})
check("load_definition: what it took out is kept, by path",
      loaded.placeholders[("rancher", "rancher_initial_pwd")] == "??pwd" and len(loaded.placeholders) == 4)
raw, _ = primary.try_load_definition(str(lab))
check("try_load_definition: keeps them, for a validation to report", raw["buffer"]["buffer_api_key"] == "??buffer_api_key")
saved = json.loads(Path(primary.save_definition(loaded)).read_text())
check("save_definition: writes the placeholders back", saved["rancher"]["rancher_initial_pwd"] == "??pwd"
      and saved["nodes"]["n1"]["addons"][0]["rancher"]["rancher_initial_pwd"] == "??p")

with mock.patch.object(sys, "argv", [str(_REPO / "scripts" / "setup_lab.py")]):
    warnings = lab_creation.placeholder_warnings(loaded)
check("placeholder_warnings: each placeholder outside a credential field, the lab's own sections included",
      sorted(w.split(":")[0] for w in warnings)
      == ["common.VM_ROOT_PASS", "nodes.n1.addons.0.rancher.rancher_initial_pwd", "rancher.rancher_initial_pwd"])
check("placeholder_warnings: says the value is read as unset", all("read as unset" in w for w in warnings))

# ── a caller that may not read the files (the lab-builder's public Validate) still sees what is stored ──────────
d = Path(tempfile.mkdtemp())
for name in ("scc-main.yaml", "buffer-lab.json"):
    (d / name).write_text("{}")
_read = Path.read_text


def _root_only(self, *a, **kw):
    if self.parent == d:
        raise PermissionError(13, "Permission denied", str(self))
    return _read(self, *a, **kw)


with mock.patch.object(primary, "_DEFAULT_CREDENTIALS_DIRS", [str(d)]), mock.patch.object(Path, "read_text", _root_only):
    listed = primary.list_service_credentials()
    found = primary.find_service_credential_for_kind("scc")
check("list_service_credentials: an unreadable file counts under the kind its <kind>-<account> name gives",
      sorted(listed) == [("buffer-lab", "buffer"), ("scc-main", "scc")] and found == ("scc-main", ["scc-main"]))

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all credential placeholder checks passed")
