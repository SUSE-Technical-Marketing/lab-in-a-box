#!/bin/bash
# Tests-paths: webui/lib/wizard.py libs/os_channels.py scripts/install_smlm scripts/install_uyuni webui/lib/discovery.py libs/harvester.py libs/releases.py libs/k8s.py webui/htdocs/app.js webui/htdocs/index.html webui/htdocs/style.css
# The step-by-step lab builder: every path through all four workflows is generated and put through the same
# preflight a hand-written lab goes through, so a question whose answer produces an invalid lab fails here rather
# than in front of an operator. Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/151_wizard_test.py
