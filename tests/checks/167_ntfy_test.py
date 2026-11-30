#!/usr/bin/env python3.11
# install_ntfy — see 167_ntfy.sh.
import os
import shlex
import sys
from pathlib import Path
from unittest import mock

import yaml

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import addon_common as ac  # noqa: E402
import apps  # noqa: E402
from lab_creation import process_template  # noqa: E402

nt = apps.load_addon_module("install_ntfy", str(_REPO / "scripts"))
od = apps.load_addon_module("install_odysseus", str(_REPO / "scripts"))
_TEMPLATES = str(_REPO / "templates" / "addons")
failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# ── kubernetes mode: the manifests ───────────────────────────────────────────

def manifests(cfg, ingress_class="nginx"):
    rendered = process_template(_TEMPLATES + "/ntfy/ntfy.yml.tmpl",
                                nt.template_variables(cfg, nt.fqdn(cfg, "c1", "mydemo.lab"), ingress_class))
    return {doc["kind"]: doc for doc in yaml.safe_load_all(rendered) if doc}


objects = manifests({})
check("the manifests are a claim, a Deployment, a Service and an Ingress, all in the ntfy namespace",
      sorted(objects) == ["Deployment", "Ingress", "PersistentVolumeClaim", "Service"]
      and {o["metadata"]["namespace"] for o in objects.values()} == {"ntfy"})
container = objects["Deployment"]["spec"]["template"]["spec"]["containers"][0]
env = {e["name"]: e["value"] for e in container["env"]}
check("the pinned image, serving, on its own port, ready when /v1/health answers",
      container["image"] == "docker.io/binwiederhier/ntfy:v2.32.0" and container["args"] == ["serve"]
      and container["ports"][0]["containerPort"] == 80 and container["readinessProbe"]["httpGet"]["path"] == "/v1/health")
check("its public URL is the ingress, its messages are cached on the claim, and it trusts the ingress's headers",
      env == {"NTFY_BASE_URL": "http://ntfy.c1.mydemo.lab", "NTFY_CACHE_FILE": "/var/cache/ntfy/cache.db",
              "NTFY_BEHIND_PROXY": "true"} and container["volumeMounts"][0]["mountPath"] == "/var/cache/ntfy")
