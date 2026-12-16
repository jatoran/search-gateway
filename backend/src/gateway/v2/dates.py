"""Publication and modification dates for v2 pages, each with its source and a confidence.

Sources, strongest first (a 2026-10-24 probe of 17 real pages found every article date in one of the first three):
- ``json_ld``: schema.org ``datePublished``/``dateModified`` (JSON-LD or microdata);
- ``meta`` and ``microdata``: ``article:published_time``/``article:modified_time`` and itemprop dates (high), then
  other publisher conventions such as ``parsely-pub-date``, ``dc.date``, ``citation_publication_date``,
  ``og:updated_time`` (medium);
- ``time_element``: ``<time datetime>`` marked as published or updated (medium);
- ``url``: a ``/YYYY/MM/DD/`` or ``YYYY-MM-DD`` path segment (medium; month-only paths are low);
- ``provider``: the date a search index or reader reported (medium);
- ``pdf_metadata``: a PDF's creation and modification dates (medium);
- ``htmldate``: trafilatura's date heuristics over the whole page (low);
- ``text``: a "Published ..." / "Updated 3 hours ago" phrase near the top of the main text, resolved against when
  the page was fetched; a date without a year takes the most recent past occurrence (low);
- ``http_last_modified``: the ``Last-Modified`` header, for documents only. On HTML pages it is usually the time the
  page was generated, so it is never used there.

Rules: dates before 1995 or more than two days after the fetch are discarded; a modified date earlier than the
published date is discarded; a published date confirmed by a second independent source is ``high``; a modified date
within ten minutes of the fetch on a page published days earlier is a generation timestamp and is ``low``.
"""
from __future__ import annotations

import email.utils
import html as html_lib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

RANK = {"high": 3, "medium": 2, "low": 1}
MIN_DATE = datetime(1995, 1, 1, tzinfo=timezone.utc)

