#!/bin/bash
# Tests-paths: libs/addon_common.py libs/appco_common.py libs/apps.py libs/db_common.py libs/dns_zone.py libs/k8s.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/lab_secrets.py libs/primary.py libs/provisioning.py libs/releases.py libs/services.py libs/source_utils.py libs/versions.py scripts/install_keycloak scripts/install_rancher
# Targeted regression tests for shell quoting: addon-config
# passwords / db+user names must be shlex-quoted before reaching a remote shell.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/45_addon_shell_quoting_test.py
