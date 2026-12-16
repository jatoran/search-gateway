"""
Reddit *Atom/RSS* adapter — the live-freshness Reddit path (since 2026-09-18).

Why this exists
---------------
The Arctic Shift archive (``reddit_arctic.py``) has full Reddit objects,
but it is a *community-run mirror*: it stalls.
On 2026-09-18 it froze for >10h with no announcement, no status page and no
error — every endpoint kept answering ``200`` with 10-hour-old posts, so every
consumer of this gateway silently served stale data and none of them could tell.
The issue history on the project shows that is a recurring pattern.

Reddit itself still publishes an *unauthenticated Atom feed* for everything a
news reader needs, and it is genuinely live (measured lag: minutes):

  * ``/r/<sub>/{hot,new,rising}/.rss``            — server-ranked listings
  * ``/r/<sub>/{top,controversial}/.rss?t=day``   — server-ranked, windowed
  * ``/r/<sub>/comments/<id>/.rss``               — post + comment *bodies*
  * ``/search.rss?q=…``                           — Reddit-wide keyword search

This adapter is therefore not a replacement for Arctic Shift but its
complement, and ``reddit_composite.py`` routes between the two. Use RSS for
freshness; use the archive for metrics, threading and media.

What the feed does NOT carry (measured, not assumed)
----------------------------------------------------
1. **No ``score`` / ``num_comments`` / ``upvote_ratio``.** Posts are emitted with
   ``score = 0`` and the marker ``_metrics_known: False`` so a consumer that
   ranks by score degrades to recency instead of crashing on ``None``. The
   composite backfills real numbers from the archive when the archive is healthy.
2. **No ``over_18`` / spoiler / stickied flags.** All are emitted ``False`` with
   the same ``_metrics_known`` marker, so do not filter on them for an RSS post.
3. **Comments are flat.** Entries carry no parent id, so the tree is returned as
   one level of ``t1`` children. Bodies, authors and timestamps are exact.
4. **Media is partial.** Direct image links, imgur and other external
   hosts resolve normally (same helpers as the archive path); native
   ``v.redd.it`` video and reddit galleries carry no manifest in the feed and
   are skipped. ``media_listing`` stamps ``degraded: true`` when it answers.
5. **25 entries per feed** unless ``limit`` is honoured by the upstream; there is
   no pagination cursor, so a listing is a single page.

The rate limit is the real constraint
-------------------------------------
Measured 2026-09-18: **exactly one request per
60-second window per IP**, with the window boundary published in the
``x-ratelimit-reset`` header on both 200 and 429 responses. A second request in
the same window is a hard 429 that returns no data and does not extend the
window. That budget is shared by every client of this gateway, so the limiter
below is process-global, strictly FIFO, and pinned to the header rather than a
guessed interval:

  * one in-flight request at a time (the lock is held across the HTTP call),
  * identical concurrent URLs are coalesced into a single fetch,
  * a short response cache absorbs repeat polls (``REDDIT_RSS_CACHE_TTL``),
  * a caller that would wait longer than ``REDDIT_RSS_MAX_WAIT`` gets a stale
    cache entry if one exists, otherwise a ``throttled`` result — it never
    blocks an API worker indefinitely.

NOTE: the limiter is per-process. The gateway runs a single uvicorn process
(no ``--workers``); if that ever changes, this must move to a shared store or
each worker will burn the others' budget on 429s.

A 404 proves nothing (measured 2026-11-29)
------------------------------------------
Every feed answered ``404`` with the same Atom ``<title>Not Found</title>`` body:
live subreddits (r/worldnews, r/MachineLearning), banned, private (r/lounge)
and nonexistent ones, the front page and ``search.rss``. So a 404 is
``retry_later``, never ``terminal``:
only the archive's ``subreddit_verdict`` may call a subreddit gone. After
``REDDIT_RSS_DARK_AFTER`` 404s from distinct feeds with no 200 between them the
feed is treated as not serving for ``REDDIT_RSS_DARK_SECONDS``: calls answer
``retry_later`` at once instead of queueing for a slot, and the first call
after the period probes it again.
"""

import asyncio
import html as html_mod
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from xml.etree import ElementTree

import httpx

from gateway.adapters.base import AdapterConfig, BaseAdapter, ProviderError
from gateway.models.models import SearchRequestModel, SearchResult
from gateway.util.reddit_media import (
    LinkResolver,
    build_post,
    extract_post_media,
    gallerydl_available,
    link_resolver,
)

logger = logging.getLogger(__name__)

