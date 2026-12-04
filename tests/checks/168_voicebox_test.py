#!/usr/bin/env python3.11
# install_voicebox — see 168_voicebox.sh.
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

vb = apps.load_addon_module("install_voicebox", str(_REPO / "scripts"))
failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# ── the image ────────────────────────────────────────────────────────────────

cmd = vb.build_command({}, "/var/lib/voicebox")
check("build: skipped when the node already has the image for this tag and variant",
      cmd.startswith("podman image exists localhost/voicebox:v0.6.1-cpu || {"))
check("build: the release tag's source archive, unpacked under the data directory",
      "curl -fsSL https://github.com/jamiepine/voicebox/archive/refs/tags/v0.6.1.tar.gz | tar -xz "
      "--strip-components=1 -C /var/lib/voicebox/src/v0.6.1" in cmd)
check("build: Voicebox's own Dockerfile, the CPU build by default",
      "podman build -t localhost/voicebox:v0.6.1-cpu --build-arg PYTORCH_VARIANT=cpu "
      "/var/lib/voicebox/src/v0.6.1" in cmd
      and "ROCM_VERSION" not in cmd)
rocm = vb.build_command({"voicebox_variant": "rocm", "voicebox_version": "v0.7.0", "voicebox_rocm_version": "6.4"},
                        "/srv/vb")
check("build: ROCm names its own image and passes the ROCm release",
      "localhost/voicebox:v0.7.0-rocm" in rocm
      and "--build-arg PYTORCH_VARIANT=rocm --build-arg ROCM_VERSION=6.4" in rocm
      and "/tags/v0.7.0.tar.gz" in rocm)
check("build: what reaches the shell parses", shlex.split(cmd)[0] == "podman")

# ── the container ────────────────────────────────────────────────────────────


def run(cfg):
    calls, deploys, waited = [], [], []
    with mock.patch.object(vb, "ssh_run", side_effect=lambda host, c, **kw: calls.append(c)), \
            mock.patch.object(vb, "ensure_podman"), \
            mock.patch.object(vb.ps, "deploy", side_effect=lambda *a, **kw: deploys.append((a, kw))), \
            mock.patch.object(vb.ps, "wait_for_http", side_effect=lambda h, u, **kw: waited.append(u) or True), \
            mock.patch("builtins.print"):
        url = vb.setup_voicebox("ws1.mydemo.lab", cfg)
    return calls, deploys, waited, url


calls, deploys, waited, url = run({})
args, kw = deploys[0]
check("run: built first, then the data directories made",
      calls[0] == vb.build_command({}, "/var/lib/voicebox")
      and calls[1] == "mkdir -p /var/lib/voicebox/data /var/lib/voicebox/huggingface")
check("run: the image built here, never pulled, its port published, its data and model cache on the host",
      args[1:3] == ("voicebox", "localhost/voicebox:v0.6.1-cpu") and kw["pull"] is False
      and kw["ports"] == ["17493:17493"]
      and kw["volumes"] == ["/var/lib/voicebox/data:/app/data:Z",
                            "/var/lib/voicebox/huggingface:/home/voicebox/.cache/huggingface:Z"]
      and kw["options"] == [] and "MIOPEN_FIND_MODE" not in kw["env"])
check("run: waited for on /health, then reached at the node's own name",
      waited == ["http://127.0.0.1:17493/health"] and url == "http://ws1.mydemo.lab:17493")
_c, deploys, _w, url = run({"voicebox_variant": "rocm", "voicebox_hsa_override_gfx_version": "11.0.0",
                            "voicebox_port": "17600", "voicebox_data_dir": "/srv/vb/"})
args, kw = deploys[0]
check("run: ROCm passes the GPU devices and its own settings, the GFX override when the lab names one",
      kw["options"] == ["--device", "/dev/kfd", "--device", "/dev/dri"]
      and kw["env"]["HSA_OVERRIDE_GFX_VERSION"] == "11.0.0" and kw["env"]["MIOPEN_FIND_MODE"] == "FAST"
      and kw["ports"] == ["17600:17493"] and kw["volumes"][0] == "/srv/vb/data:/app/data:Z"
      and url.endswith(":17600"))


def run_main(definition):
    ran = []
    with mock.patch.object(vb.primary, "load_definition", return_value=definition), \
            mock.patch.object(sys, "argv", ["install_voicebox", "lab.json"]), \
            mock.patch.dict(os.environ, {}, clear=True), \
            mock.patch.object(vb, "setup_voicebox", side_effect=lambda h, c: ran.append((h, c))), \
            mock.patch.object(vb.k8s, "log"):
        vb.main()
    return ran


