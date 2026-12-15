#!/bin/bash
# Tests-paths: libs/apps.py libs/credential_kinds.py libs/crypto_store.py libs/lab_creation.py libs/lab_examples.py libs/lab_registry.py libs/lab_secrets.py libs/primary.py libs/provisioning.py libs/qr_util.py libs/source_utils.py scripts/lab_builder_helper.py scripts/setup_credentials.py webui/htdocs/app.js webui/htdocs/index.html webui/lib/admin.py
# A lab whose credentials are encrypted, created without a terminal: the passphrase comes from
# LAB_CREDENTIALS_PASSPHRASE, the lab-builder hands it to that one job's environment and keeps it nowhere else.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/95_passphrase_without_terminal_test.py
