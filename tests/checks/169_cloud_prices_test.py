#!/usr/bin/env python3.11
# Per-hour cloud prices — see 169_cloud_prices.sh. Every provider call is faked: nothing here reaches a network.
import json
import sys
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import aws_catalog  # noqa: E402
import backends  # noqa: E402
import cloud_prices as cp  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def near(a, b):
    return a is not None and abs(a - b) < 1e-9


def by_item(lines):
    return {entry["item"]: entry for entry in lines}


def fresh():
    cp._CACHE.clear()
    backends.AWSBackend._CATALOG_CACHE.clear()


# ── line(), priced(), cached() ───────────────────────────────────────────────
known = cp.line(cp.COMPUTE, "t3.small", 0.02, "USD")
unknown = cp.line(cp.COMPUTE, "t3.small", note="why")
check("a known line carries its amount and currency", known["amount"] == 0.02 and known["currency"] == "USD")
check("an unknown line has no amount and no currency", unknown["amount"] is None and unknown["currency"] == "")
check("a zero price is a known price", cp.line(cp.DISK, "x", 0, "EUR")["amount"] == 0.0)


def _fails():
    raise LookupError("no such price")


failed = cp.priced(cp.DISK, "gp3", _fails)
check("priced() turns a failed lookup into an unknown line that says why",
      failed["amount"] is None and failed["note"] == "no such price")
check("priced() turns a provider that cannot be asked into an unknown line",
      cp.priced(cp.DISK, "gp3", lambda: (_ for _ in ()).throw(RuntimeError("denied")))["note"] == "denied")
check("priced() keeps a lookup's amount and currency", cp.priced(cp.DISK, "gp3", lambda: (1.5, "CHF")) ==
      cp.line(cp.DISK, "gp3", 1.5, "CHF"))

fresh()
counted = []
for _ in range(3):
    cp.cached(("k",), lambda: counted.append(1) or "v")
check("cached() fetches once per key", len(counted) == 1)
try:
    cp.cached(("bad",), _fails)
except LookupError:
    pass
check("cached() does not remember a fetch that failed", ("bad",) not in cp._CACHE)

# ── AWS: EBS and public address prices ───────────────────────────────────────


def _product(attributes, usd):
    return json.dumps({"product": {"attributes": attributes},
                       "terms": {"OnDemand": {"t": {"priceDimensions": {"d": {"pricePerUnit": {"USD": str(usd)}}}}}}})


aws_calls = []


def fake_aws(*args, **kwargs):
    aws_calls.append((args, kwargs))
    if "AmazonVPC" in args:
        return {"PriceList": [
            _product({"usagetype": "EUC1-PublicIPv4:IdleAddress"}, 0.007),
            _product({"usagetype": "EUC1-PublicIPv4:InUseAddress"}, 0.005)]}
    if "Type=TERM_MATCH,Field=productFamily,Value=Storage" in args:
        return {"PriceList": [_product({"volumeApiName": "gp3"}, 0.0952)]}
    if "pricing" in args:
        return {"PriceList": [_product({"instanceType": "t3a.medium"}, 0.0432)]}
    return {"InstanceTypes": [{"InstanceType": "t3a.medium", "VCpuInfo": {"DefaultVCpus": 2},
                               "MemoryInfo": {"SizeInMiB": 4096}}]}


check("ebs_gb_month_price() reads the volume type's price", aws_catalog.ebs_gb_month_price(
    fake_aws, "eu-central-1", "gp3") == 0.0952)
check("ebs_gb_month_price() asks for that volume type in that region",
      "Type=TERM_MATCH,Field=volumeApiName,Value=gp3" in aws_calls[-1][0]
      and "Type=TERM_MATCH,Field=regionCode,Value=eu-central-1" in aws_calls[-1][0])
check("ebs_gb_month_price() asks the Price List API's own region", aws_calls[-1][1] == {"region": "us-east-1"})
check("public_ipv4_hour_price() takes the in-use price, not the idle one",
      aws_catalog.public_ipv4_hour_price(fake_aws, "eu-central-1") == 0.005)
for name, call in (("ebs_gb_month_price", lambda: aws_catalog.ebs_gb_month_price(lambda *a, **k: {}, "r", "gp3")),
                   ("public_ipv4_hour_price", lambda: aws_catalog.public_ipv4_hour_price(lambda *a, **k: {}, "r"))):
    try:
        call()
        check("{}() raises LookupError when AWS lists no price".format(name), False)
    except LookupError:
        pass

fresh()
aws = backends.AWSBackend("eu-central-1", access_key="AKIAX", secret_key="s")
with mock.patch.object(aws, "_aws", side_effect=fake_aws):
    found = by_item(aws.hourly_cost(2, 4096, 80))
