#!/bin/bash
# Every add-on names its credential fields as the credential file does: <kind>_<field> and <kind>_account, with no
# add-on prefix. Scans every add-on's schema, so it declares no Tests-paths. Independent container — see
# tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/161_credential_field_names_test.py
