"""
webui/lib/wizard.py: the step-by-step lab builder — its questions, and the lab definition they build.

The three-panel canvas asks for everything a lab definition can hold. This asks four or five questions and works
the rest out, for the operator who wants a working lab of a familiar shape rather than control over every field.

It lives on the server, not in the browser, for two reasons: a generated definition has to be checked by the same
preflight a hand-written one goes through, which is Python (tests/checks/151_wizard.sh walks every path through
every workflow and validates what comes out), and the same question-and-answer shape is what a chat box driving
the MCP tools would need.

    workflows()                     the four shapes a lab can be started from
    steps(workflow, ...)            that workflow's questions, with their options filled in from what this
                                    installation actually has: the add-ons of the live catalogue, the cloud
                                    accounts of the credential store, the images the hypervisors report
    build(workflow, answers, ...)   the lab definition those answers describe

What it decides for itself, and why:

    the backend        is never decided: it is asked, because it is the one answer nothing else implies and
                       getting it wrong means a lab built in the wrong place.
    the addresses      are left out, so the run allocates them from the lab's own subnet (libs/ipalloc.py) and
                       nothing has to be kept in step with the gateway. `network` supplies that subnet, which the
                       web layer reads off the automation node itself.
    the sizes          come from each product's own documentation (libs/sizing.py), per node, for what that node
                       will actually run.
    the add-ons        offered are the ones that need no configuration of their own: an add-on with a required
                       field cannot be added blind, and the canvas is where those belong.
"""

import copy
import random
import re
import secrets

import os_channels
import sizing

# A node's own fields, in the order a reader of the generated file wants them.
_CLUSTER_RELEASE = "stable"
_DEFAULT_DOMAIN_SUFFIX = "lab"

# Which sizing products each role runs, so a node is sized for its own job rather than the lab's largest one.
_ROLE_PRODUCTS = {
    "k8s-server": ("{distribution}",),
    "k8s-agent": ("{distribution}-agent",),
    "smlm": ("{product}",),
    "client": (),
    "harvester": ("harvester",),
    "vm": (),
}

WORKFLOWS = (
    {
        "name": "kubernetes",
        "title": "A Kubernetes cluster",
        "description": "One or more RKE2 or K3s nodes, with the applications you pick running on them.",
    },
    {
        "name": "multi-linux",
        "title": "Multi-Linux management",
        "description": "A SUSE Multi-Linux Manager or Uyuni server, with example clients to register against it.",
    },
    {
        "name": "virtualization",
        "title": "A virtualization node",
        "description": "A SUSE Virtualization (Harvester) cluster, on a KVM hypervisor of this installation or on "
                       "an AWS account.",
    },
    {
        "name": "vm",
        "title": "Plain virtual machines",
        "description": "One or more VMs with no cluster, and whatever you want installed on them.",
    },
    {
        "name": "example",
        "title": "An example lab",
        "description": "Start from one of the labs this installation ships, unchanged, and adjust it on the "
                       "canvas if you want to.",
    },
)


def workflows():
    """The four shapes, as the UI lists them."""
    return [dict(w) for w in WORKFLOWS]


def known(workflow):
    """Whether `workflow` is one of them."""
    return any(w["name"] == workflow for w in WORKFLOWS)


def slug(text, fallback="lab"):
    """`text` as a DNS label: lowercase, letters, digits and dashes, never empty and never starting with a dash."""
    out = re.sub(r"[^a-z0-9-]+", "-", str(text or "").strip().lower()).strip("-")
    return out or fallback


def domain_for(name):
    """The lab's own DNS zone, from its name: one zone per lab, which is what the DNS design expects."""
    return "{}.{}".format(slug(name), _DEFAULT_DOMAIN_SUFFIX)


def _token():
    """A cluster join token: a secret the cluster needs and that nobody has to choose."""
    return secrets.token_hex(16)


