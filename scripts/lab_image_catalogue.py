#!/usr/bin/env python3.11
# Part of lab-in-a-box — look at, and add to, the image catalogue
# Author/s: Raul Mahiques
# License: GPLv3

"""
lab_image_catalogue.py — what a product name in SOURCE_IMAGE is on each target, and how to find out for a new one.

The catalogue (libs/image_catalogue.py) is the shipped /usr/share/lab_creation/images.json, the images this command
discovered, and your own /etc/lab_creation/images.yaml on top.

Usage:
    lab_image_catalogue.py list
        Print every product with the targets the catalogue knows it on.
    lab_image_catalogue.py discover --cloud-account <name> [--product <name>] [--arch <arch>] [--write]
        Ask the account's provider for the images it offers and print, for every product the catalogue has no image
        of on that provider, the images that look like it, best first. With --write the first one of each product is
        stored in /etc/lab_creation/images.yaml.system_modified.yaml, which the catalogue reads below your own file,
        so a line of yours always wins. Check what was stored: a match by name is a suggestion.
    lab_image_catalogue.py probe <kvm host> <image file>
        Look inside an image file in the KVM host's image directory (ISO_LOC) and print the "deploy" block it needs
        in the catalogue: whether it is configured with Ignition, cloud-init or from outside, whether it boots with
        UEFI or BIOS, and its network stack. Needs guestfish (libguestfs) on the KVM host.
    lab_image_catalogue.py --help
        Print this help.

Options:
    --cloud-account <name>  A cloud account of /etc/lab_creation/credentials, which names the provider to ask.
    --product <name>        Only this product, even when the catalogue already has an image of it there.
    --arch <arch>           x86_64 (default) or arm64.
    --write                 Store the first match of each product in the discovered catalogue file.
"""

__version__ = "__LABVERSION__"

import argparse
import shlex
import sys
from pathlib import Path

for _candidate in ("/usr/local/lib/lab_creation", str(Path(__file__).resolve().parent.parent / "libs")):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import image_catalogue  # noqa: E402
import image_discovery  # noqa: E402

# What probe asks guestfish about, in this order; each answers "true" or "false".
PROBE_PATHS = (
    ("ignition", "is-file", "/usr/bin/ignition"),
    ("ignition_dracut", "is-dir", "/usr/lib/dracut/modules.d/30ignition"),
    ("combustion", "is-file", "/usr/bin/combustion"),
    ("cloud_init", "is-dir", "/etc/cloud"),
    ("netplan", "is-dir", "/etc/netplan"),
    ("network_manager", "is-dir", "/etc/NetworkManager"),
    ("sysconfig", "is-dir", "/etc/sysconfig/network-scripts"),
)


def list_products() -> int:
    """Print every product with its label and the targets the catalogue knows it on."""
    for name, entry in sorted(image_catalogue.products().items()):
        targets = sorted(key for key, value in entry.items() if isinstance(value, dict))
        print("{:<18} {:<60} {}".format(name, str(entry.get("label") or ""), " ".join(targets)))
    return 0


def discover(account: str, product: str, arch: str, write: bool) -> int:
    """Print the provider images that look like each product missing on `account`'s provider; store them on `write`."""
    import backends
    import primary

    config = primary.load_config()
    backend = backends.get_backend_for_account(account, config)
    target = next((n for n, cls in backends.BACKENDS.items() if cls is type(backend)), "")
    try:
        images = backend.public_images()
    except RuntimeError as e:
        print("could not list the images of '{}': {}".format(target, e), file=sys.stderr)
        return 1
    if not images:
        print("'{}' lists no public images to match against".format(target))
        return 0
    if product:
        found = {product: image_discovery.candidates(product, images, arch)}
    else:
        found = image_discovery.suggestions(target, images, arch)
    chosen = {}
    for name, matches in sorted(found.items()):
        if not matches:
            print("{}: nothing on '{}' looks like it".format(name, target))
            continue
        chosen[name] = matches[0]["id"]
        for position, image in enumerate(matches[:5]):
            print("{}: {} {} ({})".format(name, "->" if position == 0 else "  ", image["id"], image["name"]))
    if write and chosen:
        print("stored {} product(s) in {}".format(len(chosen), image_discovery.record(target, chosen, arch)))
    return 0


