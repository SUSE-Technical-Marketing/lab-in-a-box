#!/usr/bin/env python3
# Part of lab-in-a-box — what a lab is estimated to cost on the clouds it runs on
# Author/s: Raul Mahiques
# License: GPLv3
"""
estimate_lab_cost.py: what a lab is estimated to cost on the clouds it runs on.

    estimate_lab_cost.py <lab-file>                        the estimate, as text
    estimate_lab_cost.py --json <lab-file>                 the same estimate, as JSON
    estimate_lab_cost.py --cloud-account <name> <lab-file> with that cloud account, as for setup_lab.py

This is `check_lab.py --cost` under a name of its own, and takes the same options. Per cloud node it lists the
compute, the disk and the public address per hour, from the provider's own price data, then the lab's total per
hour, per day and per month of 730 hours. Currencies are never converted: a lab on two providers that price in
different currencies gets one total per currency. What the lab's cloud account shares with every other lab (its
DNS VM, the overlay hub and each account's overlay gateway VM) is listed apart and is not in the lab's total.

The lab does not have to exist yet. The lab's cloud credentials are read, and some providers need a permission of
their own for prices (pricing:GetProducts on AWS). A price a provider does not give is listed as unknown and the
total is then a lower bound; traffic, snapshots and image licence charges are never included. Nodes on a hypervisor
of your own cost nothing here and are left out.
"""

__version__ = "__LABVERSION__"

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_lab  # noqa: E402
import primary  # noqa: E402

USAGE = "Usage: estimate_lab_cost.py [--json] [--cloud-account <name>] <lab-file>\n"


def main() -> int:
    args = sys.argv[1:]
    if primary.wants_help(args) or not args:
        print(__doc__.strip() + "\n\n" + USAGE)
        return 0
    if "--version" in args:
        print(__version__)
        return 0
    return check_lab.cost_report(args)


if __name__ == "__main__":
    sys.exit(main())
