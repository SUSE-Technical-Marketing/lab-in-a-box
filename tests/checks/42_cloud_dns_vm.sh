#!/bin/bash
# Tests-paths: libs/aws_catalog.py libs/backend_alibaba.py libs/backend_aws.py libs/backend_base.py libs/backend_exoscale.py libs/backend_gcp.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_libvirt.py libs/backend_ovhcloud.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backends.py libs/cloud_images.py libs/cloud_prices.py libs/dns_zone.py libs/image_catalogue.py libs/image_discovery.py libs/ipalloc.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/locations.py libs/netinstall.py libs/primary.py libs/provisioning.py libs/services.py libs/source_utils.py libs/suse_catalogue.py templates/images.json
# Pure-logic unit tests for libs/backends.py's ensure_cloud_dns_vm() and
# _cloud_dns_vm_user_data(). Independent container — see tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

# python3 has no PyYAML and python3.11 has it: each run covers one branch of the yaml-dependent checks.
_fail=0
python3 tests/checks/42_cloud_dns_vm_test.py || _fail=1
python3.11 tests/checks/42_cloud_dns_vm_test.py || _fail=1
exit ${_fail}
