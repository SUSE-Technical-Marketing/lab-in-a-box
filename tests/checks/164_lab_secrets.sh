#!/bin/bash
# The secrets add-ons generate: reported, kept per running lab root's only, shown in the LAB SUMMARY (labels only in a
# lab-builder job, whose log a status link shows) and removed with the lab. Independent container — see
# tests/run_tests.sh.
# Tests-paths: libs/lab_secrets.py scripts/setup_lab.py scripts/destroy_lab.py libs/litellm_common.py scripts/install_nextcloud scripts/install_seafile scripts/install_ds389 scripts/install_hermes scripts/install_mcpo scripts/install_voicestudio scripts/install_rancher scripts/install_gitlab scripts/install_keycloak
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/164_lab_secrets_test.py
