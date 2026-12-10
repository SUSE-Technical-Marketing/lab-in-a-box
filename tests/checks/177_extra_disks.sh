#!/bin/bash
# Tests-paths: libs/backends.py libs/backend_base.py libs/backend_libvirt.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_aws.py libs/backend_gcp.py libs/backend_alibaba.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backend_ovhcloud.py libs/backend_exoscale.py libs/lab_creation.py libs/lab_schema_base.py libs/lab_cost.py scripts/setup_lab.py scripts/setup_vm.py
# extra_disks: the additional empty disks a lab asks for a node are read from the node or common, created as image
# files on a KVM hypervisor and as EBS volumes on AWS, counted by the disk space check and the cost estimate, and
# refused on a backend that creates none.
# Independent container — see tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/177_extra_disks_test.py
