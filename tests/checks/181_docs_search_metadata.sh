#!/bin/bash
# What docs/build_docs.py builds: one page per topic and language, each with its own title, description, language
# and address, naming its translations; the same row of tabs on every page; no link or anchor that leads nowhere;
# the single-page addresses forwarded; sitemap.xml listing every page and robots.txt naming the sitemap; and the
# pages in docs/ being what the builder writes from docs/src/ today; and every translation being up to date with the
# English document (docs/translate.py status). Builds a copy of docs/ and media/, never the
# repository's own.
# Independent container — see tests/run_tests.sh.
# Tests-paths: docs/ media/
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

_site=$(mktemp -d)
cp -r docs media "$_site"/ || exit 1
python3.11 "$_site/docs/build_docs.py" > /dev/null || { echo "FAIL: docs/build_docs.py did not build"; exit 1; }

_stale=$(diff -rq -x __pycache__ docs "$_site/docs")
if [[ -n "$_stale" ]]; then
    echo "FAIL: docs/ is not what docs/build_docs.py builds; run it and commit the result:"
    echo "$_stale" | head -20
    exit 1
fi

if ! _behind=$(python3.11 "$_site/docs/translate.py" status --check); then
    echo "FAIL: translations behind the English documents; see python3 docs/translate.py --help:"
    echo "$_behind"
    exit 1
fi

python3.11 - "$_site/docs" <<'PY'
import json
import re
import sys
import xml.dom.minidom
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import build_docs

docs = Path(sys.argv[1])
failed = []


def check(what, ok):
    if not ok:
        failed.append(what)


def attr(page, pattern):
    return re.findall(pattern, page, flags=re.DOTALL)


pages = [(language, slug, build_docs.page_path(language, slug))
         for language in build_docs.LANGUAGES for slug in build_docs.SLUGS]
check("eight languages, each with every topic and guide",
      len(pages) == 8 * (len(build_docs.TOPICS) + len(build_docs.GUIDES)))
for language in build_docs.LANGUAGES:
    check(language.code + " has a name for every tab", len(build_docs.TABS[language.code]) == len(build_docs.SLUGS) + 1)

titles = {}
for language, slug, path in pages:
    page = (docs / path).read_text(encoding="utf-8")
    url = build_docs.page_url(path)
    check(path + " names its language", '<html lang="{}"'.format(language.code) in page)
    check(path + " has one canonical address, its own", attr(page, r'<link rel="canonical" href="([^"]+)">') == [url])
    check(path + " gives its address to link previews", '<meta property="og:url" content="{}">'.format(url) in page)
    title = attr(page, r"<title>(.*?)</title>")
    check(path + " has one title", len(title) == 1)
    titles.setdefault(language.code, []).extend(title)
    described = attr(page, r'<meta name="description" content="([^"]*)">')
    check(path + " has a description within the limit", len(described) == 1 and 20 <= len(described[0])
          and len(build_docs.summary(described[0])) <= build_docs.DESCRIPTION_LIMIT)
    check(path + " has one page heading", len(attr(page, r"<h1[ >]")) == 1)
    wanted = [(other.code, build_docs.page_url(build_docs.page_path(other, slug))) for other in build_docs.LANGUAGES]
    wanted.append(("x-default", build_docs.page_url(build_docs.page_path(build_docs.DEFAULT_LANGUAGE, slug))))
    check(path + " names the same page in every language and the fallback",
          attr(page, r'<link rel="alternate" hreflang="([^"]+)" href="([^"]+)">') == wanted)
    tabs = attr(page, r'<nav class="tabs"[^>]*>(.*?)</nav>')
    check(path + " carries a tab per topic and guide, its own marked",
          len(tabs) == 1 and tabs[0].count("<a ") == len(build_docs.SLUGS) + 1
          and len(attr(tabs[0] if tabs else "", r'<a href="([^"]+)" aria-current="page">')) == 1)
    switch = attr(page, r'<nav aria-label="[^"]*">(.*?)</nav>')
    check(path + " offers the same page in every language",
          len(switch) == 1 and switch[0].count(slug + ".html") == len(build_docs.LANGUAGES))
    check(path + " is set right to left when its language is",
          ('<html lang="{}" dir="rtl">'.format(language.code) in page) == (language.code in build_docs.RIGHT_TO_LEFT))