def _password():
    """A password for a cluster's nodes: generated, so nobody has to choose one, and shown once the lab is built."""
    return secrets.token_urlsafe(12)


# What to say about each distribution the lab definition accepts. A value missing from here is still offered,
# labelled with its own name: the list of distributions is the schema's, never this table's (see
# _distribution_options).
_DISTRIBUTION_HELP = {
    "rke2": ("RKE2", "SUSE's own, and the default here. Brings an ingress controller and a storage class."),
    "k3s": ("K3s", "Lighter, and the smallest cluster this can build. Brings both as well."),
    "vanilla": ("Upstream Kubernetes", "Built with kubeadm from the community packages, with flannel. It brings "
                                       "neither an ingress controller nor a storage class, so an add-on that "
                                       "needs one pulls it in itself."),
}

# clu_type harvester is an appliance the virtualization workflow builds from an AMI, not a cluster this workflow
# can put a node or an add-on on, so it is not a distribution to choose here.
_NOT_A_DISTRIBUTION = ("harvester",)


def _cluster_release(distribution):
    """
    The clu_rel this distribution needs: rke2 and k3s take a channel their own installers resolve, upstream
    Kubernetes installs a named minor (VanillaDistro.minor() refuses a channel), and Harvester takes a release
    tag of its own project, where a channel name is not accepted at all.
    """
    if distribution == "vanilla":
        import k8s
        return k8s.VanillaDistro.DEFAULT_REL
    if distribution == "harvester":
        import releases
        return releases.newest("harvester")
    return _CLUSTER_RELEASE


def _distribution_options():
    """
    The Kubernetes distributions on offer, read from the lab definition's own clu_type enum (libs/
    lab_schema_base.py) so the form can never accept less than the lab format does: a distribution added to the
    schema is offered here without this file being touched.
    """
    import lab_schema_base
    fields = lab_schema_base.base_lab_schema()["sections"]["kclusters"]["fields"]
    enum = next((f.get("enum") or [] for f in fields if f.get("name") == "clu_type"), [])
    options = []
    for value in enum:
        if value in _NOT_A_DISTRIBUTION:
            continue
        label, help_text = _DISTRIBUTION_HELP.get(value, (value, ""))
        options.append({"value": value, "label": label, "help": help_text})
    return options


def _example_options(examples):
    """
    The example labs on offer, from libs/lab_examples.py's own catalogue (shipped and operator-owned alike), so
    the form lists whatever this installation has rather than a copy of the repository's examples/ directory.
    """
    def how_many(value):
        """The catalogue counts VMs as a number and lists add-ons by name; either shape is a count here."""
        if isinstance(value, (list, tuple, dict, set)):
            return len(value)
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    options = []
    for item in examples or []:
        counts = []
        for key, word in (("nodes", "VM"), ("kclusters", "cluster"), ("addons", "add-on")):
            total = how_many(item.get(key))
            if total:
                counts.append("{} {}{}".format(total, word, "" if total == 1 else "s"))
        parts = [p for p in [(item.get("description") or "").strip().rstrip("."), ", ".join(counts)] if p]
        options.append({"value": item["name"], "label": item.get("title") or item["name"],
                        "help": ". ".join(parts)})
    return options


