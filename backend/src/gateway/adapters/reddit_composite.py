"""
Reddit *composite* backend — the default since 2026-09-18 (``REDDIT_BACKEND=auto``).

The problem it solves
---------------------
No Reddit source that needs no account is sufficient alone:

* **Live site** (``reddit_live.py``) — logged-out www.reddit.com read through
  one headless Chromium session. Real scores, comment counts and Reddit's own
  ranking, but only ~25 posts or ~25 comments per request, no media manifests,
  and a budget of 225 requests per 10-minute window.
* **Arctic Shift** (``reddit_arctic.py``) has full objects — bodies, comment
  trees, gallery/video manifests — and an unmetered API, but it records each
  post ~25s after creation (score 1, no comments) and only refreshes it ~36h
  later, so every number on a fresh post is a placeholder. It also stalls
  without warning: on 2026-09-18 it served 10-hour-old posts with HTTP 200 for
  half a day.
* **Reddit's Atom feeds** (``reddit_rss.py``) are live to the minute and include
  Reddit-wide search, but carry no scores, no comment threading, no media
  manifests, and allow *one request per 60 seconds per IP*.

This adapter presents one ``reddit`` provider to the router, so every consumer
of the gateway keeps calling
``/v1/reddit/*`` unchanged and gets the best available answer.

Routing policy
--------------
================  ==========================================================
Operation         Policy
================  ==========================================================
listing           Live first: Reddit's ranking and numbers, with each post's
                  full object taken from the archive in one bulk lookup (a
                  post the archive lacks is built from the live element). The
                  same lookup cross-checks the archive for a stall. When the
                  live session cannot answer (budget, block, markup change),
                  the archive/RSS path below serves instead.
listing fallback  Archive first. Its freshest post is measured on every call;
(hot/new/rising)  if that lag exceeds ``REDDIT_ARCTIC_STALE_AFTER_SECONDS`` the
                  feed is probed and the two are *compared*, which is what
                  distinguishes "the archive stalled" from "this subreddit is
                  quiet". A confirmed stall flips to RSS-first for
                  ``REDDIT_HEALTH_TTL_SECONDS``.
listing fallback  Archive first — a ranked historical window is what an archive
(top/contro.)     is *for*. RSS is the fallback.
comments          Archive tree (threaded, complete bodies), with the live top
                  ~25 comments' scores laid over it and any it lacks grafted
                  in. Live-only when the archive does not have the post; RSS
                  (flat bodies) when neither does.
posts by id       Archive bulk lookup with recently seen live numbers laid
                  over it. No live budget: it serves re-reads of posts old
                  enough for the archive's numbers to have settled.
media             Archive first (galleries/video need manifests RSS lacks).
                  RSS is a degraded fallback when the archive is unreachable.
search            Reddit-wide queries go to RSS (the archive cannot do them);
                  scoped queries prefer whichever backend is healthy.
================  ==========================================================

Metrics honesty: every post carries ``_metrics_known``. It is True only for
live numbers (also remembered for ``REDDIT_LIVE_METRICS_TTL_SECONDS`` and
reapplied to archive/RSS answers) or archive numbers after the archive's second
fetch. Placeholders are never presented as measurements. ``_metrics_measured_at``
(epoch seconds) dates the numbers, so a consumer holding two readings of the
same post can keep the later one.

Every response carries a ``_gateway`` block (``source``, ``lag_seconds``,
``stale``, ``metrics_known``) so a consumer *can* see the difference, without
having to change anything if it does not care. ``/v1/admin/reddit-health``
exposes the same state for operators.
"""

import asyncio
import logging
import os
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Set, Tuple

from gateway.adapters.base import AdapterConfig, BaseAdapter, ProviderError
from gateway.adapters.reddit_arctic import (
    ArcticShiftAdapter,
    archive_metrics_measured_at,
    archive_metrics_settled,
)
from gateway.adapters.reddit_live import RedditLiveAdapter
from gateway.adapters.reddit_rss import RedditRssAdapter
from gateway.models.models import SearchRequestModel, SearchResult

logger = logging.getLogger(__name__)

_FRESHNESS_SORTS = ("hot", "new", "rising", "best")
_UNSET = object()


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


class ArchiveHealth:
    """Observed liveness of the archive backend, shared across all subreddits.

    Deliberately global rather than per-subreddit: a stall affects the whole
    archive, and one confirmed observation should immediately protect every other
    consumer instead of each subreddit paying its own probe.
    """

    def __init__(self, ttl: float):
        self.ttl = ttl
        self.state = "unknown"        # unknown | healthy | degraded | down
        self.lag_seconds: Optional[float] = None
        self.reason: Optional[str] = None
        self.checked_at: float = 0.0
        self.transitions = 0

    def expired(self) -> bool:
        return (time.time() - self.checked_at) > self.ttl

    def prefer_rss(self) -> bool:
        return self.state in ("degraded", "down") and not self.expired()

    def usable(self) -> bool:
        return self.state != "down" or self.expired()

    def record(self, state: str, lag: Optional[float] = None, reason: Optional[str] = None) -> None:
        changed = state != self.state
        self.state = state
        self.lag_seconds = lag
        self.reason = reason
        self.checked_at = time.time()
        if changed:
            self.transitions += 1
            log = logger.warning if state in ("degraded", "down") else logger.info
            log(
                "reddit: archive backend %s (lag=%s reason=%s) — routing updated",
                state,
                f"{lag:.0f}s" if lag is not None else "n/a",
                reason or "-",
            )

    def snapshot(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "lag_seconds": round(self.lag_seconds, 1) if self.lag_seconds is not None else None,
            "reason": self.reason,
            "checked_seconds_ago": round(time.time() - self.checked_at, 1) if self.checked_at else None,
            "ttl_seconds": self.ttl,
            "prefer_rss": self.prefer_rss(),
            "transitions": self.transitions,
        }


