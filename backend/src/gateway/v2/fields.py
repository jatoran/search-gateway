"""Structured fields: a caller's JSON Schema answered from a page, every value backed by a quote that is checked
against the page.

Flow for one page:
1. **Schema check:** an object schema of at most ``MAX_LEAVES`` fields, ``MAX_DEPTH`` levels deep, using string,
   number, integer, boolean, array and object types (``enum``, ``description`` and ``format: date|date-time`` are
   honoured).
2. **Structured data first:** when every top-level field maps onto the page's schema.org data (product price, SKU,
   article headline, event dates ...), the answer comes from it and no model is called.
3. **Model:** the page's main text (with its schema.org data) goes to a cheap chat model (``V2_FIELDS_MODEL``) under
   a strict response schema in which every scalar field is ``{value, quote}`` and every list item carries a
   ``_quote``. Long pages are cut to ``V2_FIELDS_MAX_INPUT_CHARS``: for list schemas the page is read in chunks and
   the lists merged; otherwise a reranker keeps the passages most relevant to the fields.
4. **Verification:** each quote must occur in the text the model was given (after normalizing case, whitespace,
   quotes, dashes, thousands separators and Markdown), or in the schema.org data: verbatim, near-verbatim, or
   stitched from nearby elements of one listing card, with every number in it exact. A number field's value must be
   in its quote; a list item's free-text and number values must be on the page. A value that fails is dropped to
   ``null`` and listed under ``rejected``. Numbers, booleans, enums and dates are coerced; a date without a year
   takes the year that puts it nearest the page's date.
5. **Caching:** the result is stored with the page under a key of schema, instructions, model and prompt version,
   so an unchanged page never pays twice (``store.py`` keeps it across 304s and unchanged refetches).
"""
from __future__ import annotations

import asyncio
import bisect
import hashlib
import html as html_lib
import json
import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin

from gateway.v2 import urls
from gateway.v2.dates import parse_date
from gateway.v2.llm import get_llm
from gateway.v2.settings import get_settings

logger = logging.getLogger("gateway.v2.fields")

# The fields version: changed with every change to the prompt, chunking, merging or verification that can change an
# answer. It is part of each answer's cache key, so answers from an older version are never reused, and it is
# reported in every result (`fields_version`) and in /v2/health, so a caller knows when to read its pages again.
FIELDS_VERSION = "f32"
MAX_LEAVES = 60
MAX_DEPTH = 3
SCALAR_TYPES = {"string", "number", "integer", "boolean"}
KEEP_KEYWORDS = ("description", "enum")

SYSTEM = (
    "You extract facts from one web page into JSON for a data pipeline. Use only what the page states. For every "
    "field give the value and a quote: a short verbatim excerpt (under 200 characters) copied exactly from the page "
    "that contains the value. If the page does not state a field, set its value and quote to null; never guess, "
    "infer or use outside knowledge. A yes/no field is true or false only when the page says so, null when the page "
    "does not address it. For a list, include every item the page states, each with a verbatim _quote. "
    "Numbers are plain numbers (40000000, not \"$40 million\"). Dates are ISO 8601 (YYYY-MM-DD); when the page gives "
    "a date without its year, copy it as written (for example \"Sept. 1\") and it will be completed."
)


class SchemaError(ValueError):
    pass


# ---------------------------------------------------------------- schema

def _type_of(s: Dict[str, Any]) -> str:
    t = s.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    if t is None and "properties" in s:
        return "object"
    if t is None and "enum" in s:
        return "string"
    return t or ""


def check_schema(schema: Any) -> int:
    """Raise SchemaError unless ``schema`` is a supported object schema; return its leaf count."""
    if not isinstance(schema, dict) or _type_of(schema) != "object" or not isinstance(schema.get("properties"), dict) \
            or not schema["properties"]:
        raise SchemaError("schema must be a JSON Schema object with properties")
    try:
        from jsonschema import Draft202012Validator
        Draft202012Validator.check_schema(schema)
    except ImportError:  # pragma: no cover
        pass
    except Exception as e:
        raise SchemaError(f"invalid JSON Schema: {str(e).splitlines()[0][:200]}")
    leaves = 0

    def walk(s: Dict[str, Any], depth: int, path: str) -> None:
        nonlocal leaves
        t = _type_of(s)
        if depth > MAX_DEPTH:
            raise SchemaError(f"{path}: nesting deeper than {MAX_DEPTH} levels")
        if t == "object":
            props = s.get("properties")
            if not isinstance(props, dict) or not props:
                raise SchemaError(f"{path or 'schema'}: an object needs properties")
            for k, v in props.items():
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", k) or k == "_quote":
                    raise SchemaError(f"{path}.{k}: property names must be identifiers")
                walk(v, depth + 1, f"{path}.{k}" if path else k)
        elif t == "array":
            items = s.get("items")
            if not isinstance(items, dict):
                raise SchemaError(f"{path}: an array needs an items schema")
            walk(items, depth + 1, f"{path}[]")
        elif t in SCALAR_TYPES:
            leaves += 1
        else:
            raise SchemaError(f"{path}: unsupported type {s.get('type')!r}")
    walk(schema, 0, "")
    if leaves > MAX_LEAVES:
        raise SchemaError(f"schema has {leaves} fields; at most {MAX_LEAVES}")
    return leaves


def schema_key(schema: Dict[str, Any], instructions: Optional[str], model: str, mode: Optional[str] = None) -> str:
    """Cache key of one answer: schema, instructions, model, the content mode it was read from, fields version."""
    raw = json.dumps([schema, instructions or "", model, mode or "", FIELDS_VERSION], sort_keys=True)
    return "fields:" + hashlib.sha1(raw.encode()).hexdigest()[:16]


# Choices that mean "the page does not settle it". An enum that offers one, and does not allow null, is always
# answered: the caller asked for a judgement on every item, not only on items whose page states the choice. The strict
# response schema alone enforces it; a prompt sentence saying so made the model drop Santa Clara County's three school
# parcel taxes, every time, in a replay (f24), and is gone in f25.
FALLBACK_CHOICES = {"unknown", "other", "none", "not_stated", "not stated", "unspecified", "n/a"}


def answered_enum(s: Dict[str, Any]) -> bool:
    """Whether an enum field must always be answered: it offers a fallback choice and does not allow null."""
    enum = s.get("enum")
    t = s.get("type")
    nullable = (isinstance(t, list) and "null" in t) or (isinstance(enum, list) and None in enum)
    return (isinstance(enum, list) and not nullable
            and any(isinstance(e, str) and e.lower() in FALLBACK_CHOICES for e in enum))


def _nullable_scalar(s: Dict[str, Any]) -> Dict[str, Any]:
    t = _type_of(s)
    if answered_enum(s):
        out_enum: Dict[str, Any] = {"type": t, "enum": list(s["enum"])}
        if s.get("description"):
            out_enum["description"] = s["description"]
        return out_enum
    out: Dict[str, Any] = {"type": [t, "null"]}
    for k in KEEP_KEYWORDS:
        if k in s:
            out[k] = [*s[k], *([] if None in s[k] else [None])] if k == "enum" else s[k]
    if s.get("format") in ("date", "date-time"):
        out["description"] = (s.get("description", "") + " (ISO 8601 date)").strip()
    return out


def _quote() -> Dict[str, Any]:
    return {"type": ["string", "null"], "description": "verbatim excerpt from the page containing the value"}


def answer_schema(s: Dict[str, Any]) -> Dict[str, Any]:
    """The strict response schema: scalars become ``{value, quote}``, lists of objects carry ``_quote`` per item."""
    t = _type_of(s)
    if t == "object":
        props = {k: answer_schema(v) for k, v in s["properties"].items()}
        out = {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}
        if s.get("description"):
            out["description"] = s["description"]
        return out
    if t == "array":
        items = s["items"]
        if _type_of(items) == "object":
            props = {k: (_nullable_scalar(v) if _type_of(v) in SCALAR_TYPES else _strip_nested(v))
                     for k, v in items["properties"].items()}
            props["_quote"] = {"type": "string", "description": "verbatim excerpt from the page for this item"}
            item_schema = {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}
            out = {"type": "array", "items": item_schema}
            if s.get("description"):
                out["description"] = s["description"]
            return out
        value = {"type": ["array", "null"], "items": _nullable_scalar(items)}
        return {"type": "object", "properties": {"value": value, "quote": _quote()}, "required": ["value", "quote"],
                "additionalProperties": False, **({"description": s["description"]} if s.get("description") else {})}
    value = _nullable_scalar(s)
    return {"type": "object", "properties": {"value": value, "quote": _quote()}, "required": ["value", "quote"],
            "additionalProperties": False, **({"description": s["description"]} if s.get("description") else {})}


def _strip_nested(s: Dict[str, Any]) -> Dict[str, Any]:
    """Inside a list item, nested objects and arrays keep their shape (nullable leaves, no per-leaf quotes)."""
    t = _type_of(s)
    if t == "object":
        props = {k: _strip_nested(v) for k, v in s["properties"].items()}
        return {"type": ["object", "null"], "properties": props, "required": list(props), "additionalProperties": False}
    if t == "array":
        return {"type": ["array", "null"], "items": _strip_nested(s["items"]) if _type_of(s["items"]) == "object"
                else _nullable_scalar(s["items"])}
    return _nullable_scalar(s)


# ---------------------------------------------------------------- verification

STITCH_JUMPS = 3
STITCH_WINDOW = 200
LEAD_WORDS = 2       # words a model may put in front of a quote ("The ..."), skipped when the walk cannot begin there
QUOTE_CHARS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
                             " ": " ", "‑": "-"})
TOKEN_RE = re.compile(r"[a-z0-9]+")
# Trademark signs are dropped before NFKC, which would otherwise spell ™ and ℠ as letters glued to the word before
# ("Easy™" -> "easytm") and keep the name from matching one written without them or with them on their own line.
MARKS_RE = re.compile("[™℠®©]")
# A Markdown link: text, target, optional "title" (which may hold escaped quotes and parentheses).
MD_LINK_RE = re.compile(r'!?\[([^\]]*)\]\([^)"]*?(?:"((?:[^"\\]|\\.)*)")?[^)"]*\)')
MD_TARGET_RE = re.compile(r'\]\([^)"]*?(?:"((?:[^"\\]|\\.)*)")?[^)"]*\)')


def _title(title: Optional[str]) -> str:
    return (title or "").replace('\\"', '"')


def norm(text: str) -> str:
    t = unicodedata.normalize("NFKC", MARKS_RE.sub(" ", html_lib.unescape(text or ""))).translate(QUOTE_CHARS)
    # "&" is the word "and": a shop's "Lockable Wheels & Handle" was not on the page as "Lockable wheels and handle".
    t = t.replace("&", " and ")
    # Markdown links keep their text and title (a listing's full product name is often only in the title of a
    # link whose text is cut: "[Electric Height-Adjustable USB-C® Stand...](url "...Standing Desk, Black")").
    t = MD_LINK_RE.sub(lambda m: f"{m.group(1)} {_title(m.group(2))}", t)
    # A link's target whose text began before (a nested image link, a quote starting inside a link) keeps its title.
    t = MD_TARGET_RE.sub(lambda m: f" {_title(m.group(1))} ", t)
    # A quote may end inside a link's target, its closing parenthesis cut ("[![DeskWorks Flex20 ... doors
    # closed](https://deskworks.example/.../Flex20-ISO-Wall-Mount_doorclosed-600x600.png", f31): the target goes too.
    t = re.sub(r"\]\([^)\s]*$", " ", t)
    t = re.sub(r"[*_`#>|\\]+", " ", t)
    t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", t)              # 1,299.00 and 1299.00 are the same number
    return re.sub(r"\s+", " ", t).strip().lower()


# A Markdown link target may hold raw spaces (ThePointsGuy writes "/oc/7758?name=The Business Platinum Card®"), so
# it runs to the closing parenthesis, minus an optional "title".
LINK_RE = re.compile(r"\]\(\s*<?([^)\"\n]+?)>?(?:\s+\"(?:[^\"\\\n]|\\.)*\")?\s*\)|(https?://[^\s)\]>\"'<]+)")
# A URL value: absolute, www., or relative to the site ("/x") or to the page ("../../images-aver/x.png", AVer's
# product images, f31).
URL_VALUE_RE = re.compile(r"^(https?://|www\.|\.{0,2}/)", re.I)
HEADING_RE = re.compile(r"^([ \t]{0,3}(#{1,6})[ \t][^\n]*)$", re.M)
TABLE_ROW_RE = re.compile(r"^([ \t]*\|[^\n]*)$", re.M)
# Markers put into the page before normalization so the places of its links, headings and table rows can be read
# back from the normalized text: private-use characters, which normalization keeps and the word pattern ignores.
# A link's marker carries its index (one character from Supplementary Private Use Area-A), a heading's its level.
HEAD_MARK_BASE, HEAD_END, ROW_END = 0xE010, "", ""
# A table row's marker carries its number of columns (up to 60), plus 61 for a "| --- |" separator row; a cell
# marker follows each "|" of a row.
ROW_MARK_BASE, ROW_MARK_MAX, CELL_MARK = 0xE070, 0xE070 + 121, ""
CELL_PIPE_RE = re.compile(r"(?<!\\)\|")
SEPARATOR_ROW_RE = re.compile(r"^\s*\|(?:\s*:?-+:?\s*\|)+\s*$")
LINK_MARK_BASE, LINK_MARK_MAX = 0xF0000, 0xFFFFD
# Footnotes. Markdown conversion escapes a literal asterisk ("\*"), so "AAdvantage®\*\*" is a reference to the
# note written on a line of its own as "\*\*The offer ... does not apply" (or "*\*\*...*" in italics); daggers and
# section signs work the same way. A marker's key is its number of asterisks (1-6), or 7-9 for † ‡ §.
FOOT_REF_RE = re.compile(r"(?<=[^\s\\*])((?:\\\*){1,6}|[†‡§])")
FOOT_DEF_RE = re.compile(r"^([ \t]*[*_]{0,2}[ \t]*)((?:\\\*){1,6}|[†‡§])([ \t]*[*_]{0,2}[^\n]*)$", re.M)
FOOT_REF_BASE, FOOT_DEF_BASE, FOOT_DEF_END = 0xE030, 0xE050, ""
FOOT_SYMBOLS = {"†": 7, "‡": 8, "§": 9}
# Where the page's schema.org data begins, after the text (``Haystack(data=...)``).
DATA_MARK = chr(0xE0F0)


