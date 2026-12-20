#!/usr/bin/env python3
# Part of lab-in-a-box — migration of configuration files across breaking schema versions.
# Author/s: Raul Mahiques
# License: GPLv3
"""
libs/migrations.py: the steps that move a configuration file across a breaking schema version, and applying them.

MIGRATIONS maps a step name to a function step(data) -> list of the changes it made, as sentences ([] when there is
nothing to change). schemas/compatibility.json's breaking versions name these steps. `data` is the parsed file: a dict
for a lab definition, harvester-cluster.json or a credentials file, a list of lines for a shell configuration file.
A step changes `data` in place and only what is still in its old form, so a second run changes nothing.

A file records the versions it was written for: a lab definition in its top-level "schema_versions" object
({"lab": "1.0", "addon:<name>": "M.m", ...}), a shell configuration file in its "# Schema version:" line, a JSON or
YAML configuration file in its "schema_version" key. A schema the file does not record counts as version 1.0.
"""

import copy
import json
import re
from pathlib import Path

import apps
import primary
from lab_creation import warn

_INSTALLED_COMPATIBILITY = Path("/usr/share/lab_creation/schemas/compatibility.json")
_REPO_COMPATIBILITY = Path(__file__).resolve().parents[1] / "schemas" / "compatibility.json"
_VERSION_LINE = re.compile(r"^# Schema version:\s*(\S+)\s*$")
LAB_VERSIONS_KEY = "schema_versions"

RANCHER_STABLE_URL = "https://releases.rancher.com/server-charts/stable"


def _rancher_configs(definition: dict) -> list:
    """(config, inherited) for the "rancher" section and each addons[] override of it, inherited being the section."""
    section = definition.get("rancher") if isinstance(definition.get("rancher"), dict) else {}
    out = [(section, {})] if "rancher" in definition else []
    for owner in list((definition.get("kclusters") or {}).values()) + list((definition.get("nodes") or {}).values()):
        for entry in (owner or {}).get("addons") or []:
            if isinstance(entry, dict) and isinstance(entry.get("rancher"), dict):
                out.append((entry["rancher"], section))
    return out


def linkerd_2_0(definition: dict) -> list:
    """
    addon:linkerd 2.0: the charts come from the edge channel (alias linkerd-edge, https://helm.linkerd.io/edge). Removes
    linkerd_repo_url and linkerd_rel where they name the stable channel, and a linkerd_version that is no edge chart
    version (YYYY.MM.N).
    """
    changes = []
    for cfg in _section_configs(definition, "linkerd"):
        if "helm.linkerd.io/stable" in str(cfg.get("linkerd_repo_url", "")):
            changes.append("linkerd_repo_url removed (stable channel; linkerd now installs from the edge channel)")
            del cfg["linkerd_repo_url"]
        if cfg.get("linkerd_rel") == "linkerd":
            changes.append("linkerd_rel removed (the edge repo is added as linkerd-edge)")
            del cfg["linkerd_rel"]
        if cfg.get("linkerd_version") and not re.match(r"^20[0-9]{2}\.", str(cfg["linkerd_version"])):
            changes.append("linkerd_version '{}' removed (not an edge chart version)".format(cfg.pop("linkerd_version")))
    return changes


def postgresql_2_0(definition: dict) -> list:
    """addon:postgresql 2.0: Kubernetes mode runs the SUSE postgres image instead of the Bitnami chart; removes
    postgresql_rel, postgresql_repo_url and postgresql_version (a Bitnami chart version)."""
    return _drop_keys(definition, "postgresql", ("postgresql_rel", "postgresql_repo_url", "postgresql_version"),
                      "Kubernetes mode runs registry.suse.com/suse/postgres:<postgresql_pg_version>")


def rancher_2_0(definition: dict) -> list:
    """
    addon:rancher 2.0: an unset rancher_repo_url selects Rancher Prime instead of the stable repo, and an unset
    rancher_helm_chart is rancher-prime/rancher instead of none. Where rancher_rel is set, sets rancher_repo_url to
    the stable repo and rancher_helm_chart to <rancher_rel>/rancher when they are unset.
    """
    changes = []
    for cfg, inherited in _rancher_configs(definition):
        effective = dict(inherited, **cfg)
        if not effective.get("rancher_rel"):
            continue
        if not effective.get("rancher_repo_url"):
            cfg["rancher_repo_url"] = RANCHER_STABLE_URL
            changes.append("rancher_repo_url set to {}".format(RANCHER_STABLE_URL))
        if not effective.get("rancher_helm_chart"):
            cfg["rancher_helm_chart"] = "{}/rancher".format(effective["rancher_rel"])
            changes.append("rancher_helm_chart set to {}".format(cfg["rancher_helm_chart"]))
    return changes


