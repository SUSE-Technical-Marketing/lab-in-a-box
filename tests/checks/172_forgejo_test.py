#!/usr/bin/env python3.11
# install_forgejo — see 172_forgejo.sh.
import json
import os
import shlex
import sys
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "libs"))

import addon_common as ac  # noqa: E402
import apps  # noqa: E402

fj = apps.load_addon_module("install_forgejo", str(_REPO / "scripts"))
failures = []

_PG = {"forgejo_db": "postgresql", "forgejo_db_host": "db1.mydemo.lab:5432", "forgejo_db_password": "dbpw"}
_SECRET = "7c31591e8b67225a116d4a4519ea8e507e08f71f"
_UUID = "37633331-3539-3165-3862-363732323561"


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


class _Result:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout = rc, out


def dies(call):
    """Whether `call` stops the run."""
    try:
        with mock.patch("builtins.print"):
            call()
    except SystemExit:
        return True
    return False


# ── kubernetes mode: the chart's values and the Helm command ─────────────────

values = fj.chart_values({}, "forgejo.c1.mydemo.lab", "pw", "nginx")
check("the chart's administrator is the lab's, forgejo_admin by default, with the given password",
      values["gitea"]["admin"] == {"username": "forgejo_admin", "password": "pw",
                                   "email": "forgejo_admin@example.com"})
check("SQLite by default, with nothing else said about the database",
      values["gitea"]["config"]["database"] == {"DB_TYPE": "sqlite3"})
check("the ingress answers for the kcluster's own hostname, with its class, on the chart's http port",
      values["ingress"] == {"enabled": True, "className": "nginx",
                            "hosts": [{"host": "forgejo.c1.mydemo.lab",
                                       "paths": [{"path": "/", "pathType": "Prefix", "port": "http"}]}]})
check("no class leaves className out", "className" not in fj.chart_values({}, "h", "pw")["ingress"])
check("the volume is 10Gi by default and the size the lab names otherwise",
      values["persistence"] == {"size": "10Gi"}
      and fj.chart_values({"forgejo_storage_size": "50Gi"}, "h", "pw")["persistence"] == {"size": "50Gi"})
check("PostgreSQL: the server, the database, the role and the password the lab names",
      fj.chart_values(_PG, "h", "pw")["gitea"]["config"]["database"]
      == {"DB_TYPE": "postgres", "HOST": "db1.mydemo.lab:5432", "NAME": "forgejo", "USER": "forgejo",
          "PASSWD": "dbpw"})

command = fj.helm_command({}, "forgejo")
check("helm upgrade --install of the official chart, its values read on stdin",
      command.startswith("helm upgrade --install forgejo oci://code.forgejo.org/forgejo-helm/forgejo ")
      and "--namespace forgejo" in command and command.endswith(" -f -") and "--version" not in command)
check("the chart version the lab names is the one installed",
      "--version 16.2.0" in fj.helm_command({"forgejo_version": "16.2.0"}, "forgejo"))


def run_kubernetes(cfg, deployed=""):
    calls, reported = [], []

    def fake_ssh(host, cmd, **kw):
        calls.append((cmd, kw.get("input_text")))
        return _Result(0, deployed if cmd.startswith("helm get values") else "")

    with mock.patch.object(fj, "ssh_run", side_effect=fake_ssh), \
            mock.patch.object(fj.lab_secrets, "report", side_effect=lambda l, v: reported.append((l, v))), \
            mock.patch.object(fj.secrets, "token_urlsafe", return_value="generated"), \
            mock.patch("builtins.print"):
        host = fj.setup_forgejo("n1.mydemo.lab", "c1", "mydemo.lab", cfg, ingress_class="traefik")
    return calls, reported, host


calls, reported, host = run_kubernetes({})
helm = [c for c in calls if c[0].startswith("helm upgrade")]
check("kubernetes: the namespace is applied before the chart, and the ingress hostname is returned",
      host == "forgejo.c1.mydemo.lab" and "kubectl create namespace forgejo" in calls[1][0] and len(helm) == 1)
check("kubernetes: the password travels in the values on stdin, never on the command line",
      json.loads(helm[0][1])["gitea"]["admin"]["password"] == "generated" and "generated" not in helm[0][0])
check("kubernetes: a generated password is reported for the lab's creator, with where it applies",
      reported == [("forgejo forgejo_admin password (http://forgejo.c1.mydemo.lab)", "generated")])
