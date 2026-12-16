"""
Nitter adapter for Search Gateway.

Scrapes public Nitter instances (xcancel.com, nitter.tiekoetter.com, etc.) to
provide Twitter/X data: user timelines, single tweets with replies, and search.

No API key required. Operates on HTML — the public RSS endpoints on most
instances are gated behind allowlists, so HTML scraping is the working path.

Engagement extraction: replies, retweets, quotes, likes, views.

Multi-upstream fallback configured via NITTER_UPSTREAMS env (comma-separated).
"""

from __future__ import annotations

import os
import re
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Tuple

from urllib.parse import urlencode

import httpx
from gateway.storage.quotas import ProviderQuotaExceeded
from bs4 import BeautifulSoup, Tag

from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError
from gateway.models.models import SearchRequestModel, SearchResult

logger = logging.getLogger(__name__)


# Defaults are instances that answered with Nitter HTML in a headless browser.
# xcancel.com is left out: it asks not to be scraped.
DEFAULT_UPSTREAMS = (
    "https://nitter.tiekoetter.com,"
    "https://nitter.privacyredirect.com,"
    "https://nitter.poast.org"
)

# Renderer signature: async (url) -> (html, http_status). A renderer runs the
# page's JavaScript and returns the final document body. status is informational;
# the adapter relies on body inspection, not just the code.
Renderer = Callable[[str], Awaitable[Tuple[str, int]]]

# Maps Nitter stat-icon CSS classes to canonical engagement field names.
# Verified against xcancel.com (Nitter master, 2026-05): the timeline shows
# 4 stats per tweet — comment, retweet, heart, views. Quote count is not
# rendered in the public template.
_STAT_ICON_MAP = {
    "icon-comment": "replies",
    "icon-retweet": "retweets",
    "icon-quote": "quotes",
    "icon-heart": "likes",
    "icon-views": "views",
    "icon-play": "views",  # legacy fallback for older Nitter builds
}

# Minimum byte length below which a 200 response is presumed to be a bot
# challenge / placeholder rather than a real Nitter page.
_MIN_BODY_LEN = 10_000

_BOT_CHALLENGE_MARKERS = (
    "Making sure you're not a bot",
    "anubis/static",
    "cf-challenge",
    "Just a moment...",
)

_TWEET_ID_RE = re.compile(r"/status/(\d+)")
_K_M_RE = re.compile(r"^([\d.]+)\s*([KMB])$", re.IGNORECASE)


SortMode = Literal["likes", "retweets", "views", "quotes", "replies", "recent", "default"]


@dataclass
class NitterFetchOptions:
    """Tweakable parameters for Nitter fetch operations.

    All fields are optional. Used by fetch_profile and fetch_tweet to let
    callers control what gets pulled and how it's filtered/sorted.
    """
    # Common
    max_tweets: int = 20
    include_stats: bool = True
    include_media: bool = True
    include_quote_tweets: bool = True

    # Profile-specific
    include_replies: bool = False        # use /with_replies endpoint
    include_retweets: bool = True        # keep .retweet-header marked items
    include_pinned: bool = True          # keep .pinned items
    media_only: bool = False             # use /media endpoint

    # Single-tweet-specific (comments thread)
    fetch_comments: bool = True          # include the reply thread
    top_n_comments: Optional[int] = None # cap on returned comments
    sort_comments_by: SortMode = "default"  # default = order Nitter returned
    min_comment_likes: int = 0