check("aws: compute is the on-demand price of the type it would create",
      found["compute"]["sku"] == "t3a.medium" and found["compute"]["amount"] == 0.0432)
check("aws: the disk is its size at the monthly price spread over the month",
      near(found["disk"]["amount"], 0.0952 * 80 / 730) and found["disk"]["sku"] == "EBS gp3, 80 GiB")
check("aws: one public IPv4 address in use", found["address"]["amount"] == 0.005)
check("aws: every line is in USD", {entry["currency"] for entry in found.values()} == {"USD"})

fresh()
with mock.patch.object(aws, "_aws", side_effect=fake_aws):
    explicit = by_item(aws.hourly_cost(2, 4096, 80, cloud_instance_type="m8g.large"))
check("aws: an explicit instance type replaces the picked one, and is unknown when AWS prices none",
      explicit["compute"]["sku"] == "m8g.large" and explicit["compute"]["amount"] is None)

fresh()
with mock.patch.object(aws, "_aws", side_effect=RuntimeError("AccessDenied pricing:GetProducts")):
    denied = aws.hourly_cost(2, 4096, 80)
check("aws: without the pricing permission every line is unknown and none is missing",
      [entry["item"] for entry in denied] == ["compute", "disk", "address"]
      and all(entry["amount"] is None for entry in denied))

# ── Hetzner ──────────────────────────────────────────────────────────────────
HETZNER_TYPE = {"server_types": [{"name": "cx22", "prices": [
    {"location": "fsn1", "price_hourly": {"net": "0.0060", "gross": "0.0071"}},
    {"location": "ash", "price_hourly": {"net": "0.0080", "gross": "0.0080"}}]}]}
HETZNER_PRICING = {"pricing": {"currency": "EUR", "primary_ips": [{"type": "ipv4", "prices": [
    {"location": "fsn1", "price_hourly": {"net": "0.0008", "gross": "0.0010"}},
    {"location": "ash", "price_hourly": {"net": "0.0009", "gross": "0.0009"}}]}]}}


def fake_hetzner(method, path, body=None):
    return HETZNER_PRICING if path == "/pricing" else HETZNER_TYPE


fresh()
hetzner = backends.HetznerBackend("tok", location="fsn1")
with mock.patch.object(hetzner, "_api", side_effect=fake_hetzner):
    found = by_item(hetzner.hourly_cost(2, 4096, 40))
check("hetzner: the net price of the server type in its location, in the account's currency",
      found["compute"] == cp.line(cp.COMPUTE, "cx22", 0.006, "EUR"))
check("hetzner: the primary IPv4 address of that location", found["address"]["amount"] == 0.0008)
check("hetzner: no disk line, the disk is part of the server type", "disk" not in found)

fresh()
anywhere = backends.HetznerBackend("tok")
with mock.patch.object(anywhere, "_api", side_effect=fake_hetzner):
    found = by_item(anywhere.hourly_cost(2, 4096, 40))
check("hetzner: without a location the highest price of any location, and the line says so",
      found["compute"]["amount"] == 0.008 and "HETZNER_LOCATION" in found["compute"]["note"])

fresh()
with mock.patch.object(hetzner, "_api", side_effect=RuntimeError("Hetzner API failed (401)")):
    found = hetzner.hourly_cost(2, 4096, 40)
check("hetzner: an API that refuses gives unknown lines carrying the refusal",
      all(entry["amount"] is None and "401" in entry["note"] for entry in found))

# ── GCP ──────────────────────────────────────────────────────────────────────


def _sku(description, regions, units, nanos, unit="h", usage="OnDemand"):
    return {"description": description, "category": {"usageType": usage}, "serviceRegions": regions,
            "pricingInfo": [{"pricingExpression": {"usageUnit": unit, "tieredRates": [
                {"unitPrice": {"currencyCode": "USD", "units": str(units), "nanos": nanos}}]}}]}


SKUS = [
    _sku("E2 Instance Core running in Frankfurt", ["europe-west3"], 0, 28000000),
    _sku("E2 Instance Ram running in Frankfurt", ["europe-west3"], 0, 3700000, unit="GiBy.h"),
    _sku("E2 Instance Core running in Iowa", ["us-central1"], 0, 21000000),
    _sku("Spot Preemptible E2 Instance Core running in Frankfurt", ["europe-west3"], 0, 1000000,
         usage="Preemptible"),
    _sku("Balanced PD Capacity in Frankfurt", ["europe-west3"], 0, 120000000, unit="GiBy.mo"),
    _sku("External IP Charge on a Standard VM", ["global"], 0, 5000000),
]
prices = cp.gcp_unit_prices(SKUS, "europe-west3")
check("gcp: the region's own on-demand core and memory prices",
      near(prices["core"][0], 0.028) and near(prices["ram"][0], 0.0037) and prices["core"][1] == "USD")