def _section_configs(definition: dict, name: str) -> list:
    """The "<name>" section and each addons[] override of it."""
    out = [definition[name]] if isinstance(definition.get(name), dict) else []
    for owner in list((definition.get("kclusters") or {}).values()) + list((definition.get("nodes") or {}).values()):
        for entry in (owner or {}).get("addons") or []:
            if isinstance(entry, dict) and isinstance(entry.get(name), dict):
                out.append(entry[name])
    return out


def _drop_keys(definition: dict, name: str, keys: tuple, reason: str) -> list:
    """Remove `keys` from the "<name>" section and its addons[] overrides; one change line per removed key."""
    changes = []
    for cfg in _section_configs(definition, name):
        for key in keys:
            if key in cfg:
                del cfg[key]
                changes.append("{} removed ({})".format(key, reason))
    return changes


def appcollection_2_0(definition: dict) -> list:
    """addon:appcollection 2.0: charts come from the OCI registry appcollection_registry; removes appcollection_rel and
    appcollection_repo_url."""
    return _drop_keys(definition, "appcollection", ("appcollection_rel", "appcollection_repo_url"),
                      "charts come from appcollection_registry")


def appcollection_3_0(definition: dict) -> list:
    """
    addon:appcollection 3.0: by default now requires Rancher on the same kcluster, and automatically registers
    the Collection as a Rancher ClusterRepo (appcollection_standalone opts out of both — the pre-3.0, Helm-CLI-only
    behavior). For every kcluster (or the old single "cluster" format) that lists "appcollection" in its own
    addons[] WITHOUT also listing "rancher" there, sets appcollection_standalone to "true" on that addon's own
    entry — creating a {"appcollection": {...}} override out of a plain "appcollection" string entry if needed —
    so an existing lab using appcollection without Rancher keeps behaving exactly as it did before. A
    kcluster/cluster that already lists both addons is left alone: it now also gets the ClusterRepo registration,
    which is the intended behavior change for that case, not something this migration needs to touch.
    """
    changes = []
    owners = []
    if isinstance(definition.get("kclusters"), dict):
        owners = [("kcluster '{}'".format(name), cfg) for name, cfg in definition["kclusters"].items()]
    elif isinstance(definition.get("cluster"), dict):
        # Old single-cluster format: the addons[] list lives at the top level, not inside "cluster" itself.
        owners = [("the lab's cluster", definition)]

    for label, owner in owners:
        entries = owner.get("addons") or []
        names = [apps.addon_entry_name(e) for e in entries]
        if "appcollection" not in names or "rancher" in names:
            continue
        idx = names.index("appcollection")
        entry = entries[idx]
        if isinstance(entry, dict):
            entry["appcollection"].setdefault("appcollection_standalone", "true")
        else:
            entries[idx] = {"appcollection": {"appcollection_standalone": "true"}}
        changes.append("{}: appcollection_standalone set to \"true\" (no 'rancher' addon on this same "
                       "kcluster — preserves the pre-3.0 Helm-CLI-only behavior)".format(label))
    return changes


def keycloak_2_0(definition: dict) -> list:
    """
    addon:keycloak 2.0: the chart is codecentric/keycloakx instead of bitnami/keycloak. Removes keycloak_rel and
    keycloak_repo_url where they name Bitnami, and keycloak_version there (a Bitnami chart version).
    """
    changes = []
    for cfg in _section_configs(definition, "keycloak"):
        if cfg.get("keycloak_rel") == "bitnami" or "bitnami" in str(cfg.get("keycloak_repo_url", "")):
            for key in ("keycloak_rel", "keycloak_repo_url", "keycloak_version"):
                if key in cfg:
                    del cfg[key]
                    changes.append("{} removed (Bitnami chart; keycloak now installs codecentric/keycloakx)".format(key))
    return changes


def complianceascode_2_0(definition: dict) -> list:
    """
    addon:complianceascode 2.0: installs Rancher's compliance operator (rancher-compliance / rancher-cis-benchmark) from
    https://charts.rancher.io instead of the ComplianceAsCode operator. Removes complianceascode_ns (the namespace is the
    chart's own), the old repo keys and version, and a complianceascode_profile that is no ClusterScanProfile name.
    """
    changes = _drop_keys(definition, "complianceascode", ("complianceascode_ns",), "the namespace is the chart's own")
    for cfg in _section_configs(definition, "complianceascode"):
        if cfg.get("complianceascode_rel") == "compliance-operator":
            changes.append("complianceascode_rel removed (Rancher's repo is added as rancher-charts)")
            del cfg["complianceascode_rel"]
        if "openshift.github.io" in str(cfg.get("complianceascode_repo_url", "")):
            changes.append("complianceascode_repo_url removed (charts come from https://charts.rancher.io)")
            del cfg["complianceascode_repo_url"]
        if cfg.get("complianceascode_version") and "+up" not in str(cfg["complianceascode_version"]):
            changes.append("complianceascode_version '{}' removed (not a Rancher chart version)".format(
                cfg.pop("complianceascode_version")))
        if cfg.get("complianceascode_profile") and not str(cfg["complianceascode_profile"]).endswith("-profile"):
            changes.append("complianceascode_profile '{}' removed (the operator's default profile is used)".format(
                cfg.pop("complianceascode_profile")))
    return changes


