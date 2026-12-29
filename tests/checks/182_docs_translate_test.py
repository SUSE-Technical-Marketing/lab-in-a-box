#!/usr/bin/env python3.11
# Unit tests for docs/translate.py — see 182_docs_translate.sh.
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "docs"))

import build_docs  # noqa: E402
import translate  # noqa: E402

failures = []


def check(desc, cond):
    if not cond:
        failures.append(desc)
        print("FAIL:", desc)


ENGLISH = """<h2 id="start">Quick start</h2>
<p>Run <code>setup_lab.py &lt;lab.json&gt;</code> on the <strong>automation VM</strong>.</p>
<pre><code>setup_lab.py my.json
</code></pre>
<ul>
<li>One file.</li>
<li>See the <a href="#more">details</a>.</li>
<li><code>a</code>, <code>b</code></li>
</ul>
"""
SPANISH = """<h2 id="start">Inicio rápido</h2>
<p>En la <strong>VM de automatización</strong>, ejecute <code>setup_lab.py &lt;lab.json&gt;</code>.</p>
<pre><code>setup_lab.py my.json
</code></pre>
<ul>
<li>Un archivo.</li>
<li>Consulte los <a href="#more">detalles</a>.</li>
<li><code>a</code>, <code>b</code></li>
</ul>
"""
GUIDE = "<p>A guide.</p>\n"
GLOSSARY = {"automation VM": {"es": "VM de automatización"}, "gateway": {"es": "puerta de enlace"}}

es = translate.language_named("es")
source = Path(tempfile.mkdtemp())


def place(english=ENGLISH, spanish=SPANISH):
    """Fresh documents in `source`: the English ones, and the Spanish ones adopted as their translation."""
    (source / "index.html").write_text(ENGLISH, encoding="utf-8")
    (source / "es.html").write_text(spanish, encoding="utf-8")
    for slug in ("webui", "addons"):
        (source / (slug + ".html")).write_text(GUIDE, encoding="utf-8")
        (source / (slug + ".es.html")).write_text("<p>Una guía.</p>\n", encoding="utf-8")
    (source / "glossary.json").write_text(json.dumps(GLOSSARY), encoding="utf-8")
    (source / "translations.json").write_text("{}", encoding="utf-8")
    left = translate.adopt(source, es)
    (source / "index.html").write_text(english, encoding="utf-8")
    return left


def listed():
    return translate.export_worksheet(source, es)["texts"]


def spanish():
    return (source / "es.html").read_text(encoding="utf-8")


def fill(**by_text):
    """The exported worksheet with a translation for each text, looked up by the start of its English."""
    worksheet = translate.export_worksheet(source, es)
    for entry in worksheet["texts"]:
        entry["to"] = next((to for start, to in by_text.items() if entry["en"].startswith(start)), "")
    return worksheet


def refused(worksheet):
    """The message `worksheet` is refused with, "" when it is accepted."""
    try:
        translate.import_worksheet(source, worksheet)
    except translate.TranslationError as error:
        return str(error)
    return ""


# ── nothing changed, nothing to translate ────────────────────────────────────
check("a translation with the English document's blocks is adopted whole", set(place().values()) == {0})
check("...and leaves nothing to translate", listed() == [])
check("...and no problem", translate.problems_of(source, es, translate.read_record(source)) == [])
check("splitting a document and joining it gives it back", "".join(translate.split_units(ENGLISH)) == ENGLISH)
place(english=ENGLISH.replace("on the <strong>", "on\n  the <strong>"))
check("wrapping an English text differently is no change", listed() == [])

# ── a changed text is the only one listed ────────────────────────────────────
place(english=ENGLISH.replace("Run <code>", "Always run <code>"))
texts = listed()
check("one changed sentence is one text to translate: {}".format(texts), len(texts) == 1)
check("its markup and code are placeholders",
      texts and texts[0]["en"] == "Always run {0} on the {1}automation VM{2}.")
check("the former translation comes along, with the same numbers for the same elements",
      texts and texts[0].get("old") == "En la {1}VM de automatización{2}, ejecute {0}.")
check("only the glossary terms that occur are given",
      translate.export_worksheet(source, es)["glossary"] == {"automation VM": "VM de automatización"})
check("status reports it", translate.problems_of(source, es, translate.read_record(source))
      == ["es.html: 1 text(s) to translate"])
