"""
Reddit adapter for Search Gateway.

Reddit deprecated unauthenticated .json access, so this adapter authenticates via
OAuth (password grant) against oauth.reddit.com and exposes three capabilities:

  * search()       -> search:social via /v1/search (SearchResult[])
  * listing_raw()  -> raw verbatim listing JSON          (Consumer A)
  * comments_raw() -> raw verbatim [post, comments] array (Consumer A)
  * media_listing()-> normalized, media-resolved posts    (Consumer B)

The token is cached and refreshed proactively (~5 min early), with a
refresh-once-on-401 fallback. raw_json=1 is always set so Reddit does not
HTML-encode URLs/text.
"""

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError
from gateway.util.reddit_media import (
    LinkResolver,
    build_post,
    extract_post_media,
    gallerydl_available,
    link_resolver,
)

logger = logging.getLogger(__name__)


class RedditAdapter(BaseAdapter):
    """OAuth-backed Reddit adapter (password grant)."""

    name = "reddit"
    base_url = "https://oauth.reddit.com"
    token_url = "https://www.reddit.com/api/v1/access_token"

    def __init__(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        user_agent: Optional[str] = None,
        config: Optional[AdapterConfig] = None,
    ):
        super().__init__(config or AdapterConfig(name=self.name, timeout=20.0))
        self.client_id = client_id
        self.client_secret = client_secret
        self.username = username
        self.password = password
        self.user_agent = user_agent or "SearchGateway/1.0"
        self._access_token: Optional[str] = None
        self._token_expires: float = 0.0
        self._token_lock = asyncio.Lock()
        self._links: Optional[LinkResolver] = None
        env = os.environ.get("REDDIT_ENABLE_GALLERYDL", "true").lower()
        self.enable_gallerydl = env in ("1", "true", "yes") and gallerydl_available()
        # Global outbound throttle: all clients share ONE Reddit credential + IP,
        # so cap aggregate request rate here (per-client limits don't protect the
        # shared upstream). ~0.7s between calls ≈ 85/min, safely under ~100 QPM.
        self._throttle_lock = asyncio.Lock()
        self._last_call = 0.0
        self._min_interval = float(os.environ.get("REDDIT_MIN_REQUEST_INTERVAL", "0.7"))

    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:social", "fetch:subreddit", "fetch:post", "fetch:media"],
            "filters_supported": ["subreddit", "time", "sort"],
            "options_supported": ["max_results"],
        }

    # ------------------------------------------------------------------ auth
    async def _get_access_token(self, force: bool = False) -> str:
        if not (self.client_id and self.client_secret and self.username and self.password):
            raise ProviderError(
                status_code=401,
                message="Reddit OAuth credentials missing (REDDIT_CLIENT_ID/SECRET/USERNAME/PASSWORD)",
                provider=self.name,
            )
        async with self._token_lock:
            if not force and self._access_token and time.time() < self._token_expires - 300:
                return self._access_token
            resp = await self.client.post(
                self.token_url,
                auth=(self.client_id, self.client_secret),
                data={"grant_type": "password", "username": self.username, "password": self.password},
                headers={"User-Agent": self.user_agent},
            )
            if resp.status_code >= 400:
                raise ProviderError(
                    status_code=resp.status_code,
                    message=f"Reddit OAuth failed: {resp.text[:300]}",
                    provider=self.name,
                )
            data = resp.json()
            self._access_token = data.get("access_token")
            self._token_expires = time.time() + float(data.get("expires_in", 3600))
            if not self._access_token:
                raise ProviderError(401, "Reddit OAuth returned no access_token", self.name)
            return self._access_token

    async def _throttle(self) -> None:
        """Serialize outbound Reddit API calls to a safe global rate."""
        async with self._throttle_lock:
            wait = self._min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()

    async def _authed_get(self, path: str, params: Dict[str, Any]) -> httpx.Response:
        token = await self._get_access_token()
        url = f"{self.base_url}{path}"
        headers = {"User-Agent": self.user_agent, "Authorization": f"Bearer {token}"}
        await self._throttle()
        resp = await self._request_with_retry("GET", url, headers=headers, params=params)
        if resp.status_code == 401:  # token revoked/expired — refresh once
            token = await self._get_access_token(force=True)
            headers["Authorization"] = f"Bearer {token}"
            await self._throttle()
            resp = await self._request_with_retry("GET", url, headers=headers, params=params)
        return resp

    @staticmethod
    def _split_sort(sort: Optional[str], time_filter: Optional[str]) -> Tuple[str, Optional[str]]:
        sort = (sort or "hot").lower()
        if ":" in sort:
            s, _, t = sort.partition(":")
            return s, (time_filter or t or None)
        return sort, time_filter

    # Reddit 403 "reason" values that mean the *subreddit itself* is unreachable
    # (terminal). A 403 WITHOUT one of these is a gateway/Reddit auth-or-access
    # failure (expired/invalid token, restricted account, rate-limit) and MUST be
    # transient — otherwise a global auth failure makes consumers quarantine every
    # healthy source.
    _TERMINAL_403_REASONS = {
        "private", "banned", "quarantined", "gold_only",
        "gold_restricted", "employees_only",
    }

    def _classify(self, resp: httpx.Response) -> Tuple[str, Any]:
        """Return (kind, payload): kind in {'ok','terminal','transient'}.

        Terminal == this specific subreddit is dead (404 / private / banned /
        quarantined / redirect-to-search), with a specific reason. Everything else
        — bare 403, 401, 429, 5xx, auth failures — is transient so consumers retry
        instead of dropping the source.
        """
        sc = resp.status_code
        if sc == 200:
            try:
                return "ok", resp.json()
            except Exception:
                return "transient", "invalid_json"
        if sc == 404:
            return "terminal", "not_found (404)"
        if sc == 403:
            reason = (self._json_field(resp, "reason") or "").lower()
            if reason in self._TERMINAL_403_REASONS:
                return "terminal", reason
            # Bare 403 with no per-sub reason == gateway-wide auth/access failure
            # (the outage signature), NOT a dead subreddit.
            return "transient", f"403 forbidden (auth/access): {self._body_snippet(resp)}"
        if 300 <= sc < 400:
            loc = resp.headers.get("location") or ""
            if "search" in loc.lower():
                return "terminal", "banned_or_invalid (redirect to subreddit search)"
            return "transient", (f"{sc} redirect -> {loc}" if loc else f"{sc} redirect")
        if sc == 401:
            return "transient", "401 unauthorized (token)"
        return "transient", f"HTTP {sc}"

    @staticmethod
    def _json_field(resp: httpx.Response, key: str) -> Optional[str]:
        try:
            return resp.json().get(key)
        except Exception:
            return None

    @staticmethod
    def _body_snippet(resp: httpx.Response) -> str:
        try:
            return (resp.text or "")[:120].replace("\n", " ")
        except Exception:
            return ""

    def _link_resolver(self) -> Optional[LinkResolver]:
        if self._links is None:
            self._links = link_resolver(self.user_agent)
        return self._links

    # --------------------------------------------------------- raw passthrough
    async def listing_raw(self, subreddit: str, sort: str = "hot",
                          time_filter: Optional[str] = None, limit: int = 100) -> Tuple[str, Any]:
        sort, time_filter = self._split_sort(sort, time_filter)
        params: Dict[str, Any] = {"limit": min(int(limit or 100), 100), "raw_json": 1}
        if sort in ("top", "controversial") and time_filter:
            params["t"] = time_filter
        resp = await self._authed_get(f"/r/{subreddit}/{sort}", params)
        return self._classify(resp)

    async def comments_raw(self, subreddit: str, post_id: str, limit: int = 500,
                           depth: int = 5, sort: str = "top") -> Tuple[str, Any]:
        params = {
            "limit": min(int(limit or 500), 500),
            "depth": int(depth or 5),
            "sort": sort or "top",
            "raw_json": 1,
        }
        resp = await self._authed_get(f"/r/{subreddit}/comments/{post_id}", params)
        return self._classify(resp)

    # ----------------------------------------------------------- media listing
    async def media_listing(self, subreddit: str, sort: str = "hot",
                            time_filter: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
        sort, time_filter = self._split_sort(sort, time_filter)
        limit = int(limit or 100)
        links = self._link_resolver()

        # top:all + large limit -> fan out across time periods, dedupe, rank by score
        if sort == "top" and limit > 100 and time_filter in (None, "all"):
            return await self._media_fanout(subreddit, links, limit)

        posts, kind, reason = await self._media_collect(subreddit, sort, time_filter, links, limit)
        if kind == "terminal":
            return {"subreddit": subreddit, "sort": sort,
                    "error": "subreddit_unavailable", "reason": reason, "posts": []}
        if kind == "transient" and not posts:
            return {"subreddit": subreddit, "sort": sort,
                    "error": "upstream_unavailable", "reason": reason, "posts": [], "_transient": True}
        return {"subreddit": subreddit, "sort": sort, "fetched_at": int(time.time()), "posts": posts}

    async def _media_collect(self, subreddit: str, sort: str, time_filter: Optional[str],
                             links: Optional[LinkResolver], limit: int) -> Tuple[List[Dict[str, Any]], str, Optional[str]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        inspected = 0
        cap = max(limit * 5, 200)
        after: Any = None
        sem = asyncio.Semaphore(6)

        async def work(p):
            async with sem:
                return p, await extract_post_media(p, links, self.enable_gallerydl)

        while len(out) < limit and inspected < cap:
            params: Dict[str, Any] = {"limit": 100, "raw_json": 1, "include_over_18": "on"}
            if after:
                params["after"] = after
            if sort in ("top", "controversial") and time_filter:
                params["t"] = time_filter
            resp = await self._authed_get(f"/r/{subreddit}/{sort}", params)
            kind, data = self._classify(resp)
            if kind == "terminal":
                return [], "terminal", data
            if kind == "transient":
                return out, "transient", data
            children = [c.get("data", {}) for c in data.get("data", {}).get("children", [])
                        if c.get("kind") == "t3"]
            if not children:
                break
            results = await asyncio.gather(*[work(p) for p in children])
            for p, media in results:
                pid = p.get("id")
                if media and pid not in seen:
                    seen.add(pid)
                    out.append(build_post(p, media))
                    if len(out) >= limit:
                        break
            inspected += len(children)
            after = data.get("data", {}).get("after")
            if not after:
                break
        return out[:limit], "ok", None

    async def _media_fanout(self, subreddit: str, links: Optional[LinkResolver], limit: int) -> Dict[str, Any]:
        periods = ["all", "year", "month", "week", "day", "hour"]
        acc: Dict[str, Dict[str, Any]] = {}
        for per in periods:
            posts, kind, reason = await self._media_collect(subreddit, "top", per, links, limit)
            if kind == "terminal":
                return {"subreddit": subreddit, "sort": "top",
                        "error": "subreddit_unavailable", "reason": reason, "posts": []}
            for p in posts:
                acc[p["external_id"]] = p
            if len(acc) >= limit:
                break
        if not acc:
            return {"subreddit": subreddit, "sort": "top",
                    "error": "upstream_unavailable", "reason": "no posts", "posts": [], "_transient": True}
        ranked = sorted(acc.values(), key=lambda p: p.get("score") or 0, reverse=True)[:limit]
        return {"subreddit": subreddit, "sort": "top", "fetched_at": int(time.time()), "posts": ranked}

    # ------------------------------------------------------- search:social (A5)
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)

        params: Dict[str, Any] = {
            "q": req.query,
            "limit": max_results,
            "sort": "relevance",
            "t": "all",
            "raw_json": 1,
            "type": "link",
        }
        path = "/search"
        if req.filters:
            ftime = getattr(req.filters, "time", None)
            if ftime:
                params["t"] = ftime
            fsort = getattr(req.filters, "sort", None)
            if fsort:
                params["sort"] = fsort
            sub = getattr(req.filters, "subreddit", None)
            if sub:
                path = f"/r/{sub}/search"
                params["restrict_sr"] = "1"

        resp = await self._authed_get(path, params)
        kind, data = self._classify(resp)
        if kind != "ok":
            raise ProviderError(
                status_code=503 if kind == "transient" else 404,
                message=f"Reddit search {kind}: {data}",
                provider=self.name,
            )
        return self._parse_posts(data.get("data", {}).get("children", []))

    def _parse_posts(self, children: List[Dict[str, Any]]) -> List[SearchResult]:
        items = []
        for child in children:
            if child.get("kind") != "t3":
                continue
            post = child.get("data", {})
            is_self = post.get("is_self", False)
            domain = post.get("domain", "")
            if is_self:
                post_type = "text"
            elif "imgur" in domain or "i.redd.it" in domain:
                post_type = "image"
            elif "youtu" in domain or "v.redd.it" in domain:
                post_type = "video"
            else:
                post_type = "link"

            snippet = post.get("selftext", "")[:500] if post.get("selftext") else ""
            if not snippet and post.get("url"):
                snippet = f"Link: {post.get('url')}"

            items.append(
                SearchResult(
                    url=f"https://reddit.com{post.get('permalink')}",
                    title=post.get("title"),
                    snippet=snippet,
                    result_type=post_type,
                    source="Reddit",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "reddit-2025"},
                    provider_meta={
                        "id": post.get("id"),
                        "subreddit": post.get("subreddit"),
                        "author": post.get("author"),
                        "score": post.get("score"),
                        "upvote_ratio": post.get("upvote_ratio"),
                        "num_comments": post.get("num_comments"),
                        "created_utc": post.get("created_utc"),
                        "is_self": is_self,
                        "url": post.get("url"),
                        "thumbnail": post.get("thumbnail"),
                        "flair": post.get("link_flair_text"),
                        "raw": post,
                    },
                )
            )
        return items

    async def close(self):
        if self._links is not None:
            await self._links.aclose()
        await super().close()
