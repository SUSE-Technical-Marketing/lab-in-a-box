#!/usr/bin/env python3.11
# install_chromadb — see 165_chromadb.sh.
import os
import sys
from pathlib import Path
from unittest import mock

import yaml

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import addon_common as ac  # noqa: E402
import apps  # noqa: E402
from lab_creation import process_template  # noqa: E402

cd = apps.load_addon_module("install_chromadb", str(_REPO / "scripts"))
_TEMPLATES = str(_REPO / "templates" / "addons")
failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# ── kubernetes mode: the manifests ───────────────────────────────────────────

def manifests(cfg, ingress_class="nginx"):
    rendered = process_template(_TEMPLATES + "/chromadb/chromadb.yml.tmpl",
                                cd.template_variables(cfg, cd.fqdn(cfg, "c1", "mydemo.lab"), ingress_class))
    return {doc["kind"]: doc for doc in yaml.safe_load_all(rendered) if doc}


objects = manifests({})
check("the manifests are a claim, a Deployment, a Service and an Ingress, all in the chromadb namespace",
      sorted(objects) == ["Deployment", "Ingress", "PersistentVolumeClaim", "Service"]
      and {o["metadata"]["namespace"] for o in objects.values()} == {"chromadb"})
container = objects["Deployment"]["spec"]["template"]["spec"]["containers"][0]
check("the pinned image Odysseus's own compose file runs", container["image"] == "docker.io/chromadb/chroma:1.5.9")
check("the collections are on the claim, where the image's configuration keeps them",
      container["volumeMounts"][0]["mountPath"] == "/data"
      and objects["Deployment"]["spec"]["template"]["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"]
      == objects["PersistentVolumeClaim"]["metadata"]["name"])
check("one pod at a time owns the volume", objects["Deployment"]["spec"]["strategy"]["type"] == "Recreate"
      and objects["Deployment"]["spec"]["replicas"] == 1)
check("ready when Chroma's heartbeat answers", container["readinessProbe"]["httpGet"]["path"] == "/api/v2/heartbeat")
check("telemetry is off", {"name": "ANONYMIZED_TELEMETRY", "value": "FALSE"} in container["env"])
check("the default claim size", objects["PersistentVolumeClaim"]["spec"]["resources"]["requests"]["storage"] == "10Gi")
check("the ingress answers for the kcluster's own hostname, with its ingress class",
      objects["Ingress"]["spec"]["rules"][0]["host"] == "chromadb.c1.mydemo.lab"
      and objects["Ingress"]["spec"]["ingressClassName"] == "nginx")
check("no class leaves ingressClassName out", "ingressClassName" not in manifests({}, "")["Ingress"]["spec"])
custom = manifests({"chromadb_ns": "vectors", "chromadb_port": 9000, "chromadb_image_tag": "1.6.0",
                    "chromadb_storage_size": "50Gi", "chromadb_shorthn": "chroma"})
check("the namespace, port, tag, size and hostname the lab names are used",
      custom["Service"]["metadata"]["namespace"] == "vectors" and custom["Service"]["spec"]["ports"][0]["port"] == 9000
      and custom["Deployment"]["spec"]["template"]["spec"]["containers"][0]["image"].endswith(":1.6.0")
      and custom["PersistentVolumeClaim"]["spec"]["resources"]["requests"]["storage"] == "50Gi"
      and custom["Ingress"]["spec"]["rules"][0]["host"] == "chroma.c1.mydemo.lab")

cmds, stdin = [], {}


def _ssh(host, cmd, input_text=None, **kw):
    cmds.append(cmd)
    if input_text is not None:
        stdin[cmd] = input_text


with mock.patch.object(cd, "ssh_run", side_effect=_ssh), mock.patch("builtins.print"):
    host = cd.setup_chromadb("n1.mydemo.lab", "c1", "mydemo.lab", {}, _TEMPLATES, ingress_class="nginx")
check("the namespace is created before the manifests are applied from stdin",
      cmds[0].startswith("kubectl create namespace chromadb ") and cmds[1] == "kubectl apply -f -"
      and "kind: Deployment" in stdin["kubectl apply -f -"])
check("the ingress hostname is returned, for the DNS record", host == "chromadb.c1.mydemo.lab")

# ── podman mode ──────────────────────────────────────────────────────────────


def run_podman(cfg):
    calls, deploys, waited = [], [], []
    with mock.patch.object(cd, "ssh_run", side_effect=lambda host, cmd, **kw: calls.append(cmd)), \
            mock.patch.object(cd.ps, "deploy", side_effect=lambda *a, **kw: deploys.append((a, kw))), \
            mock.patch.object(cd.ps, "wait_for_http", side_effect=lambda h, u, **kw: waited.append(u) or True), \
            mock.patch("builtins.print"):
        url = cd.setup_chromadb_podman("ws1.mydemo.lab", cfg)
    return calls, deploys, waited, url


calls, deploys, waited, url = run_podman({})
args, kw = deploys[0]
check("podman: the pinned image, its port published, the collections in a host directory, telemetry off",
      args[1:3] == ("chromadb", "docker.io/chromadb/chroma:1.5.9") and kw["ports"] == ["8000:8000"]
      and kw["volumes"] == ["/var/lib/chromadb:/data:Z"] and kw["env"] == {"ANONYMIZED_TELEMETRY": "FALSE"}
      and "mkdir -p /var/lib/chromadb" in calls)
