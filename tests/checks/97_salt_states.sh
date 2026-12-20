#!/bin/bash
# Tests-paths: libs/addon_common.py libs/apps.py libs/dns_zone.py libs/k8s.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/mgr_server.py libs/mgradm_common.py libs/primary.py libs/provisioning.py libs/releases.py libs/schema_validate.py libs/services.py libs/source_utils.py libs/spacecmd_common.py libs/versions.py schemas/compatibility.json scripts/install_smlm scripts/install_uyuni scripts/lab_schema
# Custom Salt states and formulas installed on an SMLM/Uyuni server: where they land, that an RPM is unpacked and
# never installed, that a re-run with the same source changes nothing, and both add-ons' field and validation.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/97_salt_states_test.py
