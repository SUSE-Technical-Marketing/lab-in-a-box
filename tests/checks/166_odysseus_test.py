#!/usr/bin/env python3.11
# install_odysseus — see 166_odysseus.sh.
import os
import sys
from pathlib import Path
from unittest import mock

import yaml

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import addon_common as ac  # noqa: E402
import apps  # noqa: E402
import placement  # noqa: E402
from lab_creation import process_template  # noqa: E402

od = apps.load_addon_module("install_odysseus", str(_REPO / "scripts"))
_TEMPLATES = str(_REPO / "templates" / "addons")
failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# ── placement.endpoint(): where another add-on reaches one ───────────────────

_on_c1 = {"kclusters": {"c1": {"mydomain": "mydemo.lab", "addons": ["searxng", "chromadb", "ollama"]}},
          "nodes": {"n1.mydemo.lab": {"kcluster": "c1"}}}
check("endpoint: on a kcluster, its in-cluster Service and port",
      placement.endpoint(_on_c1, "searxng", 8080) == ("searxng.searxng.svc.cluster.local", 8080))
check("endpoint: the namespace and port the lab names",
      placement.endpoint(dict(_on_c1, chromadb={"chromadb_ns": "vec", "chromadb_port": "9000"}), "chromadb", 8000)
      == ("chromadb.vec.svc.cluster.local", 9000))
check("endpoint: from outside that kcluster, its ingress hostname on port 80",
      placement.endpoint(_on_c1, "chromadb", 8000, outside_cluster=True) == ("chromadb.c1.mydemo.lab", 80))
_on_node = {"kclusters": {}, "nodes": {"ws1.mydemo.lab": {"addons": [{"chromadb": {"chromadb_port": "8100"}}]}}}
check("endpoint: with podman, the node and the port that node runs it on",
      placement.endpoint(_on_node, "chromadb", 8000) == ("ws1.mydemo.lab", 8100))
check("endpoint: not in the lab, nothing", placement.endpoint(_on_node, "searxng", 8080) == ("", 0))

# ── wiring ───────────────────────────────────────────────────────────────────

env = od.wiring(_on_c1, clu_name="c1")
check("wiring: on the same kcluster, every add-on through its in-cluster Service",
      env == {"SEARXNG_INSTANCE": "http://searxng.searxng.svc.cluster.local:8080",
              "CHROMADB_HOST": "chromadb.chromadb.svc.cluster.local", "CHROMADB_PORT": "8000",
              "OLLAMA_BASE_URL": "http://ollama.ollama.svc.cluster.local:11434"})
env = od.wiring(_on_c1, node="ws1.mydemo.lab")
check("wiring: an Odysseus outside the kcluster goes through the ingresses, Ollama's with its port named",
      env == {"SEARXNG_INSTANCE": "http://searxng.c1.mydemo.lab:80", "CHROMADB_HOST": "chromadb.c1.mydemo.lab",
              "CHROMADB_PORT": "80", "OLLAMA_BASE_URL": "http://ollama.c1.mydemo.lab:80"})
_all_on_node = {"kclusters": {}, "nodes": {"ws1.mydemo.lab": {"addons": ["ollama", "searxng", "chromadb", "odysseus"]}}}
env = od.wiring(_all_on_node, node="ws1.mydemo.lab")
check("wiring: all with podman on one node, each at that node's own port",
      env == {"SEARXNG_INSTANCE": "http://ws1.mydemo.lab:8080", "CHROMADB_HOST": "ws1.mydemo.lab",
              "CHROMADB_PORT": "8000", "OLLAMA_BASE_URL": "http://ws1.mydemo.lab:11434"})
check("wiring: an add-on the lab does not install is left out",
      od.wiring({"kclusters": {}, "nodes": {"ws1.mydemo.lab": {"addons": ["odysseus"]}}}, node="ws1.mydemo.lab") == {})

