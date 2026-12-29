#!/bin/bash
# docs/translate.py: it lists only the texts that are new or changed in English, puts a worksheet's translations back
# around the markup and code of the English text, refuses one that would break them, and keeps everything else.
# Runs on documents of its own in a temporary directory. Independent container — see tests/run_tests.sh.
# Tests-paths: docs/translate.py docs/build_docs.py
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

PYTHONDONTWRITEBYTECODE=1 python3.11 tests/checks/182_docs_translate_test.py