check("one pod at a time owns the volume", objects["Deployment"]["spec"]["strategy"]["type"] == "Recreate")
check("the Service and the ingress answer on ntfy_port, 8091 by default",
      objects["Service"]["spec"]["ports"][0]["port"] == 8091
      and objects["Ingress"]["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["port"]["number"] == 8091)
check("the ingress answers for the kcluster's own hostname, with its class",
      objects["Ingress"]["spec"]["rules"][0]["host"] == "ntfy.c1.mydemo.lab"
      and objects["Ingress"]["spec"]["ingressClassName"] == "nginx")
check("no class leaves ingressClassName out", "ingressClassName" not in manifests({}, "")["Ingress"]["spec"])
check("the size the lab names is used",
      manifests({"ntfy_storage_size": "5Gi"})["PersistentVolumeClaim"]["spec"]["resources"]["requests"]["storage"]
      == "5Gi")

# ── podman mode ──────────────────────────────────────────────────────────────


def run_podman(cfg):
    calls, deploys, waited = [], [], []
    with mock.patch.object(nt, "ssh_run", side_effect=lambda host, cmd, **kw: calls.append(cmd)), \
            mock.patch.object(nt.ps, "deploy", side_effect=lambda *a, **kw: deploys.append((a, kw))), \
            mock.patch.object(nt.ps, "wait_for_http", side_effect=lambda h, u, **kw: waited.append(u) or True), \
            mock.patch("builtins.print"):
        url = nt.setup_ntfy_podman("ws1.mydemo.lab", cfg)
    return calls, deploys, waited, url


calls, deploys, waited, url = run_podman({})
args, kw = deploys[0]
check("podman: the pinned image serving on the host port, its cache in a host directory, its URL the node's",
      args[1:3] == ("ntfy", "docker.io/binwiederhier/ntfy:v2.32.0") and kw["args"] == ["serve"]
      and kw["ports"] == ["8091:80"] and kw["volumes"] == ["/var/lib/ntfy:/var/cache/ntfy:Z"]
      and kw["env"] == {"NTFY_BASE_URL": "http://ws1.mydemo.lab:8091", "NTFY_CACHE_FILE": "/var/cache/ntfy/cache.db"}
      and "mkdir -p /var/lib/ntfy" in calls)
check("podman: waited for on /v1/health, then reached at the node's own name",
      waited == ["http://127.0.0.1:8091/v1/health"] and url == "http://ws1.mydemo.lab:8091")

# ── dispatch ─────────────────────────────────────────────────────────────────


def run_main(definition, env):
    podman, kube, dns = [], [], []
    with mock.patch.object(nt.primary, "load_definition", return_value=definition), \
            mock.patch.object(nt.primary, "load_defaults", return_value={"_templ_addons_loc": _TEMPLATES}), \
            mock.patch.object(sys, "argv", ["install_ntfy", "lab.json"]), \
            mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(nt, "setup_ntfy_podman", side_effect=lambda h, c: podman.append((h, c))), \
            mock.patch.object(nt, "setup_ntfy", side_effect=lambda h, *a, **kw: kube.append((h, kw)) or "x.c1"), \
            mock.patch.object(nt.ac, "register_service_dns", side_effect=lambda d, c, f: dns.append(f)), \
            mock.patch.object(nt.k8s, "first_server_node", return_value=("n1.mydemo.lab", "ssh")), \
            mock.patch.object(nt.k8s, "get_vm_kcluster", return_value="c1"), \
            mock.patch.object(nt.k8s, "load_kclu_vars", return_value={"mydomain": "mydemo.lab"}), \
            mock.patch.object(nt.k8s, "cluster_choice", return_value="traefik"), mock.patch.object(nt.k8s, "log"):
        nt.main()
    return podman, kube, dns


podman, kube, dns = run_main({"nodes": {"ws1.mydemo.lab": {"addons": [{"ntfy": {"ntfy_port": "9091"}}]}},
                              "kclusters": {}, "ntfy": {}}, {})
check("main: listed on a node, it runs there with that node's own override",
      podman == [("ws1.mydemo.lab", {"ntfy_port": "9091"})] and kube == [])
podman, kube, dns = run_main({"nodes": {"n1.mydemo.lab": {"kcluster": "c1"}},
                              "kclusters": {"c1": {"addons": ["ntfy"]}}}, {"clu_name": "c1"})
check("main: listed on a kcluster, deployed there behind its ingress, and its hostname registered",
      podman == [] and kube == [("n1.mydemo.lab", {"ingress_class": "traefik"})] and dns == ["x.c1"])

# ── odysseus registers it as its ntfy integration ────────────────────────────

_both_on_node = {"kclusters": {}, "nodes": {"ws1.mydemo.lab": {"addons": ["ntfy", "odysseus"]}}}
check("odysseus: the lab's ntfy, as Odysseus on that node reaches it",
      od.ntfy_url(_both_on_node, node="ws1.mydemo.lab") == "http://ws1.mydemo.lab:8091")
_on_c1 = {"kclusters": {"c1": {"mydomain": "mydemo.lab", "addons": ["ntfy", "odysseus"]}},
          "nodes": {"n1.mydemo.lab": {"kcluster": "c1"}}}
check("odysseus: on the same kcluster, through ntfy's Service",
      od.ntfy_url(_on_c1, clu_name="c1") == "http://ntfy.ntfy.svc.cluster.local:8091")
check("odysseus: no ntfy in the lab, nothing to register", od.ntfy_url({"kclusters": {}, "nodes": {}}, node="x") == "")


class _Result:
    def __init__(self, rc, out):
        self.returncode, self.stdout = rc, out


def register(exec_prefix, rc=0, out="added"):
    cmds, warned = [], []
    with mock.patch.object(od, "ssh_run", side_effect=lambda h, c, **kw: cmds.append(c) or _Result(rc, out)), \
            mock.patch.object(od, "warn", side_effect=warned.append), mock.patch("builtins.print"):
        od.register_ntfy("ws1.mydemo.lab", exec_prefix, "http://ws1.mydemo.lab:8091")
    return cmds, warned


cmds, warned = register("podman exec -u 1000:1000 odysseus")
argv = shlex.split(cmds[0])
check("odysseus: the record is added by Odysseus's own add_integration, as its own user, given the URL as an argument",
      len(cmds) == 1 and argv[:7] == ["podman", "exec", "-u", "1000:1000", "odysseus", "python", "-c"]
      and "add_integration({'preset': 'ntfy'" in argv[7] and argv[8:] == ["http://ws1.mydemo.lab:8091"]
      and warned == [])
check("odysseus: an ntfy integration already there is kept, so a re-run changes nothing the user set",
      "if any(i.get('preset') == 'ntfy'" in argv[7])
check("odysseus: what runs inside the container is valid Python", compile(argv[7], "register", "exec") is not None)
_c, warned = register("podman exec -u 1000:1000 odysseus", rc=1, out="ImportError")
check("odysseus: a failure is warned about with how to add it by hand, and the install carries on",
      len(warned) == 1 and "http://ws1.mydemo.lab:8091" in warned[0] and "Integrations" in warned[0])

cmds = []
with mock.patch.object(od, "ssh_run", side_effect=lambda h, c, **kw: cmds.append(c) or _Result(0, "added")), \
        mock.patch.object(od, "ssh_output", return_value="pw"), mock.patch.object(od.lab_secrets, "report"), \
        mock.patch("builtins.print"):
    od.setup_odysseus("n1.mydemo.lab", "c1", "mydemo.lab", _on_c1, {}, _TEMPLATES)
_exec = [c for c in cmds if " exec deployment/odysseus " in c]
check("odysseus on a kcluster: it waits for its rollout, then registers ntfy's Service from inside the pod",
      len(_exec) == 1 and cmds.index(_exec[0]) > cmds.index(next(c for c in cmds if "rollout status" in c))
      and shlex.split(_exec[0])[:9] == ["kubectl", "-n", "odysseus", "exec", "deployment/odysseus", "--", "gosu",
                                         "1000:1000", "python"]
      and shlex.split(_exec[0])[-1] == "http://ntfy.ntfy.svc.cluster.local:8091")

# ── validation ───────────────────────────────────────────────────────────────


def errors(cfg):
    v = ac.Validator({"ntfy": cfg})
    nt._validate(v)
    return v.errors


check("validate: an empty section is valid", errors({}) == [])
check("validate: an unknown deployment, a bad port and a bad size are each rejected",
      len(errors({"ntfy_deployment": "docker", "ntfy_port": "x", "ntfy_storage_size": "1GB"})) == 3)
check("PLUGIN: offered on nodes as a podman container, and on a kcluster with storage and an ingress",
      {"vm", "baremetal", "container"} <= set(nt.PLUGIN["targets"]) and "standalone-container" in nt.PLUGIN["layers"]
      and {"storageclass", "ingress"} <= set(nt.PLUGIN["requires_cluster"]))

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all ntfy checks passed")
