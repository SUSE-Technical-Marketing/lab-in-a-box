#!/usr/bin/env python3
"""
The EC2 instance types a region actually offers, with their on-demand prices, so a lab definition states the CPU and
memory a node needs and the backend buys the cheapest instance that satisfies it.

Two AWS APIs, kept separate because they need different permissions and different endpoints:

  - ec2 describe-instance-types supplies the specifications. It is region-scoped, so it already answers "is this
    type available here", and it needs only the ec2:DescribeInstanceTypes permission every other call here uses.
  - pricing get-products supplies the prices. It is a different service, needs pricing:GetProducts, and its endpoint
    lives in a fixed region of its own rather than the lab's region.

Intersecting the two means regional availability needs no separate query: a type absent from either mapping is never
a candidate.

    region_instance_types(run_aws, arch)        -> {type name: (vcpus, memory GiB)}
    region_gpu_types(run_aws, arch)             -> {type name: (GPU count, "manufacturer model")}
    with_gpus(gpu_types, count, model)          -> the type names with at least `count` GPUs of `model`
    region_prices(run_aws, region)              -> {type name: USD per hour}, empty when pricing is unavailable
    cheapest_sufficient(cpu, mem_mb, specs, prices) -> type name, or "" when nothing qualifies
    ebs_gb_month_price(run_aws, region, type)   -> USD per GiB and month of an EBS volume type
    public_ipv4_hour_price(run_aws, region)     -> USD per hour of a public IPv4 address in use
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

import json
from typing import Dict, Iterator, Tuple

__version__ = "__LABVERSION__"

# The region hosting the Price List API endpoint. The API is not offered in every region, and the prices it returns
# are selected by the regionCode filter rather than by the endpoint, so this is unrelated to the lab's own region.
PRICING_ENDPOINT_REGION = "us-east-1"

# Price List filters pinning a single comparable price per instance type: a plain Linux instance on shared tenancy
# with no bundled software. Without capacitystatus the same type also returns its reservation prices.
_PRICE_FILTERS = (
    "Type=TERM_MATCH,Field=operatingSystem,Value=Linux",
    "Type=TERM_MATCH,Field=tenancy,Value=Shared",
    "Type=TERM_MATCH,Field=preInstalledSw,Value=NA",
    "Type=TERM_MATCH,Field=capacitystatus,Value=Used",
)


def _on_demand_usd(result) -> Iterator[Tuple[dict, float]]:
    """
    Every (product attributes, on-demand USD price) in a `pricing get-products` answer. A product with several price
    dimensions yields its lowest real one: a zero price is a placeholder, not a free product.
    """
    for item in (result or {}).get("PriceList") or []:
        try:
            entry = json.loads(item) if isinstance(item, str) else item
            attributes = (entry.get("product") or {}).get("attributes") or {}
            found = [
                float(((dimension.get("pricePerUnit") or {}).get("USD")) or 0.0)
                for term in ((entry.get("terms") or {}).get("OnDemand") or {}).values()
                for dimension in (term.get("priceDimensions") or {}).values()
            ]
        except (ValueError, AttributeError):
            continue
        real = [price for price in found if price > 0]
        if real:
            yield attributes, min(real)


def region_instance_types(run_aws, arch: str = "x86_64") -> Dict[str, Tuple[int, float]]:
    """
    Every current-generation, on-demand instance type the caller's region offers for `arch` ("x86_64" or "arm64"),
    mapped to its (vCPU count, memory in GiB).

    `run_aws` is a callable taking the `aws` CLI arguments after the region and output format and returning the
    parsed JSON, i.e. AWSBackend._aws. The region is therefore the caller's, never this module's business.

    Raises RuntimeError, from `run_aws`, when the lookup itself fails.
    """
    result = run_aws(
        "ec2", "describe-instance-types",
        "--filters",
        "Name=current-generation,Values=true",
        "Name=supported-usage-class,Values=on-demand",
        "Name=processor-info.supported-architecture,Values={}".format(arch),
    )
    specs = {}
    for entry in (result or {}).get("InstanceTypes") or []:
        name = entry.get("InstanceType")
        vcpus = (entry.get("VCpuInfo") or {}).get("DefaultVCpus")
        mem_mib = (entry.get("MemoryInfo") or {}).get("SizeInMiB")
        if name and vcpus and mem_mib:
            specs[name] = (int(vcpus), int(mem_mib) / 1024.0)
    return specs


def region_gpu_types(run_aws, arch: str = "x86_64") -> Dict[str, Tuple[int, str]]:
    """
    Every current-generation, on-demand instance type of the caller's region for `arch` that has GPUs, mapped to
    (how many, "<manufacturer> <model>" of the first kind, such as "NVIDIA T4"). A type without a GpuInfo block has
    none and is left out. `run_aws` and the error raised are those of region_instance_types().
    """
    result = run_aws(
        "ec2", "describe-instance-types",
        "--filters",
        "Name=current-generation,Values=true",
        "Name=supported-usage-class,Values=on-demand",
        "Name=processor-info.supported-architecture,Values={}".format(arch),
    )
    found = {}
    for entry in (result or {}).get("InstanceTypes") or []:
        gpus = (entry.get("GpuInfo") or {}).get("Gpus") or []
        count = sum(int(gpu.get("Count") or 0) for gpu in gpus)
        if entry.get("InstanceType") and count:
            found[entry["InstanceType"]] = (count, "{} {}".format(
                gpus[0].get("Manufacturer") or "", gpus[0].get("Name") or "").strip())
    return found


def with_gpus(gpu_types: Dict[str, Tuple[int, str]], count: int, model: str = "") -> set:
    """
    The names in `gpu_types` (see region_gpu_types()) with at least `count` GPUs whose "<manufacturer> <model>"
    contains `model`, whatever the case; every kind of GPU when `model` is empty.
    """
    wanted = model.strip().lower()
    return {name for name, (have, kind) in gpu_types.items() if have >= int(count) and wanted in kind.lower()}


def region_prices(run_aws, region: str, endpoint_region: str = PRICING_ENDPOINT_REGION) -> Dict[str, float]:
    """
    The on-demand USD-per-hour price of every instance type priced in `region`, keyed by type name.

    `run_aws` is AWSBackend._aws, called with region=`endpoint_region` because the Price List API is not served from
    every region. Returns an empty mapping when the API is unreachable, the `aws` CLI is absent, or the credentials
    lack pricing:GetProducts, so a caller can fall back to its own sizing table instead of failing.
    """
    try:
        result = run_aws(
            "pricing", "get-products",
            "--service-code", "AmazonEC2",
            "--filters", "Type=TERM_MATCH,Field=regionCode,Value={}".format(region), *_PRICE_FILTERS,
            region=endpoint_region,
        )
    except (RuntimeError, OSError, ValueError):
        return {}
    prices = {}
    for attributes, price in _on_demand_usd(result):
        name = attributes.get("instanceType")
        if name and (name not in prices or price < prices[name]):
            prices[name] = price
    return prices


def cheapest_sufficient(vm_cpu: int, vm_mem_mb: int, specs: Dict[str, Tuple[int, float]],
                        prices: Dict[str, float]) -> str:
    """
    The name of the cheapest instance type in `specs` with at least `vm_cpu` vCPUs and `vm_mem_mb` MiB of memory and
    a known price in `prices`.

    Returns "" when either mapping is empty or nothing satisfies both minimums, which is a caller's signal to size
    the VM from its own table rather than to guess at a price.
    """
    needed_mem_gib = int(vm_mem_mb) / 1024.0
    candidates = [
        (price, name) for name, price in prices.items()
        if name in specs and specs[name][0] >= int(vm_cpu) and specs[name][1] >= needed_mem_gib
    ]
    return min(candidates)[1] if candidates else ""


def ebs_gb_month_price(run_aws, region: str, volume_type: str,
                       endpoint_region: str = PRICING_ENDPOINT_REGION) -> float:
    """
    The USD price of one GiB of `volume_type` EBS storage (such as "gp3") for one month in `region`.

    Raises RuntimeError, from `run_aws`, when the Price List API cannot be asked, and LookupError when it lists no
    such volume type for the region.
    """
    result = run_aws(
        "pricing", "get-products",
        "--service-code", "AmazonEC2",
        "--filters",
        "Type=TERM_MATCH,Field=regionCode,Value={}".format(region),
        "Type=TERM_MATCH,Field=productFamily,Value=Storage",
        "Type=TERM_MATCH,Field=volumeApiName,Value={}".format(volume_type),
        region=endpoint_region,
    )
    found = [price for _attributes, price in _on_demand_usd(result)]
    if not found:
        raise LookupError("AWS lists no {} storage price for {}".format(volume_type, region))
    return min(found)


# The Price List groups of provisioned IOPS, each with the number of IOPS of one volume billed at its rate (None:
# all the rest).
IOPS_TIERS = (("EBS IOPS", 32000), ("EBS IOPS Tier 2", 32000), ("EBS IOPS Tier 3", None))


def ebs_iops_month_prices(run_aws, region: str, volume_type: str,
                          endpoint_region: str = PRICING_ENDPOINT_REGION) -> Dict[str, float]:
    """
    The USD price of one provisioned IOPS of a `volume_type` EBS volume for one month in `region`, per Price List
    group (see IOPS_TIERS). A group the Price List does not have for the volume type is absent.

    Raises RuntimeError, from `run_aws`, when the Price List API cannot be asked.
    """
    result = run_aws(
        "pricing", "get-products",
        "--service-code", "AmazonEC2",
        "--filters",
        "Type=TERM_MATCH,Field=regionCode,Value={}".format(region),
        "Type=TERM_MATCH,Field=groupDescription,Value=IOPS",
        "Type=TERM_MATCH,Field=volumeApiName,Value={}".format(volume_type),
        region=endpoint_region,
    )
    prices = {}
    for attributes, price in _on_demand_usd(result):
        group = attributes.get("group", "")
        prices[group] = min(price, prices.get(group, price))
    return prices


def ebs_iops_month_cost(prices: Dict[str, float], iops: int) -> float:
    """
    What `iops` provisioned IOPS of one volume cost for one month at `prices` (ebs_iops_month_prices()), each tier
    of IOPS_TIERS at its own rate. Raises LookupError when a tier the volume reaches has no price.
    """
    cost, left = 0.0, int(iops)
    for group, size in IOPS_TIERS:
        if left <= 0:
            break
        if group not in prices:
            raise LookupError("AWS lists no '{}' price for these IOPS".format(group))
        billed = left if size is None else min(left, size)
        cost += billed * prices[group]
        left -= billed
    return cost


def public_ipv4_hour_price(run_aws, region: str, endpoint_region: str = PRICING_ENDPOINT_REGION) -> float:
    """
    The USD price of one hour of a public IPv4 address attached to a running instance in `region`.

    Raises RuntimeError, from `run_aws`, when the Price List API cannot be asked, and LookupError when it lists no
    such price for the region.
    """
    result = run_aws(
        "pricing", "get-products",
        "--service-code", "AmazonVPC",
        "--filters",
        "Type=TERM_MATCH,Field=regionCode,Value={}".format(region),
        "Type=TERM_MATCH,Field=group,Value=VPCPublicIPv4Address",
        region=endpoint_region,
    )
    for attributes, price in _on_demand_usd(result):
        if str(attributes.get("usagetype", "")).endswith("InUseAddress"):
            return price
    raise LookupError("AWS lists no public IPv4 address price for {}".format(region))