def _addon_options(catalogue, placement, addable=None):
    """
    The add-ons a workflow may offer: those that can go where this workflow puts them, and that need no
    configuration of their own. Left out are an add-on with a field its schema requires, and one with a field
    naming a credential account — whose --validate refuses to run without that credential even though the schema
    does not mark the field required. Nothing here could fill either in, and a lab that named it would not
    validate; the canvas is where those are added.

    `placement` is "kubernetes" for a cluster add-on and "host" for one that installs on a VM, matched against
    each add-on's own declared layers, so this never holds a list of add-on names.

    `addable`, when given, is the set of add-ons whose own --validate accepts a lab that configures them not at
    all (apps.accepts_blank_config()). That is the complete answer and the one to trust: an add-on can refuse for
    a reason no metadata expresses, such as "exactly one of these three fields". The two metadata tests stay as
    the fallback for a caller that cannot run the probe.
    """
    wanted = "kubernetes" if placement == "kubernetes" else "standalone-container"
    options = []
    for item in catalogue or []:
        if item.get("kind") != "addon":
            continue
        if item.get("required_fields") or item.get("credential_fields"):
            continue
        short = item["name"][len("install_"):] if item["name"].startswith("install_") else item["name"]
        if addable is not None and short not in addable:
            continue
        layers = item.get("layers") or []
        if wanted in layers or (placement == "host" and "os-native" in layers):
            options.append({"value": item["name"][len("install_"):] if item["name"].startswith("install_")
                            else item["name"], "label": item.get("title") or item["name"],
                            "help": item.get("description") or ""})
    return sorted(options, key=lambda o: o["value"])


def _backend_options(accounts, only_cloudtype="", hosts=()):
    """
    Where the lab is built: this hypervisor, or one of the cloud accounts the credential store holds. Asked, never
    guessed: `accounts` is [(name, cloudtype)], which primary.list_cloud_accounts() reads without decrypting
    anything.

    `hosts` lists the KVM hypervisors the status snapshot reports; given, each one is offered by name
    ("kvm:<host>"), for a workflow whose nodes all go on the one hypervisor chosen. `only_cloudtype` narrows the
    cloud accounts to those of one provider.
    """
    options = []
    for host in hosts or ():
        options.append({"value": "kvm:{}".format(host), "label": "{} (KVM)".format(host),
                        "help": "A KVM hypervisor of this installation; every node is created on it."})
    if not hosts:
        options.append({"value": "libvirt", "label": "This hypervisor (libvirt/KVM)",
                        "help": "The KVM hosts this automation node already knows about."})
    for name, cloudtype in accounts or []:
        if only_cloudtype and cloudtype != only_cloudtype:
            continue
        options.append({"value": "account:{}".format(name), "label": "{} ({})".format(name, cloudtype),
                        "help": "The {} account '{}' from the credential store.".format(cloudtype, name)})
    return options


def _image_options(images):
    """The source images the hypervisors report, as a choice; empty when no snapshot has been taken yet."""
    return [{"value": image, "label": image, "help": ""} for image in sorted(set(images or []))]


def prerequisites(workflow, service_accounts=None, answers=None):
    """
    What this installation is missing before `workflow`, as answered so far in `answers`, can produce a lab that
    validates, as [{"what", "why", "fix", "credential"}]; "credential" is the credential type that would supply it,
    for a link to the form that adds one. Empty when there is nothing in the way.

    Only one answer has such a prerequisite today: a SUSE Multi-Linux Manager server needs a registration
    credential, which nothing here can invent, so it is reported once that server is the one chosen. Reporting it
    up front is the difference between a form that cannot work and a generated lab that fails its own preflight.
    """
    missing = []
    if (workflow == "multi-linux" and str((answers or {}).get("product") or "") == "smlm"
            and not (service_accounts or {}).get("scc")):
        missing.append({
            "what": "a registration credential",
            "why": "SUSE Multi-Linux Manager registers against the SUSE Customer Center, and its own --validate "
                   "refuses a lab with no credential to do it with.",
            "fix": "Add one under Credentials, of kind 'scc'.",
            "credential": "scc",
        })
    return missing


