#!/usr/bin/env python3.11
# The lab cost estimate — see 170_lab_cost.sh. Backends are faked: nothing here reads a credential or a network.
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))
sys.path.insert(0, str(_REPO / "scripts"))

import backends  # noqa: E402
import check_lab  # noqa: E402
import cloud_prices as cp  # noqa: E402
import estimate_lab_cost  # noqa: E402
import lab_cost  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def near(a, b):
    return abs(a - b) < 1e-9


class FakeBackend(backends.VMBackend):
    """A cloud backend that prices compute at `rate` per vCPU and hour, and records what it was asked."""

    def __init__(self, account, currency, rate, address=0.005):
        self.account = account
        self.currency = currency
        self.rate = rate
        self.address = address
        self.asked = []

    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        self.asked.append((str(vm_cpu), str(vm_mem_mb), str(vm_dsk_gb), cloud_instance_type))
        sku = cloud_instance_type or "{}cpu".format(vm_cpu)
        return [cp.line(cp.COMPUTE, sku, self.rate * int(vm_cpu), self.currency),
                cp.line(cp.ADDRESS, "public IPv4", self.address, self.currency)]


LAB = {
    "common": {"VM_CPU": "2", "VM_MEM": "4096", "VM_DSK": "40", "mydomain": "demo.lab", "mydns": "10.0.0.1",
               "mygw": "10.0.0.1", "mymask": "24"},
    "nodes": {
        "a1.demo.lab": {"backend": "aws", "VM_CPU": "4", "cloud_instance_type": "m7i.xlarge"},
        "a2.demo.lab": {"backend": "aws"},
        "h1.demo.lab": {"backend": "hetzner"},
        "kvm1.demo.lab": {"myip": "10.0.0.11"},
        "old.demo.lab": {"backend": "aws", "existing": True},
    },
}
AWS = FakeBackend("tmm", "USD", 0.01)
HETZNER = FakeBackend("", "EUR", 0.003, address=None)


def backend_name(definition, config, vm_name):
    return (definition["nodes"][vm_name] or {}).get("backend") or "libvirt"


def get_backend(definition, config, vm_name, **kwargs):
    return {"aws": AWS, "hetzner": HETZNER}[backend_name(definition, config, vm_name)]


def run(lab=LAB, config=None, getter=get_backend):
    with mock.patch.object(backends, "effective_backend_name", side_effect=backend_name), \
            mock.patch.object(backends, "get_backend", side_effect=getter):
        return lab_cost.estimate(lab, config or {}, {"VM_DSK": "20"})


found = run()
names = [entry["name"] for entry in found["nodes"]]
check("only the nodes a cloud backend creates are priced: no KVM node, no existing node",
      names == ["a1.demo.lab", "a2.demo.lab", "h1.demo.lab"])
check("a node is priced at its own size and explicit instance type, the lab's values over the defaults",
      AWS.asked[0] == ("4", "4096", "40", "m7i.xlarge") and AWS.asked[2] == ("2", "4096", "40", ""))
check("a node's entry names its backend and its cloud account",
      (found["nodes"][0]["backend"], found["nodes"][0]["account"]) == ("aws", "tmm"))

totals = {total["currency"]: total for total in found["totals"]}
check("one total per currency, never converted", sorted(totals) == ["EUR", "USD"])
check("the hourly total is every known line of that currency",
      near(totals["USD"]["hour"], 0.04 + 0.005 + 0.02 + 0.005) and near(totals["EUR"]["hour"], 0.006))
check("a day is 24 hours and a month 730",
      near(totals["USD"]["day"], totals["USD"]["hour"] * 24)
      and near(totals["USD"]["month"], totals["USD"]["hour"] * 730))
check("an unknown line is counted and adds nothing", found["unknown"] == 1)

shared = {entry["name"]: entry for entry in found["shared"]}
check("each cloud account's DNS VM is listed once, apart from the nodes",
      sorted(shared) == ["lab-dns-aws-tmm", "lab-dns-hetzner"])
check("the DNS VM is priced once per account, at the size it is created with",
      len(AWS.asked) == 3 and AWS.asked[1] == (str(lab_cost.CLOUD_INFRA_VM_CPUS), str(lab_cost.CLOUD_INFRA_VM_MEM_MIB),
                        str(lab_cost.CLOUD_INFRA_VM_DSK_GIB), ""))
check("what is shared is totalled on its own and is not in the lab's total",
      near(totals["USD"]["hour"], 0.07) and found["shared_totals"] != found["totals"])
check("no overlay hub without a node on the overlay", len(found["shared"]) == 2)

# ── the overlay hub ──────────────────────────────────────────────────────────
HUB = FakeBackend("hub", "USD", 0.01)
overlay_lab = json.loads(json.dumps(LAB))
overlay_lab["common"]["overlay"] = True
with mock.patch.object(backends, "get_backend_for_account", return_value=(HUB, "aws")) as hub_getter:
    found = run(overlay_lab, config={"OVERLAY_HUB_ACCOUNT": "hub"})
shared_names = [entry["name"] for entry in found["shared"]]
check("a lab on the overlay lists the hub of OVERLAY_HUB_ACCOUNT as shared",
      hub_getter.call_args[0][0] == "hub" and "lab-overlay-gw-aws-hub" in shared_names and len(HUB.asked) == 1)
check("and one gateway VM for every other cloud account it has nodes in",
      shared_names[-2:] == ["lab-overlay-gw-aws-tmm", "lab-overlay-gw-hetzner"])
