#!/bin/bash
# Tests-paths: libs/image_catalogue.py libs/cloud_images.py templates/images.json templates/images.yaml.example
# The image catalogue: the shipped products, the operator's file merged over them, a product's image on a KVM
# hypervisor (file name or pattern, download and checksum URLs) and how a KVM node's product name is resolved.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/173_image_catalogue_test.py
