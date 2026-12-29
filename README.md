<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="media/brand/lockup-horizontal-dark.svg">
    <img src="media/brand/lockup-horizontal-light.svg" alt="lab-in-a-box" width="420">
  </picture>
</p>

[![CI](https://github.com/SUSE-Technical-Marketing/lab-in-a-box/actions/workflows/ci.yml/badge.svg)](https://github.com/SUSE-Technical-Marketing/lab-in-a-box/actions/workflows/ci.yml)
![License](https://img.shields.io/badge/license-GPLv3-12a99d.svg)
![Python](https://img.shields.io/badge/python-3.11-1f2f4a.svg)

**lab-in-a-box** builds complete labs from a single JSON or YAML file: the VMs, DNS, Kubernetes clusters and add-ons you describe. The VMs can run on your own KVM hosts, on Harvester, or on any of eight public clouds, and the same file works across them.

**[→ Try lab-builder online](https://rmahique.github.io/lab-in-a-box/lab-builder/)** (fully static, no backend required)

Documentation: https://rmahique.github.io/lab-in-a-box/

## Why lab-in-a-box?

- **One file, one command.** Describe VMs, Kubernetes clusters (RKE2 or K3s) and add-ons declaratively. `setup_lab.py` builds them in dependency order, without you running `virt-install` or Ansible by hand.
- **Home lab or cloud, same definition.** Lab VMs run on KVM hosts you own, on Harvester HCI, or on AWS, Google Cloud, Alibaba Cloud, Hetzner, Scaleway, UpCloud, OVHcloud or Exoscale. Labs can span several KVM hosts, and a single lab can mix clouds and sites through a [cross-cloud WireGuard overlay](https://rmahique.github.io/lab-in-a-box/how-it-works.html#cross-cloud-wireguard-overlay).
- **Addresses are optional.** Leave `myip` and `mymac` out and the run allocates them from the network the lab already describes (`mygw`, `mymask`), the same address every time for a given node name, so a definition with no addresses in it runs anywhere.
- **Ready-made labs to start from.** `setup_lab.py --list-examples` lists the example labs this installation offers — the ones it ships plus your own, dropped into `EXAMPLE_LABS_DIR` — and the web UI offers the same set. `setup_lab.py --example <name>` builds one straight away, with no lab file of your own, and `destroy_lab.py --example <name>` takes it down again.
- **<!-- addon-count -->114 ready-made add-ons.** Rancher, Longhorn, NeuVector, Harbor, Keycloak, Jenkins, Argo CD, Fleet, SUSE Multi-Linux Manager/Uyuni, Nextcloud and more, plus intentionally vulnerable demo apps for security training.
- **A web UI that follows the code.** [lab-builder](https://rmahique.github.io/lab-in-a-box/#web-ui-lab-builder) renders each form from the add-on's own schema, so a new field in a script shows up in the UI with no front-end change.
- **Pluggable provisioning.** Ignition and Combustion for SLE Micro, cloud-init for openSUSE and Ubuntu, `virt-customize` for legacy images, or a scripted install from an installer ISO (AutoYaST, Kickstart, Preseed or AutoInstall).
- **Stop a cloud lab instead of paying for it.** `vm_power.py <lab.json> stop` powers a lab's VMs down without destroying them, in the lab's own order, and `start` brings them back and re-registers their DNS. The supporting VMs a lab brings up for itself (each site's DNS and overlay VM) are shared by every lab on the same cloud account, so a stop leaves them running unless you pass `--with-infra`. Each backend says what stopping does to its bill, which on some providers is nothing. `static_ip: "true"` reserves a node's public address with the provider so a stop and start hands back the same one, and `reconcile_lab.py` registers a lab again when a node was restarted outside this project's own tooling. `lab_watch.py` does that on a timer the installer enables, over every lab this automation node has deployed, and also drops a node somebody deleted at the provider from the register of deployed labs.
- **Know what a cloud lab costs before you create it.** `estimate_lab_cost.py <lab.json>` (the same as `check_lab.py --cost`) estimates every cloud node from its provider's own list prices (the bill may differ): compute, disk and public address per hour, then the lab's total per hour, per day and per month, one total per currency. `setup_lab.py` prints the same estimate before it creates anything, and the lab builder shows it when a logged-in Validate passes. A price a provider does not give is listed as unknown, never assumed. See [What a lab costs on a cloud](https://rmahique.github.io/lab-in-a-box/how-it-works.html#what-a-lab-costs).
- **Man pages that cannot go stale.** Every installed command gets a man page, generated from its own `--help` by `build_man_pages.py` when the automation node is installed: `man setup_lab.py`, `man 8 lab-builder-helper`, `apropos lab-in-a-box`. There is no second copy of the documentation to keep current.
- **Credentials kept out of the lab file.** Cloud and service credentials can live in per-account encrypted files (Argon2id key derivation, then AES-256-GCM and ChaCha20-Poly1305 in cascade).
- **Containerized tests.** Every check runs in a disposable podman container, and a pre-commit hook runs the relevant ones.

---

## Table of Contents

- [Architecture](https://rmahique.github.io/lab-in-a-box/architecture.html)
- [How it works](https://rmahique.github.io/lab-in-a-box/how-it-works.html)
- [Quick Start](https://rmahique.github.io/lab-in-a-box/quick-start.html)
- [Web UI (lab-builder)](https://rmahique.github.io/lab-in-a-box/#web-ui-lab-builder)
- [Lab definition format](https://rmahique.github.io/lab-in-a-box/lab-definition-format.html)
- [Examples](https://rmahique.github.io/lab-in-a-box/examples.html)
- [Step-by-Step Walkthroughs](https://rmahique.github.io/lab-in-a-box/step-by-step-walkthroughs.html)
- [Available commands](https://rmahique.github.io/lab-in-a-box/available-commands.html)
- [Available addons](https://rmahique.github.io/lab-in-a-box/available-addons.html)
- [Configuration reference](https://rmahique.github.io/lab-in-a-box/configuration-reference.html)
- [Testing](https://rmahique.github.io/lab-in-a-box/contributing.html#testing)
- [Contributing / Developer setup](https://rmahique.github.io/lab-in-a-box/contributing.html#contributing--developer-setup)
- [Author](#author)

Translations: [Español](https://rmahique.github.io/lab-in-a-box/es/) · [Deutsch](https://rmahique.github.io/lab-in-a-box/de/) · [Français](https://rmahique.github.io/lab-in-a-box/fr/) · [Português (Brasil)](https://rmahique.github.io/lab-in-a-box/pt-BR/) · [日本語](https://rmahique.github.io/lab-in-a-box/ja/) · [简体中文](https://rmahique.github.io/lab-in-a-box/zh-CN/) · [العربية](https://rmahique.github.io/lab-in-a-box/ar/)

## Repository layout

- `docs/src/` — the documentation sources (HTML fragments)
- `docs/` — the generated site (GitHub Pages). Rebuild with `python3 docs/build_docs.py`; `python3 docs/translate.py`
  lists the texts each translation lacks after a change to the English sources (see CONTRIBUTING.md, Documentation)
- `scripts/`, `libs/`, `webui/`, `templates/` — the code
- `tests/` — the containerized test suite (`tests/run_tests.sh`)

Contributing and security: see `CONTRIBUTING.md` and `SECURITY.md`.

## Author

Raul Mahiques — [github.com/rmahique](https://github.com/rmahique)
