"""Content stage for v2: turn fetched HTML or PDF bytes into clean output.

Modes (compared in E6):
- ``article``  trafilatura main content with a metadata and structured-data header
- ``full``     the whole page as Markdown with script/style/nav/header/footer removed (the v1 output)
- ``auto``     ``article`` when trafilatura kept at least 20% of the full page's words, else ``full``; the
               caller may also veto ``article`` with the decision-model completeness check. Kept 98% of
               v1's fact recall at a third of its noise.
- ``compact``  Dripper-style block labelling by a cheap model: original text of the kept blocks only (E9)

PDFs use PyMuPDF text; pages without a text layer go to a vision model when allowed (E10).
"""
from __future__ import annotations

import html as html_lib
import io
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from gateway.util.common import detect_language
from gateway.util.extraction import html_to_markdown
from gateway.v2.dates import html_dates
from gateway.v2.detect import title_of, visible_text
from gateway.v2.llm import get_llm
from gateway.v2.settings import get_settings

logger = logging.getLogger("gateway.v2.content")

try:
    import trafilatura
    from trafilatura.xml import xmltotxt
    TRAFILATURA = True
except Exception:  # pragma: no cover
    TRAFILATURA = False

try:
    import extruct
    EXTRUCT = True
except Exception:  # pragma: no cover
    EXTRUCT = False

WORD_RE = re.compile(r"\w+")
SKU_RE = re.compile(r"\bSKU:?\s*([A-Z0-9][A-Za-z0-9\-\._/]{2,40})")
STOCK_RE = re.compile(r"\b(In stock|Out of stock|Backorder(?:ed)?|Pre-?order|Discontinued|Sold out)\b", re.I)


DATA_URI_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(\s*data:[^)]*\)", re.I)
DATA_URI_LINK_RE = re.compile(r"\[([^\]]*)\]\(\s*data:[^)]*\)", re.I)


def words(s: str) -> int:
    return len(WORD_RE.findall(s or ""))


# The root elements consent-management platforms render their dialogs into. A browser rendering runs the page's
# scripts, which put the dialog into the page: the Orlando Business Journal's article began with Fides' 150-word
# "Your Privacy Choices" notice (2026-10-30). Matched by id, or by a class token, never by a word like "cookie" that a
# page's own content uses.
CONSENT_IDS = {"onetrust-consent-sdk", "onetrust-banner-sdk", "fides-overlay", "fides-modal", "fides-banner-container",
               "CybotCookiebotDialog", "usercentrics-root", "didomi-host", "qc-cmp2-container", "truste-consent-track",
               "cmpbox", "cmpbox2", "fc-consent-root", "cookie-law-info-bar", "iubenda-cs-banner", "BorlabsCookieBox",
               "moove_gdpr_cookie_info_bar", "ccc", "axeptio_overlay", "tarteaucitronRoot", "klaro", "termly-code-snippet-support"}
CONSENT_CLASSES = {"osano-cm-window", "osano-cm-dialog", "fides-overlay", "cky-consent-container", "cky-modal",
                   "cmplz-cookiebanner", "qc-cmp2-container", "sp_veil", "evidon-banner", "truste_box_overlay"}
CONSENT_ID_PREFIXES = ("sp_message_container",)
CONSENT_MARK_RE = re.compile(r"""\b(?:id|class)\s*=\s*["'][^"']*(?:%s)""" % "|".join(
    re.escape(m) for m in sorted(CONSENT_IDS | CONSENT_CLASSES | set(CONSENT_ID_PREFIXES))))


def strip_consent(html: str) -> str:
    """The page without its consent dialogs (``CONSENT_IDS``, ``CONSENT_CLASSES``); unchanged, and not re-serialized,
    when it has none."""
    if not html or not CONSENT_MARK_RE.search(html):
        return html
    try:
        from lxml import html as lhtml
        doc = lhtml.document_fromstring(html)
    except Exception as e:  # unparseable: leave it as served
        logger.debug("consent strip: parse failed: %r", e)
        return html
    doomed = []
    for el in doc.iter():
        if not isinstance(el.tag, str):
            continue
        el_id = el.get("id") or ""
        classes = set((el.get("class") or "").split())
        if el_id in CONSENT_IDS or el_id.startswith(CONSENT_ID_PREFIXES) or classes & CONSENT_CLASSES:
            doomed.append(el)
    if not doomed:
        return html
    for el in doomed:
        if el.getparent() is not None:      # the document's root element has no parent and is never a dialog
            el.drop_tree()
    return lhtml.tostring(doc, encoding="unicode", method="html", doctype="<!DOCTYPE html>")


# ---------------------------------------------------------------- the article's own text, completed

# A browser reads markup after a page's "</body></html>" as more of its body; lxml, and so trafilatura, puts it outside
# the body and the article never sees it. Rocky Mountain Voice's theme closes the document after its menu and prints
# the story after it, so its article was 60 words of menu (2026-10-30).
BODY_CLOSE_RE = re.compile(r"</(?:body|html)\s*>", re.I)
CONTENT_TAG_RE = re.compile(r"<(?:p|div|article|main|section|h[1-6])\b", re.I)


def body_closed_early(html: str) -> str:
    """The page with any "</body>" or "</html>" that markup follows removed, so a parser reads that markup as body,
    as a browser does; the page itself when its document closes at its end."""
    m = BODY_CLOSE_RE.search(html or "")
    if not m or not CONTENT_TAG_RE.search(html, m.end()):
        return html
    return BODY_CLOSE_RE.sub("", html)


# What a block of the page is, for completing the article from it (``complete_article``).
BLOCK_TAGS = {"p", "div", "li", "ul", "ol", "dl", "dd", "dt", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6",
              "table", "tr", "td", "th", "tbody", "thead", "section", "article", "main", "figure", "figcaption",
              "details", "summary", "center", "address", "hr"}
