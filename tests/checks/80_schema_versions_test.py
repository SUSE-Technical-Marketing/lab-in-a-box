#!/usr/bin/env python3
# Schema versions, the compatibility record and migrations — see 80_schema_versions.sh.
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import lab_schema_base  # noqa: E402
import migrations  # noqa: E402
import primary  # noqa: E402
import schema_versions as sv  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def snap(version, **fields):
    return {"schema": "addon:x", "version": version, "fields": fields}


def entry(version, breaking=False, migration=None):
    e = {"version": version, "breaking": breaking, "changes": "text"}
    if migration:
        e["migration"] = migration
    return e


def problems_for(current, entries, stored, steps=None):
    """sv.check() for one schema addon:x with snapshots `stored` (version -> snapshot) in a temporary directory."""
    tmp = Path(tempfile.mkdtemp())
    with mock.patch.object(sv, "SNAPSHOTS", tmp):
        for s in stored.values():
            sv.write_snapshot(s)
        return sv.check({"addon:x": current}, {"addon:x": entries}, steps if steps is not None else {})


# ── The repository's record matches every current schema ──────────────────────────────────────────────────────────
r = subprocess.run([sys.executable, str(_REPO / "scripts" / "schema_versions.py"), "check"], stdout=subprocess.PIPE,
                   stderr=subprocess.STDOUT, universal_newlines=True)
check("schema_versions.py check passes on the repository:\n" + r.stdout, r.returncode == 0)
current = sv.current_snapshots()
check("every add-on in scripts/ is a schema", len([n for n in current if n.startswith("addon:")]) == len(sv.addon_paths()))
check("the lab definition and six configuration files are schemas",
      {"lab", "config:lab_creation.cfg", "config:lab_creation.defaults", "config:automation.cfg",
       "config:kvm_host.cfg", "config:harvester-cluster.json", "config:credentials"} <= set(current))
# The exact version is not pinned: any later change to the add-on raises it again. What must hold is that it is a
# recorded schema at or past the 2.0 that its own migration step belongs to.
check("rancher is a recorded schema, at 2.0 or later",
      tuple(int(p) for p in current["addon:rancher"]["version"].split(".")) >= (2, 0))

# ── check(): what it catches ───────────────────────────────────────────────────────────────────────────────────────
a = {"type": "string", "required": False}
v10 = snap("1.0", f1=a, f2=a)
check("a recorded, unchanged schema has no problem", problems_for(v10, [entry("1.0")], {"1.0": v10}) == [])
changed = snap("1.0", f1=a, f2=dict(a, default="x"))
out = problems_for(changed, [entry("1.0")], {"1.0": v10})
check("a schema changed without a new version is reported", any("record a new version" in p for p in out))
v11 = snap("1.1", f1=a)
out = problems_for(v11, [entry("1.0"), entry("1.1")], {"1.0": v10, "1.1": v11})
check("a removed field in a compatible version is reported",
      any("breaking change in a compatible version: f2 removed" in p for p in out))
v11r = snap("1.1", f1=dict(a, required=True), f2=a)
out = problems_for(v11r, [entry("1.0"), entry("1.1")], {"1.0": v10, "1.1": v11r})
check("a field made required in a compatible version is reported", any("f1 became required" in p for p in out))
v20 = snap("2.0", f1=a)
out = problems_for(v20, [entry("1.0"), entry("2.0", breaking=True)], {"1.0": v10, "2.0": v20})
check("a breaking version without a migration is reported", any("needs a migration step" in p for p in out))
out = problems_for(v20, [entry("1.0"), entry("2.0", breaking=True, migration="m")], {"1.0": v10, "2.0": v20},
                   {"m": lambda d: []})
check("a breaking version with its migration has no problem", out == [])
out = problems_for(v20, [entry("1.0"), entry("2.0", migration="m")], {"1.0": v10, "2.0": v20}, {"m": lambda d: []})
check("a MAJOR raise not marked breaking is reported", any('"breaking" must be true' in p for p in out))
v12 = snap("1.2", f1=a, f2=a)
out = problems_for(v12, [entry("1.0"), entry("1.2")], {"1.0": v10, "1.2": v12})
check("a skipped MINOR is reported", any("raises MINOR by one" in p for p in out))
out = problems_for(snap("1.1", f1=a, f2=a), [entry("1.0")], {"1.0": v10})
check("a declared version that is not recorded is reported", any("last recorded version is 1.0" in p for p in out))
out = problems_for(snap("", f1=a), [entry("1.0")], {"1.0": v10})
check("a schema without a version is reported", any("declares no schema version" in p for p in out))
out = problems_for(v10, [entry("1.0")], {"1.0": v10}, {"unused": lambda d: []})
check("a migration no version names is reported", any("migration unused" in p for p in out))

