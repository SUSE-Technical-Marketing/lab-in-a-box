#!/bin/bash
# Tests-paths: libs/cloud_prices.py libs/aws_catalog.py libs/backends.py
# What a cloud node costs per hour: the price parsing of libs/cloud_prices.py and the EBS and address prices of
# libs/aws_catalog.py, then every cloud backend's hourly_cost() against a faked provider, including the unknown
# line each gives when its provider has no price. Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 tests/checks/169_cloud_prices_test.py
