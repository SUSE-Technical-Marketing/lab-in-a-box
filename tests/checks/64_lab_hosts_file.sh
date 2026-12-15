#!/bin/bash
# Tests-paths: libs/dns_zone.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/primary.py libs/provisioning.py libs/services.py libs/source_utils.py
# LAB_HOSTS_FILE: DNSService keeps an /etc/hosts-style line per registered VM.
# Zone files and named are redirected/mocked. Independent container — see
# tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/64_lab_hosts_file_test.py
