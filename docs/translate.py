#!/usr/bin/env python3
"""Keep the translations in docs/src/ in step with the English documents by translating only what changed.

Usage:
    translate.py status [--check]      how many texts each translated document lacks; --check exits 1 when any does
    translate.py export <language>     print the worksheet of <language>: the texts to translate, as JSON
    translate.py import <worksheet>    write a filled-in worksheet into the translated documents
    translate.py adopt <language>      take the present translated documents as the translation of the present English
                                       ones, text by text where both have the same blocks; for documents that were
                                       translated or changed without this tool
    translate.py --help                print this help

Work in three steps: export a worksheet, give every entry of "texts" its translation as "to", import it; then run
docs/build_docs.py. A language is one of the tags of build_docs.LANGUAGES other than the first.

A text is what stands between two block elements (a paragraph, a list item, a cell, a heading). In a worksheet its
inline elements and code are placeholders, {0}, {1}, ...: the translation carries every one of them once, in the order
its sentence needs. "old", when present, is the translation of the text this one replaces. "glossary" holds the terms
of docs/src/glossary.json that occur in the worksheet.

docs/src/translations.json records, for every text of a translated document, the hash of the English text it
translates. A text whose English hash is not recorded is new or changed. Code blocks and texts without words are
copied from the English document and never listed; when nothing else changed, importing the exported worksheet as it
is copies them.
"""
import difflib
import hashlib
import json
import re
import sys
from pathlib import Path

import build_docs

RECORD = "translations.json"
GLOSSARY = "glossary.json"

_BLOCK = re.compile(r"(<pre\b.*?</pre>|</?(?:h[1-6]|p|ul|ol|li|table|thead|tbody|tr|th|td|blockquote|hr|figure|aside)\b[^>]*>)",
                    re.DOTALL)
_INLINE = re.compile(r"<code\b[^>]*>.*?</code>|<[^>]+>", re.DOTALL)
_PLACEHOLDER = re.compile(r"\{(\d+)\}")


class TranslationError(Exception):
    """A document or worksheet that cannot be used as it is; the message says which and why."""


def documents(language):
    """(English file name, file name in `language`) of every document that is translated."""
    slugs = [build_docs.OVERVIEW] + [guide.slug for guide in build_docs.GUIDES]
    return [(build_docs.source_name(build_docs.DEFAULT_LANGUAGE, slug), build_docs.source_name(language, slug))
            for slug in slugs]


def language_named(code):
    """The language with the tag `code`, which must be one that is translated into."""
    for language in build_docs.LANGUAGES[1:]:
        if language.code == code:
            return language
    raise TranslationError("no such language: {} (one of {})".format(
        code, ", ".join(language.code for language in build_docs.LANGUAGES[1:])))


def split_units(document):
    """
    `document` as a list of units that joined give it back. Even positions hold what stands between two block
    elements, odd ones a block tag or a whole code block.
    """
    return _BLOCK.split(document)


def is_code_block(unit):
    return unit.startswith("<pre")


def digest(unit):
    """The recorded hash of a unit's content: 8 hexadecimal digits, the same however the source is wrapped."""
    return hashlib.sha256(" ".join(unit.split()).encode("utf-8")).hexdigest()[:8]


def digests(units):
    """digest() of every unit that has content of its own, "" for a block tag or blank space, by position."""
    return [digest(unit) if (position % 2 == 0 and unit.strip()) or is_code_block(unit) else ""
            for position, unit in enumerate(units)]


def skeleton(units):
    """The block tags of a document in order, a code block standing as "<pre>" whatever it holds."""
    return ["<pre>" if is_code_block(unit) else unit for unit in units[1::2]]


def has_words(unit):
    """Whether a unit between two block elements holds anything to translate."""
    return re.search(r"[^\W\d_]", re.sub(r"&\w+;", "", _INLINE.sub("", unit))) is not None


def to_placeholders(unit, elements=None):
    """
    (`unit` with each inline element replaced by a placeholder, the elements by number). With `elements` given, those
    numbers are used, and None is returned when the unit does not hold exactly those elements.
    """
    found = _INLINE.findall(unit)
    numbers = list(range(len(found)))
    if elements is not None:
        free = list(enumerate(elements))
        numbers = []
        for element in found:
            match = next((entry for entry in free if entry[1] == element), None)
            if match is None:
                return None
            free.remove(match)
            numbers.append(match[0])
        if free:
            return None
    order = iter(numbers)
    text = _INLINE.sub(lambda _match: "{{{}}}".format(next(order)), unit)
    return " ".join(text.split()), found