# ── kubernetes mode: the manifests ───────────────────────────────────────────


def manifests(cfg, env=None, ingress_class="nginx"):
    rendered = process_template(_TEMPLATES + "/odysseus/odysseus.yml.tmpl", od.template_variables(
        cfg, od.fqdn(cfg, "c1", "mydemo.lab"), ingress_class, env or {}))
    return {doc["kind"]: doc for doc in yaml.safe_load_all(rendered) if doc}


objects = manifests({})
check("the manifests are a claim, a Deployment, a Service and an Ingress, all in the odysseus namespace",
      sorted(objects) == ["Deployment", "Ingress", "PersistentVolumeClaim", "Service"]
      and {o["metadata"]["namespace"] for o in objects.values()} == {"odysseus"})
pod = objects["Deployment"]["spec"]["template"]["spec"]
container = pod["containers"][0]
check("the upstream image, on its own port, ready when /api/health answers",
      container["image"] == "ghcr.io/odysseus-dev/odysseus:latest" and container["ports"][0]["containerPort"] == 7000
      and container["readinessProbe"]["httpGet"]["path"] == "/api/health")
check("its environment comes from the wiring ConfigMap and the administrator's Secret, nothing in the pod spec",
      container["envFrom"] == [{"configMapRef": {"name": "odysseus-env"}}, {"secretRef": {"name": "odysseus-admin"}}]
      and "env" not in container)
check("every directory it writes is on the one claim",
      {(m["mountPath"], m["subPath"]) for m in container["volumeMounts"]} == {(p, s) for s, p in od.MOUNTS}
      and pod["volumes"][0]["persistentVolumeClaim"]["claimName"] == "odysseus-data")
check("one pod at a time owns the volume", objects["Deployment"]["spec"]["strategy"]["type"] == "Recreate")
check("a changed wiring rolls the pod",
      manifests({}, {"A": "1"})["Deployment"]["spec"]["template"]["metadata"]["annotations"]
      != manifests({}, {"A": "2"})["Deployment"]["spec"]["template"]["metadata"]["annotations"])
check("the ingress answers for the kcluster's own hostname, with its class",
      objects["Ingress"]["spec"]["rules"][0]["host"] == "odysseus.c1.mydemo.lab"
      and objects["Ingress"]["spec"]["ingressClassName"] == "nginx")
check("no class leaves ingressClassName out", "ingressClassName" not in manifests({}, ingress_class="")["Ingress"]["spec"])
custom = manifests({"odysseus_ns": "ai", "odysseus_port": 8000, "odysseus_image_tag": "1.0.3-abc",
                    "odysseus_storage_size": "50Gi"})
check("the namespace, port, tag and size the lab names are used",
      custom["Service"]["metadata"]["namespace"] == "ai" and custom["Service"]["spec"]["ports"][0]["port"] == 8000
      and custom["Deployment"]["spec"]["template"]["spec"]["containers"][0]["image"].endswith(":1.0.3-abc")
      and custom["PersistentVolumeClaim"]["spec"]["resources"]["requests"]["storage"] == "50Gi")

# ── kubernetes mode: installing ──────────────────────────────────────────────


def run_k8s(cfg, secret_value="from-secret"):
    cmds, stdin, reported = [], {}, []

    def _ssh(host, cmd, input_text=None, **kw):
        cmds.append(cmd)
        if input_text is not None:
            stdin[cmd] = input_text

    with mock.patch.object(od, "ssh_run", side_effect=_ssh), \
            mock.patch.object(od, "ssh_output", return_value=secret_value), \
            mock.patch.object(od.lab_secrets, "report", side_effect=lambda l, v: reported.append((l, v))), \
            mock.patch("builtins.print"):
        host = od.setup_odysseus("n1.mydemo.lab", "c1", "mydemo.lab", _on_c1, cfg, _TEMPLATES, ingress_class="nginx")
    return cmds, stdin, reported, host


