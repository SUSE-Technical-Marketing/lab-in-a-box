#!/bin/bash
# Tests-paths: scripts/install_voicebox
# install_voicebox: the image built on the node from the release tag's own Dockerfile, the container run from it
# (CPU and ROCm), --check and validation. SSH and podman are faked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/168_voicebox_test.py
