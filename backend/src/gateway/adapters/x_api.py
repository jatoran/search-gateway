"""The official X API v2: the ``x`` provider's paid backstop.

Used only when x.com's logged-out page cannot answer (or to fill a gap in it), always inside the daily
budget kept by ``x_store``. App-only auth: the Bearer token in
``X_API_BEARER_TOKEN`` (the catalog's ``x_api.bearer_env``).

Billing (docs.x.com, "X API pay-per-usage pricing", 2026-12-02): $0.005 per post and $0.010 per user
returned, each resource once per UTC day, and nothing for a response without data. So:

* timelines ask for ``max_results=5`` (the API's minimum) with ``since_id`` whenever the caller has one;
* no billed expansions: quoted posts stay ids (``referenced_tweets``), authors come from the request or
  from ``x.db``; only ``attachments.media_keys`` is expanded, and media are not billed;
* ``exclude=replies,retweets`` still returns the author's own thread continuations (verified 2026-12-06),
  which are kept and marked with ``in_reply_to_id``.

Field names: requests use the long-standing ``tweet.fields`` names (``referenced_tweets``, ``note_tweet``),
which the API still accepts beside the renamed ``post.fields``; ``expansions`` accepts only the old names.
Responses call the repost count ``repost_count`` and views ``impression_count``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import httpx

from gateway.adapters.x_common import MEDIA_TYPES, Post, to_int
from gateway.util.quota import upstream_call

logger = logging.getLogger(__name__)

API = "https://api.x.com/2"
TWEET_FIELDS = ("created_at,public_metrics,entities,attachments,referenced_tweets,note_tweet,lang,"
                "conversation_id,author_id,in_reply_to_user_id,display_text_range")
MEDIA_FIELDS = "type,url,preview_image_url,variants,duration_ms,width,height"
USER_FIELDS = "id,name,username,protected"
TIMELINE_PAGE = 5          # the API's minimum max_results, and about what x.com's free page shows


def _log(level: int, msg: str, **fields: Any) -> None:
    logger.log(level, msg, extra={"extra_fields": {"component": "x_api", **fields}})


class ApiCallError(Exception):
    """The API refused or failed the call itself (auth, credits, rate limit, outage)."""

    def __init__(self, code: str, http_status: Optional[int], message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.http_status = http_status
        self.message = message


class ApiResourceError(Exception):
    """The API answered, and the account or post is the problem: not_found | protected | suspended."""

    def __init__(self, kind: str, message: str):
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message


@dataclass
class ApiPage:
    posts: List[Post] = field(default_factory=list)
    result_count: int = 0
    http_status: int = 200


def _resource_error(errors: List[Dict[str, Any]]) -> Optional[ApiResourceError]:
    for err in errors or []:
        text = " ".join(str(err.get(k) or "") for k in ("title", "detail", "type", "message")).lower()
        if "suspended" in text:
            return ApiResourceError("suspended", str(err.get("detail") or err.get("title"))[:200])
        if "not-authorized" in text or "authorization error" in text or "protected" in text:
            return ApiResourceError("protected", str(err.get("detail") or err.get("title"))[:200])
        if "not found" in text or "resource-not-found" in text or "could not find" in text:
            return ApiResourceError("not_found", str(err.get("detail") or err.get("title"))[:200])
    return None


def _parse_ts(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def api_post(d: Dict[str, Any], media_by_key: Dict[str, Dict[str, Any]], author: Dict[str, Any]) -> Post:
    """One API post as the canonical ``Post``. ``author``: {id, handle, name} known to the caller."""
    note = d.get("note_tweet") or {}
    entities = d.get("entities") or {}
    if note.get("text"):
        text = note["text"]
        url_entities = (note.get("entities") or {}).get("urls") or entities.get("urls") or []
    else:
        text = d.get("text") or ""
        rng = d.get("display_text_range")
        if isinstance(rng, list) and len(rng) == 2 and all(isinstance(x, int) for x in rng):
            text = "".join(list(text)[rng[0]:rng[1]])
        url_entities = entities.get("urls") or []
    links: List[str] = []
    for u in url_entities:
        short, full = u.get("url"), u.get("expanded_url")
        if not short:
            continue
        if u.get("media_key"):
            text = text.replace(short, "")
        elif full:
            text = text.replace(short, full)
            if full not in links:
                links.append(full)
    refs = {r.get("type"): r.get("id") for r in d.get("referenced_tweets") or [] if r.get("id")}
    media: List[Dict[str, Any]] = []
    for key in (d.get("attachments") or {}).get("media_keys") or []:
        m = media_by_key.get(key)
        if not m:
            continue
        kind = str(m.get("type") or "")
        item: Dict[str, Any] = {"type": MEDIA_TYPES.get(kind, kind), "url": m.get("url"),
                                "width": m.get("width"), "height": m.get("height")}
        variants = [v for v in m.get("variants") or [] if v.get("content_type") == "video/mp4" and v.get("url")]
        if variants:
            item["poster"] = m.get("preview_image_url")
            item["url"] = max(variants, key=lambda v: v.get("bit_rate") or v.get("bitrate") or 0)["url"]
            item["duration_ms"] = m.get("duration_ms")
        elif not item["url"]:
            item["url"] = m.get("preview_image_url")
        if item["url"]:
            media.append(item)
    pm = d.get("public_metrics") or {}
    quote_id = refs.get("quoted")
    reply_to = refs.get("replied_to")
    self_reply = bool(reply_to) and str(d.get("in_reply_to_user_id") or "") == str(d.get("author_id") or author.get("id") or "")
    return Post(
        id=str(d["id"]),
        handle=author.get("handle"),
        name=author.get("name"),
        author_id=str(d.get("author_id") or author.get("id") or "") or None,
        created_ms=_parse_ts(d.get("created_at")),
        text=text.strip(),
        backend="api",
        lang=d.get("lang"),
        likes=to_int(pm.get("like_count")),
        retweets=to_int(pm.get("repost_count", pm.get("retweet_count"))),
        replies=to_int(pm.get("reply_count")),
        quotes=to_int(pm.get("quote_count")),
        bookmarks=to_int(pm.get("bookmark_count")),
        views=to_int(pm.get("impression_count")),
        media=media,
        quote={"id": quote_id, "permalink": f"https://x.com/i/status/{quote_id}", "author": None, "text": None}
        if quote_id else None,
        links=links,
        in_reply_to_id=reply_to,
        replying_to=[author["handle"]] if self_reply and author.get("handle") else [],
    )


class XApiClient:
    def __init__(self, bearer: Optional[str], timeout: float = 20.0) -> None:
        self._bearer = (bearer or "").strip() or None
        self._timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        self.last_error: Optional[Dict[str, Any]] = None
        self.last_ok_at: Optional[float] = None

    @property
    def configured(self) -> bool:
        return self._bearer is not None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                headers={"Authorization": f"Bearer {self._bearer}", "User-Agent": "search-gateway"})
        return self._client

    async def _get(self, path: str, params: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """GET with one retry on transport errors and 5xx. Returns (status, json) for 200, or raises
        ``ApiCallError``. Errors never carry the token: messages are built from status and X's problem JSON."""
        last: Optional[ApiCallError] = None
        for attempt in range(2):
            started = time.perf_counter()
            try:
                resp = await upstream_call("x", self._http().get, API + path, params=params)
            except httpx.HTTPError as exc:
                last = ApiCallError("api_unavailable", None, f"{type(exc).__name__}")
                _log(logging.WARNING, "x api transport error", path=path, attempt=attempt + 1, error=type(exc).__name__)
                await asyncio.sleep(0.5)
                continue
            ms = int((time.perf_counter() - started) * 1000)
            rate = {k: resp.headers.get(k) for k in ("x-rate-limit-remaining", "x-rate-limit-reset")}
            try:
                body = resp.json()
            except ValueError:
                body = {}
            if resp.status_code == 200:
                self.last_ok_at = time.time()
                _log(logging.INFO, "x api response", path=path, status=200, ms=ms,
                     result_count=(body.get("meta") or {}).get("result_count"), **rate)
                return 200, body if isinstance(body, dict) else {}
            title = str((body or {}).get("title") or (body or {}).get("detail") or "")[:200] if isinstance(body, dict) else ""
            _log(logging.WARNING, "x api refused", path=path, status=resp.status_code, ms=ms, title=title, **rate)
            if resp.status_code >= 500:
                last = ApiCallError("api_unavailable", resp.status_code, title or f"HTTP {resp.status_code}")
                await asyncio.sleep(0.5)
                continue
            if resp.status_code == 401:
                raise self._fail(ApiCallError("api_unauthorized", 401, "the X API rejected the bearer token"))
            if resp.status_code == 429:
                raise self._fail(ApiCallError("api_rate_limited", 429,
                                              f"X API rate limit; resets at {rate.get('x-rate-limit-reset')}"))
            if resp.status_code == 404 and isinstance(body, dict):
                err = _resource_error((body.get("errors") or []) or [body])
                if err:
                    raise err
            raise self._fail(ApiCallError("api_refused", resp.status_code, title or f"HTTP {resp.status_code}"))
        raise self._fail(last or ApiCallError("api_unavailable", None, "no response"))

    def _fail(self, err: ApiCallError) -> ApiCallError:
        self.last_error = {"at": time.time(), "code": err.code, "http_status": err.http_status, "message": err.message}
        return err

    async def timeline(self, user_id: str, author: Dict[str, Any], *, since_id: Optional[str] = None,
                       until_id: Optional[str] = None, max_results: int = TIMELINE_PAGE) -> ApiPage:
        params: Dict[str, Any] = {"max_results": max(5, min(100, max_results)), "exclude": "replies,retweets",
                                  "tweet.fields": TWEET_FIELDS, "expansions": "attachments.media_keys",
                                  "media.fields": MEDIA_FIELDS}
        if since_id:
            params["since_id"] = since_id
        if until_id:
            params["until_id"] = until_id
        status, body = await self._get(f"/users/{user_id}/tweets", params)
        data = body.get("data") or []
        if not data:
            err = _resource_error(body.get("errors") or [])
            if err:
                raise err
        media_by_key = {m.get("media_key"): m for m in (body.get("includes") or {}).get("media") or []}
        posts = [api_post(d, media_by_key, author) for d in data if d.get("id")]
        return ApiPage(posts=posts, result_count=int((body.get("meta") or {}).get("result_count") or len(posts)),
                       http_status=status)

    async def user_by_username(self, handle: str) -> Dict[str, Any]:
        _, body = await self._get(f"/users/by/username/{handle}", {"user.fields": USER_FIELDS})
        d = body.get("data")
        if not d:
            raise _resource_error(body.get("errors") or []) or ApiResourceError("not_found", f"no user @{handle}")
        return {"id": str(d["id"]), "handle": d.get("username") or handle, "name": d.get("name"),
                "protected": bool(d.get("protected")) if "protected" in d else None}

    async def post(self, post_id: str, author: Dict[str, Any]) -> Post:
        _, body = await self._get(f"/tweets/{post_id}", {"tweet.fields": TWEET_FIELDS,
                                                         "expansions": "attachments.media_keys",
                                                         "media.fields": MEDIA_FIELDS})
        d = body.get("data")
        if not d:
            raise _resource_error(body.get("errors") or []) or ApiResourceError("not_found", f"no post {post_id}")
        media_by_key = {m.get("media_key"): m for m in (body.get("includes") or {}).get("media") or []}
        return api_post(d, media_by_key, author)

    async def check(self) -> Dict[str, Any]:
        """Token check on ``/2/usage/tweets``: usage counts, no billed resource."""
        if not self.configured:
            return {"configured": False}
        try:
            _, body = await self._get("/usage/tweets", {})
            return {"configured": True, "ok": True, "usage_fields": sorted((body.get("data") or {}).keys())}
        except (ApiCallError, ApiResourceError) as exc:
            return {"configured": True, "ok": False, "error": str(exc)[:200]}

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
