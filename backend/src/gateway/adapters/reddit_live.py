"""
Live Reddit metrics from logged-out www.reddit.com, read through one long-lived
headless Chromium session.

Why this exists
---------------
The archive (Arctic Shift, ``reddit_arctic.py``) records each post about 25
seconds after it is created, when its score is 1 and it has no comments, and
fetches it once more about 36 hours later. Measured 2026-10-21 on r/worldnews,
r/technology, r/singularity and r/science: posts under 36h old have a median
archive score of 1 (about 95% at <= 1), and after the second fetch the archive
is within a few percent of live. A news feed ranks posts during exactly the
window in which the archive's numbers are placeholders, and the archive cannot
rank ``hot`` at all.

Logged-out www.reddit.com serves live scores, comment counts and Reddit's own
ranking. The site needs a browser with JavaScript, so it is read in Chromium.

What is read
------------
The HTML partials the site fetches while a reader scrolls, requested from inside
an already-loaded reddit.com page, so they carry the page's own cookies:

* listing   ``/svc/shreddit/community-more-posts/<sort>/?name=<sub>&feedLength=<n>[&t=<T>][&after=<cursor>]``
  returns about 25 ``<shreddit-post>`` elements with ``score``,
  ``comment-count``, ``upvote-ratio`` and ``created-timestamp``.
* comments  ``/svc/shreddit/comments/r/<sub>/t3_<id>?render-mode=partial``
  returns the post's top 25 ``<shreddit-comment>`` elements with id, parent,
  depth, score and body.

Request budget
--------------
Every response carries ``x-ratelimit-used`` / ``-remaining`` / ``-reset``.
Measured 2026-10-21: 225 requests per session per fixed, clock-aligned
10-minute window; request 226 is a 429 that clears at the window boundary. The
session reads those headers and refuses work it cannot afford rather than
spending a 429. Listings may draw the budget down to
``REDDIT_LIVE_LISTING_RESERVE``; comments, which are per-post and unbounded in
volume, stop at ``REDDIT_LIVE_COMMENT_RESERVE`` so they can never starve the
listings that ranking depends on. The gateway's measured Reddit load (about 430
listings and 2,800 comment fetches a day, at most 115 in any 10 minutes) fits
one session's budget, so sessions are never rotated to get around the limit.

Egress
------
Direct only: the session does not use the optional VPN route.

Failure modes
-------------
Nothing here raises to the caller: every outcome is a ``(kind, value)`` pair so
the composite can fall back to the archive.

* ``throttled`` - a 429, or the budget refused the request before sending it.
* ``blocked``   - Reddit's network-security block page; the session backs off
  on an escalating ladder (15m, 30m, 60m) and resets on the next success.
* ``transient`` - timeouts, a browser that died, a page that did not load. The
  session is torn down and relaunched on the next request.
* ``empty``     - a 200 listing with no posts. A quiet, private or nonexistent
  subreddit looks identical to a page that did not load fully, so only the archive
  path can tell them apart; see ``RedditLiveAdapter.note_suspect_empty``.
* ``markup``    - posts were found but none carried a score: Reddit changed the
  page. Counted in ``health()`` so the breakage is visible.
"""

import asyncio
import logging
import math
import os
import re
import time
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE = "https://www.reddit.com"

# Listing sorts the partial accepts; `best` is the logged-out alias of hot.
_SORTS = {"hot": "hot", "best": "hot", "new": "new", "top": "top",
          "rising": "rising", "controversial": "controversial"}
_TIME_FILTERS = {"hour": "HOUR", "day": "DAY", "week": "WEEK", "month": "MONTH",
                 "year": "YEAR", "all": "ALL"}
_WINDOWED_SORTS = ("top", "controversial")

_BLOCK_MARKER = "blocked by network security"
_BLOCK_LADDER_S = (900, 1800, 3600)

# Runs inside the reddit.com page: a same-origin fetch that returns the body
# plus only the headers the budget needs.
_FETCH_JS = """
async (url) => {
  const r = await fetch(url, {credentials: 'include'});
  const headers = {};
  r.headers.forEach((v, k) => { if (/^x-ratelimit-|^retry-after$/i.test(k)) headers[k.toLowerCase()] = v; });
  return {status: r.status, text: await r.text(), headers};
}
"""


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


