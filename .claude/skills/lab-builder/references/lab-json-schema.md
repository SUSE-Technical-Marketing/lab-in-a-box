# Lab definition JSON — field reference

A lab file is a single untracked JSON document, usually named `<lab-name>.json` in the
repo root or the automation VM's working directory. It is read by `setup_lab.sh`
(`scripts/setup_lab.py`) and by every `scripts/install_*` addon (each addon receives the
file path as `$1`).

## Top-level sections

```jsonc
{
  "nodes": { ... },       // required — every VM in the lab
  "common": { ... },      // required — shared defaults (network, image, sizing)
  "kclusters": { ... },   // one Kubernetes cluster per entry — preferred for new labs
  // "cluster": { ... }   // OLD single-cluster format, still supported, don't use for new labs
  "addons": [ ... ],      // only used with the OLD single-cluster format
  "<addon-name>": { ... } // one optional section per addon that needs config
}
```

### `nodes`

One entry per VM, keyed by its FQDN:

```jsonc
"node101.mydemo.lab": {
  "myip": "192.168.88.101",       // static IP (bare-metal/on-prem). Omit for most cloud nodes.
  "mymac": "34:8a:b1:4b:1a:c1",   // MAC (bare-metal only)
  "INSTALL_RKE2_TYPE": "server",  // "server" or "agent" — Kubernetes cluster role
  "kcluster": "cluster1",         // which kclusters entry this node belongs to
  "extra_dsk": "/dev/sdb,bus=scsi", // optional extra disk; ",bus=X" overrides the default bus
  "config_method": "cloud-init",  // see "Provisioning methods" below; empty = Ignition+Combustion
  "existing": true                // marks a node as already-provisioned; most fields optional then
}
```

### `common`

Shared defaults applied to every node unless overridden per-node: `mymask`, `mygw`,
`mydns`, `mydomain`, `mynet_reverse`, `ISO_IMAGE`, `VM_MEM`, `VM_DSK`, `VM_CPU`, `VM_BOOT`
(`uefi`/`bios`/...), `VM_DSK_BUS`, `VM_NET_MODEL`. Read `libs/lab_creation.py`'s
`load_vm_vars` for the authoritative full list and current defaults — this file only
covers the fields you'll touch routinely.

`mydomain` left out: the domain every node name shares is used (`node1.mydemo.lab` gives
`mydemo.lab`), or the automation node's own domain when the names are short. Node names in
different domains (or FQDNs mixed with short names) are an error until `mydomain` is set.
A lab that names no domain anywhere (common, a node, a kcluster, FQDN node names), or has a
kcluster without `mydomain` while common has none, is given `common.mydomain` when it is
first written (lab builder Save/Download/Send/Create, `setup_lab.py` into the
`.system_modified` sibling): the node names' shared domain, else `<lab name>-<6 random>.lab`
(`primary.default_domain()`, mirrored by `defaultDomain()` in app.js).

`ssh_authorized_keys` (common and per node, merged): extra SSH keys added over SSH once each
VM is up. Each entry is a key line, an https URL (e.g. `https://github.com/<user>.keys`) or an
absolute file path on the automation node; a plain string goes to root,
`{"key": ..., "user": "alice"}` to another account. A missing user or unreadable source is
a warning in the run summary, never a failure. See `libs/ssh_keys.py`.

### `kclusters` (preferred) vs. `cluster` (old format)

```jsonc
"kclusters": {
  "cluster1": {
    "clu_type": "rke2",      // "rke2" or "k3s"
    "clu_rel": "stable",
    "mydomain": "mydemo.lab",
    "addons": ["rancher", "longhorn"],
    "clu_storage": "longhorn" // optional: which StorageClass addon to require
  }
}
```

A kcluster whose `mydomain` is empty or left out is in `common.mydomain`; set it on the
kcluster only when the cluster lives in a different domain.

Use `kclusters` for anything new — it's the only form that supports more than one
cluster in a single lab. The old flat format uses a single top-level `"cluster": {...}`
plus a top-level `"addons": [...]` list instead; only use it when extending an existing
lab file that's already in that format.

### Addon entries and overrides

Each entry in an `addons` list is either a plain string (`"rancher"`) or a single-key
object overriding that addon's config for this context:
`{"client_registration": {"client_registration_activation_key": "1-sles"}}`. The shared
parsing lives in `libs/apps.py` (`addon_entry_name()`, `addon_entry_overrides()`) — any
new code that reads an `addons[]` list must go through those, not raw string/dict
assumptions, because a dict entry breaks plain `in`/`set()`/`sorted()` usage on the list.

### Per-addon config sections

An addon that needs configuration gets its own top-level section named exactly after the
addon, e.g.:

```jsonc
"rancher": {
  "cert_manager_ver": "--version v1.14.4",
  "rancher_rel": "rancher-stable",
  "rancher_repo_url": "https://releases.rancher.com/server-charts/stable",
  "rancher_shorthn": "rancher"
}
```

