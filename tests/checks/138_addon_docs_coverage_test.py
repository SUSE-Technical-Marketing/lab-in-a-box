#!/usr/bin/env python3.11
# An add-on that is not in the documentation, in every language, fails here; so does a documented add-on
# counter that no longer matches the number of add-ons — see 138_addon_docs_coverage.sh.
#
# The counter is marked in its own text so that it can be found without knowing the language: the eight
# documentation sources carry <span data-addon-count>N</span> and README.md carries <!-- addon-count -->N.
# Both the sources in docs/src/ and the pages built from them in docs/ are checked, so a documentation
# change that was never rebuilt with docs/build_docs.py fails too. Of a language's built pages, the add-on
# page (available-addons.html) holds the rows and the overview (index.html) the counter; English is built
# into docs/, every other language into docs/<language>/.
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

LANGUAGES = ("index", "es", "de", "fr", "ja", "zh-CN", "pt-BR", "ar")

# A table cell naming an add-on, linked to its upstream project or not.
_CELL = "<td>(?:<a href=\"[^\"]*\">)?<code>{}</code>(?:</a>)?</td>"
_HTML_COUNTER = re.compile(r"<span[^>]*\bdata-addon-count\b[^>]*>\s*(\d+)\s*</span>")
_README_COUNTER = re.compile(r"<!--\s*addon-count\s*-->\s*\**(\d+)")

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


def addon_names():
    """Every add-on the repository ships, by the name a lab definition uses in its addons[] list."""
    return sorted(p.name[len("install_"):] for p in (_REPO / "scripts").glob("install_*"))


def documented(text, name):
    """Whether `name` has a row of its own in an add-on table of this page."""
    return re.search(_CELL.format(re.escape(name)), text) is not None


addons = addon_names()
check("the add-ons were found at all", len(addons) >= 90)
check("no add-on name is empty", all(addons))

def read(page):
    """The text of `page`, or None after failing the check when it does not exist."""
    if page.is_file():
        return page.read_text(encoding="utf-8")
    check("{} exists".format(page.relative_to(_REPO)), False)
    return None


def check_rows(page):
    """Every add-on has a row in `page`."""
    text = read(page)
    if text is None:
        return
    missing = [name for name in addons if not documented(text, name)]
    check("{}: every add-on has a row ({} undocumented: {})".format(
        page.relative_to(_REPO), len(missing), ", ".join(missing[:8]) or "none"), not missing)


def check_counter(page):
    """`page` carries one marked add-on counter, and it says how many add-ons there are."""
    text = read(page)
    if text is None:
        return
    where = page.relative_to(_REPO)
    counters = _HTML_COUNTER.findall(text)
    check("{}: exactly one marked add-on counter, found {}".format(where, len(counters)),
          len(counters) == 1)
    if len(counters) == 1:
        check("{}: the counter says {} but there are {} add-ons".format(
            where, counters[0], len(addons)), int(counters[0]) == len(addons))


for language in LANGUAGES:
    source = _REPO / "docs" / "src" / "{}.html".format(language)
    built = _REPO / "docs" if language == "index" else _REPO / "docs" / language
    check_rows(source)
    check_counter(source)
    check_rows(built / "available-addons.html")
    check_counter(built / "index.html")

readme = _REPO / "README.md"
text = readme.read_text(encoding="utf-8")
counters = _README_COUNTER.findall(text)
check("README.md: exactly one marked add-on counter, found {}".format(len(counters)),
      len(counters) == 1)
if len(counters) == 1:
    check("README.md: the counter says {} but there are {} add-ons".format(counters[0], len(addons)),
          int(counters[0]) == len(addons))

if failures:
    print("\n{} add-on documentation check(s) failed".format(len(failures)))
    sys.exit(1)
print("all {} add-ons are documented in {} languages, source and built, and every counter matches".format(
        len(addons), len(LANGUAGES)))