def _foot_key(marker: str) -> int:
    return FOOT_SYMBOLS.get(marker) or marker.count("*")
# A list item's values outside its quote must be in the quote's table row, in a heading above it, or within this
# many words of it in the same Markdown section. ITEM_SPANS bounds the places one item's quote is looked for.
# Aligning the haystack with the content it came from: where they part, the haystack's next ALIGN_GRAM words are
# looked up in the content, and words only one side has are skipped (at most ALIGN_SKIP_SOURCE of the content's,
# a link target's, or ALIGN_SKIP of the haystack's, a link title's).
ALIGN_GRAM = 4
ALIGN_SKIP = 30
ALIGN_SKIP_SOURCE = 60
PLURAL_END_RE = re.compile(r"e?s(?![^\W\d_])")   # a word's plural ending, followed by no letter
EVIDENCE_SPANS = 20     # places of a value's quote tried for one in the content (the first may be the page title)
WORD_CHUNK_RE = re.compile(r"\S+")
PLAIN_CHUNK_RE = re.compile(r"^[\x21-\x7e]*$")
DIGIT_COMMA_RE = re.compile(r"\d,\d")


def _source_words(text: str) -> Tuple[List[str], List[Tuple[int, int]]]:
    """The words of ``text`` as the haystack normalizes them, each with the character span of the
    whitespace-separated chunk it is in."""
    words: List[str] = []
    spans: List[Tuple[int, int]] = []
    for m in WORD_CHUNK_RE.finditer(text):
        chunk = m.group()
        if PLAIN_CHUNK_RE.match(chunk) and "&" not in chunk and not DIGIT_COMMA_RE.search(chunk):
            found = TOKEN_RE.findall(chunk.lower())       # what norm() would give, without its cost
        else:
            found = TOKEN_RE.findall(norm(chunk))
        for w in found:
            words.append(w)
            spans.append((m.start(), m.end()))
    return words, spans


# One member of a list that shares a head noun ("Grant, Roosevelt and Franklin Elementary School"): one to three words.
LIST_ITEM = r"[a-z0-9][a-z0-9'.-]*(?:\s+[a-z0-9][a-z0-9'.-]*){0,2}"
# A date value in ISO form: a day, a month, a year, or a year and season ("2026-fall").
ISO_DATE_VALUE_RE = re.compile(r"^((?:19|20)\d{2})(?:-(?:(0[1-9]|1[0-2])(?:-(0[1-9]|[12]\d|3[01]))?|"
                               r"(spring|summer|fall|autumn|winter)))?$")
MONTH_NAMES = ("january|jan", "february|feb", "march|mar", "april|apr", "may", "june|jun", "july|jul",
               "august|aug", "september|sept|sep", "october|oct", "november|nov", "december|dec")

ITEM_WINDOW = 120
ITEM_SPANS = 1000
SLASH_GROUP_RE = re.compile(r"[a-z][a-z0-9]*(?:/[a-z][a-z0-9]*)+")   # words, not dates or fractions
# How models join pieces of one entry into a quote: "Card; issued by Chase; 90K miles", "A | B", "A ... B".
# Lines are pieces too: a quote of a bullet list followed by the sentence above it (Capital One's partner list) has
# its lines out of the page's order.
QUOTE_JOIN_RE = re.compile(r"\s*(?:;|\s\|\s|…|\.\.\.|\n)\s*")


