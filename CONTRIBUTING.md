# Contributing to lab-in-a-box

Thanks for considering a contribution. This project welcomes bug reports,
add-ons, documentation fixes, and test coverage. This guide covers the
mechanics of getting a change in; see the [README](README.md) for how the
project itself is put together (architecture, lab definition format,
available commands and add-ons).

By participating, you're expected to follow the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Before you start

- Check open [issues](../../issues) and [pull requests](../../pulls) — someone
  may already be working on the same thing.
- For a substantial change (a new backend, a new provisioning method, a
  restructuring of a shared library), open an issue first to discuss the
  approach before writing code. Small fixes and new add-ons can go straight
  to a pull request.

## Development setup

```shell
git clone https://github.com/SUSE-Technical-Marketing/lab-in-a-box.git
cd lab-in-a-box
git config core.hooksPath .githooks   # runs the test suite before every commit
```

You'll need `python3.11` and `podman` locally (see
[Dependencies](README.md#dependencies) in the README). There is no separate
package install step — the project has no external Python dependencies
beyond the standard library.

## Making a change

```mermaid
flowchart LR
    A["Branch off dev"] --> B["Make the change"]
    B --> C["Add/update tests<br/>under tests/checks/"]
    C --> D{"Schema or web UI<br/>affected?"}
    D -- yes --> E["Update scripts/lab_schema<br/>+ the web UI, same change"]
    D -- no --> F["tests/run_tests.sh"]
    E --> F
    F --> G["Open a PR"]
```

1. Create a branch off `dev` (not `main` — `main` tracks released state).
2. Make your change. Match the style of the surrounding code:
   - Python targets **3.11**, stdlib-only. No new third-party dependency
     without discussing it in an issue first.
   - Every `scripts/install_<addon>` is self-contained and follows the
     same pattern: a `# JSON section: "<name>" — configurable keys: ...`
     comment block at the top (this is what `--schema`/the web UI read to
     build forms), then `import addon_common`/`primary`/`k8s` from `libs/`,
     then the actual work over SSH. Look at a small existing add-on (e.g.
     `install_argocd`) before writing a new one.
   - Logic used by more than one script belongs in `libs/`, not copy-pasted.
   - Don't use a fixed `sleep()` to wait on something coming up (a reboot, a
     service, an API) — poll for the actual condition instead
     (`check_ssh_conn`, a status field, etc).