check("gcp: a monthly disk price is spread over the month", near(prices["disk"][0], 0.12 / 730))
check("gcp: a global SKU prices the address", near(prices["address"][0], 0.005))
check("gcp: a region the catalog does not price has no parts", cp.gcp_unit_prices(SKUS, "asia-east1").keys()
      == {"address"})

pages = [{"skus": [SKUS[0]], "nextPageToken": "p2"}, {"skus": [SKUS[1]]}]
asked = []


def fake_pages(url, headers):
    asked.append((url, headers))
    return pages[len(asked) - 1]


check("gcp: the catalog is read to its last page", len(cp.gcp_skus("tok", fetch=fake_pages)) == 2
      and "pageToken=p2" in asked[1][0] and asked[0][1] == {"Authorization": "Bearer tok"})

fresh()
gcp = backends.GCPBackend("proj", "europe-west3-a")
with mock.patch.object(gcp, "_access_token", return_value="tok"), \
        mock.patch.object(cp, "gcp_skus", return_value=SKUS):
    found = by_item(gcp.hourly_cost(3, 4000, 50))
    explicit = by_item(gcp.hourly_cost(3, 4000, 50, cloud_instance_type="n2-standard-4"))
check("gcp: the custom shape it creates, cores and memory rounded as create_vm() rounds them",
      found["compute"]["sku"] == "e2-custom-4-4096" and near(found["compute"]["amount"], 0.028 * 4 + 0.0037 * 4))
check("gcp: the boot disk by its size", near(found["disk"]["amount"], 0.12 / 730 * 50))
check("gcp: the external address", near(found["address"]["amount"], 0.005))
check("gcp: an explicit machine type is unknown, its disk and address still priced",
      explicit["compute"]["amount"] is None and explicit["compute"]["sku"] == "n2-standard-4"
      and explicit["disk"]["amount"] is not None)

fresh()
with mock.patch.object(gcp, "_access_token", side_effect=RuntimeError("no active account")):
    found = gcp.hourly_cost(2, 4096, 50)
check("gcp: without a token every line is unknown", len(found) == 3 and all(e["amount"] is None for e in found))

# ── Alibaba ──────────────────────────────────────────────────────────────────
ITEMISED = {"PriceInfo": {"Price": {"Currency": "USD", "TradePrice": 0.14, "DetailInfos": {"DetailInfo": [
    {"Resource": "instanceType", "TradePrice": 0.12}, {"Resource": "systemDisk", "TradePrice": 0.02}]}}}}
TOTAL_ONLY = {"PriceInfo": {"Price": {"Currency": "CNY", "TradePrice": 0.9}}}
alibaba = backends.AlibabaBackend("k", "s", "eu-central-1", "sg-1", "vsw-1")
with mock.patch.object(alibaba, "_aliyun", return_value=ITEMISED) as aliyun:
    found = by_item(alibaba.hourly_cost(2, 8192, 40))
sent = aliyun.call_args[0]
check("alibaba: asks DescribePrice for the type, the disk size and an hourly price",
      sent[0] == "DescribePrice" and sent[sent.index("--InstanceType") + 1] == "ecs.g6.large"
      and sent[sent.index("--SystemDisk.Size") + 1] == "40" and sent[sent.index("--PriceUnit") + 1] == "Hour")
check("alibaba: instance and system disk as their own lines",
      found["compute"]["amount"] == 0.12 and found["disk"]["amount"] == 0.02 and found["disk"]["currency"] == "USD")
with mock.patch.object(alibaba, "_aliyun", return_value=TOTAL_ONLY):
    found = alibaba.hourly_cost(2, 8192, 40)
check("alibaba: an answer that is not itemised is one line that says it includes the disk",
      len(found) == 1 and found[0]["amount"] == 0.9 and found[0]["currency"] == "CNY"
      and "system disk" in found[0]["note"])
with mock.patch.object(alibaba, "_aliyun", return_value={}):
    found = alibaba.hourly_cost(2, 8192, 40)
check("alibaba: no price in the answer is an unknown line", len(found) == 1 and found[0]["amount"] is None)

# ── Scaleway ─────────────────────────────────────────────────────────────────
fresh()
scaleway = backends.ScalewayBackend("sk", "pid", "fr-par-1")
page_one = {"servers": {"T{}".format(i): {"hourly_price": 1.0} for i in range(100)}}
page_two = {"servers": {"DEV1-M": {"hourly_price": 0.0198}, "DEV1-L": {"hourly_price": 0.0}}}
with mock.patch.object(scaleway, "_api", side_effect=[page_one, page_two]) as api:
    found = by_item(scaleway.hourly_cost(3, 4096, 40))
    free = by_item(scaleway.hourly_cost(4, 8192, 40))
