#!/bin/bash
# Every shipped example lab passes the full preflight, each add-on's own --validate included, with nothing in the
# credential store but one credential of each external kind the examples need. Cross-cutting: it reads every
# examples/*.json* and runs every add-on they list, so it declares no Tests-paths. Independent container — see
# tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/162_examples_preflight_test.py