# Never the article's text: chrome, and the elements that hold no prose.
SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "form", "button", "select", "textarea", "nav",
             "aside", "footer", "header", "object", "embed", "video", "audio", "canvas", "map", "dialog", "head", "title"}
CHROME_TOKENS = {"related", "recirc", "recirculation", "recommended", "recommendations", "newsletter", "newsletters",
                 "subscribe", "subscription", "signup", "promo", "promotion", "advert", "advertisement", "ad", "ads",
                 "adslot", "sponsor", "sponsored", "share", "sharing", "sharebar", "social", "comment", "comments",
                 "cookie", "consent", "modal", "popup", "sidebar", "breadcrumb", "breadcrumbs", "pagination", "pager",
                 "tags", "menu", "navbar", "footer", "masthead", "toolbar", "trending", "outbrain", "taboola",
                 "mostread", "most-read", "more-stories", "author-bio", "byline", "author", "authors", "bio",
                 "contributor", "teaser", "rail", "widget", "carousel", "readnext", "read-next"}
CLASS_SPLIT_RE = re.compile(r"[\s_]+|--")
SENTENCE_END_RE = re.compile(r"[.!?…:][\"'”’)\]]*$")
BOILERPLATE_RE = re.compile(r"\b(?:sign up|subscribe|newsletter|all rights reserved|cookies?|privacy policy|terms of "
                            r"(?:use|service)|click here|follow us|download (?:the|our)(?: [\w-]+){0,4} app\b|copyright|©|"
                            r"preferred source|"
                            r"republish(?:ed)?|originally published|can be reached at|is an? (?:staff )?(?:reporter|"
                            r"journalist|writer|correspondent|editor)\b|audio version of this|print edition|request a "
                            r"correction|click the banner)", re.I)
PROSE_WORDS = 15          # a recovered block is a sentence of at least this many words
NORM_RE = re.compile(r"[^a-z0-9]+")


def _norm(s: str) -> str:
    return NORM_RE.sub(" ", unicodedata.normalize("NFKC", s or "").lower()).strip()


@dataclass
class _Run:
    text: str
    owner: Any              # the innermost block element holding it
    link_chars: int
    index: int = 0

    @property
    def words(self) -> int:
        return len(self.text.split())

    def prose(self) -> bool:
        """A sentence of the page's body: long enough, ending as a sentence ends, not boilerplate. Link text counts
        as prose: BLOX pages put a story's paragraphs, or most of them, in links (Parry Sound's "She won the seat
        with 2,059 votes ...")."""
        return (self.words >= PROSE_WORDS and bool(SENTENCE_END_RE.search(self.text))
                and not BOILERPLATE_RE.search(self.text))

    def headline_link(self) -> bool:
        """A line that is mostly a link and not a sentence: a teaser's headline, a list of stories. A link of a few
        words is a control ("Download PDF" between Parry Sound's lead and its body), not a headline."""
        return (self.words >= 5 and self.link_chars / max(1, len(self.text)) >= 0.5
                and not SENTENCE_END_RE.search(self.text))


def _chrome(el: Any) -> bool:
    """Whether an element is the site around the article, by its id, class or role. The page's own containers never
    are: EdTech's <body> is "one-sidebar sidebar-second" for the layout it holds."""
    if isinstance(el.tag, str) and el.tag.lower() in ("html", "body", "main", "article"):
        return False
    tokens = set()
    for attr in ("id", "class", "role"):
        for t in CLASS_SPLIT_RE.split((el.get(attr) or "").lower()):
            if t:
                tokens.add(t)
                tokens.update(t.split("-"))
    return bool(tokens & CHROME_TOKENS) or el.get("aria-hidden") == "true"


def _page_runs(root: Any) -> List[_Run]:
    """The page's text in reading order, as runs: the text of one block element up to its next block child, split
    where loose text breaks at a double line break (DotMed's story is text and <b> runs in one div)."""
    runs: List[_Run] = []
    buf: List[str] = []
    link = [0]
    owner: List[Any] = [None]

    def flush() -> None:
        text = " ".join("".join(buf).split())
        if text:
            runs.append(_Run(text, owner[0], link[0], len(runs)))
        buf.clear()
        link[0] = 0

    def add(s: Optional[str], in_link: bool) -> None:
        if s:
            buf.append(s)
            if in_link:
                link[0] += len(" ".join(s.split()))

    def walk(el: Any, in_link: bool, depth: int) -> None:
        tag = el.tag.lower() if isinstance(el.tag, str) else ""
        if not tag or tag in SKIP_TAGS or _chrome(el) or depth > 400:
            return
        block = tag in BLOCK_TAGS
        if block:
            flush()
            prev, owner[0] = owner[0], el
        here = in_link or tag == "a"
        add(el.text, here)
        brs = 0
        for child in el:
            ctag = child.tag.lower() if isinstance(child.tag, str) else ""
            if ctag == "br":
                brs += 1
                if brs >= 2:
                    flush()
                else:
                    buf.append(" ")
            else:
                brs = 0
                walk(child, here, depth + 1)
            add(child.tail, here)
        if block:
            flush()
            owner[0] = prev

    walk(root, False, 0)
    flush()
    return runs


def _lca(a: Any, b: Any) -> Any:
    seen = set()
    x = a
    while x is not None:
        seen.add(x)
        x = x.getparent()
    y = b
    while y is not None and y not in seen:
        y = y.getparent()
    return y


def _within(el: Any, scope: Any) -> bool:
    while el is not None:
        if el is scope:
            return True
        el = el.getparent()
    return False