def url_keys(url: str) -> Tuple[str, ...]:
    """Keys a URL is known by: host with path and query, host with path, path with query, path; lowercased,
    percent-decoded, without scheme, www., fragment or trailing slash. An absolute link on the page and a relative
    or re-encoded one in an answer meet on one of them."""
    u = unquote(html_lib.unescape((url or "").strip()).strip("<>").rstrip(".,;:"))
    p = urls.split(u if re.match(r"^[a-z][a-z0-9+.-]*://", u, re.I) else ("http://" + u if u.lower().startswith("www.") else u))
    if p is None:
        return ()
    host = (p.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    path = (p.path or "/").rstrip("/").lower()
    query = ("?" + re.sub(r"\s+", " ", p.query).lower()) if p.query else ""
    keys = (host + path + query, host + path, path + query, path) if host else (path + query, path)
    return tuple(k for k in dict.fromkeys(keys) if k not in ("", "/"))


Span = Tuple[int, int]   # first and last word of a match, as indexes into Haystack.tokens


@dataclass
class _Marks:
    links: List[Tuple[int, int]] = field(default_factory=list)       # (offset, link index)
    heads: List[Tuple[int, int]] = field(default_factory=list)       # (offset, level)
    head_ends: List[int] = field(default_factory=list)
    rows: List[Tuple[int, int]] = field(default_factory=list)        # (offset, columns)
    row_ends: List[int] = field(default_factory=list)
    cells: List[List[int]] = field(default_factory=list)              # per row, where each cell begins
    foot_refs: List[Tuple[int, int]] = field(default_factory=list)   # (offset, key)
    foot_defs: List[Tuple[int, int]] = field(default_factory=list)   # (offset, key)
    foot_def_ends: List[int] = field(default_factory=list)
    data: Optional[int] = None                                       # where the schema.org data begins


def _unmark(marked: str) -> Tuple[str, _Marks]:
    """Normalized text without its markers, with the offsets where they stood. A marker between two spaces takes
    one of them along, so the text is what ``norm`` gives for the page."""
    out: List[str] = []
    marks = _Marks()
    i, n = 0, len(marked)
    while i < n:
        ch = marked[i]
        code = ord(ch)
        at = len(out)
        if LINK_MARK_BASE <= code <= LINK_MARK_MAX:
            marks.links.append((at, code - LINK_MARK_BASE))
        elif HEAD_MARK_BASE < code <= HEAD_MARK_BASE + 6:
            marks.heads.append((at, code - HEAD_MARK_BASE))
        elif ch == HEAD_END:
            marks.head_ends.append(at)
        elif ROW_MARK_BASE <= code <= ROW_MARK_MAX:
            marks.rows.append((at, code - ROW_MARK_BASE))
            marks.cells.append([])
        elif ch == ROW_END:
            marks.row_ends.append(at)
        elif ch == CELL_MARK:
            if marks.cells:
                marks.cells[-1].append(at)
        elif FOOT_REF_BASE < code <= FOOT_REF_BASE + 9:
            marks.foot_refs.append((at, code - FOOT_REF_BASE))
        elif FOOT_DEF_BASE < code <= FOOT_DEF_BASE + 9:
            marks.foot_defs.append((at, code - FOOT_DEF_BASE))
        elif ch == FOOT_DEF_END:
            marks.foot_def_ends.append(at)
        elif ch == DATA_MARK:
            marks.data = at
        else:
            out.append(ch)
            i += 1
            continue
        if (not out or out[-1] == " ") and i + 1 < n and marked[i + 1] == " ":
            i += 1      # the space after the marker would double the one before it (or lead the text)
        i += 1
    return "".join(out).rstrip(), marks


def _mark_row(m: "re.Match[str]") -> str:
    """A table row with its column count in front and a cell marker after each unescaped "|"."""
    line = m.group(1)
    cols = min(60, max(0, len(CELL_PIPE_RE.findall(line)) - 1))
    code = ROW_MARK_BASE + cols + (61 if SEPARATOR_ROW_RE.match(line) else 0)
    return chr(code) + CELL_PIPE_RE.sub("|" + CELL_MARK, line) + ROW_END


@dataclass
class _Block:
    start: int          # first word
    end: int            # one past the last word
    level: int = 0      # heading level (headings only)


class Haystack:
    """The text a quote must come from, normalized once, with a word index for near-verbatim quotes, the page's
    link targets (normalization keeps only a Markdown link's text, so URLs are indexed on their own) and where its
    links and Markdown headings are, so a list item's values can be required to sit near its quote."""

    def __init__(self, text: str, title: Optional[str] = None, anchor: Optional[datetime] = None,
                 data: Optional[str] = None, base_url: Optional[str] = None):
        # The page's title states its subject for every entry ("... | Marriott Bonvoy" over a table of airlines),
        # so it leads the text as a line of its own and counts as beside every quote.
        # ``anchor`` is the page's date: a day written without a year is in the year nearest it.
        # ``data`` is the page's schema.org data as JSON, which quotes may come from; it follows the text, after a
        # marker, so a match in it is known not to be a passage of the content.
        # ``base_url`` is the page's own address, against which its relative links are also known.
        self.anchor = anchor
        self.base_url = base_url
        self._init = (text, title, anchor, base_url)
        title = re.sub(r"\s+", " ", title or "").strip()
        raw = (title + "\n\n" if title else "") + (text or "") + (f"\n{DATA_MARK}\n{data}" if data else "")
        self.title = title
        self.title_words = len(TOKEN_RE.findall(norm(title))) if title else 0
        targets: List[Tuple[str, bool]] = []    # (target, is a Markdown link)

        def mark(m: "re.Match[str]") -> str:
            # A link's marker goes after a Markdown link (its text stays) and before a bare URL.
            idx = len(targets)
            md = m.group(1) is not None
            targets.append((m.group(1) if md else m.group(2), md))
            if LINK_MARK_BASE + idx > LINK_MARK_MAX:
                return m.group(0)
            marker = chr(LINK_MARK_BASE + idx)
            return m.group(0) + marker if md else marker + m.group(0)

        marked = LINK_RE.sub(mark, raw)
        marked = HEADING_RE.sub(lambda m: chr(HEAD_MARK_BASE + len(m.group(2))) + m.group(1) + HEAD_END, marked)
        marked = TABLE_ROW_RE.sub(_mark_row, marked)
        # A footnote's own line loses its marker (normalization drops asterisks anyway) for a marker carrying its key,
        # so the marker is not read as a reference too.
        marked = FOOT_DEF_RE.sub(lambda m: m.group(1) + chr(FOOT_DEF_BASE + _foot_key(m.group(2))) + " " + m.group(3)
                                 + FOOT_DEF_END, marked)
        marked = FOOT_REF_RE.sub(lambda m: chr(FOOT_REF_BASE + _foot_key(m.group(1))) + " ", marked)
        self.text, marks = _unmark(norm(marked))
        self.tokens: List[str] = []
        self.starts: List[int] = []           # character offset of each word in ``text``
        for m in TOKEN_RE.finditer(self.text):
            self.tokens.append(m.group())
            self.starts.append(m.start())
        # Words from here on are the schema.org data, never a passage of the content.
        self.body_end = bisect.bisect_left(self.starts, marks.data) if marks.data is not None else len(self.tokens)
        self._body: Optional["Haystack"] = None
        self.positions: Dict[str, List[int]] = {}
        for i, tok in enumerate(self.tokens):
            self.positions.setdefault(tok, []).append(i)
        self._numbers: Optional[Dict[float, List[int]]] = None
        self._slash_words: Optional[set] = None
        self.urls: set = set()
        self.url_positions: Dict[str, List[int]] = {}
        for target, _ in targets:
            self.urls.update(self._target_keys(target))
        for offset, idx in marks.links:
            # The link's place is its text's last word, or a bare URL's own first word.
            target, md = targets[idx]
            pos = bisect.bisect_left(self.starts, offset)
            pos = max(0, pos - 1) if md else pos
            for k in self._target_keys(target):
                self.url_positions.setdefault(k, []).append(pos)
        word = lambda offset: bisect.bisect_left(self.starts, offset)   # noqa: E731
        self.headings = [_Block(word(o), word(e), lvl) for (o, lvl), e in zip(marks.heads, marks.head_ends)]
        self.rows = [_Block(word(o), word(e)) for (o, _), e in zip(marks.rows, marks.row_ends)]
        self._row_cols = [cols % 61 for _, cols in marks.rows]
        separator = [cols >= 61 for _, cols in marks.rows]
        # Where each row's cells begin (word indexes; an empty cell begins where the next word is).
        self._row_cells: List[List[int]] = [[word(o) for o in cells] for cells in marks.cells]
        self._heading_starts = [h.start for h in self.headings]
        self._row_starts = [r.start for r in self.rows]
        self._chains: Dict[int, List[_Block]] = {}
        # A table's header row (the row before its "| --- |" separator, which holds no words) names the columns of
        # every row under it: a matrix of banks across and airlines down puts each bank only in the header. A table
        # whose header row is empty takes the last real header with as many columns: ThePointsGuy renders most of
        # its matrix as one-row tables with blank headers, after a first table that has the bank names.
        self._row_header: List[Optional[int]] = []
        header: Optional[int] = None
        last_header: Dict[int, int] = {}
        for i, r in enumerate(self.rows):
            heads_table = i + 1 < len(self.rows) and separator[i + 1] and not separator[i]
            if heads_table or i == 0 or r.start != self.rows[i - 1].end:   # a header line, or words between
                if heads_table and r.end > r.start:
                    header = i
                    last_header[self._row_cols[i]] = i
                else:
                    header = last_header.get(self._row_cols[i])
            self._row_header.append(header if header != i else None)
        # A table of one row with words and no header, its own or carried, lays out one entry rather than listing
        # entries: the words around it belong with it (Santa Clara's measure list puts each measure's letter in bold
        # lines above a one-row table holding its ballot question). One-row tables under a carried header stay rows.
        self._lone_rows: set = set()
        i = 0
        while i < len(self.rows):
            j = i
            while j + 1 < len(self.rows) and self.rows[j + 1].start == self.rows[j].end:
                j += 1
            worded = [k for k in range(i, j + 1) if self.rows[k].end > self.rows[k].start]
            if len(worded) == 1 and self._row_header[worded[0]] is None:
                self._lone_rows.add(worded[0])
            i = j + 1
        # A reference belongs to the word it follows ("1:1**" at the end of a row is in that row).
        self.foot_refs = sorted((max(0, word(o) - 1), key) for o, key in marks.foot_refs)
        self.foot_defs = sorted((word(o), word(e), key) for (o, key), e in zip(marks.foot_defs, marks.foot_def_ends))
        self.source: Optional[str] = None
        self._to_source: Optional[List[int]] = None
        self._source_spans: List[Tuple[int, int]] = []

    # ---------------------------------------------------------------- passages of the returned content

    def attach_source(self, source: str) -> None:
        """The content the caller is given (the item's ``content``), so a matched quote can be returned as the
        passage of that content it matched (``passage``)."""
        self.source, self._to_source = source, None

    def _align(self) -> None:
        """Map each word of the haystack to the same word of the source. The two are the same text read
        differently: the haystack leads with the title, drops link targets and keeps link titles; when only some of
        the page was sent it is those passages, with gaps between them and a chunk's repeated overlap and carried
        table header. The walk follows the source word by word, and where the two part it finds the haystack's next
        ALIGN_GRAM words in the source: the next place after the current one, else the nearest place before it."""
        words, spans = _source_words(self.source or "")
        self._source_spans = spans
        # The schema.org data after the text is not in the source: aligned, its words had been mapped onto the
        # content's, so a quote matched there got a passage of the content missing its first words (Power
        # Technologies' "*Power Technologies LLC*, a global leader ..." as "LLC*, a global leader ...", f31).
        n, m = self.body_end, len(words)
        grams: Dict[Tuple[str, ...], List[int]] = {}
        for k in range(m - ALIGN_GRAM + 1):
            grams.setdefault(tuple(words[k:k + ALIGN_GRAM]), []).append(k)
        out = [-1] * len(self.tokens)
        i, j = self.title_words, 0
        while i < n:
            if j < m and self.tokens[i] == words[j]:
                out[i] = j
                i += 1
                j += 1
                continue
            at = grams.get(tuple(self.tokens[i:i + ALIGN_GRAM]))
            if at:
                k = bisect.bisect_left(at, j)
                j = at[k] if k < len(at) else at[-1]
                # The words just before may have been matched by chance at the old place: after a gap, the next
                # paragraph's "Paragraph" for this one's. They are this place's when they match here too.
                b = 1
                while (b <= ALIGN_SKIP and i - b >= self.title_words and j - b >= 0
                       and self.tokens[i - b] == words[j - b] and out[i - b] != j - b):
                    out[i - b] = j - b
                    b += 1
                continue
            # Words only one side has: a link's target in the source (a file-sharing URL is a dozen words), a link's
            # title in the haystack. Skip them to where the two meet again on two words (one at the very end).
            pair = self.tokens[i:i + 2]
            ahead = next((k for k in range(j + 1, min(m, j + ALIGN_SKIP_SOURCE + 1)) if words[k:k + len(pair)] == pair),
                         None)
            if ahead is not None:
                j = ahead
                continue
            if j < m:
                back = words[j:j + 2]
                skip = next((k for k in range(i + 1, min(n, i + ALIGN_SKIP + 1)) if self.tokens[k:k + len(back)] == back),
                            None)
                if skip is not None:
                    i = skip
                    continue
            # One word between two links ("Notice [..](url) Rejection [..](url) 24-008"): the word ahead in the
            # source, with the haystack's next word soon after it.
            ahead = next((k for k in range(j + 1, min(m, j + ALIGN_SKIP_SOURCE + 1)) if words[k] == self.tokens[i]
                          and (i + 1 >= n or self.tokens[i + 1] in words[k + 1:k + 1 + ALIGN_SKIP_SOURCE])), None)
            if ahead is not None:
                j = ahead
                continue
            i += 1
        self._to_source = out

    def passage(self, span: Span) -> Optional[Tuple[int, int]]:
        """The character offsets in the attached source of the passage a match covers: from the first to the last
        of its words that are in the source, whole whitespace-separated chunks. None when no source is attached or
        the match lies outside it (the page title, structured data)."""
        if self.source is None:
            return None
        if self._to_source is None:
            self._align()
        assert self._to_source is not None
        a, b = max(0, span[0]), min(len(self._to_source) - 1, span[1])
        mapped = [self._to_source[k] for k in range(a, b + 1) if self._to_source[k] >= 0]
        # A match whose words were not found in the source in order (half of them at least) has no passage to show.
        if not mapped or len(mapped) * 2 < b - a + 1 or any(y <= x for x, y in zip(mapped, mapped[1:])):
            return None
        return self._source_spans[mapped[0]][0], self._source_spans[mapped[-1]][1]

    def section(self, pos: int) -> int:
        """Which Markdown section (heading to heading) word ``pos`` is in; 0 before the first heading."""
        return bisect.bisect_right(self._heading_starts, pos)

    def _chain(self, sec: int) -> List[_Block]:
        """The headings over a section: its own and each enclosing one of a higher level ("## Chase" above
        "### Ink Business Cash")."""
        if sec not in self._chains:
            chain: List[_Block] = []
            level = 7
            for j in range(sec - 1, -1, -1):
                h = self.headings[j]
                if h.level < level:
                    chain.append(h)
                    level = h.level
                    if level == 1:
                        break
            self._chains[sec] = chain
        return self._chains[sec]

    def _row(self, pos: int) -> Optional[_Block]:
        i = self._row_index(pos)
        return self.rows[i] if i is not None else None

    def _row_index(self, pos: int) -> Optional[int]:
        i = bisect.bisect_right(self._row_starts, pos) - 1
        return i if i >= 0 and pos < self.rows[i].end else None

    def _footnotes(self, lo: int, hi: int) -> List[Tuple[int, int]]:
        """The footnotes the words in [lo, hi) refer to: for each reference marker there, the first note with the
        same marker after it, and the notes with that marker on the lines right after it (Marriott writes two
        different "**" notes one under the other)."""
        out = []
        i = bisect.bisect_left(self.foot_refs, (lo, -1))
        while i < len(self.foot_refs) and self.foot_refs[i][0] < hi:
            at, key = self.foot_refs[i]
            last_end = None
            for s, e, k in self.foot_defs:
                if s < at:
                    continue
                if last_end is not None and s > last_end + 1:
                    break
                if k == key:
                    out.append((s, e))
                    last_end = e
                elif last_end is not None:
                    last_end = e        # another marker's note between two of this marker's
            i += 1
        return out

    @staticmethod
    def _any_in(positions: List[int], lo: int, hi: int) -> bool:
        """Whether a sorted list holds a position in [lo, hi)."""
        i = bisect.bisect_left(positions, lo)
        return i < len(positions) and positions[i] < hi

    def around(self, span: Span, window: int = ITEM_WINDOW) -> "_Around":
        """What belongs with the quote at ``span``: the page title and the headings over it; the table row it is in
        (a row is one entry, however long) and that table's header row, or, outside tables, ``window`` words either
        side of it in a section it touches; and the footnotes those words refer to."""
        sections = {self.section(span[0]), self.section(span[1])}
        extra = [(h.start, h.end) for sec in sections for h in self._chain(sec)]
        if self.title_words:
            extra.append((0, self.title_words))
        ri = self._row_index(span[0])
        if ri is not None and ri in self._lone_rows:
            ri = None
        row = self.rows[ri] if ri is not None else None
        hi_ = self._row_header[ri] if ri is not None else None
        if hi_ is not None:
            extra.append((self.rows[hi_].start, self.rows[hi_].end))
        lo, hi = (row.start, row.end) if row else (span[0], span[1] + 4)
        extra.extend(self._footnotes(lo, hi))
        return _Around(self, extra, (row.start, row.end) if row else None, sections,
                       (span[0] - window, span[1] + window), ri, hi_)

    def _column(self, ri: int, pos: int) -> int:
        """The column (0-based) of word ``pos`` in row ``ri``."""
        return bisect.bisect_right(self._row_cells[ri], pos) - 1

    def columns(self, ri: int, positions: List[int]) -> set:
        """The columns of row ``ri`` holding one of ``positions``."""
        r = self.rows[ri]
        lo = bisect.bisect_left(positions, r.start)
        out = set()
        for i in range(lo, len(positions)):
            if positions[i] >= r.end:
                break
            out.add(self._column(ri, positions[i]))
        return out

    def near(self, span: Span, positions: List[int], window: int = ITEM_WINDOW) -> bool:
        """Whether one of ``positions`` (sorted) belongs with the quote at ``span`` (see ``around``)."""
        return self.around(span, window).has(positions)

    def _url_keys_present(self, value: str) -> Optional[str]:
        """The key a URL value is found under: the one that identifies it most closely and exists for it, so a full
        URL must match with its host and a relative one by its path."""
        keys = url_keys(value)
        for k in keys[:2]:
            if k in self.urls:
                return k
        return None

    def _target_keys(self, target: str) -> Tuple[str, ...]:
        """The keys a link target is known by: as written, and, for a relative one, also resolved against the page's
        address, so an answer giving the absolute URL of a page's "../../images-aver/x.png" meets it."""
        keys = url_keys(target)
        if self.base_url and not re.match(r"^[a-z][a-z0-9+.-]*:", (target or "").strip(), re.I):
            try:
                keys = tuple(dict.fromkeys(keys + url_keys(urljoin(self.base_url, target.strip()))))
            except ValueError:
                pass
        return keys

    def body_spans(self, quote: str, limit: int = EVIDENCE_SPANS) -> List[Span]:
        """Where the text itself, without the schema.org data after it, holds ``quote``. Each kind of match is tried
        only when the one before found nothing, so a quote written verbatim in the data (an article's description)
        is found there first and its near-verbatim match in the content was never looked for."""
        if self.body_end >= len(self.tokens):
            return []
        if self._body is None:
            text, title, anchor, base_url = self._init
            self._body = Haystack(text, title=title, anchor=anchor, base_url=base_url)
        return [s for s in self._body.locate(quote, limit=limit) if s[1] < self.body_end]

    def value_span(self, value: str) -> Optional[Span]:
        """The first place the page writes a string value, as a span; None when it does not."""
        found = self.locate(value, cut_end=False, limit=1)
        if found:
            return found[0]
        where = self.value_positions(value)
        return (where[0], where[0]) if where else None

    def link_spans(self, quote: str) -> List[Span]:
        """Where the page links to the address a quote consists of: a bare URL, or a Markdown link or image with no
        text of its own. Normalization drops link targets, so such a quote had no word to match, and an image_url
        quoted as its own address was rejected though the page shows that image (f29)."""
        q = (quote or "").strip()
        if URL_VALUE_RE.match(q):
            urls = [q]
        elif not TOKEN_RE.search(norm(LINK_RE.sub(" ", q))):
            urls = [m.group(1) or m.group(2) for m in LINK_RE.finditer(q)]
        else:
            return []
        last = len(self.tokens) - 1
        positions = sorted({min(p, last) for u in urls if (k := self._url_keys_present(u))
                            for p in self.url_positions.get(k) or []})
        return [(p, p) for p in positions] if last >= 0 else []

    def states(self, value: str) -> bool:
        """Whether the page holds a string value: verbatim after normalization, near-verbatim when long, or, for a
        URL, as a link target (absolute or relative)."""
        if URL_VALUE_RE.match((value or "").strip()) and self._url_keys_present(value):
            return True
        return bool(norm(value)) and self.contains(value, cut_end=False)

    def value_positions(self, value: str) -> List[int]:
        """Where a string value is on the page (sorted word indexes); empty when it is not. A date the model wrote
        in ISO form is found wherever the page writes that date (``date_positions``)."""
        if URL_VALUE_RE.match((value or "").strip()):
            key = self._url_keys_present(value)
            if key:
                return sorted(self.url_positions.get(key) or [])
        # Every form counts, not only the first found: a news page's structured data holds "2026-05-05" as written,
        # and stopping there hid the "May 5, 2026" beside the quote; a name
        # written later on the page hid it in a list beside the quote ("Propositions B, C, and D").
        found = {s for s, _ in self.locate(value, cut_end=False, limit=500)}
        qt = TOKEN_RE.findall(norm(value))
        found.update(self._slash_positions(qt))
        found.update(self.date_positions(value) or [])
        found.update(self._shared_head_positions(qt))
        found.update(self._shared_lead_positions(qt))
        return sorted(found)

    def _shared_lead_positions(self, qt: List[str]) -> List[int]:
        """Where the page names this as one of a list after a shared plural word: "Propositions B, C, and D" names
        Proposition C (Northside ISD's bond page), as "Questions 1 and 2" names Question 2."""
        if len(qt) < 2 or len(qt) > 3:
            return []
        lead, rest = qt[0], qt[1:]
        if not any(w in self.positions for w in (lead + "s", lead + "es")) or rest[-1] not in self.positions:
            return []
        item = r"[a-z0-9][a-z0-9'.-]*"
        tail = r"\s+".join(map(re.escape, rest))
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(lead)}(?:s|es)\s+(?:{item}\s*,\s*|{item}\s*,?\s*(?:and|or|&)\s+)*"
                             rf"{tail}(?![a-z0-9])")
        return [bisect.bisect_left(self.starts, m.start()) for m in pattern.finditer(self.text)][:500]

    def _shared_head_positions(self, qt: List[str]) -> List[int]:
        """Where the page names this as one of a list sharing its last words: "Grant, Roosevelt and Franklin
        Elementary School" names Grant Elementary School and Roosevelt Elementary School (SMMUSD's bond update), as
        "Washington and Lincoln Middle Schools" names both schools."""
        last = qt[-1]
        starts = self.positions.get(qt[0])
        if len(qt) < 2 or not starts or not any(w in self.positions for w in (last, last + "s", last + "es")):
            return []
        out: List[int] = []
        for k in range(1, len(qt)):
            own = r"\s+".join(map(re.escape, qt[:k]))
            head = r"\s+".join(map(re.escape, qt[k:])) + r"(?:s|es)?"
            pattern = re.compile(rf"{own}(?:\s*,\s*{LIST_ITEM})*\s*,?\s+(?:and|or|&)\s+{LIST_ITEM}\s+{head}(?![a-z0-9])")
            out += [p for p in starts if pattern.match(self.text, self.starts[p])]
        return sorted(set(out))[:500]

    def date_positions(self, value: str) -> Optional[List[int]]:
        """Where the page writes the date ``value`` holds in ISO form (``2026-10-22``, ``2025-10``, ``2029``,
        ``2026-fall``), in any common written form: "Thursday, October 22, 2026", "Oct. 22", "10/22/2026",
        "22 October", "October 2025", "Oct 15, 2025" (for the month), "2028-29" (for 2029), "fall 2026". None when
        ``value`` is not such a date. Models asked for a date as written still write it in ISO form (CCSD15's "Bid
        due date: Thursday, October 22, 2026" came back "2026-10-22" 59 times)."""
        m = ISO_DATE_VALUE_RE.match((value or "").strip().lower())
        if not m:
            return None
        y, mo, d, season = m.group(1), m.group(2), m.group(3), m.group(4)
        yy = y[2:]
        # A day written without its year ("Nov. 3") is that day in the year nearest the page's own date, not in any
        # year: Northside ISD's 2026 bond page came back "2020-11-03" for "the Nov. 3 ballot".
        yearless_ok = not d or self.anchor is None or nearest_year(int(mo), int(d), self.anchor) == int(y)
        year_after = re.compile(rf"\s*,?\s*'?(?:{y}|{yy})\b")
        other_year = rf"(?!,?\s*(?!{y}\b|{yy}\b)\d{{2,4}}\b)"     # no year written after it, or this one
        patterns: List[str] = []
        if season:
            names = "fall|autumn" if season in ("fall", "autumn") else season
            patterns.append(rf"\b(?:{names})\s+(?:of\s+)?(?:{y}|'{yy})\b")
        elif d:
            month, day = MONTH_NAMES[int(mo) - 1], str(int(d))
            suffix = r"(?:st|nd|rd|th)?"
            # "the 3rd day of November, 2026": orders and notices of election (Northside ISD's).
            patterns += [rf"\b(?:{month})\.?\s+0?{day}{suffix}\b{other_year}",
                         rf"\b0?{day}{suffix}\s+(?:day\s+)?(?:of\s+)?(?:{month})\b\.?{other_year}",
                         rf"\b0?{int(mo)}[/.-]0?{day}(?:[/.-](?:{y}|{yy})\b|(?![/.-]?\d))",
                         rf"\b{y}-{mo}-{d}\b"]
        elif mo:
            month = MONTH_NAMES[int(mo) - 1]
            patterns += [rf"\b(?:{month})\.?,?\s+(?:\d{{1,2}}(?:st|nd|rd|th)?,?\s+)?(?:{y}|'{yy})\b",
                         rf"\b0?{int(mo)}/(?:\d{{1,2}}/)?{y}\b", rf"\b{y}-{mo}\b"]
        else:
            prev = f"{int(y) - 1}"
            patterns += [rf"(?<![\d.$,])\b{y}\b(?![.,]\d)", rf"\b{prev}\s?-\s?(?:{yy}|{y})\b"]
        found = set()
        for p in patterns:
            for hit in re.finditer(p, self.text):
                written = hit.group()
                if not yearless_ok and not (written.startswith(y) or re.search(rf"[/.-](?:{y}|{yy})$", written)
                                            or year_after.match(self.text, hit.end())):
                    continue
                found.add(bisect.bisect_left(self.starts, hit.start()))
        return sorted(found)

    def _slash_positions(self, qt: List[str]) -> List[int]:
        """Where the page writes these words with one of them in a slash group: "Blue Business Cash/Plus" names
        both the Blue Business Cash and the Blue Business Plus."""
        if self._slash_words is None:
            self._slash_words = {w for m in SLASH_GROUP_RE.finditer(self.text) for w in m.group().split("/")}
        if len(qt) < 2 or not any(w in self._slash_words for w in qt):
            return []
        alt = [rf"(?:[a-z0-9]+/)*{re.escape(w)}(?:/[a-z0-9]+)*" for w in qt]
        pattern = re.compile(r"(?<![a-z0-9/])" + r"[^a-z0-9]+".join(alt) + r"(?![a-z0-9/])")
        return [bisect.bisect_left(self.starts, m.start()) for m in pattern.finditer(self.text)][:500]

    def _number_index(self) -> Dict[float, List[int]]:
        if self._numbers is None:
            self._numbers = {}
            for m in QUOTE_NUMBER_RE.finditer(self.text):
                pos = bisect.bisect_left(self.starts, m.start())
                n = float(m.group(1))
                self._numbers.setdefault(round(n, 4), []).append(pos)
                if m.group(2):
                    self._numbers.setdefault(round(n * SCALE[m.group(2)], 4), []).append(pos)
            # "No Annual Fee", "none", "free", "waived" state a zero as words.
            for m in ZERO_RE.finditer(self.text):
                self._numbers.setdefault(0.0, []).append(bisect.bisect_left(self.starts, m.start()))
        return self._numbers

    def number_positions(self, value: float) -> List[int]:
        """Where the page writes ``value`` (as written, with a scale word, or as a percentage), sorted."""
        index, v = self._number_index(), abs(float(value))
        return sorted(set(index.get(round(v, 4), [])) | set(index.get(round(v * 100, 4), [])))

    def has_number(self, value: float) -> bool:
        """Whether the page writes ``value`` anywhere (as written, with a scale word, or as a percentage)."""
        return bool(self.number_positions(value))

    def contains(self, quote: str, cut_end: bool = True) -> bool:
        """Whether the page holds ``quote``. ``cut_end``: a quote of four words or more may end part-way through
        a word ("... $179 1s" for "$179 1st"), as models cut long quotes; a value never may."""
        return bool(self.locate(quote, cut_end=cut_end, limit=1))

    def locate(self, quote: str, cut_end: bool = True, limit: int = 50) -> List[Span]:
        """The places the page holds ``quote`` (at most ``limit``): verbatim after normalization, the same words
        with symbols moved, or near-verbatim and stitched (four words or more). Each kind is tried only when the one
        before found nothing.

        A quote of fewer than four words must be whole words of the page: "CA" is not in "education". A longer one
        may begin or end inside a word, where the page runs words together ("ifriend-referralThis is a
        friend-referral offer", a label and the text after it), and its first word is then the page's."""
        q = norm(quote)
        if not q:
            return []
        qt = TOKEN_RE.findall(q)
        short = len(qt) < 4
        spans: List[Span] = []
        at = self.text.find(q)
        while at >= 0 and len(spans) < limit:
            if not self._cuts_number(at, at + len(q)) and not (short and self._cuts_word(at, at + len(q))):
                k = bisect.bisect_right(self.starts, at) - 1
                inside = k >= 0 and at < self.starts[k] + len(self.tokens[k])
                first = k if inside else bisect.bisect_left(self.starts, at)
                last = bisect.bisect_left(self.starts, at + len(q)) - 1
                spans.append((first, max(first, last)))
            at = self.text.find(q, at + 1)
        if spans:
            return spans
        spans = self._sequence(qt, cut_end=cut_end, limit=limit)
        if spans:
            return spans
        if len(qt) < 4:
            # A short quote joined from lines or pieces is matched piece by piece too: ChargeTech's menu quoted as
            # "- [Government](...)\n  - [Healthcare](...)\n  - [Corporate](...)", leaving out the two lines between,
            # was rejected though each line is there (f31).
            return self._parts(quote, cut_end, limit) if QUOTE_JOIN_RE.search(quote.strip()) else []
        need = int(len(qt) * 0.85 + 0.999)
        numbers = {i for i, t in enumerate(qt) if any(c.isdigit() for c in t)}   # 834, fy27, 03pm
        ends: Dict[int, Tuple[int, int]] = {}      # where each match ends -> (quote words matched, start)
        # A walk begins at the quote's first word; when none does, at its second or third, the words before being
        # ones the model put in front ("The New Jersey Schools Development Authority Announces ..." for a headline
        # that begins "New Jersey"), as long as enough of the quote is left to match.
        for lead in range(min(LEAD_WORDS, len(qt) - need) + 1):
            for start in self._starts(qt[lead:]):
                walk = self._matches_from(qt, start, need, numbers, lead)
                if walk is None:
                    continue
                # Walks from two starts can end at one place: from an earlier "Other" (alone, so not counted) that
                # jumped to "SMS projects include ...", and from the "Other" that begins the sentence. The match is
                # the walk that matched the most of the quote, then the shortest.
                first, end, matched = walk
                if end not in ends or (matched, first) > ends[end]:
                    ends[end] = (matched, first)
                if len(ends) >= limit:
                    break
            if ends:
                break
        return [(first, end) for end, (_, first) in ends.items()] or self._parts(quote, cut_end, limit)

    def _cuts_word(self, start: int, end: int) -> bool:
        """Whether text[start:end] begins inside a word ("CA" in "education"), or ends inside one other than at a
        plural ending ("Office Standing Desk" for "... Carts" is the same thing). Letters run into digits
        ("Schools2901", as extraction joins lines) are two words."""
        t = self.text
        if 0 < start < len(t) and t[start - 1].isalpha() and t[start].isalpha():
            return True
        return 0 < end < len(t) and t[end - 1].isalpha() and t[end].isalpha() and not PLURAL_END_RE.match(t, end)

    def _cuts_number(self, start: int, end: int) -> bool:
        """Whether text[start:end] begins or ends inside a longer number: "1:1" in "1:1.5", "5 points" in "1.5
        points". Such a match is a different number."""
        t = self.text
        if end > start and t[end - 1].isdigit() and end < len(t) and (
                t[end].isdigit() or (t[end] in ".," and end + 1 < len(t) and t[end + 1].isdigit())):
            return True
        return start > 0 and start < len(t) and t[start].isdigit() and (
            t[start - 1].isdigit() or (t[start - 1] in ".," and start > 1 and t[start - 2].isdigit()))

    def _parts(self, quote: str, cut_end: bool, limit: int) -> List[Span]:
        """A quote the model joined from pieces of one entry ("United Business Card; issued by Chase; 90K miles
        after $5K spend"): every piece must be on the page, in any order, all in one table row or, outside tables,
        within ``STITCH_WINDOW`` words of each other in one section."""
        pieces = [p for p in QUOTE_JOIN_RE.split(quote) if TOKEN_RE.search(norm(p))]
        if len(pieces) < 2 or len(pieces) > 40:
            return []
        found = [self.locate(p, cut_end=cut_end and i == len(pieces) - 1, limit=ITEM_SPANS)
                 for i, p in enumerate(pieces)]
        if not all(found):
            return []
        pivot = min(range(len(found)), key=lambda i: len(found[i]))
        out: List[Span] = []
        for span in found[pivot]:
            row = self._row(span[0])
            if row is not None:
                lo, hi, sections = row.start, row.end - 1, None
            else:
                lo, hi = span[0] - STITCH_WINDOW, span[1] + STITCH_WINDOW
                sections = {self.section(span[0])}
            chosen = [span]
            for i, spans in enumerate(found):
                if i == pivot:
                    continue
                inside = [s for s in spans if lo <= s[0] and s[1] <= hi
                          and (sections is None or self.section(s[0]) in sections)]
                if not inside:
                    break
                # The nearest place on the side the quote puts it: "**General Renovations** - Westlake Middle" is
                # the Westlake under that heading, not the one ending the list just above it. Pieces out of the
                # page's order are still found when there is none on that side.
                ordered = [s for s in inside if (s[0] < span[0]) == (i < pivot)]
                chosen.append(min(ordered or inside, key=lambda s: abs(s[0] - span[0])))
            else:
                out.append((min(s[0] for s in chosen), max(s[1] for s in chosen)))
                if len(out) >= limit:
                    break
        return out

    def _starts(self, qt: List[str], cap: int = 200) -> List[int]:
        """Where a near-verbatim walk for ``qt`` may begin: the places of its first word. When that word is common
        ("no", "the"), only the few before each place of the quote's rarest word (within ``STITCH_WINDOW``), so a
        page with thousands of them is still searched where the quote can be."""
        first = self.positions.get(qt[0], [])
        if len(first) <= cap:
            return first
        present = [i for i in range(len(qt)) if self.positions.get(qt[i])]
        rare = self.positions[qt[min(present, key=lambda i: len(self.positions[qt[i]]))]]
        starts: set = set()
        for r in rare[:cap]:
            lo = bisect.bisect_left(first, r - STITCH_WINDOW)
            hi = bisect.bisect_right(first, r)
            starts.update(first[max(lo, hi - 5):hi])
        return sorted(starts)

    def _sequence(self, qt: List[str], cut_end: bool = False, limit: int = 50) -> List[Span]:
        """Where the page holds exactly these words, in order and adjacent, whatever stands between them: a name
        written "Carnival® Rewards Mastercard®" on the page and "Carnival\\n® Rewards Mastercard\\n®" in an answer
        (symbols and line breaks moved) is the same name. With ``cut_end`` (four words or more) the last word may be
        the start of the page's word, but a cut never ends inside a number: "1s" is "1st", "17" is not "179".
        Searched from the rarest word."""
        cut = cut_end and len(qt) >= 4
        body = qt[:-1] if cut else qt
        if not body:
            return []
        k = min(range(len(body)), key=lambda i: len(self.positions.get(body[i], ())))
        n = len(body)
        spans: List[Span] = []
        for p in self.positions.get(body[k], ()):
            s = p - k
            if s < 0 or self.tokens[s:s + n] != body:
                continue
            if cut:
                word, part = (self.tokens[s + n] if s + n < len(self.tokens) else ""), qt[-1]
                if not (word == part or (word.startswith(part) and not part[-1].isdigit())):
                    continue
            elif self._cuts_number(self.starts[s], self.starts[s + n - 1] + len(self.tokens[s + n - 1])):
                continue
            spans.append((s, s + len(qt) - 1))
            if len(spans) >= limit:
                break
        return spans

    def _matches_from(self, qt: List[str], start: int, need: int, numbers: set,
                      lead: int = 0) -> Optional[Tuple[int, int, int]]:
        """Where the quote is when the page holds its tokens in order from ``start`` (85% of them, and every
        number), and how many of them it matched; None when it does not. ``start`` is the place of ``qt[lead]``:
        the words before it, which the model added, count as unmatched. The match begins at the first run of two
        words or more: a lone first word ("and" long before the sentence the walk jumped to) is not part of it.

        Near-verbatim: each token within three page tokens of the previous match (models drop or add a word).
        Stitched: a listing card keeps name, price and stock label in separate elements and models quote them as
        one line, so up to ``STITCH_JUMPS`` jumps forward within ``STITCH_WINDOW`` tokens are allowed. A jump goes
        to the nearest place where one of the next three quote words is followed by the word after it, so words the
        model added ("Cash+ Visa Card" for "Cash+") are skipped instead of sending the walk to a later card, and a
        lone number found somewhere nearby is not evidence. A number that differs from the page never passes,
        however close the rest of the quote is: where the page has another number in its place ("Card 100K Points"
        quoted as "Card 150K Points"), the walk stops rather than jumping to "150K Points" on a neighbouring card."""
        runs: List[List[int]] = [[lead]]
        run_at = [start]        # where each run begins on the page
        pos, jumps, qi = start, 0, lead + 1
        limit = start + STITCH_WINDOW
        row = self._row(start)
        if row is not None:     # a table row is one entry: a quote begun in it is not continued in the next
            limit = min(limit, row.end - 1)
        while qi < len(qt):
            nxt = self._next(qt[qi], pos)
            if nxt is not None and nxt <= min(pos + 3, limit):
                pos = nxt
                runs[-1].append(qi)
                qi += 1
                continue
            best: Optional[Tuple[int, int]] = None
            if jumps < STITCH_JUMPS:
                # Of the places one of the next three quote words is followed by the word after it, the one whose
                # run goes furthest; then the one skipping fewest quote words; then the nearest. A list heading
                # quoted with the 13th bullet under it ("1:1 conversion ratio: Turkish Airlines Miles&Smiles")
                # must not settle on "Singapore Airlines KrisFlyer, TAP Miles" a few bullets earlier.
                rank: Optional[Tuple[int, int, int]] = None
                for j in range(qi, min(qi + 3, len(qt) - 1)):
                    for p in self._confirmed(qt[j], qt[j + 1], pos, limit):
                        # Where the page has the quote's word before this one right before it, in another sentence than
                        # the walk's, the quote is here, not stitched from a piece further back: "The partnership is
                        # effective immediately." took "the partnership" from a sentence 190 words above "This
                        # partnership is effective immediately." and passed with "The" for "This" (a 1,209-character
                        # passage, f32). In one sentence it is a stretch the model left out ("include the [Will Rogers
                        # building and the] McKinley ...").
                        if j > 0 and self.tokens[p - 1] == qt[j - 1] and self._sentence_ends(pos, p):
                            continue
                        key = (self._run_length(qt, j, p, limit), qi - j, -p)
                        if rank is None or key > rank:
                            rank, best = key, (p, j)
            if best is None:
                qi += 1
                continue
            # The jump skips page words: if they hold a different number where the quote's next numbers are (a
            # jump to "after $5K spend" over "after $2,500 spend"), the quote changed a number.
            if any(self._contradicts(qt, q, pos, best[0])
                   for q in range(best[1], min(best[1] + 3, len(qt))) if q in numbers):
                return None
            pos, jumps, qi = best[0], jumps + 1, best[1] + 1
            runs.append([best[1]])
            run_at.append(best[0])
        # A word counts only in a run of two or more: a lone first word (a number that is also elsewhere on the
        # page, where the walk began) is no more evidence than a lone word jumped to.
        counted = {qi for run in runs if len(run) >= 2 for qi in run}
        if len(counted) < need or not numbers <= counted:
            return None
        # A stitched quote needs one run that carries it (a product's name, a sentence of terms): three scraps of
        # two or three words each ("Marriott Bonvoy" + "American Express Card" + "200K Points" from different
        # cards) are not a quote.
        if len(runs) > 1 and max(len(r) for r in runs) < max(3, math.ceil(0.4 * len(qt))):
            return None
        return next(at for at, run in zip(run_at, runs) if len(run) >= 2), pos, len(counted)

    def _sentence_ends(self, a: int, b: int) -> bool:
        """Whether a sentence ends between words ``a`` and ``b`` (not at an abbreviation's or an initial's point)."""
        lo, hi = self.starts[a] + len(self.tokens[a]), self.starts[b]
        return any(_unit_stop(self.text, m) for m in UNIT_STOP_RE.finditer(self.text, lo, hi))

    def _contradicts(self, qt: List[str], qi: int, after: int, before: int) -> bool:
        """Whether the page words a jump to the quote's number ``qt[qi]`` would skip (between ``after`` and
        ``before``) hold a different number in its place: followed by the quote's next word ("100k points" for
        "150k points"), or of the same shape when it is the quote's last word ("70k" for "90k"). Other numbers
        skipped (a rating between a product's name and its price) are no contradiction."""
        shape = re.sub(r"\d+", "0", qt[qi])
        for w in range(after + 1, min(before, len(self.tokens))):
            tok = self.tokens[w]
            if tok == qt[qi] or not any(c.isdigit() for c in tok):
                continue
            if qi + 1 < len(qt):
                if w + 1 < len(self.tokens) and self.tokens[w + 1] == qt[qi + 1]:
                    return True
            elif re.sub(r"\d+", "0", tok) == shape:
                return True
        return False

    def _next(self, tok: str, after: int) -> Optional[int]:
        cands = self.positions.get(tok)
        if not cands:
            return None
        i = bisect.bisect_right(cands, after)
        return cands[i] if i < len(cands) else None

    def _confirmed(self, tok: str, then: str, after: int, limit: int, cap: int = 4) -> List[int]:
        """The first places after ``after`` (up to ``limit``, at most ``cap``) where ``tok`` is followed within three
        words by ``then``."""
        cands = self.positions.get(tok)
        out: List[int] = []
        if not cands:
            return out
        for i in range(bisect.bisect_right(cands, after), len(cands)):
            c = cands[i]
            if c > limit:
                break
            n = self._next(then, c)
            if n is not None and n <= c + 3:
                out.append(c)
                if len(out) >= cap:
                    break
        return out

    def _run_length(self, qt: List[str], j: int, p: int, limit: int) -> int:
        """How many quote words from ``qt[j]`` (at page word ``p``) follow on, each within three words."""
        n, cur = 1, p
        for k in range(j + 1, len(qt)):
            nxt = self._next(qt[k], cur)
            if nxt is None or nxt > min(cur + 3, limit):
                break
            cur, n = nxt, n + 1
        return n