check("scaleway: reads the zone's products list to its last page",
      api.call_count == 2 and api.call_args_list[0][0] == ("GET", "/products/servers?per_page=100&page=1")
      and api.call_args_list[1][0][1].endswith("page=2"))
check("scaleway: talks to version 1 of the Instance API",
      backends.ScalewayBackend.API_BASE == "https://api.scaleway.com/instance/v1")
check("scaleway: the hourly price of the server type, in euros",
      found["compute"] == cp.line(cp.COMPUTE, "DEV1-M", 0.0198, "EUR"))
check("scaleway: a type listed at zero is unknown, not free", free["compute"]["amount"] is None)
check("scaleway: the address is an unknown line, never left out", found["address"]["amount"] is None)

# ── UpCloud ──────────────────────────────────────────────────────────────────
UPCLOUD = {
    "/price": {"prices": {"zone": [{"name": "fi-hel1", "server_plan_2xCPU-4GB": {"amount": 1, "price": 4.4642},
                                    "storage_maxiops": {"amount": 1, "price": 0.028}}]}},
    "/account": {"account": {"currency": "EUR"}},
    "/plan": {"plans": {"plan": [{"name": "2xCPU-4GB", "storage_size": 80}]}},
}
fresh()
upcloud = backends.UpCloudBackend("user", "pw", "fi-hel1")
with mock.patch.object(upcloud, "_api", side_effect=lambda method, path, body=None: UPCLOUD[path]):
    within = by_item(upcloud.hourly_cost(2, 4096, 60))
    beyond = by_item(upcloud.hourly_cost(2, 4096, 100))
check("upcloud: the plan's price, listed in hundredths, in the account's currency",
      near(within["compute"]["amount"], 0.044642) and within["compute"]["currency"] == "EUR")
check("upcloud: a disk within the plan's own storage costs nothing more", within["disk"]["amount"] == 0.0)
check("upcloud: storage beyond the plan's own is priced per GiB", near(beyond["disk"]["amount"], 0.00028 * 20))
check("upcloud: the address is an unknown line", within["address"]["amount"] is None)
fresh()
elsewhere = backends.UpCloudBackend("user", "pw", "uk-lon1")
with mock.patch.object(elsewhere, "_api", side_effect=lambda method, path, body=None: UPCLOUD[path]):
    found = by_item(elsewhere.hourly_cost(2, 4096, 60))
check("upcloud: a zone the price list lacks is unknown", found["compute"]["amount"] is None
      and "uk-lon1" in found["compute"]["note"])

# ── OVHcloud ─────────────────────────────────────────────────────────────────
FLAVOR = {"id": "f-1", "name": "b3-8", "vcpus": 2, "ram": 8192, "planCodes": {"hourly": "b3-8.consumption"}}
CATALOG = {"locale": {"currencyCode": "EUR"}, "addons": [{"planCode": "b3-8.consumption", "pricings": [
    {"capacities": ["renew"], "intervalUnit": "month", "price": 2500000000},
    {"capacities": ["consumption"], "intervalUnit": "hour", "price": 5120000}]}]}


def fake_ovh(method, path, body=None):
    if path == "/me":
        return {"ovhSubsidiary": "FR"}
    return FLAVOR if path.endswith("/flavor/f-1") else [FLAVOR]


fresh()
ovh = backends.OVHcloudBackend("ak", "as", "ck", "svc", "GRA7")
with mock.patch.object(ovh, "_api", side_effect=fake_ovh), \
        mock.patch.object(cp, "http_json", return_value=CATALOG) as http:
    found = ovh.hourly_cost(2, 4096, 40)
check("ovhcloud: the flavor's hourly plan in the catalog of the account's subsidiary",
      found == [cp.line(cp.COMPUTE, "b3-8", 0.0512, "EUR")] and "ovhSubsidiary=FR" in http.call_args[0][0])


def scoped_ovh(method, path, body=None):
    if path == "/me":
        raise RuntimeError("OVHcloud API GET /me failed (403)")
    return fake_ovh(method, path, body)


fresh()
with mock.patch.object(ovh, "_api", side_effect=scoped_ovh):
    found = ovh.hourly_cost(2, 4096, 40)
check("ovhcloud: a key that may not read the subsidiary gives an unknown line naming the flavor",
      len(found) == 1 and found[0]["amount"] is None and found[0]["sku"] == "b3-8" and "403" in found[0]["note"])

# ── Exoscale ─────────────────────────────────────────────────────────────────
found = backends.ExoscaleBackend("k", "s", "ch-gva-2").hourly_cost(2, 4096, 50)
check("exoscale: one unknown line naming the instance type it would create",
      len(found) == 1 and found[0]["amount"] is None and found[0]["sku"] == "standard.medium" and found[0]["note"])

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all cloud_prices checks passed")