def complete_article(html: str, article_text: str) -> List[Tuple[Optional[str], str]]:
    """The body paragraphs the main-content extraction dropped: prose blocks of the page between the article's own
    paragraphs, and those that open or close it in the same container, each with the article paragraph it follows on
    the page (normalized; None: before the first). A replay of 140 stored articles found the ways trafilatura drops them: a
    lead outside the body field (EdTech), paragraphs whose text is a link (BLOX, Parry Sound), loose text in a div
    (DotMed), paragraphs in a <figure> (Illinois Policy)."""
    paras = [p for p in (article_text or "").split("\n") if len(p.split()) >= 6]
    if len(paras) < 2:
        return []
    art = " " + _norm(article_text) + " "
    try:
        from lxml import html as lhtml
        root = lhtml.document_fromstring(html)
        body = root.find("body")
        runs = _page_runs(body if body is not None else root)
    except Exception as e:   # unparseable or too deep: the article stays as extracted
        logger.debug("article completion skipped: %r", e)
        return []
    # A block is the article's when its opening words are in the article: trafilatura joins and splits loose text
    # differently, so a block's whole text may not be one passage of it.
    kept = [r for r in runs if r.words >= 6 and (" " + " ".join(_norm(r.text).split()[:10]) + " ") in art]
    # The article is its main run of kept prose: the short lines trafilatura also keeps (a byline, DotMed's "You Must
    # Be Logged In To Post A Comment") and a kept block far from the rest are not its body.
    core = [r for r in kept if r.prose()]
    if len(core) < 2:
        return []
    prose_idx = [r.index for r in runs if r.prose()]
    clusters: List[List[_Run]] = [[core[0]]]
    for r in core[1:]:
        between = sum(1 for i in prose_idx if clusters[-1][-1].index < i < r.index)
        if between > 6:
            clusters.append([r])
        else:
            clusters[-1].append(r)
    main = max(clusters, key=lambda c: sum(r.words for r in c))
    if len(main) < 2:
        return []
    # Its container: the smallest element holding all of that prose. A container that is the whole page says
    # nothing about where the article is, so only the prose between its paragraphs is taken then.
    scope = main[0].owner
    for r in main[1:]:
        scope = _lca(scope, r.owner)
    if scope is None or not isinstance(scope.tag, str) or scope.tag.lower() in ("html", "body"):
        scope = None
    else:
        # The article element holding it, when there is one a few levels up: EdTech's intro sits beside the body
        # field in its <article>, so the body's own wrapper left it out.
        up, el = 0, scope
        while el is not None and up <= 4:
            if isinstance(el.tag, str) and (el.tag.lower() == "article" or el.get("itemprop") == "articleBody"):
                scope = el
                break
            el, up = el.getparent(), up + 1
    kept_idx = {r.index for r in kept}
    start, end = main[0].index, main[-1].index
    article_words = len((article_text or "").split())

    def body_like(r: _Run) -> bool:
        return r.prose() and r.index not in kept_idx and not _in_tag(r.owner, "figcaption")

    # Prose between the article's own paragraphs is the article's.
    added = [r for r in runs[start + 1:end] if body_like(r) and (scope is None or _within(r.owner, scope))]
    if scope is not None:
        # Before its first paragraph and after its last, the container's prose up to the first line that is mostly
        # a link (a teaser's headline, a list of stories): EdTech's intro before its first subheading and a promo
        # line, Illinois Policy's closing paragraphs after an embed. Headings and short lines are passed over, three
        # at most in a row. On 300 cached pages, taking every prose block in the container also took the teasers
        # and author notes below the story.
        for rng in (range(start - 1, -1, -1), range(end + 1, len(runs))):
            passed = 0
            for i in rng:
                r = runs[i]
                if not _within(r.owner, scope):
                    break
                if body_like(r):
                    added.append(r)
                    passed = 0
                    continue
                if r.headline_link():
                    break
                passed += 1
                if passed > 3:
                    break
    # More recovered than three times the article is not a few dropped paragraphs but another reading of the page.
    if not added or sum(r.words for r in added) > 3 * article_words:
        return []
    # Each recovered block goes after the kept paragraph, or the block recovered before it, that precedes it on the page.
    out: List[Tuple[Optional[str], str]] = []
    for r in sorted(added, key=lambda x: x.index):
        before = [k for k in kept if k.index < r.index]
        out.append((_norm(before[-1].text) if before else None, r.text))
    return out


def _in_tag(el: Any, tag: str) -> bool:
    while el is not None:
        if isinstance(el.tag, str) and el.tag.lower() == tag:
            return True
        el = el.getparent()
    return False


def _heading(el: Any) -> bool:
    return isinstance(el.tag, str) and el.tag.lower() in ("h1", "h2", "h3", "h4", "h5", "h6")


def _plain(body: Optional[str]) -> str:
    """An articleBody as plain paragraphs: some sites put markup or entities in it."""
    if not body:
        return ""
    text = html_lib.unescape(re.sub(r"<(?:br|/p|/div|/li|/h\d)[^>]*>", "\n", body, flags=re.I))
    text = re.sub(r"<[^>]+>", " ", text)
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def insert_paragraphs(text: str, additions: List[Tuple[Optional[str], str]], sep: str) -> str:
    """``text``'s paragraphs (split on ``sep``) with each addition after the paragraph holding the page block it
    follows (``complete_article``), in page order; one whose anchor is not found goes at the end."""
    parts = text.split(sep)
    norms = [_norm(p) for p in parts]
    after: Dict[int, List[str]] = {}
    for anchor, t in additions:
        pos = len(parts) - 1
        if anchor is None:
            pos = -1
        else:
            probe = anchor[:120]
            for j, n in enumerate(norms):
                if n and (probe in n or n[:120] in anchor):
                    pos = j
                    break
        after.setdefault(pos, []).append(t)
    out = list(after.get(-1, []))
    for j, p in enumerate(parts):
        out.append(p)
        out.extend(after.get(j, []))
    return sep.join(out)