META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
ATTR_RE = re.compile(r"""([a-zA-Z_:.\-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
TIME_TAG_RE = re.compile(r"<time\b[^>]*>", re.I)
URL_DAY_RE = re.compile(r"/((?:19|20)\d{2})[/\-_]([01]?\d)[/\-_]([0-3]?\d)(?=[/\-_.]|$)")
URL_DAY_COMPACT_RE = re.compile(r"/((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?=/)")
URL_MONTH_RE = re.compile(r"/((?:19|20)\d{2})/(0?[1-9]|1[0-2])(?=/)")
PDF_DATE_RE = re.compile(r"D:(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?([Zz+\-])?(\d{2})?'?(\d{2})?")

# meta name/property/itemprop (lowercase) -> (field, confidence)
META_KEYS: Dict[str, Tuple[str, str]] = {
    "article:published_time": ("published", "high"), "og:article:published_time": ("published", "high"),
    "datepublished": ("published", "high"), "article:modified_time": ("modified", "high"),
    "og:article:modified_time": ("modified", "high"), "datemodified": ("modified", "high"),
    "parsely-pub-date": ("published", "medium"), "sailthru.date": ("published", "medium"),
    "pubdate": ("published", "medium"), "publishdate": ("published", "medium"), "publish-date": ("published", "medium"),
    "publish_date": ("published", "medium"), "published_time": ("published", "medium"),
    "dc.date": ("published", "medium"), "dc.date.issued": ("published", "medium"), "dcterms.date": ("published", "medium"),
    "dcterms.issued": ("published", "medium"), "dcterms.created": ("published", "medium"),
    "citation_publication_date": ("published", "medium"), "citation_date": ("published", "medium"),
    "citation_online_date": ("published", "medium"), "article.published": ("published", "medium"),
    "original-publish-date": ("published", "medium"), "page-published": ("published", "medium"),
    "date": ("published", "medium"), "og:updated_time": ("modified", "medium"), "dcterms.modified": ("modified", "medium"),
    "article.updated": ("modified", "medium"), "lastmod": ("modified", "medium"), "last-modified": ("modified", "medium"),
    "revised": ("modified", "medium"),
}
PUBLISHED_HINT = re.compile(r"publish|pubdate|entry-date|posted|byline|article-date|dt-published", re.I)
MODIFIED_HINT = re.compile(r"updated|modified|dt-updated", re.I)
TEXT_DATE_RE = re.compile(
    r"\b(published|posted|updated|last updated|last modified|date)\s*(?:on|at)?\s*:?\s*"
    r"((?:\d{1,2}\s+(?:minute|hour|day|week|month)s?\s+ago)|yesterday|today|"
    r"(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day,?\s+)?"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?|"
    r"\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?(?:\s+\d{4})?|"
    r"\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})", re.I)


@dataclass
class Found:
    when: datetime          # timezone-aware
    precision: str          # datetime | day | month
    source: str
    confidence: str
    anchored: bool = False  # resolved against the fetch time (relative or year-less text)

    def out(self) -> Dict[str, Any]:
        if self.precision == "datetime":
            value = self.when.isoformat().replace("+00:00", "Z")
        elif self.precision == "day":
            value = self.when.date().isoformat()
        else:
            value = self.when.strftime("%Y-%m")
        d = {"value": value, "source": self.source, "confidence": self.confidence, "precision": self.precision}
        if self.anchored:
            d["anchored"] = True
        return d


def parse_date(raw: Any) -> Optional[Tuple[datetime, str]]:
    """(aware datetime, precision) from an ISO, RFC 2822 or common written date; None when unparseable."""
    if raw is None:
        return None
    s = html_lib.unescape(str(raw)).strip()
    if not s or len(s) > 64:
        return None
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc), "day"
        except ValueError:
            return None
    iso = re.sub(r"([+\-]\d{2})(\d{2})$", r"\1:\2", s.replace("Z", "+00:00").replace(" ", "T", 1) if re.match(r"\d{4}-\d{2}-\d{2}[ T]", s) else s)
    try:
        d = datetime.fromisoformat(iso)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)), "datetime"
    except ValueError:
        pass
    try:
        d = email.utils.parsedate_to_datetime(s)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)), "datetime"
    except (TypeError, ValueError, IndexError):
        pass
    d = _dateparser(s, None)
    if d is None:
        return None
    has_time = bool(re.search(r"\d{1,2}:\d{2}", s))
    return d, ("datetime" if has_time else "day")


def _dateparser(s: str, base: Optional[datetime]) -> Optional[datetime]:
    try:
        import dateparser
    except Exception:  # pragma: no cover
        return None
    settings: Dict[str, Any] = {"PREFER_DATES_FROM": "past", "RETURN_AS_TIMEZONE_AWARE": True, "TIMEZONE": "UTC",
                                "PREFER_DAY_OF_MONTH": "first"}
    if base is not None:
        settings["RELATIVE_BASE"] = base.replace(tzinfo=None)
    try:
        return dateparser.parse(s, languages=["en"], settings=settings)
    except Exception:
        return None


def _attrs(tag: str) -> Dict[str, str]:
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3) if m.group(3) is not None else m.group(4))
            for m in ATTR_RE.finditer(tag)}


def meta_dates(html: str) -> List[Tuple[str, Found]]:
    out: List[Tuple[str, Found]] = []
    for tag in META_TAG_RE.findall((html or "")[:400_000]):
        a = _attrs(tag)
        key = (a.get("property") or a.get("name") or a.get("itemprop") or "").strip().lower()
        hit = META_KEYS.get(key)
        if not hit or not a.get("content"):
            continue
        parsed = parse_date(a["content"])
        if parsed:
            field, conf = hit
            src = "meta" if key not in ("datepublished", "datemodified") else "microdata"
            out.append((field, Found(parsed[0], parsed[1], src, conf)))
    return out


def time_element_dates(html: str) -> List[Tuple[str, Found]]:
    """``<time datetime>`` elements marked as published or updated; otherwise the first one after the page's H1,
    which is usually the article byline (low)."""
    out: List[Tuple[str, Found]] = []
    text = html or ""
    h1 = text.lower().find("<h1")
    first_after_h1: Optional[Found] = None
    for m in TIME_TAG_RE.finditer(text[:600_000]):
        a = _attrs(m.group(0))
        raw = a.get("datetime")
        parsed = parse_date(raw) if raw else None
        if not parsed:
            continue
        marker = " ".join(v for k, v in a.items() if k in ("class", "itemprop", "id")) + (" pubdate" if "pubdate" in a else "")
        if MODIFIED_HINT.search(marker):
            out.append(("modified", Found(parsed[0], parsed[1], "time_element", "medium")))
        elif PUBLISHED_HINT.search(marker):
            out.append(("published", Found(parsed[0], parsed[1], "time_element", "medium")))
        elif first_after_h1 is None and h1 >= 0 and m.start() > h1:
            first_after_h1 = Found(parsed[0], parsed[1], "time_element", "low")
    if first_after_h1 is not None and not any(f == "published" for f, _ in out):
        out.append(("published", first_after_h1))
    return out


def url_date(url: str) -> Optional[Found]:
    path = urlsplit(url or "").path
    for rx in (URL_DAY_RE, URL_DAY_COMPACT_RE):
        m = rx.search(path)
        if m:
            try:
                return Found(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc), "day",
                             "url", "medium")
            except ValueError:
                pass
    m = URL_MONTH_RE.search(path)
    if m:
        return Found(datetime(int(m.group(1)), int(m.group(2)), 1, tzinfo=timezone.utc), "month", "url", "low")
    return None


def text_date(text: str, anchor: datetime) -> Optional[Found]:
    """A labelled date phrase near the top of the main text, resolved against ``anchor`` (the fetch time)."""
    m = TEXT_DATE_RE.search((text or "")[:3000])
    if not m:
        return None
    phrase = m.group(2)
    d = _dateparser(phrase, anchor)
    if d is None:
        return None
    relative = bool(re.search(r"ago|yesterday|today", phrase, re.I))
    yearless = not relative and not re.search(r"\d{4}|\d{1,2}/\d{1,2}/\d{2}", phrase)
    precision = "datetime" if re.search(r"minute|hour", phrase, re.I) else "day"
    return Found(d, precision, "text", "low", anchored=relative or yearless)


def pdf_date(raw: Optional[str]) -> Optional[Tuple[datetime, str]]:
    """PDF dates look like ``D:20240115103000-05'00'``."""
    m = PDF_DATE_RE.match(raw or "")
    if not m:
        return None
    y, mo, d, hh, mi, ss, sign, oh, om = m.groups()
    try:
        tz = timezone.utc
        if sign in ("+", "-") and oh:
            off = timedelta(hours=int(oh), minutes=int(om or 0))
            tz = timezone(off if sign == "+" else -off)
        when = datetime(int(y), int(mo or 1), int(d or 1), int(hh or 0), int(mi or 0), int(ss or 0), tzinfo=tz)
    except ValueError:
        return None
    return when, ("datetime" if hh else "day")


def _plausible(f: Found, fetched: datetime) -> bool:
    return MIN_DATE <= f.when <= fetched + timedelta(days=2)


def _best(cands: List[Found]) -> Optional[Found]:
    if not cands:
        return None
    # Highest confidence, then the most precise, then the earliest-listed source (order encodes source strength).
    order = {"datetime": 2, "day": 1, "month": 0}
    return sorted(enumerate(cands), key=lambda ic: (-RANK[ic[1].confidence], -order[ic[1].precision], ic[0]))[0][1]


def resolve(cands: Dict[str, List[Found]], fetched: datetime) -> Dict[str, Any]:
    """Pick one published and one modified date from the candidates and apply the consistency rules."""
    pub_c = [c for c in cands.get("published", []) if _plausible(c, fetched)]
    mod_c = [c for c in cands.get("modified", []) if _plausible(c, fetched)]
    published, modified = _best(pub_c), _best(mod_c)
    if published is not None and published.confidence != "high":
        # htmldate derives its answer from the same markup and URL, so it never counts as a second source.
        same_day = [c for c in pub_c if c is not published and c.source != published.source
                    and "htmldate" not in (c.source, published.source) and c.when.date() == published.when.date()]
        if same_day:
            published.confidence = "high" if published.confidence == "medium" or len(same_day) > 1 else "medium"
    if modified is not None and published is not None and modified.when < published.when - timedelta(minutes=1):
        modified = None
    if (modified is not None and published is not None and abs((fetched - modified.when).total_seconds()) < 600
            and (fetched - published.when) > timedelta(days=1)):
        modified.confidence = "low"  # stamped at generation time, not an edit
    out: Dict[str, Any] = {}
    if published is not None:
        out["published"] = published.out()
    if modified is not None:
        out["modified"] = modified.out()
    return out


def html_dates(html: str, url: str, *, fetched_at: int, structured: Optional[Dict[str, Any]] = None,
               htmldate: Optional[str] = None, main_text: str = "", provider_published: Optional[str] = None) -> Dict[str, Any]:
    """Dates for an HTML page. ``structured`` is ``content.structured_data`` output (its ``article`` block and the
    ``_dates`` collected from every JSON-LD item); ``htmldate`` is trafilatura's date."""
    fetched = datetime.fromtimestamp(fetched_at or datetime.now(timezone.utc).timestamp(), tz=timezone.utc)
    cands: Dict[str, List[Found]] = {"published": [], "modified": []}
    ld = (structured or {}).get("_dates") or {}
    art = (structured or {}).get("article") or {}
    for field, raw in (("published", ld.get("published") or art.get("published")),
                       ("modified", ld.get("modified") or art.get("modified"))):
        p = parse_date(raw)
        if p:
            cands[field].append(Found(p[0], p[1], "json_ld", "high"))
    for field, f in meta_dates(html) + time_element_dates(html):
        cands[field].append(f)
    u = url_date(url)
    if u is not None:
        cands["published"].append(u)
    if provider_published:
        p = parse_date(provider_published)
        if p:
            cands["published"].append(Found(p[0], p[1], "provider", "medium"))
    if htmldate:
        p = parse_date(htmldate)
        if p:
            cands["published"].append(Found(p[0], p[1], "htmldate", "low"))
    if not cands["published"]:
        t = text_date(main_text, fetched)
        if t is not None:
            cands["published"].append(t)
    return resolve(cands, fetched)


def document_dates(*, fetched_at: int, created: Optional[str] = None, modified: Optional[str] = None,
                   last_modified: Optional[str] = None, url: str = "") -> Dict[str, Any]:
    """Dates for PDFs and office documents: embedded metadata, then the URL, then ``Last-Modified``."""
    fetched = datetime.fromtimestamp(fetched_at or datetime.now(timezone.utc).timestamp(), tz=timezone.utc)
    cands: Dict[str, List[Found]] = {"published": [], "modified": []}
    for field, raw in (("published", created), ("modified", modified)):
        p = pdf_date(raw) if raw and str(raw).startswith("D:") else parse_date(raw)
        if p:
            cands[field].append(Found(p[0], p[1], "pdf_metadata" if str(raw).startswith("D:") else "document_metadata",
                                      "medium"))
    u = url_date(url)
    if u is not None:
        cands["published"].append(u)
    lm = parse_date(last_modified) if last_modified else None
    if lm and lm[0] > MIN_DATE:
        cands["modified"].append(Found(lm[0], "datetime", "http_last_modified", "low"))
    return resolve(cands, fetched)


def provider_dates(published: Optional[str], *, fetched_at: int) -> Dict[str, Any]:
    fetched = datetime.fromtimestamp(fetched_at or datetime.now(timezone.utc).timestamp(), tz=timezone.utc)
    p = parse_date(published)
    return resolve({"published": [Found(p[0], p[1], "provider", "medium")] if p else []}, fetched)


def as_datetime(value: Optional[str]) -> Optional[datetime]:
    """Parse a value produced by ``Found.out`` (or any ISO date) for comparisons such as freshness filters."""
    if not value:
        return None
    if re.fullmatch(r"\d{4}-\d{2}", value):
        return datetime(int(value[:4]), int(value[5:7]), 1, tzinfo=timezone.utc)
    p = parse_date(value)
    return p[0] if p else None
