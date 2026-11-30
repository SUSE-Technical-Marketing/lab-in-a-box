#!/bin/bash
# A "??name" placeholder in a credential field asks for that credential: the preflight reports the kind when the
# store holds none. Anywhere else it is read as unset, with a warning, and nothing reads a placeholder as a value. Independent container — see tests/run_tests.sh.
# Tests-paths: libs/addon_common.py libs/schema_validate.py libs/primary.py libs/lab_creation.py
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/163_credential_placeholders_test.py
