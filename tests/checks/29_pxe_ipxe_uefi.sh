#!/bin/bash
# Tests-paths: libs/dns_zone.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/provisioning.py libs/services.py libs/source_utils.py
# Unit tests for libs/services.py's PXEService "ipxe-uefi" mode — the
# two-stage UEFI netboot support added for Harvester's PXE install path.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/29_pxe_ipxe_uefi_test.py