@dataclass
class _Around:
    hay: Haystack
    heads: List[Tuple[int, int]]
    row: Optional[Tuple[int, int]]
    sections: set
    window: Tuple[int, int]
    row_index: Optional[int] = None
    header_index: Optional[int] = None

    def header_only(self, positions: List[int]) -> bool:
        """Whether ``positions`` reach the quote's entry only through its table's header row."""
        if self.header_index is None or self.row is None:
            return False
        h = self.hay.rows[self.header_index]
        return Haystack._any_in(positions, h.start, h.end) and not Haystack._any_in(positions, *self.row) and not any(
            Haystack._any_in(positions, lo, hi) for lo, hi in self.heads if (lo, hi) != (h.start, h.end))

    def has(self, positions: List[int]) -> bool:
        if any(Haystack._any_in(positions, lo, hi) for lo, hi in self.heads):
            return True
        if self.row is not None:
            return Haystack._any_in(positions, *self.row)
        lo, hi = self.window
        for i in range(bisect.bisect_left(positions, lo), len(positions)):
            p = positions[i]
            if p > hi:
                return False
            if self.hay.section(p) in self.sections:
                return True
        return False


SCALE = {"thousand": 1e3, "k": 1e3, "million": 1e6, "m": 1e6, "mm": 1e6, "billion": 1e9, "bn": 1e9, "b": 1e9}
QUOTE_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(thousand|million|billion|bn|mm|k|m|b)?\b")