def kagent_2_0(definition: dict) -> list:
    """addon:kagent 2.0: the charts come from the OCI registry kagent_registry; removes kagent_rel and kagent_repo_url."""
    return _drop_keys(definition, "kagent", ("kagent_rel", "kagent_repo_url"), "kagent installs from kagent_registry")


def kubectl_apply_2_0(definition: dict) -> list:
    """
    addon:kubectl_apply 2.0: the schema marks kubectl_apply_manifests as required, which the add-on's own validation
    already demands. Changes nothing: a lab without the list has no manifest this step could name.
    """
    return []


def _litellm_2_0(name: str):
    def step(definition: dict) -> list:
        return _drop_keys(definition, name, ("{}_rel".format(name), "{}_repo_url".format(name)),
                          "the proxy installs from {}_chart".format(name))
    step.__doc__ = ("addon:{0} 2.0: the LiteLLM proxy installs from the OCI chart {0}_chart; removes {0}_rel and "
                    "{0}_repo_url.".format(name))
    return step


def trento_2_0(definition: dict) -> list:
    """
    addon:trento 2.0: installs from the OCI chart trento_chart, removing trento_rel and trento_repo_url. trento_admin is
    the admin user name; an e-mail address there (the 1.x default was admin@lab.local) is removed.
    """
    changes = _drop_keys(definition, "trento", ("trento_rel", "trento_repo_url"), "Trento installs from trento_chart")
    for cfg in _section_configs(definition, "trento"):
        if "@" in str(cfg.get("trento_admin", "")):
            changes.append("trento_admin '{}' removed (it is now the admin user name, default admin)".format(cfg.pop("trento_admin")))
    return changes


def open_ports_2_0(definition: dict) -> list:
    """
    lab 2.0: open_ports and aws_open_ports (common and per-node) are lists of ports, as every backend reads them. A
    string becomes a list, one item per port, so "443 69/udp" and "443,69/udp" both become ["443", "69/udp"].
    """
    changes = []
    owners = [("common", definition.get("common"))]
    owners += [("nodes." + name, cfg) for name, cfg in (definition.get("nodes") or {}).items()]
    for where, cfg in owners:
        if not isinstance(cfg, dict):
            continue
        for key in ("open_ports", "aws_open_ports"):
            value = cfg.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            ports = [port for port in re.split(r"[,\s]+", value.strip()) if port]
            cfg[key] = ports
            changes.append("{}.{}: \"{}\" -> {}".format(where, key, value, json.dumps(ports)))
    return changes


# (old key, new key) of lab 3.0's renames, applied in this order. ISO_URL comes after ISO_IMAGE because a download URL
# replaces the image name it was downloaded under: SOURCE_IMAGE holds the URL itself from 3.0 on.
_LAB_3_0_RENAMES = (("INSTALL_RKE2_TYPE", "KUBERNETES_NODE_TYPE"), ("ISO_IMAGE", "SOURCE_IMAGE"),
                    ("ISO_URL", "SOURCE_IMAGE"), ("ISO_SHA256", "SOURCE_SHA256"), ("ISO_SHA256_URL", "SOURCE_SHA256"))


def lab_3_0(definition: dict) -> list:
    """
    lab 3.0: INSTALL_RKE2_TYPE, ISO_IMAGE, ISO_URL, ISO_SHA256 and ISO_SHA256_URL are gone, in common and in every
    node. Each value moves to its successor (KUBERNETES_NODE_TYPE, SOURCE_IMAGE, SOURCE_SHA256) unless the successor
    is already set, which is the value the section was already using; ISO_URL replaces a SOURCE_IMAGE that is not a
    URL itself, since that name was only the file the URL was downloaded to.
    """
    changes = []
    owners = [("common", definition.get("common"))]
    for section in ("nodes", "disabled_nodes"):
        owners += [(section + "." + name, cfg) for name, cfg in (definition.get(section) or {}).items()]
    for where, cfg in owners:
        if not isinstance(cfg, dict):
            continue
        for old, new in _LAB_3_0_RENAMES:
            if old not in cfg:
                continue
            value = cfg.pop(old)
            current = str(cfg.get(new) or "")
            replaces = old == "ISO_URL" and not re.match(r"^(https?|ftp|file)://", current)
            if value not in (None, "") and (not current or replaces):
                cfg[new] = value
                changes.append("{}: {} renamed to {}{}".format(where, old, new, (
                    " (replacing '{}': the image is now stored under the URL's own file name)".format(current)
                    if replaces and current else "")))
            else:
                changes.append("{}: {} dropped, {} already set".format(where, old, new))
    return changes



