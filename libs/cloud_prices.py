#!/usr/bin/env python3
"""
libs/cloud_prices.py: reading what a cloud provider charges per hour out of that provider's own price data.

Every cloud backend answers VMBackend.hourly_cost() with a list of cost lines, and builds them here:

    line(item, sku, amount, currency, note)   one cost line, a plain dict
    priced(item, sku, lookup)                 the line for `lookup()`, or an unknown one carrying why it failed
    cached(key, fetch)                        `fetch()` once per process and key
    http_json(url, headers)                   one GET returning parsed JSON

A cost line is {"item", "sku", "amount", "currency", "note"}:

    item        COMPUTE, DISK or ADDRESS
    sku         what is being bought, in the provider's own words (an instance type, a volume type and size)
    amount      the price of one hour as a float, or None when the provider gave no price: an unknown line
    currency    the ISO code the provider prices in, "" on an unknown line
    note        why a line is unknown, or what a reader needs to know about a known one

The remaining functions each take data already fetched from one provider and return a price from it. They raise
LookupError, with a sentence an operator can read, when that data does not hold the price asked for. None of them
converts between currencies and none of them carries a price of its own.
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

import json
import urllib.request
from typing import Callable, Dict, Iterable, List, Optional, Tuple

__version__ = "__LABVERSION__"

HOURS_PER_DAY = 24
# The month length the providers themselves quote monthly prices with.
HOURS_PER_MONTH = 730

COMPUTE = "compute"
DISK = "disk"
ADDRESS = "address"

# Compute Engine's service id in the Cloud Billing Catalog.
GCP_COMPUTE_SERVICE = "6F81-5844-456A"
GCP_CATALOG_URL = "https://cloudbilling.googleapis.com/v1/services/{}/skus?pageSize=5000{}"

# UpCloud prices are listed in hundredths of the account's currency.
_UPCLOUD_PRICE_DIVISOR = 100.0
# OVHcloud catalog prices are integers in hundred-millionths of the catalog's currency.
_OVH_PRICE_DIVISOR = 100000000.0
# Scaleway lists prices without a currency field and bills in euros.
SCALEWAY_CURRENCY = "EUR"

_CACHE = {}


def line(item: str, sku: str, amount: Optional[float] = None, currency: str = "", note: str = "") -> dict:
    """One cost line. Without `amount` it is an unknown line and carries no currency."""
    known = amount is not None
    return {"item": item, "sku": sku, "amount": float(amount) if known else None,
            "currency": currency if known else "", "note": note}


def priced(item: str, sku: str, lookup: Callable[[], Tuple[float, str]]) -> dict:
    """
    The cost line for `lookup()`, which returns (amount per hour, currency). A lookup that fails, because the price
    is not there or the provider could not be asked, gives an unknown line whose note is the reason.
    """
    try:
        amount, currency = lookup()
    except (LookupError, RuntimeError, OSError, ValueError, TypeError) as e:
        return line(item, sku, note=str(e))
    return line(item, sku, amount, currency)


def cached(key: tuple, fetch: Callable[[], object]) -> object:
    """`fetch()`, called once per process for `key`. A fetch that raises is not remembered."""
    if key not in _CACHE:
        _CACHE[key] = fetch()
    return _CACHE[key]


def http_json(url: str, headers: Optional[Dict[str, str]] = None) -> object:
    """The parsed JSON body of one GET of `url`. Raises OSError when the request fails, ValueError on a bad body."""
    req = urllib.request.Request(url, method="GET", headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _hetzner_hourly(prices: Iterable[dict], location: Optional[str]) -> float:
    """
    The net hourly price in a Hetzner `prices` list for `location`. Without a location Hetzner chooses one when the
    server is created, so the highest price of any location is returned.
    """
    found = [float(p["price_hourly"]["net"]) for p in prices or []
             if not location or p.get("location") == location]
    if not found:
        raise LookupError("Hetzner lists no price for location '{}'".format(location or "any"))
    return max(found)


def hetzner_server_hourly(server_type: dict, location: Optional[str]) -> float:
    """The net hourly price of `server_type`, one entry of GET /server_types, in `location`."""
    return _hetzner_hourly(server_type.get("prices"), location)


def hetzner_ipv4_hourly(pricing: dict, location: Optional[str]) -> float:
    """The net hourly price of a primary IPv4 address in `location`, from the "pricing" object of GET /pricing."""
    for entry in pricing.get("primary_ips") or []:
        if entry.get("type") == "ipv4":
            return _hetzner_hourly(entry.get("prices"), location)
    raise LookupError("Hetzner lists no primary IPv4 price")


def gcp_skus(token: str, fetch: Callable[[str, Dict[str, str]], object] = http_json) -> List[dict]:
    """Every Compute Engine SKU of the Cloud Billing Catalog, read page by page with OAuth access `token`."""
    skus, page = [], ""
    while True:
        suffix = "&pageToken={}".format(page) if page else ""
        answer = fetch(GCP_CATALOG_URL.format(GCP_COMPUTE_SERVICE, suffix),
                       {"Authorization": "Bearer {}".format(token)}) or {}
        skus.extend(answer.get("skus") or [])
        page = answer.get("nextPageToken") or ""
        if not page:
            return skus


def _gcp_rate(sku: dict) -> Tuple[float, str]:
    """The (price per hour of one unit, currency) of a catalog SKU. A monthly unit is spread over the month."""
    expression = sku["pricingInfo"][0]["pricingExpression"]
    rates = [(int(rate["unitPrice"].get("units") or 0) + int(rate["unitPrice"].get("nanos") or 0) / 1e9,
              rate["unitPrice"].get("currencyCode", ""))
             for rate in expression.get("tieredRates") or []]
    if not rates:
        raise LookupError("the SKU '{}' carries no rate".format(sku.get("description", "")))
    amount, currency = max(rates)
    if str(expression.get("usageUnit", "")).endswith(".mo"):
        amount /= HOURS_PER_MONTH
    return amount, currency


# What each Compute Engine SKU description starts with, per priced part of an E2 custom instance.
_GCP_SKU_PREFIXES = {
    "core": "E2 Instance Core running in",
    "ram": "E2 Instance Ram running in",
    "disk": "Balanced PD Capacity",
    "address": "External IP Charge on a Standard VM",
}


def gcp_unit_prices(skus: Iterable[dict], region: str) -> Dict[str, Tuple[float, str]]:
    """
    The on-demand (price per hour, currency) in `region` of one E2 vCPU ("core"), one GiB of E2 memory ("ram"), one
    GiB of balanced persistent disk ("disk") and one external IPv4 address ("address"). A part the catalog does not
    price for the region is absent from the result.
    """
    found = {}
    for sku in skus:
        if (sku.get("category") or {}).get("usageType") != "OnDemand":
            continue
        regions = sku.get("serviceRegions") or []
        if region not in regions and "global" not in regions:
            continue
        description = str(sku.get("description", ""))
        for part, prefix in _GCP_SKU_PREFIXES.items():
            if part not in found and description.startswith(prefix):
                try:
                    found[part] = _gcp_rate(sku)
                except (LookupError, KeyError, IndexError, ValueError, TypeError):
                    continue
    return found


def gcp_unit_price(prices: Dict[str, Tuple[float, str]], part: str, region: str) -> Tuple[float, str]:
    """`prices[part]` from gcp_unit_prices(), or a LookupError naming what the catalog lacks."""
    if part not in prices:
        raise LookupError("the Cloud Billing Catalog lists no '{}' price for {}".format(
            _GCP_SKU_PREFIXES[part], region))
    return prices[part]


def alibaba_lines(answer: dict, instance_type: str, disk_gb: int) -> List[dict]:
    """
    The cost lines in a DescribePrice answer for one pay-as-you-go instance with its system disk: one line for the
    instance type and one for the disk when the answer itemises them, else one compute line for both together.
    """
    price = ((answer or {}).get("PriceInfo") or {}).get("Price") or {}
    if price.get("TradePrice") is None:
        raise LookupError("Alibaba Cloud returned no price for {}".format(instance_type))
    currency = price.get("Currency", "")
    details = {d.get("Resource"): d.get("TradePrice")
               for d in (price.get("DetailInfos") or {}).get("DetailInfo") or []}
    disk_sku = "system disk, {} GiB".format(disk_gb)
    if details.get("instanceType") is not None and details.get("systemDisk") is not None:
        return [line(COMPUTE, instance_type, details["instanceType"], currency),
                line(DISK, disk_sku, details["systemDisk"], currency)]
    return [line(COMPUTE, instance_type, price["TradePrice"], currency, note="includes the " + disk_sku)]


def alibaba_data_disks(answer: dict) -> Tuple[float, str]:
    """
    The (price per hour, currency) of the data disks in a DescribePrice answer for one pay-as-you-go instance.
    Raises LookupError when the answer does not itemise them.
    """
    price = ((answer or {}).get("PriceInfo") or {}).get("Price") or {}
    for detail in (price.get("DetailInfos") or {}).get("DetailInfo") or []:
        if detail.get("Resource") == "dataDisk" and detail.get("TradePrice") is not None:
            return float(detail["TradePrice"]), price.get("Currency", "")
    raise LookupError("Alibaba Cloud's price does not itemise the data disks")


def scaleway_hourly(products: Dict[str, dict], server_type: str) -> float:
    """The hourly price of `server_type` in the "servers" mapping of GET /products/servers."""
    amount = float((products.get(server_type) or {}).get("hourly_price") or 0.0)
    if amount <= 0:
        raise LookupError("Scaleway lists no price for {}".format(server_type))
    return amount


def upcloud_zone(prices: dict, zone: str) -> dict:
    """The entry of `zone` in the answer of GET /price."""
    for entry in ((prices or {}).get("prices") or {}).get("zone") or []:
        if entry.get("name") == zone:
            return entry
    raise LookupError("UpCloud lists no prices for zone {}".format(zone))


def upcloud_hourly(zone_prices: dict, key: str) -> float:
    """The hourly price of one unit of `key` (such as "server_plan_2xCPU-4GB" or "storage_maxiops") in a zone."""
    entry = zone_prices.get(key)
    if not entry or entry.get("price") is None:
        raise LookupError("UpCloud lists no price for {} in zone {}".format(key, zone_prices.get("name", "")))
    return float(entry["price"]) / float(entry.get("amount") or 1) / _UPCLOUD_PRICE_DIVISOR


def upcloud_plan_storage_gb(plans: dict, plan: str) -> int:
    """The GiB of storage included in `plan`, from the answer of GET /plan; 0 when the plan includes none."""
    for entry in ((plans or {}).get("plans") or {}).get("plan") or []:
        if entry.get("name") == plan:
            return int(entry.get("storage_size") or 0)
    return 0


def ovh_hourly(catalog: dict, plan_code: str) -> Tuple[float, str]:
    """The (hourly price, currency) of `plan_code` in a public cloud order catalog."""
    currency = (catalog.get("locale") or {}).get("currencyCode", "")
    for addon in catalog.get("addons") or []:
        if addon.get("planCode") != plan_code:
            continue
        for pricing in addon.get("pricings") or []:
            if "consumption" in (pricing.get("capacities") or []) and pricing.get("intervalUnit") == "hour":
                return float(pricing["price"]) / _OVH_PRICE_DIVISOR, currency
    raise LookupError("the OVHcloud catalog lists no hourly price for {}".format(plan_code))


def ovh_volume_hourly(catalog: dict, volume_type: str) -> Tuple[float, str]:
    """
    The (hourly price of one GiB, currency) of a `volume_type` volume in a public cloud order catalog: its plan
    "volume.<type>.consumption", which is the price in a region of one zone.
    """
    plan_code = "volume.{}.consumption".format(volume_type)
    currency = (catalog.get("locale") or {}).get("currencyCode", "")
    for addon in catalog.get("addons") or []:
        if addon.get("planCode") != plan_code:
            continue
        for pricing in addon.get("pricings") or []:
            if "consumption" in (pricing.get("capacities") or []) and pricing.get("intervalUnit") in ("none", "hour"):
                return float(pricing["price"]) / _OVH_PRICE_DIVISOR, currency
    raise LookupError("the OVHcloud catalog lists no hourly price for {}".format(plan_code))
