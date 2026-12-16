"""Links on a page, and which of them are the page's items (the articles, notices or products a listing lists).

A listing renders its items with one repeated template: the same DOM path to each link and the same URL shape.
Links are grouped by their DOM signature (tag and class path above the link, digits removed), and each group is
scored on what item lists share: several distinct links, descriptive anchor text, one URL shape, URLs below the
listing's path or carrying dates and slugs, and no navigation, header, footer or sidebar ancestry. Ambiguous pages
can be settled by a decision model choosing among the top groups (``discover.py``).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from gateway.v2 import filehosts, urls
from gateway.v2.dates import parse_date, url_date

# Navigation and page chrome. Class and id names are split into tokens ("m-nav__sub__item" -> m, nav, sub, item) and
# a token must equal one of these: substring matching flagged whole pages (ids such as "skip-link-target" wrap the
# content on k12dive.com; "promo" is the card component on edweek.org; ASP.NET wraps every page in a <form>).
BOILERPLATE_TOKENS = {"nav", "navbar", "navigation", "menu", "menubar", "megamenu", "footer", "breadcrumb",
                      "breadcrumbs", "sidebar", "social", "share", "sharing", "pagination", "pager", "cookie", "cookies",
                      "masthead", "toolbar", "newsletter"}
BOILERPLATE_ROLES = {"navigation", "banner", "contentinfo", "complementary"}
TOKEN_SPLIT = re.compile(r"[\s_\-]+")
ASSET_EXT = re.compile(r"\.(jpe?g|png|gif|svg|webp|ico|css|js|mjs|woff2?|ttf|mp3|mp4|webm|mov|zip|gz|rar|7z|exe|dmg)$", re.I)
DOC_EXT = re.compile(r"\.(pdf|docx?|xlsx?|csv|pptx?|rtf|odt|ods)$", re.I)
NON_ITEM_PATH = re.compile(r"/(tags?|categor(y|ies)|topics?|authors?|search|login|logout|sign-?in|sign-?up|register|"
                           r"account|cart|checkout|privacy|terms|cookies?|contact(-us)?|about(-us)?|subscribe|"
                           r"newsletters?|feed|rss|wp-login\.php|wp-admin)(/|$)|/page/\d+/?$", re.I)
PAGINATION_QUERY = re.compile(r"(^|&)(page|p|pg|start|offset)=\d+", re.I)
SLUG_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+){2,}(?:\.\w{2,5})?$", re.I)
NUMERIC_RE = re.compile(r"^\d+$")
DIGITS_RE = re.compile(r"\d+")
GENERIC_TEXT = re.compile(r"^(read|learn|see|view|click|continue|more|full story|details|here|link|download|open)"
                          r"(\s+(more|here|all|story|article|details|now|full))*\W*$", re.I)
GENERIC_PREFIX = re.compile(r"^(read|learn|see|view)\s+more\s+(about|on|of)\s*:?\s+", re.I)
SCREEN_READER_NOTE = re.compile(r"\s*\(?\s*(opens|open|opening)\s+(in\s+)?(a\s+)?new\s+(window|tab)[^)]*\)?\s*$", re.I)


@dataclass
class Link:
    url: str
    text: str
    dom_sig: str
    url_sig: str
    boilerplate: bool
    title: Optional[str] = None       # anchor text, or a heading in the item's container when the anchor is generic
    date: Optional[str] = None        # <time datetime> in the item's container
    index: int = 0                    # page order


@dataclass
class Group:
    sig: str
    links: List[Link]
    score: float = 0.0
    features: Dict[str, float] = field(default_factory=dict)

    @property
    def url_sig(self) -> str:
        return Counter(lk.url_sig for lk in self.links).most_common(1)[0][0]


def site_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def same_site(url: str, base: str) -> bool:
    a, b = site_of(url), site_of(base)
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def url_signature(url: str) -> str:
    """The URL's shape: numbers become {n}, slugs {slug}, so /news/2026/10/board-approves-bond -> /news/{n}/{n}/{slug}."""
    parts = []
    for seg in [s for s in urlsplit(url).path.split("/") if s]:
        if NUMERIC_RE.match(seg):
            parts.append("{n}")
        elif SLUG_RE.match(seg) or (len(seg) > 24 and not seg.isalpha()):
            parts.append("{slug}")
        else:
            parts.append(DIGITS_RE.sub("{n}", seg.lower()))
    return "/" + "/".join(parts)


def _clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _chrome_attr(value: str) -> bool:
    return any(t in BOILERPLATE_TOKENS for t in TOKEN_SPLIT.split(value.lower()) if t)