def from_placeholders(text, unit):
    """
    The translation `text` of `unit` with its placeholders as `unit`'s inline elements again. Raises TranslationError
    when a placeholder is missing, repeated or unknown, when an element closes before it opens, or on stray markup.
    """
    elements = _INLINE.findall(unit)
    numbers = [int(number) for number in _PLACEHOLDER.findall(text)]
    if sorted(numbers) != list(range(len(elements))):
        raise TranslationError("needs each of {} once, has {}".format(
            " ".join("{%d}" % number for number in range(len(elements))) or "no placeholder",
            " ".join("{%d}" % number for number in numbers) or "none"))
    if "<" in text or ">" in text:
        raise TranslationError("holds markup of its own; write &lt; and &gt;")
    opened = []
    for number in numbers:
        tag = re.match(r"<(/?)(\w+)", elements[number])
        if elements[number].startswith("<code") or tag.group(2) in ("br", "img"):
            continue
        if not tag.group(1):
            opened.append(tag.group(2))
        elif not opened or opened.pop() != tag.group(2):
            raise TranslationError("closes {} before it opens".format(elements[number]))
    if opened:
        raise TranslationError("leaves <{}> open".format(opened[-1]))
    before, after = re.match(r"\s*", unit).group(0), re.search(r"\s*$", unit).group(0)
    return before + _PLACEHOLDER.sub(lambda match: elements[int(match.group(1))], text.strip()) + after


def read_record(source):
    """{translated file name: the English digests of its units} as recorded in the directory `source`."""
    path = source / RECORD
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def write_record(source, record):
    """Write `record`, one digest a line, so that a change shows as the lines it touches."""
    (source / RECORD).write_text(json.dumps(record, indent=0, sort_keys=True) + "\n", encoding="utf-8")


def known_translations(source, name, record):
    """
    {English digest: the unit that translates it} of the translated document `name`. Raises TranslationError when the
    document no longer has the units its record was made for.
    """
    path = source / name
    if not path.is_file():
        return {}
    units = split_units(path.read_text(encoding="utf-8"))
    contents = [unit for unit, own in zip(units, digests(units)) if own]
    recorded = record.get(name, [])
    if len(recorded) != len(contents):
        raise TranslationError("{} has {} texts and {} are recorded: run adopt".format(
            name, len(contents), len(recorded)))
    return {wanted: unit for wanted, unit in zip(recorded, contents) if wanted}


def missing_texts(source, language, record):
    """
    The worksheet entries of `language`: each English text with no recorded translation, once, with the translation
    of the text it replaces where there is one with the same inline elements.
    """
    entries = {}
    for original, name in documents(language):
        units = split_units((source / original).read_text(encoding="utf-8"))
        wanted = digests(units)
        known = known_translations(source, name, record)
        replaced = replacements(record.get(name, []), [digest_ for digest_ in wanted if digest_])
        for unit, own in zip(units, wanted):
            if not own or own in known or own in entries or is_code_block(unit) or not has_words(unit):
                continue
            text, elements = to_placeholders(unit)
            entries[own] = {"id": own, "in": original, "en": text}
            old = known.get(replaced.get(own, ""))
            if old and to_placeholders(old, elements):
                entries[own]["old"] = to_placeholders(old, elements)[0]
    return list(entries.values())


def replacements(before, after):
    """{digest in `after`: the digest in `before` it took the place of} where a run of digests was replaced evenly."""
    found = {}
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for kind, start, end, new_start, new_end in matcher.get_opcodes():
        if kind == "replace" and end - start == new_end - new_start:
            found.update(zip(after[new_start:new_end], before[start:end]))
    return found


def glossary_for(source, language, entries):
    """{English term: its translation} for the terms of the glossary that occur in `entries`."""
    terms = json.loads((source / GLOSSARY).read_text(encoding="utf-8"))
    texts = "\n".join(entry["en"] for entry in entries).lower()
    return {term: names[language.code] for term, names in terms.items()
            if re.search(r"\b{}s?\b".format(re.escape(term.lower())), texts)}


def export_worksheet(source, language):
    """What a translator needs to bring `language` up to date, and nothing more."""
    entries = missing_texts(source, language, read_record(source))
    return {"language": language.code, "glossary": glossary_for(source, language, entries), "texts": entries}


