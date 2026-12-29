#!/usr/bin/env python3
# tests/select_checks.py — see 160_select_checks.sh. Runs against a temporary checks directory.
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "tests"))

import select_checks  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


tmp = Path(tempfile.mkdtemp())
select_checks.CHECKS_DIR = tmp
(tmp / "01_lib.sh").write_text("#!/bin/bash\n# Tests-paths: libs/foo.py scripts/\npython3 tests/checks/01_lib_test.py\n"
                                "python3 tests/checks/01_other_name_test.py\n")
(tmp / "02_web.sh").write_text("#!/bin/bash\n# Tests-paths: webui/htdocs/app.js\nnode tests/checks/02_web_smoke.js\n")
(tmp / "03_always.sh").write_text("#!/bin/bash\npython3 tests/checks/03_always_test.py\n")
(tmp / "04_docs.sh").write_text("#!/bin/bash\n# Tests-paths: docs/build_docs.py docs/src/ README.md\n")


def chosen(*changed):
    return select_checks.select(list(changed))


check("a declared path selects its check, and an undeclared check always runs",
      chosen("libs/foo.py") == ["01_lib.sh", "03_always.sh"])
check("a declared directory selects every file under it", chosen("scripts/install_x") == ["01_lib.sh", "03_always.sh"])
check("a file nothing declares selects only the checks that always run", chosen("libs/bar.py") == ["03_always.sh"])
check("a check's own .sh selects it", chosen("tests/checks/02_web.sh") == ["02_web.sh", "03_always.sh"])
check("a test file its .sh names selects it, whatever that file is called",
      chosen("tests/checks/01_lib_test.py") == ["01_lib.sh", "03_always.sh"]
      and chosen("tests/checks/01_other_name_test.py") == ["01_lib.sh", "03_always.sh"]
      and chosen("tests/checks/02_web_smoke.js") == ["02_web.sh", "03_always.sh"])
check("a file of the same name outside tests/checks selects nothing extra",
      chosen("webui/01_lib_test.py") == ["03_always.sh"])
everything = ["01_lib.sh", "02_web.sh", "03_always.sh", "04_docs.sh"]
check("a harness change selects every check", chosen("tests/run_tests.sh") == everything)
check("no changed files selects every check", chosen() == everything)
check("a documentation change selects the checks that declare it and no check that declares nothing",
      chosen("docs/src/es.html") == ["04_docs.sh"] and chosen("README.md", "docs/build_docs.py") == ["04_docs.sh"])
check("a documentation change no check declares selects nothing",
      chosen("CHANGELOG.md") == [] and chosen("media/NUC.jpg", "docs/assets/hero.js") == [])
check("documentation changed together with code selects as code does",
      chosen("docs/src/es.html", "libs/bar.py") == ["03_always.sh", "04_docs.sh"])

select_checks.CHECKS_DIR = _REPO / "tests" / "checks"
real = [p for p in select_checks.CHECKS_DIR.iterdir() if p.is_file() and p.suffix != ".sh"]
unowned = [p.name for p in real if not any(select_checks.tests_itself(s, "tests/checks/" + p.name)
                                            for s in select_checks.CHECKS_DIR.glob("*.sh"))]
check("every file of tests/checks is named by some check, so changing it runs that check: {}".format(
    ", ".join(sorted(unowned)) or "all named"), not unowned)

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all select_checks checks passed")
