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
    new_kind_problems(kind, fields, known)  why a kind no add-on declares, typed in by an operator, is refused

Nothing here reads a credential file.
"""
import re
from typing import Dict, Iterable, List

# A kind, and each word of a field name: lowercase letters and digits, words joined by single underscores.
NAME_RE = r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$"
_NAME = re.compile(NAME_RE)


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
    """from_schemas() for the add-ons apps.offered_addons() finds in `directory`, through apps.describe_many()."""
    import apps
    return from_schemas(apps.describe_many(apps.offered_addons(directory).values()).values(), core)


def new_kind_problems(kind: str, fields: Iterable[str], known: Iterable[str] = ()) -> List[str]:
    """
    Why credential kind `kind` with field names `fields` cannot be written as a new kind; [] when it can. The kind is
    lowercase words joined by single underscores and none of `known` (the kinds and cloud providers that exist); each
    field is named <kind>_<field>, which is how an add-on reads it, and none is <kind>_account, which names the file.
    """
    out = []
    if not _NAME.match(kind or ""):
        out.append("a credential kind is lowercase letters and digits, words joined by single underscores: {!r}".format(kind))
        return out
    if kind in set(known):
        out.append("{!r} is already a kind: choose it from the list".format(kind))
    fields = list(fields)
    if not fields:
        out.append("a credential has at least one field")
    for name in fields:
        if name == "{}_account".format(kind):
            out.append("{} names the credential file in a lab and is not one of its fields".format(name))
        elif not (_NAME.match(name) and name.startswith(kind + "_")):
            out.append("a field of credential kind {0!r} is named {0}_<field>, lowercase: {1!r}".format(kind, name))
    if len(set(fields)) != len(fields):
        out.append("each field is given once")
    return out
