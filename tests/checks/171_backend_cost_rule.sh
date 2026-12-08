#!/bin/bash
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