def steps(workflow, catalogue=(), accounts=(), images=(), addable=None, service_accounts=None,
          examples=(), answers=None, hosts=()):
    """
    `workflow`'s questions, in order, each one {"name", "title", "kind", "default", ...}. Kinds: "text" a string,
    "count" a whole number between min and max, "choice" one of options, "multi" any number of them.

    `answers` is what has been answered so far, because some questions depend on an earlier one: SUSE
    Virtualization asks how its nodes are installed on a KVM hypervisor, and for an AMI on AWS. A caller that
    re-reads the steps after each answer therefore cannot build a lab this project would refuse. `hosts` lists the
    KVM hypervisors the status snapshot reports.

    Raises ValueError for a workflow that does not exist, so a caller never renders an empty form.
    """
    answers = answers or {}
    if not known(workflow):
        raise ValueError("unknown workflow: {}".format(workflow))

    # An example lab already answers every question this form would ask, including where it is built and how big
    # its nodes are, so the only questions left are which one and what to call the file.
    if workflow == "example":
        offered_examples = _example_options(examples)
        chosen = str(answers.get("example") or (offered_examples[0]["value"] if offered_examples else ""))
        return [
            {"name": "example", "title": "Which example lab?", "kind": "choice",
             "default": offered_examples[0]["value"] if offered_examples else "", "options": offered_examples,
             "help": "Taken as it is written. Nothing here rewrites it; the canvas is where it is changed."},
            {"name": "name", "title": "What should the file be called?", "kind": "text",
             "default": slug(re.sub(r"\.(json|yaml|yml)(\.template)?$", "", chosen)) or "example-lab",
             "help": "The file name only: the lab's own domain and node names stay as the example writes them."},
        ]

    name_defaults = {"kubernetes": "k8s-lab", "multi-linux": "mlm-lab",
                     "virtualization": "virt-lab", "vm": "vm-lab"}
    harvester = workflow == "virtualization"
    backends = _backend_options(accounts, only_cloudtype="aws", hosts=hosts) if harvester \
        else _backend_options(accounts)
    common = [
        {"name": "name", "title": "What should this lab be called?", "kind": "text",
         "default": name_defaults[workflow],
         "help": "It names the file, and the lab's own DNS zone: '{}'.".format(domain_for(name_defaults[workflow]))},
        {"name": "backend", "title": "Where should it be built?", "kind": "choice",
         "default": backends[0]["value"] if backends else "libvirt", "options": backends,
         "help": "A KVM hypervisor installs each node with Harvester's own installer; an AWS account builds "
                 "them from a Harvester AMI with nested virtualization." if harvester
                 else "The one answer nothing else implies." if accounts
                 else "The one answer nothing else implies. Cloud accounts come from the credential store, which "
                      "is read with a login."},
    ]
    # The first image the hypervisors report is the default, so a lab builds without the operator choosing one.
    # With no snapshot taken yet there is nothing to offer and nothing to default to: the preflight then says
    # SOURCE_IMAGE is missing, which is the truth and is fixed by refreshing the hypervisor status.
    offered = _image_options(images)
    image = [{"name": "image", "title": "Which image should the nodes boot?", "kind": "choice",
              "default": offered[0]["value"] if offered else "", "options": offered,
              "help": "Every image the hypervisors of this installation report."}]

    if workflow == "kubernetes":
        return common + [
            {"name": "distribution", "title": "Which Kubernetes distribution?", "kind": "choice",
             "default": "rke2", "options": _distribution_options()},
            {"name": "clusters", "title": "How many Kubernetes clusters?", "kind": "count",
             "default": 1, "min": 1, "max": 5,
             "help": "Each one is a cluster of its own, with the same number of nodes."},
            {"name": "nodes", "title": "How many nodes per cluster?", "kind": "count",
             "default": 3, "min": 1, "max": 9,
             "help": "Up to three are all servers (two are a server and an agent, since two servers cannot keep "
                     "a quorum); the nodes past three are agents."},
            {"name": "apps", "title": "What should run on it?", "kind": "multi", "default": [],
             "options": _addon_options(catalogue, "kubernetes", addable=addable),
             "help": "Installed on the first cluster. Everything here installs with no configuration of its own; "
                     "the rest needs the canvas."},
        ] + image

    if workflow == "multi-linux":
        product = str((answers or {}).get("product") or "smlm")
        preferred = _preferred_keys(catalogue, product)
        if _server_image(catalogue, product, images):
            image = []
        elif preferred:
            image = [dict(image[0], title="Which image should the server boot?",
                          help="None of the images this installation reports is a system the server prefers ({}), "
                               "so choose one.".format(", ".join(preferred)))]
        steps_ml = common + [
            {"name": "product", "title": "Which server?", "kind": "choice", "default": "smlm", "options": [
                {"value": "smlm", "label": "SUSE Multi-Linux Manager", "help": "The supported product."},
                {"value": "uyuni", "label": "Uyuni", "help": "Its upstream."}]},
            {"name": "clients", "title": "How many example clients?", "kind": "count",
             "default": 2, "min": 0, "max": 5,
             "help": "Plain VMs on the same network, each booting one of the images this installation reports "
                     "of a system the server can register, picked at random, with at least one SUSE system among "
                     "them."},
            {"name": "registered", "title": "How many of them should be registered?", "kind": "count",
             "default": 5, "min": 0, "max": 5,
             "help": "The first ones, each with the activation key of its own operating system, which the "
                     "server creates with that system's channels. The rest are built and left for you to "
                     "register."},
            {"name": "scc_account", "title": "Which registration credential?", "kind": "choice",
             "default": ((service_accounts or {}).get("scc") or [""])[0],
             "options": [{"value": name, "label": name, "help": "A credential of kind 'scc' from the store."}
                         for name in (service_accounts or {}).get("scc") or []],
             "help": "What the server registers with. Only SUSE Multi-Linux Manager needs it; Uyuni does not."},
        ] + image
        return steps_ml

    if workflow == "virtualization":
        # No add-on and no image question: add-ons are not installed on a Harvester cluster, and a node either runs
        # Harvester's own installer or boots an AMI.
        counted = [{"name": "nodes", "title": "How many nodes?", "kind": "count", "default": 1, "min": 1,
                    "max": 3,
                    "help": "Harvester needs three for high availability, replicas and live migration."}]
        if str(answers.get("backend") or common[1]["default"]).startswith("account:"):
            return common + counted + [
                {"name": "ami", "title": "Which Harvester AMI?", "kind": "text", "default": "",
                 "help": "The AMI ID of the Harvester image in that account's region, 'ami-' and its hex."}]
        return common + counted + [
            {"name": "install_method", "title": "How should the nodes be installed?", "kind": "choice",
             "default": "pxe", "options": [
                 {"value": "pxe", "label": "Netboot (PXE)",
                  "help": "Served over HTTP by this automation node; nothing is staged on the hypervisor. Each "
                          "node downloads the ISO (over 8 GB) itself from an http(s) source."},
                 {"value": "iso", "label": "From the release ISO",
                  "help": "Staged on the hypervisor (over 8 GB); no PXE or DHCP service is needed."}]},
            {"name": "image_source", "title": "Where do the release files come from?", "kind": "text",
             "default": "",
             "help": "Empty: Harvester's community releases. For SUSE Virtualization, the directory holding the "
                     "files downloaded from SCC, as an http(s) or file:// URL or a path on this automation node; "
                     "it must hold the release's .sha512 file. A netbooting node downloads the ISO itself from an "
                     "http(s) source; from a directory on this node it is verified and served from here."}]

    return common + [
        {"name": "count", "title": "How many virtual machines?", "kind": "count",
         "default": 1, "min": 1, "max": 5, "help": ""},
        {"name": "apps", "title": "What should be installed on them?", "kind": "multi", "default": [],
         "options": _addon_options(catalogue, "host", addable=addable),
         "help": "Everything here installs with no configuration of its own."},
    ] + image


