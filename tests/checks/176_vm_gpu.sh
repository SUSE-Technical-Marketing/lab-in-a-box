#!/bin/bash
# Tests-paths: libs/backends.py libs/aws_catalog.py libs/lab_creation.py libs/lab_schema_base.py
# VM_GPU and VM_GPU_MODEL: the GPUs a lab asks for a node reach its backend, AWS chooses the cheapest instance type
# that has them, a cloud that cannot is refused without a named type, and a backend without GPUs warns.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/176_vm_gpu_test.py
