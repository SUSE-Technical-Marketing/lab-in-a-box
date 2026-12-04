#!/bin/bash
# Tests-paths: libs/netinstall.py libs/backends.py
# libs/netinstall.py, product-neutral netboot and ISO installs: checksum-verified publishing and staging, the iPXE
# script, the PXE section filled in from the lab's network, and LibvirtBackend's "netboot" and "kernel_iso"
# config_methods. urllib, SSH, scp and virt-install are mocked.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3 tests/checks/159_netinstall_test.py