with mock.patch.object(backends, "get_backend_for_account", return_value=(AWS, "aws")):
    found = run(overlay_lab, config={"OVERLAY_HUB_ACCOUNT": "tmm"})
shared_names = [entry["name"] for entry in found["shared"]]
check("the hub's own account needs no gateway of its own",
      shared_names.count("lab-overlay-gw-aws-tmm") == 1 and shared_names[-1] == "lab-overlay-gw-hetzner")
with mock.patch.object(backends, "get_backend_for_account", side_effect=SystemExit(1)):
    found = run(overlay_lab, config={"OVERLAY_HUB_ACCOUNT": "tmm"})
shared_names = [entry["name"] for entry in found["shared"]]
check("a hub account that cannot be read is an unknown shared line, not a failure",
      "overlay hub" in shared_names
      and found["shared"][shared_names.index("overlay hub")]["lines"][0]["amount"] is None)
check("and its own account still gets no gateway", "lab-overlay-gw-aws-tmm" not in shared_names
      and "lab-overlay-gw-hetzner" in shared_names)

# ── failures never escape ────────────────────────────────────────────────────


class Broken(FakeBackend):
    def hourly_cost(self, vm_cpu, vm_mem_mb, vm_dsk_gb, cloud_instance_type=""):
        raise SystemExit("no instance type is big enough")


def broken_getter(definition, config, vm_name, **kwargs):
    if vm_name == "a1.demo.lab":
        raise SystemExit("cloud account 'tmm' could not be decrypted")
    return Broken("tmm", "USD", 0.01)


found = run(getter=broken_getter)
check("an account that cannot be read and a backend that ends the run both give unknown lines",
      len(found["nodes"]) == 3 and found["unknown"] == 3 and found["totals"] == []
      and "decrypted" in found["nodes"][0]["lines"][0]["note"]
      and "big enough" in found["nodes"][1]["lines"][0]["note"])

off_cloud = run({"common": LAB["common"], "nodes": {"kvm1.demo.lab": {"myip": "10.0.0.11"}}})
check("a lab with no cloud node has nothing to estimate", off_cloud["nodes"] == [] and off_cloud["shared"] == [])
check("and renders as no report at all", lab_cost.render(off_cloud) == [])

# ── the report ───────────────────────────────────────────────────────────────
text = "\n".join(lab_cost.render(run(), "demo.json"))
check("the report names the lab and every priced node", "demo.json" in text and all(n in text for n in names))
check("the report gives the totals per hour, per day and per month of 730 hours",
      "Lab total USD: 0.0700 per hour, 1.68 per day, 51.10 per month (730 h)" in text and "Lab total EUR" in text)
check("the report says a total with unknown prices is a lower bound", "1 price(s) unknown" in text
      and "lower bound" in text)
check("the report keeps the shared VMs under their own heading, after the lab's total",
      text.index("Lab total") < text.index("not part of the lab total") < text.index("lab-dns-aws-tmm"))
check("the report says, before any amount, that the amounts are estimates and the bill may differ",
      "ESTIMATE" in text and "may differ" in text and text.index(lab_cost.DISCLAIMER) < text.index("per hour"))
check("the report says what no line covers", "Not included: " + lab_cost.EXCLUDED in text)
check("an unknown line prints as unknown", "unknown" in text.split("h1.demo.lab")[1])
text = "\n".join(lab_cost.render(run(getter=broken_getter)))
check("a lab where nothing could be priced says its total is unknown", "Lab total: unknown" in text)

# ── check_lab.py --cost and estimate_lab_cost.py ─────────────────────────────


def cli(module, argv):
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        lab_file = Path(tmp) / "demo.json"
        lab_file.write_text(json.dumps(LAB))
        argv = [a if a != "LAB" else str(lab_file) for a in argv]
        with mock.patch.object(backends, "effective_backend_name", side_effect=backend_name), \
                mock.patch.object(backends, "get_backend", side_effect=get_backend), \
                mock.patch.object(module.primary, "load_config", return_value={}), \
                mock.patch.object(module.primary, "load_defaults", return_value={}), \
                mock.patch.object(sys, "argv", ["x"] + argv), contextlib.redirect_stdout(out):
            code = module.main()
    return code, out.getvalue()


code, out = cli(check_lab, ["--cost", "LAB"])
check("check_lab.py --cost prints the report and exits 0 with a price unknown",
      code == 0 and "Estimated cloud cost" in out and "Lab total USD" in out)
check("check_lab.py --cost runs no add-on check", "Checking" not in out)
code, out = cli(check_lab, ["--cost", "--json", "LAB"])
check("check_lab.py --cost --json prints the estimate itself",
      code == 0 and sorted(json.loads(out)) == ["excluded", "nodes", "shared", "shared_totals", "totals", "unknown"])
code, alias_out = cli(estimate_lab_cost, ["--json", "LAB"])
check("estimate_lab_cost.py prints what check_lab.py --cost prints", code == 0 and alias_out == out)
code, out = cli(estimate_lab_cost, ["--help"])
check("estimate_lab_cost.py --help explains itself without a lab", code == 0 and "check_lab.py --cost" in out)
with mock.patch.object(backends, "set_cloud_account_override") as override:
    cli(check_lab, ["--cost", "--cloud-account", "aws-tmm", "LAB"])
check("--cloud-account is applied as on setup_lab.py", override.call_args[0] == ("aws-tmm",))
try:
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        cli(check_lab, ["--cost"])
    check("check_lab.py --cost without a lab is refused", False)
except SystemExit:
    pass

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all lab_cost checks passed")