# ── rancher_2_0 ────────────────────────────────────────────────────────────────────────────────────────────────────
STABLE = migrations.RANCHER_STABLE_URL
record = migrations.load_record()


def lab(section=None, override=None, versions=None):
    entry_ = {"rancher": override} if override is not None else "rancher"
    d = {"kclusters": {"c1": {"clu_type": "rke2", "addons": [entry_]}}}
    if section is not None:
        d["rancher"] = section
    if versions is not None:
        d["schema_versions"] = versions
    return d


d = lab({"rancher_rel": "rancher-stable", "rancher_helm_chart": "rancher-stable/rancher"})
changes = migrations.migrate("lab", d, record)
check("rancher_2_0 pins the stable repo URL where rancher_rel is set",
      d["rancher"]["rancher_repo_url"] == STABLE and len(changes) == 1)
check("rancher_2_0 changes nothing on a second run", migrations.migrate("lab", d, record) == [])
d = lab({"rancher_rel": "stable"})
migrations.migrate("lab", d, record)
check("rancher_2_0 sets the chart from rancher_rel when unset", d["rancher"]["rancher_helm_chart"] == "stable/rancher")
d = lab({"rancher_shorthn": "r"})
check("rancher_2_0 leaves a section without rancher_rel alone", migrations.migrate("lab", d, record) == [])
d = lab({"rancher_rel": "rancher-stable", "rancher_repo_url": "https://example.com/charts",
         "rancher_helm_chart": "rancher-stable/rancher"})
check("rancher_2_0 leaves a set repo URL alone", migrations.migrate("lab", d, record) == [])
d = lab({"rancher_repo_url": "https://example.com/charts"}, override={"rancher_rel": "mine"})
migrations.migrate("lab", d, record)
check("rancher_2_0 fixes an addons[] override and inherits the section's URL",
      d["kclusters"]["c1"]["addons"][0]["rancher"] == {"rancher_rel": "mine", "rancher_helm_chart": "mine/rancher"})
d = lab({"rancher_rel": "rancher-stable"}, versions={"addon:rancher": "2.0"})
check("a definition that records rancher 2.0 needs no migration", migrations.needed_changes("lab", d, record) == [])
d = lab({"rancher_rel": "rancher-stable"})
check("needed_changes leaves the definition unchanged",
      migrations.needed_changes("lab", d, record) and "rancher_repo_url" not in d["rancher"])
migrations.stamp("lab", d, record)
check("stamp records the current versions of the schemas a lab uses",
      d["schema_versions"] == {"lab": record["lab"][-1]["version"],
                               "addon:rancher": record["addon:rancher"][-1]["version"]})

# ── kagent_2_0 ─────────────────────────────────────────────────────────────────────────────────────────────────────
d = {"kagent": {"kagent_rel": "kagent", "kagent_repo_url": "https://kagent-ai.github.io/helm-charts", "kagent_ns": "k"},
     "kclusters": {"c1": {"clu_type": "k3s", "addons": [{"kagent": {"kagent_rel": "mine"}}]}}}
changes = migrations.migrate("lab", d, record)
check("kagent_2_0 removes kagent_rel and kagent_repo_url from the section and an addons[] override",
      d["kagent"] == {"kagent_ns": "k"} and d["kclusters"]["c1"]["addons"][0]["kagent"] == {} and len(changes) == 3)
check("kagent_2_0 changes nothing on a second run", migrations.migrate("lab", d, record) == [])
for d in ({"kubectl_apply": {"kubectl_apply_manifests": ["https://example.com/m.yaml"]}}, {"kubectl_apply": {}}):
    before = json.loads(json.dumps(d))
    check("kubectl_apply_2_0 changes nothing, with or without a manifest list",
          migrations.MIGRATIONS["kubectl_apply_2_0"](d) == [] and d == before)
