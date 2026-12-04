#!/usr/bin/env python3
# libs/lab_secrets.py and the LAB SUMMARY's part of it — see 164_lab_secrets.sh.
import io
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "scripts"))

import lab_secrets  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


d = Path(tempfile.mkdtemp()) / "running_labs"
with mock.patch.object(lab_secrets, "_DEFAULT_DIRS", [str(d)]):
    out = io.StringIO()
    with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
        lab_secrets.report("demo admin password", "pw1")
    check("report: with no run file named, the value is printed", out.getvalue() == "demo admin password: pw1\n")

    run = lab_secrets.run_path("lab1")
    check("run_path: created in the secrets directory, root's only", run.parent == d and oct(run.stat().st_mode & 0o777)
          == "0o600" and oct(d.stat().st_mode & 0o777) == "0o700")
    with mock.patch.dict(os.environ, {lab_secrets.ENV: str(run)}):
        lab_secrets.report("nextcloud admin password (cloud.lab)", "nc-1")
        lab_secrets.report("mcpo API key (n1.lab)", "key-1")
        lab_secrets.report("empty", "")
    saved = lab_secrets.save("lab1")
    check("save: what the run reported, an empty value left out",
          saved == {"nextcloud admin password (cloud.lab)": "nc-1", "mcpo API key (n1.lab)": "key-1"})
    path = lab_secrets.lab_path("lab1")
    check("save: kept in <lab>.yaml, root's only, and the run file is gone",
          path == d / "lab1.yaml" and oct(path.stat().st_mode & 0o777) == "0o600" and not run.exists())
    check("read: the lab's file", lab_secrets.read("lab1") == saved)

    run = lab_secrets.run_path("lab1")
    with mock.patch.dict(os.environ, {lab_secrets.ENV: str(run)}):
        lab_secrets.report("mcpo API key (n1.lab)", "key-2")
    check("save: a second run replaces what it reports again and keeps the rest",
          lab_secrets.save("lab1") == {"nextcloud admin password (cloud.lab)": "nc-1", "mcpo API key (n1.lab)": "key-2"})
    lab_secrets.run_path("lab1")
    check("save: a run that reported nothing leaves the file as it was",
          lab_secrets.save("lab1")["mcpo API key (n1.lab)"] == "key-2")

    check("remove: the lab's file goes", lab_secrets.remove("lab1") is True and not path.exists())
    check("remove: a lab with none is not an error", lab_secrets.remove("lab1") is False and lab_secrets.read("lab1") == {})

# ── the LAB SUMMARY ────────────────────────────────────────────────────────────────────────────────────────────────
sys.argv[0] = str(_REPO / "scripts" / "setup_lab.py")
import setup_lab  # noqa: E402

secrets = {"b label": "S3CR3T-B", "a label": "S3CR3T-A"}
lines = setup_lab._secret_lines(secrets, "/x/lab1.yaml", shared=False)
check("summary: on a terminal, each label with its value, and where they are kept",
      lines == ["Generated secrets (2), kept in /x/lab1.yaml until the lab is destroyed:", "  a label: S3CR3T-A", "  b label: S3CR3T-B"])
lines = setup_lab._secret_lines(secrets, "/x/lab1.yaml", shared=True)
check("summary: in a lab-builder job, whose log its status link shows, no value",
      not any("S3CR3T" in line for line in lines) and "  a label" in lines
      and "user who created this lab" in lines[-1])

# The add-ons whose generated or read-back logins are reported, rather than printed into a log a status link shows.
for name in ("install_nextcloud", "install_seafile", "install_ds389", "install_hermes", "install_mcpo",
             "install_voicestudio", "install_rancher", "install_gitlab", "install_keycloak"):
    code = (_REPO / "scripts" / name).read_text()
    check("{} reports what it generates through lab_secrets".format(name), "lab_secrets.report(" in code)
check("litellm_common reports a podman proxy's master key",
      "lab_secrets.report(" in (_REPO / "libs" / "litellm_common.py").read_text())

src = (_REPO / "scripts" / "destroy_lab.py").read_text()
check("destroy_lab: removes the lab's secrets with its registry entry",
      "lab_secrets.remove(lab_registry.lab_name(lab_file))" in src)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all lab secrets checks passed")
