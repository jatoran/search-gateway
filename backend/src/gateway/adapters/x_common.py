"""Shared pieces of the ``x`` provider: errors, identifier checks and the canonical post.

Both backends turn a post into one canonical dict (``Post``): ``x_web`` from the data x.com embeds in the
pages it serves logged-out visitors, ``x_api`` from the official X API. ``post_to_result`` turns a ``Post``
into the gateway's ``SearchResult``; its ``provider_meta`` keeps every key of the
retired ``nitter`` provider (``id``, ``permalink``, ``twitter_url``, ``author``, ``date_iso``, ``engagement``,
``media``, ``quote``, ``is_retweet``, ``is_pinned``, ``replying_to``) and adds ``backend``, ``lang``,
``links``, ``in_reply_to_id`` and ``gap_before``.

Errors carry ``public_detail``, a dict safe to show callers (the router copies it into the routing entry and
the ``all_providers_failed`` block), and ``provider_healthy``: True when the provider worked and the answer is
about the account or post itself (it does not exist, is protected, is suspended), so the gateway's circuit
breaker must not count it as a provider failure.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from gateway.adapters.base import ProviderError
from gateway.models.models import SearchResult
from gateway.storage.quotas import ProviderQuotaExceeded

PROVIDER = "x"
HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
POST_ID_RE = re.compile(r"^\d{1,19}$")
SNOWFLAKE_EPOCH_MS = 1288834974657
# x.com's media types -> the names the nitter provider used, which clients store as-is.
MEDIA_TYPES = {"photo": "image", "animated_gif": "gif", "video": "video"}


# ------------------------------------------------------------------ errors
class XError(ProviderError):
    """A failure of the x provider with a caller-safe ``public_detail``."""

    provider_healthy = False

    def __init__(self, status_code: int, code: str, message: str, **detail: Any):
        super().__init__(status_code, f"{code}: {message}", provider=PROVIDER)
        self.code = code
        self.public_detail: Dict[str, Any] = {"code": code, "message": message,
                                              **{k: v for k, v in detail.items() if v is not None}}


class XBadQuery(XError):
    provider_healthy = True

    def __init__(self, message: str, **detail: Any):
        super().__init__(400, "invalid_query", message, **detail)


class XAccountNotFound(XError):
    provider_healthy = True

    def __init__(self, handle: str, source: str):
        super().__init__(404, "account_not_found", f"@{handle} does not exist", handle=handle, source=source)


class XAccountProtected(XError):
    provider_healthy = True

    def __init__(self, handle: str, source: str):
        super().__init__(403, "account_protected", f"@{handle} is protected; its posts are not public",
                         handle=handle, source=source)


class XAccountUnavailable(XError):
    provider_healthy = True

    def __init__(self, handle: str, reason: str, source: str):
        super().__init__(410, "account_unavailable", f"@{handle} is unavailable ({reason})",
                         handle=handle, reason=reason, source=source)


class XPostNotFound(XError):
    provider_healthy = True

    def __init__(self, post_id: str, source: str, reason: Optional[str] = None):
        super().__init__(404, "post_not_found", f"post {post_id} is not available", post_id=post_id,
                         reason=reason, source=source)


class XUnavailable(XError):
    """Neither backend could answer: the logged-out page failed and the API could not stand in."""

    def __init__(self, message: str, **detail: Any):
        super().__init__(503, "upstream_unavailable", message, retry="retry_later", **detail)


class XApiBudgetExhausted(ProviderQuotaExceeded):
    """The logged-out page failed and the X API's daily spending cap cannot cover the stand-in call.

    A ``ProviderQuotaExceeded`` so the router answers 429 with ``Retry-After``, as for every other quota.
    """

    provider_healthy = True

    def __init__(self, *, needed_usd: float, spent_usd: float, budget_usd: float, resets_at: str,
                 retry_after: int, web_failure: Optional[str], handle: Optional[str] = None):
        Exception.__init__(self, "x API daily budget exhausted")
        self.provider = PROVIDER
        self.exhausted: List[Dict[str, Any]] = []
        self.retry_after = max(1, int(retry_after))
        self.detail = {
            "code": "x_api_daily_budget_exhausted",
            "message": "x.com's logged-out page failed and the X API's daily budget cannot cover the stand-in call",
            "provider": PROVIDER,
            "handle": handle,
            "web_failure": web_failure,
            "needed_usd": round(needed_usd, 6),
            "spent_usd": round(spent_usd, 6),
            "budget_usd": round(budget_usd, 6),
            "budget_resets_at": resets_at,
        }
        self.public_detail = self.detail


# ------------------------------------------------------------------ identifiers
def normalize_handle(raw: str) -> str:
    """``@Name``, ``name`` or an x.com / twitter.com profile URL -> ``Name``; anything else is a bad query."""
    q = (raw or "").strip()
    m = re.match(r"^(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/([^/?#]+)", q, re.I)
    if m:
        q = m.group(1)
    q = q.lstrip("@").strip()
    if not HANDLE_RE.match(q):
        raise XBadQuery("expected an X handle (letters, digits, underscore; at most 15)", query=raw[:100])
    return q


def parse_post_query(raw: str) -> tuple[Optional[str], str]:
    """``id``, ``handle/id``, ``handle/status/id`` or a post URL -> (handle or None, id)."""
    q = (raw or "").strip()
    m = re.search(r"(?:^|/)i/(?:web/)?status(?:es)?/(\d{1,19})", q)
    if m:
        return None, m.group(1)
    m = re.search(r"(?:^|/)@?([A-Za-z0-9_]{1,15})/status(?:es)?/(\d{1,19})", q)
    if m:
        return m.group(1), m.group(2)
    m = re.match(r"^@?([A-Za-z0-9_]{1,15})/(\d{1,19})$", q)
    if m:
        return m.group(1), m.group(2)
    if POST_ID_RE.match(q):
        return None, q
    raise XBadQuery("expected a post id, handle/id, or a post URL", query=raw[:100])


def snowflake_ms(post_id: str) -> int:
    return (int(post_id) >> 22) + SNOWFLAKE_EPOCH_MS


def iso_utc(ms: Optional[int]) -> Optional[str]:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def permalink(handle: Optional[str], post_id: str) -> str:
    return f"https://x.com/{handle}/status/{post_id}" if handle else f"https://x.com/i/status/{post_id}"


# ------------------------------------------------------------------ canonical post
@dataclass
class Post:
    id: str
    handle: Optional[str]
    name: Optional[str]
    author_id: Optional[str]
    created_ms: Optional[int]
    text: str
    backend: str                                   # "web" | "api"
    lang: Optional[str] = None
    likes: Optional[int] = None
    retweets: Optional[int] = None
    replies: Optional[int] = None
    quotes: Optional[int] = None
    bookmarks: Optional[int] = None
    views: Optional[int] = None
    media: List[Dict[str, Any]] = field(default_factory=list)
    quote: Optional[Dict[str, Any]] = None         # {id, permalink, author: {handle, fullname}, text}
    links: List[str] = field(default_factory=list)
    is_pinned: bool = False
    in_reply_to_id: Optional[str] = None
    replying_to: List[str] = field(default_factory=list)
    gap_before: bool = False                       # posts between since_id and this one may be missing

    @property
    def sort_key(self) -> int:
        return int(self.id)


def _short(text: str, n: int) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= n else one_line[: n - 1] + "…"


def post_to_result(post: Post, parent_id: Optional[str] = None) -> SearchResult:
    link = permalink(post.handle, post.id)
    who = post.name or post.handle or "X"
    date_iso = iso_utc(post.created_ms if post.created_ms is not None else snowflake_ms(post.id))
    return SearchResult(
        url=link,
        title=f"{who}: {_short(post.text, 80)}" if post.text else who,
        snippet=post.text,
        published_at=date_iso,
        result_type="tweet",
        source=f"@{post.handle}" if post.handle else "X",
        rights={"cache_ok": True, "display_ok": True,
                "tos_version": "x-logged-out-web" if post.backend == "web" else "x-api-v2"},
        provider_meta={
            "id": post.id,
            "permalink": link,
            "twitter_url": link,
            "author": {"handle": post.handle, "fullname": post.name, "id": post.author_id},
            "date_iso": date_iso,
            "lang": post.lang,
            "engagement": {"likes": post.likes, "retweets": post.retweets, "replies": post.replies,
                           "quotes": post.quotes, "bookmarks": post.bookmarks, "views": post.views},
            "media": post.media,
            "quote": post.quote,
            "links": post.links,
            "is_retweet": False,
            "is_pinned": post.is_pinned,
            "replying_to": post.replying_to,
            "in_reply_to_id": post.in_reply_to_id,
            "parent_tweet_id": parent_id,
            "gap_before": post.gap_before,
            "backend": post.backend,
        },
    )


def to_int(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
