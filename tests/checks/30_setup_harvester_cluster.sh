#!/bin/bash
# Tests-paths: scripts/setup_harvester_cluster.py libs/harvester.py libs/netinstall.py libs/migrations.py templates/harvester-cluster.json.example
# Unit tests for scripts/setup_harvester_cluster.py: a standalone Harvester cluster file turned into the kcluster it
# describes and installed through libs/harvester.py, and its 2.0 migration. The node preparation, virt-install and
# the VIP wait are mocked. Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/30_setup_harvester_cluster_test.py