def strip_data_uris(md: str) -> str:
    """Inline base64 images (one news page carried a 1.2 MB PNG) are noise to every consumer and inflate word counts."""
    if "data:" not in (md or ""):
        return md or ""
    md = DATA_URI_IMAGE_RE.sub(lambda m: f"[image: {m.group(1)}]" if m.group(1).strip() else "", md)
    return DATA_URI_LINK_RE.sub(r"\1", md)


# ---------------------------------------------------------------- the article in a provider's Markdown
#
# Keenable's copy of a page is Markdown, mostly of the article alone, but some copies are the whole page: 28/22
# News' video page came as one paragraph of story and the summaries of 50 other videos (2026-10-30).
# Measured against v2's own reading of the same 97 pages (68 indexed copies, 29 live), choosing the article as below
# kept every story paragraph the copy held; what it left out was publisher notes, boilerplate and related links.

MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
MD_LIST_RE = re.compile(r"^\s*(?:[-*+•]|\d{1,3}[.)])\s+")
MD_EMPH_RE = re.compile(r"[*_`~]+")
MD_RULE_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
ELLIPSIS_RE = re.compile(r"(?:…|\.\.\.)[\"'”’)\]]*$")
TITLE_STOP = {"the", "and", "for", "with", "from", "that", "this", "into", "over", "after", "about", "says", "said",
              "will", "have", "has", "are", "was", "were", "its", "their", "your", "what", "when", "where", "how",
              "why", "who"}


@dataclass
class _MdBlock:
    md: str
    kind: str          # heading, item, para
    text: str          # without links' targets, images or emphasis marks
    link_chars: int
    image: bool        # only an image (or a linked image), or a rule

    @property
    def words(self) -> int:
        return len(self.text.split())

    def ends(self) -> bool:
        """Ends as a sentence ends; a headline cut short with an ellipsis does not (28/22 News' "Flu cases on the
        rise, pharmacist shares ways to…")."""
        return bool(SENTENCE_END_RE.search(self.text)) and not ELLIPSIS_RE.search(self.text)

    def prose(self) -> bool:
        """As ``_Run.prose``; an excerpt that ends in an ellipsis is still the story's text (the Becker's quote on
        RamaOnHealthcare)."""
        return (self.kind != "heading" and self.words >= PROSE_WORDS and bool(SENTENCE_END_RE.search(self.text))
                and not BOILERPLATE_RE.search(self.text))

    def linky(self) -> bool:
        return self.link_chars / max(1, len(self.text)) >= 0.5

    def headline_link(self) -> bool:
        return self.words >= 5 and self.linky() and not self.ends()

    def chrome(self) -> bool:
        """A menu entry, a link to another page, a teaser or boilerplate: what lies between the article and the rest
        of the page. A sentence whose words are a link is the story's (WNYT's "patients can find the doctors' names
        on the hospital's website.")."""
        if BOILERPLATE_RE.search(self.text) and not self.prose():
            return True
        if self.link_chars and self.words >= 5 and not self.ends() and self.kind != "heading":
            return True     # WPXI's video teasers inside the story: "[Video 6](...)Local police department warns ..."
        return self.linky() and self.words > 0 and not (self.words >= 6 and self.ends() and self.kind != "heading")

    def sentence(self) -> bool:
        return self.words >= 6 and self.ends() and not self.chrome() and self.kind != "heading"


def _md_block(md: str, kind: str) -> _MdBlock:
    body = MD_HEADING_RE.sub("", md) if kind == "heading" else (MD_LIST_RE.sub("", md, count=1) if kind == "item" else md)
    no_img = MD_IMAGE_RE.sub("", body)
    # Emphasis marks become spaces: WPXI's "_**Download the**__**FREE WPXI News app**_" is three runs of words.
    link_chars = sum(len(" ".join(MD_EMPH_RE.sub(" ", m.group(1)).split())) for m in MD_LINK_RE.finditer(no_img))
    text = " ".join(MD_EMPH_RE.sub(" ", MD_LINK_RE.sub(r"\1", no_img)).split())
    image = (bool(MD_IMAGE_RE.search(body)) or bool(MD_RULE_RE.match(body))) and not re.search(r"\w", text)
    return _MdBlock(md, kind, text, link_chars, image)


def _md_blocks(md: str) -> List[_MdBlock]:
    """Paragraphs (split on blank lines), headings and list items, in page order."""
    out: List[_MdBlock] = []

    def flush(lines: List[str]) -> None:
        if lines:
            out.append(_md_block(" ".join(lines), "item" if MD_LIST_RE.match(lines[0]) else "para"))

    for chunk in re.split(r"\n\s*\n", md or ""):
        rest: List[str] = []
        for line in (ln for ln in chunk.split("\n") if ln.strip()):
            if MD_HEADING_RE.match(line):
                flush(rest)
                rest = []
                out.append(_md_block(line, "heading"))
            elif MD_LIST_RE.match(line):
                flush(rest)
                rest = [line.strip()]
            else:
                rest.append(line.strip())
        flush(rest)
    return out


def _title_share(title: Optional[str], text: str) -> float:
    """The share of the title's content words that ``text`` holds."""
    tw = [w for w in _norm(title or "").split() if len(w) > 3 and w not in TITLE_STOP]
    if not tw:
        return 0.0
    have = set(_norm(text).split())
    return sum(1 for w in tw if w in have) / len(tw)


def _is_title(b: _MdBlock, title: Optional[str]) -> bool:
    if b.kind != "heading" or not title or b.words < 3:
        return False
    t, h = _norm(title), _norm(b.text)
    return bool(h) and (h in t or t in h)


