#!/bin/bash
# Pure-logic unit tests for libs/backends.py's OVHcloudBackend. Independent
# container — see tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/40_ovhcloud_backend_test.py