def kcluster_roles(nodes: int) -> tuple:
    """
    (servers, agents) for a kcluster of `nodes` nodes: one node is a server; two are a server and an agent, since
    two servers cannot keep an etcd quorum when one is lost; three are servers; past three, three servers and the
    rest agents.
    """
    servers = 1 if nodes < 3 else 3
    return servers, max(nodes - servers, 0)


def _preferred_keys(catalogue, product):
    """The os_channels.OSES keys add-on `product` declares, best first, for its server node (PLUGIN server_images)."""
    item = next((c for c in catalogue or ()
                 if c.get("kind") == "addon" and c.get("name") == "install_{}".format(product)), {})
    return list(item.get("server_images") or [])


def _server_image(catalogue, product, images):
    """
    The image a Multi-Linux server of add-on `product` boots: among the reported `images`, the newest (last in name
    order) of the first system its PLUGIN server_images names that has one. "" when none of them is reported.
    """
    for key in _preferred_keys(catalogue, product):
        found = sorted(i for i in set(images or []) if os_channels.os_of(i).get("key") == key)
        if found:
            return found[-1]
    return ""


def _client_images(images, count, seed, server):
    """
    The source image of each of `count` Multi-Linux clients: images this installation reports of a system `server`
    ("smlm" or "uyuni") can register (os_channels.supports()), picked at random but the same for the same `seed` (the
    lab's name), so going back and forth in the form does not reshuffle them. The first is a SUSE system when one is
    on offer. "" for every client when there is no such image, which leaves the clients on the lab's own SOURCE_IMAGE.
    """
    known = sorted(i for i in set(images or []) if os_channels.supports(os_channels.os_of(i), server))
    if not known:
        return [""] * count
    pick = random.Random(str(seed))
    suse = [i for i in known if os_channels.os_of(i)["suse"]]
    chosen = [pick.choice(suse or known)] if count else []
    return chosen + [pick.choice(known) for _ in range(count - len(chosen))]