calls, reported, _h = run_kubernetes({}, deployed=json.dumps({"gitea": {"admin": {"password": "kept"}}}))
check("kubernetes: a second run keeps the password the release already has",
      json.loads([c for c in calls if c[0].startswith("helm upgrade")][0][1])["gitea"]["admin"]["password"] == "kept")
calls, reported, _h = run_kubernetes({"forgejo_admin_password": "mine"})
check("kubernetes: the lab's own password is used and not reported back",
      json.loads([c for c in calls if c[0].startswith("helm upgrade")][0][1])["gitea"]["admin"]["password"] == "mine"
      and reported == [])
check("kubernetes: a runner is refused, since it needs the node's podman",
      dies(lambda: fj.setup_forgejo("n1", "c1", "mydemo.lab", {"forgejo_runner": "true"})))

# ── podman mode ──────────────────────────────────────────────────────────────


def run_podman(cfg, admins="", stored=None, healthy=True):
    calls, deploys, written, reported = [], [], [], []

    def fake_ssh(host, cmd, **kw):
        calls.append((cmd, kw.get("input_text")))
        return _Result(0, _UUID if "actions register" in cmd else "")

    with mock.patch.object(fj, "ssh_run", side_effect=fake_ssh), \
            mock.patch.object(fj, "ssh_output", return_value=admins), \
            mock.patch.object(fj.ps, "deploy", side_effect=lambda *a, **kw: deploys.append((a, kw))), \
            mock.patch.object(fj.ps, "wait_for_http", return_value=healthy), \
            mock.patch.object(fj.ps, "env_value", side_effect=lambda h, p, n: (stored or {}).get(n, "")), \
            mock.patch.object(fj.ps, "write_env_file", side_effect=lambda h, p, v: written.append((p, v))), \
            mock.patch.object(fj.lab_secrets, "report", side_effect=lambda l, v: reported.append((l, v))), \
            mock.patch.object(fj.secrets, "token_urlsafe", return_value="generated"), \
            mock.patch.object(fj.secrets, "token_hex", return_value=_SECRET), \
            mock.patch("builtins.print"):
        url = fj.setup_forgejo_podman("ws1.mydemo.lab", cfg)
    return calls, deploys, written, reported, url


calls, deploys, written, reported, url = run_podman({})
args, kw = deploys[0]
commands = [c[0] for c in calls]
check("podman: the pinned image, web and SSH on their host ports, its data in a host directory",
      args[1:3] == ("forgejo", "codeberg.org/forgejo/forgejo:17") and kw["ports"] == ["3000:3000", "2222:22"]
      and kw["volumes"] == ["/var/lib/forgejo:/data:Z"] and "mkdir -p /var/lib/forgejo" in commands
      and url == "http://ws1.mydemo.lab:3000" and len(deploys) == 1)
check("podman: no install page, its own address in every link, SQLite, and no secret among the settings",
      kw["env"] == {"USER_UID": "1000", "USER_GID": "1000", "FORGEJO__security__INSTALL_LOCK": "true",
                    "FORGEJO__server__DOMAIN": "ws1.mydemo.lab",
                    "FORGEJO__server__ROOT_URL": "http://ws1.mydemo.lab:3000/",
                    "FORGEJO__server__SSH_DOMAIN": "ws1.mydemo.lab", "FORGEJO__server__SSH_PORT": "2222",
                    "FORGEJO__database__DB_TYPE": "sqlite3"})
check("podman: the generated password is in the node's root-only env file, which the container is given",
      written == [("/etc/forgejo/env", {"FORGEJO_ADMIN_PASSWORD": "generated"})]
      and kw["env_file"] == "/etc/forgejo/env")
create = [c for c in commands if "admin user create" in c]
check("podman: the administrator is created as Forgejo's own user, its password read inside the container",
      len(create) == 1 and shlex.split(create[0])[:6] == ["podman", "exec", "--user", "git", "forgejo", "sh"]
      and '--password "$FORGEJO_ADMIN_PASSWORD"' in shlex.split(create[0])[-1] and "generated" not in create[0]
      and "--admin --username forgejo_admin" in shlex.split(create[0])[-1])
check("podman: a generated password is reported for the lab's creator",
      reported == [("forgejo forgejo_admin password (http://ws1.mydemo.lab:3000)", "generated")])

calls, deploys, written, reported, _u = run_podman(
    {}, admins="ID Username Email\n1 forgejo_admin a@b.c", stored={"FORGEJO_ADMIN_PASSWORD": "earlier"})
