#!/bin/bash
# Tests-paths: libs/aws_catalog.py libs/backend_base.py libs/backend_harvester.py libs/backends.py libs/cloud_images.py libs/cloud_prices.py libs/dns_zone.py libs/image_catalogue.py libs/image_discovery.py libs/ipalloc.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/locations.py libs/netinstall.py libs/primary.py libs/provisioning.py libs/services.py libs/source_utils.py libs/suse_catalogue.py templates/images.json
# Unit tests for libs/backends.py's HarvesterBackend — mocked kubectl/
# virtctl subprocess calls (no real Harvester cluster available anywhere in
# this environment; see backends.py's own HarvesterBackend docstring).
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/27_harvester_backend_test.py