for name in ("anthropic", "gemini", "kimi", "openai"):
    d = {name: {name + "_rel": "litellm", name + "_repo_url": "https://berriai.github.io/litellm", name + "_api_key": "k"}}
    migrations.migrate("lab", d, record)
    check("{}_2_0 removes {}_rel and {}_repo_url".format(name, name, name), d[name] == {name + "_api_key": "k"})
d = {"trento": {"trento_rel": "trento", "trento_repo_url": "https://trento-project.io/helm", "trento_admin": "admin@lab.local",
                "trento_ns": "t"}}
migrations.migrate("lab", d, record)
check("trento_2_0 removes the repo keys and an e-mail trento_admin", d["trento"] == {"trento_ns": "t"})
d = {"appcollection": {"appcollection_rel": "x", "appcollection_repo_url": "https://charts.suse.com/application-collection",
                       "appcollection_chart": "redis"}}
migrations.migrate("lab", d, record)
check("appcollection_2_0 removes the repo keys", d["appcollection"] == {"appcollection_chart": "redis"})
d = {"keycloak": {"keycloak_rel": "bitnami", "keycloak_repo_url": "https://charts.bitnami.com/bitnami", "keycloak_version": "22.1.0",
                  "keycloak_ns": "k"}}
migrations.migrate("lab", d, record)
check("keycloak_2_0 removes the Bitnami repo keys and chart version", d["keycloak"] == {"keycloak_ns": "k"})
d = {"keycloak": {"keycloak_rel": "mirror", "keycloak_version": "7.3.2"}}
check("keycloak_2_0 keeps a non-Bitnami repo", migrations.migrate("lab", d, record) == [])
d = {"postgresql": {"postgresql_rel": "bitnami", "postgresql_repo_url": "https://charts.bitnami.com/bitnami",
                    "postgresql_version": "15.5.17", "postgresql_pg_version": "16"}}
migrations.migrate("lab", d, record)
check("postgresql_2_0 removes the Bitnami chart keys", d["postgresql"] == {"postgresql_pg_version": "16"})
d = {"linkerd": {"linkerd_rel": "linkerd", "linkerd_repo_url": "https://helm.linkerd.io/stable", "linkerd_version": "1.16.11",
                 "linkerd_ns": "l"}}
migrations.migrate("lab", d, record)
check("linkerd_2_0 removes the stable-channel keys and version", d["linkerd"] == {"linkerd_ns": "l"})
d = {"linkerd": {"linkerd_version": "2026.10.1"}}
check("linkerd_2_0 keeps an edge chart version", migrations.migrate("lab", d, record) == [])
d = {"complianceascode": {"complianceascode_ns": "compliance-operator", "complianceascode_rel": "compliance-operator",
                          "complianceascode_repo_url": "https://openshift.github.io/compliance-operator",
                          "complianceascode_version": "0.1.69", "complianceascode_profile": "cis"}}
migrations.migrate("lab", d, record)
check("complianceascode_2_0 removes the ComplianceAsCode keys", d["complianceascode"] == {})
d = {"complianceascode": {"complianceascode_profile": "rke2-cis-2.0-profile", "complianceascode_version": "110.2.0+up1.5.3"}}
check("complianceascode_2_0 keeps a profile and a Rancher chart version", migrations.migrate("lab", d, record) == [])
d = {"trento": {"trento_admin": "ops"}}
check("trento_2_0 keeps a user-name trento_admin", migrations.migrate("lab", d, record) == [] and d["trento"] == {"trento_admin": "ops"})

lines = ["# Schema version: 0.9", "A=1"]
migrations.stamp("config:lab_creation.cfg", lines, record)
check("stamp rewrites a shell file's version line",
      lines[0] == "# Schema version: " + record["config:lab_creation.cfg"][-1]["version"])
d = {"common": {"ISO_IMAGE": "a.qcow2", "ISO_URL": "https://x/b.qcow2", "ISO_SHA256_URL": "https://x/SUMS"},
     "nodes": {"n1": {"INSTALL_RKE2_TYPE": "agent"},
               "n2": {"KUBERNETES_NODE_TYPE": "server", "INSTALL_RKE2_TYPE": "agent", "SOURCE_IMAGE": "c.qcow2",
                      "ISO_IMAGE": "d.qcow2", "ISO_SHA256": "e" * 64}},
     "disabled_nodes": {"n3": {"ISO_IMAGE": "f.qcow2"}}}