def _answer(answers, step, steps_by_name):
    """One answer, falling back to its step's own default so a half-answered form still builds something."""
    value = (answers or {}).get(step)
    if value in (None, "", []):
        return steps_by_name.get(step, {}).get("default")
    return value


def _count(answers, step, steps_by_name):
    """A count answer as an integer, clamped to the range its step declares."""
    spec = steps_by_name.get(step, {})
    try:
        value = int(_answer(answers, step, steps_by_name))
    except (TypeError, ValueError):
        value = int(spec.get("default") or 0)
    return max(int(spec.get("min", 0)), min(int(spec.get("max", value)), value))


def _products_for(role, answers):
    """
    The sizing products a node in `role` runs, with the workflow's own answers filled into the role's template.

    A role template may name something no product documents separately — "rke2-agent", when RKE2 publishes one
    set of figures for servers and agents alike — so the base name answers for it.
    """
    out = []
    for template in _ROLE_PRODUCTS.get(role, ()):
        name = template.format(**{k: str(v) for k, v in (answers or {}).items()}) if "{" in template else template
        if not sizing.known(name) and name.endswith("-agent"):
            name = name[: -len("-agent")]
        if sizing.known(name):
            out.append(name)
    return out


def _node(role, answers, addons=(), sized_with=(), extra=None):
    """
    One node's fields: its own addons[], and the size of what it will actually run.

    `sized_with` is what runs on this node without being listed on it — a cluster add-on belongs to the kcluster
    but its pods land here, so its documented requirement is this node's requirement.
    """
    products = []
    for name in _products_for(role, answers) + [a for a in list(addons) + list(sized_with) if sizing.known(a)]:
        # A product named twice — the server's own add-on is also its role — would add its storage twice.
        if name not in products:
            products.append(name)
    node = {}
    if products:
        sized = sizing.combined(products)
        node["VM_MEM"] = str(sized["memory_mb"])
        node["VM_CPU"] = str(sized["cpu"])
        node["VM_DSK"] = str(sized["disk_gb"])
    if addons:
        node["addons"] = list(addons)
    node.update(extra or {})
    return node


