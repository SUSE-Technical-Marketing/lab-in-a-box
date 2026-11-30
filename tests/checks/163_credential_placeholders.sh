#!/bin/bash
# A "??name" placeholder in a credential field asks for that credential: the preflight reports the kind when the
# store holds none, and nothing reads the placeholder as a value. Independent container — see tests/run_tests.sh.
# Tests-paths: libs/addon_common.py libs/schema_validate.py
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/163_credential_placeholders_test.py
