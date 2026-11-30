#!/bin/bash
# Tests-paths: scripts/install_chromadb templates/addons/chromadb/chromadb.yml.tmpl
# install_chromadb: the manifests on a kcluster, the podman container on a node, the mode dispatch, --check and
# validation. SSH and podman are faked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/165_chromadb_test.py