3. Add or update tests under `tests/checks/` — see [Testing](#testing)
   below. A new library or script gets its own `NN_name.sh` +
   `NN_name_test.py` pair, following the numbering and structure of an
   existing one.
4. If your change affects a script's own configuration schema (new field,
   new JSON section) or anything the web UI reads, update
   `scripts/lab_schema` and the web UI in the **same** change — see
   [Web UI (lab-builder)](README.md#web-ui-lab-builder).

   > [!WARNING]
   > A schema change that isn't reflected in the UI is treated as incomplete.

5. If your change touches a schema, record its new version — see
   [Schema versions](#schema-versions). This is mandatory.
6. Run the full test suite before opening a PR:
   ```shell
   tests/run_tests.sh
   ```

## Schema versions

Every schema lab-in-a-box reads has a version, `MAJOR.MINOR`: the lab
definition, every add-on's section, and every configuration file
(`lab_creation.cfg`, `lab_creation.defaults`, `lab.cfg`, the
harvester-cluster JSON and the credentials files). Where each one declares
it:

| Schema | Name | Declared in |
|---|---|---|
| Lab definition | `lab` | `LAB_SCHEMA_VERSION` in `libs/lab_schema_base.py` |
| Add-on section | `addon:<name>` | the add-on's `schema_version`; for a Python add-on, the `# Schema version: M.m` line above its `# JSON section:` block |
| `lab_creation.cfg` | `config:lab_creation.cfg` | `# Schema version:` line of `templates/lab_creation.cfg.example` |
| `lab_creation.defaults` | `config:lab_creation.defaults` | `# Schema version:` line of `lab_creation.defaults` |
| `lab.cfg` | `config:lab.cfg` | `# Schema version:` line of `setup_demo_server/lab.cfg.template` |
| harvester-cluster JSON | `config:harvester-cluster.json` | `schema_version` key of `templates/harvester-cluster.json.example` |
| Credentials files | `config:credentials` | `CREDENTIALS_SCHEMA_VERSION` in `scripts/setup_credentials.py` |

`schemas/compatibility.json` lists every version of every schema and says
whether it breaks compatibility with the version before it.
`schemas/snapshots/` holds the fields of each version.

The rules:

1. **Any change to a schema raises its version.** That covers a field
   added, removed or renamed, a changed type, default, option list, pattern,
   range or required flag, and a changed meaning of a field or of leaving it
   unset.
2. **A change is breaking when a file written for the previous version may
   not work, or may do something else, under the new one.** For example: a
   field removed or renamed, a type changed, a field that became required,
   an option no longer accepted, a default or the behaviour of an unset
   field changed. A breaking change raises `MAJOR` and resets `MINOR` (1.4
   to 2.0). Any other change raises `MINOR` by one (1.4 to 1.5).
3. **Every breaking change comes with its migration, in the same change.**
   Add a step to `libs/migrations.py` that rewrites a file from the old form
   to the new one (changing only what is still in the old form, so running
   it twice changes nothing), register it in `MIGRATIONS`, and name it in
   the version's entry. `migrate_config.py` applies it to users' files.
4. **Record the version.** After raising the declared version, run:
   ```shell
   scripts/schema_versions.py diff addon:rancher     # what changed since the last recorded version
   scripts/schema_versions.py record addon:rancher "What changed, in one sentence." [--migration rancher_2_0]
   ```
   `record` stores the snapshot and adds the entry to
   `schemas/compatibility.json`.

What a field declares is enforced, so declare it accurately: `libs/schema_validate.py`
checks every value in a lab definition against its field's `type`, `enum`,
`pattern`, `min` and `max` — from `setup_lab.py`'s preflight, each add-on's
`--validate` and the web UI alike. A value written as a `??name` placeholder is
resolved later and is never checked.

Check 80 (`tests/checks/80_schema_versions.sh`) fails when a schema changed
without a new recorded version, when a compatible version contains a
breaking change (a field removed, retyped or made required, an option
dropped), or when a breaking version has no migration step. Changes it
cannot detect itself, such as a new default or a changed meaning, are
yours to classify by rule 2.

A lab definition records the versions it was written for in its top-level
`schema_versions` object (the web UI writes it); a configuration file in
its `# Schema version:` line or `schema_version` key. A file that records
none counts as version 1.0. `setup_lab.py`, `setup_vm.py` and
`setup_automation_node.py` migrate a lab definition that still needs it:
they warn once per change, save the result to
`<file>.system_modified.<fmt>` (the original is never written) and carry
on with that file, which is also what every add-on of the run reads.
Replacing the original with it stops the warnings.

## Testing

Every check runs in its own disposable `podman` container — see
[Testing](README.md#testing) in the README for the full rationale. To add a
new check, drop an executable script into `tests/checks/`; it's picked up
automatically, no wiring needed. Mocked-SSH unit tests (the `*_test.py`
files) should not require real network access or a real hypervisor — mock
the SSH/subprocess boundary, not the logic under test.

CI (`.github/workflows/ci.yml`) runs the same suite on every push and pull
request, plus a couple of fast standalone checks (byte-compiling everything
on Python 3.11, and confirming every add-on prints its schema) for quicker
feedback than waiting on the full container run.

> [!TIP]
> If your change touches one of the documented [Examples](README.md#examples),
> also run its real-hardware deploy+check test under `tests/examples/`
> (`tests/examples/run_example.sh <name>`) before opening the PR — these need
> a real KVM hypervisor, so they're not part of `tests/run_tests.sh`'s
> automatic sweep, but they're the only thing that actually confirms the
> example still deploys into a *working* cluster/VM, not just that
> `setup_lab.py` exits 0. See [tests/examples/README.md](tests/examples/README.md).

> [!TIP]
> If your change touches a product name in `templates/images.json` (the image catalogue), run
> `scripts/check_cloud_images.py` against a real account
> (`--region`/`--profile`/`--product`). The container checks fake the AWS
> calls, so they prove the resolution logic and never the catalogue itself: a
> vendor renaming its images passes every one of them and fails only in a real
> lab. It exits 0 and checks nothing when no credentials are configured.

> [!TIP]
> If your change touches how a DNS zone is written to another server
> (`libs/services.py`'s `server` arguments, `libs/dns_zone.py`), run
> `scripts/check_dns_masters.py <disposable server>` against a throwaway VM
> running BIND. The container checks fake every zone file, so they prove the
> shape of a zone and never that a given distribution's named will read it: a
> zone under `/var/lib/named` is denied by AppArmor on Debian and Ubuntu and
> passed every container check. It never touches this host's own BIND, and
> prints its help and exits 0 with no server given.

## Documentation

The site is built from the HTML sources in `docs/src/`: one document and two guides per language, English being
`index.html`, `webui.html` and `addons.html`. Change the English sources, bring the translations up to date, rebuild,
and commit the sources together with the built pages:

```shell
python3.11 docs/translate.py status            # how many texts each translation lacks
python3.11 docs/translate.py export es > es.json
# give every entry of "texts" in es.json its translation, as "to"
python3.11 docs/translate.py import es.json
python3.11 docs/build_docs.py
```

A worksheet holds only the texts that are new or changed, with their markup and code as placeholders (`{0}`), the
former translation where there is one, and the wording the project uses for the terms that occur
(`docs/src/glossary.json`). That keeps a translation small, whether a person, a language model or a translation
service fills it in. Do not edit a translated document to follow an English change by hand: the tool records which
English text each translation belongs to (`docs/src/translations.json`), and would list the text again. Correcting the
wording of a translation by hand is fine.

Check 181 fails when a translation is behind or when the built pages are not what the sources produce.

## Commit messages

Short, imperative, factual: `Add X`, `Fix Y`, `Retire Z`. Explain *why* in
the body if it isn't obvious from the diff. No trailing "summary of changes"
boilerplate.

## Pull requests

- Keep a PR focused on one change. A drive-by fix found while working on
  something else is fine to mention, but a large unrelated refactor should
  be its own PR.
- Fill in the PR template — what changed, why, and how it was tested (unit
  tests, and live-tested against real hardware if applicable).
- CI must be green before merge.

## Adding a new add-on

See [Available addons](README.md#available-addons) and
[Lab definition format](README.md#lab-definition-format) in the README for
the JSON shape add-ons plug into. In short:

1. Create `scripts/install_<name>` following the pattern of an existing
   add-on (self-contained, `# Schema version: 1.0` line and `# JSON section:`
   doc comment, `addon_common` dispatch for `--help`/`--version`/`--schema`).
   Record its first version with
   `scripts/schema_versions.py record addon:<name> "First recorded version."`
   (see [Schema versions](#schema-versions)).
2. Add templates under `templates/addons/<name>/` if the add-on needs any.
   If it sets an ingress host or prints a URL under the lab domain, register
   that name with `addon_common.register_service_dns(definition, clu_name, fqdn)`;
   check 85 enforces it.
3. Add `"<name>"` to the `addons` array of a test lab JSON to exercise it.
4. Add a test under `tests/checks/`.

`install_automation_node_scripts.sh`'s deploy loop and the web UI both
discover a new add-on automatically — no separate registration step.

## Adding a new compute backend

A backend is a `VMBackend` subclass (`libs/backend_base.py`) in its own `libs/backend_<name>.py`, declaring its
`NAME` and listed in `BACKENDS` in `libs/backends.py`. What the rest of the code needs to know about a backend is
declared by its class (`CLOUD`, `HYPERVISOR`, `CATALOGUE_NAME`, `OWN_IMAGE_ID` and the other capability attributes of
`VMBackend`): nothing outside its module compares its name or tests for its class, which check 179 enforces. Open an issue first (see
[Before you start](#before-you-start)). One rule is mandatory and enforced by check 171:

**Every cloud backend prices its own nodes.** It overrides `VMBackend.hourly_cost()` in the same change that adds
it, so the lab cost estimate (`estimate_lab_cost.py`, `libs/lab_cost.py`) covers it from its first release.

1. Return cost lines built with `libs/cloud_prices.py` (`line()`, `priced()`): the compute, the disk where the
   provider bills it apart from the instance, and the public address where that has a price of its own.
2. Read every price from the provider's own price mechanism, for the instance type `create_vm()` would create,
   honouring `cloud_instance_type`. Do not ship a price table.
3. A price the provider does not give is an unknown line with a note saying why. Never leave the line out and
   never assume a value. A provider with no price mechanism at all returns one unknown compute line.
4. State in the method's docstring where the prices come from and which permission reading them needs.
5. Add the backend to the table in the docs' "What a lab costs on a cloud" section, in every language, and cover
   the method in `tests/checks/169_cloud_prices_test.py` against a faked provider.

## Reporting bugs / requesting features

Use the issue templates. For anything that looks like a **security**
vulnerability (as opposed to one of the project's *intentionally* insecure
demo add-ons — see [SECURITY.md](SECURITY.md) for that distinction), please
follow the reporting process there instead of a public issue.