def lab_4_0(definition: dict) -> list:
    """
    lab 4.0: the clu_type "kubeadm" is now "vanilla". The cluster it builds is unchanged, upstream Kubernetes built
    with kubeadm; only the name of the type is different, so every kcluster naming the old value is rewritten to the
    new one. A legacy single-cluster "cluster" section is rewritten the same way.
    """
    changes = []
    owners = [("kclusters." + name, cfg) for name, cfg in (definition.get("kclusters") or {}).items()]
    if isinstance(definition.get("cluster"), dict):
        owners.append(("cluster", definition["cluster"]))
    for where, cfg in owners:
        if not isinstance(cfg, dict) or str(cfg.get("clu_type") or "").strip().lower() != "kubeadm":
            continue
        cfg["clu_type"] = "vanilla"
        changes.append("{}: clu_type \"kubeadm\" renamed to \"vanilla\"".format(where))
    return changes

def _port_list(value) -> list:
    """`value` as a list of port strings: a list as it is, a string split on commas and blanks, anything else []."""
    if isinstance(value, str):
        return [port for port in re.split(r"[,\s]+", value.strip()) if port]
    return [str(port) for port in value] if isinstance(value, list) else []


def lab_5_0(definition: dict) -> list:
    """
    lab 5.0: aws_open_ports is gone, in common and in every node: open_ports is the one list of ports a node opens,
    on every target. A section's aws_open_ports is appended to its open_ports, without repeating a port. A node that
    names only one of the two took the other from common, so its open_ports is written out with both, which keeps
    the ports it opens exactly as they were.
    """
    keys = ("open_ports", "aws_open_ports")
    changes = []
    common = definition.get("common") if isinstance(definition.get("common"), dict) else {}
    inherited = {key: _port_list(common.get(key)) for key in keys}
    owners = [("common", common)]
    for section in ("nodes", "disabled_nodes"):
        owners += [(section + "." + name, cfg) for name, cfg in (definition.get(section) or {}).items()]
    for where, cfg in owners:
        if not isinstance(cfg, dict) or not any(key in cfg for key in keys):
            continue
        ports = []
        for key in keys:
            for port in (_port_list(cfg[key]) if key in cfg else inherited[key]):
                if port not in ports:
                    ports.append(port)
        renamed = "aws_open_ports" in cfg
        if not renamed and ports == _port_list(cfg.get("open_ports")):
            continue
        cfg.pop("aws_open_ports", None)
        if ports or "open_ports" in cfg:
            cfg["open_ports"] = ports
        changes.append("{}: {} open_ports {}".format(
            where, "aws_open_ports merged into" if renamed else "common's aws_open_ports added to", json.dumps(ports)))
    return changes


def lab_6_0(definition: dict) -> list:
    """
    lab 6.0: aws_nested_virtualization is now nested_virtualization, in common and in every node, and every target
    reads it. The value moves to the new name unless that is already set.
    """
    changes = []
    owners = [("common", definition.get("common"))]
    for section in ("nodes", "disabled_nodes"):
        owners += [(section + "." + name, cfg) for name, cfg in (definition.get(section) or {}).items()]
    for where, cfg in owners:
        if not isinstance(cfg, dict) or "aws_nested_virtualization" not in cfg:
            continue
        value = cfg.pop("aws_nested_virtualization")
        if "nested_virtualization" in cfg:
            changes.append("{}: aws_nested_virtualization dropped, nested_virtualization already set".format(where))
            continue
        cfg["nested_virtualization"] = value
        changes.append("{}: aws_nested_virtualization renamed to nested_virtualization".format(where))
    return changes


def lab_7_0(definition: dict) -> list:
    """
    lab 7.0: a node's kvm_host is now its location, which every target reads (libs/locations.py). The value moves
    unchanged, since a location that is no label of the locations file is a KVM host's own name; a location already
    set wins.
    """
    changes = []
    for section in ("nodes", "disabled_nodes"):
        for name, cfg in (definition.get(section) or {}).items():
            if not isinstance(cfg, dict) or "kvm_host" not in cfg:
                continue
            value = cfg.pop("kvm_host")
            where = "{}.{}".format(section, name)
            if cfg.get("location") or not value:
                changes.append("{}: kvm_host dropped{}".format(
                    where, ", location already set" if cfg.get("location") else ""))
                continue
            cfg["location"] = value
            changes.append("{}: kvm_host renamed to location".format(where))
    return changes