check("podman: a second run keeps the stored password, creates no second account and reports nothing",
      written[0][1] == {"FORGEJO_ADMIN_PASSWORD": "earlier"} and reported == []
      and not [c for c in calls if "admin user create" in c[0]])
calls, deploys, written, reported, _u = run_podman({"forgejo_admin_password": "mine", "forgejo_admin_user": "root"})
check("podman: the lab's own account and password are used and not reported back",
      written[0][1] == {"FORGEJO_ADMIN_PASSWORD": "mine"} and reported == []
      and "--username root" in [c[0] for c in calls if "admin user create" in c[0]][0])
check("podman: a Forgejo that never answers stops the run", dies(lambda: run_podman({}, healthy=False)))

calls, deploys, written, reported, _u = run_podman(dict(_PG, forgejo_port="8080", forgejo_ssh_port="2200"))
env = deploys[0][1]["env"]
check("podman: PostgreSQL is reached as the lab names it, its password only in the env file",
      env["FORGEJO__database__DB_TYPE"] == "postgres" and env["FORGEJO__database__HOST"] == "db1.mydemo.lab:5432"
      and env["FORGEJO__database__NAME"] == "forgejo" and env["FORGEJO__database__USER"] == "forgejo"
      and "dbpw" not in env.values() and written[0][1]["FORGEJO__database__PASSWD"] == "dbpw")
check("podman: the ports the lab names are the host's, and the ones its links carry",
      deploys[0][1]["ports"] == ["8080:3000", "2200:22"] and env["FORGEJO__server__SSH_PORT"] == "2200"
      and env["FORGEJO__server__ROOT_URL"] == "http://ws1.mydemo.lab:8080/")
check("PostgreSQL without its server or its password stops the run, and so does an unknown database",
      dies(lambda: fj.require_database({"forgejo_db": "postgresql", "forgejo_db_host": "db1"}))
      and dies(lambda: fj.require_database({"forgejo_db": "postgresql", "forgejo_db_password": "x"}))
      and dies(lambda: fj.require_database({"forgejo_db": "mysql"})))

# ── podman mode: the Actions runner ──────────────────────────────────────────

calls, deploys, written, reported, _u = run_podman({"forgejo_runner": "true"})
commands = [c[0] for c in calls]
register = [c for c in calls if "actions register" in c[0]]
check("runner: its secret is 40 hexadecimal characters, kept in the env file beside the password",
      written[0][1] == {"FORGEJO_ADMIN_PASSWORD": "generated", "FORGEJO_RUNNER_SECRET": _SECRET}
      and len(_SECRET) == 2 * fj.RUNNER_SECRET_BYTES)
check("runner: registered inside Forgejo under the node's name, the secret on stdin and not on the command line",
      len(register) == 1 and register[0][1] == _SECRET and _SECRET not in register[0][0]
      and shlex.split(register[0][0]) == ["podman", "exec", "-i", "--user", "git", "forgejo", "forgejo",
                                          "forgejo-cli", "actions", "register", "--name", "ws1.mydemo.lab",
                                          "--secret-stdin"])
config = [c for c in calls if c[0].endswith("cat > /var/lib/forgejo-runner/config.yml")]
check("runner: its configuration is written root-only and connects it to this Forgejo with what the registration "
      "answered",
      len(config) == 1 and config[0][0].startswith("umask 077 && ")
      and json.loads(config[0][1]) == {
          "runner": {"labels": ["docker:docker://docker.io/library/node:lts"]},
          "server": {"connections": {"forgejo": {"url": "http://ws1.mydemo.lab:3000", "uuid": _UUID,
                                                 "token": _SECRET}}}})
args, kw = deploys[1]
check("runner: the pinned runner image as a second container, reading that configuration",
      len(deploys) == 2 and args[1:3] == ("forgejo-runner", "data.forgejo.org/forgejo/runner:13")
      and kw["args"] == ["forgejo-runner", "daemon", "--config", "/data/config.yml"])
check("runner: its jobs are containers of the node's podman, reached through the podman socket",
      "systemctl enable --now podman.socket" in commands
      and kw["volumes"] == ["/var/lib/forgejo-runner:/data:Z", "/run/podman/podman.sock:/var/run/docker.sock"]
      and kw["env"] == {"DOCKER_HOST": "unix:///var/run/docker.sock"}
      and kw["options"] == ["--user 0:0", "--security-opt label=disable"])
