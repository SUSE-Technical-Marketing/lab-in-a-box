#!/bin/bash
# Tests-paths: libs/backends.py libs/backend_base.py libs/backend_libvirt.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_aws.py libs/backend_gcp.py libs/backend_alibaba.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backend_ovhcloud.py libs/backend_exoscale.py libs/lab_creation.py libs/lab_schema_base.py
# VM_DSK_TYPE and VM_DSK_IOPS: the class of storage a lab asks for a node's system disk reaches its backend, AWS
# creates and prices the EBS volume of that class, and a cloud whose system disk comes with the instance type warns.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/178_disk_classes_test.py
