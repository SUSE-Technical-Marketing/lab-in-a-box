#!/bin/bash
# Tests-paths: libs/harvester.py libs/netinstall.py
# Unit tests for libs/harvester.py: Harvester kclusters (clu_type "harvester") on a cloud and on a KVM hypervisor —
# node configuration, release files, netboot and ISO preparation, preflight problems, and the HTTPS, kubeconfig,
# Ready-node and Settings steps with urllib, SSH, kubectl and the PXE service mocked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/81_harvester_kcluster_test.py