_ATOM = "{http://www.w3.org/2005/Atom}"
_MEDIA = "{http://search.yahoo.com/mrss/}"

_THUMB_PLACEHOLDERS = {"self", "default", "nsfw", "spoiler", "image", ""}

# Sorts Reddit publishes as a feed. `best` is the logged-in front page; for a
# subreddit feed it is the same listing as `hot`.
_FEED_SORTS = {
    "hot": "hot",
    "best": "hot",
    "new": "new",
    "rising": "rising",
    "top": "top",
    "controversial": "controversial",
}
_WINDOWED_SORTS = ("top", "controversial")
_TIME_FILTERS = ("hour", "day", "week", "month", "year", "all")

_TAG_RE = re.compile(r"<[^>]+>")
_MD_RE = re.compile(r'<div class="md">(.*?)</div>\s*<!-- SC_ON -->', re.S)
_ANCHOR_RE = re.compile(r'<a href="([^"]+)"[^>]*>\s*\[(link|comments)\]\s*</a>', re.S)


def _envint(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, str(default)))
    except (TypeError, ValueError):
        return default


def _envfloat(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, str(default)))
    except (TypeError, ValueError):
        return default


def _envbool(key: str, default: bool) -> bool:
    return os.environ.get(key, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _iso_to_epoch(value: Optional[str]) -> int:
    """Atom timestamps are RFC 3339; Python <3.11 rejects the trailing ``Z``."""
    if not value:
        return 0
    raw = value.strip().replace("Z", "+00:00")
    try:
        from datetime import datetime

        return int(datetime.fromisoformat(raw).timestamp())
    except ValueError:
        logger.debug("reddit-rss: undecodable timestamp %r", value)
        return 0


def _strip_html(fragment: str) -> str:
    """HTML fragment -> readable text, preserving paragraph breaks."""
    if not fragment:
        return ""
    text = re.sub(r"</p>\s*<p>", "\n\n", fragment)
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = _TAG_RE.sub("", text)
    text = html_mod.unescape(text)
    return re.sub(r"[ \t]+", " ", text).strip()


# --------------------------------------------------------------- rate limiter
class RedditRssRateLimiter:
    """Process-global gate in front of reddit.com's 1-request-per-60s-window cap.

    The lock is intentionally held across the HTTP call: the budget allows no
    concurrency at all, so serializing here is both the throttle and the queue.
    Waiters are served in ``asyncio.Lock`` order (FIFO), and each caller carries
    its own deadline so a queued request fails fast instead of pinning a worker.
    """

    def __init__(self, interval: float, margin: float = 2.0):
        self.interval = interval
        self.margin = margin
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0  # monotonic
        self._waiting = 0
        self.throttle_events = 0
        self.total_wait_seconds = 0.0

    def seconds_until_open(self) -> float:
        return max(0.0, self._next_allowed - time.monotonic())

    def queue_depth(self) -> int:
        return self._waiting

    async def acquire(self, max_wait: float) -> bool:
        """Reserve the next slot. Returns False if it cannot be had in ``max_wait``.

        On success the caller owns the limiter and MUST call :meth:`release`.
        """
        deadline = time.monotonic() + max(0.0, max_wait)
        self._waiting += 1
        started = time.monotonic()
        try:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                return False
            try:
                await asyncio.wait_for(self._lock.acquire(), timeout=timeout)
            except (asyncio.TimeoutError, TimeoutError):
                self.throttle_events += 1
                logger.info(
                    "reddit-rss: giving up the queue after %.1fs (max_wait=%.1fs, depth=%d)",
                    time.monotonic() - started, max_wait, self._waiting,
                )
                return False

            wait = self.seconds_until_open()
            if wait > 0:
                if time.monotonic() + wait > deadline:
                    self._lock.release()
                    self.throttle_events += 1
                    logger.info(
                        "reddit-rss: slot opens in %.1fs, past this caller's %.1fs budget",
                        wait, max_wait,
                    )
                    return False
                logger.info("reddit-rss: waiting %.1fs for the next 60s window", wait)
                await asyncio.sleep(wait)
            # Provisional reservation; overwritten by observe() with the real
            # window boundary once the response headers come back.
            self._next_allowed = time.monotonic() + self.interval
            self.total_wait_seconds += time.monotonic() - started
            return True
        finally:
            self._waiting -= 1

    def observe(self, response: Optional[httpx.Response]) -> None:
        """Pin the next slot to the window boundary Reddit just published."""
        if response is None:
            return
        raw = response.headers.get("x-ratelimit-reset") or response.headers.get("retry-after")
        if raw is None:
            return
        try:
            reset = float(raw)
        except (TypeError, ValueError):
            return
        # Header is seconds until the current window ends; clamp so a bogus value
        # can neither stall us for an hour nor let us hammer the upstream.
        reset = max(0.0, min(reset, 300.0))
        self._next_allowed = time.monotonic() + reset + self.margin

    def release(self) -> None:
        if self._lock.locked():
            self._lock.release()


class RedditRssAdapter(BaseAdapter):
    """Reddit data sourced from reddit.com's anonymous Atom feeds."""

    name = "reddit"
    base_url = "https://www.reddit.com"

    def __init__(self, user_agent: Optional[str] = None, config: Optional[AdapterConfig] = None):
        timeout = _envfloat("REDDIT_RSS_TIMEOUT", 20.0)
        super().__init__(config or AdapterConfig(name=self.name, timeout=timeout))
        self.base = os.environ.get("REDDIT_RSS_BASE_URL", self.base_url).rstrip("/")
        self.user_agent = user_agent or os.environ.get(
            "REDDIT_RSS_USER_AGENT", "search-gateway/1.0 (+reddit-rss)"
        )
        self._timeout = timeout
        self._max_wait = _envfloat("REDDIT_RSS_MAX_WAIT", 90.0)
        self._cache_ttl = _envfloat("REDDIT_RSS_CACHE_TTL", 600.0)
        self._stale_ttl = _envfloat("REDDIT_RSS_STALE_TTL", 3600.0)
        self._cache_max = max(16, _envint("REDDIT_RSS_CACHE_ENTRIES", 512))
        self._comment_cap = max(1, _envint("REDDIT_RSS_COMMENT_LIMIT_CAP", 2000))

        self._limiter = RedditRssRateLimiter(
            interval=_envfloat("REDDIT_RSS_MIN_INTERVAL", 60.0)
        )
        # url -> (fetched_at_wall, body). Kept in-process and deliberately small:
        # the SQLite response cache in the router is keyed by request shape, this
        # one is keyed by upstream URL and exists to protect the 1/min budget.
        self._cache: Dict[str, Tuple[float, str]] = {}
        self._inflight: Dict[str, asyncio.Future] = {}

        self._links: Optional[LinkResolver] = None
        self.enable_gallerydl = _envbool("REDDIT_ENABLE_GALLERYDL", True) and gallerydl_available()

        self.requests_made = 0
        self.rate_limited = 0
        self.cache_hits = 0
        self.not_found = 0
        # "Not serving" state: distinct feeds that 404'd since the last 200.
        self._dark_after = max(1, _envint("REDDIT_RSS_DARK_AFTER", 5))
        self._dark_seconds = _envfloat("REDDIT_RSS_DARK_SECONDS", 1800.0)
        self._404_streak: set = set()
        self._dark_until = 0.0
        self._last_ok_at: Optional[float] = None

        logger.info(
            "RedditRssAdapter ready: base=%s interval=%.0fs max_wait=%.0fs cache_ttl=%.0fs "
            "stale_ttl=%.0fs gallerydl=%s",
            self.base, self._limiter.interval, self._max_wait, self._cache_ttl,
            self._stale_ttl, self.enable_gallerydl,
        )

    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:social", "fetch:subreddit", "fetch:post", "fetch:media"],
            "filters_supported": ["subreddit", "author", "time", "sort"],
            "options_supported": ["max_results"],
        }

    def _link_resolver(self) -> Optional[LinkResolver]:
        if self._links is None:
            self._links = link_resolver(self.user_agent)
        return self._links

    # ------------------------------------------------------------------ HTTP
    def _cache_lookup(self, url: str) -> Tuple[Optional[str], float]:
        """Return ``(body, age_seconds)``; body is None when nothing usable is held."""
        hit = self._cache.get(url)
        if not hit:
            return None, 0.0
        age = time.time() - hit[0]
        if age > self._stale_ttl:
            self._cache.pop(url, None)
            return None, 0.0
        return hit[1], age

    def _cache_store(self, url: str, body: str) -> None:
        if len(self._cache) >= self._cache_max:
            oldest = min(self._cache.items(), key=lambda kv: kv[1][0])[0]
            self._cache.pop(oldest, None)
        self._cache[url] = (time.time(), body)

    # ------------------------------------------------------- "not serving" state
    def dark_for_seconds(self) -> float:
        """Seconds left in which the feed is treated as not serving (0 when serving)."""
        return max(0.0, self._dark_until - time.monotonic())

    def _note_served(self) -> None:
        if self._dark_until or self._404_streak:
            logger.info("reddit-rss: feed is serving again after %d feeds answered 404", len(self._404_streak))
        self._404_streak.clear()
        self._dark_until = 0.0
        self._last_ok_at = time.time()

    def _note_404(self, url: str) -> str:
        self.not_found += 1
        # Feeds of one subreddit are one witness, whatever the sort.
        path = urlparse(url).path.lower()
        feed = path.split("/")[2] if path.startswith("/r/") and path.count("/") >= 2 else path
        self._404_streak.add(feed)
        logger.info("reddit-rss: %s -> HTTP 404 (%d different feeds in a row; a 404 proves nothing)",
                    url, len(self._404_streak))
        if len(self._404_streak) >= self._dark_after:
            self._dark_until = time.monotonic() + self._dark_seconds
            logger.warning(
                "reddit-rss: %d different feeds answered 404 with no 200 between them; treating the "
                "feed as not serving for %.0fs (last 200: %s)",
                len(self._404_streak), self._dark_seconds,
                f"{time.time() - self._last_ok_at:.0f}s ago" if self._last_ok_at else "never, since start",
            )
        return ("HTTP 404 from reddit's feed, which it also answers for live subreddits "
                "(measured 2026-11-29), so it does not show the subreddit is gone")

    async def _fetch(self, url: str, max_wait: Optional[float] = None) -> Tuple[str, Any]:
        """GET a feed. Returns ``(kind, body)``.

        ``ok``        — body is the feed XML (possibly served from the short cache).
        ``throttled``   — the 1/min budget could not be had inside the caller's
                          budget and no cached copy exists; retryable, not a
                          failure of the upstream.
        ``retry_later`` — 404, or the feed is not serving (see the module
                          docstring): Reddit is reachable but said nothing usable.
        ``transient``   — transport error, 403, 5xx or an interstitial.
        """
        body, age = self._cache_lookup(url)
        if body is not None and age <= self._cache_ttl:
            self.cache_hits += 1
            logger.debug("reddit-rss: cache hit (%.0fs old) %s", age, url)
            return "ok", body

        dark_for = self.dark_for_seconds()
        if dark_for > 0:
            if body is not None:
                logger.info("reddit-rss: feed not serving, serving cached copy %.0fs old for %s", age, url)
                return "ok", body
            logger.debug("reddit-rss: feed not serving (%.0fs left), not requesting %s", dark_for, url)
            return "retry_later", (
                f"reddit's feed is not serving (404 for {len(self._404_streak)} different feeds in a row); "
                f"next probe in {dark_for:.0f}s")

        # Coalesce concurrent identical fetches — with a 1/min budget, two
        # clients asking for the same subreddit must never cost two windows.
        existing = self._inflight.get(url)
        if existing is not None:
            logger.debug("reddit-rss: joining in-flight fetch for %s", url)
            try:
                return await asyncio.shield(existing)
            except Exception as e:  # the owner's failure is reported to it, not us
                logger.debug("reddit-rss: coalesced wait failed: %s", e)
                return "transient", f"coalesced fetch failed: {type(e).__name__}"

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._inflight[url] = future
        try:
            result = await self._fetch_uncoalesced(url, max_wait)
            if not future.done():
                future.set_result(result)
            return result
        except Exception as e:
            if not future.done():
                future.set_exception(e)
            raise
        finally:
            self._inflight.pop(url, None)

    async def _fetch_uncoalesced(self, url: str, max_wait: Optional[float]) -> Tuple[str, Any]:
        budget = self._max_wait if max_wait is None else max_wait
        started = time.monotonic()
        if not await self._limiter.acquire(budget):
            self.rate_limited += 1
            body, age = self._cache_lookup(url)
            if body is not None:
                logger.info(
                    "reddit-rss: budget exhausted, serving cached copy %.0fs old for %s", age, url
                )
                return "ok", body
            logger.warning(
                "reddit-rss: no slot within %.0fs and no cached copy for %s "
                "(next window in %.0fs, queue=%d)",
                budget, url, self._limiter.seconds_until_open(), self._limiter.queue_depth(),
            )
            return "throttled", (
                f"reddit RSS allows 1 request/60s per IP; no slot within {budget:.0f}s "
                f"(next in ~{self._limiter.seconds_until_open():.0f}s)"
            )

        if self.dark_for_seconds() > 0:
            # The feed went dark while this caller queued for the slot.
            self._limiter.release()
            return "retry_later", (f"reddit's feed is not serving; next probe in "
                                   f"{self.dark_for_seconds():.0f}s")

        response: Optional[httpx.Response] = None
        try:
            self.requests_made += 1
            async with httpx.AsyncClient(
                timeout=self._timeout,
                # User-Agent only. Measured 2026-09-18: sending an explicit
                # `Accept: application/atom+xml…` makes Reddit's WAF answer 403
                # with an HTML page, while the default `*/*` is served normally.
                headers={"User-Agent": self.user_agent},
                follow_redirects=True,
            ) as client:
                response = await client.get(url)
        except Exception as e:
            logger.warning("reddit-rss: %s failed: %s: %s", url, type(e).__name__, str(e)[:160])
            return "transient", f"{type(e).__name__}: {str(e)[:160]}"
        finally:
            self._limiter.observe(response)
            self._limiter.release()

        waited = time.monotonic() - started
        status = response.status_code
        if status == 200:
            text = response.text
            if "<feed" not in text[:400]:
                # Reddit answers a block/interstitial with 200 + HTML. Treat it as
                # transient: it is an egress problem, not a missing subreddit.
                logger.warning("reddit-rss: %s returned a non-feed 200 body (%d bytes)", url, len(text))
                return "transient", "reddit returned an interstitial instead of a feed"
            self._cache_store(url, text)
            self._note_served()
            logger.info(
                "reddit-rss: 200 %s (%d bytes, waited %.1fs, next window in %.0fs)",
                url, len(text), waited, self._limiter.seconds_until_open(),
            )
            return "ok", text

        if status == 429:
            self.rate_limited += 1
            body, age = self._cache_lookup(url)
            logger.warning(
                "reddit-rss: 429 for %s (reset in %ss); %s",
                url, response.headers.get("x-ratelimit-reset", "?"),
                f"serving cached copy {age:.0f}s old" if body is not None else "nothing cached",
            )
            if body is not None:
                return "ok", body
            return "throttled", "reddit rate limit (429)"

        if status == 404:
            return "retry_later", self._note_404(url)

        if status == 403:
            # Reddit uses 403 for BOTH a private/quarantined subreddit and a WAF
            # block, and the two are not reliably distinguishable from the body.
            # Transient is the safe reading: a WAF block must never make the
            # gateway declare a live subreddit dead. The archive backend is
            # authoritative about what actually exists.
            logger.warning("reddit-rss: %s -> HTTP 403 (private/quarantined, or blocked)", url)
            return "transient", "HTTP 403 (private/quarantined, or blocked by Reddit)"

        logger.warning("reddit-rss: %s -> HTTP %d", url, status)
        return "transient", f"HTTP {status}"

    # ------------------------------------------------------------- parsing
    @staticmethod
    def _clean_thumb(value: Optional[str]) -> Optional[str]:
        if not isinstance(value, str):
            return None
        return value if value.lower() not in _THUMB_PLACEHOLDERS and value.startswith("http") else None

    @staticmethod
    def _entries(feed_xml: str) -> List[ElementTree.Element]:
        root = ElementTree.fromstring(feed_xml)
        return root.findall(f"{_ATOM}entry")

    @staticmethod
    def _entry_text(entry: ElementTree.Element, tag: str) -> str:
        el = entry.find(f"{_ATOM}{tag}")
        return (el.text or "") if el is not None else ""

    @classmethod
    def _entry_common(cls, entry: ElementTree.Element) -> Dict[str, Any]:
        fullname = cls._entry_text(entry, "id").strip()
        kind, _, ident = fullname.partition("_")
        author_el = entry.find(f"{_ATOM}author/{_ATOM}name")
        author = (author_el.text or "").strip() if author_el is not None else ""
        if author.startswith("/u/"):
            author = author[3:]
        cat = entry.find(f"{_ATOM}category")
        link = entry.find(f"{_ATOM}link")
        thumb = entry.find(f"{_MEDIA}thumbnail")
        created = _iso_to_epoch(cls._entry_text(entry, "published")) or _iso_to_epoch(
            cls._entry_text(entry, "updated")
        )
        content_el = entry.find(f"{_ATOM}content")
        content = html_mod.unescape(content_el.text or "") if content_el is not None else ""
        return {
            "kind": kind,
            "id": ident,
            "fullname": fullname,
            "author": author or "[deleted]",
            "subreddit": (cat.get("term") if cat is not None else None) or None,
            "href": (link.get("href") if link is not None else "") or "",
            "thumbnail": cls._clean_thumb(thumb.get("url") if thumb is not None else None),
            "created_utc": created,
            "title": cls._entry_text(entry, "title").strip(),
            "content": content,
        }

    def _post_from_entry(self, entry: ElementTree.Element, subreddit: Optional[str]) -> Optional[Dict[str, Any]]:
        """Build a ``t3``-shaped post from one Atom entry.

        The key set matches ``reddit_arctic._normalize_post`` exactly so downstream
        consumers cannot tell the two apart structurally — only by the explicit
        ``_metrics_known: False`` marker on the fields RSS cannot provide.
        """
        e = self._entry_common(entry)
        if e["kind"] != "t3" or not e["id"]:
            return None

        anchors = dict((role, href) for href, role in _ANCHOR_RE.findall(e["content"]))
        permalink_url = anchors.get("comments") or e["href"]
        permalink = urlparse(permalink_url).path or ""
        outbound = anchors.get("link") or permalink_url
        is_self = outbound.rstrip("/") == permalink_url.rstrip("/")
        url = permalink_url if is_self else outbound

        md = _MD_RE.search(e["content"])
        selftext = _strip_html(md.group(1)) if (md and is_self) else ""
        sub = e["subreddit"] or subreddit

        return {
            "id": e["id"],
            "name": e["fullname"],
            "title": html_mod.unescape(e["title"]),
            "author": e["author"],
            "subreddit": sub,
            "subreddit_name_prefixed": f"r/{sub}" if sub else None,
            "permalink": permalink,
            "url": url,
            "url_overridden_by_dest": url,
            "domain": (urlparse(url).netloc or "").lower(),
            # Unknown over RSS. Zeros (not nulls) keep arithmetic consumers alive;
            # `_metrics_known` is the honest signal, and the composite backfills
            # real values from the archive when the archive is healthy.
            "score": 0,
            "ups": 0,
            "num_comments": 0,
            "created_utc": e["created_utc"],
            "created": e["created_utc"],
            "over_18": False,
            "spoiler": False,
            "stickied": False,
            "locked": False,
            "is_self": is_self,
            "is_gallery": "/gallery/" in url,
            "is_video": "v.redd.it" in url,
            "link_flair_text": None,
            "thumbnail": e["thumbnail"],
            "distinguished": None,
            "post_hint": None,
            "selftext": selftext,
            "_source": "rss",
            "_metrics_known": False,
        }

    def _comment_from_entry(self, entry: ElementTree.Element, subreddit: Optional[str],
                            post_id: str) -> Optional[Dict[str, Any]]:
        e = self._entry_common(entry)
        if e["kind"] != "t1" or not e["id"]:
            return None
        md = _MD_RE.search(e["content"])
        body = _strip_html(md.group(1)) if md else _strip_html(e["content"])
        return {
            "id": e["id"],
            "name": e["fullname"],
            # RSS carries no parent id, so every comment is reported as a direct
            # child of the post. Consumers that render a tree get one flat level.
            "parent_id": f"t3_{post_id}",
            "link_id": f"t3_{post_id}",
            "subreddit": e["subreddit"] or subreddit,
            "author": e["author"],
            "body": body,
            "score": 0,
            "ups": 0,
            "created_utc": e["created_utc"],
            "created": e["created_utc"],
            "depth": 0,
            "distinguished": None,
            "stickied": False,
            "permalink": urlparse(e["href"]).path or "",
            "replies": "",
            "_source": "rss",
            "_metrics_known": False,
        }

    # ------------------------------------------------------------- URL building
    def _listing_url(self, subreddit: str, sort: str, time_filter: Optional[str],
                     limit: int) -> Tuple[str, str]:
        """Return ``(url, effective_sort)``."""
        sort = (sort or "hot").lower()
        if ":" in sort:
            sort, _, embedded = sort.partition(":")
            time_filter = time_filter or embedded or None
        feed = _FEED_SORTS.get(sort, "hot")
        url = f"{self.base}/r/{subreddit}/{feed}/.rss?limit={max(1, min(int(limit or 25), 100))}"
        if feed in _WINDOWED_SORTS:
            tf = (time_filter or "day").lower()
            url += f"&t={tf if tf in _TIME_FILTERS else 'day'}"
        return url, feed

    # ------------------------------------------------------- raw passthrough
    async def listing_raw(self, subreddit: str, sort: str = "hot",
                          time_filter: Optional[str] = None, limit: int = 100,
                          max_wait: Optional[float] = None) -> Tuple[str, Any]:
        limit = max(1, min(int(limit or 100), 100))
        url, feed = self._listing_url(subreddit, sort, time_filter, limit)
        kind, body = await self._fetch(url, max_wait=max_wait)
        if kind != "ok":
            return kind, body

        try:
            entries = self._entries(body)
        except ElementTree.ParseError as e:
            logger.warning("reddit-rss: unparseable listing feed for r/%s: %s", subreddit, e)
            return "transient", f"malformed feed: {e}"

        children = []
        for entry in entries:
            post = self._post_from_entry(entry, subreddit)
            if post:
                children.append({"kind": "t3", "data": post})
        children = children[:limit]
        logger.info(
            "reddit-rss: r/%s %s -> %d posts (newest %ss old)",
            subreddit, feed, len(children),
            int(time.time() - children[0]["data"]["created_utc"]) if children else "n/a",
        )
        return "ok", {
            "kind": "Listing",
            "data": {
                "after": children[-1]["data"]["name"] if children else None,
                "before": None,
                "dist": len(children),
                "modhash": None,
                "geo_filter": None,
                "children": children,
            },
        }

    async def comments_raw(self, subreddit: str, post_id: str, limit: int = 500,
                           depth: int = 5, sort: str = "top",
                           max_wait: Optional[float] = None) -> Tuple[str, Any]:
        limit = max(1, min(int(limit or 500), self._comment_cap))
        url = f"{self.base}/r/{subreddit}/comments/{post_id}/.rss?limit={min(limit, 100)}"
        kind, body = await self._fetch(url, max_wait=max_wait)
        if kind != "ok":
            return kind, body

        try:
            entries = self._entries(body)
        except ElementTree.ParseError as e:
            logger.warning("reddit-rss: unparseable comments feed for %s: %s", post_id, e)
            return "transient", f"malformed feed: {e}"

        post: Optional[Dict[str, Any]] = None
        comments: List[Dict[str, Any]] = []
        for entry in entries:
            if post is None:
                candidate = self._post_from_entry(entry, subreddit)
                if candidate and candidate["id"] == post_id:
                    post = candidate
                    continue
            c = self._comment_from_entry(entry, subreddit, post_id)
            if c:
                comments.append(c)

        if post is None:
            # The feed exists but carries no t3 entry for this id — the post was
            # removed, or the id belongs to another subreddit.
            logger.info("reddit-rss: comments feed for %s carried no post entry", post_id)
            return "terminal", "not_found (404)"

        comments = self._sort_comments(comments, sort)[:limit]
        post["num_comments"] = len(comments)  # a floor, not Reddit's counter
        return "ok", [
            {"kind": "Listing",
             "data": {"children": [{"kind": "t3", "data": post}], "after": None, "before": None}},
            {"kind": "Listing",
             "data": {"children": [{"kind": "t1", "data": c} for c in comments],
                      "after": None, "before": None}},
        ]

    @staticmethod
    def _sort_comments(nodes: List[Dict[str, Any]], sort: str) -> List[Dict[str, Any]]:
        """Only time-based orders are honest here — RSS carries no scores."""
        s = (sort or "top").lower()
        if s in ("old", "qa"):
            return sorted(nodes, key=lambda c: c.get("created_utc") or 0)
        # new / top / best / controversial all collapse to newest-first.
        return sorted(nodes, key=lambda c: c.get("created_utc") or 0, reverse=True)

    # ---------------------------------------------------------- media listing
    async def media_listing(self, subreddit: str, sort: str = "hot",
                            time_filter: Optional[str] = None, limit: int = 100,
                            max_wait: Optional[float] = None) -> Dict[str, Any]:
        """Best-effort media page. Degraded by design — see the module docstring.

        Native ``v.redd.it`` video and reddit galleries carry no manifest in the
        feed, so those posts are dropped rather than returned empty-handed.
        """
        limit = max(1, int(limit or 100))
        kind, payload = await self.listing_raw(subreddit, sort, time_filter, 100, max_wait=max_wait)
        # The feed never says a subreddit is gone (a 404 proves nothing), so no
        # answer here is `subreddit_unavailable`.
        if kind == "throttled":
            return {"subreddit": subreddit, "sort": sort, "error": "rate_limited",
                    "reason": payload, "posts": [], "_throttled": True,
                    "retry_after": self.retry_after_seconds()}
        if kind != "ok":
            failure: Dict[str, Any] = {"subreddit": subreddit, "sort": sort, "error": "upstream_unavailable",
                                       "reason": payload, "posts": [], "_transient": True}
            if kind == "retry_later":
                failure["_retry_later"] = True
            return failure

        links = self._link_resolver()
        posts_in = [c["data"] for c in payload["data"]["children"]]
        out: List[Dict[str, Any]] = []
        sem = asyncio.Semaphore(max(1, _envint("REDDIT_RSS_MEDIA_CONCURRENCY", 8)))
        item_timeout = _envfloat("REDDIT_RSS_MEDIA_ITEM_TIMEOUT", 12.0)

        async def resolve(p: Dict[str, Any]):
            async with sem:
                try:
                    return p, await asyncio.wait_for(
                        extract_post_media(p, links, self.enable_gallerydl), timeout=item_timeout
                    )
                except asyncio.TimeoutError:
                    logger.info("reddit-rss media: post %s timed out after %.0fs", p.get("id"), item_timeout)
                    return p, []

        for p, media in await asyncio.gather(*[resolve(p) for p in posts_in]):
            if media:
                out.append(build_post(p, media))
            if len(out) >= limit:
                break

        logger.info("reddit-rss media: r/%s -> %d/%d posts carried resolvable media",
                    subreddit, len(out), len(posts_in))
        return {
            "subreddit": subreddit,
            "sort": sort,
            "fetched_at": int(time.time()),
            "source": "rss",
            "degraded": True,
            "posts": out[:limit],
        }

    # ------------------------------------------------------------------ search
    async def search(self, req: SearchRequestModel, max_wait: Optional[float] = None) -> List[SearchResult]:
        """Keyword search, including the Reddit-wide search the archive cannot do."""
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        subreddit = author = None
        if req.filters:
            subreddit = getattr(req.filters, "subreddit", None)
            author = getattr(req.filters, "author", None)

        query = (req.query or "").strip()
        if author and not query:
            url = f"{self.base}/user/{author}/submitted/.rss?limit={max_results}"
        else:
            terms = query
            if author:
                terms = f"{terms} author:{author}".strip()
            if not terms:
                raise ProviderError(400, "reddit search requires a query, an author, or both", self.name)
            from urllib.parse import quote_plus

            if subreddit:
                url = (f"{self.base}/r/{subreddit}/search.rss?q={quote_plus(terms)}"
                       f"&restrict_sr=1&sort=new&limit={max_results}")
            else:
                url = f"{self.base}/search.rss?q={quote_plus(terms)}&sort=new&limit={max_results}"

        kind, body = await self._fetch(url, max_wait=max_wait)
        if kind != "ok":
            raise ProviderError(503, f"reddit RSS search unavailable: {body}", self.name)

        try:
            entries = self._entries(body)
        except ElementTree.ParseError as e:
            raise ProviderError(503, f"reddit RSS search returned a malformed feed: {e}", self.name)

        out: List[SearchResult] = []
        for entry in entries:
            # Reddit mixes subreddit (t5) hits into search feeds; keep posts only.
            post = self._post_from_entry(entry, subreddit)
            if not post:
                continue
            permalink = post["permalink"]
            url_abs = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink
            ext = post["url"]
            out.append(SearchResult(
                url=url_abs,
                title=post["title"],
                snippet=(post["selftext"] or "")[:500] or (f"Link: {ext}" if ext else ""),
                result_type="text" if post["is_self"] else "link",
                source="Reddit",
                rights={"cache_ok": True, "display_ok": True, "tos_version": "reddit-rss"},
                provider_meta={
                    "subreddit": post["subreddit"],
                    "author": post["author"],
                    "score": None,          # honestly unknown over RSS
                    "num_comments": None,
                    "created_utc": post["created_utc"],
                    "url": ext,
                    "metrics_known": False,
                },
            ))
            if len(out) >= max_results:
                break
        return out

    # ------------------------------------------------------------------ health
    def retry_after_seconds(self) -> int:
        """Seconds until the next request slot — the honest ``Retry-After`` value."""
        return int(self._limiter.seconds_until_open() + 1)

    def health(self) -> Dict[str, Any]:
        return {
            "backend": "rss",
            "requests_made": self.requests_made,
            "cache_hits": self.cache_hits,
            "rate_limited": self.rate_limited,
            "throttle_events": self._limiter.throttle_events,
            "next_slot_in_seconds": round(self._limiter.seconds_until_open(), 1),
            "queue_depth": self._limiter.queue_depth(),
            "cached_feeds": len(self._cache),
            "interval_seconds": self._limiter.interval,
            "not_found": self.not_found,
            "not_found_streak": len(self._404_streak),
            "not_serving_for_seconds": round(self.dark_for_seconds(), 1),
            "last_ok_seconds_ago": round(time.time() - self._last_ok_at, 1) if self._last_ok_at else None,
        }

    async def close(self):
        if self._links is not None:
            await self._links.aclose()
        await super().close()