before = spanish()
count = translate.import_worksheet(source, fill(Always="En la {1}VM de automatización{2}, ejecute siempre {0}."))
check("importing the worksheet changes that sentence and nothing else",
      count == 1 and spanish() == before.replace("ejecute <code>", "ejecute siempre <code>"))
check("...after which nothing is left to translate", listed() == [])

# ── added, moved and removed blocks ──────────────────────────────────────────
place(english=ENGLISH.replace("<li>One file.</li>\n", "").replace("</ul>", "<li>One file.</li>\n<li>New.</li>\n</ul>"))
check("a moved text keeps its translation, so only the new one is listed", [t["en"] for t in listed()] == ["New."])
translate.import_worksheet(source, fill(New="Nuevo."))
check("the translation follows the English order",
      spanish().index("Consulte") < spanish().index("Un archivo.") < spanish().index("Nuevo."))
place(english=ENGLISH.replace("my.json", "other.json"))
check("a changed code block is not a text to translate, but status says the translation lacks it",
      listed() == [] and "export and import" in "".join(
          translate.problems_of(source, es, translate.read_record(source))))
translate.import_worksheet(source, fill())
check("...and an import copies it from the English document", "setup_lab.py other.json" in spanish()
      and translate.problems_of(source, es, translate.read_record(source)) == [])

# ── a worksheet that would break the document is refused, and nothing is written ─────────────────────────────────
place(english=ENGLISH.replace("Run <code>", "Always run <code>"))
before = spanish()
for what, text, reason in (
        ("without a translation", "", "no translation"),
        ("that loses a placeholder", "Ejecute {0} en la VM.", "needs each of"),
        ("that repeats one", "Ejecute {0} {0} en la {1}VM{2}.", "needs each of"),
        ("that closes before it opens", "Ejecute {0} en la {2}VM{1}.", "before it opens"),
        ("with markup of its own", "Ejecute {0} en la {1}VM{2} <b>ya</b>.", "markup")):
    message = refused(fill(Always=text))
    check("a worksheet {} is refused, naming the text: {}".format(what, message),
          reason in message and "index.html" in message)
check("...and the document is untouched", spanish() == before)
check("an unknown language is refused", "no such language" in refused({"language": "xx", "texts": []}))

# ── adopting a translation made of another English text ──────────────────────
left = place(spanish=SPANISH.replace("<code>setup_lab.py &lt;lab.json&gt;</code>", "<code>old_command</code>"))
check("a text with other code than the English one is not taken for its translation",
      left["es.html"] == 1 and [t["en"][:4] for t in listed()] == ["Run "])
left = place(spanish=SPANISH.replace("&lt;lab.json&gt;", "&lt;laboratorio&gt;"))
check("a translated word between < and > in code is no difference", left["es.html"] == 0 and listed() == [])
(source / "es.html").write_text(SPANISH + "<p>Otro.</p>\n", encoding="utf-8")
try:
    listed()
    message = ""
except translate.TranslationError as error:
    message = str(error)
check("a document edited out of step with its record says what to do: " + message, "adopt" in message)

# ── the command line ─────────────────────────────────────────────────────────
place(english=ENGLISH.replace("One file.", "Two files."))
only_spanish = [build_docs.DEFAULT_LANGUAGE, es]


def run(*arguments):
    out = io.StringIO()
    with mock.patch.object(build_docs, "SOURCE", source), mock.patch.object(build_docs, "LANGUAGES", only_spanish), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        status = translate.main(list(arguments))
    return status, out.getvalue()


check("status reports and succeeds", run("status") == (0, "es.html: 1 text(s) to translate\n"))
check("status --check fails while something is missing", run("status", "--check")[0] == 1)
status, printed = run("export", "es")
worksheet = json.loads(printed)
worksheet["texts"][0]["to"] = "Dos archivos."
filled = source / "worksheet.json"
filled.write_text(json.dumps(worksheet), encoding="utf-8")
check("an exported worksheet can be imported", status == 0 and run("import", str(filled))[0] == 0
      and "Dos archivos." in spanish())
check("...after which status --check succeeds", run("status", "--check") == (0, "every translation is up to date\n"))
check("a mistaken command prints the help and fails", run("translate")[0] == 2 and "Usage:" in run("translate")[1])
check("--help prints every command", all(name in run("--help")[1] for name in ("status", "export", "import", "adopt")))

if failures:
    print("{} check(s) failed".format(len(failures)))
    sys.exit(1)
print("all docs translation tool checks passed")
