#!/bin/bash
# Tests-paths: libs/aws_catalog.py libs/backend_base.py libs/backend_libvirt.py libs/backends.py libs/cloud_images.py libs/cloud_prices.py libs/dns_zone.py libs/image_catalogue.py libs/image_discovery.py libs/ipalloc.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/locations.py libs/netinstall.py libs/primary.py libs/provisioning.py libs/services.py libs/source_utils.py libs/suse_catalogue.py templates/images.json
# LibvirtBackend picks virt-install --graphics from the hypervisor's
# domcapabilities (vnc where QEMU has no spice). virsh is mocked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/68_libvirt_graphics_test.py
