#!/usr/bin/env python3
"""
libs/lab_cost.py: what a lab is estimated to cost on the clouds it runs on.

    estimate(definition, config, defaults)   the estimate, as a plain dict
    render(found, lab_name)                  that estimate as the lines of a text report

Each cloud node is priced by its own backend (VMBackend.hourly_cost(), and VMBackend.data_disks_cost() for its
extra_disks), for the size and instance type the lab definition gives it, from the provider's own price data. Nodes on a hypervisor of the operator's own, and nodes
marked "existing", cost nothing here and are left out.

The estimate is:

    nodes       one entry per cloud node: {"name", "backend", "account", "lines"}, `lines` being cost lines
                (libs/cloud_prices.py)
    shared      the same for what the lab needs and its cloud account shares with every other lab: the account's DNS
                VM and, when a node uses the overlay, the overlay hub and the gateway VM of every other cloud
                account the lab has nodes in. Never part of the lab's totals.
    totals      one entry per currency over `nodes`: {"currency", "hour", "day", "month"}. Currencies are never
                converted, so a lab on two providers can have two totals.
    unknown     how many cost lines of `nodes` carry no price. Above 0 the totals are lower bounds.
    excluded    what no line covers, as text

A day is 24 hours and a month is cloud_prices.HOURS_PER_MONTH hours of every node running. Reading prices needs the
lab's cloud credentials and, on some providers, a permission of its own; a price that cannot be read is an unknown
line and never fails the caller.
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

from typing import Dict, List

import backends
import cloud_prices
import overlay
from lab_creation import (CLOUD_INFRA_VM_CPUS, CLOUD_INFRA_VM_DSK_GIB, CLOUD_INFRA_VM_MEM_MIB, load_vm_vars)
from targets import is_existing_node

__version__ = "__LABVERSION__"

EXCLUDED = "traffic, snapshots and image licence charges"

# What can go wrong while one node is priced: the provider cannot be asked, or the backend ends the run because
# nothing it sells fits the node.
_PRICING_ERRORS = (LookupError, RuntimeError, OSError, ValueError, TypeError, SystemExit)


# Said at the top of every report.
DISCLAIMER = ("NOTE: every amount is an ESTIMATE from the provider's list prices. What the provider bills may differ: "
              "discounts, taxes, price changes and actual usage are not known here.")


def _unknown(name: str, backend_name: str, account: str, reason: str) -> dict:
    """A VM nothing could be priced for: one unknown line saying why."""
    return {"name": name, "backend": backend_name, "account": account,
            "lines": [cloud_prices.line(cloud_prices.COMPUTE, "", note=reason or "no price could be read")]}


def _entry(name: str, backend_name: str, account: str, cost) -> dict:
    """One priced VM. `cost` returns its cost lines; a failure becomes a single unknown line saying why."""
    try:
        return {"name": name, "backend": backend_name, "account": account, "lines": cost()}
    except _PRICING_ERRORS as e:
        return _unknown(name, backend_name, account, str(e))


def _node_env(definition: dict, config: dict, defaults: dict, vm_name: str) -> dict:
    """A node's variables in setup_lab.py's precedence: defaults, then the configuration, then the lab definition."""
    env = dict(defaults)
    env.update(config)
    env.update(load_vm_vars(definition, vm_name))
    return env


def _cloud_nodes(definition: dict, config: dict) -> Dict[str, str]:
    """The lab's nodes a cloud backend creates, each mapped to its backend's name."""
    found = {}
    for vm_name, node_cfg in (definition.get("nodes") or {}).items():
        if is_existing_node(node_cfg):
            continue
        backend_name = backends.effective_backend_name(definition, config, vm_name)
        if backend_name in backends.CLOUD_BACKEND_NAMES:
            found[vm_name] = backend_name
    return found


def _on_overlay(env: dict) -> bool:
    """True when a node with these variables joins the cross-cloud overlay, as setup_vm.py decides it."""
    return str(env.get("overlay") or env.get("OVERLAY_ENABLED") or "").strip().lower() in ("1", "true", "yes")


def _overlay_entries(sites: Dict[str, tuple], config: dict) -> List[dict]:
    """
    The overlay's own VMs for a lab whose overlay nodes are in `sites` ({site name: (backend, backend name)}): the
    hub in OVERLAY_HUB_ACCOUNT, then one gateway VM per site that is not the hub's own. [] without overlay nodes or
    without a hub account.
    """
    hub_account = config.get("OVERLAY_HUB_ACCOUNT")
    if not sites or not hub_account:
        return []
    try:
        hub, hub_backend_name = backends.get_backend_for_account(hub_account, config)
        hub_site = overlay.site_name_for(hub_backend_name, hub.account)
        found = [_entry(overlay.hub_vm_name(hub_backend_name, hub.account), hub_backend_name, hub.account,
                        lambda: _infra_cost(hub))]
    except _PRICING_ERRORS as e:
        hub_site = next((site for site, (backend, _name) in sites.items() if backend.account == hub_account), "")
        found = [_unknown("overlay hub", "", hub_account, str(e))]
    for site, (backend, backend_name) in sites.items():
        if site != hub_site:
            found.append(_entry(overlay.hub_vm_name(backend_name, backend.account), backend_name, backend.account,
                                lambda: _infra_cost(backend)))
    return found


def _infra_cost(backend) -> List[dict]:
    """The cost lines of one VM of the size the DNS VM and the overlay hub are created with."""
    with backends.as_shared_vm(backend):
        return backend.hourly_cost(CLOUD_INFRA_VM_CPUS, CLOUD_INFRA_VM_MEM_MIB, CLOUD_INFRA_VM_DSK_GIB)


def _totals(entries: List[dict]) -> List[dict]:
    """The hourly, daily and monthly sum of every known line of `entries`, one per currency, sorted by currency."""
    hourly = {}
    for entry in entries:
        for cost in entry["lines"]:
            if cost["amount"] is not None:
                hourly[cost["currency"]] = hourly.get(cost["currency"], 0.0) + cost["amount"]
    return [{"currency": currency, "hour": amount, "day": amount * cloud_prices.HOURS_PER_DAY,
             "month": amount * cloud_prices.HOURS_PER_MONTH} for currency, amount in sorted(hourly.items())]


def estimate(definition: dict, config: dict, defaults: dict) -> dict:
    """The cost estimate of `definition`, described in this module's docstring. Empty `nodes` for a lab off-cloud."""
    nodes, shared, dns_seen, overlay_sites = [], [], set(), {}
    for vm_name, backend_name in _cloud_nodes(definition, config).items():
        try:
            backend = backends.get_backend(definition, config, vm_name, for_existing=True)
        except _PRICING_ERRORS as e:
            nodes.append(_unknown(vm_name, backend_name, "", str(e)))
            continue
        env = _node_env(definition, config, defaults, vm_name)
        if _on_overlay(env):
            overlay_sites.setdefault(overlay.site_name_for(backend_name, backend.account), (backend, backend_name))
        nodes.append(_entry(vm_name, backend_name, backend.account, lambda: backend.hourly_cost(
            env.get("VM_CPU", ""), env.get("VM_MEM", ""), env.get("VM_DSK", ""),
            cloud_instance_type=env.get("cloud_instance_type", ""))
            + backend.data_disks_cost(backends.data_disks_of(definition, vm_name), env.get("VM_CPU", ""),
                                      env.get("VM_MEM", ""), env.get("cloud_instance_type", ""))))
        if (backend_name, backend.account) not in dns_seen:
            dns_seen.add((backend_name, backend.account))
            shared.append(_entry(backends.cloud_dns_vm_name(backend, backend_name), backend_name, backend.account,
                                 lambda: _infra_cost(backend)))

    shared += _overlay_entries(overlay_sites, config)

    return {
        "nodes": nodes,
        "shared": shared,
        "totals": _totals(nodes),
        "shared_totals": _totals(shared),
        "unknown": sum(1 for entry in nodes for cost in entry["lines"] if cost["amount"] is None),
        "excluded": EXCLUDED,
    }


