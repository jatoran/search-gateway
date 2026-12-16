"""
Reddit *Arctic Shift* adapter: full Reddit objects from a public archive.

Arctic Shift (https://arctic-shift.photon-reddit.com) is a community-maintained
Reddit archive that serves **real Reddit JSON objects** — full ``t3``/``t1``
records, not a lookalike — over a free, unauthenticated HTTP API. Measured on
2026-08-31 it trailed live Reddit by ~4h for posts and ~25min for comments.

Endpoint contract parity (so ``routers/api.py`` needs no changes):
  * ``listing_raw()``  -> ``(kind, payload)``; payload is a Reddit listing envelope.
  * ``comments_raw()`` -> ``(kind, payload)``; payload is ``[post, comments]``.
  * ``posts_by_ids()`` -> ``(kind, payload)``; payload is a listing of the ids found.
  * ``media_listing()``-> ``{subreddit, sort, fetched_at, posts:[…]}``.
  * ``search()``       -> ``SearchResult[]`` (subreddit- or author-scoped only).

``kind`` is ``ok`` / ``terminal`` / ``transient`` / ``retry_later``:
terminal == this subreddit is dead (not found / banned / private), decided only
by ``subreddit_verdict``; transient == the archive failed (5xx, transport errors,
retries exhausted); retry_later == the archive is reachable but this call could
not finish inside the caller's deadline (a rate limit, or a media budget spent
before any post resolved). Only callers that pass a deadline see retry_later.

Rate limiting, measured 2026-11-29
----------------------------------
The archive answers ``422 {"error": "Timeout. Maybe slow down a bit"}`` in about
0.5 s on random queries under load, and the next request a few seconds later in
the same window succeeds. So a 422 timeout gets a short exponential backoff. Its
``X-RateLimit-Reset`` header (seconds until the next window, present on every
response) only applies to a real 429, as the API's README documents. Sleeping
that header on a 422 cost up to 60 s per attempt and pushed media calls past
their budget with nothing resolved.

What can tell a subreddit is gone, measured 2026-11-29
------------------------------------------------------
* ``/api/subreddits/search`` lists live subreddits with ``subreddit_type`` and
  ``over18``. Banned, private (r/lounge) and nonexistent
  subreddits are all absent from it (``200 []``), and its entries are refreshed
  about weekly, so a brand-new subreddit can be absent too.
* ``/api/posts/search`` still returns a banned or private subreddit's old posts,
  and ``200 []`` for a nonexistent one.
* So "gone" is: absent from the index (or listed as private) AND no post archived
  in the last ``ARCTIC_SHIFT_GONE_QUIET_DAYS``. Anything less is not a verdict.

Known divergences from live Reddit — read before trusting a ranking
------------------------------------------------------------------
1. **Arctic Shift can only sort by ``created_utc``.** There is no server-side
   hot/top. We fetch a *time window* newest-first and rank client-side, so a
   ranked sort sees the newest ``ARCTIC_SHIFT_PAGE_SIZE`` posts in the window,
   not the window's global best. For a news feed (our actual traffic: 99.96% of
   listing calls are ``sort=hot, limit=25``) that bias is toward recency, which
   is the desired behaviour anyway.
2. **Scores on fresh posts are not settled.** The archive records a post ~25s
   after creation (score 1, no comments) and fetches it once more ~36h later
   (``_meta.retrieved_2nd_on``); nothing in between. Measured 2026-10-21: under
   36h the archive shows 2-6% of the live score, after the second fetch 97-100%.
   So ``top`` over a short window (``hour``/``day``) is unreliable, while
   ``week`` and longer are sound, and ``hot`` degrades to pure recency. Every
   normalized post carries ``_metrics_known`` (``archive_metrics_settled``) so
   consumers can tell a placeholder from a measurement; the composite replaces
   placeholders with live numbers (``reddit_live.py``) whenever it can.
3. **No global keyword search.** Arctic Shift requires ``subreddit`` or
   ``author`` to accompany ``query``, so cross-Reddit ``search:social`` is
   unsupported and reports terminal rather than silently returning nothing.
4. ``num_comments`` on a post is the archived value and can lag the comment
   tree we return for it.
"""

import asyncio
import logging
import math
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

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

# old.reddit's placeholder thumbnails; the scrape adapter mapped these to None
# and downstream treats `thumbnail` as "a URL or nothing", so keep that promise.
_THUMB_PLACEHOLDERS = {"self", "default", "nsfw", "spoiler", "image", ""}

# Windows used when a ranked sort needs a bounded slice of history.
_TIME_WINDOWS = {
    "hour": 3600,
    "day": 86400,
    "week": 7 * 86400,
    "month": 30 * 86400,
    "year": 365 * 86400,
}

# Index types for a subreddit a logged-out reader cannot see. "restricted"
# (anyone reads, approved users post) and "archived" (read-only) are alive.
_UNREADABLE_SUB_TYPES = {"private", "gold_restricted", "gold_only", "employees_only"}


@dataclass(frozen=True)
class RetryLater:
    """Payload of a ``retry_later`` result: why, and when to come back if known."""

    reason: str
    retry_after: Optional[float] = None

    def __str__(self) -> str:
        return self.reason


@dataclass(frozen=True)
class Verdict:
    """``subreddit_verdict``'s answer. ``reason`` is the terminal reason when gone,
    and why nothing could be said when unknown."""

    state: str                      # "alive" | "gone" | "unknown"
    reason: Optional[str] = None

    @property
    def gone(self) -> bool:
        return self.state == "gone"