def harvester_cluster_2_0(cluster: dict) -> list:
    """config:harvester-cluster.json 2.0: management_interface is gone; the installer finds the interface by MAC."""
    if "management_interface" not in cluster:
        return []
    del cluster["management_interface"]
    return ["management_interface removed (the management interface is now found by each node's MAC)"]


def _rename_keys(name: str, version: str, renames: dict, reason: str):
    """
    The step that renames, in the "<name>" section and its addons[] overrides, each key of `renames` to its value.
    A lab that already sets the new name keeps that value and loses the old key.
    """
    def step(definition: dict) -> list:
        changes = []
        for cfg in _section_configs(definition, name):
            for old, new in renames.items():
                if old not in cfg:
                    continue
                value = cfg.pop(old)
                if new in cfg:
                    changes.append("{}: {} removed, {} is already set".format(name, old, new))
                else:
                    cfg[new] = value
                    changes.append("{}: {} renamed to {} ({})".format(name, old, new, reason))
        return changes

    step.__doc__ = "addon:{} {}: renames {} ({}).".format(
        name, version, ", ".join("{} to {}".format(o, n) for o, n in renames.items()), reason)
    return step


def _appcollection_names(name: str, version: str, prefix: str):
    """The step that gives an add-on's Application Collection credential fields the credential file's own names."""
    return _rename_keys(name, version, {"{}_appcollection_{}".format(prefix, s): "appcollection_{}".format(s)
                                        for s in ("user", "password", "account")},
                        "a credential field carries the credential file's own name")


def _scc_names(name: str, version: str, prefix: str, scc=("user", "password", "regcode", "account"),
               vhm=("account", "access_key_id", "secret_access_key")):
    """The step that gives an add-on's SCC (and vhm_aws) credential fields the credential file's own names."""
    renames = {"{}_scc_{}".format(prefix, s): "scc_{}".format(s) for s in scc}
    renames.update({"{}_vhm_aws_{}".format(prefix, s): "vhm_aws_{}".format(s) for s in vhm})
    return _rename_keys(name, version, renames, "a credential field carries the credential file's own name")


def _internal_secret_2_0(name: str):
    """
    The step for an add-on whose secrets are its own (an admin password, a key its clients send): they are set in
    the lab or generated, never read from the credential store, which holds external accounts only. Drops
    <name>_account.
    """
    def step(definition: dict) -> list:
        return _drop_keys(definition, name, ("{}_account".format(name),),
                          "{}'s own secrets are set in the lab or generated, not read from the credential "
                          "store".format(name))

    step.__doc__ = "addon:{0} 2.0: {0}_account removed; its secrets are set in the lab or generated.".format(name)
    return step


def credentials_2_0(data: dict) -> list:
    """
    config:credentials 2.0: the store holds external accounts only. A "hermes" file loses hermes_dashboard_password,
    the lab's own dashboard password; a "ds389" or "searxng" file is no longer read by anything.
    """
    kind = str(data.get("credential_kind") or "")
    if kind == "hermes" and "hermes_dashboard_password" in data:
        del data["hermes_dashboard_password"]
        return ["hermes_dashboard_password removed: the dashboard password is set in the lab or generated"]
    if kind in ("ds389", "searxng"):
        return ["a '{}' credential is no longer read: that add-on's own secrets are set in the lab or generated, "
                "so this file can be deleted".format(kind)]
    return []


def hermes_2_0(definition: dict) -> list:
    """
    addon:hermes 2.0: the LLM key and the Telegram token are credentials of their own services. hermes_llm_api_key
    becomes <provider>_api_key for the section's hermes_llm_provider (default openrouter), hermes_telegram_token becomes
    telegram_token, and hermes_account is dropped: the "hermes" credential file it named held both services' keys.
    """
    main = definition.get("hermes") if isinstance(definition.get("hermes"), dict) else {}
    changes = []
    for cfg in _section_configs(definition, "hermes"):
        provider = str(cfg.get("hermes_llm_provider") or main.get("hermes_llm_provider") or "openrouter")
        for old, new in (("hermes_llm_api_key", "{}_api_key".format(provider)),
                         ("hermes_telegram_token", "telegram_token")):
            if old in cfg:
                value = cfg.pop(old)
                cfg.setdefault(new, value)
                changes.append("hermes: {} renamed to {}".format(old, new))
        if "hermes_account" in cfg:
            del cfg["hermes_account"]
            changes.append("hermes: hermes_account removed; store the keys as a '{}' and a 'telegram' credential, "
                           "found on their own or named with {}_account and telegram_account".format(provider, provider))
    return changes


