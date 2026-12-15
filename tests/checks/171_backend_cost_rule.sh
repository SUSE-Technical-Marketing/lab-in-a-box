#!/bin/bash
# Tests-paths: libs/aws_catalog.py libs/backend_alibaba.py libs/backend_aws.py libs/backend_base.py libs/backend_exoscale.py libs/backend_gcp.py libs/backend_harvester.py libs/backend_hetzner.py libs/backend_libvirt.py libs/backend_ovhcloud.py libs/backend_scaleway.py libs/backend_upcloud.py libs/backends.py libs/cloud_images.py libs/cloud_prices.py libs/dns_zone.py libs/image_catalogue.py libs/image_discovery.py libs/ipalloc.py libs/kvm_host_profiles.py libs/lab_creation.py libs/lab_schema_base.py libs/locations.py libs/netinstall.py libs/primary.py libs/provisioning.py libs/services.py libs/source_utils.py libs/suse_catalogue.py templates/images.json
# Every cloud backend prices its own nodes: each class behind backends.CLOUD_BACKEND_NAMES overrides
# VMBackend.hourly_cost() and documents the override, so a backend added without a cost estimate fails here.
# Independent container — see tests/run_tests.sh.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

python3.11 - <<'PY'
import sys
sys.path.insert(0, "libs")
import backends

failed = 0
for name in sorted(backends.CLOUD_BACKEND_NAMES):
    cls = backends.BACKENDS[name]
    method = cls.__dict__.get("hourly_cost")
    if method is None:
        print("FAIL: {} ('{}') does not override VMBackend.hourly_cost(): a cloud backend ships with its own "
              "cost estimate".format(cls.__name__, name))
        failed += 1
    elif not (method.__doc__ or "").strip():
        print("FAIL: {}.hourly_cost() has no docstring saying where its prices come from".format(cls.__name__))
        failed += 1
for name in sorted(set(backends.BACKENDS) - backends.CLOUD_BACKEND_NAMES):
    if "hourly_cost" in backends.BACKENDS[name].__dict__:
        print("FAIL: {} prices a hypervisor of the operator's own".format(backends.BACKENDS[name].__name__))
        failed += 1
if failed:
    sys.exit(1)
print("every cloud backend overrides hourly_cost()")
PY