class NitterAdapter(NoAuthAdapter):
    """
    Nitter/xcancel adapter for Twitter/X data via HTML scraping.

    Supports:
    - search:social   — keyword search across tweets
    - fetch:profile   — user timeline + profile metadata
    - fetch:tweet     — single tweet with optional reply thread

    Multi-upstream fallback: tries each NITTER_UPSTREAMS entry in order
    on 4xx/5xx, returning the first success.
    """

    name = "nitter"
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )

    def __init__(self, config: Optional[AdapterConfig] = None, renderer: Optional[Renderer] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=20.0))
        raw = os.environ.get("NITTER_UPSTREAMS", DEFAULT_UPSTREAMS)
        self.upstreams: List[str] = [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]
        self._renderer: Optional[Renderer] = renderer

    def set_renderer(self, renderer: Optional[Renderer]) -> None:
        """Inject (or clear) the rendered-fetch callback.

        When set, _fetch_html uses this instead of direct httpx GETs. Nitter
        instances need JavaScript, so calls fail without it.
        """
        self._renderer = renderer

    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:social", "fetch:profile", "fetch:tweet"],
            "filters_supported": ["lang"],
            "options_supported": [
                "max_results",
                "include_replies",
                "include_retweets",
                "include_pinned",
                "include_stats",
                "include_media",
                "include_quote_tweets",
                "media_only",
                "fetch_comments",
                "top_n_comments",
                "sort_comments_by",
                "min_comment_likes",
            ],
        }

    # ---------------------- HTTP / upstream fallback ----------------------

    async def _fetch_html(self, path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
        """Fetch a path against the upstream pool. Returns (html, upstream_used).

        Uses the injected renderer (e.g. Playwright) when available, since Nitter
        instances need JavaScript. Falls back to raw httpx only when no renderer
        is configured (test/dev path).
        """
        last_status = 0
        last_body = ""
        query = urlencode(params) if params else ""
        for base in self.upstreams:
            url = f"{base}{path}" + (f"?{query}" if query else "")
            try:
                if self._renderer is not None:
                    from gateway.util.quota import upstream_call
                    body, status = await upstream_call(self.name, self._renderer, url)
                else:
                    response = await self._request_with_retry(
                        "GET",
                        url,
                        headers=self._default_headers(),
                        params=params,
                        max_retries=1,
                    )
                    body, status = response.text, response.status_code
            except ProviderError as e:
                logger.warning("nitter upstream %s failed: %s", base, e)
                last_status = e.status_code
                continue
            except ProviderQuotaExceeded:
                raise
            except Exception as e:
                logger.warning("nitter upstream %s renderer error: %s", base, e)
                last_status = 500
                continue

            rendered = self._renderer is not None
            if status == 200 or (rendered and body):
                if _looks_like_bot_challenge(body, rendered=rendered):
                    logger.warning(
                        "nitter upstream %s returned a bot-challenge page for %s "
                        "(len=%d, rendered=%s); trying next upstream",
                        base, path, len(body), rendered,
                    )
                    last_status = 200
                    last_body = body[:200]
                    continue
                logger.info(
                    "nitter upstream %s served %s (%d bytes, rendered=%s)",
                    base, path, len(body), rendered,
                )
                return body, base

            logger.warning("nitter upstream %s returned %s for %s", base, status, path)
            last_status = status
            last_body = (body or "")[:200]

        raise ProviderError(
            status_code=last_status or 503,
            message=f"All Nitter upstreams failed for {path}. Last body: {last_body}",
            provider=self.name,
        )

    # ---------------------- Public adapter methods ----------------------

    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search tweets across all of Twitter via Nitter's /search endpoint.

        Honors operation override on req: if operation is fetch:profile or
        fetch:tweet, dispatches to the appropriate fetch method using
        req.query as the identifier (username, or "username/tweet_id").
        """
        operation = (req.operation or "search:social").lower()
        opts = self._options_from_request(req)

        if operation == "fetch:profile":
            username = req.query.lstrip("@").strip()
            data = await self.fetch_profile(username, opts)
            return self._timeline_to_results(data.get("tweets", []), source_username=username)

        if operation == "fetch:tweet":
            user, tweet_id = self._split_tweet_query(req.query)
            data = await self.fetch_tweet(user, tweet_id, opts)
            results = [self._tweet_to_result(data["tweet"])] if data.get("tweet") else []
            results.extend(
                self._tweet_to_result(c, parent_id=tweet_id) for c in data.get("comments", [])
            )
            return results

        # default: search:social
        max_results = (req.options.max_results if req.options and req.options.max_results else 20) or 20
        html, upstream = await self._fetch_html("/search", {"f": "tweets", "q": req.query})
        tweets = self._parse_timeline(html, upstream=upstream, limit=max_results, opts=opts)
        return self._timeline_to_results(tweets)

    async def fetch_profile(
        self,
        username: str,
        opts: Optional[NitterFetchOptions] = None,
    ) -> Dict[str, Any]:
        """
        Fetch a user profile + timeline.

        Returns:
            {
              "profile": {handle, fullname, bio, location, website, joined,
                          stats: {tweets, following, followers, likes},
                          avatar, banner},
              "tweets": [tweet dicts],
              "upstream": str
            }
        """
        opts = opts or NitterFetchOptions()
        username = username.lstrip("@").strip()

        if opts.media_only:
            path = f"/{username}/media"
        elif opts.include_replies:
            path = f"/{username}/with_replies"
        else:
            path = f"/{username}"

        html, upstream = await self._fetch_html(path)
        soup = BeautifulSoup(html, "html.parser")

        profile = self._parse_profile(soup)
        tweets = self._parse_timeline(html, upstream=upstream, limit=opts.max_tweets, opts=opts, soup=soup)

        if not opts.include_retweets:
            tweets = [t for t in tweets if not t.get("is_retweet")]
        if not opts.include_pinned:
            tweets = [t for t in tweets if not t.get("is_pinned")]

        return {"profile": profile, "tweets": tweets, "upstream": upstream}

    async def fetch_tweet(
        self,
        username: str,
        tweet_id: str,
        opts: Optional[NitterFetchOptions] = None,
    ) -> Dict[str, Any]:
        """
        Fetch a single tweet plus its reply thread.

        Returns:
            {
              "tweet": <tweet dict for the main tweet>,
              "comments": [tweet dicts for top-level replies],
              "upstream": str
            }
        """
        opts = opts or NitterFetchOptions()
        username = username.lstrip("@").strip()

        html, upstream = await self._fetch_html(f"/{username}/status/{tweet_id}")
        soup = BeautifulSoup(html, "html.parser")

        main = self._parse_main_tweet(soup, upstream=upstream, opts=opts)

        comments: List[Dict[str, Any]] = []
        if opts.fetch_comments:
            reply_container = soup.select_one(".replies") or soup
            for item in reply_container.select(".timeline-item"):
                # skip the focal tweet itself if it lives inside .replies (shouldn't, but defensive)
                if "main-tweet" in (item.get("class") or []):
                    continue
                tweet = self._parse_timeline_item(item, upstream=upstream, opts=opts)
                if tweet is None:
                    continue
                # engagement.likes may legitimately be None on comments where
                # the stat icon parsed but the value did not — treat as 0.
                if (tweet.get("engagement", {}).get("likes") or 0) < opts.min_comment_likes:
                    continue
                comments.append(tweet)

            comments = self._sort_comments(comments, opts.sort_comments_by)
            if opts.top_n_comments is not None:
                comments = comments[: opts.top_n_comments]

        return {"tweet": main, "comments": comments, "upstream": upstream}

    # ---------------------- Parsing ----------------------

    def _parse_profile(self, soup: BeautifulSoup) -> Dict[str, Any]:
        card = soup.select_one(".profile-card") or soup
        get_text = lambda sel: (card.select_one(sel).get_text(" ", strip=True) if card.select_one(sel) else None)

        handle = get_text(".profile-card-username")
        if handle:
            handle = handle.lstrip("@")

        stats: Dict[str, Optional[int]] = {}
        for li in soup.select(".profile-statlist li"):
            header = li.select_one(".profile-stat-header")
            num = li.select_one(".profile-stat-num")
            if header and num:
                key = header.get_text(strip=True).lower()
                stats[key] = _parse_stat_number(num.get_text(strip=True))

        avatar = soup.select_one(".profile-card-avatar img")
        banner = soup.select_one(".profile-banner img") or soup.select_one(".profile-banner a img")
        website = card.select_one(".profile-website a")

        return {
            "handle": handle,
            "fullname": get_text(".profile-card-fullname"),
            "bio": get_text(".profile-bio"),
            "location": get_text(".profile-location"),
            "website": website.get("href") if website else None,
            "joined": (card.select_one(".profile-joindate span") or {}).get("title") if card.select_one(".profile-joindate span") else get_text(".profile-joindate"),
            "stats": {
                "tweets": stats.get("tweets"),
                "following": stats.get("following"),
                "followers": stats.get("followers"),
                "likes": stats.get("likes"),
            },
            "avatar": _absolutize_twimg(avatar.get("src")) if avatar else None,
            "banner": _absolutize_twimg(banner.get("src")) if banner else None,
        }

    def _parse_main_tweet(self, soup: BeautifulSoup, *, upstream: str, opts: NitterFetchOptions) -> Optional[Dict[str, Any]]:
        focal = soup.select_one(".main-tweet")
        if focal is None:
            return None
        # main-tweet wraps a .timeline-item internally; use the wrapper itself,
        # which has the same structural selectors.
        return self._parse_timeline_item(focal, upstream=upstream, opts=opts, is_main=True)

    def _parse_timeline(
        self,
        html: str,
        *,
        upstream: str,
        limit: int,
        opts: NitterFetchOptions,
        soup: Optional[BeautifulSoup] = None,
    ) -> List[Dict[str, Any]]:
        soup = soup or BeautifulSoup(html, "html.parser")
        items = soup.select(".timeline > .timeline-item, .timeline-item")
        results: List[Dict[str, Any]] = []
        seen_ids: set = set()
        for item in items:
            # Skip nested timeline items inside main-tweet container
            classes = item.get("class") or []
            if "thread-line" in classes:
                continue
            tweet = self._parse_timeline_item(item, upstream=upstream, opts=opts)
            if tweet is None:
                continue
            tid = tweet.get("id")
            if tid and tid in seen_ids:
                continue
            if tid:
                seen_ids.add(tid)
            results.append(tweet)
            if len(results) >= limit:
                break
        return results

    def _parse_timeline_item(
        self,
        item: Tag,
        *,
        upstream: str,
        opts: NitterFetchOptions,
        is_main: bool = False,
    ) -> Optional[Dict[str, Any]]:
        # Permalink + tweet id.
        # Regular timeline items wrap the body in <a class="tweet-link">; the
        # main-tweet container does not, so fall back to the .tweet-date anchor
        # which always points at /<user>/status/<id> (with a #m fragment).
        link_el = (
            item.select_one("a.tweet-link")
            or item.select_one(".tweet-date a")
        )
        permalink = link_el.get("href") if link_el else None
        tweet_id: Optional[str] = None
        if permalink:
            m = _TWEET_ID_RE.search(permalink)
            if m:
                tweet_id = m.group(1)

        # Some unsupported placeholders (e.g. tombstone tweets) lack headers
        header = item.select_one(".tweet-header")
        if header is None and not is_main:
            return None

        # Author
        fullname_el = item.select_one(".fullname")
        username_el = item.select_one(".username")
        author = {
            "fullname": fullname_el.get_text(strip=True) if fullname_el else None,
            "handle": (username_el.get_text(strip=True).lstrip("@") if username_el else None),
        }

        # Date — title attribute on the inner span is the absolute timestamp.
        date_el = item.select_one(".tweet-date a")
        date_iso: Optional[str] = None
        date_relative: Optional[str] = None
        if date_el is not None:
            date_relative = date_el.get_text(strip=True)
            title = date_el.get("title")
            date_iso = _parse_nitter_date(title) if title else None

        # Body
        content_el = item.select_one(".tweet-content")
        text = content_el.get_text(" ", strip=True) if content_el else ""

        # Markers
        is_retweet = item.select_one(".retweet-header") is not None
        is_pinned = item.select_one(".pinned") is not None or "Pinned Tweet" in (item.get_text(" ", strip=True) if item else "")
        replying_to_el = item.select_one(".replying-to")
        replying_to = (
            [a.get_text(strip=True).lstrip("@") for a in replying_to_el.select("a")]
            if replying_to_el
            else []
        )

        # Engagement
        engagement: Dict[str, Optional[int]] = {}
        if opts.include_stats:
            stats_root = item.select_one(".tweet-stats")
            if stats_root is not None:
                for stat in stats_root.select(".tweet-stat"):
                    icon = stat.select_one(".icon-container span") or stat.select_one("[class*='icon-']")
                    field_name = None
                    if icon is not None:
                        for cls in (icon.get("class") or []):
                            if cls in _STAT_ICON_MAP:
                                field_name = _STAT_ICON_MAP[cls]
                                break
                    if not field_name:
                        # Fallback: scan whole stat element for known icon class
                        for cls in stat.get("class") or []:
                            if cls in _STAT_ICON_MAP:
                                field_name = _STAT_ICON_MAP[cls]
                                break
                    if not field_name:
                        continue
                    value_text = stat.get_text(" ", strip=True)
                    engagement[field_name] = _parse_stat_number(value_text)

        # Media
        media: List[Dict[str, Any]] = []
        if opts.include_media:
            for img in item.select(".attachments .attachment.image img"):
                src = img.get("src") or ""
                media.append({"type": "image", "url": _absolutize_twimg(src)})
            for vid in item.select(".attachments .attachment.video"):
                source = vid.select_one("source")
                poster = vid.select_one("img")
                media.append({
                    "type": "video",
                    "url": _absolutize_twimg(source.get("src")) if source and source.get("src") else None,
                    "poster": _absolutize_twimg(poster.get("src")) if poster and poster.get("src") else None,
                })

        # Quoted tweet
        quote: Optional[Dict[str, Any]] = None
        if opts.include_quote_tweets:
            q = item.select_one(".quote")
            if q is not None:
                q_text_el = q.select_one(".quote-text") or q.select_one(".tweet-content")
                q_user_el = q.select_one(".username")
                q_name_el = q.select_one(".fullname")
                q_link_el = q.select_one("a.quote-link")
                q_href = q_link_el.get("href") if q_link_el else None
                q_id: Optional[str] = None
                if q_href:
                    m = _TWEET_ID_RE.search(q_href)
                    if m:
                        q_id = m.group(1)
                quote = {
                    "id": q_id,
                    "permalink": _absolutize_path(q_href, upstream) if q_href else None,
                    "author": {
                        "fullname": q_name_el.get_text(strip=True) if q_name_el else None,
                        "handle": q_user_el.get_text(strip=True).lstrip("@") if q_user_el else None,
                    },
                    "text": q_text_el.get_text(" ", strip=True) if q_text_el else "",
                }

        return {
            "id": tweet_id,
            "permalink": _absolutize_path(permalink, upstream) if permalink else None,
            "twitter_url": (
                f"https://twitter.com/{author['handle']}/status/{tweet_id}"
                if tweet_id and author.get("handle") else None
            ),
            "author": author,
            "date_iso": date_iso,
            "date_relative": date_relative,
            "text": text,
            "is_retweet": is_retweet,
            "is_pinned": is_pinned,
            "replying_to": replying_to,
            "engagement": engagement,
            "media": media,
            "quote": quote,
        }

    # ---------------------- Helpers ----------------------

    def _options_from_request(self, req: SearchRequestModel) -> NitterFetchOptions:
        """Pull tweakable params off SearchRequest options/filters extras.

        SearchOptions has a fixed schema, so callers passing nitter-specific
        knobs via the unified /v1/search endpoint use ``options.return_fields``
        sentinel values like ``"nitter:include_replies"`` — but for code paths
        that hit fetch_profile/fetch_tweet directly, callers pass a
        NitterFetchOptions explicitly. This method is a best-effort bridge for
        the search() entry point.
        """
        opts = NitterFetchOptions()
        if req.options and req.options.max_results:
            opts.max_tweets = req.options.max_results
        return opts

    def _split_tweet_query(self, query: str) -> Tuple[str, str]:
        """Parse 'username/tweet_id' or 'https://twitter.com/u/status/123' from req.query."""
        q = query.strip()
        m = re.search(r"(?:^|/)([A-Za-z0-9_]+)/status/(\d+)", q)
        if m:
            return m.group(1), m.group(2)
        if "/" in q:
            user, _, rest = q.partition("/")
            return user.lstrip("@"), rest.strip("/")
        # Not enough info; treat whole thing as id with empty user — adapter will 404
        return "", q

    def _timeline_to_results(self, tweets: List[Dict[str, Any]], source_username: Optional[str] = None) -> List[SearchResult]:
        return [self._tweet_to_result(t) for t in tweets]

    def _tweet_to_result(self, tweet: Dict[str, Any], parent_id: Optional[str] = None) -> SearchResult:
        author = tweet.get("author") or {}
        handle = author.get("handle") or ""
        url = tweet.get("twitter_url") or tweet.get("permalink") or ""
        title = (
            f"{author.get('fullname') or handle}: {(tweet.get('text') or '')[:80]}"
            if tweet.get("text") else (author.get("fullname") or handle)
        )
        return SearchResult(
            url=url,
            title=title,
            snippet=tweet.get("text"),
            published_at=tweet.get("date_iso"),
            result_type="tweet",
            source=f"@{handle}" if handle else "Nitter",
            rights={"cache_ok": True, "display_ok": True, "tos_version": "nitter-scrape"},
            provider_meta={
                "id": tweet.get("id"),
                "permalink": tweet.get("permalink"),
                "engagement": tweet.get("engagement"),
                "media": tweet.get("media"),
                "quote": tweet.get("quote"),
                "is_retweet": tweet.get("is_retweet"),
                "is_pinned": tweet.get("is_pinned"),
                "replying_to": tweet.get("replying_to"),
                "parent_tweet_id": parent_id,
            },
        )

    def _sort_comments(self, comments: List[Dict[str, Any]], mode: SortMode) -> List[Dict[str, Any]]:
        if mode == "default":
            return comments
        if mode == "recent":
            return sorted(comments, key=lambda c: c.get("date_iso") or "", reverse=True)
        # Engagement-based modes
        return sorted(
            comments,
            key=lambda c: (c.get("engagement") or {}).get(mode) or 0,
            reverse=True,
        )


# =====================  Module-level helpers  =====================

def _parse_stat_number(text: str) -> Optional[int]:
    """Parse Nitter stat strings: '1,234', '1.2K', '12.3M', '5'."""
    if text is None:
        return None
    t = text.strip().replace(",", "")
    if not t:
        return None
    m = _K_M_RE.match(t)
    if m:
        n = float(m.group(1))
        suffix = m.group(2).upper()
        mult = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[suffix]
        return int(n * mult)
    # Plain integer with optional whitespace/punct around it
    digits = re.search(r"-?\d+", t)
    if digits:
        try:
            return int(digits.group(0))
        except ValueError:
            return None
    return None


def _parse_nitter_date(title: str) -> Optional[str]:
    """Convert Nitter's title-attr datetime ('May 20, 2026 · 9:56 PM UTC') to ISO 8601."""
    if not title:
        return None
    cleaned = title.replace("·", "").replace("  ", " ").strip()
    # Try a few formats Nitter has used over the years.
    for fmt in (
        "%b %d, %Y %I:%M %p %Z",
        "%b %d, %Y  %I:%M %p %Z",
        "%B %d, %Y %I:%M %p %Z",
        "%d %b %Y %H:%M:%S %Z",
    ):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.isoformat()
        except ValueError:
            continue
    return None


def _absolutize_path(href: Optional[str], upstream: str) -> Optional[str]:
    if not href:
        return None
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if href.startswith("/"):
        return f"{upstream}{href}"
    return href


def _looks_like_bot_challenge(body: str, rendered: bool = False) -> bool:
    """Detect Anubis / Cloudflare interstitial pages served with a 200 status.

    The size heuristic only applies to raw httpx responses — when a real
    browser renders the page, even legitimate Nitter error pages (e.g.
    "User not found") can be under the size threshold, so we trust the
    marker check alone for rendered HTML.
    """
    if not rendered and len(body) < _MIN_BODY_LEN:
        return True
    head = body[:4000]
    return any(marker in head for marker in _BOT_CHALLENGE_MARKERS)


def _absolutize_twimg(src: Optional[str]) -> Optional[str]:
    """Strip Nitter's /pic/ proxy prefix to get back to pbs.twimg.com URLs."""
    if not src:
        return None
    if src.startswith("/pic/"):
        from urllib.parse import unquote
        return "https://" + unquote(src[len("/pic/"):])
    return src