**The field names for any given addon are documented in that addon's own script header**
(`scripts/install_<name>`'s leading comment block), not in a central schema file — open
the script before guessing a field name.

## Provisioning methods (`config_method` per node)

- **(empty/default)** — Ignition + Combustion, for SLE Micro. Templates:
  `templates/combustion.template`, `templates/ignition.template`.
- `cloud-init` — for Ubuntu/Leap. Templates: `templates/cloud-init.template_*`.
- `virt_customize` — modifies the QCOW2 directly on the hypervisor; use for CentOS 7, old
  Debian/RHEL, or any image with no Ignition/cloud-init support. Autodetects the guest
  network stack (netplan → nm-keyfile → wicked → network-scripts → ifupdown →
  systemd-networkd). Set `VM_ROOT_PASS` in `common` for the root password, or omit to
  reuse `ROOT_PWD_HASH` from `lab_creation.cfg`.

## Worked example (single-cluster, old format — adapt to `kclusters` for new labs)

```json
{
  "nodes": {
    "node51.mydemo.lab": {"myip": "192.168.8.51", "mymac": "34:8a:b1:4b:16:b1", "INSTALL_RKE2_TYPE": "server"},
    "node52.mydemo.lab": {"myip": "192.168.8.52", "mymac": "34:8a:b1:4b:16:b2", "INSTALL_RKE2_TYPE": "agent"}
  },
  "common": {
    "mymask": "24", "mygw": "192.168.8.1", "mydns": "192.168.8.71", "mynet_reverse": "8.168.192",
    "ISO_IMAGE": "SLE-Micro.x86_64-5.5.0-Default-qcow-GM.qcow2",
    "VM_MEM": "8192", "VM_DSK": "40", "VM_CPU": "4"
  },
  "cluster": {"clu_name": "cluster2", "clu_type": "rke2", "clu_rel": "stable", "mydomain": "mydemo.lab"},
  "addons": ["rancher", "longhorn", "neuvector"],
  "rancher": {
    "cert_manager_ver": "--version v1.14.4",
    "rancher_rel": "rancher-stable",
    "rancher_repo_url": "https://releases.rancher.com/server-charts/stable",
    "rancher_helm_chart": "rancher-stable/rancher",
    "rancher_shorthn": "rancher"
  }
}
```

For a multi-cluster or cloud-backend lab, look for a closer `examples/*.json.template` or
an existing lab JSON in the repo matching the target shape and adapt it — don't build a
cloud or multi-cluster lab from this single-cluster example alone.

### Credentials in a lab

Credentials live in the store (`/etc/lab_creation/credentials/`, `CREDENTIALS_PATH`), one file
per account, and follow one naming convention. `setup_credentials.py --schema json` prints it
as data, with every cloud provider and external-service kind and their fields; read that
instead of guessing a field name.

| | Cloud account | External service |
|---|---|---|
| File | `<provider>-<account>.yaml` | `<kind>-<account>.yaml` |
| Marker inside it | `cloudtype: <provider>` | `credential_kind: <kind>` |
| Fields | the provider's own keys, as `lab_creation.cfg` names them (`AWS_REGION`) | `<kind>_<field>`, the same name in the file and in the add-on's lab section (`scc_password`) |
| Chosen in a lab by | `cloud_account` (node or `common`), or `--cloud-account` | `<kind>_account` in the add-on's section |

A lab names a file by its whole name without the extension: `"cloud_account": "aws-sandbox"`,
`"scc_account": "scc-main"`, never just the account part. When a lab names none, the only file
of that provider or kind is used; several are an error. A value the lab sets always wins over
the store, field by field: the store fills only the fields a lab leaves unset or writes as
`"??<field>"`, and a lab that sets every field never reads the store.

## Cloud-backend specifics

Cloud nodes (AWS, etc.) usually have no `myip`/`mymac` — the backend assigns the IP at
create time. DNS registration for cloud nodes needs a reachable DNS target inside the
same VPC (`backends.ensure_cloud_dns_vm()`), not the on-prem BIND server, since cloud
nodes often can't reach it directly. An `aws_open_ports` field (or the equivalent for
another backend) controls what's exposed through the security group — opening a port to
the world is a live, user-facing action; don't do it without the user's go-ahead (see
`conventions.md`).

A cloud node's public address is not stable: a provider that releases it when the instance
stops hands back a different one on start, which leaves the lab's DNS records pointing at an
address that answers nothing. `static_ip: "true"`, in `common` or on one node, reserves it
with the provider (AWS Elastic IP, GCP reserved address, Alibaba EIP, Scaleway flexible IP;
Hetzner/UpCloud/OVHcloud hold an instance's address anyway, Exoscale cannot). It costs money
while the VM is stopped and AWS allows 5 Elastic IPs per region by default, so set it on the
nodes whose address other things point at, not on every node of a large lab. When an address
moved anyway, `reconcile_lab.py <lab.json>` registers the lab again; every command that acts
on an existing lab already does that first (`libs/reconcile.py`).
