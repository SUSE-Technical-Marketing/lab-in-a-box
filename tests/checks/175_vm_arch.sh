#!/bin/bash
# Tests-paths: libs/backends.py libs/lab_creation.py libs/image_catalogue.py libs/lab_schema_base.py
# VM_ARCH: the architecture a lab asks for a node reaches its backend, chooses the image and the instance type of
# that architecture, and is refused where the target cannot provide it.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/175_vm_arch_test.py