cmds, stdin, reported, host = run_k8s({})
secret = next(c for c in cmds if "create secret generic odysseus-admin" in c)
check("the administrator's Secret is created once, its password in an environment variable",
      secret.startswith("ODY_PASSWORD=") and "kubectl get secret odysseus-admin" in secret
      and '--from-literal=ODYSSEUS_ADMIN_PASSWORD="$ODY_PASSWORD"' in secret)
config = next(c for c in cmds if "create configmap odysseus-env" in c)
check("the wiring and the public origin go into the ConfigMap",
      "SEARXNG_INSTANCE=http://searxng.searxng.svc.cluster.local:8080" in config
      and "ALLOWED_ORIGINS=http://odysseus.c1.mydemo.lab" in config and "ODYSSEUS_ADMIN_USER=admin" in config
      and "PASSWORD" not in config)
check("the manifests are applied from stdin", "kind: Deployment" in stdin.get("kubectl apply -f -", ""))
check("the password in use, read back from the Secret, goes to the LAB SUMMARY",
      reported == [("odysseus admin password, user admin (odysseus.c1.mydemo.lab)", "from-secret")])
check("the ingress hostname is returned, for the DNS record", host == "odysseus.c1.mydemo.lab")
cmds, _s, reported, _h = run_k8s({"odysseus_admin_password": "chosen-pw"})
check("a password the lab sets replaces the Secret's and is not reported",
      any("ODY_PASSWORD=chosen-pw " in c and "kubectl apply" in c for c in cmds) and reported == [])

# ── podman mode ──────────────────────────────────────────────────────────────


def run_podman(cfg, kept=""):
    calls, deploys, env_files, reported = [], [], [], []
    with mock.patch.object(od, "ssh_run", side_effect=lambda host, cmd, **kw: calls.append(cmd)), \
            mock.patch.object(od.ps, "deploy", side_effect=lambda *a, **kw: deploys.append((a, kw))), \
            mock.patch.object(od.ps, "env_value", return_value=kept), \
            mock.patch.object(od.ps, "write_env_file", side_effect=lambda h, p, v: env_files.append((p, v))), \
            mock.patch.object(od.ps, "wait_for_http", return_value=True), \
            mock.patch.object(od.lab_secrets, "report", side_effect=lambda l, v: reported.append((l, v))), \
            mock.patch("builtins.print"):
        url = od.setup_odysseus_podman("ws1.mydemo.lab", _all_on_node, cfg)
    return calls, deploys, env_files, reported, url


calls, deploys, env_files, reported, url = run_podman({})
args, kw = deploys[0]
check("podman: the upstream image, its port published, every directory it writes under the data directory",
      args[1:3] == ("odysseus", "ghcr.io/odysseus-dev/odysseus:latest") and kw["ports"] == ["7000:7000"]
      and kw["volumes"] == ["/var/lib/odysseus/{}:{}:Z".format(s, p) for s, p in od.MOUNTS]
      and calls == ["mkdir -p " + " ".join("/var/lib/odysseus/" + s for s, _p in od.MOUNTS)])
check("podman: the password only in the root-only env file, the wiring and the origin in the environment",
      kw["env_file"] == "/etc/odysseus/env" and env_files[0][0] == "/etc/odysseus/env"
      and "ODYSSEUS_ADMIN_PASSWORD" not in kw["env"] and kw["env"]["ALLOWED_ORIGINS"] == "http://ws1.mydemo.lab:7000"
      and kw["env"]["CHROMADB_HOST"] == "ws1.mydemo.lab")
generated = env_files[0][1]["ODYSSEUS_ADMIN_PASSWORD"]
check("podman: a generated password is long enough for Odysseus, and reported",
      len(generated) >= 8 and reported == [("odysseus admin password, user admin (http://ws1.mydemo.lab:7000)",
                                            generated)])
