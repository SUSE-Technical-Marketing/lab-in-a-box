#!/usr/bin/env python3
# Part of lab-in-a-box — the secrets a running lab's add-ons generated, kept until the lab is destroyed.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/lab_secrets.py: the passwords and keys add-ons generate because the lab left them unset, for the operator.

An add-on that generates a value somebody needs to log in or call it (an admin password, an API key) reports it with
report(). Under setup_lab.py, which names a run file in $LAB_SECRETS_FILE, it is appended there; run on its own, the
add-on prints it. At the end of the run setup_lab.py merges the run file into the lab's file under secrets_dir(),
root's only, and the LAB SUMMARY shows it; destroy_lab.py removes that file with the lab.

    secrets_dir()          -> the directory of the running labs' files
    lab_path(lab)        -> <lab>.yaml in it, lab being lab_registry.lab_name()
    run_path(lab)        -> the run file setup_lab.py names in $LAB_SECRETS_FILE
    report(label, value)         -> record one generated value
    save(lab)            -> merge the run file into the lab's file; {label: value}
    read(lab)            -> the lab's file; {label: value}
    remove(lab)          -> delete the lab's file and any run file

The lab's file is a JSON object, label to value, which is also YAML. A label says what the value is and where it
applies: "nextcloud admin password (cloud.c1.mydemo.lab)".
"""

__version__ = "__LABVERSION__"

import json
import os
from pathlib import Path

ENV = "LAB_SECRETS_FILE"

# The first that exists is used; the second is a checkout's or a test container's, as lab_registry's is.
_DEFAULT_DIRS = ["/var/lib/lab_creation/secrets/running_labs", "lab_creation-secrets/running_labs"]


def secrets_dir() -> Path:
    """The first of the built-in locations that exists, else the first, created on the next run."""
    for candidate in _DEFAULT_DIRS:
        if Path(candidate).is_dir():
            return Path(candidate)
    return Path(_DEFAULT_DIRS[0])


def lab_path(lab: str) -> Path:
    """The file lab `lab`'s generated secrets are kept in."""
    return secrets_dir() / "{}.yaml".format(lab)


def run_path(lab: str) -> Path:
    """The file one run of lab `lab` collects its add-ons' report() calls in, created root's only and empty."""
    d = secrets_dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = d / ".{}.run".format(lab)
    os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
    return path


def report(label: str, value: str) -> None:
    """
    Record `value`, which an add-on generated, under `label`: one JSON line appended to $LAB_SECRETS_FILE, so add-ons
    running side by side never overwrite each other's; printed when no run names a file. An empty value is ignored.
    """
    if not value:
        return
    path = os.environ.get(ENV)
    if not path:
        print("{}: {}".format(label, value))
        return
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as fh:
        fh.write(json.dumps({"label": str(label), "value": str(value)}) + "\n")


def read(lab: str) -> dict:
    """Lab `lab`'s generated secrets, {label: value}; {} when it has none or the file cannot be read."""
    try:
        data = json.loads(lab_path(lab).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(lab: str) -> dict:
    """
    Merge lab `lab`'s run file into its file, a value reported again replacing the old one, delete the run file and
    return everything the file now holds. What an earlier run reported stays: a value an add-on keeps on a re-run is
    not reported again.
    """
    run = secrets_dir() / ".{}.run".format(lab)
    secrets = read(lab)
    try:
        lines = run.read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("label"):
            secrets[str(item["label"])] = str(item.get("value", ""))
    if lines:
        path = lab_path(lab)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(secrets, indent=2, sort_keys=True) + "\n")
    try:
        run.unlink()
    except OSError:
        pass
    return secrets


def remove(lab: str) -> bool:
    """Delete lab `lab`'s file and any run file left over; whether there was a file to delete."""
    try:
        (secrets_dir() / ".{}.run".format(lab)).unlink()
    except OSError:
        pass
    try:
        lab_path(lab).unlink()
    except OSError:
        return False
    return True