def _md_strong_breaks(bs: List[_MdBlock]) -> set:
    """A heading that is a link (a teaser's headline) and two link list items or more in a row (a menu, a list of
    stories): the page's other stories begin there."""
    out = set()
    for i, b in enumerate(bs):
        link_item = b.kind == "item" and b.linky()
        if (b.kind == "heading" and b.headline_link()) or (link_item and (
                (i + 1 < len(bs) and bs[i + 1].kind == "item" and bs[i + 1].linky())
                or (i > 0 and bs[i - 1].kind == "item" and bs[i - 1].linky()))):
            out.add(i)
    return out


def _md_next_stories(bs: List[_MdBlock]) -> set:
    """Where another whole story starts: a headline (a heading of eight to 24 words that is not a sentence or a
    link) followed by its lead image. Gulf Business' copy held five articles one after another, as its page loads
    them on scrolling; the story's own subheadings are short ("UAE investigation continues"), and a paragraph set
    as a heading ends as a sentence (The Current's candidate bios)."""
    out = set()
    for i, b in enumerate(bs):
        if b.kind != "heading" or not 8 <= b.words <= 24 or b.linky() or b.ends():
            continue
        nxt = next((x for x in bs[i + 1:i + 4] if x.image or x.words), None)
        if nxt is not None and nxt.image:
            out.add(i)
    return out


def _md_regions(bs: List[_MdBlock], title: Optional[str], strong: set) -> List[List[int]]:
    """Runs of blocks with no teaser or menu inside: split at a strong break, at more than three chrome blocks in a
    row, and before the title heading, where the story starts. Only runs that hold prose."""
    out: List[List[int]] = [[]]
    gap = 0
    for i, b in enumerate(bs):
        if i in strong:
            out.append([])
            gap = 0
            continue
        if _is_title(b, title):
            out.append([])
            gap = 0
        if b.chrome():
            gap += 1
            if gap > 3:
                out.append([])
                gap = 0
                continue
        elif b.prose() or b.words >= 6:
            gap = 0
        out[-1].append(i)
    return [r for r in out if any(bs[i].prose() for i in r)]


def markdown_article(md: str, title: Optional[str]) -> Optional[str]:
    """The article in a provider's Markdown copy of a page, as Markdown without links or images; None when the page
    holds none (nothing in its prose is about its title).

    The story is the region that starts at the title heading, or else the one with the most prose weighted by how
    much of the title its first paragraphs hold; regions of the story split by a related-links box or by embeds are
    joined back. It runs from its first prose block, with the sentences and lists just before it, to its last, with
    what follows up to the next link, never images, links or boilerplate."""
    bs = _md_blocks(md)
    # A next story's headline ends the story before it, but the title heading itself, also a headline over an
    # image, starts the story.
    stories = {i for i in _md_next_stories(bs) if not _is_title(bs[i], title)}
    strong = _md_strong_breaks(bs) | stories
    regs = _md_regions(bs, title, strong)
    if not regs:
        return None

    def prose_of(r: List[int]) -> List[int]:
        return [i for i in r if bs[i].prose()]

    def score(r: List[int]) -> float:
        prose = [bs[i] for i in prose_of(r)]
        return sum(b.words for b in prose) * (0.5 + _title_share(title, " ".join(b.text for b in prose[:3])))

    # The region that starts at the title heading is the story's (RamaOnHealthcare's search help is longer prose).
    titled = [n for n, r in enumerate(regs) if _is_title(bs[r[0]], title)]
    at = max(titled or range(len(regs)), key=lambda n: score(regs[n]))
    best = list(regs[at])
    if title and not titled:
        lead = " ".join(bs[i].text for i in prose_of(best))
        if _title_share(title, lead) == 0 and len(lead.split()) < 150:
            # A video page around its player (WVUA 23's), whose largest prose is a privacy notice.
            return None

    def joins(a: List[int], b: List[int]) -> bool:
        """Two runs of the story's prose split by a box of related links (Portage la Prairie's two items between its
        lead and the rest) or by embeds (WPXI's three video teasers and two ads). A teaser's summary is one
        paragraph between links, and a list of story links joins only across a short box."""
        if len(prose_of(b)) < 2:
            return False
        lo, hi = prose_of(a)[-1], prose_of(b)[0]
        if hi < lo:
            lo, hi = prose_of(b)[-1], prose_of(a)[0]
        between = range(lo + 1, hi)
        if any(_is_title(bs[i], title) or i in stories for i in between):
            return False    # what precedes the title heading is the site; what follows another headline, its story
        chrome = sum(1 for i in between if not bs[i].image and (i in strong or bs[i].chrome()))
        return chrome <= (4 if any(i in strong for i in between) else 8)

    lo_n = hi_n = at
    while lo_n > 0 and joins(best, regs[lo_n - 1]):
        lo_n -= 1
        best = regs[lo_n] + best
    while hi_n + 1 < len(regs) and joins(best, regs[hi_n + 1]):
        hi_n += 1
        best = best + regs[hi_n]
    prose_at = [n for n, i in enumerate(best) if bs[i].prose()]
    first, last = prose_at[0], prose_at[-1]

    def leads(b: _MdBlock) -> bool:
        # A short lead, a summary list, a standfirst written as a heading (Juno News' 29-word dek); not a short
        # heading, a byline or a date.
        return (b.sentence() or (b.kind == "item" and not b.chrome())
                or (b.kind == "heading" and b.words >= 12 and not b.chrome() and not _is_title(b, title)))

    while first > 0 and leads(bs[best[first - 1]]):
        first -= 1
    # What follows the last prose block up to the next link or boilerplate, less the lines it ends on that are not
    # sentences ("TOP STORIES FROM CHANNEL 11 NEWS").
    while last + 1 < len(best) and not bs[best[last + 1]].chrome():
        last += 1
    while last > first and not bs[best[last]].prose() and not (bs[best[last]].ends() and bs[best[last]].kind != "heading"):
        last -= 1
    keep: List[str] = []
    for i in best[first:last + 1]:
        b = bs[i]
        # Inside the story a long sentence is the story's even where a boilerplate phrase is in it (Lehigh Daily's
        # 52 words on how schools must tell parents to "sign up for emergency alerts").
        long_sentence = b.words >= 40 and b.ends() and not b.linky()
        if b.image or (b.chrome() and not long_sentence) or _is_title(b, title):
            continue
        cleaned = MD_LINK_RE.sub(r"\1", MD_IMAGE_RE.sub("", b.md)).strip()
        if cleaned:
            keep.append(cleaned)
    return "\n\n".join(keep) or None