_c, _d, env_files, reported, _u = run_podman({}, kept="kept-password")
check("podman: the password already on the node is kept, which is the one Odysseus created its account with",
      env_files[0][1]["ODYSSEUS_ADMIN_PASSWORD"] == "kept-password" and reported[0][1] == "kept-password")
_c, deploys, env_files, reported, url = run_podman({"odysseus_admin_password": "chosen-pw", "odysseus_port": "8700",
                                                     "odysseus_data_dir": "/srv/ody/"})
check("podman: the lab's password, port and directory are used, and its own password not reported",
      env_files[0][1]["ODYSSEUS_ADMIN_PASSWORD"] == "chosen-pw" and reported == []
      and deploys[0][1]["ports"] == ["8700:7000"] and deploys[0][1]["volumes"][0] == "/srv/ody/data:/app/data:Z"
      and url == "http://ws1.mydemo.lab:8700")

# ── dispatch ─────────────────────────────────────────────────────────────────


def run_main(definition, env):
    podman, kube, dns = [], [], []
    with mock.patch.object(od.primary, "load_definition", return_value=definition), \
            mock.patch.object(od.primary, "load_defaults", return_value={"_templ_addons_loc": _TEMPLATES}), \
            mock.patch.object(sys, "argv", ["install_odysseus", "lab.json"]), \
            mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(od, "setup_odysseus_podman", side_effect=lambda h, d, c: podman.append((h, c))), \
            mock.patch.object(od, "setup_odysseus", side_effect=lambda h, *a, **kw: kube.append((h, kw)) or "x.c1"), \
            mock.patch.object(od.ac, "register_service_dns", side_effect=lambda d, c, f: dns.append(f)), \
            mock.patch.object(od.k8s, "first_server_node", return_value=("n1.mydemo.lab", "ssh")), \
            mock.patch.object(od.k8s, "get_vm_kcluster", return_value="c1"), \
            mock.patch.object(od.k8s, "load_kclu_vars", return_value={"mydomain": "mydemo.lab"}), \
            mock.patch.object(od.k8s, "cluster_choice", return_value="traefik"), mock.patch.object(od.k8s, "log"):
        od.main()
    return podman, kube, dns


podman, kube, dns = run_main({"nodes": {"ws1.mydemo.lab": {"addons": [{"odysseus": {"odysseus_port": "8700"}}]}},
                              "kclusters": {}, "odysseus": {}}, {})
check("main: listed on a node, it runs there with that node's own override",
      podman == [("ws1.mydemo.lab", {"odysseus_port": "8700"})] and kube == [])
podman, kube, dns = run_main({"nodes": {"n1.mydemo.lab": {"kcluster": "c1"}},
                              "kclusters": {"c1": {"addons": ["odysseus"]}}}, {"clu_name": "c1"})
check("main: listed on a kcluster, deployed there behind its ingress, and its hostname registered",
      podman == [] and kube == [("n1.mydemo.lab", {"ingress_class": "traefik"})] and dns == ["x.c1"])

# ── validation ───────────────────────────────────────────────────────────────


def errors(cfg):
    v = ac.Validator({"odysseus": cfg})
    od._validate(v)
    return v.errors


check("validate: an empty section is valid", errors({}) == [])
check("validate: a password Odysseus would refuse, a bad port, size and deployment are each rejected",
      len(errors({"odysseus_admin_password": "short", "odysseus_port": "x", "odysseus_storage_size": "20GB",
                  "odysseus_deployment": "docker"})) == 4)
check("validate: a placeholder password is not measured", errors({"odysseus_admin_password": "??ody"}) == [])
check("PLUGIN: offered on nodes as a podman container, and on a kcluster with storage and an ingress",
      {"vm", "baremetal", "container"} <= set(od.PLUGIN["targets"]) and "standalone-container" in od.PLUGIN["layers"]
      and {"storageclass", "ingress"} <= set(od.PLUGIN["requires_cluster"]))

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all odysseus checks passed")