def build(workflow, answers, network=None, catalogue=(), accounts=(), images=(), addable=None, hosts=(),
          service_accounts=None, examples=(), example_definition=None):  # noqa: C901 — one branch per workflow, each one short
    """
    The lab definition `answers` describe. Addresses are deliberately absent: the run allocates them from the
    lab's own subnet, which `network` supplies as {"mygw", "mymask", "mydns"} and which the web layer reads off
    the automation node itself. A cloud account needs none of that, and gets `cloud_account` instead.

    Every node is sized for what it will run, from libs/sizing.py. common carries the smallest of those sizes,
    because the schema requires it to carry them at all, and each node states its own.
    """
    if not known(workflow):
        raise ValueError("unknown workflow: {}".format(workflow))

    # The example is the definition: it is handed back as it is written, so what runs is what the example says,
    # not this form's reading of it. `example_definition` comes from the caller, which resolves the chosen name
    # through libs/lab_examples.py.
    if workflow == "example":
        if not example_definition:
            raise ValueError("no example lab named {!r}".format(answers.get("example") if answers else ""))
        return copy.deepcopy(example_definition)

    spec = {step["name"]: step for step in steps(workflow, catalogue=catalogue, accounts=accounts,
                                                 images=images, addable=addable,
                                                 service_accounts=service_accounts, examples=examples,
                                                 answers=answers, hosts=hosts)}
    name = slug(_answer(answers, "name", spec))
    domain = domain_for(name)
    backend = str(_answer(answers, "backend", spec) or "libvirt")
    # A hypervisor chosen by name puts every node on it.
    kvm_host = ""
    if backend.startswith("kvm:"):
        backend, kvm_host = "libvirt", backend.split(":", 1)[1]
    apps = [str(a) for a in (_answer(answers, "apps", spec) or [])]
    image = str(_answer(answers, "image", spec) or "")

    common = {"mydomain": domain}
    if backend.startswith("account:"):
        account = backend.split(":", 1)[1]
        common["cloud_account"] = account
    else:
        common["backend"] = backend
        for field in ("mygw", "mymask", "mydns"):
            if (network or {}).get(field):
                common[field] = str(network[field])
    if image:
        common["SOURCE_IMAGE"] = image

    nodes, kclusters = {}, {}
    def fqdn(short):
        return "{}.{}".format(short, domain)

    if workflow == "kubernetes":
        distribution = str(_answer(answers, "distribution", spec))
        count = _count(answers, "clusters", spec)
        servers, agents = kcluster_roles(_count(answers, "nodes", spec))
        role_answers = dict(answers or {}, distribution=distribution)
        for number in range(1, count + 1):
            # One cluster keeps the plain names; with more, the number tells the clusters and their nodes apart.
            cluster = "{}-cluster{}".format(slug(name), number if count > 1 else "")
            prefix = "c{}-".format(number) if count > 1 else ""
            cluster_apps = apps if number == 1 else []
            kclusters[cluster] = {"clu_type": distribution, "clu_rel": _cluster_release(distribution),
                                  "mydomain": domain,
                                  "addons": list(cluster_apps)}
            for role, total in (("server", servers), ("agent", agents)):
                for index in range(1, total + 1):
                    nodes[fqdn("{}{}{}".format(prefix, role, index))] = _node(
                        "k8s-" + role, role_answers, sized_with=cluster_apps,
                        extra={"kcluster": cluster, "INSTALL_RKE2_TYPE": role})

    elif workflow == "multi-linux":
        product = str(_answer(answers, "product", spec))
        nodes[fqdn(product)] = _node("smlm", dict(answers or {}, product=product), addons=[product])
        # The server's own section: the name it will answer to, which this knows, and the registration
        # credential the operator chose. Both are fields its --validate insists on.
        sections = {product: {"{}_fqdn".format(product): fqdn(product)}}
        # The server is a VM of its own, not a Kubernetes cluster: mgradm and podman on the node.
        if product == "smlm":
            sections[product]["smlm_deployment"] = "podman"
        preferred = _server_image(catalogue, product, images)
        if preferred:
            common["SOURCE_IMAGE"] = preferred
        account = str(_answer(answers, "scc_account", spec) or "")
        if account:
            sections[product]["scc_account"] = account
        clients = _count(answers, "clients", spec)
        registered = min(_count(answers, "registered", spec), clients)
        keys = []
        for index, image in enumerate(_client_images(images, clients, name, product), 1):
            entry = os_channels.os_of(image)
            extra = {"SOURCE_IMAGE": image} if image else {}
            if index <= registered and entry:
                extra["addons"] = [{"client_registration": {
                    "client_registration_activation_key": "1-{}".format(entry["key"])}}]
                if entry["key"] not in [k["key"] for k in keys]:
                    keys.append(entry)
            nodes[fqdn("client{}".format(index))] = _node("client", answers, extra=extra)
        if keys:
            # The server creates one key per client operating system, its child channels read from the server once
            # the base channel is there: SMLM syncs that base channel from SCC, Uyuni creates it with
            # spacewalk-common-channels.
            if product == "smlm":
                sections[product]["smlm_channels"] = [k["smlm"] for k in keys]
            else:
                sections[product]["uyuni_common_channels"] = os_channels.common_channels(keys)
            sections[product]["{}_activation_keys".format(product)] = [os_channels.activation_key(k, product)
                                                                        for k in keys]
            sections["client_registration"] = {"client_registration_server": fqdn(product),
                                               "client_registration_activation_key": "1-{}".format(keys[0]["key"])}
        return _finish(common, nodes, kclusters, sections)

    elif workflow == "virtualization":
        cluster = "{}-harvester".format(slug(name))
        # The join token and the nodes' password are secrets the cluster needs and nobody has to choose; the
        # password is shown when the lab is built (renderWizardSummary in app.js). No add-ons: libs/harvester.py
        # refuses a Harvester cluster that lists any.
        kclusters[cluster] = {"clu_type": "harvester", "clu_rel": _cluster_release("harvester"),
                              "mydomain": domain, "harvester_token": _token(),
                              "harvester_password": _password()}
        extra = {"kcluster": cluster}
        if backend.startswith("account:"):
            ami = str(_answer(answers, "ami", spec) or "")
            if ami:
                common["SOURCE_IMAGE"] = ami
            extra["aws_nested_virtualization"] = "true"
        else:
            kclusters[cluster]["harvester_install_method"] = str(_answer(answers, "install_method", spec) or "pxe")
            source = str(_answer(answers, "image_source", spec) or "").strip()
            if source:
                kclusters[cluster]["harvester_image_source"] = source
            if kvm_host:
                extra["kvm_host"] = kvm_host
        for index in range(1, _count(answers, "nodes", spec) + 1):
            nodes[fqdn("harvester{}".format(index))] = _node("harvester", answers, extra=dict(extra))

    else:
        for index in range(1, _count(answers, "count", spec) + 1):
            nodes[fqdn("vm{}".format(index))] = _node("vm", answers, addons=apps)

    return _finish(common, nodes, kclusters, {})


def _finish(common, nodes, kclusters, sections):
    """
    The definition, with common carrying the sizes the schema requires of it: the smallest any node asks for, so
    that a node which needs more states it and no node is silently given more than its own job needs.
    """
    sizes = [(int(n.get("VM_CPU", 0) or 0), int(n.get("VM_MEM", 0) or 0), int(n.get("VM_DSK", 0) or 0))
             for n in nodes.values()]
    floor = sizing.combined([])
    common = dict(common)
    common["VM_CPU"] = str(min([s[0] for s in sizes if s[0]] or [2]))
    common["VM_MEM"] = str(min([s[1] for s in sizes if s[1]] or [4096]))
    common["VM_DSK"] = str(min([s[2] for s in sizes if s[2]] or [floor["disk_gb"]]))
    definition = {"common": common, "nodes": nodes}
    if kclusters:
        definition["kclusters"] = kclusters
    definition.update(sections)
    return definition