def provider_article(md: str, title: Optional[str], published: Optional[str], author: Optional[str]) -> Optional[str]:
    """Article mode's output for a provider's Markdown copy: the same header as an HTML page's, then the article."""
    body = markdown_article(md, title)
    if not body:
        return None
    header = _header(title, published, author, {})
    return (header + "\n\n" + body).strip() if header else body


@dataclass
class HtmlAnalysis:
    title: Optional[str]
    published_at: Optional[str]
    author: Optional[str]
    site_name: Optional[str]
    description: Optional[str]
    language: Optional[str]
    page_type: Optional[str]
    structured: Dict[str, Any]
    article_md: str
    article_text: str
    full_md: str
    full_text: str
    article_words: int
    full_words: int
    kept_ratio: float
    header: str = ""
    dates: Dict[str, Any] = field(default_factory=dict)   # v2/dates.py: published and modified with source and confidence


def _first(v: Any) -> Any:
    return v[0] if isinstance(v, list) and v else v


def structured_data(html: str, url: str) -> Dict[str, Any]:
    """schema.org Product, Article and Event fields plus OpenGraph basics, normalized for consumers."""
    if not EXTRUCT or not html:
        return {}
    try:
        data = extruct.extract(html, base_url=url, syntaxes=["json-ld", "microdata", "opengraph"], uniform=True,
                               errors="ignore")
    except Exception as e:
        logger.debug("extruct failed: %r", e)
        return {}
    out: Dict[str, Any] = {}
    ld_dates: Dict[str, Any] = {}
    for item in (data.get("json-ld") or []) + (data.get("microdata") or []):
        if not isinstance(item, dict):
            continue
        t = _first(item.get("@type"))
        # The page's own dates from any schema.org type (WebPage, NewsArticle, Report, VideoObject ...); the first
        # declaration wins. Internal: returned under "_dates" for v2/dates.py, not shown to callers.
        for key, field_name in (("datePublished", "published"), ("uploadDate", "published"), ("dateCreated", "published"),
                                ("dateModified", "modified")):
            v = _first(item.get(key))
            if isinstance(v, str) and v.strip() and field_name not in ld_dates and t not in ("Event", "Offer"):
                ld_dates[field_name] = v.strip()
        if t == "Product" and "product" not in out:
            offers = _first(item.get("offers")) or {}
            offers = offers if isinstance(offers, dict) else {}
            brand = item.get("brand")
            brand = brand.get("name") if isinstance(brand, dict) else brand
            availability = offers.get("availability")
            if isinstance(availability, str):
                availability = availability.rsplit("/", 1)[-1]
            out["product"] = {k: v for k, v in {
                "name": item.get("name"), "sku": item.get("sku") or item.get("mpn"), "brand": brand,
                "price": offers.get("price") or offers.get("lowPrice"), "currency": offers.get("priceCurrency"),
                "availability": availability, "image": _first(item.get("image")),
            }.items() if v not in (None, "", [])}
        elif t in ("NewsArticle", "Article", "BlogPosting", "Report", "WebPage") and "article" not in out and item.get("headline"):
            author = _first(item.get("author"))
            author = author.get("name") if isinstance(author, dict) else author
            out["article"] = {k: v for k, v in {
                "headline": item.get("headline"), "published": item.get("datePublished"),
                "modified": item.get("dateModified"), "author": author}.items() if v}
            body = _first(item.get("articleBody"))
            if isinstance(body, str) and body.strip():
                out["_article_body"] = body     # internal: taken out by analyze_html, never shown or quoted
        elif t == "Event" and "event" not in out:
            loc = item.get("location")
            loc = loc.get("name") if isinstance(loc, dict) else loc
            out["event"] = {k: v for k, v in {"name": item.get("name"), "start": item.get("startDate"),
                                               "end": item.get("endDate"), "location": loc}.items() if v}
        elif t == "BreadcrumbList" and "breadcrumbs" not in out:
            crumbs = []
            for el in item.get("itemListElement") or []:
                it = el.get("item") if isinstance(el, dict) else None
                name = (it or {}).get("name") if isinstance(it, dict) else (el.get("name") if isinstance(el, dict) else None)
                if name:
                    crumbs.append(name)
            if crumbs:
                out["breadcrumbs"] = crumbs
    og = (data.get("opengraph") or [{}])[0] if data.get("opengraph") else {}
    if isinstance(og, dict):
        og_fields = {k.replace("og:", ""): v for k, v in og.items() if k.startswith("og:") and isinstance(v, str)}
        keep = {k: og_fields[k] for k in ("title", "type", "site_name", "description", "image") if k in og_fields}
        if keep:
            out["opengraph"] = keep
    if ld_dates:
        out["_dates"] = ld_dates
    return out


def public_structured(structured: Dict[str, Any]) -> Dict[str, Any]:
    """``structured`` as shown to callers: internal keys (leading underscore) removed."""
    return {k: v for k, v in (structured or {}).items() if not k.startswith("_")}


def h1_of(html: str) -> str:
    m = re.search(r"<h1[^>]*>(.*?)</h1>", html or "", flags=re.S | re.I)
    return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip() if m else ""


