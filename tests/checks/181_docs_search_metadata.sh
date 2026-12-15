#!/bin/bash
# What docs/build_docs.py writes for search engines and link previews: every page names its own language, address
# and description; the translated pages name each other; sitemap.xml lists every page and robots.txt names the
# sitemap. Builds a copy of docs/ and media/, never the repository's own.
# Independent container — see tests/run_tests.sh.
# Tests-paths: docs/build_docs.py docs/src/
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit

_site=$(mktemp -d)
cp -r docs media "$_site"/ || exit 1
python3.11 "$_site/docs/build_docs.py" > /dev/null || { echo "FAIL: docs/build_docs.py did not build"; exit 1; }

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
    return re.findall(pattern, page)


pages = [out for source, out, _ in build_docs.PAGES if source is not None]
translated = build_docs.translations()
check("eight translated pages", len(translated) == 8)

for out in pages:
    page = (docs / out).read_text(encoding="utf-8")
    lang = build_docs.LANGUAGES[out][0]
    url = build_docs.page_url(out)
    check(out + " names its language", '<html lang="{}">'.format(lang) in page)
    check(out + " has one canonical address, its own", attr(page, r'<link rel="canonical" href="([^"]+)">') == [url])
    check(out + " gives its address to link previews", '<meta property="og:url" content="{}">'.format(url) in page)
    title = attr(page, r"<title>(.*?)</title>")
    check(out + " has a title that says more than the product's name", len(title) == 1 and len(title[0]) > 20)
    described = attr(page, r'<meta name="description" content="([^"]*)">')
    check(out + " has a description within the limit",
          len(described) == 1 and 50 <= len(described[0]) and len(build_docs.summary(described[0])) <= 160)
    alternates = attr(page, r'<link rel="alternate" hreflang="([^"]+)" href="([^"]+)">')
    if build_docs.LANGUAGES[out][2]:
        wanted = [(code, build_docs.page_url(other)) for code, other in translated]
        check(out + " names every translation and the fallback",
              alternates == wanted + [("x-default", build_docs.SITE_URL)])
    else:
        check(out + " names no translation, having none", alternates == [])

titles = [build_docs.head_title(out, label) for _, out, label in build_docs.PAGES if out in pages]
check("no two pages share a title", len(set(titles)) == len(titles))

index = (docs / "index.html").read_text(encoding="utf-8")
software = attr(index, r'<script type="application/ld\+json">(.*?)</script>')
check("the English page describes the software", len(software) == 1)
if software:
    data = json.loads(software[0])
    check("the software description is complete",
          data.get("@type") == "SoftwareApplication" and data.get("url") == build_docs.SITE_URL
          and data.get("inLanguage") == [code for code, _ in translated])

sentence = "The first sentence says what the product does, in enough words to stand alone."
check("a long lead is cut after a whole sentence", build_docs.summary(sentence + " " + "word " * 60) == sentence)
check("a first sentence too short to describe the page is not used alone",
      len(build_docs.summary("Short. " + "word " * 60)) > 100)
check("a lead with no sentence end is cut after a whole word and marked",
      build_docs.summary("word " * 60).endswith("word…") and len(build_docs.summary("word " * 60)) <= 160)
check("a short lead is kept whole, without its markup", build_docs.summary("<b>Short</b> lead.") == "Short lead.")

sitemap = xml.dom.minidom.parse(str(docs / "sitemap.xml"))
listed = [node.firstChild.data for node in sitemap.getElementsByTagName("loc")]
check("the sitemap lists every page once", listed == [build_docs.page_url(out) for _, out, _ in build_docs.PAGES])
robots = (docs / "robots.txt").read_text(encoding="utf-8")
check("robots.txt admits crawlers and names the sitemap",
      "User-agent: *\nAllow: /\n" in robots and "Sitemap: {}sitemap.xml".format(build_docs.SITE_URL) in robots)

for what in failed:
    print("FAIL: " + what)
print("docs search metadata: {} failed".format(len(failed)) if failed else "all docs search metadata checks passed")
sys.exit(1 if failed else 0)
PY