def kagent_3_0(definition: dict) -> list:
    """
    addon:kagent 3.0: the provider's API key is a credential of that provider's own: kagent_api_key becomes
    <kind>_api_key for the section's kagent_provider (default openAI): openai, anthropic, gemini or azure_openai.
    """
    kinds = {"openAI": "openai", "anthropic": "anthropic", "gemini": "gemini", "azureOpenAI": "azure_openai"}
    main = definition.get("kagent") if isinstance(definition.get("kagent"), dict) else {}
    changes = []
    for cfg in _section_configs(definition, "kagent"):
        if "kagent_api_key" not in cfg:
            continue
        provider = str(cfg.get("kagent_provider") or main.get("kagent_provider") or "openAI")
        value = cfg.pop("kagent_api_key")
        if provider in kinds:
            new = "{}_api_key".format(kinds[provider])
            cfg.setdefault(new, value)
            changes.append("kagent: kagent_api_key renamed to {}".format(new))
        else:
            changes.append("kagent: kagent_api_key removed; provider {} takes no key".format(provider))
    return changes


def credentials_3_0(data: dict) -> list:
    """config:credentials 3.0: the "hermes" kind is gone; its two keys belong to the LLM provider and to Telegram."""
    if str(data.get("credential_kind") or "") != "hermes":
        return []
    return ["a 'hermes' credential is no longer read: store hermes_llm_api_key as <provider>_api_key in a credential "
            "of that provider's kind (openrouter, openai or anthropic), and hermes_telegram_token as telegram_token "
            "in a 'telegram' credential"]


def _appcollection_default_2_0(name: str, prefix: str = ""):
    """
    The step for an add-on whose chart now comes from the SUSE Application Collection by default. It writes
    "<name>_source": "upstream" into a lab that uses the add-on without saying where its chart comes from, which is
    what that lab meant: the project's own chart, needing no Application Collection account. A lab that already
    names a source keeps it. The section is created when the lab uses the add-on with no section of its own,
    because leaving it absent is what would silently move it to the Collection.
    """
    key = "{}_source".format(prefix or name)

    def step(definition: dict) -> list:
        used = isinstance(definition.get(name), dict)
        for owner in list((definition.get("kclusters") or {}).values()) + list((definition.get("nodes") or {}).values()):
            for entry in (owner or {}).get("addons") or []:
                if apps.addon_entry_name(entry) == name:
                    used = True
        if not used:
            return []
        section = definition.get(name)
        if not isinstance(section, dict):
            section = {}
            definition[name] = section
        if key in section:
            return []
        section[key] = "upstream"
        return ["{}: {} set to \"upstream\", the chart this lab was written against".format(name, key)]

    step.__doc__ = ("addon:{0} 2.0: the chart comes from the SUSE Application Collection unless {0}_source says "
                    "otherwise; writes {0}_source \"upstream\" into a lab that relied on the old default.".format(name))
    return step


