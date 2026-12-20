#!/bin/bash
# Tests-paths: libs/addon_common.py libs/aws_catalog.py libs/backend_alibaba.py libs/backend_aws.py libs/backend_base.py libs/backend_exoscale.py libs/backend_gcp.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_libvirt.py libs/backend_ovhcloud.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backends.py libs/cloud_images.py libs/cloud_prices.py libs/dns_zone.py libs/image_catalogue.py libs/image_discovery.py libs/ipalloc.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/locations.py libs/netinstall.py libs/primary.py libs/provisioning.py libs/schema_validate.py libs/services.py libs/source_utils.py libs/suse_catalogue.py libs/versions.py templates/images.json
# Unit tests for the multiple-cloud-accounts feature: primary.*_cloud_account,
# backends.resolve_cloud_account / effective_backend_name / get_backend, and
# ensure_cloud_dns_vm's per-account DNS VM name. Independent container — see
# tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

# python3 has no PyYAML and python3.11 has it: each run covers one branch of the yaml-dependent checks.
_fail=0
python3 tests/checks/44_cloud_accounts_test.py || _fail=1
python3.11 tests/checks/44_cloud_accounts_test.py || _fail=1
exit ${_fail}