def _where(entry: dict) -> str:
    """An entry's backend, with its cloud account when it has a named one."""
    return "{} ({})".format(entry["backend"], entry["account"]) if entry["account"] else entry["backend"]


def _entry_rows(entries: List[dict]) -> List[str]:
    """One row per cost line; an entry's name and place are printed on its first row only."""
    rows = []
    for entry in entries:
        for index, cost in enumerate(entry["lines"]):
            price = ("unknown" if cost["amount"] is None
                     else "{:.4f} {}/h".format(cost["amount"], cost["currency"]))
            row = "  {:<28} {:<22} {:<8} {:<36} {}".format(
                entry["name"] if index == 0 else "", _where(entry) if index == 0 else "",
                cost["item"], cost["sku"], price)
            rows.append(row + ("  ({})".format(cost["note"]) if cost["note"] else ""))
    return rows


def _total_rows(totals: List[dict], label: str) -> List[str]:
    return ["  {} {}: {:.4f} per hour, {:.2f} per day, {:.2f} per month ({} h)".format(
        label, total["currency"], total["hour"], total["day"], total["month"], cloud_prices.HOURS_PER_MONTH)
        for total in totals]


def render(found: dict, lab_name: str = "") -> List[str]:
    """The text report of estimate()'s result, one string per line; [] for a lab with no cloud node."""
    if not found["nodes"]:
        return []
    out = ["Estimated cloud cost{}, every node running:".format(" of '{}'".format(lab_name) if lab_name else ""),
           "  " + DISCLAIMER]
    out += _entry_rows(found["nodes"])
    out += _total_rows(found["totals"], "Lab total") or ["  Lab total: unknown"]
    if found["unknown"]:
        out.append("  {} price(s) unknown: the total is a lower bound.".format(found["unknown"]))
    if found["shared"]:
        out.append("Shared by every lab of the cloud account, not part of the lab total:")
        out += _entry_rows(found["shared"])
        out += _total_rows(found["shared_totals"], "Shared total")
    out.append("Not included: {}.".format(found["excluded"]))
    return out