check("main: every node that lists it, with that node's own override",
      run_main({"kclusters": {}, "nodes": {"ws1.mydemo.lab": {"addons": [{"voicebox": {"voicebox_port": "17600"}}]},
                                           "ws2.mydemo.lab": {"addons": ["voicebox"]}}, "voicebox": {}})
      == [("ws1.mydemo.lab", {"voicebox_port": "17600"}), ("ws2.mydemo.lab", {})])

# ── --check ──────────────────────────────────────────────────────────────────


class _Check:
    def __init__(self, definition, vm_name):
        self.definition, self.vm_name, self.results = definition, vm_name, []

    def expect(self, what, want, got):
        self.results.append(want == got)

    def fail(self, what):
        self.results.append(False)


c = _Check({"nodes": {"ws1.mydemo.lab": {"addons": [{"voicebox": {"voicebox_variant": "rocm"}}]}}, "kclusters": {}},
           "ws1.mydemo.lab")
with mock.patch.object(vb.ps, "is_running", return_value=True), \
        mock.patch.object(vb.ps, "container_image", return_value="localhost/voicebox:v0.6.1-rocm"):
    vb._check(c)
check("check: a running container of the node's own variant passes", c.results == [True, True])

# ── the desktop app ──────────────────────────────────────────────────────────

for tool in vb.TOOLS:
    for arch in ("x86_64", "aarch64"):
        cmd = vb.tool_command(tool, arch)
        url, sha = vb.TOOLS[tool][arch]
        check("desktop: {} for {} is its pinned release, checked against its SHA-256 before it is installed".format(
              tool, arch),
              cmd.startswith("test -x /opt/voicebox/tools/bin/{} || {{".format(tool)) and url in cmd
              and cmd.index("sha256sum -c -") < cmd.index("install -m 0755") and len(sha) == 64
              and "'{}  '\"$t/a\"".format(sha) in cmd and shlex.split(cmd)[0] == "test")
check("desktop: Bun is the release Voicebox's package.json names", "bun-v1.3.8" in vb.TOOLS["bun"]["x86_64"][0])
check("desktop: Rust is installed into the tools directory with rustup, its pinned toolchain, once",
      "test -x /opt/voicebox/tools/cargo/bin/cargo ||" in vb.rust_command()
      and "--default-toolchain 1.100.0" in vb.rust_command() and "--no-modify-path" in vb.rust_command())
build = vb.desktop_build_command({"voicebox_rocm_version": "6.4"}, "rpm")
check("desktop: built with Voicebox's own recipes, Python 3.12 from uv, the node's own package format",
      "uv python install 3.12 && just setup-python && just setup-js && just build-server && cd tauri && "
      "bun run tauri build --bundles rpm" in build and "UV_PYTHON_INSTALL_DIR=/opt/voicebox/tools/python" in build
      and "VOICEBOX_ROCM_VERSION=6.4" in build and "/tags/v0.6.1.tar.gz" in build
      and build.index("export PATH=/opt/voicebox/tools/bin:") == 0)
for fmt in ("rpm", "deb"):
    words = shlex.split(vb.desktop_build_command({}, fmt).rsplit("&& ", 1)[1])
    overrides = json.loads(words[words.index("--config") + 1])
    check("desktop: the {} build asks Tauri for no signed updater artifacts".format(fmt),
          words[:6] == ["bun", "run", "tauri", "build", "--bundles", fmt]
          and overrides["bundle"]["createUpdaterArtifacts"] is False)
rpm_overrides = json.loads(shlex.split(build.rsplit("&& ", 1)[1])[-1])
check("desktop: the rpm payload is left uncompressed, which Tauri's rpm writer packs in seconds",
      rpm_overrides["bundle"]["linux"]["rpm"]["compression"] == {"type": "none"})
check("desktop: every package manager has Tauri's libraries", set(vb.DESKTOP_PACKAGES) ==
      {"zypper", "transactional-update", "dnf", "yum", "apt-get"})
check("desktop: every package manager brings a C++ compiler, which Voicebox's Python requirements build with",
      all({"gcc-c++", "build-essential"} & set(pkgs) for pkgs in vb.DESKTOP_PACKAGES.values()))
check("desktop: every package manager brings ALSA's headers, which the app's audio capture builds against",
      all({"alsa-devel", "alsa-lib-devel", "libasound2-dev"} & set(pkgs) for pkgs in vb.DESKTOP_PACKAGES.values()))


class _Result:
    def __init__(self, rc, out=""):
        self.returncode, self.stdout = rc, out


