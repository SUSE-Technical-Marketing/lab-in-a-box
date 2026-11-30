#!/usr/bin/env python3
# Part of lab-in-a-box: the external credential kinds and their fields, read from the schemas that use them.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/credential_kinds.py: which kinds of external credential exist and which fields each one has.

A credential is an account at a service outside the lab (SCC, the Application Collection, an LLM provider...). Its
kinds are not listed anywhere by hand: an add-on marks each field it can take from one with "(credential: <kind>)" in
its schema ("(credential: <kind>, secret)" for a value never shown back), and the kinds are what those marks name.
`core` adds the kinds the project's own tools read outside any add-on.

    from_schemas(schemas, core)   {kind: [{"name", "secret"}]}, from add-on schema dicts
    from_directory(directory, core)  the same, for the add-ons installed in `directory`

Nothing here reads a credential file.
"""
from typing import Dict, Iterable, List


def from_schemas(schemas: Iterable[dict], core: Dict[str, List[dict]] = None) -> Dict[str, List[dict]]:
    """
    {kind: [{"name": field, "secret": bool}]} for every field a schema in `schemas` (`--schema json` dicts) marks
    with a credential kind, after the kinds of `core`, each field once in the order it is first seen. A field secret
    in any schema is secret.
    """
    kinds = {}
    for kind, fields in (core or {}).items():
        kinds[kind] = [dict(f) for f in fields]
    for schema in schemas:
        for field in (schema or {}).get("fields") or []:
            kind = field.get("credential")
            if not kind:
                continue
            rows = kinds.setdefault(kind, [])
            known = next((r for r in rows if r["name"] == field["name"]), None)
            if known is None:
                rows.append({"name": field["name"], "secret": bool(field.get("secret"))})
            elif field.get("secret"):
                known["secret"] = True
    return kinds


def from_directory(directory: str, core: Dict[str, List[dict]] = None) -> Dict[str, List[dict]]:
    """from_schemas() for the add-ons apps.addon_files() finds in `directory`, through apps.describe_many()."""
    import apps
    return from_schemas(apps.describe_many(apps.addon_files(directory).values()).values(), core)
