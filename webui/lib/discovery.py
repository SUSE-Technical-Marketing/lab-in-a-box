"""
lab-builder — runtime introspection of lab-in-a-box, driven by the project's
own Python libraries (no subprocess fan-out to shell scripts).

Add-ons are executables named install_<addon> in any language, with or
without a file extension; each one describes itself through its own
`--schema json` output (libs/apps.describe(), cached). In-process it imports:
  * scripts/lab_schema  -> base_lab_schema()   (schema of common/nodes/kclusters)
  * libs/primary        -> validate_definition (structural lab validation)
  * libs/apps           -> describe()/offered_addons() (add-on discovery)

It holds NO knowledge of any specific addon or field: components and their
fields are discovered at run time from the add-ons themselves, so adding a
new install_* executable (or a field to one) appears automatically.

Configuration (all optional, env-overridable):
  LABBUILDER_SCRIPTS_DIR   dir holding install_* definitions + lab_schema
                           (auto: /usr/local/bin, else <repo>/scripts)
  LABBUILDER_LIBS_DIR      dir holding the python libs package
                           (auto: /usr/local/lib/lab_creation, else <repo>/libs)
  LABBUILDER_OUTPUT_DIR    where generated labs are written (~/.lab-builder/labs)
"""
import contextlib
import importlib.util
import io
import json
import subprocess
import os
import re
import sys
import tempfile
from importlib.machinery import SourceFileLoader

# Only definitions with these name shapes are ever introspected.
SCRIPT_RE = re.compile(r'^install_[A-Za-z0-9._-]+$')
_ANSI = re.compile(r'\x1b\[[0-9;]*m')

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.abspath(os.path.join(_HERE, "..", ".."))


# ── configuration / path resolution ───────────────────────────────────────────

def scripts_dir():
    """Directory holding every install_<addon> definition + lab_schema — a
    single deployed /usr/local/bin in production, scripts/ in a repo
    checkout (every addon, including install_ds389, lives in the
    same directory)."""
    d = os.environ.get("LABBUILDER_SCRIPTS_DIR")
    if d:
        return os.path.abspath(d)
    for cand in ("/usr/local/bin", os.path.join(_REPO, "scripts")):
        if os.path.isfile(os.path.join(cand, "lab_schema")):
            return os.path.abspath(cand)
    return "/usr/local/bin"


def addon_dirs():
    """
    Directories to scan for install_<addon> definitions — just
    [scripts_dir()] now that every addon (ported or not) lives in one place
    in both production and a repo checkout; kept as a list (rather than
    inlining scripts_dir() at every call site) since discover()/_def_path()
    scan it as a sequence.
    """
    return [scripts_dir()]


def libs_dir():
    d = os.environ.get("LABBUILDER_LIBS_DIR")
    if d:
        return os.path.abspath(d)
    for cand in ("/usr/local/lib/lab_creation", os.path.join(_REPO, "libs")):
        if os.path.isfile(os.path.join(cand, "primary.py")):
            return os.path.abspath(cand)
    return os.path.join(_REPO, "libs")


def output_dir():
    d = os.environ.get("LABBUILDER_OUTPUT_DIR") or os.path.expanduser("~/.lab-builder/labs")
    os.makedirs(d, exist_ok=True)
    return d


def status_file():
    return os.environ.get("LABBUILDER_STATUS_FILE") or "/srv/www/lab-builder/status.json"


def status():
    """
    Cached hypervisor status snapshot (hosts/images/config) — refreshed
    periodically by scripts/refresh_hypervisor_status.py, run as root. The
    CGI never queries the hypervisor itself (see webui/apache/lab-builder.conf's
    header: it never runs anything privileged, and root's own SSH key isn't
    readable by the Apache user anyway) — this just reads the JSON that
    script last wrote. Returns an "unavailable" shape if no snapshot exists
    yet (fresh install, refresh hasn't run) rather than erroring.
    """
    p = status_file()
    if not os.path.isfile(p):
        return {"available": False, "hosts": [], "images": [], "images_by_host": {}, "config": {}}
    try:
        with open(p) as f:
            data = json.load(f)
    except (ValueError, OSError):
        return {"available": False, "hosts": [], "images": [], "images_by_host": {}, "config": {}}
    data["available"] = True
    return data


# ── lazy, cached in-process imports of the project libraries ───────────────────

