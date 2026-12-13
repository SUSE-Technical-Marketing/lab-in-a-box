#!/usr/bin/env python3.11
# Part of lab-in-a-box — look at the locations file and check it against a provider's current places
# Author/s: Raul Mahiques
# License: GPLv3

"""
lab_locations.py — what a lab's "location" is on each target, and whether a cloud provider still offers it.

A lab names a location by a label of your own ("central-europe"); /etc/lab_creation/locations.yaml says what each
label is on every target (libs/locations.py). /usr/share/lab_creation/locations.yaml.example documents the file.

Usage:
    lab_locations.py list
        Print every label of the locations file with what it is on each target.
    lab_locations.py places --cloud-account <name>
        Ask the account's provider for the places it offers now, print them, and store them for the next day's
        deployments. Every label whose entry for that provider is not among them is reported, and the command then
        exits 1.
    lab_locations.py --help
        Print this help.

Options:
    --cloud-account <name>  A cloud account of /etc/lab_creation/credentials, which names the provider to ask.
"""

__version__ = "__LABVERSION__"

import argparse
import sys
from pathlib import Path

for _candidate in ("/usr/local/lib/lab_creation", str(Path(__file__).resolve().parent.parent / "libs")):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import locations  # noqa: E402


def list_labels() -> int:
    """Print every label with its entry on each target."""
    known = locations.labels()
    if not known:
        print("no location is defined in {}".format(locations.operator_path()))
        return 0
    for label, entries in sorted(known.items()):
        places = ["{}: {}".format(target, ", ".join(entry) if isinstance(entry, list) else entry)
                  for target, entry in sorted(entries.items())]
        print("{:<24} {}".format(label, "; ".join(places)))
    return 0


def places(account: str) -> int:
    """Print the places `account`'s provider offers now and report the labels that name another one."""
    import backends
    import primary

    backend = backends.get_backend_for_account(account, primary.load_config())
    backend.account = account
    target = next((n for n, cls in backends.BACKENDS.items() if cls is type(backend)), "")
    try:
        offered = backend.places()
    except RuntimeError as e:
        print("could not list the places of '{}': {}".format(target, e), file=sys.stderr)
        return 1
    if offered is None:
        print("'{}' has no way to list its places; its entries in {} are not checked".format(
            target, locations.operator_path()))
        return 0
    print("{} offers: {}".format(target, ", ".join(sorted(offered))))
    problems = [problem for problem in (backends.place_problem(backend, target, label, refresh=True)
                                        for label in sorted(locations.labels())) if problem]
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


def main(argv: list) -> int:
    """Run the subcommand `argv` names; print the help with no subcommand."""
    parser = argparse.ArgumentParser(prog="lab_locations.py", add_help=False)
    parser.add_argument("--help", "-h", action="store_true")
    parser.add_argument("command", nargs="?", choices=("list", "places"))
    parser.add_argument("--cloud-account", default="")
    args = parser.parse_args(argv)
    if args.help or not args.command:
        print(__doc__.strip())
        return 0
    try:
        if args.command == "list":
            return list_labels()
        if not args.cloud_account:
            parser.error("places needs --cloud-account <name>")
        return places(args.cloud_account)
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
