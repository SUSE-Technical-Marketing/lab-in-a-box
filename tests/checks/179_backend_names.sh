#!/bin/bash
# Fails when code outside a backend's own module (libs/backend_<name>.py) decides something by comparing a backend's
# name, or by testing for a backend's class: what differs per backend is declared by its class. Static AST scan, no
# imports. Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/179_backend_names_test.py