def import_worksheet(source, worksheet):
    """
    Rewrite the documents of the worksheet's language from the English ones: each text from the worksheet, from what
    was translated before or, for code and texts without words, from the English document. Writes nothing and raises
    TranslationError naming every entry that is wrong or missing. Returns how many texts were taken from the worksheet.
    """
    language = language_named(worksheet["language"])
    record = read_record(source)
    given = {entry["id"]: entry.get("to", "") for entry in worksheet["texts"]}
    problems, results, used = [], {}, set()
    for original, name in documents(language):
        units = split_units((source / original).read_text(encoding="utf-8"))
        wanted = digests(units)
        known = known_translations(source, name, record)
        translated = []
        for unit, own in zip(units, wanted):
            if own in known:
                unit = known[own]
            elif own and not is_code_block(unit) and has_words(unit):
                try:
                    if not given.get(own):
                        raise TranslationError("has no translation")
                    unit = from_placeholders(given[own], unit)
                    used.add(own)
                except TranslationError as error:
                    problems.append("{} {}: {}".format(original, own, error))
            translated.append(unit)
        results[name] = ("".join(translated), [own for own in wanted if own])
    if problems:
        raise TranslationError("\n".join(sorted(set(problems))))
    for name, (text, recorded) in results.items():
        (source / name).write_text(text, encoding="utf-8")
        record[name] = recorded
    write_record(source, record)
    return len(used)


def adopt(source, language):
    """
    Record the present documents of `language` as translations of the present English ones, wherever a run of blocks
    is the same in both and a text names the same code and links: one that does not was translated from another
    English text. The rest is recorded as translating nothing. Returns {file name: how many of its texts that is}.
    """
    record = read_record(source)
    left_out = {}
    for original, name in documents(language):
        units = split_units((source / original).read_text(encoding="utf-8"))
        translated = split_units((source / name).read_text(encoding="utf-8"))
        wanted, present = digests(units), digests(translated)
        # A unit is told by the block tags on both its sides and by whether it has content.
        shape = _shape(units, wanted)
        matcher = difflib.SequenceMatcher(None, shape, _shape(translated, present), autojunk=False)
        matched = {}
        for start, new_start, length in matcher.get_matching_blocks():
            for step in range(length):
                if is_code_block(units[start + step]) or \
                        named_elements(units[start + step]) == named_elements(translated[new_start + step]):
                    matched[new_start + step] = wanted[start + step]
        record[name] = [matched.get(position, "") for position, own in enumerate(present) if own]
        left_out[name] = record[name].count("")
    write_record(source, record)
    return left_out


def named_elements(unit):
    """
    The code and links of a unit, in no order, as they are in every language: what stands between &lt; and &gt; in
    code is a word for the reader and may be translated.
    """
    return sorted(re.sub(r"&lt;.*?&gt;", "&lt;&gt;", element.replace("&quot;", '"'))
                  for element in _INLINE.findall(unit) if element.startswith(("<code", "<a ")))


def _shape(units, contents):
    tags = [""] + skeleton(units) + [""]
    return [(tags[position // 2], tags[position // 2 + 1], bool(contents[position])) if position % 2 == 0
            else tags[position // 2 + 1] for position in range(len(units))]


def problems_of(source, language, record):
    """One line for each document of `language` that does not hold what the English one holds; [] when all do."""
    found = []
    missing = missing_texts(source, language, record)
    for original, name in documents(language):
        texts = sum(entry["in"] == original for entry in missing)
        units = split_units((source / original).read_text(encoding="utf-8"))
        if texts:
            found.append("{}: {} text(s) to translate".format(name, texts))
        elif [own for own in digests(units) if own] != record.get(name) or \
                skeleton(units) != skeleton(split_units((source / name).read_text(encoding="utf-8"))):
            found.append("{}: nothing to translate, but {} changed: export and import its worksheet".format(name, original))
    return found


def main(arguments):
    """Run the command line `arguments`; returns the exit status."""
    source = build_docs.SOURCE
    command, rest = (arguments + ["--help"])[0], arguments[1:]
    try:
        if command == "status" and rest in ([], ["--check"]):
            found = []
            for language in build_docs.LANGUAGES[1:]:
                found += problems_of(source, language, read_record(source))
            print("\n".join(found) or "every translation is up to date")
            return 1 if found and rest else 0
        if command == "export" and len(rest) == 1:
            print(json.dumps(export_worksheet(source, language_named(rest[0])), ensure_ascii=False, indent=1))
            return 0
        if command == "import" and len(rest) == 1:
            count = import_worksheet(source, json.loads(Path(rest[0]).read_text(encoding="utf-8")))
            print("{} text(s) imported; run docs/build_docs.py to publish them".format(count))
            return 0
        if command == "adopt" and len(rest) == 1:
            for name, count in adopt(source, language_named(rest[0])).items():
                print("{}: adopted, {} text(s) match nothing in the English document".format(name, count))
            return 0
    except TranslationError as error:
        print("ERROR: {}".format(error), file=sys.stderr)
        return 1
    print(__doc__.strip())
    return 0 if command in ("--help", "-h") else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