# When the requested window yields nothing we widen rather than report an empty
# subreddit — several consumer subs (r/geology, r/epidemiology, …) go quiet for
# days and an empty listing would look like breakage.
_ESCALATION_SECONDS = (7 * 86400, 30 * 86400, 180 * 86400)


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


# A first retrieval made this long after creation already saw a settled score
# (historical backfills, or posts ingested late).
_SETTLED_FIRST_RETRIEVAL_S = 24 * 3600


def archive_metrics_settled(p: Dict[str, Any]) -> bool:
    """True when the archive's score/num_comments are real, not ingest placeholders.

    The archive records a post seconds after creation (score 1, no comments) and
    re-fetches it once ~36h later, stamping ``_meta.retrieved_2nd_on``. Until that
    second fetch its counters say nothing about the post's reception.
    """
    meta = p.get("_meta")
    if isinstance(meta, dict) and meta.get("retrieved_2nd_on"):
        return True
    try:
        first = int(p.get("retrieved_on") or 0)
        created = int(p.get("created_utc") or 0)
    except (TypeError, ValueError):
        return False
    return bool(first and created and first - created >= _SETTLED_FIRST_RETRIEVAL_S)


def archive_metrics_measured_at(p: Dict[str, Any]) -> Optional[int]:
    """Epoch seconds at which the archive last read this post's numbers from Reddit.

    That is the second fetch when it has happened, else the first. For an
    unsettled post it dates the placeholder, not a measurement.
    """
    meta = p.get("_meta")
    for raw in ((meta or {}).get("retrieved_2nd_on") if isinstance(meta, dict) else None,
                p.get("retrieved_on")):
        try:
            value = int(raw or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


class ArcticShiftAdapter(BaseAdapter):
    """Reddit data sourced from the Arctic Shift archive API."""

    name = "reddit"
    base_url = "https://arctic-shift.photon-reddit.com"

    def __init__(self, user_agent: Optional[str] = None, config: Optional[AdapterConfig] = None):
        timeout = _envfloat("ARCTIC_SHIFT_TIMEOUT", 30.0)
        super().__init__(config or AdapterConfig(name=self.name, timeout=timeout))
        self.base = os.environ.get("ARCTIC_SHIFT_BASE_URL", self.base_url).rstrip("/")
        self.user_agent = user_agent or os.environ.get(
            "ARCTIC_SHIFT_USER_AGENT", "search-gateway/1.0 (+arctic-shift)"
        )
        self._timeout = timeout
        self._max_attempts = max(1, _envint("ARCTIC_SHIFT_MAX_ATTEMPTS", 4))
        self._page_size = max(1, min(100, _envint("ARCTIC_SHIFT_PAGE_SIZE", 100)))
        self._media_max_pages = max(1, _envint("ARCTIC_SHIFT_MEDIA_MAX_PAGES", 8))
        # External media resolution (gallery-dl subprocesses) dominates
        # media latency, so bound both its parallelism and the total time we will
        # spend before returning a short-but-useful page.
        self._media_concurrency = max(1, _envint("ARCTIC_SHIFT_MEDIA_CONCURRENCY", 8))
        self._media_budget = _envfloat("ARCTIC_SHIFT_MEDIA_BUDGET_SECONDS", 45.0)
        self._media_item_timeout = _envfloat("ARCTIC_SHIFT_MEDIA_ITEM_TIMEOUT", 12.0)
        self._hot_window = _envint("ARCTIC_SHIFT_HOT_WINDOW_HOURS", 72) * 3600
        self._rising_window = _envint("ARCTIC_SHIFT_RISING_WINDOW_HOURS", 12) * 3600
        self._top_all_window = _envint("ARCTIC_SHIFT_TOP_ALL_DAYS", 365) * 86400
        self._comment_cap = max(1, _envint("ARCTIC_SHIFT_COMMENT_LIMIT_CAP", 2000))
        self._hot_uses_score = _envbool("ARCTIC_SHIFT_HOT_USES_SCORE", False)

        # One shared upstream with no auth and a published rate limit, so the cap
        # belongs here rather than per-client: a global throttle plus a small
        # concurrency ceiling keeps us a polite consumer of a free service.
        self._sem = asyncio.Semaphore(max(1, _envint("ARCTIC_SHIFT_CONCURRENCY", 3)))
        self._throttle_lock = asyncio.Lock()
        self._last_call = 0.0
        self._min_interval = _envfloat("ARCTIC_SHIFT_MIN_REQUEST_INTERVAL", 0.2)

        self._links: Optional[LinkResolver] = None
        self.enable_gallerydl = _envbool("REDDIT_ENABLE_GALLERYDL", True) and gallerydl_available()
        # subreddit -> (checked_at, Verdict). Only conclusive verdicts (alive /
        # gone) are cached; an unknown one is asked again next time.
        self._verdict_cache: Dict[str, Tuple[float, "Verdict"]] = {}
        self._verdict_ttl = _envint("ARCTIC_SHIFT_SUB_STATUS_TTL", 3600)
        self._gone_quiet_s = max(1, _envint("ARCTIC_SHIFT_GONE_QUIET_DAYS", 30)) * 86400
        # A verdict lookup made after a media budget ran out still gets this long.
        self._verdict_min_wait = _envfloat("ARCTIC_SHIFT_VERDICT_MIN_SECONDS", 10.0)
        self.stats: Dict[str, int] = {}

        logger.info(
            "ArcticShiftAdapter ready: base=%s page_size=%d hot_window=%dh concurrency=%s "
            "min_interval=%.2fs gallerydl=%s",
            self.base, self._page_size, self._hot_window // 3600,
            os.environ.get("ARCTIC_SHIFT_CONCURRENCY", "3"), self._min_interval,
            self.enable_gallerydl,
        )

    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:social", "fetch:subreddit", "fetch:post", "fetch:media"],
            "filters_supported": ["subreddit", "time", "sort"],
            "options_supported": ["max_results"],
        }

    def _link_resolver(self) -> Optional[LinkResolver]:
        if self._links is None:
            self._links = link_resolver(self.user_agent)
        return self._links

    # ------------------------------------------------------------------ HTTP
    async def _throttle(self) -> None:
        async with self._throttle_lock:
            gap = time.monotonic() - self._last_call
            if gap < self._min_interval:
                await asyncio.sleep(self._min_interval - gap)
            self._last_call = time.monotonic()

    def _count(self, key: str) -> None:
        self.stats[key] = self.stats.get(key, 0) + 1

    async def _get(self, path: str, params: Dict[str, Any],
                   deadline: Optional[float] = None) -> Tuple[str, Any]:
        """GET an Arctic Shift endpoint. Returns ``(kind, payload)``.

        ``ok`` payload is the decoded ``data`` field. ``terminal`` means the
        request can never succeed as written (bad params); everything
        transport-shaped is ``transient`` so the breaker + consumers treat it as
        retryable. With a ``deadline`` (``time.monotonic()`` value) no request or
        backoff runs past it: the call ends with ``("retry_later", RetryLater)``.
        """
        url = f"{self.base}{path}"
        clean = {k: v for k, v in params.items() if v is not None}
        last_err = "unknown"
        for attempt in range(1, self._max_attempts + 1):
            timeout = self._timeout
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 1.0:
                    return self._out_of_time(path, last_err, None)
                timeout = min(timeout, left)
            await self._throttle()
            try:
                async with self._sem:
                    async with httpx.AsyncClient(
                        timeout=timeout,
                        headers={"User-Agent": self.user_agent, "Accept": "application/json"},
                    ) as c:
                        r = await c.get(url, params=clean)
            except Exception as e:
                last_err = f"{type(e).__name__}: {str(e)[:120]}"
                logger.warning("arctic-shift attempt %d %s failed: %s", attempt, path, last_err)
                if not await self._backoff(min(2 ** attempt * 0.5, 8), deadline):
                    return self._out_of_time(path, last_err, None)
                continue

            if r.status_code == 200:
                try:
                    return "ok", r.json().get("data")
                except Exception as e:
                    last_err = f"bad JSON: {type(e).__name__}"
                    logger.warning("arctic-shift %s returned undecodable body: %s", path, last_err)
                    continue

            body = (r.text or "")[:200]
            if r.status_code == 429:
                # A real rate limit: the README says to wait for the window reset.
                wait = self._reset_hint(r) or min(2 ** attempt * 0.5, 8.0)
                last_err = f"HTTP 429 rate limit (window resets in {wait:.0f}s)"
                self._count("rate_limited_429")
                logger.info("arctic-shift %s rate limited (429), window resets in %.0fs (attempt %d)",
                            path, wait, attempt)
                if not await self._backoff(wait, deadline):
                    return self._out_of_time(path, last_err, wait)
                continue
            if r.status_code == 422 and "timeout" in body.lower():
                # "Timeout. Maybe slow down a bit": per-query, not a closed window;
                # a retry seconds later succeeds (see the module docstring).
                wait = min(2 ** attempt * 0.5, 8.0)
                last_err = "HTTP 422 'slow down' (per-query timeout under load)"
                self._count("slow_down_422")
                logger.info("arctic-shift %s asked to slow down (422 timeout), retrying in %.1fs (attempt %d)",
                            path, wait, attempt)
                if not await self._backoff(wait, deadline):
                    return self._out_of_time(path, last_err, wait)
                continue
            if 500 <= r.status_code < 600:
                last_err = f"HTTP {r.status_code}"
                if not await self._backoff(min(2 ** attempt * 0.5, 8), deadline):
                    return self._out_of_time(path, last_err, None)
                continue
            # Any other 4xx: the request itself is wrong (the API answers an
            # unknown subreddit with 200 [], not with an error).
            return "terminal", f"HTTP {r.status_code}: {body}"

        return "transient", f"arctic-shift unavailable after {self._max_attempts} attempts: {last_err}"

    @staticmethod
    async def _backoff(wait: float, deadline: Optional[float]) -> bool:
        """Sleep ``wait`` seconds unless that would pass ``deadline``; False if it would."""
        if deadline is not None and time.monotonic() + wait >= deadline - 1.0:
            return False
        await asyncio.sleep(wait)
        return True

    def _out_of_time(self, path: str, last_err: str, retry_after: Optional[float]) -> Tuple[str, Any]:
        self._count("deadline_reached")
        logger.info("arctic-shift %s: caller's deadline reached (%s)", path, last_err)
        return "retry_later", RetryLater(
            f"arctic-shift could not answer within the request budget ({last_err})", retry_after)

    @staticmethod
    def _reset_hint(r: httpx.Response) -> Optional[float]:
        for header in ("retry-after", "x-ratelimit-reset"):
            raw = r.headers.get(header)
            if raw:
                try:
                    return max(0.5, min(float(raw), 60.0))
                except (TypeError, ValueError):
                    pass
        return None

    # --------------------------------------------------------- sort handling
    @staticmethod
    def _split_sort(sort: Optional[str], time_filter: Optional[str]) -> Tuple[str, Optional[str]]:
        """Accept the combined ``top:week`` form the models document."""
        sort = (sort or "hot").lower()
        if ":" in sort:
            s, _, t = sort.partition(":")
            return s, (time_filter or t or None)
        return sort, time_filter

    def _window_seconds(self, sort: str, time_filter: Optional[str]) -> Optional[int]:
        """Seconds of history a ranked sort should consider, or None for unbounded."""
        if sort == "new":
            return None
        if sort == "rising":
            return self._rising_window
        if sort in ("top", "controversial"):
            tf = (time_filter or "all").lower()
            if tf == "all":
                return self._top_all_window
            return _TIME_WINDOWS.get(tf, self._top_all_window)
        return self._hot_window  # hot + anything unrecognised

    @staticmethod
    def _hot_score(p: Dict[str, Any]) -> float:
        """Reddit's published hot ranking, over whatever score the archive holds.

        Only meaningful when scores are settled — see ``_rank`` for why this is
        opt-in rather than the default.
        """
        s = int(p.get("score") or 0)
        order = math.log10(max(abs(s), 1))
        sign = 1 if s > 0 else (-1 if s < 0 else 0)
        return sign * order + float(p.get("created_utc") or 0) / 45000.0

    def _rank(self, posts: List[Dict[str, Any]], sort: str) -> List[Dict[str, Any]]:
        if sort == "new":
            return sorted(posts, key=lambda p: p.get("created_utc") or 0, reverse=True)
        if sort == "top":
            return sorted(posts, key=lambda p: (int(p.get("score") or 0),
                                                p.get("created_utc") or 0), reverse=True)
        if sort == "controversial":
            # No `controversiality` on t3; approximate with engagement-vs-score,
            # which is the same signal Reddit's own heuristic leans on.
            def contro(p):
                score = max(abs(int(p.get("score") or 0)), 1)
                return (int(p.get("num_comments") or 0) / score, p.get("created_utc") or 0)
            return sorted(posts, key=contro, reverse=True)
        # hot / rising. Reddit's hot formula is score-driven, but Arctic Shift
        # scores stay at 1 until the archive re-fetches (~10h, measured on
        # r/singularity). Applying the formula anyway lets a day-old post with a
        # settled score outrank everything from the last few hours — a 38.8h post
        # at 2394 beat six posts under 2h old, because log10(2394)=3.38 exceeds the
        # 3.07 recency bonus. That is strictly worse than recency for a feed, so
        # hot degrades to newest-first unless an operator opts back in.
        if self._hot_uses_score:
            return sorted(posts, key=self._hot_score, reverse=True)
        return sorted(posts, key=lambda p: p.get("created_utc") or 0, reverse=True)

    # ---------------------------------------------------- subreddit liveness
    async def subreddit_verdict(self, subreddit: str, deadline: Optional[float] = None,
                                newest_seen: Optional[int] = None) -> "Verdict":
        """Whether the archive can tell ``subreddit`` is gone: ``alive``, ``gone`` or ``unknown``.

        Gone means absent from the subreddit index (banned, deleted, private and
        nonexistent subreddits all are) or listed there as unreadable, AND no post
        archived in the last ``ARCTIC_SHIFT_GONE_QUIET_DAYS`` (the index lags new
        and reopened subreddits; the post stream does not). ``newest_seen`` is the
        newest ``created_utc`` the caller already holds, which can settle it
        without a request. A lookup that fails is ``unknown``, never ``gone``, and
        is not cached. A ``gone`` reason starts with "not found" or "private", the
        words consumers match to treat the answer as terminal.
        """
        key = (subreddit or "").lower()
        now_wall = time.time()
        if newest_seen and now_wall - newest_seen < self._gone_quiet_s:
            return Verdict("alive")
        hit = self._verdict_cache.get(key)
        if hit and time.monotonic() - hit[0] < self._verdict_ttl:
            return hit[1]

        kind, data = await self._get("/api/subreddits/search",
                                     {"subreddit": subreddit, "limit": 1}, deadline=deadline)
        if kind in ("transient", "retry_later"):
            logger.info("arctic-shift: no verdict for r/%s, index lookup failed (%s)", subreddit, data)
            return Verdict("unknown", f"the archive's subreddit index could not be read ({data})")
        entry = None
        if kind == "ok" and isinstance(data, list):
            entry = next((s for s in data if isinstance(s, dict)
                          and str(s.get("display_name") or "").lower() == key), None)
        sub_type = str((entry or {}).get("subreddit_type") or "public").lower()
        if entry is not None and sub_type not in _UNREADABLE_SUB_TYPES:
            return self._remember(key, Verdict("alive"))

        kind, posts = await self._get("/api/posts/search",
                                      {"subreddit": subreddit, "limit": 1, "sort": "desc"},
                                      deadline=deadline)
        if kind != "ok" or not isinstance(posts, list):
            logger.info("arctic-shift: no verdict for r/%s, post lookup failed (%s: %s)",
                        subreddit, kind, str(posts)[:120])
            return Verdict("unknown", f"the archive's posts could not be read ({posts})")
        newest = max((int(p.get("created_utc") or 0) for p in posts if isinstance(p, dict)), default=0)
        if newest and now_wall - newest < self._gone_quiet_s:
            # Archived recently: alive, whatever the (weekly) index says.
            return self._remember(key, Verdict("alive"))

        last = (f"its newest archived post is {(now_wall - newest) / 86400:.0f} days old"
                if newest else "it has no archived posts")
        if entry is None:
            reason = f"not found: r/{subreddit} is absent from the Arctic Shift subreddit index and {last}"
        else:
            reason = f"private: the Arctic Shift subreddit index lists r/{subreddit} as {sub_type} and {last}"
        self._count("verdict_gone")
        logger.info("arctic-shift: r/%s is gone (%s)", subreddit, reason)
        return self._remember(key, Verdict("gone", reason))

    def _remember(self, key: str, verdict: "Verdict") -> "Verdict":
        self._verdict_cache[key] = (time.monotonic(), verdict)
        return verdict

    # ----------------------------------------------------------- normalizing
    @staticmethod
    def _clean_thumb(v: Any) -> Optional[str]:
        if not isinstance(v, str):
            return None
        return v if v.lower() not in _THUMB_PLACEHOLDERS and v.startswith("http") else None

    def _normalize_post(self, p: Dict[str, Any], subreddit: Optional[str]) -> Dict[str, Any]:
        """Guarantee the key set the scrape adapter promised, keeping native fields.

        Arctic Shift returns genuine Reddit ``t3`` objects, so this only fills
        gaps (a key Reddit omits when empty) — it never rewrites live values.
        """
        pid = p.get("id")
        sub = p.get("subreddit") or subreddit
        url = p.get("url") or ""
        settled = archive_metrics_settled(p)
        out = dict(p)
        out.update({
            "id": pid,
            "name": p.get("name") or (f"t3_{pid}" if pid else None),
            "title": p.get("title"),
            "author": p.get("author") or "[deleted]",
            "subreddit": sub,
            "subreddit_name_prefixed": p.get("subreddit_name_prefixed") or (f"r/{sub}" if sub else None),
            "permalink": p.get("permalink"),
            "url": url,
            "url_overridden_by_dest": p.get("url_overridden_by_dest") or url,
            "domain": p.get("domain") or "",
            "score": int(p.get("score") or 0),
            "ups": int(p.get("ups") if p.get("ups") is not None else (p.get("score") or 0)),
            "num_comments": int(p.get("num_comments") or 0),
            "created_utc": int(p.get("created_utc") or 0),
            "created": int(p.get("created") or p.get("created_utc") or 0),
            "over_18": bool(p.get("over_18")),
            "spoiler": bool(p.get("spoiler")),
            "stickied": bool(p.get("stickied")),
            "locked": bool(p.get("locked")),
            "is_self": bool(p.get("is_self")),
            "is_gallery": bool(p.get("is_gallery") or "/gallery/" in url),
            "is_video": bool(p.get("is_video") or "v.redd.it" in url),
            "link_flair_text": p.get("link_flair_text"),
            "thumbnail": self._clean_thumb(p.get("thumbnail")),
            "distinguished": p.get("distinguished"),
            "post_hint": p.get("post_hint"),
            "selftext": p.get("selftext") or "",
            "_source": "archive",
            "_metrics_known": settled,
            "_metrics_source": "archive" if settled else None,
            "_metrics_measured_at": archive_metrics_measured_at(p),
        })
        return out

    def _normalize_comment(self, c: Dict[str, Any], subreddit: str, post_id: str,
                           parent_fullname: str, depth: int) -> Dict[str, Any]:
        cid = c.get("id")
        score = c.get("score")
        out = dict(c)
        out.update({
            "id": cid,
            "name": c.get("name") or (f"t1_{cid}" if cid else None),
            "parent_id": c.get("parent_id") or parent_fullname,
            "link_id": c.get("link_id") or f"t3_{post_id}",
            "subreddit": c.get("subreddit") or subreddit,
            "author": c.get("author") or "[deleted]",
            "body": c.get("body"),
            "score": int(score) if score is not None else None,
            "ups": int(c.get("ups") if c.get("ups") is not None else (score if score is not None else 0)),
            "created_utc": int(c.get("created_utc") or 0),
            "created": int(c.get("created") or c.get("created_utc") or 0),
            "depth": depth,
            "distinguished": c.get("distinguished"),
            "stickied": bool(c.get("stickied")),
        })
        return out

    def _shape_comments(self, children: Any, subreddit: str, post_id: str,
                        parent_fullname: str, depth: int, max_depth: int,
                        sort: str, budget: List[int]) -> List[Dict[str, Any]]:
        """Recursively normalize + sort + depth-clamp an Arctic Shift comment forest.

        ``budget`` is a single-element list acting as a shared mutable counter so
        the total comment count across the whole tree honours the caller's limit.
        """
        if not isinstance(children, list) or depth > max_depth or budget[0] <= 0:
            return []
        nodes = []
        for ch in children:
            if not isinstance(ch, dict) or ch.get("kind") != "t1":
                continue  # skip `more` placeholders and anything unexpected
            data = ch.get("data")
            if isinstance(data, dict):
                nodes.append(data)

        nodes = self._sort_comments(nodes, sort)

        out: List[Dict[str, Any]] = []
        for data in nodes:
            if budget[0] <= 0:
                break
            budget[0] -= 1
            norm = self._normalize_comment(data, subreddit, post_id, parent_fullname, depth)
            replies = data.get("replies")
            kids: List[Dict[str, Any]] = []
            if isinstance(replies, dict):
                kids = self._shape_comments(
                    (replies.get("data") or {}).get("children"),
                    subreddit, post_id, norm["name"] or parent_fullname,
                    depth + 1, max_depth, sort, budget,
                )
            # Reddit uses "" (not an empty Listing) for a childless comment and
            # the scrape adapter matched that; consumers branch on it.
            norm["replies"] = (
                {"kind": "Listing", "data": {"children": kids, "after": None, "before": None}}
                if kids else ""
            )
            out.append({"kind": "t1", "data": norm})
        return out

    @staticmethod
    def _sort_comments(nodes: List[Dict[str, Any]], sort: str) -> List[Dict[str, Any]]:
        s = (sort or "top").lower()
        if s in ("new",):
            return sorted(nodes, key=lambda d: d.get("created_utc") or 0, reverse=True)
        if s in ("old", "qa"):
            return sorted(nodes, key=lambda d: d.get("created_utc") or 0)
        if s == "controversial":
            return sorted(nodes, key=lambda d: (d.get("controversiality") or 0,
                                                -(d.get("score") or 0)), reverse=True)
        # top / best / anything else -> score desc, stickied first (Reddit's habit)
        return sorted(nodes, key=lambda d: (bool(d.get("stickied")), int(d.get("score") or 0)),
                      reverse=True)

    # ------------------------------------------------------------- fetching
    async def _fetch_window(self, subreddit: str, sort: str, time_filter: Optional[str],
                            need: int) -> Tuple[str, Any]:
        """Fetch ranked candidates, widening the window until ``need`` posts are found.

        For ``hot``/``rising``/``new`` the window is only a performance heuristic —
        a slow subreddit must still fill a 25-post page, exactly as the old scrape
        path did by walking Reddit's own paginated hot listing. For
        ``top``/``controversial`` the window *is* the query ("top of last week"), so
        widening it would answer a different question and is never done.
        """
        window = self._window_seconds(sort, time_filter)
        now = int(time.time())
        page = min(max(need, self._page_size) if sort != "new" else need, 100)

        attempts: List[Optional[int]] = [window]
        if window is not None and sort not in ("top", "controversial"):
            attempts += [w for w in _ESCALATION_SECONDS if w > window]
            attempts.append(None)  # last resort: all of history, newest-first

        best: List[Dict[str, Any]] = []
        for win in attempts:
            params: Dict[str, Any] = {"subreddit": subreddit, "limit": page, "sort": "desc"}
            if win is not None:
                params["after"] = now - win
            kind, data = await self._get("/api/posts/search", params)
            if kind != "ok":
                return kind, data
            if isinstance(data, list) and len(data) > len(best):
                best = data
            if len(best) >= need:
                return "ok", best
        return "ok", best

    # --------------------------------------------------------- raw passthrough
    async def listing_raw(self, subreddit: str, sort: str = "hot",
                          time_filter: Optional[str] = None, limit: int = 100) -> Tuple[str, Any]:
        sort, time_filter = self._split_sort(sort, time_filter)
        limit = max(1, min(int(limit or 100), 100))

        kind, data = await self._fetch_window(subreddit, sort, time_filter, limit)
        if kind == "terminal":
            # The archive rejected the query itself; only a verdict makes that a
            # statement about the subreddit.
            verdict = await self.subreddit_verdict(subreddit)
            if verdict.gone:
                return "terminal", verdict.reason
            return "transient", f"arctic-shift rejected the query: {data}"
        if kind != "ok":
            return kind, data

        if not data:
            verdict = await self.subreddit_verdict(subreddit)
            if verdict.gone:
                return "terminal", verdict.reason
            # Alive but quiet, or not provably gone: a truthful empty listing
            # beats a fake failure (and an unknown verdict is asked again next time).
            logger.info("arctic-shift: r/%s not provably gone but no posts in window (sort=%s)",
                        subreddit, sort)

        ranked = self._rank([p for p in data if isinstance(p, dict)], sort)[:limit]
        children = [{"kind": "t3", "data": self._normalize_post(p, subreddit)} for p in ranked]
        after = children[-1]["data"]["name"] if children else None
        return "ok", {
            "kind": "Listing",
            "data": {
                "after": after,
                "before": None,
                "dist": len(children),
                "modhash": None,
                "geo_filter": None,
                "children": children,
            },
        }

    async def posts_by_ids(self, ids: List[str]) -> Tuple[str, Any]:
        """The archive's current objects for up to 100 posts, in request order.

        One bulk call. Ids the archive does not hold are simply absent from the
        listing; the caller compares against what it asked for.
        """
        ids = [i for i in ids if i][:100]
        children: List[Dict[str, Any]] = []
        if ids:
            kind, data = await self._get("/api/posts/ids", {"ids": ",".join(ids)})
            if kind != "ok":
                return kind, data
            if not isinstance(data, list):
                return "transient", f"unexpected bulk lookup payload: {type(data).__name__}"
            by_id = {p.get("id"): p for p in data if isinstance(p, dict) and p.get("id")}
            children = [{"kind": "t3", "data": self._normalize_post(by_id[i], None)}
                        for i in ids if i in by_id]
        return "ok", {
            "kind": "Listing",
            "data": {
                "after": None,
                "before": None,
                "dist": len(children),
                "modhash": None,
                "geo_filter": None,
                "children": children,
            },
        }

    async def comments_raw(self, subreddit: str, post_id: str, limit: int = 500,
                           depth: int = 5, sort: str = "top") -> Tuple[str, Any]:
        limit = max(1, min(int(limit or 500), self._comment_cap))
        depth = max(0, int(depth if depth is not None else 5))
        sort = sort or "top"

        post_kind, post_data = await self._get("/api/posts/ids", {"ids": post_id})
        if post_kind == "transient":
            return post_kind, post_data
        if post_kind == "terminal" or not isinstance(post_data, list) or not post_data:
            return "terminal", "not_found (404)"

        post = self._normalize_post(post_data[0], subreddit)
        post_listing = {
            "kind": "Listing",
            "data": {"children": [{"kind": "t3", "data": post}], "after": None, "before": None},
        }

        tree_kind, tree = await self._get(
            "/api/comments/tree", {"link_id": f"t3_{post_id}", "limit": limit}
        )
        if tree_kind == "transient":
            return tree_kind, tree
        forest: List[Dict[str, Any]] = []
        if tree_kind == "ok" and isinstance(tree, list):
            forest = self._shape_comments(
                tree, subreddit, post_id, f"t3_{post_id}", 0, depth, sort, [limit]
            )
        comments_listing = {
            "kind": "Listing",
            "data": {"children": forest, "after": None, "before": None},
        }
        return "ok", [post_listing, comments_listing]

    # ---------------------------------------------------------- media listing
    async def media_listing(self, subreddit: str, sort: str = "hot",
                            time_filter: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
        """Media-resolved posts. Result shapes (``posts`` is always present):

        * page:         ``{fetched_at, posts}``, plus ``truncated: true`` when the
                        budget cut it short (a partial page, still worth serving).
        * gone:         ``error: subreddit_unavailable`` — ``subreddit_verdict`` said so.
        * retry later:  ``error: upstream_unavailable, _transient, _retry_later``
                        (+ ``retry_after``) — the archive is reachable but nothing
                        resolved inside the budget. Says nothing about Reddit's health.
        * failed:       ``error: upstream_unavailable, _transient`` — the archive failed.
        """
        sort, time_filter = self._split_sort(sort, time_filter)
        limit = max(1, int(limit or 100))
        posts, kind, detail, truncated = await self._media_collect(subreddit, sort, time_filter, limit)
        base = {"subreddit": subreddit, "sort": sort}
        if kind == "terminal":
            return {**base, "error": "subreddit_unavailable", "reason": str(detail), "posts": []}
        if kind in ("transient", "retry_later") and not posts:
            out = {**base, "error": "upstream_unavailable", "reason": str(detail), "posts": [],
                   "_transient": True}
            if kind == "retry_later":
                out["_retry_later"] = True
                retry_after = getattr(detail, "retry_after", None)
                if retry_after:
                    out["retry_after"] = int(math.ceil(retry_after))
            return out
        page = {**base, "fetched_at": int(time.time()), "posts": posts}
        if truncated or kind != "ok":
            page["truncated"] = True
        return page

    async def _media_collect(self, subreddit: str, sort: str, time_filter: Optional[str],
                             limit: int) -> Tuple[List[Dict[str, Any]], str, Any, bool]:
        """Page back through the window until ``limit`` media-bearing posts are found.

        Returns ``(posts, kind, detail, truncated)``. Listing pages are cheap here —
        galleries and videos resolve straight out of the ``media_metadata`` /
        ``secure_media`` fields Arctic Shift returns, with no per-post page fetch.
        The expensive part is the *external* resolution (gallery-dl spawns a
        subprocess per post), so it runs in bounded concurrent
        batches and we stop the moment ``limit`` is reached rather than resolving
        whole pages. A wall-clock budget caps the worst case, and every archive
        request inside it shares that deadline. Running out of budget before any
        post resolved is ``retry_later``, never an empty page: an empty page is a
        claim about the subreddit, and nothing was learned about it.
        """
        out: List[Dict[str, Any]] = []
        seen: set = set()
        examined = 0
        newest_seen = 0
        # Only a genuine "top of last week" style request pins a floor. For
        # hot/rising we page back by recency until `limit` media posts are found,
        # ignoring `time` as Reddit does for hot. Media consumers ask for hot+day but expect a full
        # page (historically always 100), so a hard 24h floor would under-deliver.
        window = self._window_seconds(sort, time_filter)
        now = int(time.time())
        floor = (now - window) if (window is not None and sort in ("top", "controversial")) else None
        cursor: Optional[int] = None
        links = self._link_resolver()
        deadline = time.monotonic() + self._media_budget
        sem = asyncio.Semaphore(self._media_concurrency)
        truncated = False

        async def resolve(p: Dict[str, Any]):
            # Per-post timeout, not just a batch deadline: one wedged gallery-dl
            # subprocess would otherwise hold the whole batch past the budget.
            # Timing out a single post costs us that post, never the page.
            async with sem:
                try:
                    return p, await asyncio.wait_for(
                        extract_post_media(p, links, self.enable_gallerydl),
                        timeout=self._media_item_timeout,
                    )
                except asyncio.TimeoutError:
                    logger.info("arctic-shift media: post %s resolution timed out after %.0fs",
                                p.get("id"), self._media_item_timeout)
                    return p, []

        for _ in range(self._media_max_pages):
            if time.monotonic() >= deadline:
                truncated = True
                break
            params: Dict[str, Any] = {"subreddit": subreddit, "limit": self._page_size, "sort": "desc"}
            if cursor is not None:
                params["before"] = cursor
            if floor is not None:
                params["after"] = floor
            kind, data = await self._get("/api/posts/search", params, deadline=deadline)
            if kind == "terminal":
                # The archive rejected the query itself; only a verdict makes that
                # a statement about the subreddit.
                verdict = await self.subreddit_verdict(
                    subreddit, deadline=self._verdict_deadline(deadline), newest_seen=newest_seen or None)
                if verdict.gone:
                    return [], "terminal", verdict.reason, False
                return out, "transient", f"arctic-shift rejected the query: {data}", False
            if kind in ("transient", "retry_later"):
                if kind == "retry_later":
                    logger.info("arctic-shift media: r/%s stopped at %d/%d posts (%s)",
                                subreddit, len(out), limit, data)
                return out, kind, data, kind == "retry_later"
            if not isinstance(data, list) or not data:
                break

            page_posts = [p for p in data if isinstance(p, dict)]
            examined += len(page_posts)
            newest_seen = max([newest_seen] + [int(p.get("created_utc") or 0) for p in page_posts])
            ranked = self._rank(page_posts, sort)
            i = 0
            batch_size = max(self._media_concurrency, 4)
            while i < len(ranked) and len(out) < limit:
                if time.monotonic() >= deadline:
                    truncated = True
                    break
                batch = ranked[i:i + batch_size]
                i += len(batch)
                for p, media in await asyncio.gather(*[resolve(p) for p in batch]):
                    pid = p.get("id")
                    if media and pid and pid not in seen:
                        seen.add(pid)
                        out.append(build_post(self._normalize_post(p, subreddit), media))
                        if len(out) >= limit:
                            break
            if len(out) >= limit or truncated:
                break

            oldest = min((p.get("created_utc") or 0) for p in data if isinstance(p, dict))
            if not oldest or (floor is not None and oldest <= floor):
                break
            cursor = int(oldest)

        if truncated:
            logger.info("arctic-shift media: r/%s hit the %.0fs budget with %d/%d posts (%d archived posts examined)",
                        subreddit, self._media_budget, len(out), limit, examined)
            if not out:
                self._count("media_budget_empty")
                return [], "retry_later", RetryLater(
                    f"media budget of {self._media_budget:.0f}s spent before any of the "
                    f"{examined} archived posts examined resolved"), True
            return out[:limit], "ok", None, True
        if not out:
            verdict = await self.subreddit_verdict(
                subreddit, deadline=self._verdict_deadline(deadline), newest_seen=newest_seen or None)
            if verdict.gone:
                return [], "terminal", verdict.reason, False
            if verdict.state == "unknown":
                # An empty page claims the subreddit exists and has nothing, and it
                # would be cached for hours; without a verdict, ask again later.
                self._count("media_verdict_unknown")
                return [], "retry_later", RetryLater(
                    f"no media posts in the window ({examined} archived posts examined) and "
                    f"{verdict.reason}"), False
            logger.info("arctic-shift media: r/%s has no media posts in the window (%d archived posts examined)",
                        subreddit, examined)
        return out[:limit], "ok", None, False

    def _verdict_deadline(self, deadline: float) -> float:
        """The media deadline, or a short grace period if it has already passed."""
        return max(deadline, time.monotonic() + self._verdict_min_wait)

    # ------------------------------------------------------------- search
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """Keyword search — Arctic Shift requires a subreddit or author scope.

        Reddit-wide search has no equivalent here, so an unscoped query fails
        loudly rather than returning an empty list a caller would read as
        "no matches".
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        subreddit = author = None
        if req.filters:
            subreddit = getattr(req.filters, "subreddit", None)
            author = getattr(req.filters, "author", None)
        if not subreddit and not author:
            raise ProviderError(
                400,
                "arctic-shift backend supports subreddit- or author-scoped search only; "
                "Reddit-wide keyword search is unavailable (set filters.subreddit)",
                self.name,
            )

        params: Dict[str, Any] = {"limit": max_results, "sort": "desc"}
        if req.query:
            params["query"] = req.query
        if subreddit:
            params["subreddit"] = subreddit
        if author:
            params["author"] = author

        kind, data = await self._get("/api/posts/search", params)
        if kind == "transient":
            raise ProviderError(503, f"arctic-shift search unavailable: {data}", self.name)
        if kind != "ok" or not isinstance(data, list):
            return []

        out: List[SearchResult] = []
        for p in data[:max_results]:
            if not isinstance(p, dict):
                continue
            permalink = p.get("permalink") or ""
            url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else (p.get("url") or "")
            ext_url = p.get("url_overridden_by_dest") or p.get("url")
            ptype = "text" if (not ext_url or "reddit.com" in str(ext_url)) else "link"
            out.append(SearchResult(
                url=url,
                title=p.get("title") or "",
                snippet=(p.get("selftext") or "")[:500] or (f"Link: {ext_url}" if ext_url else ""),
                result_type=ptype,
                source="Reddit",
                rights={"cache_ok": True, "display_ok": True, "tos_version": "arctic-shift"},
                provider_meta={
                    "subreddit": p.get("subreddit"),
                    "author": p.get("author"),
                    "score": int(p.get("score") or 0),
                    "num_comments": int(p.get("num_comments") or 0),
                    "metrics_known": archive_metrics_settled(p),
                    "created_utc": int(p.get("created_utc") or 0),
                    "url": ext_url,
                },
            ))
        return out

    async def close(self):
        if self._links is not None:
            await self._links.aclose()
        await super().close()