class RedditCompositeAdapter(BaseAdapter):
    """One ``reddit`` provider backed by the live site, the archive and the Atom feeds."""

    name = "reddit"
    base_url = "https://www.reddit.com"

    def __init__(self, user_agent: Optional[str] = None, config: Optional[AdapterConfig] = None,
                 archive: Optional[ArcticShiftAdapter] = None,
                 rss: Optional[RedditRssAdapter] = None,
                 live: Any = _UNSET):
        super().__init__(config or AdapterConfig(name=self.name))
        self.archive = archive if archive is not None else ArcticShiftAdapter(user_agent=user_agent)
        self.rss = rss if rss is not None else RedditRssAdapter(user_agent=user_agent)
        if live is _UNSET:
            live = RedditLiveAdapter() if _envbool("REDDIT_LIVE_ENABLED", True) else None
        self.live: Optional[RedditLiveAdapter] = live

        self._stale_after = _envfloat("REDDIT_ARCTIC_STALE_AFTER_SECONDS", 3 * 3600.0)
        self._lag_tolerance = _envfloat("REDDIT_ARCTIC_LAG_TOLERANCE_SECONDS", 1800.0)
        self._probe_wait = _envfloat("REDDIT_RSS_PROBE_MAX_WAIT", 75.0)
        # Comments are per-post and therefore unbounded in volume; they may only
        # use the feed's budget when it is idle, or they would starve listings.
        self._comment_wait = _envfloat("REDDIT_RSS_COMMENT_MAX_WAIT", 5.0)
        self._backfill = _envbool("REDDIT_METRICS_BACKFILL", True)
        self._backfill_max = max(1, _envint("REDDIT_METRICS_BACKFILL_MAX", 100))
        self._health = ArchiveHealth(_envfloat("REDDIT_HEALTH_TTL_SECONDS", 300.0))
        # Live numbers seen in listings, reapplied to archive/RSS answers about
        # the same posts (comments payloads, fallback listings).
        self._live_metrics: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()
        self._live_metrics_ttl = _envfloat("REDDIT_LIVE_METRICS_TTL_SECONDS", 3600.0)
        self._live_metrics_max = max(100, _envint("REDDIT_LIVE_METRICS_CACHE_MAX", 5000))
        # Archive comment scores settle ~36h after the post; past this age the
        # live overlay is not worth a request from the budget.
        self._live_comments_max_age = _envfloat("REDDIT_LIVE_COMMENTS_MAX_AGE_HOURS", 48.0) * 3600.0
        self._tasks: Set[asyncio.Task] = set()
        self.route_counts: Dict[str, int] = {}

        logger.info(
            "RedditCompositeAdapter ready: live=%s stale_after=%.0fs lag_tolerance=%.0fs "
            "health_ttl=%.0fs probe_wait=%.0fs backfill=%s",
            self.live is not None, self._stale_after, self._lag_tolerance, self._health.ttl,
            self._probe_wait, self._backfill,
        )

    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:social", "fetch:subreddit", "fetch:post", "fetch:media"],
            "filters_supported": ["subreddit", "author", "time", "sort"],
            "options_supported": ["max_results"],
        }

    # ----------------------------------------------------------------- helpers
    def _route(self, op: str, source: str) -> None:
        key = f"{op}:{source}"
        self.route_counts[key] = self.route_counts.get(key, 0) + 1

    @staticmethod
    def _is_freshness_sort(sort: Optional[str]) -> bool:
        s = (sort or "hot").lower().partition(":")[0]
        return s in _FRESHNESS_SORTS

    @staticmethod
    def _children(payload: Any) -> List[Dict[str, Any]]:
        try:
            return payload["data"]["children"] or []
        except (KeyError, TypeError):
            return []

    @staticmethod
    def _post_of(payload: Any) -> Optional[Dict[str, Any]]:
        """The t3 object at the head of a ``[post, comments]`` payload."""
        try:
            data = payload[0]["data"]["children"][0]["data"]
        except (KeyError, IndexError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    @classmethod
    def _newest_created(cls, payload: Any) -> Optional[int]:
        stamps = [
            (c.get("data") or {}).get("created_utc") or 0
            for c in cls._children(payload)
        ]
        stamps = [s for s in stamps if s]
        return max(stamps) if stamps else None

    @classmethod
    def _lag_of(cls, payload: Any) -> Optional[float]:
        newest = cls._newest_created(payload)
        return None if newest is None else max(0.0, time.time() - newest)

    def _stamp(self, payload: Any, source: str, lag: Optional[float],
               metrics_known: Optional[bool] = None, **extra: Any) -> Any:
        """Attach provenance without disturbing the Reddit-native shape.

        ``_gateway`` sits beside ``kind``/``data`` on the listing envelope, so a
        consumer walking ``data.children`` is unaffected. For listings, recently
        seen live numbers are reapplied first, and ``metrics_known`` is derived
        from the posts themselves: True only when every post's numbers are real.
        """
        if isinstance(payload, dict):
            children = self._children(payload)
            posts = [c.get("data") for c in children if isinstance(c.get("data"), dict)]
            self._apply_cached_metrics(posts)
            if metrics_known is None:
                metrics_known = bool(posts) and all(p.get("_metrics_known") is True for p in posts)
        block = {
            "source": source,
            "lag_seconds": round(lag, 1) if lag is not None else None,
            # A live answer is current by definition; its newest post's age only
            # says how busy the subreddit is.
            "stale": bool(source != "live" and lag is not None and lag > self._stale_after),
            "metrics_known": bool(metrics_known),
            "archive_state": self._health.state,
            **extra,
        }
        if isinstance(payload, dict):
            payload["_gateway"] = block
        elif isinstance(payload, list) and payload and isinstance(payload[0], dict):
            payload[0]["_gateway"] = block
        return payload

    def _spawn(self, coro, label: str) -> None:
        """Fire-and-forget background work, with the task kept alive and logged."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.warning("reddit: background %s failed: %s: %s", label, type(exc).__name__, exc)

        task.add_done_callback(_done)

    # ------------------------------------------------------- live metric memory
    def _remember_metrics(self, post: Dict[str, Any]) -> None:
        if post.get("score") is None or post.get("num_comments") is None:
            return
        pid = post["id"]
        self._live_metrics[pid] = (time.time(), {
            "score": post["score"],
            "num_comments": post["num_comments"],
            "upvote_ratio": post.get("upvote_ratio"),
        })
        self._live_metrics.move_to_end(pid)
        while len(self._live_metrics) > self._live_metrics_max:
            self._live_metrics.popitem(last=False)

    def _apply_cached_metrics(self, posts: List[Dict[str, Any]]) -> int:
        """Replace placeholder numbers with live ones seen recently; returns count."""
        now = time.time()
        applied = 0
        for post in posts:
            if not isinstance(post, dict) or post.get("_metrics_known") is True:
                continue
            hit = self._live_metrics.get(post.get("id"))
            if not hit:
                continue
            seen_at, m = hit
            age = now - seen_at
            if age >= self._live_metrics_ttl:
                continue
            post["score"] = post["ups"] = m["score"]
            post["num_comments"] = m["num_comments"]
            if m.get("upvote_ratio") is not None:
                post["upvote_ratio"] = m["upvote_ratio"]
            post["_metrics_known"] = True
            post["_metrics_source"] = "live_cache"
            post["_metrics_age_seconds"] = round(age)
            post["_metrics_measured_at"] = int(seen_at)
            applied += 1
        return applied

    # -------------------------------------------------------- metrics backfill
    async def _backfill_metrics(self, payload: Any) -> bool:
        """Fill RSS posts' numbers from the archive in one bulk call.

        Returns True when every post in the page ended up with real numbers.
        Archive numbers count as real only after its second fetch (~36h); before
        that they are copied (they beat the feed's zeros) but stay flagged
        ``_metrics_known: False``. A stalled archive can never publish a
        confident number.
        """
        if not self._backfill or not self._health.usable():
            return False
        children = self._children(payload)[: self._backfill_max]
        ids = [(c.get("data") or {}).get("id") for c in children]
        ids = [i for i in ids if i]
        if not ids:
            return False

        kind, data = await self.archive._get("/api/posts/ids", {"ids": ",".join(ids)})
        if kind != "ok" or not isinstance(data, list):
            logger.info("reddit: metrics backfill unavailable (%s)", str(data)[:120])
            if kind == "transient":
                self._health.record("down", reason=f"backfill: {str(data)[:120]}")
            return False

        by_id = {p.get("id"): p for p in data if isinstance(p, dict)}
        filled = 0
        for child in children:
            post = child.get("data") or {}
            src = by_id.get(post.get("id"))
            if not src:
                continue
            score = src.get("score")
            if score is None:
                continue
            post["score"] = int(score)
            post["ups"] = int(src.get("ups") if src.get("ups") is not None else score)
            post["num_comments"] = int(src.get("num_comments") or 0)
            post["over_18"] = bool(src.get("over_18"))
            post["spoiler"] = bool(src.get("spoiler"))
            post["stickied"] = bool(src.get("stickied"))
            if src.get("link_flair_text"):
                post["link_flair_text"] = src.get("link_flair_text")
            settled = archive_metrics_settled(src)
            post["_metrics_known"] = settled
            post["_metrics_measured_at"] = archive_metrics_measured_at(src)
            if settled:
                post["_metrics_source"] = "archive"
                filled += 1

        logger.info("reddit: metrics backfill settled %d/%d posts from the archive", filled, len(children))
        return filled == len(children) and filled > 0

    # ------------------------------------------------------------ probing
    async def _probe_archive(self, subreddit: str) -> None:
        """Re-measure archive freshness in the background while RSS serves traffic."""
        kind, payload = await self.archive.listing_raw(subreddit, "new", None, 25)
        if kind != "ok":
            self._health.record("down", reason=f"probe: {str(payload)[:120]}")
            return
        lag = self._lag_of(payload)
        if lag is None:
            return
        if lag <= self._stale_after:
            self._health.record("healthy", lag, reason="probe")
        else:
            self._health.record("degraded", lag, reason=f"probe: newest post {lag / 3600:.1f}h old")

    # ------------------------------------------------------------ listing
    async def listing_raw(self, subreddit: str, sort: str = "hot",
                          time_filter: Optional[str] = None, limit: int = 100) -> Tuple[str, Any]:
        live_kind: Optional[str] = None
        if self.live is not None:
            live_kind, result = await self._listing_live(subreddit, sort, time_filter, limit)
            if live_kind == "ok":
                return live_kind, result
            logger.info("reddit: live listing for r/%s unavailable (%s: %s); serving from the archive path",
                        subreddit, live_kind, str(result)[:160])

        if self._is_freshness_sort(sort) and self._health.prefer_rss():
            kind, payload = await self._listing_rss_first(subreddit, sort, time_filter, limit)
        else:
            kind, payload = await self._listing_archive_first(subreddit, sort, time_filter, limit)

        if live_kind == "empty" and kind == "ok" and self.live is not None:
            lag = self._lag_of(payload)
            # Recent archive posts where the live page showed none means the live
            # session is not seeing the full page.
            if lag is not None and lag < 3 * 86400:
                self.live.note_suspect_empty(subreddit)
        return kind, payload

    async def _archive_lookup(self, ids: List[str]) -> Optional[Dict[str, Dict[str, Any]]]:
        """Full archive objects for ``ids`` in one call; None when the archive failed."""
        if not ids:
            return {}
        kind, data = await self.archive._get("/api/posts/ids", {"ids": ",".join(ids[:100])})
        if kind != "ok" or not isinstance(data, list):
            if kind == "transient":
                self._health.record("down", reason=f"bulk lookup: {str(data)[:120]}")
            logger.info("reddit: archive bulk lookup unavailable (%s: %s)", kind, str(data)[:120])
            return None
        return {p.get("id"): p for p in data if isinstance(p, dict) and p.get("id")}

    def _assess_archive_from_live(self, subreddit: str, posts: List[Dict[str, Any]],
                                  archived: Dict[str, Dict[str, Any]]) -> None:
        """Use the bulk lookup as a stall detector, since live answers skip the probe.

        A healthy archive holds every post within seconds, so posts older than the
        lag tolerance that it lacks are evidence of a stall. A subreddit the
        archive holds nothing for at all proves nothing (it may simply not index
        that subreddit), so it is not judged.
        """
        if not any(p["id"] in archived for p in posts):
            return
        now = time.time()
        old = [p for p in posts
               if p.get("created_utc") and now - p["created_utc"] > self._lag_tolerance
               and not p.get("stickied")]
        if not old:
            return
        missing = [p for p in old if p["id"] not in archived]
        if len(missing) >= 2 and len(missing) * 2 >= len(old):
            youngest_missing = min(now - p["created_utc"] for p in missing)
            self._health.record(
                "degraded", youngest_missing,
                reason=(f"r/{subreddit}: {len(missing)}/{len(old)} live posts older than "
                        f"{self._lag_tolerance / 60:.0f}m are missing from the archive"),
            )
        else:
            self._health.record("healthy", None,
                                reason=f"r/{subreddit}: live cross-check {len(old) - len(missing)}/{len(old)}")

    @staticmethod
    def _post_from_live(p: Dict[str, Any], subreddit: str) -> Dict[str, Any]:
        """A Reddit-shaped t3 built from a live element, for posts the archive lacks."""
        pid = p["id"]
        sub = p.get("subreddit") or subreddit
        permalink = p.get("permalink") or f"/r/{sub}/comments/{pid}/"
        url = p.get("url") or f"https://www.reddit.com{permalink}"
        created = int(p.get("created_utc") or 0)
        is_self = bool(p.get("is_self"))
        return {
            "id": pid,
            "name": f"t3_{pid}",
            "title": p.get("title") or "",
            "author": p.get("author") or "[deleted]",
            "subreddit": sub,
            "subreddit_name_prefixed": f"r/{sub}",
            "permalink": permalink,
            "url": url,
            "url_overridden_by_dest": url,
            "domain": p.get("domain") or (f"self.{sub}" if is_self else ""),
            "score": p.get("score") or 0,
            "ups": p.get("score") or 0,
            "num_comments": p.get("num_comments") or 0,
            "upvote_ratio": p.get("upvote_ratio"),
            "created_utc": created,
            "created": created,
            "over_18": bool(p.get("over_18")),
            "spoiler": bool(p.get("spoiler")),
            "stickied": bool(p.get("stickied")),
            "locked": False,
            "is_self": is_self,
            "is_gallery": bool(p.get("is_gallery")),
            "is_video": bool(p.get("is_video")),
            "link_flair_text": p.get("flair"),
            "thumbnail": None,
            "distinguished": None,
            "post_hint": None,
            "selftext": (p.get("selftext") or "") if is_self else "",
            "selftext_html": p.get("selftext_html") if is_self else None,
            "_source": "live",
            "_metrics_known": False,
        }

    @staticmethod
    def _overlay_live(base: Dict[str, Any], p: Dict[str, Any], archived: bool) -> Dict[str, Any]:
        """Live numbers and flags over a post object; everything else is kept."""
        out = dict(base)
        if p.get("score") is not None:
            out["score"] = out["ups"] = p["score"]
        if p.get("num_comments") is not None:
            out["num_comments"] = p["num_comments"]
        if p.get("upvote_ratio") is not None:
            out["upvote_ratio"] = p["upvote_ratio"]
        out["stickied"] = bool(p.get("stickied"))
        out["over_18"] = bool(out.get("over_18")) or bool(p.get("over_18"))
        out["spoiler"] = bool(out.get("spoiler")) or bool(p.get("spoiler"))
        if p.get("flair") and not out.get("link_flair_text"):
            out["link_flair_text"] = p["flair"]
        live_known = p.get("score") is not None and p.get("num_comments") is not None
        if live_known:
            out["_metrics_known"] = True
            out["_metrics_source"] = "live"
            out["_metrics_measured_at"] = int(time.time())
        else:
            out["_metrics_known"] = bool(base.get("_metrics_known"))
            out["_metrics_source"] = "archive" if out["_metrics_known"] else None
        out["_source"] = "live+archive" if archived else "live"
        return out

    async def _listing_live(self, subreddit: str, sort: str, time_filter: Optional[str],
                            limit: int) -> Tuple[str, Any]:
        kind, posts = await self.live.listing(subreddit, sort, time_filter, limit)
        if kind != "ok":
            return kind, posts

        archived = await self._archive_lookup([p["id"] for p in posts])
        if archived is not None:
            self._assess_archive_from_live(subreddit, posts, archived)
        archived = archived or {}

        children = []
        for p in posts:
            raw = archived.get(p["id"])
            if raw is not None:
                base = self.archive._normalize_post(raw, subreddit)
            else:
                base = self._post_from_live(p, subreddit)
            children.append({"kind": "t3", "data": self._overlay_live(base, p, raw is not None)})
            self._remember_metrics(p)

        payload = {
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
        in_archive = sum(1 for p in posts if p["id"] in archived)
        self._route("listing", "live")
        return "ok", self._stamp(payload, "live", self._lag_of(payload),
                                 archive_coverage=f"{in_archive}/{len(posts)}")

    async def _listing_archive_first(self, subreddit: str, sort: str,
                                     time_filter: Optional[str], limit: int) -> Tuple[str, Any]:
        kind, payload = await self.archive.listing_raw(subreddit, sort, time_filter, limit)

        if kind == "transient":
            self._health.record("down", reason=str(payload)[:160])
            logger.warning("reddit: archive listing failed for r/%s, falling back to RSS", subreddit)
            return await self._listing_rss_first(subreddit, sort, time_filter, limit,
                                                 archive_fallback=(kind, payload))
        if kind == "terminal":
            # The archive's index is not authoritative about what exists on Reddit
            # (new or re-opened subreddits lag it), so confirm against the feed
            # before telling a consumer the subreddit is gone.
            rss_kind, rss_payload = await self.rss.listing_raw(
                subreddit, sort, time_filter, limit, max_wait=self._probe_wait
            )
            if rss_kind == "ok":
                logger.info("reddit: r/%s missing from the archive but live on RSS", subreddit)
                await self._backfill_metrics(rss_payload)
                self._route("listing", "rss")
                return "ok", self._stamp(rss_payload, "rss", self._lag_of(rss_payload))
            self._route("listing", "archive")
            return kind, payload

        lag = self._lag_of(payload)
        if not self._is_freshness_sort(sort):
            # A windowed/ranked query answers a different question; its newest
            # post says nothing about archive liveness.
            self._route("listing", "archive")
            return "ok", self._stamp(payload, "archive", lag)

        if lag is not None and lag <= self._stale_after:
            self._health.record("healthy", lag)
            self._route("listing", "archive")
            return "ok", self._stamp(payload, "archive", lag)

        # Either the archive stalled or this subreddit is simply quiet. Only the
        # live feed can tell the two apart, so spend one request finding out.
        logger.info(
            "reddit: archive listing for r/%s looks stale (newest %s) — probing RSS",
            subreddit, f"{lag / 3600:.1f}h old" if lag is not None else "empty page",
        )
        rss_kind, rss_payload = await self.rss.listing_raw(
            subreddit, sort, time_filter, limit, max_wait=self._probe_wait
        )
        if rss_kind != "ok":
            logger.info("reddit: RSS probe unavailable (%s: %s); serving the archive page",
                        rss_kind, str(rss_payload)[:120])
            self._route("listing", "archive")
            return "ok", self._stamp(payload, "archive", lag)

        rss_lag = self._lag_of(rss_payload)
        archive_newest = self._newest_created(payload) or 0
        rss_newest = self._newest_created(rss_payload) or 0
        behind = rss_newest - archive_newest

        if rss_newest and behind > self._lag_tolerance:
            self._health.record(
                "degraded", behind,
                reason=f"r/{subreddit}: live feed is {behind / 3600:.1f}h ahead of the archive",
            )
            await self._backfill_metrics(rss_payload)
            self._route("listing", "rss")
            return "ok", self._stamp(rss_payload, "rss", rss_lag)

        # The feed agrees with the archive: the subreddit is quiet, not stalled.
        self._health.record("healthy", lag, reason=f"r/{subreddit} is quiet; feed agrees")
        self._route("listing", "archive")
        return "ok", self._stamp(payload, "archive", lag)

    async def _listing_rss_first(self, subreddit: str, sort: str, time_filter: Optional[str],
                                 limit: int,
                                 archive_fallback: Optional[Tuple[str, Any]] = None) -> Tuple[str, Any]:
        kind, payload = await self.rss.listing_raw(subreddit, sort, time_filter, limit)
        if kind == "ok":
            await self._backfill_metrics(payload)
            if self._health.expired():
                self._spawn(self._probe_archive(subreddit), "archive probe")
            self._route("listing", "rss")
            return "ok", self._stamp(payload, "rss", self._lag_of(payload))

        # RSS could not answer. Stale archive data beats no data, so fall back —
        # honestly stamped, so a consumer that cares can see it. An archive answer
        # the caller already has is reused: asking a failing archive again right
        # away only doubles the wait.
        if archive_fallback is not None:
            fb_kind, fb_payload = archive_fallback
        else:
            fb_kind, fb_payload = await self.archive.listing_raw(subreddit, sort, time_filter, limit)
        if fb_kind == "ok":
            logger.info("reddit: RSS unavailable for r/%s (%s), serving the archive page",
                        subreddit, kind)
            self._route("listing", "archive")
            return "ok", self._stamp(fb_payload, "archive", self._lag_of(fb_payload))
        if fb_kind == "terminal":
            # Only the archive's verdict says a subreddit is gone; the feed's 404
            # is its answer for live subreddits too.
            self._route("listing", "archive")
            return "terminal", fb_payload
        self._route("listing", "none")
        if kind == "throttled":
            # Our own 1/min feed budget, not an upstream failure: propagated as its
            # own kind so the router answers 429 + Retry-After (or serves a stale
            # cache entry) without tripping the circuit breaker.
            return kind, payload
        if kind == "retry_later":
            # The feed said nothing usable; the archive's failure is the answer.
            return fb_kind, f"{fb_payload}; feed: {payload}"
        return kind, payload

    # ------------------------------------------------------------ comments
    def _wants_live_comments(self, post: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
        if self.live is None:
            return False, "disabled"
        created = (post or {}).get("created_utc") or 0
        if created and time.time() - created > self._live_comments_max_age:
            return False, "skipped_old_post"
        if not self.live.can_serve("comments"):
            return False, "skipped_budget"
        return True, "requested"

    @staticmethod
    def _comment_from_live(c: Dict[str, Any], subreddit: str, post_id: str,
                           parent_fullname: str, depth: int) -> Dict[str, Any]:
        created = int(c.get("created_utc") or 0)
        return {
            "id": c["id"],
            "name": f"t1_{c['id']}",
            "parent_id": parent_fullname,
            "link_id": f"t3_{post_id}",
            "subreddit": subreddit,
            "author": c.get("author") or "[deleted]",
            "body": c.get("body") or "",
            "body_html": c.get("body_html"),
            "score": c.get("score"),
            "ups": c.get("score") or 0,
            "created_utc": created,
            "created": created,
            "depth": depth,
            "distinguished": c.get("distinguished"),
            "stickied": False,
            "is_submitter": bool(c.get("is_submitter")),
            "permalink": c.get("permalink") or "",
            "replies": "",
            "_source": "live",
            "_score_live": c.get("score") is not None,
        }

    @staticmethod
    def _resort_forest(children: List[Dict[str, Any]], sort: str) -> None:
        """Re-order every level with the archive's comparator after scores changed."""
        t1 = [ch["data"] for ch in children
              if isinstance(ch, dict) and ch.get("kind") == "t1" and isinstance(ch.get("data"), dict)]
        rest = [ch for ch in children if not (isinstance(ch, dict) and ch.get("kind") == "t1")]
        ordered = ArcticShiftAdapter._sort_comments(t1, sort)
        children[:] = [{"kind": "t1", "data": d} for d in ordered] + rest
        for d in ordered:
            rep = d.get("replies")
            if isinstance(rep, dict):
                RedditCompositeAdapter._resort_forest((rep.get("data") or {}).setdefault("children", []), sort)

    def _merge_live_comments(self, forest: List[Dict[str, Any]], live: List[Dict[str, Any]],
                             subreddit: str, post_id: str, max_depth: int, limit: int,
                             sort: str) -> Tuple[int, int]:
        """Lay live scores over ``forest`` and graft in live comments it lacks.

        Returns ``(overlaid, grafted)``. Live comments arrive parents-first, so a
        reply's parent is always indexed before the reply. A reply whose parent
        is in neither source is attached at the top level rather than pointing
        at a comment the consumer will never receive.
        """
        index: Dict[str, Dict[str, Any]] = {}

        def walk(children: List[Any]) -> None:
            for ch in children:
                if not isinstance(ch, dict) or ch.get("kind") != "t1":
                    continue
                d = ch.get("data") or {}
                if d.get("id"):
                    index[d["id"]] = d
                rep = d.get("replies")
                if isinstance(rep, dict):
                    walk((rep.get("data") or {}).get("children") or [])

        walk(forest)
        total = len(index)
        overlaid = grafted = 0
        for c in live:
            node = index.get(c["id"])
            if node is not None:
                if c.get("score") is not None:
                    node["score"] = node["ups"] = c["score"]
                    node["_score_live"] = True
                    overlaid += 1
                continue
            if total >= limit:
                continue
            parent = index.get(c["parent"][3:]) if c.get("parent") else None
            depth = int(parent.get("depth") or 0) + 1 if parent is not None else 0
            if depth > max_depth:
                continue
            parent_fullname = f"t1_{parent['id']}" if parent is not None else f"t3_{post_id}"
            node = self._comment_from_live(c, subreddit, post_id, parent_fullname, depth)
            wrapped = {"kind": "t1", "data": node}
            if parent is not None:
                rep = parent.get("replies")
                if not isinstance(rep, dict):
                    rep = {"kind": "Listing", "data": {"children": [], "after": None, "before": None}}
                    parent["replies"] = rep
                rep.setdefault("data", {}).setdefault("children", []).append(wrapped)
            else:
                forest.append(wrapped)
            index[c["id"]] = node
            total += 1
            grafted += 1
        if overlaid or grafted:
            self._resort_forest(forest, sort)
        return overlaid, grafted

    def _comments_from_live(self, subreddit: str, post_id: str, live: List[Dict[str, Any]],
                            max_depth: int, limit: int, sort: str) -> Any:
        """A ``[post, comments]`` payload for a post the archive does not hold."""
        post = {
            "id": post_id,
            "name": f"t3_{post_id}",
            "subreddit": subreddit,
            "subreddit_name_prefixed": f"r/{subreddit}",
            "permalink": f"/r/{subreddit}/comments/{post_id}/",
            "score": 0,
            "ups": 0,
            "num_comments": len(live),
            "selftext": "",
            "_source": "live",
            "_metrics_known": False,
        }
        forest: List[Dict[str, Any]] = []
        self._merge_live_comments(forest, live, subreddit, post_id, max_depth, limit, sort)
        return [
            {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": post}],
                                         "after": None, "before": None}},
            {"kind": "Listing", "data": {"children": forest, "after": None, "before": None}},
        ]

    async def comments_raw(self, subreddit: str, post_id: str, limit: int = 500,
                           depth: int = 5, sort: str = "top") -> Tuple[str, Any]:
        """Archive tree with live scores over it; live-only or RSS when the archive lacks the post.

        Comments are the highest-volume operation (one call per post), so they
        draw on the live budget only above ``REDDIT_LIVE_COMMENT_RESERVE`` and
        only for posts young enough that the archive's scores are placeholders.
        The RSS feed (one request per minute, gateway-wide) is consulted only
        when a slot is free within ``REDDIT_RSS_COMMENT_MAX_WAIT``.
        """
        max_depth = max(0, int(depth if depth is not None else 5))
        limit = max(1, int(limit or 500))
        kind, payload = await self.archive.comments_raw(subreddit, post_id, limit, depth, sort)
        if kind == "transient":
            self._health.record("down", reason=f"comments: {str(payload)[:120]}")

        post = self._post_of(payload) if kind == "ok" else None
        wanted, live_status = self._wants_live_comments(post)
        live_comments: Optional[List[Dict[str, Any]]] = None
        if wanted:
            live_kind, live_result = await self.live.comments(subreddit, post_id)
            if live_kind == "ok":
                live_comments = live_result
                live_status = "ok"
            else:
                live_status = f"unavailable_{live_kind}"
                logger.info("reddit: live comments for %s unavailable (%s: %s)",
                            post_id, live_kind, str(live_result)[:120])
        self._route("comments_live", live_status)

        if kind == "ok":
            overlaid = grafted = 0
            if live_comments:
                forest = payload[1].setdefault("data", {}).setdefault("children", [])
                overlaid, grafted = self._merge_live_comments(
                    forest, live_comments, subreddit, post_id, max_depth, limit, sort)
            if post is not None:
                self._apply_cached_metrics([post])
            self._route("comments", "archive")
            return "ok", self._stamp(
                payload, "archive", None,
                metrics_known=bool(post and post.get("_metrics_known") is True),
                live_comments={"status": live_status, "overlaid": overlaid, "grafted": grafted},
            )

        if live_comments:
            logger.info("reddit: %s not in the archive (%s); serving live comments", post_id, kind)
            live_payload = self._comments_from_live(subreddit, post_id, live_comments,
                                                    max_depth, limit, sort)
            live_post = self._post_of(live_payload)
            if live_post is not None:
                self._apply_cached_metrics([live_post])
            self._route("comments", "live")
            return "ok", self._stamp(
                live_payload, "live", None,
                metrics_known=bool(live_post and live_post.get("_metrics_known") is True),
                live_comments={"status": live_status, "overlaid": 0, "grafted": len(live_comments)},
            )

        logger.info("reddit: archive comments for %s -> %s (%s); trying RSS",
                    post_id, kind, str(payload)[:100])
        rss_kind, rss_payload = await self.rss.comments_raw(subreddit, post_id, limit, depth, sort,
                                                            max_wait=self._comment_wait)
        if rss_kind == "ok":
            rss_post = self._post_of(rss_payload)
            if rss_post is not None:
                self._apply_cached_metrics([rss_post])
            self._route("comments", "rss")
            return "ok", self._stamp(
                rss_payload, "rss", None,
                metrics_known=bool(rss_post and rss_post.get("_metrics_known") is True),
                live_comments={"status": live_status, "overlaid": 0, "grafted": 0},
            )
        logger.info("reddit: rss comments for %s -> %s (%s)", post_id, rss_kind, str(rss_payload)[:100])
        self._route("comments", "none")
        return kind, payload

    # ------------------------------------------------------------ posts by id
    async def posts_by_ids(self, ids: List[str]) -> Tuple[str, Any]:
        """Current numbers for known posts, for consumers re-reading them after the fact.

        Archive objects from one bulk lookup, with live numbers seen within
        ``REDDIT_LIVE_METRICS_TTL_SECONDS`` laid over them. Spends no live budget:
        the use case is reading a post's settled score once it is ~36h old, which
        is exactly when the archive's second fetch has made its numbers real.
        """
        kind, payload = await self.archive.posts_by_ids(ids)
        if kind != "ok":
            if kind == "transient":
                self._health.record("down", reason=f"posts lookup: {str(payload)[:120]}")
            self._route("posts", "none")
            logger.info("reddit: posts lookup for %d ids unavailable (%s: %s)",
                        len(ids), kind, str(payload)[:120])
            return kind, payload

        posts = [c["data"] for c in self._children(payload)]
        from_live = self._apply_cached_metrics(posts)
        found = {p.get("id") for p in posts}
        missing = [i for i in ids if i not in found]
        known = sum(1 for p in posts if p.get("_metrics_known") is True)
        self._route("posts", "archive")
        logger.info("reddit: posts lookup found %d/%d, %d with real numbers (%d from the live cache)",
                    len(posts), len(ids), known, from_live)
        return "ok", self._stamp(payload, "archive", None,
                                 requested=len(ids), found=len(posts),
                                 metrics_known_count=known, missing=missing)

    # ------------------------------------------------------------ media
    def _serve_archive_media(self, result: Dict[str, Any], sort: str) -> Dict[str, Any]:
        self._route("media", "archive")
        result.setdefault("source", "archive")
        result["archive_state"] = self._health.state
        posts = result.get("posts") or []
        if posts:
            # A stalled archive still has the manifests RSS lacks, so it stays the
            # best media source — but the page is old, and saying so keeps the
            # router from pinning it in cache for the full TTL. Measured from the
            # page itself, since health may not have been probed yet.
            newest = max((p.get("created_at") or 0) for p in posts)
            lag = max(0.0, time.time() - newest) if newest else None
            result["lag_seconds"] = round(lag, 1) if lag is not None else None
            result["stale"] = bool(lag is not None and lag > self._stale_after
                                   and self._is_freshness_sort(sort))
        return result

    async def media_listing(self, subreddit: str, sort: str = "hot",
                            time_filter: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
        """Media needs the manifests only the archive carries, so it leads here.

        RSS can resolve direct/external media but not reddit galleries or native
        video, so it is tried when the archive has no posts to give. Only the
        archive's ``subreddit_verdict`` can make the answer
        ``subreddit_unavailable``: the feed answers 404 for live subreddits too
        (measured 2026-11-29), so when neither source has posts the archive's own
        answer stands — an honest empty page, or ``upstream_unavailable`` (503)
        that consumers retry.
        """
        archive_result: Optional[Dict[str, Any]] = None
        if not self._health.prefer_rss() or not self._is_freshness_sort(sort):
            archive_result = await self.archive.media_listing(subreddit, sort, time_filter, limit)
            if archive_result.get("posts"):
                return self._serve_archive_media(archive_result, sort)
            if archive_result.get("error") == "subreddit_unavailable":
                self._route("media", "archive")
                return archive_result
            logger.info("reddit: archive media for r/%s gave no posts (%s), trying RSS",
                        subreddit, archive_result.get("reason") or "empty page")

        rss_result = await self.rss.media_listing(subreddit, sort, time_filter, limit,
                                                  max_wait=self._probe_wait)
        if rss_result.get("posts"):
            self._route("media", "rss")
            rss_result["archive_state"] = self._health.state
            return rss_result

        if archive_result is None:
            archive_result = await self.archive.media_listing(subreddit, sort, time_filter, limit)
            if archive_result.get("posts"):
                return self._serve_archive_media(archive_result, sort)
        if archive_result.get("error") == "subreddit_unavailable" or not archive_result.get("error"):
            # The archive's verdict, or its alive-but-no-media page.
            return self._serve_archive_media(archive_result, sort)

        self._route("media", "none")
        rss_reason = rss_result.get("reason") or "no media posts"
        logger.info("reddit: no media for r/%s from either source (archive: %s; feed: %s)",
                    subreddit, archive_result.get("reason"), rss_reason)
        if rss_result.get("_throttled") and not archive_result.get("_retry_later"):
            # Both failed and the feed's own budget is what stopped it: keep the
            # established 429 + Retry-After answer.
            return rss_result
        failure = dict(archive_result)
        failure["reason"] = f"{archive_result.get('reason')}; feed: {rss_reason}"
        return failure

    # ------------------------------------------------------------ search
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        subreddit = author = None
        if req.filters:
            subreddit = getattr(req.filters, "subreddit", None)
            author = getattr(req.filters, "author", None)

        if not subreddit and not author:
            # Reddit-wide keyword search: only the feed can do this at all.
            self._route("search", "rss")
            return await self.rss.search(req)

        order = ("rss", "archive") if self._health.prefer_rss() else ("archive", "rss")
        last_error: Optional[Exception] = None
        for source in order:
            backend = self.archive if source == "archive" else self.rss
            try:
                results = await backend.search(req)
            except ProviderError as e:
                if e.status_code == 400:
                    raise  # a bad request stays bad on the other backend
                last_error = e
                if source == "archive":
                    self._health.record("down", reason=f"search: {e}")
                logger.info("reddit: %s search failed (%s); trying the other backend", source, e)
                continue
            self._route("search", source)
            return results
        raise last_error or ProviderError(503, "no reddit backend answered", self.name)

    # ------------------------------------------------------------ health
    def retry_after_seconds(self) -> int:
        return self.rss.retry_after_seconds()

    def health(self) -> Dict[str, Any]:
        return {
            "backend": "auto",
            "live": self.live.health() if self.live is not None else {"enabled": False},
            "archive": {**self._health.snapshot(),
                        "stats": dict(getattr(self.archive, "stats", {}) or {})},
            "rss": self.rss.health(),
            "routes": dict(self.route_counts),
            "live_metrics_cached": len(self._live_metrics),
            "thresholds": {
                "stale_after_seconds": self._stale_after,
                "lag_tolerance_seconds": self._lag_tolerance,
                "probe_max_wait_seconds": self._probe_wait,
                "comment_max_wait_seconds": self._comment_wait,
                "live_metrics_ttl_seconds": self._live_metrics_ttl,
                "live_comments_max_age_seconds": self._live_comments_max_age,
            },
        }

    async def close(self):
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.live is not None:
            await self.live.close()
        await self.archive.close()
        await self.rss.close()
        await super().close()