changes = migrations.lab_3_0(d)
check("lab_3_0: ISO_URL becomes SOURCE_IMAGE, replacing the file name ISO_IMAGE gave it",
      d["common"] == {"SOURCE_IMAGE": "https://x/b.qcow2", "SOURCE_SHA256": "https://x/SUMS"}
      and any("replacing 'a.qcow2'" in c for c in changes))
check("lab_3_0: INSTALL_RKE2_TYPE becomes KUBERNETES_NODE_TYPE", d["nodes"]["n1"] == {"KUBERNETES_NODE_TYPE": "agent"})
check("lab_3_0: a successor already set keeps its value and the retired key is dropped",
      d["nodes"]["n2"] == {"KUBERNETES_NODE_TYPE": "server", "SOURCE_IMAGE": "c.qcow2", "SOURCE_SHA256": "e" * 64}
      and "nodes.n2: ISO_IMAGE dropped, SOURCE_IMAGE already set" in changes)
check("lab_3_0: disabled_nodes are migrated too", d["disabled_nodes"]["n3"] == {"SOURCE_IMAGE": "f.qcow2"})
check("lab_3_0: a second run changes nothing", migrations.lab_3_0(d) == [])

d = {"kclusters": {"c1": {"clu_type": "kubeadm", "clu_cni": "calico"}, "c2": {"clu_type": "rke2"}},
     "cluster": {"clu_type": "KubeAdm"}}
changes = migrations.lab_4_0(d)
check("lab_4_0: clu_type kubeadm becomes vanilla", d["kclusters"]["c1"]["clu_type"] == "vanilla")
check("lab_4_0: the rest of the kcluster is left alone", d["kclusters"]["c1"]["clu_cni"] == "calico")
check("lab_4_0: another cluster type is untouched", d["kclusters"]["c2"]["clu_type"] == "rke2")
check("lab_4_0: a legacy single-cluster section is migrated too, whatever its case",
      d["cluster"]["clu_type"] == "vanilla")
check("lab_4_0: each rewrite is reported with the section it was in",
      sorted(changes) == ['cluster: clu_type "kubeadm" renamed to "vanilla"',
                          'kclusters.c1: clu_type "kubeadm" renamed to "vanilla"'])
check("lab_4_0: a second run changes nothing", migrations.lab_4_0(d) == [])
check("lab_4_0: a lab that never used the old value is left alone",
      migrations.lab_4_0({"kclusters": {"c": {"clu_type": "vanilla"}}}) == [])

d = {"common": {"open_ports": ["22", "443"], "aws_open_ports": ["443", "8080"]},
     "nodes": {"both": {"open_ports": ["53/udp"], "aws_open_ports": ["53/udp", "80"]},
               "aws_only": {"aws_open_ports": ["9090"]},
               "generic_only": {"open_ports": ["25"]},
               "neither": {"myip": "10.0.0.4"}},
     "disabled_nodes": {"off": {"aws_open_ports": "69/udp 70"}}}
changes = migrations.lab_5_0(d)
check("lab_5_0: common's two lists become one, without repeating a port",
      d["common"] == {"open_ports": ["22", "443", "8080"]})
check("lab_5_0: a node's two lists become one", d["nodes"]["both"] == {"open_ports": ["53/udp", "80"]})
check("lab_5_0: a node naming only aws_open_ports keeps the open_ports it took from common",
      d["nodes"]["aws_only"] == {"open_ports": ["22", "443", "9090"]})
check("lab_5_0: a node naming only open_ports keeps the aws_open_ports it took from common",
      d["nodes"]["generic_only"] == {"open_ports": ["25", "443", "8080"]})
check("lab_5_0: a node naming neither is left to inherit common's list", d["nodes"]["neither"] == {"myip": "10.0.0.4"})
check("lab_5_0: disabled_nodes are migrated too, a string of ports included",
      d["disabled_nodes"]["off"] == {"open_ports": ["22", "443", "69/udp", "70"]})
check("lab_5_0: every rewritten section is reported", len(changes) == 5
      and 'common: aws_open_ports merged into open_ports ["22", "443", "8080"]' in changes)
check("lab_5_0: no aws_open_ports is left anywhere", "aws_open_ports" not in json.dumps(d))
check("lab_5_0: a second run changes nothing", migrations.lab_5_0(d) == [])
check("lab_5_0: a lab that only uses open_ports is left alone",
      migrations.lab_5_0({"common": {"open_ports": ["443"]}, "nodes": {"n": {"open_ports": ["80"]}}}) == [])
