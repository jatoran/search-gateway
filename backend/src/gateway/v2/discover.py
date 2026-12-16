"""v2 discovery: the items a site lists (``mode: items``) or the URLs it has (``mode: map``).

Items mode, for a listing page, a feed or a sitemap URL:
1. the URL is fetched through the extraction pipeline (page cache, revalidation, browser or Keenable when blocked);
2. a feed or sitemap is parsed directly;
3. for an HTML page: the feeds it advertises (or WordPress's ``/feed/``) are read, and its own links are grouped by
   template (``links.py``); when the grouping is ambiguous a decision model chooses among the top groups, and a
   static page that yields no items is rendered in the browser once;
4. sitemaps are read when asked for, or for a site's home page that offers no feed;
5. items from every source are merged per URL (feed metadata first), filtered, ordered newest first when most are
   dated, and optionally marked new or seen in a stream (``streams.py``).

Map mode reads ``robots.txt`` sitemaps (or the usual sitemap paths) within a fetch budget, then crawls same-site
links breadth-first when the sitemaps give fewer URLs than asked for. It replaces the Tavily-only ``/v1/map`` and
``/v1/crawl``; extracting the URLs is a separate ``/v2/extract`` call.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from gateway.v2 import gnews
from gateway.v2.dates import as_datetime, parse_date, url_date
from gateway.v2.detect import title_of
from gateway.v2.extract import ExtractOpts, Page, Pipeline
from gateway.v2.feeds import (feed_links, parse_feed, parse_sitemap, robots_sitemaps, wordpress_feed_guess, xml_kind)
from gateway.v2.fetcher import get_fetcher
from gateway.v2.links import (DOC_EXT, Group, Link, html_links, item_groups, markdown_links, same_site,
                              select_items)
from gateway.v2.llm import get_llm
from gateway.v2.settings import get_settings
from gateway.v2.streams import item_key

logger = logging.getLogger("gateway.v2.discover")

SITEMAP_PATHS = ("/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml", "/sitemap-index.xml")
MAX_FEEDS = 2
MAX_SITEMAPS_ITEMS_MODE = 4
_ROBOTS: Dict[str, tuple] = {}


@dataclass
class Item:
    url: str
    source: str                         # feed | sitemap | page
    title: Optional[str] = None
    published_at: Optional[str] = None
    date_source: Optional[str] = None   # feed | sitemap_news | sitemap_lastmod | page_time | url
    summary: Optional[str] = None
    publisher: Optional[str] = None     # Google News items
    order: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in {"url": self.url, "title": self.title, "published_at": self.published_at,
                                  "date_source": self.date_source, "source": self.source, "summary": self.summary,
                                  "publisher": self.publisher}.items() if v is not None}


@dataclass
class DiscoverOutcome:
    url: str
    final_url: Optional[str] = None
    mode: str = "items"
    items: List[Dict[str, Any]] = field(default_factory=list)
    sources: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    error: Optional[Dict[str, Any]] = None
    fetches: int = 0
    google_news: Optional[Dict[str, Any]] = None


class Budget:
    def __init__(self, n: int):
        self.left, self.used = n, 0

    def take(self) -> bool:
        if self.left <= 0:
            return False
        self.left -= 1
        self.used += 1
        return True


def _title_quality(title: Optional[str]) -> int:
    """Words in a title, or 0 for comment counts and other non-titles."""
    t = (title or "").strip()
    if not t or re.match(r"^\d+\s+(comments?|replies|responses)$", t, re.I):
        return 0
    return len(t.split())


def _iso(raw: Optional[str]) -> Optional[str]:
    p = parse_date(raw) if raw else None
    if not p:
        return None
    return p[0].date().isoformat() if p[1] == "day" else p[0].isoformat().replace("+00:00", "Z")


class Discoverer:
    def __init__(self, pipe: Pipeline, req: Any):
        self.pipe, self.req = pipe, req
        s = get_settings()
        self.budget = Budget(req.max_fetches or (s.discover_fetch_budget if req.mode == "items" else 20))
        self.out = DiscoverOutcome(url=req.url, mode=req.mode)
        self.match = re.compile(req.match) if req.match else None

    # ------------------------------------------------------------------ fetching

    def _opts(self, *, document: bool, render: Optional[str] = None, max_age: Optional[int] = None) -> ExtractOpts:
        """Listing pages use the full tier chain; feeds, sitemaps and crawled pages the static tier only."""
        if document:
            return ExtractOpts(render="never", gate="off", paid_fallback=False, static_only=True, deadline_s=30,
                               max_age_s=self.req.max_age_s if max_age is None else max_age, use_proxy=self.req.use_proxy)
        return ExtractOpts(render=render or self.req.render, gate="auto", paid_fallback=False,
                           max_age_s=self.req.max_age_s if max_age is None else max_age, use_proxy=self.req.use_proxy)

    async def _fetch(self, url: str, opts: ExtractOpts) -> Optional[Page]:
        if not self.budget.take():
            self._warn("fetch_budget_exhausted")
            return None
        page = await self.pipe.fetch_page(url, opts)
        self.out.fetches += 0 if page.cache_hit else 1
        return page

    async def _robots(self, origin: str) -> str:
        hit = _ROBOTS.get(origin)
        if hit and time.time() - hit[0] < 86400:
            return hit[1]
        if not self.budget.take():
            return ""
        fr = await get_fetcher().fetch(origin + "/robots.txt", timeout_s=10, use_proxy=bool(self.req.use_proxy))
        text = fr.text if fr.status == 200 and not fr.error else ""
        _ROBOTS[origin] = (time.time(), text)
        return text

    def _warn(self, w: str) -> None:
        if w not in self.out.warnings:
            self.out.warnings.append(w)

    # ------------------------------------------------------------------ sources

    def _feed_items(self, page: Page, feed_url: str) -> List[Item]:
        feed = parse_feed(page.body.encode("utf-8"), page.final_url or feed_url)
        src = self.out.sources.setdefault("feed", {"feeds": [], "items": 0})
        src["feeds"].append({"url": feed_url, "title": feed.title, "items": len(feed.items),
                             **({"error": feed.error} if feed.error else {})})
        items = []
        for fi in feed.items:
            title = gnews.strip_publisher(fi.title, fi.source_name) if gnews.is_google_news(fi.url) else fi.title
            date = fi.published or fi.updated
            items.append(Item(url=fi.url, source="feed", title=title, published_at=date,
                              date_source="feed" if date else None, summary=fi.summary,
                              publisher=fi.source_name if gnews.is_google_news(fi.url) else None))
        src["items"] += len(items)
        return items

    def _section_filter(self, items: List[Item], listing_url: str, feed_url: str) -> List[Item]:
        """A section page (``/local/education``) often advertises the whole site's feed. When fewer than half of a
        feed's same-site items sit under the section's path, the feed is site-wide: keep only the section's items."""
        path = urlsplit(listing_url).path.rstrip("/")
        own = [it for it in items if same_site(it.url, listing_url)]
        if not path or not own:
            return items
        inside = [it for it in items if urlsplit(it.url).path.startswith(path + "/")]
        if len(inside) * 2 >= len(own):
            return items
        for f in self.out.sources.get("feed", {}).get("feeds", []):
            if f.get("url") == feed_url:
                f["site_wide"], f["kept"] = True, len(inside)
        self._warn("site_wide_feed_filtered_to_section")
        return inside

    async def _sitemap_items(self, first: List[str], *, limit_maps: int, path_prefix: Optional[str] = None) -> List[Item]:
        """URLs from sitemaps, following sitemap indexes newest first within the fetch budget."""
        src = self.out.sources.setdefault("sitemap", {"sitemaps": [], "items": 0})
        queue = deque(first)
        seen, items, maps = set(), [], 0
        while queue and maps < limit_maps:
            sm_url = queue.popleft()
            if sm_url in seen:
                continue
            seen.add(sm_url)
            page = await self._fetch(sm_url, self._opts(document=True))
            if page is None:
                break
            maps += 1
            if page.state != "ok" or page.kind != "xml" or (page.meta.get("xml_kind") != "sitemap"):
                src["sitemaps"].append({"url": sm_url, "error": page.state if page.state != "ok" else "not_a_sitemap"})
                continue
            sm = parse_sitemap(page.body)
            src["sitemaps"].append({"url": sm_url, "urls": len(sm.urls), "children": len(sm.children)})
            kids = sorted(sm.children, key=lambda c: c.lastmod or "", reverse=True)
            if self.req.mode == "items":  # news and post sitemaps first: that is where new items are
                kids.sort(key=lambda c: 0 if re.search(r"news|post|article|blog", c.url, re.I) else 1)
            queue.extend(c.url for c in kids)
            for e in sm.urls:
                if path_prefix and not urlsplit(e.url).path.startswith(path_prefix):
                    continue
                date = e.published or e.lastmod
                items.append(Item(url=e.url, source="sitemap", title=e.title, published_at=_iso(date),
                                  date_source=("sitemap_news" if e.published else "sitemap_lastmod") if date else None))
        src["items"] += len(items)
        return items

    async def _choose_group(self, groups: List[Group], page_title: str) -> Optional[List[Group]]:
        """Ask the decision model which group is the page's item list (one jev call, about $0.00002)."""
        llm = get_llm()
        if self.req.model == "never" or not llm.available():
            return None
        top = groups[:5]
        criteria = {}
        for i, g in enumerate(top, 1):
            samples = "; ".join(f"{(lk.title or lk.text or '')[:60]} ({urlsplit(lk.url).path[:60]})"
                                for lk in g.links[:4])
            criteria[f"group{i}"] = f"{len({lk.url for lk in g.links})} links, e.g. {samples}"[:420]
        criteria["none"] = "None of these groups is the page's list of items."
        question = {"items": {"type": "choice", "criteria": criteria,
                              "instructions": "Which group of links on this listing page is the list of items the page "
                                              "exists to list (articles, posts, notices, documents or products), as "
                                              "opposed to navigation, promotions or links to other sections?"}}
        state = f"Listing page: {self.req.url}\nTitle: {page_title}"
        res = await llm.decide(get_settings().router_model, state, question, purpose="discover_items")
        self.out.sources.setdefault("page", {})["model"] = (
            {"choice": (res.data or {}).get("items", {}).get("choice")} if res.ok else {"error": res.error})
        if not res.ok:
            return None
        choice = ((res.data or {}).get("items") or {}).get("choice")
        if choice == "none":
            return []
        if isinstance(choice, str) and choice.startswith("group"):
            g = top[int(choice[5:]) - 1]
            return [g] + [o for o in groups if o is not g and o.url_sig == g.url_sig and o.score >= 0.5 * g.score]
        return None

    async def _page_items(self, page: Page) -> List[Item]:
        if page.kind == "html":
            links = html_links(page.body, page.final_url or page.url)
        else:
            links = markdown_links(page.body, page.final_url or page.url)
        groups = item_groups(links, page.final_url or page.url, same_site_only=self.req.same_site)
        chosen, verdict = select_items(groups)
        method = "template"
        if verdict in ("ambiguous", "weak") and groups:
            picked = await self._choose_group(groups, title_of(page.body) if page.kind == "html" else "")
            if picked is not None:
                chosen, method = picked, "model"
            elif verdict == "weak":
                chosen = []
        src = self.out.sources.setdefault("page", {})
        src.update({"links": len(links), "groups": len(groups), "verdict": verdict, "method": method,
                    "tier": page.tier})
        # One item per URL: an item's image, title, "Read more" and comment links all point to it. Keep the earliest
        # position, the most descriptive title and any date.
        best: Dict[str, Link] = {}
        for g in chosen:
            for lk in g.links:
                cur = best.get(lk.url)
                if cur is None:
                    best[lk.url] = Link(**lk.__dict__)
                    continue
                if _title_quality(lk.title) > _title_quality(cur.title):
                    cur.title = lk.title
                cur.date = cur.date or lk.date
                cur.index = min(cur.index, lk.index)
        items = []
        for lk in sorted(best.values(), key=lambda x: x.index):
            date, src_d = lk.date, "page_time" if lk.date else None
            if not date:
                u = url_date(lk.url)
                if u is not None and u.precision == "day":
                    date, src_d = u.when.date().isoformat(), "url"
            items.append(Item(url=lk.url, source="page", title=lk.title, published_at=date, date_source=src_d))
        src["items"] = len(items)
        return items

    # ------------------------------------------------------------------ modes

    async def items(self) -> DiscoverOutcome:
        req, sources = self.req, set(self.req.sources or ("feed", "page", "sitemap"))
        page = await self._fetch(req.url, self._opts(document=False))
        if page is None:
            return self.out
        self.out.final_url = page.final_url
        google = (urlsplit(req.url).hostname or "").lower().endswith("news.google.com")
        refused = any(a.get("tier") == "static" and a.get("http_status") in (429, 503) for a in page.attempts)
        if google and refused:
            gnews.note_refusal()
            self.out.error = {"code": "google_news_refused",
                              "message": "Google News refused this address; it usually clears by the next day"}
            return self.out
        if page.state != "ok":
            self.out.error = page.error or {"code": page.state, "http_status": page.http_status}
            return self.out
        found: List[Item] = []
        if page.kind == "xml":
            kind = page.meta.get("xml_kind")
            if kind == "feed":
                found = self._feed_items(page, req.url)
            elif kind == "sitemap":
                found = await self._sitemap_items([req.url], limit_maps=MAX_SITEMAPS_ITEMS_MODE + 1)
            else:
                self.out.error = {"code": "not_a_listing", "message": "XML that is neither a feed nor a sitemap"}
                return self.out
        elif page.kind in ("html", "markdown"):
            base = page.final_url or req.url
            if "feed" in sources and page.kind == "html":
                feeds = [f["url"] for f in feed_links(page.body, base)][:MAX_FEEDS]
                guess = wordpress_feed_guess(page.body, base) if not feeds else None
                for fu in feeds + ([guess] if guess else []):
                    fp = await self._fetch(fu, self._opts(document=True))
                    if fp is not None and fp.state == "ok" and fp.kind == "xml" and fp.meta.get("xml_kind") == "feed":
                        found += self._section_filter(self._feed_items(fp, fu), base, fu)
                    elif fp is not None and fu != guess:
                        self.out.sources.setdefault("feed", {"feeds": [], "items": 0})["feeds"].append(
                            {"url": fu, "error": fp.state if fp.state != "ok" else "not_a_feed"})
            if "page" in sources:
                page_items = await self._page_items(page)
                if not page_items and page.tier == "static" and req.render != "never":
                    rendered = await self._fetch(req.url, self._opts(document=False, render="always", max_age=0))
                    if rendered is not None and rendered.state == "ok" and rendered.kind == "html" and rendered.tier == "browser":
                        page_items = await self._page_items(rendered)
                        self._warn("page_rendered_in_browser")
                found += page_items
            origin = f"{urlsplit(base).scheme}://{urlsplit(base).netloc}"
            at_root = urlsplit(base).path in ("", "/")
            if "sitemap" in sources and (req.sources and "sitemap" in req.sources or (at_root and not found)):
                maps = robots_sitemaps(await self._robots(origin)) or [origin + p for p in SITEMAP_PATHS[:2]]
                prefix = None if at_root else urlsplit(base).path.rstrip("/") + "/"
                found += await self._sitemap_items(maps, limit_maps=MAX_SITEMAPS_ITEMS_MODE, path_prefix=prefix)
        else:
            self.out.error = {"code": "not_a_listing", "message": f"a {page.kind} document has no items"}
            return self.out
        self.out.items = self._finish(found)
        return self.out

    async def map(self) -> DiscoverOutcome:
        req = self.req
        p = urlsplit(req.url)
        origin = f"{p.scheme}://{p.netloc}"
        robots = await self._robots(origin)
        maps = robots_sitemaps(robots) or [origin + x for x in SITEMAP_PATHS]
        found = await self._sitemap_items(maps, limit_maps=max(1, self.budget.left - 1))
        found = [it for it in found if not self.match or self.match.search(it.url)]
        if len({item_key(i.url) for i in found}) < req.max_items and req.crawl:
            found += await self._crawl(req.url, req.max_items - len(found))
        self.out.final_url = req.url
        self.out.items = self._finish(found, sort_by_date=False)
        return self.out

    async def _crawl(self, start: str, want: int) -> List[Item]:
        """Breadth-first over same-site links, static tier only, within the fetch budget and ``max_depth``."""
        src = self.out.sources.setdefault("crawl", {"pages": 0, "items": 0})
        queue, seen, items = deque([(start, 0)]), {item_key(start)}, [Item(url=start, source="crawl")]
        while queue and len(items) < want:
            url, depth = queue.popleft()
            if depth >= self.req.max_depth:
                continue
            page = await self._fetch(url, self._opts(document=True))
            if page is None:
                break
            src["pages"] += 1
            if page.state != "ok" or page.kind != "html":
                continue
            for lk in html_links(page.body, page.final_url or url):
                k = item_key(lk.url)
                if k in seen or not same_site(lk.url, start):
                    continue
                seen.add(k)
                items.append(Item(url=lk.url, source="crawl", title=lk.title))
                if not DOC_EXT.search(urlsplit(lk.url).path):
                    queue.append((lk.url, depth + 1))
        src["items"] = len(items)
        return items

    # ------------------------------------------------------------------ merging

    def _finish(self, found: List[Item], *, sort_by_date: bool = True) -> List[Dict[str, Any]]:
        req = self.req
        rank = {"feed": 0, "page": 1, "sitemap": 2, "crawl": 3}
        merged: Dict[str, Item] = {}
        for n, it in enumerate(found):
            it.order = n
            k = item_key(it.url)
            cur = merged.get(k)
            if cur is None:
                merged[k] = it
                continue
            lead, other = (it, cur) if rank[it.source] < rank[cur.source] else (cur, it)
            lead.title = lead.title or other.title
            if not lead.published_at and other.published_at:
                lead.published_at, lead.date_source = other.published_at, other.date_source
            lead.summary = lead.summary or other.summary
            lead.order = min(it.order, cur.order)
            merged[k] = lead
        items = list(merged.values())
        if req.same_site:
            items = [it for it in items if it.source == "feed" or same_site(it.url, req.url)]
        if self.match:
            items = [it for it in items if self.match.search(it.url)]
        if req.freshness_days:
            cutoff = datetime.now(timezone.utc) - timedelta(days=req.freshness_days)
            before = len(items)
            items = [it for it in items if not it.published_at or (as_datetime(it.published_at) or cutoff) >= cutoff]
            if len(items) < before:
                self.out.sources["dropped_stale"] = before - len(items)
        dated = [it for it in items if it.published_at]
        if sort_by_date and items and len(dated) >= len(items) / 2:
            far = datetime(1970, 1, 1, tzinfo=timezone.utc)
            items.sort(key=lambda it: (it.published_at is None, -(as_datetime(it.published_at) or far).timestamp()
                                       if it.published_at else 0, it.order))
        else:
            items.sort(key=lambda it: it.order)
        if len(items) > req.max_items:
            self._warn(f"truncated:{len(items) - req.max_items}")
        return [it.as_dict() for it in items[:req.max_items]]


async def decode_google_news(items: List[Dict[str, Any]], max_new: int) -> Dict[str, Any]:
    """Replace Google News links with publisher URLs where known or decodable within the budget."""
    gn = [it["url"] for it in items if gnews.is_google_news(it["url"])]
    if not gn:
        return {}
    res = await gnews.decode(gn, max_new=max_new)
    for it in items:
        real = res.urls.get(it["url"])
        if real:
            it["google_news_url"], it["url"] = it["url"], real
        elif gnews.is_google_news(it["url"]):
            it["google_news"] = "undecoded"
    return {"links": len(gn), "decoded": res.decoded, "from_cache": res.from_cache, "failed": res.failed,
            "skipped": res.skipped, "budget": res.budget}


async def run_discover(pipe: Pipeline, req: Any) -> DiscoverOutcome:
    d = Discoverer(pipe, req)
    out = await (d.map() if req.mode == "map" else d.items())
    if req.decode_google_news and out.items:
        out.google_news = await decode_google_news(out.items, max_new=25)
        if out.google_news.get("skipped"):
            d._warn("google_news_undecoded:" + str(out.google_news["skipped"]))
    out.sources["fetch_budget"] = {"used": d.budget.used, "left": d.budget.left}
    return out