def run_desktop(manager, installed=False):
    calls, pkgs = [], []

    def _ssh(host, c, **kw):
        calls.append(c)
        return _Result(0 if installed else 1)

    with mock.patch.object(vb, "ssh_run", side_effect=_ssh), \
            mock.patch.object(vb, "package_manager", return_value=manager), \
            mock.patch.object(vb, "ssh_output", side_effect=lambda h, c: "x86_64" if c == "uname -m"
                              else "/opt/voicebox/desktop/v0.6.1/tauri/src-tauri/target/release/bundle/rpm/v.rpm"), \
            mock.patch.object(vb, "install_packages", side_effect=lambda h, p, **kw: pkgs.append((p, kw))), \
            mock.patch("builtins.print"):
        vb.setup_desktop("ws1.mydemo.lab", {})
    return calls, pkgs


calls, pkgs = run_desktop("zypper")
check("desktop: Tauri's libraries first, then the built package, unsigned, through the package manager",
      pkgs[0][0] == vb.DESKTOP_PACKAGES["zypper"] + vb.BUILD_PACKAGES
      and pkgs[1] == (["/opt/voicebox/desktop/v0.6.1/tauri/src-tauri/target/release/bundle/rpm/v.rpm"],
                      {"manager": "zypper", "extra_args": "--allow-unsigned-rpm"}))
check("desktop: the tools, Rust and the build run in that order, and the install is marked done last",
      calls[1:5] == [vb.tool_command(t, "x86_64") for t in vb.TOOLS] and calls[5] == vb.rust_command()
      and calls[6] == vb.desktop_build_command({}, "rpm")
      and calls[-1] == "touch /opt/voicebox/desktop/v0.6.1.installed")
_c, pkgs = run_desktop("apt-get")
check("desktop: a Debian-family node builds and installs a deb", pkgs[1][1] == {"manager": "apt-get", "extra_args": ""})
calls, pkgs = run_desktop("zypper", installed=True)
check("desktop: a tag already installed is not built again", pkgs == [] and len(calls) == 1)


def run_modes(node_cfg):
    done = []
    definition = {"kclusters": {}, "nodes": {"ws1.mydemo.lab": {"addons": [{"voicebox": node_cfg}, "xfce"]}}}
    with mock.patch.object(vb.primary, "load_definition", return_value=definition), \
            mock.patch.object(sys, "argv", ["install_voicebox", "lab.json"]), \
            mock.patch.dict(os.environ, {}, clear=True), \
            mock.patch.object(vb, "setup_voicebox", side_effect=lambda h, c: done.append("server") or "http://x"), \
            mock.patch.object(vb, "setup_desktop", side_effect=lambda h, c: done.append("desktop")), \
            mock.patch.object(vb.k8s, "log"), mock.patch("builtins.print"):
        vb.main()
    return done


check("main: voicebox_mode picks the server, the desktop app or both",
      run_modes({}) == ["server"] and run_modes({"voicebox_mode": "desktop"}) == ["desktop"]
      and run_modes({"voicebox_mode": "both"}) == ["server", "desktop"])

# ── validation ───────────────────────────────────────────────────────────────


def errors(definition):
    v = ac.Validator(definition)
    vb._validate(v)
    return v.errors


check("validate: an empty section is valid", errors({"voicebox": {}}) == [])
check("validate: a bad tag, variant, ROCm release, GFX version and port are each rejected",
      len(errors({"voicebox": {"voicebox_version": "main; rm -rf /", "voicebox_variant": "cuda",
                               "voicebox_rocm_version": "x", "voicebox_hsa_override_gfx_version": "11",
                               "voicebox_port": "x"}})) == 5)
check("validate: an unknown mode is rejected", len(errors({"voicebox": {"voicebox_mode": "kiosk"}})) == 1)
check("validate: the desktop app on a node without a desktop add-on is an error naming the node",
      any("ws1.mydemo.lab" in e and "xfce" in e for e in errors(
          {"nodes": {"ws1.mydemo.lab": {"addons": [{"voicebox": {"voicebox_mode": "both"}}]}}, "voicebox": {}})))
check("validate: with xfce on that node, or the server only, it is valid",
      errors({"nodes": {"ws1.mydemo.lab": {"addons": [{"voicebox": {"voicebox_mode": "desktop"}}, "xfce"]}},
              "voicebox": {}}) == []
      and errors({"nodes": {"ws1.mydemo.lab": {"addons": ["voicebox"]}}, "voicebox": {}}) == [])
check("validate: listed on a kcluster is an error, since it only runs with podman on a node",
      any("not in a kcluster" in e for e in errors({"kclusters": {"c1": {"addons": ["voicebox"]}}, "voicebox": {}})))
check("PLUGIN: a podman container on a node, no Kubernetes", set(vb.PLUGIN["targets"]) == {"vm", "baremetal"}
      and vb.PLUGIN["layers"] == ["standalone-container"])

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all voicebox checks passed")