_lab_schema = None
_primary = None


def _schema_lib():
    global _lab_schema
    if _lab_schema is None:
        path = os.path.join(scripts_dir(), "lab_schema")
        loader = SourceFileLoader("lab_schema", path)
        spec = importlib.util.spec_from_loader("lab_schema", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        _lab_schema = mod
    return _lab_schema


_setup_credentials = None


def _credentials_lib():
    """scripts/setup_credentials.py, for its credential-field registries only — same loader as _schema_lib()."""
    global _setup_credentials
    if _setup_credentials is None:
        path = os.path.join(scripts_dir(), "setup_credentials.py")
        if not os.path.isfile(path):
            path = os.path.join(scripts_dir(), "setup_credentials")
        loader = SourceFileLoader("setup_credentials", path)
        spec = importlib.util.spec_from_loader("setup_credentials", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        _setup_credentials = mod
    return _setup_credentials


def credential_types():
    """
    The fields each cloud provider and each service credential takes: {"cloud": {type: [{name, required, secret}]},
    "service": {...}}. Names and flags only, never a stored value, so this needs no login: the credentials dialog can
    show what a credential consists of before anyone authenticates. The stored files themselves stay behind the login,
    in the admin credentials action.
    """
    sc = _credentials_lib()
    table = lambda reg: {k: [{"name": n, "required": r, "secret": s} for n, r, s in v] for k, v in reg.items()}
    return {"cloud": table(sc.PROVIDER_FIELDS), "service": table(sc.service_kinds())}


def _primary_lib():
    global _primary
    if _primary is None:
        d = libs_dir()
        if d not in sys.path:
            sys.path.insert(0, d)
        import primary  # noqa: E402  (loaded from libs_dir)
        _primary = primary
    return _primary


_apps = None


def _apps_lib():
    """
    libs/apps.py — an addon's PLUGIN capabilities (targets/layers/
    requires_kubernetes/requires_cluster/provides_cluster/aux_services), same lazy-cached-import pattern as
    _primary_lib(). Uses load_plugin_from_path() (an explicit file path),
    not load_plugin()'s shutil.which() PATH lookup — a repo-checkout addon
    like scripts/install_<x>.py isn't on $PATH, but
    discovery.py already has its real path from addon_dirs()/_def_path().
    """
    global _apps
    if _apps is None:
        d = libs_dir()
        if d not in sys.path:
            sys.path.insert(0, d)
        import apps  # noqa: E402  (loaded from libs_dir)
        _apps = apps
    return _apps


# ── introspection API (all in-process) ────────────────────────────────────────

def _def_path(name):
    """
    Resolve add-on `name` (install_<addon>) to its executable's path, whatever
    its file extension: an add-on may carry one (install_<addon>.sh), and
    install_automation_node_scripts.sh strips it on deploy.
    """
    if not SCRIPT_RE.match(name or ""):
        raise ValueError("invalid component name: %r" % name)
    for d in addon_dirs():
        path = _apps_lib().offered_addons(d).get(name)
        if path:
            return path
    raise FileNotFoundError(name)


def _is_field(node):
    return isinstance(node, dict) and isinstance(node.get("name"), str) and isinstance(node.get("type"), str)


def image_choices(snapshot=None):
    """
    The source images present on the KVM hosts right now, as the renderer's {value, label} enum entries: the value is
    the image's file name, which is what a lab definition stores, and the label is "<host> - <file name>", because with
    several hosts the same name is not necessarily present on all of them. Ordered by host, then by name.

    Built from images_by_host in the status snapshot refresh_hypervisor_status.py writes. An older snapshot that only
    has the flat "images" list still yields plain names, and no snapshot at all yields nothing, which leaves the field
    as free text.
    """
    snap = status() if snapshot is None else snapshot
    by_host = snap.get("images_by_host") or {}
    if by_host:
        return [{"value": name, "label": "{} - {}".format(host, name)}
                for host in sorted(by_host) for name in sorted(by_host[host] or [])]
    return list(snap.get("images") or [])


def host_choices(snapshot=None):
    """
    The configured KVM hosts, as the renderer's {value, label} enum entries, led by the empty value that means what
    omitting location means: let resolve_kvm_host() pick by free resources. A host the last refresh could not reach is
    labelled so, but stays selectable — pinning a node to a host that is temporarily down is still a valid choice.

    Empty when the status snapshot knows no host, which leaves the field as free text.
    """
    snap = status() if snapshot is None else snapshot
    hosts = [h for h in (snap.get("hosts") or []) if isinstance(h, dict) and h.get("host")]
    if not hosts:
        return []
    return [{"value": "", "label": "(default) auto — the host with the most free resources"}] + [
        {"value": h["host"], "label": h["host"] + (" (unreachable)" if h.get("error") else "")} for h in hosts]


def _on_kvm(product, files):
    """
    What naming `product` means on a KVM hypervisor, as a short note for its label: whether an image of it is
    among `files` (the image file names the hypervisors hold), is downloaded when a lab needs it, or has to be
    provided. "" when the image catalogue has no KVM image of the product, or cannot be loaded.
    """
    import fnmatch

    try:
        found = _lib("image_catalogue").kvm_image(product)
    except (ImportError, RuntimeError):
        return ""
    if not found:
        return ""
    present = any(fnmatch.fnmatch(name, found.file) for name in files) if found.is_pattern else found.file in files
    if present:
        return "KVM: on a hypervisor"
    if found.url or found.index:
        return "KVM: downloaded automatically"
    return "KVM: needs a file you provide"


def location_choices():
    """
    The labels of the operator's locations file (libs/locations.py) as the renderer's {value, label} enum entries,
    each label followed by what it is on every target it has an entry for. Empty when there is no file, or it
    cannot be read by this process.
    """
    try:
        known = _lib("locations").labels()
    except (ImportError, RuntimeError, OSError):
        return []
    out = []
    for name in sorted(known):
        places = ["{}: {}".format(target, ", ".join(entry) if isinstance(entry, list) else entry)
                  for target, entry in sorted(known[name].items())]
        out.append({"value": name, "label": "{} ({})".format(name, "; ".join(places)) if places else name})
    return out


def product_choices(snapshot=None):
    """
    The product names a SOURCE_IMAGE may carry instead of an image file or a provider image ID, as the renderer's
    {value, label, group} enum entries, with group "products". A product is resolved at deploy time to the image of
    it on the target the lab is deployed on (libs/image_catalogue.py), so a lab never stores a file name or an ID.
    The label says what the product is and, from the status snapshot, what naming it means on a KVM hypervisor
    (_on_kvm()). Ordered by name, which keeps the versions of one product together.

    These do not depend on any hypervisor, so they are listed whether or not a status snapshot exists. See
    libs/cloud_images.py's product_names(), which is where the list itself lives.

    Empty when that module cannot be loaded, which is what a partially deployed install looks like. The field then
    falls back to free text, the same way it does when no status snapshot names any image.
    """
    try:
        names = _lib("cloud_images").product_names()
    except (ImportError, RuntimeError):
        return []
    snap = status() if snapshot is None else snapshot
    by_host = snap.get("images_by_host") or {}
    files = {str(name) for host in by_host for name in by_host[host] or []} | {str(n) for n in snap.get("images") or []}
    out = []
    for name, meaning in sorted(names.items()):
        note = _on_kvm(name, files)
        out.append({"value": name, "group": "products",
                    "label": "{} - {}{}".format(name, meaning, " ({})".format(note) if note else "")})
    return out


# The channel names a distribution's own installer resolves for itself, offered ahead of a pinned version
# because they are what a lab usually wants and what clu_rel defaults to. Harvester has none: a channel name is
# not accepted there at all (libs/harvester.py), and upstream Kubernetes takes a minor, not a channel.
_RELEASE_CHANNELS = {"rke2": ("stable", "latest"), "k3s": ("stable", "latest")}


def release_choices(snapshot=None):
    """
    What clu_rel may be, per distribution: {"<clu_type>": ["stable", "v1.37.2+rke2r1", ...]}.

    The releases come out of the status snapshot, which scripts/refresh_hypervisor_status.py fills as root (see
    libs/releases.py: the CGI makes no outbound request of its own, so a distribution's repository is never
    reached from here). A distribution the snapshot says nothing about is left out, and the field stays free
    text for it.
    """
    snap = status() if snapshot is None else snapshot
    listed = (snap or {}).get("releases") or {}
    out = {}
    for distribution, versions in listed.items():
        options = list(_RELEASE_CHANNELS.get(distribution, ())) + [str(v) for v in (versions or [])]
        if options:
            out[str(distribution)] = options
    return out


def dynamic_enum_by(snapshot=None):
    """
    Live choices for a field whose options depend on another field's value, by field name:
    {"clu_rel": {"on": "clu_type", "options": {"<clu_type>": [...]}}}.

    clu_rel is one field serving every distribution, and each one names its releases differently, so the choice
    cannot be a single list. The browser knows which clu_type the row it is rendering has chosen, so it is the
    one that can narrow this (see app.js). A field with nothing to offer is left out and stays free text.
    """
    choices = release_choices(snapshot)
    return {"clu_rel": {"on": "clu_type", "options": choices}} if choices else {}


def _inject_enum_by(node, choices):
    """
    Walk a schema tree as _inject_dynamic_enums() does and give each field named in `choices` (see
    dynamic_enum_by()) its `enum_by`, so the renderer can offer the options that match a sibling field's value.
    """
    if isinstance(node, list):
        for n in node:
            _inject_enum_by(n, choices)
        return
    if not isinstance(node, dict):
        return
    if _is_field(node):
        live = choices.get(node.get("name"))
        if live and live.get("options"):
            node["enum_by"] = {"on": live["on"], "options": dict(live["options"])}
        return
    for v in node.values():
        if isinstance(v, (dict, list)):
            _inject_enum_by(v, choices)


def dynamic_enums(snapshot=None):
    """
    Live `enum` choices by field name, for the fields whose options are whatever the hypervisors currently have rather
    than anything the schema can state: the source image and the location. The source image offers the product
    names first (product_choices()), which work on every target, then the image files the hypervisors hold. The
    location offers the KVM hosts, then the labels of the locations file.
    """
    snap = status() if snapshot is None else snapshot
    images = product_choices(snap) + image_choices(snap)
    return {"SOURCE_IMAGE": images, "location": host_choices(snap) + location_choices()}


def _inject_dynamic_enums(node, choices):
    """
    Walk a schema tree (same Option-B convention app.js's renderer uses: any
    dict with name+type is a field, wherever it lives) and give each field named
    in `choices` (see dynamic_enums()) a live `enum` from the cached status
    snapshot. It then renders exactly like any other enum field. A field whose
    choices are empty is left alone, so it stays free text.
    """
    if isinstance(node, list):
        for n in node:
            _inject_dynamic_enums(n, choices)
        return
    if not isinstance(node, dict):
        return
    if _is_field(node):
        live = choices.get(node.get("name"))
        if live:
            node["enum"] = list(live)
        return
    for v in node.values():
        if isinstance(v, (dict, list)):
            _inject_dynamic_enums(v, choices)


def schema(name):
    """Schema of a single add-on, from its own `--schema json` output."""
    sc = json.loads(json.dumps(_apps_lib().describe(_def_path(name))))
    if not sc:
        raise FileNotFoundError(name)
    sc.setdefault("capabilities", _apps_lib().attach_capabilities({}, _apps_lib().DEFAULT_PLUGIN)["capabilities"])
    _inject_dynamic_enums(sc, dynamic_enums())
    return sc


def base_schema():
    """The base lab-definition schema (common/nodes/kclusters), via the library."""
    sc = _schema_lib().base_lab_schema()
    snap = status()
    _inject_dynamic_enums(sc, dynamic_enums(snap))
    _inject_enum_by(sc, dynamic_enum_by(snap))
    return sc


def discover():
    """Every install_* add-on whose `--schema json` output has a section or fields."""
    apps = _apps_lib()
    found = {}
    for d in addon_dirs():
        for name, path in apps.offered_addons(d).items():
            found.setdefault(name, path)
    described = apps.describe_many(found.values())
    items = []
    for name, path in found.items():
        sc = described.get(os.path.realpath(path)) or {}
        if not sc.get("section") and not sc.get("fields"):
            continue
        caps = sc.get("capabilities") or {}
        items.append({
            "name": name,
            "kind": "addon",
            "title": sc.get("section") or name,
            "description": sc.get("description", ""),
            "field_count": len(sc.get("fields", [])),
            "layers": caps.get("layers") or [],
            "targets": caps.get("targets") or [],
            "status": caps.get("status") or "stable",
            "status_note": caps.get("status_note") or "",
            # What an add-on cannot be added without: a field its own schema requires, and a field naming a
            # credential account, which its --validate refuses to go without even though the schema does not
            # mark it required (addon_common.Validator's vreq_or_credential). The step-by-step builder offers
            # neither, since it has no way to fill either in.
            "required_fields": [f["name"] for f in (sc.get("fields") or []) if f.get("required")],
            "credential_fields": [f["name"] for f in (sc.get("fields") or [])
                                  if str(f.get("name", "")).endswith("_account")],
            "requires_cluster": caps.get("requires_cluster") or [],
            "provides_cluster": caps.get("provides_cluster") or [],
            "requires_kubernetes": caps.get("requires_kubernetes"),
            "aux_services": caps.get("aux_services") or [],
            "server_images": caps.get("server_images") or [],
            "check": bool(caps.get("check")),
        })
    for item in items:
        item["facets"] = facets_of(item)
    return sorted(items, key=lambda it: it["name"])


# Base-schema sections that describe the lab's own VMs and clusters; the others are optional infrastructure
# services the catalogue offers. disabled_nodes belongs here: it holds nodes in the lab's own form, and is not
# something to add to a lab.
CORE_SECTIONS = ("common", "nodes", "disabled_nodes", "kclusters")


def examples_dir():
    """The directory holding the example labs this installation ships (libs/lab_examples.py)."""
    return _lib("lab_examples").shipped_dir()


def examples():
    """
    The example labs offered as starting points, shipped and operator-owned, as [{"name", "title", "description",
    "source", "nodes", "kclusters", "addons"}] sorted by name. The file each one came from is left out: the browser
    addresses an example by name, and example() is what resolves it.
    """
    return [{k: v for k, v in e.items() if k != "path"}
            for e in _lib("lab_examples").catalogue()]


def example(name):
    """
    One example's lab definition, as a plain dict ready for the builder to open. `name` is a name from examples(),
    never a path (libs/lab_examples.py refuses anything else).
    """
    return _lib("lab_examples").load(name)


# What the catalogue can be filtered by, each one read off an add-on's own capabilities (libs/apps.py's
# attach_capabilities()) rather than out of a list somebody has to keep: "layers" says how it installs,
# "requires_cluster"/"provides_cluster" what it needs and supplies, "requires_kubernetes" whether it is tied to a
# distribution, "aux_services" whether the automation node has to run something for it, and "check" whether it can
# be verified afterwards. The two kinds that are not add-ons carry the one fact their kind states.
# The capability fields an add-on declares in its own PLUGIN (libs/apps.py's DEFAULT_PLUGIN), and the words the
# filter puts in front of their values. Every option the filter offers is one of these fields' own values, read
# off the add-ons themselves: the filter says what the add-ons say, so there is no second vocabulary to invent or
# to keep in step. requires_kubernetes is a list or a single name, so both shapes are read.
CAPABILITY_FIELDS = (
    ("layers", "Runs as"),
    ("targets", "Installed on"),
    ("requires_cluster", "Needs from the cluster"),
    ("provides_cluster", "Provides to the cluster"),
    ("requires_kubernetes", "Needs the distribution"),
    ("aux_services", "Needs the lab service"),
)


def facets_of(item):
    """
    The capabilities `item` declares, each as "<field>:<value>" taken straight from its PLUGIN, in
    CAPABILITY_FIELDS order.
    """
    out = []
    for field, _group in CAPABILITY_FIELDS:
        declared = item.get(field)
        if not declared:
            continue
        values = declared if isinstance(declared, (list, tuple)) else [declared]
        out.extend("{}:{}".format(field, v) for v in values if v)
    return out


def facets(items=None):
    """
    The capabilities this installation's own add-ons declare, as [{"name", "title", "group"}] in
    CAPABILITY_FIELDS order: "name" is facets_of()'s "<field>:<value>", "title" is the declared value itself and
    "group" the field's word. Only values something actually declares are listed, so the filter never offers one
    that would show nothing. `items` is a catalogue() already in hand.
    """
    present = set()
    for item in (items if items is not None else catalogue()):
        present.update(item.get("facets") or [])
    out = []
    for field, group in CAPABILITY_FIELDS:
        values = sorted(n.split(":", 1)[1] for n in present if n.startswith(field + ":"))
        out.extend({"name": "{}:{}".format(field, v), "title": v, "group": group} for v in values)
    return out


def catalogue():
    """
    Everything a lab can use, as items with name, kind, title, description, field_count, layers, targets, facets, status and status_note. kind is
    "addon" (the add-ons of discover()), "infrastructure" (the base schema's optional sections, e.g. pxe) or
    "kcluster" (each Kubernetes cluster type, the kclusters clu_type values).
    """
    base = base_schema()["sections"]
    items = discover()
    for name, sec in sorted(base.items()):
        if name not in CORE_SECTIONS:
            items.append({"name": name, "kind": "infrastructure", "title": sec.get("title") or name,
                          "description": sec.get("description", ""), "field_count": len(sec.get("fields", [])),
                          "layers": [], "targets": [], "facets": []})
    clu_types = [f.get("enum") for f in base["kclusters"].get("fields", []) if f.get("name") == "clu_type"]
    if not clu_types or not clu_types[0]:
        raise ValueError("lab_schema: kclusters has no clu_type enum")
    for name in clu_types[0]:
        items.append({"name": name, "kind": "kcluster", "title": name, "description": "", "field_count": 0,
                      "layers": [], "targets": [], "facets": ["layers:kubernetes"]})
    return items


# ── the step-by-step builder ────────────────────────────────────────────────
# webui/lib/wizard.py holds the questions and builds the definition; everything installation-specific it needs
# is gathered here, because this is the module that already knows where the add-ons, the credentials and the
# hypervisor snapshot live.


def addable_addons():
    """
    The add-ons that can go into a lab with no configuration of their own, by name, asked of each add-on's own
    --validate and cached (apps.accepts_blank_config()). Roughly half of them: the rest want a credential, a
    required field or a choice only an operator can make. None when this installation's library cannot answer.
    """
    apps = _apps_lib()
    if not hasattr(apps, "accepts_blank_config"):
        # A deployed library older than this web UI: say nothing rather than fail, and the wizard falls back to
        # what an add-on's schema already shows about its required fields.
        return None
    files = {}
    for d in addon_dirs():
        for name, path in apps.offered_addons(d).items():
            files.setdefault(name, path)
    answers = apps.accepts_blank_config(list(files.values()))
    return {name[len("install_"):] for name, path in files.items()
            if answers.get(os.path.realpath(path))}


def cloud_accounts():
    """[(name, cloudtype)] of the cloud accounts the credential store holds. Nothing is decrypted or read."""
    return list(_primary_lib().list_cloud_accounts())


def service_accounts():
    """{kind: [name, ...]} of the service credentials the store holds. Names only, nothing decrypted."""
    out = {}
    for name, kind in _primary_lib().list_service_credentials():
        out.setdefault(kind, []).append(name)
    return {kind: sorted(names) for kind, names in out.items()}


def lab_network():
    """
    The subnet a generated lab's nodes live on: this automation node's own. A lab's nodes share the network with
    the automation node that serves their DNS, so its gateway, prefix and resolver are the lab's, and the run
    then allocates each address from it (libs/ipalloc.py).

    {} when it cannot be read — no default route, no address, no `ip` command — and the generated lab then names
    no network, which its own preflight reports rather than this guessing one.

    Read here with `ip -j` rather than through libs/host_network.py, whose current_settings() is the same answer
    but needs Python 3.7: this module is imported by the CGI under the host's own python3, which can be 3.6.
    """
    try:
        routes = _ip_json("-4", "route", "show", "default")
        route = next((r for r in routes if r.get("gateway") and r.get("dev")), None)
        if not route:
            return {}
        addrs = _ip_json("-4", "addr", "show", "dev", route["dev"])
        info = [a for a in (addrs[0].get("addr_info") or [])
                if a.get("family") == "inet" and a.get("scope") == "global"]
        if not info:
            return {}
        return {"mygw": route["gateway"], "mymask": str(info[0]["prefixlen"]),
                "mydns": _resolver() or route["gateway"]}
    except (OSError, ValueError, IndexError, KeyError, TypeError, subprocess.SubprocessError):
        return {}


def _ip_json(*args):
    """`ip -j <args>` as parsed JSON, or [] when there is no such command or it says nothing."""
    out = subprocess.run(["ip", "-j"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return json.loads(out.stdout.decode("utf-8") or "[]")


def _resolver():
    """The first nameserver of /etc/resolv.conf, which on an automation node is its own BIND, or ""."""
    try:
        with open("/etc/resolv.conf") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 1 and parts[0] == "nameserver":
                    return parts[1]
    except OSError:
        pass
    return ""


def _wizard():
    """
    webui/lib/wizard.py, which sits beside this file rather than in libs/: it is a web-UI concern. Loading
    libs/sizing.py first is what puts libs_dir() on the path, which is where the wizard's own import of it
    resolves — the same reason every other library here goes through _lib().
    """
    _lib("sizing")
    import wizard
    return wizard


def _image_names():
    """The source images the hypervisor snapshot reports, by name. Its entries are strings on some versions of
    the snapshot and objects on others, so both are read."""
    names = []
    for image in status().get("images") or []:
        name = image if isinstance(image, str) else (image or {}).get("name") or ""
        if name:
            names.append(str(name))
    return names


def _host_names():
    """The KVM hypervisors the status snapshot reports, by name, in its order."""
    return [str(h["host"]) for h in status().get("hosts") or [] if isinstance(h, dict) and h.get("host")]


def wizard_workflows():
    """The workflows the step-by-step builder offers. What stands in one's way depends on its answers, so
    wizard_steps() reports it."""
    return _wizard().workflows()


def wizard_steps(workflow, answers=None, cloud_accounts=None, service_accounts=None):
    """
    `workflow`'s questions, with every option filled in from what this installation has, and narrowed by what has
    been answered so far: a later question can depend on an earlier one, so a caller re-reads these after each
    answer. "totals" is what the lab these answers describe adds up to, wizard_totals(), the unanswered questions
    taking their defaults; None while the answers cannot make a lab yet.
    """
    wizard = _wizard()
    accounts = service_accounts if service_accounts is not None else globals()["service_accounts"]()
    clouds = cloud_accounts if cloud_accounts is not None else globals()["cloud_accounts"]()
    try:
        totals = wizard_totals(_wizard_definition(workflow, answers or {}, clouds, accounts))
    except ValueError:
        totals = None
    return {
        "workflow": workflow,
        "prerequisites": wizard.prerequisites(workflow, accounts, answers=answers or {}),
        "steps": wizard.steps(workflow, catalogue=catalogue(), accounts=clouds,
                              images=_image_names(), addable=addable_addons(),
                              service_accounts=accounts, examples=examples(), answers=answers or {},
                              hosts=_host_names()),
        "totals": totals,
    }


def wizard_totals(definition):
    """{"vms", "vcpu", "ram_mib", "disk_gib"} of lab `definition`: its node count and their summed sizes."""
    cpu, mem, disk = _lab_creation_lib().total_lab_resources(definition)
    return {"vms": len(definition.get("nodes") or {}), "vcpu": cpu, "ram_mib": mem, "disk_gib": disk}


def _wizard_definition(workflow, answers, clouds, accounts):
    """The lab definition `answers` describe, the accounts being the ones the caller may name."""
    # An example lab is the definition the builder hands back, so it is read here, where libs/lab_examples.py
    # already resolves a name to its file; wizard.py reads no files of its own.
    chosen = str(answers.get("example") or "")
    definition = example(chosen) if workflow == "example" and chosen else None
    return _wizard().build(workflow, answers, network=lab_network(), catalogue=catalogue(), accounts=clouds,
                           images=_image_names(), addable=addable_addons(), service_accounts=accounts,
                           examples=examples(), example_definition=definition, hosts=_host_names())


def wizard_build(workflow, answers, cloud_accounts=None, service_accounts=None):
    """
    The lab definition these answers describe, ready for the canvas and for Validate. The accounts come from the
    caller for the same reason wizard_steps()' do.
    """
    accounts = service_accounts if service_accounts is not None else globals()["service_accounts"]()
    clouds = cloud_accounts if cloud_accounts is not None else globals()["cloud_accounts"]()
    return {"config": _wizard_definition(workflow, answers or {}, clouds, accounts)}


_lab_creation = None


def _lab_creation_lib():
    """libs/lab_creation.py — the preflight validator, same lazy-cached import as _primary_lib()."""
    global _lab_creation
    if _lab_creation is None:
        d = libs_dir()
        if d not in sys.path:
            sys.path.insert(0, d)
        import lab_creation  # noqa: E402  (loaded from libs_dir)
        _lab_creation = lab_creation
    return _lab_creation


_libs_cache = {}


def _lib(name):
    """libs/<name>.py, imported from libs_dir() once and kept — the same lazy-cached pattern as _primary_lib(), for
    the libraries that need no wrapper of their own."""
    if name not in _libs_cache:
        d = libs_dir()
        if d not in sys.path:
            sys.path.insert(0, d)
        _libs_cache[name] = __import__(name)
    return _libs_cache[name]


def preview_addresses(definition):
    """
    What address each node with no myip would be given, as {node: ip}, using the same allocator the run itself uses
    (libs/ipalloc.py). Deterministic, so what this shows is what the run will do, and the ping gate is off because a
    browser cannot wait for it: the run's own probe and its preflight still have the last word.

    A node with no network to take an address from yet (ipalloc.node_network(): its hypervisor's is read only when
    the lab is created), and a cloud node whose provider assigns one, are left out of the answer rather than guessed
    at.
    """
    ipalloc = _lib("ipalloc")
    common = definition.get("common", {}) or {}
    cloud = set(_lib("backends").CLOUD_BACKEND_NAMES)
    out, taken = {}, set()
    for name, cfg in (definition.get("nodes") or {}).items():
        cfg = cfg or {}
        if str(cfg.get("myip") or "").strip():
            continue
        backend = str(cfg.get("backend") or common.get("backend") or "")
        if backend in cloud or cfg.get("cloud_account"):
            continue
        address = ipalloc.allocate(name, definition, used=taken,
                                   mydomain=str(common.get("mydomain") or ""), probe=False)
        if address:
            out[name] = address
            taken.add(address)
    return out


def validate_lab(definition):
    """
    Validate a full lab definition with the same preflight setup_lab.py runs (lab_creation.validate_lab_definition),
    so what this reports and what a deploy accepts cannot drift apart. Its host checks are off: this runs as the web
    server's user, which has no SSH access to the hypervisors, so a node's reachability and the source image on the
    host are not checked here. Nor are credentials read: they are root-only and may need a passphrase, so a cloud
    account is only looked for and its type taken from its <type>-<account> name. A logged-in Validate checks them
    through lab-builder-helper instead (admin.py's "validate").

    The definition is written to a temporary file first, because the preflight reads source_path for its report and
    passes that path to each referenced add-on's own --validate. The file is removed before returning.

    Returns {"ok": bool, "output": str} — the full report without terminal colour codes. A valid lab still reports its
    warnings in output.
    """
    primary = _primary_lib()
    lc = _lab_creation_lib()
    buf = io.StringIO()
    ok = True
    fd, path = tempfile.mkstemp(prefix="lab-builder-validate-", suffix=".json", dir=output_dir())
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(definition, fh)
        # The paths and host settings come from the status snapshot, which refresh_hypervisor_status.py writes with its
        # secret-shaped values masked. /etc/lab_creation.defaults is root-only and lab_creation.cfg can hold
        # credentials, so this never reads them: the web server's user has no business doing so, and the host checks
        # those settings drive are off here anyway.
        snapshot = status().get("config", {})
        config = {k: v for k, v in snapshot.items()
                  if k in ("REMOTE_HOST", "KVM_HOSTS", "VIRT_SRV", "BACKEND", "CREDENTIALS_PATH")}
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                loaded = primary.load_definition(path)
                ok = lc.validate_lab_definition(
                    loaded, config,
                    snapshot.get("ISO_LOC") or "/var/lib/libvirt/images/sources",
                    os.environ.get("LABBUILDER_LAB_SETUP_PATH") or "/srv/www/htdocs/lab_creation",
                    vm_img_loc=(snapshot.get("VM_IMG_LOC") or "/var/lib/libvirt/images/").rstrip("/"),
                    host_checks=False, read_credentials=False,
                )
            except SystemExit:
                ok = False
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return {"ok": bool(ok), "output": _ANSI.sub("", buf.getvalue()).strip()}


def _safe_name(filename):
    base = os.path.basename(filename or "")
    if not re.match(r'^[A-Za-z0-9._-]+$', base):
        raise ValueError("invalid filename")
    return base if base.endswith(".json") else base + ".json"


def save_lab(filename, config):
    path = os.path.join(output_dir(), _safe_name(filename))
    with open(path, "w") as f:
        json.dump(config, f, indent=2)
        f.write("\n")
    return path