for code, found in titles.items():
    check("no two pages in {} share a title".format(code), len(set(found)) == len(found))

built = [path for _, _, path in pages]
texts = {path: (docs / path).read_text(encoding="utf-8") for path in built}
broken = []
for path, page in texts.items():
    for ref in attr(page, r'\bhref="([^"]+)"'):
        if ref.startswith(("http", "mailto")) or ref == "#top" or "lab-builder/" in ref:
            continue
        file, _, anchor = ref.partition("#")
        target = (docs / path).parent / file if file else docs / path
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            broken.append("{} -> {}".format(path, ref))
        elif anchor and 'id="{}"'.format(anchor) not in target.read_text(encoding="utf-8"):
            broken.append("{} -> {}".format(path, ref))
check("no link or anchor leads nowhere ({}: {})".format(len(broken), ", ".join(broken[:5]) or "none"), not broken)

sections = build_docs.split_sections((docs / "src" / "index.html").read_text(encoding="utf-8"))[1]
published = {name for topic in build_docs.TOPICS for name in topic.sections} | set(build_docs.UNPUBLISHED_SECTIONS)
check("every section of the source belongs to a topic or is named as unpublished ({})".format(
    ", ".join(sorted(set(sections) - published)) or "none"), set(sections) <= published)

check("the one-column layout comes after the general one, which would override it",
      0 < build_docs.STYLE.index("\n.layout {") < build_docs.STYLE.index("\n.layout--plain {"))

for language in build_docs.LANGUAGES[1:]:
    old = (docs / (language.code + ".html")).read_text(encoding="utf-8")
    check(language.code + ".html forwards to the language's pages",
          '<link rel="canonical" href="{}">'.format(
              build_docs.page_url(build_docs.page_path(language, build_docs.OVERVIEW))) in old
          and '"quick-start": "quick-start"' in old and "location.replace" in old)
index = texts["index.html"]
check("the first page forwards an anchor another page holds", '"quick-start": "quick-start"' in index)

software = attr(index, r'<script type="application/ld\+json">(.*?)</script>')
check("the first page, and no other, describes the software",
      len(software) == 1 and sum("application/ld+json" in page for page in texts.values()) == 1)
if software:
    data = json.loads(software[0])
    check("the software description is complete",
          data.get("@type") == "SoftwareApplication" and data.get("url") == build_docs.SITE_URL
          and data.get("inLanguage") == [language.code for language in build_docs.LANGUAGES])

sentence = "The first sentence says what the product does, in enough words to stand alone."
check("a long lead is cut after a whole sentence", build_docs.summary(sentence + " " + "word " * 60) == sentence)
check("a first sentence too short to describe the page is not used alone",
      len(build_docs.summary("Short. " + "word " * 60)) > 100)
check("a lead with no sentence end is cut after a whole word and marked",
      build_docs.summary("word " * 60).endswith("word…") and len(build_docs.summary("word " * 60)) <= 160)
check("a short lead is kept whole, without its markup", build_docs.summary("<b>Short</b> lead.") == "Short lead.")

sitemap = xml.dom.minidom.parse(str(docs / "sitemap.xml"))
listed = [node.firstChild.data for node in sitemap.getElementsByTagName("loc")]
check("the sitemap lists every page once",
      sorted(listed) == sorted(build_docs.page_url(path) for path in built + [build_docs.LAB_BUILDER]))
robots = (docs / "robots.txt").read_text(encoding="utf-8")
check("robots.txt admits crawlers and names the sitemap",
      "User-agent: *\nAllow: /\n" in robots and "Sitemap: {}sitemap.xml".format(build_docs.SITE_URL) in robots)

for what in failed:
    print("FAIL: " + what)
print("docs search metadata: {} failed".format(len(failed)) if failed else "all docs search metadata checks passed")
sys.exit(1 if failed else 0)
PY
