"""
For the tests: replace a name in every backend module that has it (libs/backends.py and the libs/backend_*.py it
imports), since each of them looks a shared function up in its own namespace.
"""
import contextlib
import sys
from unittest import mock

import backends


def _modules(name):
    """The backend modules that have `name`, libs/backends.py first."""
    found = [module for module_name, module in sorted(sys.modules.items())
             if module_name.startswith("backend_") and module_name != __name__ and hasattr(module, name)]
    return ([backends] if hasattr(backends, name) else []) + found


@contextlib.contextmanager
def patch_backends(name, *args, **kwargs):
    """mock.patch.object() of `name` in every backend module that has it, all with the same replacement, which is
    what the context manager gives."""
    modules = _modules(name)
    with contextlib.ExitStack() as stack:
        replacement = stack.enter_context(mock.patch.object(modules[0], name, *args, **kwargs))
        for module in modules[1:]:
            stack.enter_context(mock.patch.object(module, name, replacement))
        yield replacement


def set_in_backends(name, value):
    """Assign `value` to `name` in every backend module that has it, for the rest of the test."""
    for module in _modules(name):
        setattr(module, name, value)