d = {"common": {"aws_nested_virtualization": "true"},
     "nodes": {"a": {"aws_nested_virtualization": "false"},
               "b": {"aws_nested_virtualization": "true", "nested_virtualization": "false"}, "c": {}},
     "disabled_nodes": {"off": {"aws_nested_virtualization": "true"}}}
changes = migrations.lab_6_0(d)
check("lab_6_0: the value moves to nested_virtualization in common, nodes and disabled_nodes",
      d["common"] == {"nested_virtualization": "true"} and d["nodes"]["a"] == {"nested_virtualization": "false"}
      and d["disabled_nodes"]["off"] == {"nested_virtualization": "true"} and d["nodes"]["c"] == {})
check("lab_6_0: a nested_virtualization already set wins, and the old name is dropped",
      d["nodes"]["b"] == {"nested_virtualization": "false"}
      and "nodes.b: aws_nested_virtualization dropped, nested_virtualization already set" in changes)
check("lab_6_0: every section is reported", len(changes) == 4)
check("lab_6_0: a second run changes nothing", migrations.lab_6_0(d) == [])

d = {"nodes": {"a": {"kvm_host": "hv2"}, "b": {"kvm_host": "hv1", "location": "central-europe"}, "c": {}},
     "disabled_nodes": {"off": {"kvm_host": "hv3"}}}
changes = migrations.lab_7_0(d)
check("lab_7_0: a node's kvm_host becomes its location, in nodes and disabled_nodes",
      d["nodes"]["a"] == {"location": "hv2"} and d["disabled_nodes"]["off"] == {"location": "hv3"}
      and d["nodes"]["c"] == {})
check("lab_7_0: a location already set wins", d["nodes"]["b"] == {"location": "central-europe"})
check("lab_7_0: every node is reported, and a second run changes nothing",
      len(changes) == 3 and migrations.lab_7_0(d) == [])

import backends  # noqa: E402

nested_lab = {"common": {"backend": "gcp"},
       "kclusters": {"hv": {"clu_type": "harvester"}},
       "nodes": {"plain": {}, "asks": {"nested_virtualization": "true"}, "harv": {"kcluster": "hv"},
                 "on_kvm": {"backend": "libvirt", "nested_virtualization": "true"},
                 "on_aws": {"backend": "aws", "kcluster": "hv"}}}
problems = backends.nested_virtualization_problems(nested_lab, {}, list(nested_lab["nodes"]))
check("nested virtualization: a backend that cannot offer it refuses the node that asks and the Harvester node",
      problems == ["node 'asks' asks for nested_virtualization, which backend 'gcp' cannot give a VM",
                   "node 'harv' is a Harvester node and needs nested virtualization, which backend 'gcp' cannot "
                   "give a VM"])
check("nested virtualization: common's value applies to every node, and a node can turn it off",
      len(backends.nested_virtualization_problems(
          {"common": {"backend": "gcp", "nested_virtualization": "true"},
           "nodes": {"a": {}, "b": {"nested_virtualization": "false"}}}, {}, ["a", "b"])) == 1)
check("nested virtualization: exactly libvirt and aws offer it",
      sorted(n for n, c in backends.BACKENDS.items() if c.NESTED_VIRTUALIZATION) == ["aws", "libvirt"])

check("lab_5_0: the schema no longer declares aws_open_ports",
      "aws_open_ports" not in json.dumps(lab_schema_base.base_lab_schema()))


class _Definition(dict):
    def __init__(self, data, source_path):
        super().__init__(data)
        self.source_path, self.fmt = source_path, "json"


work = Path(tempfile.mkdtemp())
src = work / "old.json"
old = _Definition({"common": {"ISO_IMAGE": "img.qcow2"}, "nodes": {"n1": {}}}, str(src))
warned = []
with mock.patch.object(migrations, "warn", side_effect=warned.append):
    path = migrations.ensure_current(old, str(src))
check("ensure_current: a definition that needs a migration continues from its migrated sibling file",
      path == str(src) + ".system_modified.json" and Path(path).is_file())
saved = json.loads(Path(path).read_text())
check("ensure_current: the sibling holds the migrated definition and the current versions",
      saved["common"] == {"SOURCE_IMAGE": "img.qcow2"}
      and saved["schema_versions"]["lab"] == record["lab"][-1]["version"])
