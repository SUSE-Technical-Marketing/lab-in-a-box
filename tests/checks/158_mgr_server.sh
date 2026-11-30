#!/bin/bash
# Tests-paths: libs/mgr_server.py scripts/install_uyuni scripts/install_smlm
# libs/mgr_server.py, the post-install steps install_smlm (podman) and install_uyuni share, and install_uyuni's use of
# them. SSH and spacecmd are faked. Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/158_mgr_server_test.py