def deploy_block(answers: dict, filesystems: str) -> dict:
    """
    The catalogue "deploy" block for an image, from what probe found in it: `answers` maps each PROBE_PATHS name to
    whether it is there, `filesystems` is guestfish's list-filesystems output. Only what differs from a lab's own
    defaults (UEFI boot, NetworkManager) is named.
    """
    if answers.get("ignition") or answers.get("ignition_dracut") or answers.get("combustion"):
        block = {"config_method": {"default": "", "supported": ["", "virt_customize"]}}
    elif answers.get("cloud_init"):
        block = {"config_method": {"default": "cloud-init", "supported": ["cloud-init", "virt_customize"]}}
    else:
        block = {"config_method": {"default": "virt_customize", "supported": ["virt_customize"]}}
    if "vfat" not in filesystems:
        block["VM_BOOT"] = {"default": "bios", "supported": ["bios", "firmware=bios"]}
    if answers.get("netplan"):
        block["network_renderer"] = "networkd"
    elif answers.get("sysconfig") and not answers.get("network_manager"):
        block["network_renderer"] = "sysconfig"
    return block


def probe(host: str, image: str) -> int:
    """Print the "deploy" block image file `image` in `host`'s ISO_LOC needs, read with guestfish on that host."""
    import primary
    from lab_creation import ssh_run

    iso_loc = primary.load_defaults().get("ISO_LOC", "/var/lib/libvirt/images/sources")
    path = shlex.quote(image if "/" in image else "{}/{}".format(iso_loc, image))
    checks = " : ".join("{} {}".format(command, target) for _, command, target in PROBE_PATHS)
    script = ("set -e\nguestfish --ro -a {path} run : list-filesystems\necho ---\n"
              "guestfish --ro -a {path} -i {checks}\n").format(path=path, checks=checks)
    result = ssh_run(host, "bash -s", input_text=script, check=False, capture=True)
    if result.returncode != 0 or "---" not in (result.stdout or ""):
        print("could not inspect {} on {}: {}".format(image, host, (result.stderr or result.stdout or "").strip()),
              file=sys.stderr)
        return 1
    filesystems, _, answered = result.stdout.partition("---")
    values = [line.strip() == "true" for line in answered.split()]
    answers = dict(zip((name for name, _, _ in PROBE_PATHS), values))
    try:
        import yaml
    except ImportError:
        print("PyYAML is required to print the block", file=sys.stderr)
        return 1
    print(yaml.safe_dump({"deploy": deploy_block(answers, filesystems)}, sort_keys=True, default_flow_style=False), end="")
    return 0


def main(argv: list) -> int:
    """Run the subcommand `argv` names; print the help with no subcommand."""
    parser = argparse.ArgumentParser(prog="lab_image_catalogue.py", add_help=False)
    parser.add_argument("--help", "-h", action="store_true")
    parser.add_argument("command", nargs="?", choices=("list", "discover", "probe"))
    parser.add_argument("arguments", nargs="*")
    parser.add_argument("--cloud-account", default="")
    parser.add_argument("--product", default="")
    parser.add_argument("--arch", default="x86_64", choices=("x86_64", "arm64"))
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if args.help or not args.command:
        print(__doc__.strip())
        return 0
    if args.command == "list":
        return list_products()
    if args.command == "discover":
        if not args.cloud_account:
            parser.error("discover needs --cloud-account <name>")
        return discover(args.cloud_account, args.product, args.arch, args.write)
    if len(args.arguments) != 2:
        parser.error("probe needs <kvm host> <image file>")
    return probe(args.arguments[0], args.arguments[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