check("ensure_current: one warning per change, then one naming the file to replace",
      any("ISO_IMAGE renamed to SOURCE_IMAGE" in w for w in warned) and str(src) in warned[-1] and path in warned[-1])
check("ensure_current: the original file is never written", not src.exists())
current = _Definition(saved, path)
with mock.patch.object(migrations, "warn", side_effect=warned.append):
    count = len(warned)
    check("ensure_current: a current definition keeps its path and warns nothing",
          migrations.ensure_current(current, path) == path and len(warned) == count)

# ── migrate_config.py ──────────────────────────────────────────────────────────────────────────────────────────────
work = Path(tempfile.mkdtemp())
tool = [sys.executable, str(_REPO / "scripts" / "migrate_config.py")]
path = work / "lab.json"
path.write_text(json.dumps(lab({"rancher_rel": "rancher-stable", "rancher_helm_chart": "rancher-stable/rancher"})))
r = subprocess.run(tool + ["--check", str(path)], stdout=subprocess.PIPE, universal_newlines=True)
check("migrate_config.py --check exits 1 and names the change", r.returncode == 1 and "rancher_repo_url" in r.stdout)
r = subprocess.run(tool + [str(path)], stdout=subprocess.PIPE, universal_newlines=True)
out = work / "lab.json.system_modified.json"
check("migrate_config.py writes the migrated copy next to the file", r.returncode == 0 and out.is_file())
migrated = json.loads(out.read_text())
check("the migrated copy has the change and records the versions",
      migrated["rancher"]["rancher_repo_url"] == STABLE
      and migrated["schema_versions"]["addon:rancher"] == record["addon:rancher"][-1]["version"])