def _log(level: int, msg: str, **fields: Any) -> None:
    logger.log(level, msg, extra={"extra_fields": {"component": "reddit_live", **fields}})


# ---------------------------------------------------------------- parsing
_TZ_COMPACT = re.compile(r"([+-]\d{2})(\d{2})$")


def iso_to_epoch(value: Optional[str]) -> Optional[int]:
    """``2026-10-21T09:19:49.722000+0000`` -> epoch seconds, or None."""
    if not value:
        return None
    text = _TZ_COMPACT.sub(r"\1:\2", value.strip()).replace("Z", "+00:00")
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except ValueError:
        return None


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> Optional[float]:
    try:
        f = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def parse_listing(html: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Posts from a ``community-more-posts`` partial, in Reddit's order.

    Returns ``(posts, cursor)``. Promoted posts are separate
    ``<shreddit-ad-post>`` elements and are never matched. ``cursor`` is the
    ``more-posts-cursor`` attribute (base64 of the last post's fullname), the
    value the site itself sends as ``after`` for the next page.
    """
    soup = BeautifulSoup(html or "", "lxml")
    posts: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    for el in soup.find_all("shreddit-post"):
        fullname = el.get("id") or ""
        if not fullname.startswith("t3_"):
            continue
        if el.get("more-posts-cursor"):
            # The attribute is unpadded base64; the site pads it before sending
            # it back, and an unpadded cursor silently returns page one again.
            raw = el.get("more-posts-cursor").strip()
            cursor = raw + "=" * (-len(raw) % 4)
        post_type = (el.get("post-type") or "").lower()
        selftext, selftext_html = "", None
        body_el = el.find("shreddit-post-text-body")
        if body_el is not None:
            content = body_el.find(attrs={"data-post-click-location": "text-body"}) or body_el
            selftext = content.get_text("\n", strip=True)
            selftext_html = content.decode_contents().strip() or None
        flair_el = el.find("shreddit-post-flair")
        flair = flair_el.get_text(" ", strip=True) if flair_el is not None else ""
        posts.append({
            "id": fullname[3:],
            "title": el.get("post-title") or "",
            "author": el.get("author") or "[deleted]",
            "subreddit": el.get("subreddit-name") or "",
            "permalink": el.get("permalink") or "",
            "url": el.get("content-href") or "",
            "domain": el.get("domain") or "",
            "post_type": post_type,
            "score": _to_int(el.get("score")),
            "num_comments": _to_int(el.get("comment-count")),
            "upvote_ratio": _to_float(el.get("upvote-ratio")),
            "created_utc": iso_to_epoch(el.get("created-timestamp")),
            "stickied": el.has_attr("stickied"),
            "over_18": el.has_attr("nsfw"),
            "spoiler": el.has_attr("spoiler"),
            "is_gallery": el.has_attr("gallery") or post_type == "gallery",
            "is_video": post_type == "video",
            "is_self": post_type == "text",
            "flair": flair or None,
            "selftext": selftext,
            "selftext_html": selftext_html,
        })
    return posts, cursor


def parse_comments(html: str) -> List[Dict[str, Any]]:
    """Comments from a ``comments`` partial, in document order.

    Document order puts every parent before its replies, which is what lets a
    caller graft them into a tree in one pass. Replies are nested inside their
    parent's element, so a comment's own body is located by its id rather than
    by the first ``slot="comment"`` descendant (which, for a deleted comment,
    would be its first reply's body).
    """
    soup = BeautifulSoup(html or "", "lxml")
    out: List[Dict[str, Any]] = []
    for el in soup.find_all("shreddit-comment"):
        thing = el.get("thingid") or ""
        if not thing.startswith("t1_"):
            continue
        body_el = el.find(id=f"{thing}-comment-rtjson-content")
        parent = el.get("parentid") or None
        out.append({
            "id": thing[3:],
            "parent": parent if parent and parent.startswith("t1_") else None,
            "depth": _to_int(el.get("depth")) or 0,
            "score": _to_int(el.get("score")),
            "author": el.get("author") or "[deleted]",
            "created_utc": iso_to_epoch(el.get("created")),
            "permalink": el.get("permalink") or "",
            "is_submitter": el.has_attr("is-op"),
            "distinguished": "moderator" if el.has_attr("is-mod-distinguished") else None,
            "body": body_el.get_text("\n", strip=True) if body_el is not None else "",
            "body_html": body_el.decode_contents().strip() if body_el is not None else None,
        })
    return out


# ---------------------------------------------------------------- budget
class LiveBudget:
    """One session's request budget, driven by Reddit's own rate-limit headers.

    ``remaining`` is unknown (None) until the first response, and again once
    the window's reset time has passed; an unknown budget allows the request,
    because the next response re-anchors it.
    """

    def __init__(self) -> None:
        self.remaining: Optional[float] = None
        self.used: Optional[int] = None
        self.reset_at: float = 0.0
        self.throttled_until: float = 0.0
        self.in_flight = 0
        self.observed_at: float = 0.0

    def new_session(self) -> None:
        """Forget the window a closed session had used; keep any 429 back-off."""
        self.remaining = None
        self.used = None
        self.reset_at = 0.0
        self.observed_at = 0.0

    def observe(self, headers: Dict[str, str]) -> None:
        remaining = _to_float(headers.get("x-ratelimit-remaining"))
        reset = _to_float(headers.get("x-ratelimit-reset"))
        if remaining is None or reset is None:
            return
        now = time.monotonic()
        self.remaining = remaining
        self.used = _to_int((headers.get("x-ratelimit-used") or "").split(".")[0])
        self.reset_at = now + max(0.0, reset)
        self.observed_at = now

    def on_429(self, headers: Dict[str, str]) -> float:
        """Close the budget until the window resets; returns the wait in seconds."""
        wait = (_to_float(headers.get("x-ratelimit-reset"))
                or _to_float(headers.get("retry-after"))
                or 60.0)
        wait = max(1.0, min(wait, 900.0))
        self.throttled_until = time.monotonic() + wait
        self.remaining = 0.0
        self.reset_at = self.throttled_until
        return wait

    def known(self) -> bool:
        return self.remaining is not None and time.monotonic() < self.reset_at

    def allows(self, reserve: int) -> bool:
        if time.monotonic() < self.throttled_until:
            return False
        if not self.known():
            return True
        return (self.remaining or 0.0) - self.in_flight > reserve

    def seconds_until_reset(self) -> float:
        return max(0.0, self.reset_at - time.monotonic())

    def snapshot(self) -> Dict[str, Any]:
        known = self.known()
        return {
            "remaining": self.remaining if known else None,
            "used": self.used if known else None,
            "reset_in_seconds": round(self.seconds_until_reset(), 1) if known else None,
            "throttled_for_seconds": round(max(0.0, self.throttled_until - time.monotonic()), 1),
            "in_flight": self.in_flight,
        }


class _Blocked(Exception):
    pass


# ---------------------------------------------------------------- session
class RedditLiveSession:
    """One Chromium, one context, one page on reddit.com, reused for every request.

    The browser is separate from the shared extract pool
    (``headless_playwright.py``): that pool recycles its browser every 100
    contexts or 30 minutes and waits for open contexts to drain, so a
    long-lived page there would pin a retired browser. This session bounds its
    own footprint instead: it launches lazily, closes after
    ``REDDIT_LIVE_IDLE_CLOSE_S`` without traffic, and is relaunched after
    ``REDDIT_LIVE_SESSION_MAX_AGE_S`` or any browser-level failure.
    """

    def __init__(self) -> None:
        self.timeout_s = _envfloat("REDDIT_LIVE_TIMEOUT_S", 30.0)
        self.bootstrap_timeout_s = _envfloat("REDDIT_LIVE_BOOTSTRAP_TIMEOUT_S", 30.0)
        self.max_age_s = _envfloat("REDDIT_LIVE_SESSION_MAX_AGE_S", 6 * 3600.0)
        self.idle_close_s = _envfloat("REDDIT_LIVE_IDLE_CLOSE_S", 1800.0)
        self.concurrency = max(1, _envint("REDDIT_LIVE_CONCURRENCY", 3))
        # A fixed, always-busy page: bootstrapping on whatever subreddit was
        # requested would fail on an empty, private or misspelled one.
        self.bootstrap_sub = os.environ.get("REDDIT_LIVE_BOOTSTRAP_SUBREDDIT", "popular").strip() or "popular"

        self.budget = LiveBudget()
        self.stats: Counter = Counter()
        self.last_error: Optional[str] = None
        self.last_error_at: Optional[float] = None

        self._sem = asyncio.Semaphore(self.concurrency)
        self._lock = asyncio.Lock()
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._bootstrapped = False
        self._started_at = 0.0
        self._last_used = 0.0
        self._blocked_until = 0.0
        self._block_level = -1
        self._watchdog: Optional[asyncio.Task] = None

    # ------------------------------------------------------------ state
    def blocked_for(self) -> float:
        return max(0.0, self._blocked_until - time.monotonic())

    def invalidate(self, reason: str) -> None:
        """Force a fresh navigation before the next request."""
        if self._bootstrapped:
            self._bootstrapped = False
            self.stats["invalidations"] += 1
            _log(logging.INFO, "reddit live session invalidated", reason=reason)

    def _note_error(self, reason: str) -> None:
        self.last_error = reason[:300]
        self.last_error_at = time.time()

    def _block(self, reason: str) -> None:
        self._block_level = min(self._block_level + 1, len(_BLOCK_LADDER_S) - 1)
        wait = _BLOCK_LADDER_S[self._block_level]
        self._blocked_until = time.monotonic() + wait
        self.stats["blocks"] += 1
        self._note_error(reason)
        self.invalidate("blocked")
        _log(logging.WARNING, "reddit live session blocked by Reddit; backing off",
             backoff_seconds=wait, ladder_step=self._block_level, reason=reason[:200])

    def health(self) -> Dict[str, Any]:
        running = self._page is not None
        return {
            "running": running,
            "bootstrapped": self._bootstrapped,
            "session_age_seconds": round(time.monotonic() - self._started_at, 1) if running else None,
            "idle_seconds": round(time.monotonic() - self._last_used, 1) if self._last_used else None,
            "blocked_for_seconds": round(self.blocked_for(), 1),
            "budget": self.budget.snapshot(),
            "last_error": self.last_error,
            "last_error_seconds_ago": round(time.time() - self.last_error_at, 1) if self.last_error_at else None,
            "stats": dict(self.stats),
            "config": {
                "concurrency": self.concurrency,
                "timeout_s": self.timeout_s,
                "max_age_s": self.max_age_s,
                "idle_close_s": self.idle_close_s,
            },
        }

    # ------------------------------------------------------------ lifecycle
    async def _launch(self) -> None:
        from playwright.async_api import async_playwright  # lazy: optional dependency

        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-setuid-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
        ])
        major = (self._browser.version or "").split(".")[0] or "141"
        user_agent = os.environ.get("REDDIT_LIVE_USER_AGENT") or (
            f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36"
        )
        # No request interception: the page does not load reliably without its
        # images and fonts (verified 2026-10-21). Only the bootstrap page loads
        # assets anyway; the partials fetched afterwards are plain HTML.
        self._context = await self._browser.new_context(user_agent=user_agent, locale="en-US")
        self._page = await self._context.new_page()
        self._started_at = time.monotonic()
        self._bootstrapped = False
        # Reset in place: requests in flight hold this object's counter.
        self.budget.new_session()
        self.stats["launches"] += 1
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = asyncio.ensure_future(self._idle_watchdog())
        _log(logging.INFO, "reddit live session launched", browser_version=self._browser.version)

    async def _bootstrap(self, subreddit: str) -> None:
        """Load a real subreddit page so the context holds reddit.com's cookies.

        Reddit sometimes answers with an interstitial page that redirects, and
        ``wait_for_selector`` follows that navigation. Readiness is a rendered
        ``shreddit-post`` element (attached, not visible: shreddit's custom
        elements report no box), which neither the interstitial nor a block
        page contains.
        """
        sub = self.bootstrap_sub or subreddit or "popular"
        t0 = time.monotonic()
        resp = await self._page.goto(f"{BASE}/r/{quote(sub)}/", wait_until="domcontentloaded",
                                     timeout=self.bootstrap_timeout_s * 1000)
        if resp is not None and resp.status >= 400:
            # A block page is final; do not sit out the selector timeout on it.
            try:
                if _BLOCK_MARKER in (await self._page.content()).lower():
                    raise _Blocked(f"network-security block page at bootstrap (HTTP {resp.status})")
            except _Blocked:
                raise
            except Exception:
                pass
        try:
            await self._page.wait_for_selector("shreddit-post", state="attached",
                                               timeout=self.bootstrap_timeout_s * 1000)
        except Exception:
            body = ""
            try:
                body = await self._page.content()
            except Exception:
                pass
            if _BLOCK_MARKER in body.lower():
                raise _Blocked("network-security block page at bootstrap")
            raise RuntimeError(f"bootstrap: r/{sub} never rendered a post (url={self._page.url[:120]})")
        self._bootstrapped = True
        self.stats["bootstraps"] += 1
        interstitial = "js_challenge" in (self._page.url or "")
        if interstitial:
            self.stats["interstitials"] += 1
        _log(logging.INFO, "reddit live session bootstrapped",
             subreddit=sub, seconds=round(time.monotonic() - t0, 2),
             interstitial=interstitial)

    async def _ensure_page(self, subreddit: str) -> Any:
        async with self._lock:
            if self._page is not None and time.monotonic() - self._started_at > self.max_age_s:
                await self._close_locked("max_age")
            if self._page is None:
                await self._launch()
            if not self._bootstrapped:
                await self._bootstrap(subreddit)
            return self._page

    async def _close_locked(self, reason: str) -> None:
        page, context, browser, pw = self._page, self._context, self._browser, self._pw
        self._page = self._context = self._browser = self._pw = None
        self._bootstrapped = False
        for closer in (getattr(context, "close", None), getattr(browser, "close", None),
                       getattr(pw, "stop", None)):
            if closer is None:
                continue
            try:
                await asyncio.wait_for(closer(), timeout=15)
            except Exception as e:
                _log(logging.WARNING, "reddit live session close step failed", error=repr(e)[:200])
        if page is not None or browser is not None:
            self.stats["closes"] += 1
            _log(logging.INFO, "reddit live session closed", reason=reason)

    async def reset(self, reason: str) -> None:
        async with self._lock:
            await self._close_locked(reason)

    async def _idle_watchdog(self) -> None:
        while True:
            await asyncio.sleep(min(60.0, max(1.0, self.idle_close_s / 4)))
            if self._page is None:
                continue
            idle = time.monotonic() - (self._last_used or self._started_at)
            if idle >= self.idle_close_s and self.budget.in_flight == 0:
                await self.reset(f"idle {idle:.0f}s")

    async def close(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            try:
                await self._watchdog
            except (asyncio.CancelledError, Exception):
                pass
            self._watchdog = None
        await self.reset("shutdown")

    # ------------------------------------------------------------ requests
    async def fetch(self, path: str, *, op: str, reserve: int, subreddit: str) -> Tuple[str, str]:
        """GET a same-origin path from inside the page.

        Returns ``(kind, body_or_reason)`` with kind ``ok`` / ``throttled`` /
        ``blocked`` / ``transient``. A request the budget cannot cover is
        refused here, before it reaches Reddit.
        """
        if self.blocked_for() > 0:
            self.stats[f"{op}_refused_blocked"] += 1
            return "blocked", f"backing off after a Reddit block ({self.blocked_for():.0f}s left)"
        if not self.budget.allows(reserve):
            self.stats[f"{op}_refused_budget"] += 1
            return "throttled", (f"live budget reserved (remaining={self.budget.remaining}, "
                                 f"reserve={reserve}, reset in {self.budget.seconds_until_reset():.0f}s)")

        async with self._sem:
            self.budget.in_flight += 1
            try:
                return await self._fetch_with_retry(path, op=op, subreddit=subreddit)
            finally:
                self.budget.in_flight -= 1
                self._last_used = time.monotonic()

    async def _fetch_with_retry(self, path: str, *, op: str, subreddit: str) -> Tuple[str, str]:
        url = f"{BASE}{path}"
        for attempt in (1, 2):
            try:
                page = await self._ensure_page(subreddit)
            except _Blocked as e:
                self._block(str(e))
                return "blocked", str(e)
            except Exception as e:
                reason = f"session start failed: {type(e).__name__}: {str(e)[:160]}"
                self.stats["start_failures"] += 1
                self._note_error(reason)
                _log(logging.WARNING, "reddit live session could not start", op=op, error=reason)
                await self.reset("start_failed")
                return "transient", reason

            t0 = time.monotonic()
            try:
                res = await asyncio.wait_for(page.evaluate(_FETCH_JS, url), timeout=self.timeout_s)
            except Exception as e:
                # Timeouts, a crashed renderer, or a navigation that destroyed the
                # execution context. None of them is fixable in place.
                reason = f"in-page fetch failed: {type(e).__name__}: {str(e)[:160]}"
                self.stats["fetch_failures"] += 1
                self._note_error(reason)
                _log(logging.WARNING, "reddit live fetch failed", op=op, attempt=attempt, error=reason)
                await self.reset("fetch_failed")
                if attempt == 1:
                    continue
                return "transient", reason

            status = int(res.get("status") or 0)
            headers = res.get("headers") or {}
            text = res.get("text") or ""
            ms = int((time.monotonic() - t0) * 1000)
            self.budget.observe(headers)

            if status == 200:
                self.stats[f"{op}_ok"] += 1
                self._block_level = -1
                _log(logging.DEBUG, "reddit live fetch", op=op, status=status, ms=ms, bytes=len(text),
                     remaining=self.budget.remaining)
                return "ok", text
            if status == 429:
                wait = self.budget.on_429(headers)
                self.stats[f"{op}_429"] += 1
                self._note_error(f"429 on {op}")
                _log(logging.WARNING, "reddit live budget exhausted (429)", op=op, retry_in_seconds=wait)
                return "throttled", f"reddit 429; window resets in {wait:.0f}s"
            if _BLOCK_MARKER in text.lower():
                self._block(f"HTTP {status} network-security block on {op}")
                return "blocked", f"HTTP {status}: blocked by network security"
            if status == 403 and attempt == 1:
                # The page's session is no longer accepted: load it again and
                # retry once.
                self.stats["reloads_after_403"] += 1
                self.invalidate(f"403 on {op}")
                continue
            self.stats[f"{op}_http_{status}"] += 1
            self._note_error(f"HTTP {status} on {op}")
            _log(logging.WARNING, "reddit live fetch unexpected status", op=op, status=status, ms=ms)
            return "transient", f"HTTP {status}"
        return "transient", "HTTP 403 after loading the page again"


# ---------------------------------------------------------------- adapter
class RedditLiveAdapter:
    """Listings and comment scores from the live site, budgeted and fail-soft."""

    name = "reddit_live"

    def __init__(self, session: Optional[RedditLiveSession] = None):
        self.session = session or RedditLiveSession()
        self.listing_reserve = max(0, _envint("REDDIT_LIVE_LISTING_RESERVE", 10))
        self.comment_reserve = max(self.listing_reserve, _envint("REDDIT_LIVE_COMMENT_RESERVE", 60))
        self.max_pages = max(1, _envint("REDDIT_LIVE_MAX_PAGES", 6))
        self.stats: Counter = Counter()
        logger.info(
            "RedditLiveAdapter ready: listing_reserve=%d comment_reserve=%d max_pages=%d concurrency=%d",
            self.listing_reserve, self.comment_reserve, self.max_pages, self.session.concurrency,
        )

    @staticmethod
    def _split_sort(sort: Optional[str], time_filter: Optional[str]) -> Tuple[str, Optional[str]]:
        s = (sort or "hot").lower()
        if ":" in s:
            s, _, t = s.partition(":")
            return s, (time_filter or t or None)
        return s, time_filter

    def listing_path(self, subreddit: str, sort: str, time_filter: Optional[str],
                     feed_length: int, after: Optional[str]) -> str:
        s, tf = self._split_sort(sort, time_filter)
        feed = _SORTS.get(s, "hot")
        path = (f"/svc/shreddit/community-more-posts/{feed}/"
                f"?name={quote(subreddit)}&feedLength={int(feed_length)}")
        if feed in _WINDOWED_SORTS:
            path += f"&t={_TIME_FILTERS.get((tf or 'day').lower(), 'DAY')}"
        if after:
            path += f"&after={quote(after)}"
        return path

    def can_serve(self, op: str) -> bool:
        """Cheap pre-check, so callers can skip work that would be refused."""
        reserve = self.comment_reserve if op == "comments" else self.listing_reserve
        return self.session.blocked_for() == 0 and self.session.budget.allows(reserve)

    async def listing(self, subreddit: str, sort: str = "hot", time_filter: Optional[str] = None,
                      limit: int = 25) -> Tuple[str, Any]:
        """``("ok", posts)`` in Reddit's own order, or ``(kind, reason)``."""
        limit = max(1, min(int(limit or 25), 100))
        posts: List[Dict[str, Any]] = []
        seen: set = set()
        after: Optional[str] = None
        pages = min(self.max_pages, math.ceil(limit / 20) + 1)
        for page_no in range(pages):
            path = self.listing_path(subreddit, sort, time_filter, len(posts), after)
            kind, body = await self.session.fetch(path, op="listing", reserve=self.listing_reserve,
                                                  subreddit=subreddit)
            if kind != "ok":
                if posts:
                    # A short page beats discarding the posts already in hand.
                    self.stats["listing_partial"] += 1
                    break
                self.stats[f"listing_{kind}"] += 1
                return kind, body
            page_posts, cursor = parse_listing(body)
            fresh = [p for p in page_posts if p["id"] not in seen]
            for p in fresh:
                seen.add(p["id"])
            posts.extend(fresh)
            if len(posts) >= limit or not fresh or not cursor or cursor == after:
                break
            after = cursor

        if not posts:
            self.stats["listing_empty"] += 1
            return "empty", f"r/{subreddit}: live page had no posts"
        if all(p["score"] is None for p in posts):
            self.stats["listing_markup"] += 1
            self.session._note_error(f"markup: r/{subreddit} posts carry no score attribute")
            _log(logging.ERROR, "reddit live markup changed: posts without scores",
                 subreddit=subreddit, posts=len(posts))
            return "markup", "live posts carry no score; reddit markup changed"
        self.stats["listing_ok"] += 1
        return "ok", posts[:limit]

    async def comments(self, subreddit: str, post_id: str) -> Tuple[str, Any]:
        """``("ok", comments)`` for the post's top ~25 comments, or ``(kind, reason)``."""
        path = f"/svc/shreddit/comments/r/{quote(subreddit)}/t3_{quote(post_id)}?render-mode=partial"
        kind, body = await self.session.fetch(path, op="comments", reserve=self.comment_reserve,
                                              subreddit=subreddit)
        if kind != "ok":
            self.stats[f"comments_{kind}"] += 1
            return kind, body
        comments = parse_comments(body)
        if comments and all(c["score"] is None for c in comments):
            self.stats["comments_markup"] += 1
            _log(logging.ERROR, "reddit live markup changed: comments without scores",
                 subreddit=subreddit, post_id=post_id)
            return "markup", "live comments carry no score; reddit markup changed"
        self.stats["comments_ok"] += 1
        return "ok", comments

    def note_suspect_empty(self, subreddit: str) -> None:
        """The archive found posts where the live page showed none.

        That is the signature of a page that did not load fully, so the next
        request re-navigates rather than trusting the cookies it holds.
        """
        self.stats["empty_contradicted"] += 1
        self.session.invalidate(f"empty live listing contradicted by the archive (r/{subreddit})")

    def health(self) -> Dict[str, Any]:
        return {
            "enabled": True,
            "listing_reserve": self.listing_reserve,
            "comment_reserve": self.comment_reserve,
            "stats": dict(self.stats),
            "session": self.session.health(),
        }

    async def close(self) -> None:
        await self.session.close()
