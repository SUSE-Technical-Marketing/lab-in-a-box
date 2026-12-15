#!/bin/bash
# Tests-paths: examples/ libs/ scripts/lab_builder_helper.py scripts/setup_credentials.py scripts/vm_power.py templates/images.json webui/htdocs/app.js webui/htdocs/style.css webui/lib/admin.py webui/lib/discovery.py
# vm_power.py + VMBackend.vm_state/start_vm/stop_vm (AWS implemented, others
# "unsupported"). The aws CLI is mocked. Independent container — see
# tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/65_vm_power_test.py