MIGRATIONS = {
    "anthropic_2_0": _litellm_2_0("anthropic"),
    "anthropic_tools_2_0": _rename_keys("anthropic_tools", "2.0", {"anthropic_tools_api_key": "anthropic_api_key",
                                                            "anthropic_tools_oauth_token": "anthropic_oauth_token",
                                                            "anthropic_tools_anthropic_account": "anthropic_account"},
                                        "a credential field carries the credential file's own name"),
    "appcollection_2_0": appcollection_2_0,
    "appcollection_3_0": appcollection_3_0,
    "argocd_2_0": _appcollection_default_2_0("argocd"),
    "argocd_3_0": _appcollection_names("argocd", "3.0", "argocd"),
    "complianceascode_2_0": complianceascode_2_0,
    "coredns_2_0": _appcollection_default_2_0("coredns"),
    "coredns_3_0": _appcollection_names("coredns", "3.0", "coredns"),
    "credentials_2_0": credentials_2_0,
    "credentials_3_0": credentials_3_0,
    "ds389_2_0": _internal_secret_2_0("ds389"),
    "fluentd_2_0": _appcollection_default_2_0("fluentd"),
    "fluentd_3_0": _appcollection_names("fluentd", "3.0", "fluentd"),
    "gemini_2_0": _litellm_2_0("gemini"),
    "gitlab_2_0": _internal_secret_2_0("gitlab"),
    "harbor_2_0": _appcollection_default_2_0("harbor"),
    "harbor_3_0": _appcollection_names("harbor", "3.0", "harbor"),
    "harvester_cluster_2_0": harvester_cluster_2_0,
    "hermes_2_0": hermes_2_0,
    "huggingface_2_0": _rename_keys("huggingface", "2.0", {"huggingface_api_key": "huggingface_token"},
                                    "a Hugging Face token has one name, the 'huggingface' credential's own"),
    "kagent_2_0": kagent_2_0,
    "kagent_3_0": kagent_3_0,
    "keycloak_2_0": keycloak_2_0,
    "kimi_2_0": _litellm_2_0("kimi"),
    "kubectl_apply_2_0": kubectl_apply_2_0,
    "lab_3_0": lab_3_0,
    "lab_4_0": lab_4_0,
    "lab_5_0": lab_5_0,
    "lab_6_0": lab_6_0,
    "lab_7_0": lab_7_0,
    "linkerd_2_0": linkerd_2_0,
    "longhorn_2_0": _appcollection_default_2_0("longhorn", "lh"),
    "longhorn_3_0": _appcollection_names("longhorn", "3.0", "lh"),
    "milvus_2_0": _appcollection_default_2_0("milvus"),
    "milvus_3_0": _appcollection_names("milvus", "3.0", "milvus"),
    "nextcloud_2_0": _internal_secret_2_0("nextcloud"),
    "ollama_2_0": _appcollection_default_2_0("ollama"),
    "ollama_3_0": _appcollection_names("ollama", "3.0", "ollama"),
    "open_ports_2_0": open_ports_2_0,
    "open_webui_2_0": _appcollection_default_2_0("open_webui"),
    "open_webui_3_0": _appcollection_names("open_webui", "3.0", "open_webui"),
    "openai_2_0": _litellm_2_0("openai"),
    "openshell_2_0": _appcollection_names("openshell", "2.0", "openshell"),
    "postgresql_2_0": postgresql_2_0,
    "rancher_2_0": rancher_2_0,
    "seafile_2_0": _internal_secret_2_0("seafile"),
    "searxng_2_0": _internal_secret_2_0("searxng"),
    "smlm_2_0": _scc_names("smlm", "2.0", "smlm"),
    "smlm_proxy_2_0": _scc_names("smlm_proxy", "2.0", "smlm_proxy", scc=("user", "password"), vhm=()),
    "suse_ai_2_0": _rename_keys("suse_ai", "2.0", {"suse_ai_registry_{}".format(s): "appcollection_{}".format(s)
                                                   for s in ("user", "password", "account")},
                                "a credential field carries the credential file's own name"),
    "suse_ai_3_0": _rename_keys("suse_ai", "3.0", {"suse_ai_scc_account": "scc_account", "suse_ai_regcode": "scc_regcode"},
                                "a credential field carries the credential file's own name"),
    "traefik_2_0": _appcollection_default_2_0("traefik"),
    "traefik_3_0": _appcollection_names("traefik", "3.0", "traefik"),
    "trento_2_0": trento_2_0,
    "uyuni_2_0": _scc_names("uyuni", "2.0", "uyuni", scc=("user", "password", "account")),
    "vllm_2_0": _appcollection_names("vllm", "2.0", "vllm"),
    "vllm_3_0": _rename_keys("vllm", "3.0", {"vllm_hf_token": "huggingface_token", "vllm_hf_token_account": "huggingface_account"},
                             "a credential field carries the credential file's own name"),
    "voicestudio_2_0": _internal_secret_2_0("voicestudio"),
}


def load_record(path: Path = None) -> dict:
    """Schema name -> its entries in schemas/compatibility.json (the repository's, else the installed one)."""
    if path is None:
        path = _REPO_COMPATIBILITY if _REPO_COMPATIBILITY.is_file() else _INSTALLED_COMPATIBILITY
    return json.loads(Path(path).read_text())["schemas"]


def _version_key(version: str) -> tuple:
    return tuple(int(p) for p in version.split("."))


# The lab definition's own sections, which schemas_of() must not mistake for add-on sections: every one of them is
# a mapping at the top level of a lab file, exactly as an add-on's own configuration section is.
_BASE_SECTIONS = {"common", "nodes", "disabled_nodes", "kclusters", "cluster", "pxe"}


def schemas_of(kind: str, data) -> list:
    """The schema names file `data` of kind `kind` ("lab" or a config:<file> schema name) is written against."""
    if kind != "lab":
        return [kind]
    names = set(apps.collect_addon_names(data)) | {k for k in data if isinstance(data.get(k), dict)}
    return ["lab"] + sorted("addon:" + n for n in names - _BASE_SECTIONS - {LAB_VERSIONS_KEY})


def recorded_versions(kind: str, data) -> dict:
    """Schema name -> the version file `data` of kind `kind` records for it; schemas it does not record are left out."""
    if kind == "lab":
        return dict(data.get(LAB_VERSIONS_KEY) or {})
    if isinstance(data, list):
        found = next((m.group(1) for m in map(_VERSION_LINE.match, data) if m), None)
        return {kind: found} if found else {}
    return {kind: data["schema_version"]} if data.get("schema_version") else {}