calls, deploys, written, _r, _u = run_podman({"forgejo_runner": "true"}, stored={"FORGEJO_RUNNER_SECRET": "a" * 40})
check("runner: a second run registers with the stored secret, so it stays the same runner",
      written[0][1]["FORGEJO_RUNNER_SECRET"] == "a" * 40
      and [c for c in calls if "actions register" in c[0]][0][1] == "a" * 40)
check("runner: the labels the lab names, one per entry",
      fj.runner_labels({"forgejo_runner_labels": "node:docker://node:22, alpine:docker://alpine:3"})
      == ["node:docker://node:22", "alpine:docker://alpine:3"])
check("no runner unless the lab asks for one", len(run_podman({})[1]) == 1)

# ── preflight ────────────────────────────────────────────────────────────────


def errors(cfg, kclusters=None, nodes=None):
    v = ac.Validator({"forgejo": cfg, "kclusters": kclusters or {},
                      "nodes": nodes or {"ws1.mydemo.lab": {"addons": ["forgejo"]}}})
    with mock.patch.dict(os.environ, {}, clear=True):
        fj._validate(v)
    return v.errors


check("preflight: an empty section is valid", errors({}) == [])
check("preflight: the reserved account name is refused", any("reserved" in e for e in errors(
    {"forgejo_admin_user": "admin"})))
check("preflight: an unknown database and an unknown deployment are refused",
      any("forgejo_db 'mysql'" in e for e in errors({"forgejo_db": "mysql"}))
      and any("forgejo_deployment" in e for e in errors({"forgejo_deployment": "docker"})))
check("preflight: PostgreSQL needs its server and its password",
      len(errors({"forgejo_db": "postgresql"})) == 2 and errors(_PG) == [])
check("preflight: ports, the volume size and the runner switch are checked",
      len(errors({"forgejo_port": "web", "forgejo_ssh_port": "ssh", "forgejo_storage_size": "big",
                  "forgejo_runner": "yes"})) == 4)
_on_c1 = {"c1": {"addons": ["forgejo"]}}
check("preflight: a runner on a kcluster is refused, on a node accepted",
      any("forgejo_runner needs podman mode" in e for e in errors({"forgejo_runner": "true"}, _on_c1, {}))
      and errors({"forgejo_runner": "true"}) == [])

# ── dispatch ─────────────────────────────────────────────────────────────────


def run_main(definition, env):
    podman, kube, dns, helm = [], [], [], []
    with mock.patch.object(fj.primary, "load_definition", return_value=definition), \
            mock.patch.object(sys, "argv", ["install_forgejo", "lab.json"]), \
            mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(fj, "setup_forgejo_podman", side_effect=lambda h, c: podman.append((h, c))), \
            mock.patch.object(fj, "setup_forgejo", side_effect=lambda h, *a, **kw: kube.append((h, kw)) or "x.c1"), \
            mock.patch.object(fj, "setup_helm", side_effect=lambda h, c, **kw: helm.append((h, c))), \
            mock.patch.object(fj.ac, "register_service_dns", side_effect=lambda d, c, f: dns.append(f)), \
            mock.patch.object(fj.k8s, "first_server_node", return_value=("n1.mydemo.lab", "ssh")), \
            mock.patch.object(fj.k8s, "get_vm_kcluster", return_value="c1"), \
            mock.patch.object(fj.k8s, "load_kclu_vars", return_value={"mydomain": "mydemo.lab"}), \
            mock.patch.object(fj.k8s, "cluster_choice", return_value="traefik"), mock.patch.object(fj.k8s, "log"):
        fj.main()
    return podman, kube, dns, helm


podman, kube, dns, helm = run_main(
    {"nodes": {"ws1.mydemo.lab": {"addons": [{"forgejo": {"forgejo_port": "8080"}}]}}, "kclusters": {},
     "forgejo": {}}, {})
check("main: listed on a node, it runs there with that node's own override",
      podman == [("ws1.mydemo.lab", {"forgejo_port": "8080"})] and kube == [] and helm == [])
podman, kube, dns, helm = run_main({"nodes": {"n1.mydemo.lab": {"kcluster": "c1"}},
                                    "kclusters": {"c1": {"addons": ["forgejo"]}}}, {"clu_name": "c1"})
check("main: listed on a kcluster, Helm is set up, the chart installed behind its ingress, its hostname registered",
      podman == [] and helm == [("n1.mydemo.lab", "c1")]
      and kube == [("n1.mydemo.lab", {"ingress_class": "traefik"})] and dns == ["x.c1"])

if failures:
    print("\n{} forgejo check(s) failed".format(len(failures)))
    sys.exit(1)
print("all forgejo checks passed")
