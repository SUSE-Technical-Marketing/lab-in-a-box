#!/bin/bash
# Tests-paths: scripts/install_ntfy templates/addons/ntfy/ntfy.yml.tmpl scripts/install_odysseus
# install_ntfy: the manifests on a kcluster, the podman container on a node and the mode dispatch; and install_odysseus
# registering it as its ntfy integration. SSH and podman are faked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/167_ntfy_test.py
