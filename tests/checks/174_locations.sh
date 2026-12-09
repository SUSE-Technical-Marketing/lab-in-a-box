#!/bin/bash
# Tests-paths: libs/locations.py libs/lab_creation.py libs/backends.py scripts/lab_locations.py webui/lib/discovery.py templates/locations.yaml.example
# Locations: the operator's file read into labels, a label's KVM hypervisors and cloud places, how a node's location
# limits the hypervisor it is created on, how a cloud backend's account settings follow it or refuse it, and the
# places a provider offers now, read through each backend and kept for a day.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/174_locations_test.py