def pending(kind: str, data, record: dict) -> list:
    """(schema, version, step name) of every migration file `data` still needs, oldest version first per schema."""
    recorded = recorded_versions(kind, data)
    out = []
    for name in schemas_of(kind, data):
        have = _version_key(recorded.get(name, "1.0"))
        for entry in record.get(name, []):
            if entry.get("migration") and _version_key(entry["version"]) > have:
                out.append((name, entry["version"], entry["migration"]))
    return out


def stamp(kind: str, data, record: dict):
    """Record in file `data` of kind `kind` the latest version of every schema it is written against."""
    latest = {name: record[name][-1]["version"] for name in schemas_of(kind, data) if record.get(name)}
    if kind == "lab":
        data[LAB_VERSIONS_KEY] = latest
    elif isinstance(data, list):
        line = "# Schema version: {}".format(latest[kind])
        at = next((i for i, text in enumerate(data) if _VERSION_LINE.match(text)), None)
        if at is None:
            data.insert(0, line)
        else:
            data[at] = line
    else:
        data["schema_version"] = latest[kind]


def migrate(kind: str, data, record: dict) -> list:
    """Apply every pending migration to file `data` of kind `kind`; '<schema> <version>: <change>' per change made."""
    changes = []
    for name, version, step in pending(kind, data, record):
        changes += ["{} {}: {}".format(name, version, c) for c in MIGRATIONS[step](data)]
    return changes


def needed_changes(kind: str, data, record: dict) -> list:
    """The changes migrate() would make to file `data` of kind `kind`, leaving `data` unchanged."""
    return migrate(kind, copy.deepcopy(data), record)


def ensure_current(definition, path: str) -> str:
    """
    Bring lab definition `definition`, read from `path`, up to the current schema versions and return the path the
    run must continue with.

    A definition that is already current is left alone and `path` is returned. Otherwise every pending migration is
    applied to `definition` in memory, each change is reported as a warning, and the result is saved with
    primary.save_definition() to its sibling file, never over `path`; that sibling's path is returned. Every add-on
    runs as its own process and reads the lab definition from disk, so a run that kept `path` would hand them the
    old form.
    """
    record = load_record()
    changes = migrate("lab", definition, record)
    if not changes:
        return path
    stamp("lab", definition, record)
    for change in changes:
        warn("- {}".format(change))
    migrated = str(primary.save_definition(definition))
    warn("{} is written for older schema versions: the run continues with {}, which holds the changes above. "
         "Replace {} with it to stop this warning.".format(path, migrated, path))
    return migrated


def ensure_current_shell_config(path: Path, kind: str) -> list:
    """
    Bring the shell-style config file at `path` (lab_creation.cfg or lab_creation.defaults) up to date in memory
    before anything parses it: same "detect, migrate, warn, continue with the result" pattern as ensure_current()
    for lab definitions, adapted for a list-of-lines file instead of a dict. The original is never touched; a
    migrated copy is saved to a `<path>.system_modified` sibling for the operator to adopt. Returns the lines to
    parse (migrated if anything was pending, the file's own lines otherwise) — primary.py's load_config()/
    load_defaults() call this, so every caller of those gets it for free.
    """
    lines = path.read_text().splitlines()
    record = load_record()
    changes = migrate(kind, lines, record)
    if not changes:
        return lines
    stamp(kind, lines, record)
    for change in changes:
        warn("- {}".format(change))
    out = Path("{}.system_modified".format(path))
    out.write_text("\n".join(lines) + "\n")
    warn("{} is written for older schema versions: this run continues with the changes above applied in memory, "
         "and the result is saved to {} for review. Replace {} with it to stop this warning.".format(
             path, out, path))
    return lines


def ensure_current_json_config(path: Path, kind: str) -> dict:
    """
    The JSON-config counterpart of ensure_current_shell_config() — for harvester-cluster.json, whose own schema
    (config:harvester-cluster.json) uses the dict-based "schema_version" key, same as a credentials file but
    never encrypted, so a migration can always rewrite it directly. Same contract: the original is never
    touched, a migrated copy goes to `<path>.system_modified.json`, and the migrated dict is what the caller
    should actually use.
    """
    data = json.loads(path.read_text())
    record = load_record()
    changes = migrate(kind, data, record)
    if not changes:
        return data
    stamp(kind, data, record)
    for change in changes:
        warn("- {}".format(change))
    out = Path("{}.system_modified.json".format(path))
    out.write_text(json.dumps(data, indent=2) + "\n")
    warn("{} is written for older schema versions: this run continues with the changes above applied in memory, "
         "and the result is saved to {} for review. Replace {} with it to stop this warning.".format(
             path, out, path))
    return data