check("migrate_config.py never changes the original", "rancher_repo_url" not in json.loads(path.read_text())["rancher"])
r = subprocess.run(tool + ["--check", str(out)], stdout=subprocess.PIPE, universal_newlines=True)
check("the migrated copy is up to date", r.returncode == 0 and "up to date" in r.stdout)
cfg = work / "lab_creation.cfg"
shutil.copy(str(_REPO / "templates" / "lab_creation.cfg.example"), str(cfg))
r = subprocess.run(tool + [str(cfg)], stdout=subprocess.PIPE, universal_newlines=True)
check("migrate_config.py reads lab_creation.cfg", r.returncode == 0 and "up to date" in r.stdout)
r = subprocess.run(tool + ["--kind", "nope", str(cfg)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                   universal_newlines=True)
check("migrate_config.py rejects an unknown --kind", r.returncode == 2)

# ── migrate_config.py: the one-time legacy lab.cfg split ──────────────────────────────────────
legacy = work / "lab.cfg"
legacy.write_text(
    "# Schema version: 1.0\n"
    "_myip=192.168.8.71\n_mydomain=mydemo.lab\n_automation_node=\"vm\"\n"
    "_bridge_nic=\"\"\n_network_mode=\"bridge\"\n_QCOW_IMAGE=/x/leap.qcow2\n"
    "SUSE_regcode=\"MY-REGCODE\"\nSUSE_email=\"me@example.com\"\nSUSE_url=\"\"\n"
)
r = subprocess.run(tool + ["--check", str(legacy)], stdout=subprocess.PIPE, universal_newlines=True)
check("migrate_config.py --check detects a legacy lab.cfg from its filename alone, no --kind needed",
      r.returncode == 1 and "split" in r.stdout)
r = subprocess.run(tool + [str(legacy)], stdout=subprocess.PIPE, universal_newlines=True)
automation_out = Path(str(legacy) + ".automation.cfg.system_modified")
kvm_out = Path(str(legacy) + ".kvm_host.cfg.system_modified")
check("migrate_config.py splits a legacy lab.cfg into both new files", r.returncode == 0
      and automation_out.is_file() and kvm_out.is_file())
automation_text, kvm_text = automation_out.read_text(), kvm_out.read_text()
check("automation-identity fields land in automation.cfg",
      "_myip=192.168.8.71" in automation_text and "_mydomain=mydemo.lab" in automation_text
      and "_automation_node=\"vm\"" in automation_text)
check("KVM-host fields land in kvm_host.cfg, not automation.cfg",
      "_bridge_nic=\"\"" in kvm_text and "_network_mode=\"bridge\"" in kvm_text
      and "_QCOW_IMAGE=/x/leap.qcow2" in kvm_text
      and "_bridge_nic" not in automation_text and "_QCOW_IMAGE" not in automation_text)
check("SUSE_regcode/email/url never land in either split file",
      "SUSE_regcode" not in automation_text and "SUSE_regcode" not in kvm_text
      and "SUSE_email" not in automation_text and "SUSE_email" not in kvm_text)
check("the original legacy lab.cfg is never touched", "SUSE_regcode" in legacy.read_text())
scc_path = Path("/etc/lab_creation/credentials/scc.yaml")
check("the SCC regcode/email are written to the encrypted-credential-store location instead",
      scc_path.is_file() and "scc_regcode" in scc_path.read_text() and "MY-REGCODE" in scc_path.read_text())


# ── schema_versions.py diff / record / list ────────────────────────────────────────────────────────────────────────
import contextlib  # noqa: E402
import importlib.util  # noqa: E402
import io  # noqa: E402

spec = importlib.util.spec_from_file_location("schema_versions_cli", str(_REPO / "scripts" / "schema_versions.py"))
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def run_cli(*argv, snaps=None):
    """schema_versions.py `argv` with the current schemas `snaps`: (exit code, output)."""
    out = io.StringIO()
    with mock.patch.object(cli.sv, "current_snapshots", return_value=snaps), contextlib.redirect_stdout(out):
        rc = cli.main(list(argv))
    return rc, out.getvalue()


tmp = Path(tempfile.mkdtemp())
record_file = tmp / "compatibility.json"
load_record, save_record = sv.load_compatibility, sv.save_record
save_record({}, record_file)
with mock.patch.object(sv, "SNAPSHOTS", tmp / "snapshots"), \
        mock.patch.object(sv, "load_compatibility", side_effect=lambda: load_record(record_file)), \
        mock.patch.object(sv, "save_record", side_effect=lambda r: save_record(r, record_file)):
    rc, out = run_cli("record", "addon:x", "First.", snaps={"addon:x": snap("1.0", f1=a)})
    check("record: stores the first version and its snapshot",
          rc == 0 and load_record(record_file)["addon:x"] == [
              {"version": "1.0", "breaking": False, "changes": "First."}]
          and sv.read_snapshot("addon:x", "1.0")["fields"] == {"f1": a})
    check("record: refuses a version that is already recorded",
          run_cli("record", "addon:x", "again", snaps={"addon:x": snap("1.0", f1=a)})[0] == 1)
    rc, out = run_cli("diff", "addon:x", snaps={"addon:x": snap("1.0", f1=dict(a, required=True), f9=a)})
    lines = out.splitlines()
    check("diff: lists breaking changes first, then compatible ones:\n" + out,
          rc == 0 and len(lines) == 2 and lines[0].startswith("breaking:") and "f1" in lines[0]
          and lines[1].startswith("compatible:") and "f9" in lines[1])
    with mock.patch.dict(migrations.MIGRATIONS, {"m1": lambda d: d}):
        rc, out = run_cli("record", "addon:x", "f1 required.", "--migration", "m1",
                          snaps={"addon:x": snap("2.0", f1=dict(a, required=True))})
    check("record: a MAJOR raise is recorded as breaking with its migration:\n" + out,
          rc == 0 and load_record(record_file)["addon:x"][-1] == {
              "version": "2.0", "breaking": True, "changes": "f1 required.", "migration": "m1"})
    rc, out = run_cli("list", snaps={"addon:x": snap("2.0"), "lab": snap("1.0")})
    check("list: every schema with its declared version",
          rc == 0 and [line.split() for line in out.splitlines()] == [["addon:x", "2.0"], ["lab", "1.0"]])
    try:
        run_cli("diff", "addon:nope", snaps={"addon:x": snap("2.0")})
        exited = None
    except SystemExit as e:
        exited = e.code
    check("diff: an unknown schema exits 2", exited == 2)
check("main: an unknown command or no command exits 2, --help exits 0",
      run_cli("bogus")[0] == 2 and run_cli()[0] == 2 and run_cli("--help")[0] == 0
      and run_cli("record", "addon:x", "t", "--other", "m")[0] == 2)

# ── ensure_current_shell_config()/ensure_current_json_config(): config files other than lab ──
# ── definitions now auto-migrate on load too, the same "detect, migrate, warn, continue" pattern ─
# ── as ensure_current() — see CLAUDE.md's "Migrations run themselves" rule.                    ──
_mig_tmp = Path(tempfile.mkdtemp())


def _test_shell_2_0(lines):
    changes = []
    for i, line in enumerate(lines):
        if line.startswith("KEY="):
            lines[i] = "NEWKEY=" + line.split("=", 1)[1]
            changes.append("KEY renamed to NEWKEY")
    return changes


shell_path = _mig_tmp / "shell.cfg"
shell_path.write_text("KEY=oldvalue\n")
shell_record = {"config:_test_shell": [
    {"version": "1.0", "breaking": False, "changes": "First."},
    {"version": "2.0", "breaking": True, "changes": "KEY renamed to NEWKEY.", "migration": "_test_shell_2_0"},
]}
mig_warned = []
with mock.patch.object(migrations, "load_record", return_value=shell_record), \
     mock.patch.dict(migrations.MIGRATIONS, {"_test_shell_2_0": _test_shell_2_0}), \
     mock.patch.object(migrations, "warn", side_effect=mig_warned.append):
    shell_lines = migrations.ensure_current_shell_config(shell_path, "config:_test_shell")
check("ensure_current_shell_config: migrates the lines in memory",
      shell_lines == ["# Schema version: 2.0", "NEWKEY=oldvalue"])
check("ensure_current_shell_config: the original file is never touched", shell_path.read_text() == "KEY=oldvalue\n")
shell_sibling = Path(str(shell_path) + ".system_modified")
check("ensure_current_shell_config: writes a sibling for review",
      shell_sibling.is_file() and "NEWKEY=oldvalue" in shell_sibling.read_text())
check("ensure_current_shell_config: warns once per change, then one naming the file to replace",
      any("KEY renamed to NEWKEY" in w for w in mig_warned) and str(shell_path) in mig_warned[-1])

shell_path2 = _mig_tmp / "shell2.cfg"
shell_path2.write_text("KEY=value\n")
with mock.patch.object(migrations, "load_record",
                       return_value={"config:_test_shell2": [{"version": "1.0", "breaking": False,
                                                              "changes": "First."}]}), \
     mock.patch.object(migrations, "warn", side_effect=mig_warned.append):
    before = len(mig_warned)
    shell_lines2 = migrations.ensure_current_shell_config(shell_path2, "config:_test_shell2")
check("ensure_current_shell_config: an already-current file warns nothing and writes no sibling",
      shell_lines2 == ["KEY=value"] and len(mig_warned) == before
      and not Path(str(shell_path2) + ".system_modified").exists())


def _test_json_2_0(data):
    if "old_field" in data:
        data["new_field"] = data.pop("old_field")
        return ["old_field renamed to new_field"]
    return []


json_path = _mig_tmp / "cluster.json"
json_path.write_text(json.dumps({"old_field": "x"}))
json_record = {"config:_test_json": [
    {"version": "1.0", "breaking": False, "changes": "First."},
    {"version": "2.0", "breaking": True, "changes": "old_field renamed to new_field.", "migration": "_test_json_2_0"},
]}
with mock.patch.object(migrations, "load_record", return_value=json_record), \
     mock.patch.dict(migrations.MIGRATIONS, {"_test_json_2_0": _test_json_2_0}), \
     mock.patch.object(migrations, "warn", side_effect=mig_warned.append):
    json_data = migrations.ensure_current_json_config(json_path, "config:_test_json")
check("ensure_current_json_config: migrates the dict in memory",
      json_data == {"new_field": "x", "schema_version": "2.0"})
check("ensure_current_json_config: the original file is never touched",
      json.loads(json_path.read_text()) == {"old_field": "x"})
json_sibling = Path(str(json_path) + ".system_modified.json")
check("ensure_current_json_config: writes a sibling for review",
      json_sibling.is_file() and json.loads(json_sibling.read_text()) == json_data)

# ── primary.py's load_config()/load_defaults() apply ensure_current_shell_config() for free ──
cfg_path = _mig_tmp / "lab_creation.cfg"
cfg_path.write_text("SOME_KEY=some_value\n")
with mock.patch.object(migrations, "load_record", return_value={}):
    loaded_cfg = primary.load_config([str(cfg_path)])
check("primary.load_config() auto-migrates through ensure_current_shell_config() "
      "(here: already current, values unaffected)", loaded_cfg == {"SOME_KEY": "some_value"})

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all schema version checks passed")