ZERO_RE = re.compile(r"\b(no|none|free|zero|waived)\b|\$0\b")


def number_in_quote(value: float, quote: str) -> Optional[bool]:
    """Whether ``quote`` states ``value`` (as written, with a scale word, or as a percentage, and 0 as "no",
    "none", "free", "zero", "waived" or "$0": "No Annual Fee"); None when the quote has no digits to check against
    (a number written in words)."""
    q = norm(quote)
    if float(value) == 0 and ZERO_RE.search(q):
        return True
    found = []
    for m in QUOTE_NUMBER_RE.finditer(q):
        n = float(m.group(1))
        found.append(n)
        if m.group(2):
            found.append(n * SCALE[m.group(2)])
    if not found:
        return None
    v = abs(float(value))
    return any(abs(v - n) <= 0.005 * n + 1e-9 or abs(v * 100 - n) <= 1e-6 for n in found)


def to_number(v: Any, integer: bool) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if integer and float(v).is_integer() else (round(v) if integer else v)
    if not isinstance(v, str):
        return None
    m = re.search(r"(-?\d[\d,]*\.?\d*)\s*(thousand|million|billion|bn|mm|k|m|b)?\b", v.replace("$", "").strip(), re.I)
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    if m.group(2):
        n *= SCALE[m.group(2).lower()]
    return int(round(n)) if integer else (int(n) if n.is_integer() else n)


def to_bool(v: Any) -> Optional[bool]:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("yes", "true", "y", "1"):
        return True
    if isinstance(v, str) and v.strip().lower() in ("no", "false", "n", "0"):
        return False
    return None


def nearest_year(month: int, day: int, anchor: datetime) -> int:
    """The year in which a day written without its year falls nearest ``anchor``, as ``to_date`` completes it."""
    best: Optional[Tuple[int, int]] = None
    ref = anchor.date()
    for year in (anchor.year - 1, anchor.year, anchor.year + 1):
        try:
            gap = abs((datetime(year, month, day).date() - ref).days)
        except ValueError:          # February 29 in a year without it
            continue
        if best is None or gap < best[0]:
            best = (gap, year)
    return best[1] if best else anchor.year


def to_date(v: Any, anchor: datetime, with_time: bool) -> Optional[str]:
    """ISO date (or date-time); a date written without a year takes the year nearest ``anchor``."""
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip()
    p = parse_date(s)
    if p is None:
        return None
    when = p[0]
    if not re.search(r"\b(19|20)\d{2}\b", s):  # year-less: re-anchor
        best = None
        for year in (anchor.year - 1, anchor.year, anchor.year + 1):
            try:
                cand = when.replace(year=year)
            except ValueError:
                continue
            if best is None or abs(cand - anchor) < abs(best - anchor):
                best = cand
        when = best or when
    if with_time and p[1] == "datetime":
        return when.isoformat().replace("+00:00", "Z")
    return when.date().isoformat()


NULL_TEXT = {"", "null", "none", "n/a", "na", "not stated", "not given", "unknown"}


def coerce(value: Any, s: Dict[str, Any], anchor: datetime) -> Tuple[Any, Optional[str]]:
    """(coerced value, problem) for one scalar. A model that writes "null" or "N/A" as text means no value, unless
    the field's own choices hold it: "unknown" is an answer where the caller offered it (one app's
    record_kind came back null on 84 of 113 measures, each "unknown" erased)."""
    if value is None:
        return None, None
    if "enum" in s and isinstance(value, str):
        match = next((e for e in s["enum"] if isinstance(e, str) and e.lower() == value.strip().lower()), None)
        if match is not None:
            return match, None
    if isinstance(value, str) and value.strip().lower() in NULL_TEXT:
        return None, None
    t = _type_of(s)
    if t in ("number", "integer"):
        n = to_number(value, t == "integer")
        return n, (None if n is not None else "not_a_number")
    if t == "boolean":
        b = to_bool(value)
        return b, (None if b is not None else "not_a_boolean")
    out = value if isinstance(value, str) else str(value)
    if s.get("format") in ("date", "date-time"):
        d = to_date(out, anchor, s.get("format") == "date-time")
        if d is None:
            return None, "not_a_date"
        out = d
    if "enum" in s:
        match = next((e for e in s["enum"] if isinstance(e, str) and e.lower() == out.strip().lower()), None)
        return (match, None) if match is not None else (None, "not_in_enum")
    return out.strip(), None


# ---------------------------------------------------------------- structured-data shortcut

# Field name -> where its value sits in the page's structured data, in order of trust: schema.org first, then the
# visible SKU and stock labels next to a product's H1 (content.visible_labels; they matched the rendered page on
# 47 of 47 products in E7).
STRUCTURED_ALIASES: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "price": (("product", "price"),), "currency": (("product", "currency"),),
    "sku": (("product", "sku"), ("labels", "sku")), "brand": (("product", "brand"),),
    "availability": (("product", "availability"), ("labels", "stock")),
    "stock": (("labels", "stock"), ("product", "availability")),
    "in_stock": (("product", "availability"), ("labels", "stock")),
    "product_name": (("product", "name"), ("labels", "h1")),
    "headline": (("article", "headline"),), "author": (("article", "author"),),
    "event_name": (("event", "name"),), "start_date": (("event", "start"),), "end_date": (("event", "end"),),
    "location": (("event", "location"),),
}
IN_STOCK = {"instock", "in stock", "available", "limitedavailability", "limited availability", "onlineonly", "instoreonly"}
OUT_OF_STOCK = {"outofstock", "out of stock", "soldout", "sold out", "discontinued", "unavailable", "backorder",
                "preorder", "pre-order", "on backorder"}


def _stock_bool(raw: Any) -> Optional[bool]:
    v = re.sub(r"\s+", " ", str(raw or "")).strip().lower()
    return True if v in IN_STOCK else False if v in OUT_OF_STOCK else None


def from_structured(schema: Dict[str, Any], structured: Dict[str, Any], anchor: datetime) -> Optional[Dict[str, Any]]:
    """Values for a flat schema whose every property maps onto the page's structured data; None when any does not."""
    values, evidence = {}, {}
    for k, s in schema["properties"].items():
        if _type_of(s) not in SCALAR_TYPES:
            return None
        where = STRUCTURED_ALIASES.get(k.lower(), ())
        if not where and k.lower() == "name" and structured.get("product"):
            where = (("product", "name"), ("labels", "h1"))
        raw = next((r for sec, key in where if (r := (structured.get(sec) or {}).get(key)) not in (None, "")), None)
        if raw is None:
            return None
        if _type_of(s) == "boolean" and k.lower() == "in_stock":
            v, problem = _stock_bool(raw), None
        else:
            v, problem = coerce(raw, s, anchor)
        if problem or v is None:
            return None
        values[k] = v
        evidence[k] = {"quote": str(raw), "verified": True, "source": "structured_data"}
    return {"values": values, "evidence": evidence}


# ---------------------------------------------------------------- results

