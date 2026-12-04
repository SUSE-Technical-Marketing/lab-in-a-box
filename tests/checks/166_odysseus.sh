#!/bin/bash
# Tests-paths: scripts/install_odysseus templates/addons/odysseus/odysseus.yml.tmpl libs/placement.py
# install_odysseus: its wiring to the lab's ollama, searxng and chromadb (placement.endpoint()), the manifests on a
# kcluster, the podman container on a node, the administrator's password, the mode dispatch and validation. SSH and
# podman are faked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/166_odysseus_test.py
