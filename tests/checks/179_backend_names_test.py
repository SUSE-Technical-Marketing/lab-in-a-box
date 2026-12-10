#!/usr/bin/env python3
"""
No decision by backend name outside the backend modules.

A comparison is reported when one side is a backend's name as a literal (alone or in a tuple, list or set) and the
other is a variable that holds a backend's name: one whose own name contains "backend" or "cloudtype", or any
variable in libs/backends.py and libs/backend_base.py. So is isinstance() against one backend's class, and a
module-level tuple, list or set of nothing but backend names in a variable named after backends. The names and
classes are read from the
libs/backend_<name>.py files themselves.
"""
import ast
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MODULES = sorted(p for p in (REPO / "libs").glob("backend_*.py") if p.name != "backend_base.py")
NAMES, CLASSES = set(), set()
for module in MODULES:
    source = module.read_text()
    NAMES.update(re.findall(r'^    NAME = "([a-z0-9_]+)"$', source, re.M))
    CLASSES.update(re.findall(r"^class (\w+)\(VMBackend\):", source, re.M))
ANY_VARIABLE = {"backends.py", "backend_base.py"}


def literals(node):
    """The backend names `node` is, or lists, as string literals."""
    items = node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else [node]
    values = [getattr(i, "value", getattr(i, "s", None)) for i in items]
    return {v for v in values if isinstance(v, str)} & NAMES


def identifier(node):
    """The name of the variable or attribute `node` reads, "" for anything else."""
    return getattr(node, "id", "") or getattr(node, "attr", "")


def findings(path):
    try:
        tree = ast.parse(path.read_text())
    except (SyntaxError, UnicodeDecodeError):
        return []
    out = []
    for node in tree.body:
        value = getattr(node, "value", None) if isinstance(node, ast.Assign) else None
        holders = [identifier(target) for target in node.targets] if value is not None else []
        if (isinstance(value, (ast.Tuple, ast.List, ast.Set)) and value.elts
                and len(literals(value)) == len(value.elts) and any("backend" in h.lower() for h in holders)):
            out.append("{}:{}: keeps a list of backend names ({})".format(
                path.relative_to(REPO), node.lineno, ", ".join(sorted(literals(value)))))
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            sides = [node.left] + list(node.comparators)
            named = set().union(*(literals(side) for side in sides))
            holders = [identifier(side) for side in sides if identifier(side)]
            if named and any(path.name in ANY_VARIABLE or "backend" in h.lower() or "cloudtype" in h.lower()
                             for h in holders):
                out.append("{}:{}: compares a backend name ({})".format(
                    path.relative_to(REPO), node.lineno, ", ".join(sorted(named))))
        elif isinstance(node, ast.Call) and identifier(node.func) == "isinstance" and len(node.args) == 2:
            classes = node.args[1].elts if isinstance(node.args[1], ast.Tuple) else [node.args[1]]
            tested = {identifier(c) for c in classes} & CLASSES
            if tested:
                out.append("{}:{}: tests for the class {}".format(
                    path.relative_to(REPO), node.lineno, ", ".join(sorted(tested))))
    return out


scanned = [p for folder in ("libs", "scripts", "webui/lib", "webui/cgi-bin", "mcp", "setup_demo_server")
           for p in sorted((REPO / folder).glob("*")) if p.is_file() and p not in MODULES]
found = [line for path in scanned for line in findings(path)]
if len(NAMES) < 10 or len(CLASSES) < 10:
    print("FAIL: the backend modules were not read (names {}, classes {})".format(len(NAMES), len(CLASSES)))
    sys.exit(1)
for line in found:
    print("FAIL: " + line)
if found:
    print("{} decision(s) by backend name outside the backend modules".format(len(found)))
    sys.exit(1)
print("no decision by backend name outside the backend modules ({} files scanned)".format(len(scanned)))