@dataclass
class FieldsResult:
    values: Dict[str, Any] = field(default_factory=dict)
    evidence: Dict[str, Any] = field(default_factory=dict)
    # Each list item field's own evidence, by path (``bonds[0].amount``); given to callers asking for it
    # (``field_evidence``, see ``with_field_evidence``).
    field_evidence: Dict[str, Any] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)
    rejected: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    source: str = "model"           # model | structured_data | none
    model: Optional[str] = None
    chunks: int = 0
    failed_chunks: int = 0          # pieces of the page no model answered: the values cover the rest only
    truncated_chunks: int = 0       # list pieces whose answer was cut off at the output limit even split small
    error: Optional[str] = None

    @property
    def partial(self) -> bool:
        return self.failed_chunks > 0 or self.truncated_chunks > 0

    def as_dict(self) -> Dict[str, Any]:
        out = {"values": self.values, "evidence": self.evidence, "missing": self.missing, "source": self.source}
        for k in ("field_evidence", "rejected", "warnings"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        if self.model:
            out["model"] = self.model
        if self.chunks:
            out["chunks"] = self.chunks
        if self.failed_chunks:
            out["failed_chunks"] = self.failed_chunks
        if self.truncated_chunks:
            out["truncated_chunks"] = self.truncated_chunks
        if self.partial:
            out["partial"] = True
        if self.error:
            out["error"] = self.error
        return out


def with_field_evidence(data: Dict[str, Any], wanted: bool) -> Dict[str, Any]:
    """A fields answer as the caller asked for it: list item fields' own evidence joined into ``evidence`` by path,
    or left out."""
    extra = data.get("field_evidence")
    out = {k: v for k, v in data.items() if k != "field_evidence"}
    if wanted and extra:
        out["evidence"] = {**(data.get("evidence") or {}), **extra}
    return out


# Where a value's passage stops: a sentence's end (not an abbreviation's or an initial's point), a blank line, or a
# line starting a list item, heading or table row. A PDF's single line breaks are only its layout.
UNIT_STOP_RE = re.compile(r"[.!?][\"'”’)\]]*(?=\s|$)|\n[ \t]*\n|\n(?=[ \t]*(?:[-*+•]\s|\d{1,3}[.)]\s|#{1,6}\s|\|))")
UNIT_ABBREVIATIONS = {"jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "no",
                      "nos", "st", "mr", "mrs", "ms", "dr", "inc", "co", "corp", "ltd", "vs", "etc", "approx", "est",
                      "dist", "sch", "twp", "ave", "rd", "u.s", "p.m", "a.m"}
UNIT_MAX_CHARS = 400    # of a value's passage either side of the value, when no sentence boundary comes sooner


def _unit_stop(source: str, m: "re.Match[str]") -> bool:
    """Whether a boundary match really ends a unit: a point after an abbreviation ("Nov. 3") or an initial does not."""
    if not m.group().startswith("."):
        return True
    word = re.search(r"([A-Za-z.]+)$", source[max(0, m.start() - 12):m.start()])
    w = (word.group(1) if word else "").lower().strip(".")
    return not (w in UNIT_ABBREVIATIONS or (len(w) == 1 and w.isalpha()))


def _unit_around(source: str, s: int, e: int) -> Tuple[int, int]:
    """The sentence, list item or paragraph of ``source`` holding characters [s, e), at most UNIT_MAX_CHARS either
    side of them."""
    lo = max(0, s - UNIT_MAX_CHARS)
    start = lo
    for m in UNIT_STOP_RE.finditer(source, lo, s):
        if _unit_stop(source, m):
            start = m.end()
    if start == lo and lo > 0:
        space = source.find(" ", lo, s)
        start = space + 1 if space != -1 else lo
    hi = min(len(source), e + UNIT_MAX_CHARS)
    end = hi
    for m in UNIT_STOP_RE.finditer(source, e, hi):
        if _unit_stop(source, m):
            end = m.end() if m.group().startswith((".", "!", "?")) else m.start()
            break
    else:
        if hi < len(source):
            space = source.rfind(" ", e, hi)
            end = space if space != -1 else hi
    while start < s and source[start].isspace():
        start += 1
    while end > e and source[end - 1].isspace():
        end -= 1
    return start, end


def _field_evidence(hay: Haystack, pos: int, n_words: int, item: Dict[str, Any]) -> Dict[str, Any]:
    """The evidence of one list item field whose value is at word ``pos``: its table row, heading or sentence in the
    returned content, with where the value is in it (``value_offsets``). A value in the page title is quoted as the
    title; one the content cannot show (structured data) rests on the item's own evidence."""
    if pos < hay.title_words:
        return {"quote": hay.title, "verified": True, "source": "page_title"}
    at = hay.passage((pos, pos + max(1, n_words) - 1)) if hay.source is not None else None
    if at is None:
        return dict(item)
    source = hay.source or ""
    unit: Optional[Tuple[int, int]] = None
    row = hay._row(pos)
    if row is not None:
        unit = hay.passage((row.start, row.end - 1))
    else:
        head = next((h for h in hay.headings if h.start <= pos < h.end), None)
        if head is not None:
            unit = hay.passage((head.start, head.end - 1))
    if unit is None or not (unit[0] <= at[0] and at[1] <= unit[1]):
        unit = _unit_around(source, at[0], at[1])
    text = source[unit[0]:unit[1]]
    return {"quote": text, "verified": True, "source": "page", "passage": text, "offsets": [unit[0], unit[1]],
            "exact": True, "value_offsets": [at[0], at[1]]}


def _value_words(value: Any, s: Dict[str, Any]) -> int:
    """How many words a located value spans where the page writes it as given (a number or date: its first word)."""
    if _type_of(s) == "string" and isinstance(value, str) and not ISO_DATE_VALUE_RE.match(value.strip().lower()):
        return max(1, len(TOKEN_RE.findall(norm(value))))
    return 1


def _item_value_places(value: Any, s: Dict[str, Any], quote: str, hay: Haystack) -> Optional[List[int]]:
    """Where a list item's field value is written on the page (sorted word indexes, empty when nowhere), or None
    when it needs no place: a number its own quote states, and booleans, enums and dates, which are judgements and
    formats the model is asked to produce and rest on the item's quote."""
    t = _type_of(s)
    if t in ("number", "integer"):
        return None if number_in_quote(value, quote) else hay.number_positions(value)
    if t == "string" and "enum" not in s and s.get("format") not in ("date", "date-time"):
        return hay.value_positions(value)
    return None


def _is_substantive(value: Any, s: Dict[str, Any]) -> bool:
    """A value that says what an item is: free text or a number, not a link, an enum, a yes/no or a date."""
    t = _type_of(s)
    if t in ("number", "integer"):
        return True
    return (t == "string" and "enum" not in s and s.get("format") not in ("date", "date-time")
            and not URL_VALUE_RE.match(str(value).strip()))


def _same_column(k: str, where: List[int], row: Dict[str, Any], props: Dict[str, Any],
                 places: Dict[str, List[int]], near: "_Around", hay: Haystack) -> bool:
    """A value taken from a table's header row (a bank's name over its column) must head a column in which the
    item's row holds one of the item's other values (its ratio): "Bilt" with the Amtrak row's "2:1" only if the 2:1
    is under Bilt. A blank cell under that header, or the value sitting under another header, is a misread."""
    heads = hay.columns(near.header_index, where)
    for k2, v in row.items():
        if k2 == k or v is None or k2 not in props:
            continue
        pos = places.get(k2)
        if pos is None:
            t = _type_of(props[k2])
            if t in ("number", "integer"):
                pos = hay.number_positions(v)
            elif t == "string" and "enum" not in props[k2] and isinstance(v, str):
                pos = hay.value_positions(v)
            else:
                continue
        if heads & hay.columns(near.row_index, pos):
            return True
    return False


def _label_field(rows: List[Dict[str, Any]], props: Dict[str, Any]) -> Optional[str]:
    """The field that names the list's items: the free-text field with the most distinct values (a card or product
    name, not an issuer that many items share), when at least two items differ in it."""
    best, best_n = None, 1
    for k, sub in props.items():
        if _type_of(sub) != "string" or "enum" in sub or sub.get("format") in ("date", "date-time"):
            continue
        values = {norm(r[k]) for r in rows if isinstance(r.get(k), str) and not URL_VALUE_RE.match(r[k].strip())}
        if len(values) > best_n:
            best, best_n = k, len(values)
    return best


class _Labels:
    """Where each item's name is written, and how far its entry runs: from the name to the next other item's name,
    the next heading, or ``ITEM_WINDOW`` words, whichever comes first. Comparison pages list each attribute under
    its own heading with the item's name as a label line before its value ("## Annual fee / Atmos Ascent / $95"),
    so the value is beside the name rather than the quote. A name inside a longer one ("Platinum" in "Business
    Platinum") is not a place of the shorter name."""

    def __init__(self, hay: Haystack, names: List[Optional[str]]):
        self.hay = hay
        found: List[Tuple[int, int, str]] = []
        for name in {norm(n) for n in names if n}:
            found.extend((a, b, name) for a, b in hay.locate(name, cut_end=False, limit=500))
        found.sort()
        inner = {i for i, (a, b, v) in enumerate(found)
                 for j in range(max(0, i - 3), min(len(found), i + 4))
                 if j != i and found[j][2] != v and found[j][0] <= a and b <= found[j][1]
                 and (found[j][1] - found[j][0]) > (b - a)}
        self.places = [f for i, f in enumerate(found) if i not in inner]

    def regions(self, name: Optional[str]) -> List[Tuple[int, int]]:
        if not name:
            return []
        name = norm(name)
        out = []
        for i, (a, b, v) in enumerate(self.places):
            if v != name:
                continue
            end = a + ITEM_WINDOW
            nxt = next((p[0] for p in self.places[i + 1:] if p[2] != name), None)
            if nxt is not None:
                end = min(end, nxt)
            h = bisect.bisect_right(self.hay._heading_starts, a)
            if h < len(self.hay._heading_starts):
                end = min(end, self.hay._heading_starts[h])
            out.append((a, end))
        return out


def _anchor(spans: List[Span], places: Dict[str, List[int]], hay: Haystack) -> Span:
    """The place of the item's quote its other values are nearest: where the most of them are within
    ``ITEM_WINDOW`` words, in the same section. A short quote ("$500 Bonus") can be on the page many times; the
    item is the one whose name and terms sit beside it."""
    found = [p for p in places.values() if p]
    best, best_n = spans[0], -1
    for span in spans:
        near = hay.around(span)
        n = sum(1 for p in found if near.has(p))
        if n > best_n:
            best, best_n = span, n
            if n == len(found):
                break
    return best


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return norm(a) == norm(b)
    return a == b


def _drop_subsumed(rows: List[Tuple[Dict[str, Any], str]]) -> List[Tuple[Dict[str, Any], str]]:
    """List items without the ones another item already says more fully: an item is dropped when a different item
    agrees with every value it has and has more of them, or is the same item seen again. Pages repeat an entry in
    a table of contents, a summary table and its own section, and chunks overlap, so the model returns the same
    thing with more or fewer fields filled. Order is kept; the fuller item keeps its own quote."""
    filled = [sum(v is not None for v in r.values()) for r, _ in rows]
    keep = []
    for i, (row, _) in enumerate(rows):
        subsumed = False
        for j, (other, _) in enumerate(rows):
            if i == j or not all(_same(v, other.get(k)) for k, v in row.items() if v is not None):
                continue
            if filled[j] > filled[i] or (filled[j] == filled[i] and j < i):
                subsumed = True
                break
        if not subsumed:
            keep.append(rows[i])
    return keep


def _rejection(path: str, value: Any, quote: str) -> Dict[str, Any]:
    """A model value dropped for want of evidence. List paths index the model's answer, not the returned list."""
    if not quote:
        return {"path": path, "value": value, "reason": "quote_missing"}
    return {"path": path, "value": value, "reason": "quote_not_on_page", "quote": quote[:300]}


def _unwrap(answer: Any, s: Dict[str, Any], path: str, hay: Haystack, res: FieldsResult, anchor: datetime) -> Any:
    t = _type_of(s)
    if t == "object":
        answer = answer if isinstance(answer, dict) else {}
        return {k: _unwrap(answer.get(k), v, f"{path}.{k}" if path else k, hay, res, anchor)
                for k, v in s["properties"].items()}
    if t == "array" and _type_of(s["items"]) == "object":
        rows: List[Tuple[Dict[str, Any], str]] = []
        props = s["items"]["properties"]
        field_drops: Dict[int, List[Dict[str, Any]]] = {}
        found: List[Tuple[int, Dict[str, Any], str, List[Span], Dict[str, Any], Dict[str, List[int]]]] = []
        for i, item in enumerate(answer if isinstance(answer, list) else []):
            if not isinstance(item, dict):
                continue
            quote = item.get("_quote") or ""
            # Every place the quote is on the page: a short or boilerplate quote ("No Welcome Offer Non-Affiliate")
            # repeats across entries, and the item is the entry its other values are in.
            spans = hay.locate(quote, limit=ITEM_SPANS) if quote else []
            if not spans:
                res.rejected.append(_rejection(f"{path}[{i}]", {k: v for k, v in item.items() if k != "_quote"}, quote))
                continue
            row: Dict[str, Any] = {}
            places: Dict[str, List[int]] = {}
            for k, sub in props.items():
                if _type_of(sub) in SCALAR_TYPES:
                    v, problem = coerce(item.get(k), sub, anchor)
                    if problem:
                        res.warnings.append(f"{problem}:{path}[{i}].{k}")
                        v = None
                    elif v is not None:
                        fixed = _reanchored(v, sub, hay)
                        if fixed != v:
                            res.warnings.append(f"date_year_from_page:{path}[{i}].{k}")
                            v = fixed
                        where = _item_value_places(v, sub, quote, hay)
                        if where is not None:
                            places[k] = where
                    row[k] = v
                else:
                    row[k] = item.get(k)
            found.append((i, item, quote, spans, row, places))
        label = _label_field([f[4] for f in found], props)
        labels = _Labels(hay, [f[4].get(label) for f in found]) if label else None
        anchors: Dict[int, Span] = {}
        value_at: Dict[int, Dict[str, int]] = {}
        for i, item, quote, spans, row, places in found:
            # One quote cannot cover every field of an item, so each value outside it must be on the page beside it:
            # in its table row, under its headings, or within ITEM_WINDOW words in its section; or in the entry the
            # item's own name starts, once that name is verified. Not taken from another entry's block.
            anchors[id(row)] = _anchor(spans, places, hay)
            near = hay.around(anchors[id(row)])
            own: List[Tuple[int, int]] = []
            if labels is not None and row.get(label) is not None and (label not in places or near.has(places[label])):
                own = labels.regions(row[label])
            dropped = []
            at: Dict[str, int] = {}          # where each kept value is: the place beside the quote nearest it
            mid = (anchors[id(row)][0] + anchors[id(row)][1]) // 2
            for k, where in places.items():
                ok = near.has(where) or any(Haystack._any_in(where, a, b) for a, b in own)
                reason = "value_not_on_page" if not where else None if ok else "value_not_near_quote"
                if reason is None and near.header_only(where) and not _same_column(k, where, row, props, places,
                                                                                    near, hay):
                    reason = "value_not_in_its_column"
                if reason:
                    dropped.append({"path": f"{path}[{i}].{k}", "value": row[k], "reason": reason,
                                    "quote": quote[:300]})
                    row[k] = None
                else:
                    beside = [p for p in where if near.has([p]) or any(a <= p < b for a, b in own)]
                    at[k] = min(beside or where, key=lambda p: abs(p - mid))
            value_at[id(row)] = at
            # An item whose names and numbers were all dropped is not an item: what is left (a link, a yes/no) came
            # with a quote that does not state it ("For rates and fees of the Amex Gold Card, click here").
            if dropped and not any(v is not None and _is_substantive(v, props[k]) for k, v in row.items() if k in props):
                res.rejected.append({"path": f"{path}[{i}]", "value": {k: v for k, v in item.items() if k != "_quote"},
                                     "reason": "item_not_supported", "quote": quote[:300]})
                continue
            res.rejected.extend(dropped)
            if any(v is not None for v in row.values()):
                rows.append((row, quote))
                field_drops[id(row)] = dropped
        kept = _drop_subsumed(rows)
        if len(kept) < len(rows):
            res.warnings.append(f"duplicates_merged:{path}:{len(rows) - len(kept)}")
        out = []
        kept_ids = {id(row) for row, _ in kept}
        for row, _ in rows:
            if id(row) not in kept_ids:
                for entry in field_drops.get(id(row), ()):
                    entry["values_path"] = None     # the item was merged into a fuller one
        for row, quote in kept:
            # Each field dropped from an item names where the item ended up in ``values``.
            item_path = f"{path}[{len(out)}]"
            for entry in field_drops.get(id(row), ()):
                entry["values_path"] = item_path
            item_evidence = _evidence(quote, [anchors[id(row)]], hay)
            res.evidence[item_path] = item_evidence
            # Each kept field's own evidence: the passage where its value is written, or, for a value the item's quote
            # states or one the model judges (an enum, a yes/no), the item's evidence.
            at = value_at.get(id(row), {})
            for k, v in row.items():
                if v is None or k not in props or _type_of(props[k]) not in SCALAR_TYPES:
                    continue
                res.field_evidence[f"{item_path}.{k}"] = (
                    _field_evidence(hay, at[k], _value_words(v, props[k]), item_evidence) if k in at
                    else dict(item_evidence))
            out.append(row)
        if not out:
            res.missing.append(path)
        return out
    wrapped = answer if isinstance(answer, dict) else {}
    value, quote = wrapped.get("value"), wrapped.get("quote") or ""
    if value is None or value == [] or value == "":
        res.missing.append(path)
        return [] if t == "array" else None
    spans = (hay.locate(quote, limit=EVIDENCE_SPANS) or hay.link_spans(quote)[:EVIDENCE_SPANS]) if quote else []
    # A list of text is verified element by element, so its own quote is not needed: models join a list's elements
    # into one quote from several sections ("Laptops; Shared Devices; ... Connect any device ..."), which matched
    # nowhere and dropped every element though each was copied from the page (f30).
    text_list = t == "array" and _is_text(s["items"])
    if not spans and not text_list:
        # An always-answered enum's fallback ("unknown") says the page settles nothing, so no quote can show it.
        if t != "array" and answered_enum(s):
            choice, _ = coerce(value, s, anchor)
            if isinstance(choice, str) and choice.lower() in FALLBACK_CHOICES:
                return choice
        res.rejected.append(_rejection(path, value, quote))
        res.missing.append(path)
        return [] if t == "array" else None
    if t == "array":
        coerced = []
        for i, v in enumerate(value if isinstance(value, list) else [value]):
            c, problem = coerce(v, s["items"], anchor)
            if problem:
                res.warnings.append(f"{problem}:{path}")
            if c is None:
                continue
            # Each text element must be on the page: one real quote for the whole list had carried any sentence the
            # model wrote into it (news claims and product features, f27). Anywhere on
            # it, since one quote cannot sit beside every element of a list gathered from the whole page ("SOC 2
            # certified security." was dropped as not beside the quote for another feature, f28). A quote the page
            # does not hold states nothing.
            drop = _text_value_problem(c, s["items"], quote if spans else "", spans, hay, anywhere=True)
            if drop:
                res.rejected.append({**_rejection(f"{path}[{i}]", c, quote), "reason": drop})
                continue
            coerced.append(c)
        value = coerced
        if not value:
            res.missing.append(path)
            return []
        if _is_text(s["items"]):
            # Each kept element has its own evidence, where the page writes it (`claims[0]`, given with
            # field_evidence): the list's one quote may hold elements that were dropped, or none of those kept (f31).
            for j, c in enumerate(value):
                at = hay.value_span(c) if isinstance(c, str) else None
                if at is not None:
                    res.field_evidence[f"{path}[{j}]"] = _evidence(c, [at], hay)
        if not spans:
            # The list's evidence is then its first element's.
            res.evidence[path] = res.field_evidence.get(f"{path}[0]") or _evidence(value[0], [], hay)
            return value
    else:
        value, problem = coerce(value, s, anchor)
        if problem:
            res.warnings.append(f"{problem}:{path}")
            res.missing.append(path)
            return None
        fixed = _reanchored(value, s, hay)
        if fixed != value:
            res.warnings.append(f"date_year_from_page:{path}")
            value = fixed
        # A number's own quote must state it: a real sentence quoted beside a wrong or computed number is caught here.
        if t in ("number", "integer") and number_in_quote(value, quote) is False:
            res.rejected.append({**_rejection(path, value, quote), "reason": "value_not_in_quote"})
            res.missing.append(path)
            return None
        drop = _text_value_problem(value, s, quote, spans, hay)
        if drop:
            res.rejected.append({**_rejection(path, value, quote), "reason": drop})
            res.missing.append(path)
            return None
    res.evidence[path] = _evidence(quote, spans, hay)
    return value


def _is_text(s: Dict[str, Any]) -> bool:
    """A free-text field: a string that is neither an enum nor a date format, so the page must state its value."""
    return _type_of(s) == "string" and "enum" not in s and s.get("format") not in ("date", "date-time")


def _text_value_problem(value: Any, s: Dict[str, Any], quote: str, spans: List[Span], hay: Haystack, *,
                        anywhere: bool = False) -> Optional[str]:
    """Why a text value its quote does not carry is dropped, or None. A text value must be stated by its quote or on
    the page beside it, as a list item's is: a real quote does not make a value it does not state ("OH" quoted as
    "Hamilton County Board of Elections"). With ``anywhere`` (an element of a list of
    strings), on the page at all. Enums and date formats are judgements the model is asked to make and rest on the
    quote."""
    if not _is_text(s) or not isinstance(value, str) or _words_in_quote(value, quote):
        return None
    where = hay.value_positions(value)
    if where and (anywhere or any(hay.near(span, where) for span in spans)):
        return None
    return "value_not_on_page" if not where else "value_not_near_quote"


ISO_DAY_RE = re.compile(r"((?:19|20)\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])")


def _reanchored(value: Any, s: Dict[str, Any], hay: Haystack) -> Any:
    """A day the page writes only without its year, answered with a year the page does not give: the day in the year
    nearest the page's date, as a day copied without its year is completed (Northside ISD's 2026 bond page states
    "the Nov. 3 ballot", answered 2020-11-03). Any other value as it was."""
    if (hay.anchor is None or not isinstance(value, str) or _type_of(s) != "string" or "enum" in s
            or s.get("format") in ("date", "date-time")):
        return value
    m = ISO_DAY_RE.fullmatch(value.strip())
    if not m or hay.value_positions(value):
        return value
    fixed = f"{nearest_year(int(m.group(2)), int(m.group(3)), hay.anchor)}-{m.group(2)}-{m.group(3)}"
    return fixed if fixed != value and hay.value_positions(fixed) else value


def _word_forms(w: str) -> set:
    """A word and what it is without a plural ending: "devices" is "device" ("-s") as "boxes" is "box" ("-es"). Both
    endings are tried, since stripping "es" alone left "devic", which no quote's "device" matched."""
    forms = {w}
    if len(w) > 3 and w.endswith("s"):
        forms.add(w[:-1])
        if w.endswith("es"):
            forms.add(w[:-2])
    return forms


def _words_in_quote(value: str, quote: str) -> bool:
    """Whether every word of a text value is in its quote, a plural ending aside ("five years" in "with a five year
    warranty", "36 devices" in "Device slots | 36")."""
    words = TOKEN_RE.findall(norm(value))
    quote_forms = set().union(*(_word_forms(w) for w in TOKEN_RE.findall(norm(quote))))
    return bool(words) and all(_word_forms(w) & quote_forms for w in words)


def _evidence(quote: str, spans: List[Span], hay: Haystack) -> Dict[str, Any]:
    """A verified quote, with the passage of the returned content it matched (the first of ``spans`` that is in
    the content, not only in the page title or schema.org data). A quote may be verified without being one passage
    of the content: near-verbatim (a word dropped or added), stitched from one entry's pieces, or written with other
    spacing ("Released: Jun 12" for "Released\\n:   Jun 12"). ``passage`` is the content's own text from the first to
    the last word matched, ``offsets`` where it is in the item's ``content``, and ``exact`` whether the quote's words
    are one run of the passage's words: the same passage, written with other spacing, punctuation, case or Markdown."""
    out: Dict[str, Any] = {"quote": quote, "verified": True, "source": "page"}
    # A quote matched only in the schema.org data is looked for in the content too, where its passage is.
    for candidates in (spans, lambda: hay.body_spans(quote)):
        for span in candidates() if callable(candidates) else candidates:
            at = hay.passage(span)
            if at is not None and hay.source is not None:
                start, end = at
                text = hay.source[start:end]
                out.update({"passage": text, "offsets": [start, end],
                            "exact": _one_run(TOKEN_RE.findall(norm(quote)), TOKEN_RE.findall(norm(text)))})
                return out
    return out


def _one_run(qt: List[str], pt: List[str]) -> bool:
    """Whether the words ``qt`` are a run of the words ``pt``. A quote of four words or more may begin part-way
    through the page's first word and end part-way through its last, as ``Haystack.locate`` allows."""
    n = len(qt)
    if not n:
        return False
    for s in range(len(pt) - n + 1):
        if pt[s + 1:s + n - 1] != qt[1:n - 1]:
            continue
        first, last = pt[s], pt[s + n - 1]
        if n == 1:
            if first == qt[0]:
                return True
        elif (first == qt[0] or (n >= 4 and first.endswith(qt[0]))) and (
                last == qt[-1] or (n >= 4 and last.startswith(qt[-1]))):
            return True
    return False


def _unsupported(answer: Any, s: Dict[str, Any], hay: Haystack) -> Tuple[int, int]:
    """How many of an answer's list items quote nothing on the page, of how many: a piece answered from the
    model's memory ("Chase Sapphire Preferred 60,000 points after $4,000 in 3 months" on a page that never says
    it) has most of its items so."""
    items: List[Dict[str, Any]] = []

    def walk(a: Any, sch: Dict[str, Any]) -> None:
        t = _type_of(sch)
        if t == "object" and isinstance(a, dict):
            for k, sub in sch["properties"].items():
                walk(a.get(k), sub)
        elif t == "array" and _type_of(sch["items"]) == "object" and isinstance(a, list):
            items.extend(i for i in a if isinstance(i, dict))
    walk(answer, s)
    bad = sum(1 for i in items if not (i.get("_quote") and hay.contains(str(i["_quote"]))))
    return bad, len(items)


def _has_list(s: Dict[str, Any]) -> bool:
    t = _type_of(s)
    if t == "object":
        return any(_has_list(v) for v in s["properties"].values())
    return t == "array" and _type_of(s["items"]) == "object"


def _quoted(item: Any, hay: Haystack) -> bool:
    return isinstance(item, dict) and bool(item.get("_quote")) and hay.contains(str(item["_quote"]))


def _merge(into: Any, other: Any, s: Dict[str, Any], hay: Optional[Haystack] = None) -> Any:
    """Combine chunk answers: lists are concatenated without duplicates, scalars keep the first answer. Of two
    copies of one list item, the first is kept unless only the second quotes the page (with ``hay``): a piece
    answered from memory repeats real offers word for word ("Capital One Venture X, 75,000 miles after $4,000"),
    and its copy, rejected later for its quote, must not displace the copy the page's own entry gave."""
    t = _type_of(s)
    if t == "object":
        into = into if isinstance(into, dict) else {}
        other = other if isinstance(other, dict) else {}
        return {k: _merge(into.get(k), other.get(k), v, hay) for k, v in s["properties"].items()}
    if t == "array" and _type_of(s["items"]) == "object":
        index: Dict[str, int] = {}
        out: List[Any] = []
        for item in (into or []) + (other or []):
            key = json.dumps({k: v for k, v in item.items() if k != "_quote"}, sort_keys=True, default=str)
            j = index.get(key)
            if j is None or (hay is not None and not _quoted(out[j], hay) and _quoted(item, hay)):
                if j is not None:
                    out[j] = None       # the quoted copy takes its own place in page order
                index[key] = len(out)
                out.append(item)
        return [item for item in out if item is not None]
    if isinstance(into, dict) and into.get("value") not in (None, "", []):
        return into
    return other if other is not None else into


def _units(text: str, size: int) -> List[Tuple[str, str, Optional[str]]]:
    """The text as (separator before, unit, table header) in page order: whole paragraphs; a paragraph longer than
    ``size`` (FrequentMiler's offer tables are single paragraphs of 100,000 characters) as its lines, each with the
    header and separator rows of the table it is in; a line longer than ``size`` cut between words."""
    out: List[Tuple[str, str, Optional[str]]] = []
    for para in re.split(r"\n{2,}", text):
        if len(para) <= size:
            out.append(("\n\n", para, None))
            continue
        lines = para.split("\n")
        header: Optional[str] = None
        sep = "\n\n"
        for i, line in enumerate(lines):
            starts_table = (line.lstrip().startswith("|") and i + 1 < len(lines)
                            and SEPARATOR_ROW_RE.match(lines[i + 1]) is not None)
            if starts_table or not line.lstrip().startswith("|"):
                header = None
            here = header
            while len(line) > size:
                cut = line.rfind(" ", size // 2, size)
                cut = cut if cut > 0 else size
                out.append((sep, line[:cut], here))
                line, sep = line[cut:], ""
            out.append((sep, line, here))
            sep = "\n"
            if i > 0 and SEPARATOR_ROW_RE.match(line) and lines[i - 1].lstrip().startswith("|"):
                header = lines[i - 1] + "\n" + line
    return out


def split_chunks(text: str, size: int, overlap: int = 0) -> List[str]:
    """Pieces of at most ``size`` characters in page order, cut between paragraphs, inside a longer paragraph
    between lines, and inside a longer line between words: a table row is never cut in two. A piece that starts
    inside a table starts with the table's header and separator rows, so its rows keep their columns. With
    ``overlap``, a piece that starts at a paragraph repeats the previous piece's last paragraph when that is at
    most ``overlap`` characters, so an entry cut at a boundary is seen whole once."""
    parts: List[str] = []
    cur = ""
    for sep, unit, header in _units(text, size):
        if cur and len(cur) + len(sep) + len(unit) > size:
            parts.append(cur)
            if sep == "\n\n":
                tail = cur.rsplit("\n\n", 1)[-1]
                cur = tail if overlap and len(tail) <= overlap and tail != cur else ""
            else:
                cur = header or ""
            sep = "\n" if cur and sep != "\n\n" else sep
        cur = f"{cur}{sep}{unit}" if cur else unit
    if cur:
        parts.append(cur)
    return parts


def _fields_query(schema: Dict[str, Any], instructions: Optional[str]) -> str:
    names = []

    def walk(s, prefix=""):
        if _type_of(s) == "object":
            for k, v in s["properties"].items():
                names.append(f"{k.replace('_', ' ')}{(': ' + v['description']) if isinstance(v, dict) and v.get('description') else ''}")
                walk(v, k)
        elif _type_of(s) == "array":
            walk(s["items"], prefix)
    walk(schema)
    return ((instructions or "") + " " + "; ".join(names)).strip()[:2000]


async def _select(text: str, schema: Dict[str, Any], instructions: Optional[str],
                  res: FieldsResult) -> Tuple[List[str], bool]:
    """The text pieces to send: the whole text, all chunks (list schemas), or the most relevant chunks (reranked);
    and whether they cover the whole page."""
    s = get_settings()
    if _has_list(schema):
        # Lists are read whole, in chunks small enough that one chunk's items fit in one answer. Each chunk after
        # the first repeats the previous chunk's last paragraph, so an item cut at a boundary is seen whole once.
        size = min(s.fields_max_input_chars, s.fields_list_chunk_chars)
        if len(text) <= size:
            return [text], True
        chunks = split_chunks(text, size, overlap=1500)
        if len(chunks) > s.fields_max_chunks:
            res.warnings.append(f"page_truncated:{len(chunks) - s.fields_max_chunks}_chunks_skipped")
        return chunks[:s.fields_max_chunks], len(chunks) <= s.fields_max_chunks
    if len(text) <= s.fields_max_input_chars:
        return [text], True
    pieces = split_chunks(text, s.fields_max_input_chars // 4)
    llm = get_llm()
    ranked = await llm.rerank(s.rerank_model, _fields_query(schema, instructions), pieces[:200],
                              top_n=min(len(pieces), 4), purpose="fields_rerank")
    if not ranked.ok or not ranked.data:
        res.warnings.append("rerank_unavailable:page_head_used")
        return [text[:s.fields_max_input_chars]], False
    keep = sorted(set(ranked.data))[:4]
    res.warnings.append(f"long_page:{len(keep)}_of_{len(pieces)}_passages_used")
    return ["\n\n[...]\n\n".join(pieces[i] for i in keep)], False


async def _ask(model: str, text: str, url: str, title: Optional[str], structured: Dict[str, Any],
               schema: Dict[str, Any], instructions: Optional[str],
               max_tokens: Optional[int] = None) -> Tuple[Optional[Any], Optional[str]]:
    llm = get_llm()
    sd = {k: v for k, v in (structured or {}).items() if not k.startswith("_") and k != "opengraph"}
    user = (f"URL: {url}\nTitle: {title or ''}\n"
            + (f"Instructions: {instructions}\n" if instructions else "")
            + (f"Structured data on the page (quotes may come from it): {json.dumps(sd, default=str)[:3000]}\n" if sd else "")
            + f"\nPAGE:\n{text}")
    s = get_settings()
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
    thinking = {"effort": s.fields_thinking} if s.fields_thinking else None
    for attempt in (1, 2):
        res = await llm.chat_structured(model, messages, answer_schema(schema), name="page_fields", purpose="fields",
                                        max_output_tokens=max_tokens or s.fields_max_output_tokens, thinking=thinking)
        if res.ok:
            return res.data, None
        err = res.error or "model_failed"
        if err.startswith("truncated:"):
            partial = err[len("truncated:"):]
            if partial.strip():
                repaired = repair_json(partial)
                return (repaired, "output_truncated_repaired") if repaired is not None else (None, "output_truncated")
            if attempt == 1:  # reasoning spent the whole budget before answering: once more, reasoning kept low
                thinking = {"effort": "low"}
                continue
            return None, "output_truncated_by_reasoning"
        if err.startswith("unparseable_json:"):
            if attempt == 1:  # a malformed answer is rare and does not repeat; one more try
                continue
            return None, "unparseable_json"
        return None, err[:200]
    return None, "model_failed"


def repair_json(text: str) -> Optional[Any]:
    """Close a JSON document cut off mid-way. The cut goes after the last complete object or array, and the
    containers still open are closed, except that an open object directly inside a list (an unfinished list item)
    makes that cut unusable: lists lose their unfinished last item instead of keeping half of it."""
    s = text.strip()
    cuts: List[Tuple[int, Tuple[str, ...]]] = []   # (position after a closing bracket, open containers there)
    stack: List[str] = []
    in_str = esc = False
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]" and stack:
            stack.pop()
            cuts.append((i + 1, tuple(stack)))
    for pos, open_ in reversed(cuts[-200:]):
        if any(c == "{" and j > 0 and open_[j - 1] == "[" for j, c in enumerate(open_)):
            continue
        closers = "".join("}" if c == "{" else "]" for c in reversed(open_))
        try:
            return json.loads(s[:pos] + closers, strict=False)
        except ValueError:
            continue
    return None


async def extract_fields(text: str, *, url: str, title: Optional[str], structured: Dict[str, Any],
                         schema: Dict[str, Any], instructions: Optional[str], model: Optional[str] = None,
                         anchor: Optional[datetime] = None) -> FieldsResult:
    """Answer ``schema`` from ``text`` (the page's main content) and its schema.org data."""
    s = get_settings()
    model = model or s.fields_model
    anchor = anchor or datetime.now(timezone.utc)
    res = FieldsResult(model=None)
    shortcut = from_structured(schema, structured or {}, anchor) if structured else None
    if shortcut is not None:
        res.values, res.evidence, res.source = shortcut["values"], shortcut["evidence"], "structured_data"
        return res
    llm = get_llm()
    if not llm.available():
        res.source, res.error = "none", "model_unavailable"
        return res
    if not (text or "").strip():
        res.source, res.error = "none", "no_text"
        return res
    pieces, whole = await _select(text, schema, instructions, res)
    res.model, res.chunks = model, len(pieces)
    # Quotes are checked against the page itself when every piece of it was sent (a piece's repeated overlap and a
    # carried table header are not page text), and against the passages sent when only some were.
    sd = {k: v for k, v in (structured or {}).items() if not k.startswith("_")}
    hay = Haystack(text if whole else "\n".join(pieces), title=title, anchor=anchor,
                   data=json.dumps(sd, default=str) if sd else None, base_url=url)
    hay.attach_source(text)
    sem = asyncio.Semaphore(max(1, s.fields_concurrency))
    is_list = _has_list(schema)
    cap = s.fields_list_max_output_tokens if is_list else s.fields_max_output_tokens
    fallback = s.fields_fallback_model if s.fields_fallback_model and s.fields_fallback_model != model else None
    # The other model a piece is asked when the answer cannot be used: the fallback, or the default fields model
    # when the caller chose the fallback model itself.
    other = fallback or (s.fields_model if s.fields_model != model else None)
    splits = fallbacks = fallbacks_ok = 0

    async def ask(m: str, piece: str) -> Tuple[Optional[Any], Optional[str]]:
        async with sem:
            return await _ask(m, piece, url, title, structured, schema, instructions, max_tokens=cap)

    async def one(piece: str, label: str, depth: int = 0) -> List[Tuple[Optional[Any], Optional[str]]]:
        """One piece's answer. A list answer cut off at the output limit is asked again as two halves (three
        levels deep), so a dense chunk loses no items instead of keeping a repaired prefix. A piece the model could
        not answer (its provider failing, an unusable answer) is asked once of ``V2_FIELDS_FALLBACK_MODEL``, and
        so is a list answer most of whose items quote nothing on the page (a model answering from memory)."""
        nonlocal splits, fallbacks, fallbacks_ok
        data, note = await ask(model, piece)
        if is_list and note in ("output_truncated", "output_truncated_repaired") and depth < 3 and len(piece) > 1500:
            halves = split_chunks(piece, len(piece) // 2 + 1)
            if len(halves) > 1:
                splits += 1
                parts = await asyncio.gather(*(one(h, f"{label}.{n}", depth + 1) for n, h in enumerate(halves)))
                return [a for part in parts for a in part]
        if data is None and fallback:
            fallbacks += 1
            retry, retry_note = await ask(fallback, piece)
            if retry is not None:
                fallbacks_ok += 1
                return [(retry, retry_note)]
            note = f"{(note or '')[:80]}; fallback: {(retry_note or '')[:80]}"
        if is_list and data is not None and other:
            bad, n = _unsupported(data, schema, hay)
            if n >= 5 and bad * 2 >= n:
                res.warnings.append(f"unsupported_answer:piece_{label}:{model}:{bad}_of_{n}_items_not_on_page")
                retry, retry_note = await ask(other, piece)
                if retry is None:
                    res.warnings.append(f"unsupported_answer_kept:piece_{label}:{other}:no_answer")
                else:
                    bad2, n2 = _unsupported(retry, schema, hay)
                    # More items on the page wins; at equal support, fewer invented ones: a piece holding no
                    # entries at all (FrequentMiler's navigation and intro, answered with 36 remembered offers) is
                    # rightly answered with none.
                    if (n2 - bad2, -bad2) > (n - bad, -bad):
                        res.warnings.append(f"unsupported_answer_replaced:piece_{label}:{other}:{bad2}_of_{n2}")
                        return [(retry, retry_note)]
                    res.warnings.append(f"unsupported_answer_kept:piece_{label}:{other}:{bad2}_of_{n2}")
            elif bad >= 2 and bad * 5 >= n:
                # Some items came with a quote the model wrote rather than copied ("Wells Fargo Rewards points
                # transfer to JetBlue TrueBlue at a 1:1 ratio." for a bullet "JetBlue (1:1 ratio)"): the other
                # model is asked too, and its items come first, so an item it quotes properly is the one kept.
                res.warnings.append(f"unsupported_items:piece_{label}:{model}:{bad}_of_{n}_items_not_on_page")
                retry, _ = await ask(other, piece)
                if retry is not None:
                    return [(_merge(retry, data, schema, hay), note)]
        return [(data, note)]

    answers = [a for part in await asyncio.gather(*(one(p, str(i)) for i, p in enumerate(pieces))) for a in part]
    if splits:
        res.warnings.append(f"output_split:{splits}")
        res.chunks += splits
    if fallbacks:
        res.warnings.append(f"fallback_model:{fallback}:{fallbacks_ok}_of_{fallbacks}_answered")
    merged: Any = None
    for data, note in answers:
        if note and data is None:
            res.failed_chunks += 1
            res.warnings.append("model_error:" + note[:160])
            continue
        if note:
            res.warnings.append(note)
            if is_list and note.startswith("output_truncated"):
                res.truncated_chunks += 1       # cut off even at the smallest split: its last items are lost
        merged = data if merged is None else _merge(merged, data, schema, hay)
    if merged is None:
        res.source, res.error, res.failed_chunks, res.truncated_chunks = "none", "model_failed", 0, 0
        return res
    if res.partial:
        res.warnings.append(f"partial:{res.failed_chunks}_unanswered_{res.truncated_chunks}_cut_of_{len(answers)}_pieces")
    res.values = _unwrap(merged, schema, "", hay, res, anchor)
    res.missing = list(dict.fromkeys(res.missing))
    res.warnings = list(dict.fromkeys(res.warnings))
    return res


def anchor_for(published: Optional[str], fetched_at: int) -> datetime:
    """The date year-less field dates are placed near: the page's published date, else when it was fetched."""
    p = parse_date(published) if published else None
    if p:
        return p[0]
    return datetime.fromtimestamp(fetched_at or datetime.now(timezone.utc).timestamp(), tz=timezone.utc)


def empty_values(schema: Dict[str, Any]) -> Dict[str, Any]:
    def walk(s):
        t = _type_of(s)
        if t == "object":
            return {k: walk(v) for k, v in s["properties"].items()}
        return [] if t == "array" else None
    return walk(schema)
