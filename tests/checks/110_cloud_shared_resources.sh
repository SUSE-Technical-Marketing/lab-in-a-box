#!/bin/bash
# Tests-paths: libs/aws_catalog.py libs/backend_alibaba.py libs/backend_aws.py libs/backend_base.py libs/backend_exoscale.py libs/backend_gcp.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_libvirt.py libs/backend_ovhcloud.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backends.py libs/cloud_images.py libs/cloud_prices.py libs/dns_zone.py libs/image_catalogue.py libs/image_discovery.py libs/ipalloc.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/locations.py libs/netinstall.py libs/primary.py libs/provisioning.py libs/services.py libs/source_utils.py libs/suse_catalogue.py templates/images.json
# The resources a parallel cloud run shares (libs/backends.py): the per-backend ensure lock, the cloud DNS VM's
# health check and provider resolver, and cloud-account resolution with --cloud-account. Independent container —
# see tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/110_cloud_shared_resources_test.py