def _sig_of(el) -> Tuple[str, bool]:
    """DOM signature (up to four ancestors above the link) and whether the link sits in page chrome: a nav or aside,
    a page-level header or footer (one with no article or main above it; article headers hold item titles), an
    ARIA landmark for navigation, or an element whose class or id names chrome."""
    chain = []
    node = el.getparent()
    while node is not None and isinstance(node.tag, str) and node.tag not in ("body", "html"):
        chain.append(node)
        node = node.getparent()
    parts, boiler = [], False
    for i, node in enumerate(chain):
        cls = " ".join((node.get("class") or "").split()[:2])
        if i < 4:
            parts.append(node.tag + ("." + DIGITS_RE.sub("", cls).replace(" ", ".") if cls else ""))
        if boiler:
            continue
        tag = node.tag
        if tag in ("nav", "aside") or (node.get("role") or "") in BOILERPLATE_ROLES:
            boiler = True
        elif tag in ("header", "footer"):
            boiler = not any(a.tag in ("article", "main") or (a.get("role") or "") == "main" for a in chain[i + 1:])
        elif _chrome_attr(node.get("class") or "") or _chrome_attr(node.get("id") or ""):
            boiler = True
    return "<".join(parts), boiler


def _container_meta(a) -> Tuple[Optional[str], Optional[str]]:
    """(heading text, <time datetime>) from the smallest ancestor that holds this item's other parts."""
    node = a.getparent()
    for _ in range(4):
        if node is None or not isinstance(node.tag, str):
            break
        if len(node.findall(".//a")) > 4:
            break
        heading = next((_clean_text(h.text_content()) for h in node.iter("h1", "h2", "h3", "h4")
                        if _clean_text(h.text_content())), None)
        time_el = next((t.get("datetime") for t in node.iter("time") if t.get("datetime")), None)
        if heading or time_el:
            return heading, time_el
        node = node.getparent()
    return None, None


def html_links(html: str, base_url: str) -> List[Link]:
    try:
        import lxml.html
    except Exception:  # pragma: no cover
        return []
    try:
        doc = lxml.html.fromstring(html or "<html></html>")
    except Exception:
        return []
    for bad in doc.xpath("//script|//style|//noscript|//template"):
        bad.drop_tree()
    out: List[Link] = []
    for i, a in enumerate(doc.iter("a")):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        url = urls.join(base_url, href)
        if not url or not url.lower().startswith(("http://", "https://")) or ASSET_EXT.search(urlsplit(url).path):
            continue
        text = _clean_text(a.text_content()) or _clean_text(a.get("title") or a.get("aria-label") or "")
        text = SCREEN_READER_NOTE.sub("", GENERIC_PREFIX.sub("", text))  # "Read More about X (opens in new tab)" -> "X"
        sig, boiler = _sig_of(a)
        heading, time_dt = _container_meta(a)
        title = text if text and not GENERIC_TEXT.match(text) and len(text.split()) >= 2 else (heading or text or None)
        p = parse_date(time_dt) if time_dt else None
        out.append(Link(url=url, text=text, dom_sig=sig, url_sig=url_signature(url), boilerplate=boiler,
                        title=title[:300] if title else None, date=p[0].isoformat() if p else None, index=i))
    return out


MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]{2,300})\]\((https?://[^)\s]+)(?:\s+\"[^\"]*\")?\)")


def markdown_links(md: str, base_url: str) -> List[Link]:
    """Links in provider Markdown (Keenable's copy of a page): no DOM, so the URL shape is the only signature."""
    out = []
    for i, m in enumerate(MD_LINK_RE.finditer(md or "")):
        url = urls.join(base_url, m.group(2))
        if not url or ASSET_EXT.search(urlsplit(url).path):
            continue
        text = _clean_text(m.group(1))
        sig = url_signature(url)
        out.append(Link(url=url, text=text, dom_sig="md:" + sig, url_sig=sig, boilerplate=False,
                        title=text if len(text.split()) >= 2 else None, index=i))
    return out


ATTACHMENT_LIMIT = 50
# Document links without a file extension, as school-district and municipal CMSs serve them.
DOC_ROUTE = re.compile(r"/fs/resource-manager/view/|/DocumentCenter/View/\d+|/AgendaCenter/ViewFile/|/Archive\.aspx\?ADID=|"
                       r"UserFile\.aspx\?fileId=|DisplayFile\.aspx\?|/Download\.aspx\?|[?&]download(=|&|$)|"
                       r"/download/?$|/files/\d+/download|/attachments?/\d+", re.I)
TEXT_TYPE = re.compile(r"\b(pdf|docx?|xlsx?|csv|pptx?)\b", re.I)


def attachments(html: str, base_url: str, limit: int = ATTACHMENT_LIMIT) -> List[Dict[str, object]]:
    """Documents a page links to (PDF, Word, Excel, CSV, PowerPoint, RTF, OpenDocument), in page order, outside page
    chrome: the agenda, RFP or report a board or procurement page exists to publish. Links without a file
    extension count when they use a CMS document route (Finalsite, CivicPlus and similar) or share a file on Google
    Drive, Google Docs or Dropbox (filehosts.py); their ``type`` comes from the link text ("Bid sheet (PDF)"), a
    Google Docs export, or is ``unknown`` until fetched."""
    out: List[Dict[str, object]] = []
    seen = set()
    for lk in html_links(html, base_url):
        if lk.boilerplate or lk.url in seen:
            continue
        p = urlsplit(lk.url)
        m = DOC_EXT.search(p.path)
        shared = filehosts.direct_url(lk.url)
        if m and not shared:
            kind = m.group(1).lower()
        elif shared or DOC_ROUTE.search(p.path + ("?" + p.query if p.query else "")):
            t = TEXT_TYPE.search(lk.text or "")
            kind = t.group(1).lower() if t else (filehosts.shared_type(lk.url) or "unknown")
        else:
            continue
        seen.add(lk.url)
        out.append({"url": lk.url, "text": lk.text or lk.title or None, "type": kind,
                    "same_site": same_site(lk.url, base_url)})
        if len(out) >= limit:
            break
    return out


def _is_candidate(lk: Link, listing_url: str, same_site_only: bool) -> bool:
    if lk.boilerplate:
        return False
    if same_site_only and not same_site(lk.url, listing_url):
        return False
    p = urlsplit(lk.url)
    if NON_ITEM_PATH.search(p.path) or PAGINATION_QUERY.search(p.query or ""):
        return False
    base = urlsplit(listing_url)
    return not (p.netloc == base.netloc and p.path.rstrip("/") == base.path.rstrip("/") and not DOC_EXT.search(p.path))


def score_group(g: Group, listing_url: str) -> float:
    links = g.links
    n = len({lk.url for lk in links})
    if n < 2:
        return 0.0
    words = sorted(len((lk.title or lk.text or "").split()) for lk in links)
    median_words = words[len(words) // 2]
    text = 1.0 if median_words >= 4 else 0.6 if median_words >= 3 else 0.3 if median_words >= 2 else 0.05
    homog = Counter(lk.url_sig for lk in links).most_common(1)[0][1] / len(links)
    base_path = urlsplit(listing_url).path.rstrip("/")
    deeper = sum(1 for lk in links if urlsplit(lk.url).path.startswith(base_path + "/") and base_path) / len(links)
    itemish = sum(1 for lk in links if url_date(lk.url) or "{slug}" in lk.url_sig or "{n}" in lk.url_sig
                  or DOC_EXT.search(urlsplit(lk.url).path) or lk.date) / len(links)
    size = min(1.0, n / 6)
    g.features = {"links": n, "median_words": median_words, "text": text, "homogeneity": round(homog, 2),
                  "deeper": round(deeper, 2), "itemish": round(itemish, 2)}
    if base_path:  # a section listing (/news): items living under its path is strong evidence
        g.score = round(size * (0.3 * text + 0.2 * homog + 0.25 * deeper + 0.25 * itemish), 4)
    else:          # a home page: nothing is "under" it, so the URL's item shape carries that weight
        g.score = round(size * (0.35 * text + 0.25 * homog + 0.4 * itemish), 4)
    return g.score


def item_groups(links: List[Link], listing_url: str, *, same_site_only: bool = True) -> List[Group]:
    """Candidate item groups, best first."""
    by_sig: Dict[str, List[Link]] = defaultdict(list)
    for lk in links:
        if _is_candidate(lk, listing_url, same_site_only):
            by_sig[lk.dom_sig].append(lk)
    groups = [Group(sig, lks) for sig, lks in by_sig.items()]
    for g in groups:
        score_group(g, listing_url)
    return sorted((g for g in groups if g.score > 0), key=lambda g: -g.score)


def select_items(groups: List[Group]) -> Tuple[List[Group], str]:
    """The groups taken as items and how confident that is: ``clear`` (one strong winner, or winners sharing a URL
    shape), ``ambiguous`` (close competitors with different shapes: worth a model's choice), ``weak`` or ``none``."""
    if not groups:
        return [], "none"
    best = groups[0]
    if best.score < 0.25:
        return [best], "weak"
    chosen = [best] + [g for g in groups[1:] if g.score >= 0.75 * best.score and g.url_sig == best.url_sig]
    rivals = [g for g in groups[1:] if g.score >= 0.85 * best.score and g.url_sig != best.url_sig]
    return chosen, ("ambiguous" if rivals else "clear")