def visible_labels(html: str) -> Dict[str, str]:
    """The H1 plus the first `SKU:` and stock labels after it (E7: Magento/Hyva themes render these server-side and
    they matched the rendered page on 47 of 47 products of one shop)."""
    text = visible_text(html)
    h1 = h1_of(html)
    start = text.find(h1[:40]) if h1 else -1
    tail = text[start:] if start >= 0 else text
    out: Dict[str, str] = {}
    if h1:
        out["h1"] = h1[:200]
    m = SKU_RE.search(tail)
    if m:
        out["sku"] = m.group(1)
    m = STOCK_RE.search(tail)
    if m:
        out["stock"] = m.group(1).lower()
    return out


def _header(title: Optional[str], published: Optional[str], author: Optional[str], structured: Dict[str, Any]) -> str:
    lines = []
    if title:
        lines.append(f"# {title}")
    if published:
        lines.append(f"Published: {published}")
    if author:
        lines.append(f"Author: {author}")
    p = structured.get("product")
    if p:
        lines.append("Product: " + "; ".join(f"{k}={v}" for k, v in p.items() if k != "image"))
    labels = {k: v for k, v in (structured.get("labels") or {}).items() if k != "h1"}
    if labels:
        lines.append("Page labels: " + "; ".join(f"{k}={v}" for k, v in labels.items()))
    e = structured.get("event")
    if e:
        lines.append("Event: " + "; ".join(f"{k}={v}" for k, v in e.items()))
    return "\n".join(lines)


def analyze_html(html: str, url: str, fetched_at: Optional[int] = None) -> HtmlAnalysis:
    """One trafilatura pass (body and metadata), one full-page Markdown pass, structured data, dates.
    ``fetched_at`` (default now) anchors relative dates in the text ("3 hours ago")."""
    title = title_of(html) or None
    published = author = site_name = description = page_type = None
    article_md = article_text = ""
    # The article is read from the page as a browser parses it: markup after an early "</body></html>" is body.
    article_html = body_closed_early(html)
    if TRAFILATURA and html:
        try:
            doc = trafilatura.bare_extraction(article_html, url=url, include_tables=True, include_comments=False,
                                              favor_recall=True, with_metadata=True, include_formatting=True,
                                              output_format="markdown")
            if doc is not None and doc.body is not None:
                article_md = (xmltotxt(doc.body, include_formatting=True) or "").strip()
                article_text = (xmltotxt(doc.body, include_formatting=False) or "").strip()
                title = doc.title or title
                published, author = doc.date, doc.author
                site_name, description, page_type = doc.sitename, doc.description, doc.pagetype
        except Exception as e:
            logger.debug("trafilatura failed on %s: %r", url, e)
    if article_text:
        added = complete_article(article_html, article_text)
        if added:
            article_text = insert_paragraphs(article_text, added, "\n")
            article_md = insert_paragraphs(article_md, added, "\n\n")
    try:
        full_md = html_to_markdown(html) or ""
    except Exception:
        full_md = ""
    full_md = re.sub(r"\n{3,}", "\n\n", strip_data_uris(full_md)).strip()
    article_md = strip_data_uris(article_md)
    article_count = words(article_text or article_md)
    if words(full_md) < article_count:
        # The full page came out shorter than its own article: the site keeps its content inside header, nav or
        # footer elements (a bank's home page kept 11 of 710 words), which the full conversion drops as chrome.
        try:
            kept = re.sub(r"\n{3,}", "\n\n", strip_data_uris(html_to_markdown(html, drop_chrome=False) or "")).strip()
        except Exception:
            kept = ""
        full_md = kept if words(kept) >= article_count else (article_md or full_md)
    full_text = visible_text(html)
    structured = structured_data(html, url)
    # The story in the page's schema.org data when its HTML body holds only the site around it: Tampa Bay's article
    # page served 88 words of comment policy and e-Newspaper promotion, its story only in the NewsArticle's articleBody.
    ld_body = _plain(structured.pop("_article_body", None))
    if ld_body and words(ld_body) >= 80 and words(ld_body) >= 1.5 * words(article_text) + 40:
        article_text = ld_body
        article_md = ld_body.replace("\n", "\n\n")
    labels = visible_labels(html)
    # Stock text alone also appears on listing grids, so labels count only on product pages.
    if labels.get("sku") or (structured.get("product") and labels.get("stock")):
        structured["labels"] = labels
    dates = html_dates(html, url, fetched_at=fetched_at or int(time.time()), structured=structured, htmldate=published,
                       main_text=article_text or full_text[:3000])
    published = (dates.get("published") or {}).get("value") or published
    header = _header(title, published, author, structured)
    # E6 measured the ratio with the header included, against v1's full-page Markdown.
    aw, fw = words(header) + words(article_text or article_md), words(full_md)
    lang = None
    try:
        lang = detect_language((article_text or full_text)[:2000])
    except Exception:
        lang = None
    return HtmlAnalysis(title=title, published_at=published, author=author, site_name=site_name,
                        description=description, language=lang, page_type=page_type, structured=structured,
                        article_md=article_md, article_text=article_text, full_md=full_md, full_text=full_text,
                        article_words=aw, full_words=fw, kept_ratio=(aw / fw) if fw else (1.0 if aw else 0.0),
                        header=header, dates=dates)


def article_output(a: HtmlAnalysis, fmt: str) -> str:
    body = a.article_md if fmt == "markdown" else a.article_text
    return (a.header + "\n\n" + body).strip() if a.header else body


def full_output(a: HtmlAnalysis, fmt: str) -> str:
    if fmt == "markdown":
        return a.full_md
    return a.full_text


# ---------------------------------------------------------------- compact mode (block labelling)

BLOCK_TAGS = {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "td", "th", "dt", "dd", "blockquote", "pre", "figcaption",
              "caption", "address", "div", "section", "article", "main", "header", "footer", "nav", "aside", "form",
              "table", "tr", "ul", "ol", "dl", "label", "button", "summary"}