check("podman: it is waited for on its heartbeat, then reached at the node's own name",
      waited == ["http://127.0.0.1:8000/api/v2/heartbeat"] and url == "http://ws1.mydemo.lab:8000")
_c, deploys, _w, url = run_podman({"chromadb_port": "8100", "chromadb_image_tag": "1.6.0",
                                   "chromadb_data_dir": "/srv/chroma"})
check("podman: the port, the tag and the directory the lab names are used",
      deploys[0][0][2] == "docker.io/chromadb/chroma:1.6.0" and deploys[0][1]["ports"] == ["8100:8000"]
      and deploys[0][1]["volumes"] == ["/srv/chroma:/data:Z"] and url.endswith(":8100"))

# ── dispatch ─────────────────────────────────────────────────────────────────


def run_main(definition, env):
    podman, kube, dns = [], [], []
    with mock.patch.object(cd.primary, "load_definition", return_value=definition), \
            mock.patch.object(cd.primary, "load_defaults", return_value={"_templ_addons_loc": _TEMPLATES}), \
            mock.patch.object(sys, "argv", ["install_chromadb", "lab.json"]), \
            mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(cd, "setup_chromadb_podman", side_effect=lambda h, c: podman.append((h, c))), \
            mock.patch.object(cd, "setup_chromadb", side_effect=lambda h, *a, **kw: kube.append((h, kw)) or "x.c1"), \
            mock.patch.object(cd.ac, "register_service_dns", side_effect=lambda d, c, f: dns.append(f)), \
            mock.patch.object(cd.k8s, "first_server_node", return_value=("n1.mydemo.lab", "ssh")), \
            mock.patch.object(cd.k8s, "get_vm_kcluster", return_value="c1"), \
            mock.patch.object(cd.k8s, "load_kclu_vars", return_value={"mydomain": "mydemo.lab"}), \
            mock.patch.object(cd.k8s, "cluster_choice", return_value="traefik"), mock.patch.object(cd.k8s, "log"):
        cd.main()
    return podman, kube, dns


podman, kube, dns = run_main({"nodes": {"ws1.mydemo.lab": {"addons": [{"chromadb": {"chromadb_port": "8100"}}]}},
                              "kclusters": {}, "chromadb": {}}, {})
check("main: listed on a node, it runs there with that node's own override",
      podman == [("ws1.mydemo.lab", {"chromadb_port": "8100"})] and kube == [])
podman, kube, dns = run_main({"nodes": {"n1.mydemo.lab": {"kcluster": "c1"}},
                              "kclusters": {"c1": {"addons": ["chromadb"]}}}, {"clu_name": "c1"})
check("main: listed on a kcluster, deployed there behind the kcluster's ingress, and its hostname registered",
      podman == [] and kube == [("n1.mydemo.lab", {"ingress_class": "traefik"})] and dns == ["x.c1"])

# ── --check ──────────────────────────────────────────────────────────────────


class _Check:
    def __init__(self, definition, vm_name):
        self.definition, self.vm_name, self.results = definition, vm_name, []

    def expect(self, what, want, got):
        self.results.append((what, want == got))

    def fail(self, what):
        self.results.append((what, False))


c = _Check({"nodes": {"ws1.mydemo.lab": {"addons": ["chromadb"]}}, "kclusters": {}, "chromadb": {}}, "ws1.mydemo.lab")
with mock.patch.object(cd.ps, "is_running", return_value=True), \
        mock.patch.object(cd.ps, "container_image", return_value="docker.io/chromadb/chroma:1.5.9"):
    cd._check(c)
check("check: a running container of the lab's image passes", c.results and all(ok for _w, ok in c.results))
c = _Check({"nodes": {"n1.mydemo.lab": {"kcluster": "c1"}}, "kclusters": {"c1": {"addons": ["chromadb"]}}},
           "n1.mydemo.lab")
with mock.patch.object(cd, "ssh_output", side_effect=["0", "docker.io/chromadb/chroma:1.5.9"]):
    cd._check(c)
check("check: a Deployment with no ready pod fails", [ok for _w, ok in c.results] == [False, True])

# ── validation ───────────────────────────────────────────────────────────────


def errors(cfg):
    v = ac.Validator({"chromadb": cfg})
    cd._validate(v)
    return v.errors


check("validate: an empty section is valid", errors({}) == [])
check("validate: an unknown deployment, a bad port and a bad size are each rejected",
      len(errors({"chromadb_deployment": "docker", "chromadb_port": "x", "chromadb_storage_size": "10GB"})) == 3)
check("validate: every message is an [ERROR] line", all(e.startswith("[ERROR]")
                                                        for e in errors({"chromadb_storage_size": "big"})))
check("PLUGIN: offered on nodes as a podman container, and on a kcluster with storage and an ingress",
      {"vm", "baremetal", "container"} <= set(cd.PLUGIN["targets"]) and "standalone-container" in cd.PLUGIN["layers"]
      and {"storageclass", "ingress"} <= set(cd.PLUGIN["requires_cluster"]))

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all chromadb checks passed")
