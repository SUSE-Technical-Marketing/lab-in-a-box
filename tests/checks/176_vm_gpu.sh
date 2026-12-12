#!/bin/bash
# Tests-paths: libs/backends.py libs/backend_base.py libs/backend_libvirt.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_aws.py libs/backend_gcp.py libs/backend_alibaba.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backend_ovhcloud.py libs/backend_exoscale.py libs/aws_catalog.py libs/lab_creation.py libs/lab_schema_base.py
# VM_GPU and VM_GPU_MODEL: the GPUs a lab asks for a node reach its backend, AWS chooses the cheapest instance type
# that has them, a cloud that cannot is refused without a named type, and a backend without GPUs warns.
# Independent container — see tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/176_vm_gpu_test.py
