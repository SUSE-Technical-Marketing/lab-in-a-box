#!/bin/bash
# Tests-paths: libs/lab_cost.py scripts/check_lab.py scripts/estimate_lab_cost.py
# The lab cost estimate: which nodes libs/lab_cost.py prices, what it totals per currency, what it keeps apart as
# shared by the cloud account, how unknown prices show, and the report check_lab.py --cost and
# estimate_lab_cost.py print. Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/170_lab_cost_test.py
