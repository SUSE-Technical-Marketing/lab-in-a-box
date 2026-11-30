#!/usr/bin/env python3
# The shipped example labs pass the preflight — see 162_examples_preflight.sh.
import io
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.argv[0] = str(_REPO / "scripts" / "examples-preflight")
sys.path.insert(0, str(_REPO / "libs"))

import lab_creation as lc  # noqa: E402
import primary  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


# The provisioning templates the preflight looks for under LAB_SETUP_PATH; empty is enough for it.
setup = tempfile.mkdtemp()
for part, files in (("ignition", ["template"]), ("combustion", ["template"]), ("install_iso", ["template_autoyast"]),
                    ("cloud-init", ["template_user-data", "template_network-config", "template_meta-data"])):
    os.makedirs(os.path.join(setup, part))
    for name in files:
        open(os.path.join(setup, part, name), "w").close()

# One credential of each external kind the examples use, under the default store the add-ons' own --validate reads,
# and no other: an example that names an account of its own, rather than letting the only one of its kind be found,
# fails here, and so does a "??name" placeholder asking for a kind not listed.
store = Path(primary.credentials_dirs()[0])
store.mkdir(parents=True, exist_ok=True)
(store / "scc-lab.yaml").write_text("credential_kind: scc\nscc_user: u\nscc_password: p\nscc_regcode: r\n")
(store / "appcollection-lab.yaml").write_text(
    "credential_kind: appcollection\nappcollection_user: u\nappcollection_password: p\n")
(store / "vhm_aws-lab.yaml").write_text(
    "credential_kind: vhm_aws\nvhm_aws_access_key_id: a\nvhm_aws_secret_access_key: b\n")
(store / "aws-lab.json").write_text('{"cloudtype": "aws", "AWS_REGION": "eu-west-1"}')
for kind, field in (("anthropic", "anthropic_api_key"), ("openrouter", "openrouter_api_key"), ("buffer", "buffer_api_key")):
    (store / "{}-lab.yaml".format(kind)).write_text("credential_kind: {}\n{}: k\n".format(kind, field))
config = {"REMOTE_HOST": "hv1", "VIRT_SRV": "qemu+ssh://root@hv1/system", "CREDENTIALS_PATH": str(store)}

examples = sorted((_REPO / "examples").glob("*.json*"))
check("the shipped examples were found", len(examples) >= 8)
for path in examples:
    out = io.StringIO()
    try:
        with redirect_stdout(out):
            ok = lc.validate_lab_definition(primary.load_definition(str(path)), config, "/iso", setup,
                                            host_checks=False, read_credentials=False)
    except SystemExit as e:
        ok = False
        out.write("ERROR: exited: {}\n".format(e))
    errors = [line.strip() for line in out.getvalue().splitlines() if "ERROR" in line]
    check("{} passes the preflight: {}".format(path.name, " | ".join(errors[:4])), ok)
    stray = lc.placeholder_warnings(primary.load_definition(str(path)))
    check("{} has a placeholder only where a credential fills it: {}".format(path.name, " | ".join(stray)), not stray)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all {} example labs pass the preflight".format(len(examples)))
