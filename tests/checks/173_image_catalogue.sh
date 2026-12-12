#!/bin/bash
# Tests-paths: libs/image_catalogue.py libs/image_discovery.py libs/cloud_images.py libs/lab_creation.py libs/backends.py libs/backend_base.py libs/backend_libvirt.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_aws.py libs/backend_gcp.py libs/backend_alibaba.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backend_ovhcloud.py libs/backend_exoscale.py scripts/lab_image_catalogue.py templates/images.json templates/images.yaml.example
# The image catalogue: the shipped products, the operator's file merged over them, a product's image on a KVM
# hypervisor (file name or pattern, download and checksum URLs), how a KVM node's product name is resolved, and
# whether the KVM hosts have room for a lab's images and VM disks, a cloud's image of a product, and finding one
# among the images a provider lists.
# Independent container — see tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/173_image_catalogue_test.py
