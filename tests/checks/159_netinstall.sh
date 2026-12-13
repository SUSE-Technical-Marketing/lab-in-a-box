#!/bin/bash
# Tests-paths: libs/netinstall.py libs/backends.py libs/backend_base.py libs/backend_libvirt.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_aws.py libs/backend_gcp.py libs/backend_alibaba.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backend_ovhcloud.py libs/backend_exoscale.py
# libs/netinstall.py, product-neutral netboot and ISO installs: checksum-verified publishing and staging, the iPXE
# script, the PXE section filled in from the lab's network, and LibvirtBackend's "netboot" and "kernel_iso"
# config_methods. urllib, SSH, scp and virt-install are mocked.
# Independent container — see tests/run_tests.sh.
# Its test uses tests/checks/backend_patch.py.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/159_netinstall_test.py
