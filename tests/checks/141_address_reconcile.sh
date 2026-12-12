#!/bin/bash
# Tests-paths: libs/reconcile.py libs/backends.py libs/backend_base.py libs/backend_libvirt.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_aws.py libs/backend_gcp.py libs/backend_alibaba.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backend_ovhcloud.py libs/backend_exoscale.py scripts/reconcile_lab.py
# Pure-logic unit tests for libs/reconcile.py (which cloud nodes' records no longer match their provider, and what
# is done about it) and for the static_ip flag it acts on. Every provider call is mocked. Independent container —
# see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/141_address_reconcile_test.py
