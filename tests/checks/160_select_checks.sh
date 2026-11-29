#!/bin/bash
# Tests-paths: tests/select_checks.py
# Unit tests for tests/select_checks.py: which checks a set of changed files selects. Independent container — see
# tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/160_select_checks_test.py