MAX_BLOCK_CHARS = 110
MAX_BLOCKS = 1500

COMPACT_SYSTEM = (
    "You clean a web page for an extraction pipeline. The page is given as numbered text blocks (tag, structural hint, "
    "truncated text). Identify the blocks that are boilerplate: navigation and menus, site headers and footers, cookie and "
    "legal notices, newsletter, account, cart and social prompts, ads, and link lists pointing to other pages that are not "
    "part of this page's own subject (related articles, other categories). Everything else is kept, including product "
    "grids, prices, specifications, tables and directory entries, so when unsure, do not drop.\n"
    'Return JSON only: {"drop": "ranges of block ids, e.g. 1-40,212-260"}'
)


def segment_blocks(html: str) -> List[Dict[str, Any]]:
    from bs4 import BeautifulSoup, NavigableString
    soup = BeautifulSoup(html or "", "lxml")
    for t in soup(["script", "style", "noscript", "template", "svg", "iframe", "head"]):
        t.decompose()
    blocks: Dict[int, Dict[str, Any]] = {}
    order: List[int] = []
    for node in (soup.body or soup).descendants:
        if not isinstance(node, NavigableString):
            continue
        text = re.sub(r"\s+", " ", str(node)).strip()
        if not text:
            continue
        anc = node.parent
        while anc is not None and anc.name not in BLOCK_TAGS:
            anc = anc.parent
        if anc is None:
            continue
        key = id(anc)
        if key not in blocks:
            hint, el = "", anc
            for _ in range(4):
                if el is None or not hasattr(el, "get"):
                    break
                cls = " ".join(el.get("class") or [])[:30]
                if el.get("id"):
                    cls = f"#{el.get('id')[:20]} {cls}"
                if cls.strip():
                    hint = f"{el.name}.{cls.strip()}"
                    break
                el = el.parent
            blocks[key] = {"tag": anc.name, "hint": hint, "parts": []}
            order.append(key)
        blocks[key]["parts"].append(text)
    out = []
    for k in order:
        b = blocks[k]
        text = " ".join(b["parts"]).strip()
        if text:
            out.append({"id": len(out) + 1, "tag": b["tag"], "hint": b["hint"], "text": text})
    return out[:MAX_BLOCKS]


def parse_ranges(s: str, n: int) -> List[int]:
    keep = set()
    for part in re.split(r"[,\s]+", s or ""):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part.strip())
        if m:
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            keep.update(range(max(1, a), min(n, b) + 1))
    return sorted(keep)


async def compact_output(html: str, url: str, purpose: Optional[str], fmt: str) -> Optional[str]:
    """Labelled main content, or None when the model is unavailable or answers badly (caller falls back)."""
    llm = get_llm()
    if not llm.available():
        return None
    blocks = segment_blocks(html)
    if not blocks:
        return None
    lines = [f"[{b['id']}] {b['tag']}{(' ' + b['hint']) if b['hint'] else ''}: {b['text'][:MAX_BLOCK_CHARS]}" for b in blocks]
    msg = [{"role": "system", "content": COMPACT_SYSTEM},
           {"role": "user", "content": f"App purpose: {purpose or 'General research and monitoring.'}\nURL: {url}\n\n"
                                       f"Blocks ({len(blocks)}):\n" + "\n".join(lines)}]
    res = await llm.chat_json(get_settings().blocks_model, msg, purpose="compact", max_output_tokens=6000,
                              thinking={"effort": "low"})
    if not res.ok or not isinstance(res.data, dict):
        return None
    dropped = set(parse_ranges(str(res.data.get("drop", "")), len(blocks)))
    kept = [b for b in blocks if b["id"] not in dropped]
    if not kept or words(" ".join(b["text"] for b in kept)) < 20:
        return None
    if fmt == "markdown":
        return "\n\n".join(("#" * int(b["tag"][1]) + " " if re.fullmatch(r"h[1-6]", b["tag"]) else "") + b["text"] for b in kept)
    return "\n\n".join(b["text"] for b in kept)


# ---------------------------------------------------------------- PDFs

@dataclass
class PdfResult:
    text: str
    pages: int
    ocr_pages: List[int] = field(default_factory=list)
    title: Optional[str] = None
    error: Optional[str] = None
    created: Optional[str] = None       # PDF metadata dates, raw ("D:20240115103000-05'00'")
    modified: Optional[str] = None


async def pdf_content(body: bytes, *, ocr: bool) -> PdfResult:
    try:
        import pymupdf
    except Exception:  # pragma: no cover
        try:
            import fitz as pymupdf  # type: ignore
        except Exception:
            return PdfResult("", 0, error="pymupdf_not_installed")
    try:
        doc = pymupdf.open(stream=io.BytesIO(body), filetype="pdf")
    except Exception as e:
        return PdfResult("", 0, error=f"pdf_open_failed: {e!r}"[:200])
    s = get_settings()
    parts: List[str] = []
    ocr_pages: List[int] = []
    llm = get_llm()
    for i, page in enumerate(doc):
        text = page.get_text("text") or ""
        if words(text) < 15 and ocr and llm.available() and len(ocr_pages) < s.ocr_max_pages:
            png = page.get_pixmap(dpi=110).tobytes("png")
            res = await llm.transcribe_image(s.ocr_model, png, purpose="pdf_ocr")
            if res.ok and isinstance(res.data, str) and res.data.strip():
                text = res.data
                ocr_pages.append(i + 1)
        parts.append(f"<!-- page {i + 1} -->\n{text.strip()}")
    md = doc.metadata or {}
    return PdfResult("\n\n".join(parts).strip(), doc.page_count, ocr_pages, md.get("title") or None,
                     created=md.get("creationDate") or None, modified=md.get("modDate") or None)
