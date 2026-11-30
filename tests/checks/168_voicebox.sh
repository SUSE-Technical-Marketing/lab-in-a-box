#!/bin/bash
# Tests-paths: scripts/install_voicebox
# install_voicebox: the image built on the node from the release tag's own Dockerfile, the container run from it
# (CPU and ROCm), the desktop app built from source with its pinned toolchain, the modes, --check and validation.
# SSH, podman and the package manager are faked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/168_voicebox_test.py
