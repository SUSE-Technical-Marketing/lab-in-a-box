#!/bin/bash
# Tests-paths: scripts/install_forgejo
# install_forgejo: the Helm values on a kcluster, the podman container on a node, its administrator, its database,
# its Actions runner, the preflight and the mode dispatch. SSH and podman are faked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/172_forgejo_test.py
