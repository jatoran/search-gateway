"""x.com's logged-out pages: the ``x`` provider's free, primary backend.

A logged-out GET of ``x.com/<handle>`` returns a page whose ``<script>`` tags carry x.com's own GraphQL
responses as seroval stream messages (``kind:0,value:"<json string>"``; ``kind:"Result.Ok"`` until
December 2026). The profile response
holds the account (``user_result_by_screen_name``) and its originals timeline
(``profile_user_originals_timeline``): the newest original posts, about five, plus the pinned post; never
replies or reposts. ``x.com/<handle>/status/<id>`` holds the post (``tweet_result_by_rest_id``) and a few
replies (``threaded_conversation_with_injections_v2``, ``conversationthread-*`` entries); without a handle,
``x.com/i/status/<id>`` answers ``307`` to that canonical path, and the one redirect to the same post on
x.com is followed (any other redirect is read as ``http_<status>``). The values are read as
JSON strings; nothing in the page is evaluated. Verified 2026-12-06 on 20 accounts; RSSHub reads the same data
(``lib/routes/twitter/api/logged-out-api``).

Every page read ends in a ``PageRead`` whose ``kind`` says what the page showed:

* ``ok``           the account (or post) and its posts were read
* ``not_found``    HTTP 404 with x.com's own empty answer (``{"data": {}}``): the account does not exist
* ``protected``    the account exists and is protected
* ``unavailable``  x.com answered ``UserUnavailable`` (suspended, deactivated, ...)
* ``post_missing`` a status page without its focal post (deleted, withheld, or from a protected account)
* structural kinds, which mean the page could not be read and the API backstop should answer:
  ``transport`` (no egress reached x.com), ``http_<status>``, ``no_payload`` (no ``Result.Ok`` data: the
  page format changed or x.com served something else), ``no_user``, ``no_timeline``, ``empty`` (a
  readable account whose timeline holds no posts, never trusted as "no posts").

Fetches are paced process-wide (``X_WEB_MIN_INTERVAL_SEC`` between starts), concurrent reads of one page
share a single request, and a page read stays reusable for ``X_WEB_REUSE_SEC``. Egress follows
``X_WEB_EGRESS`` (default ``direct``): ``vpn`` in the list opts in to the VPN route (``GATEWAY_PROXY_URL``), and
with several entries the next one is tried when a read fails.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

from gateway.adapters.x_common import MEDIA_TYPES, Post, to_int
from gateway.util.quota import upstream_call

logger = logging.getLogger(__name__)

BASE = "https://x.com"
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
STATUS_PATH_RE = re.compile(r"^/(?:i(?:/web)?|[A-Za-z0-9_]{1,15})/status/(\d{1,19})/?$")
USER_AGENT =("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")
# The tag is x.com's own enum, written as a name at first and as a number since December 2026. Any tag is accepted
# before a JSON string, and what is not a JSON object is skipped, so the next renaming does not blind the reader.
PAYLOAD_RE = re.compile(r'\bkind:(?:"[\w.]+"|\d+),value:"')
STRUCTURAL_KINDS = ("transport", "no_payload", "no_user", "no_timeline", "empty", "no_post_data")
_SIMPLE_ESC = {'"': '"', "'": "'", "\\": "\\", "/": "/", "n": "\n", "r": "\r", "t": "\t", "b": "\b",
               "f": "\f", "v": "\v", "0": "\0"}


def _log(level: int, msg: str, **fields: Any) -> None:
    logger.log(level, msg, extra={"extra_fields": {"component": "x_web", **fields}})


# ------------------------------------------------------------------ seroval payloads
def _read_js_string(s: str, i: int) -> str:
    """Decode the double-quoted JS string literal whose body starts at ``s[i]``."""
    out: List[str] = []
    n = len(s)
    while i < n:
        c = s[i]
        if c == '"':
            return "".join(out)
        if c != "\\":
            j = i
            while j < n and s[j] not in '"\\':
                j += 1
            out.append(s[i:j])
            i = j
            continue
        e = s[i + 1] if i + 1 < n else ""
        if e in _SIMPLE_ESC:
            out.append(_SIMPLE_ESC[e])
            i += 2
        elif e == "x":
            out.append(chr(int(s[i + 2:i + 4], 16)))
            i += 4
        elif e == "u" and s[i + 2:i + 3] == "{":
            j = s.index("}", i)
            out.append(chr(int(s[i + 3:j], 16)))
            i = j + 1
        elif e == "u":
            out.append(chr(int(s[i + 2:i + 6], 16)))
            i += 6
        elif e == "\n":                     # line continuation
            i += 2
        else:
            out.append(e)
            i += 2
    raise ValueError("unterminated string")


def iter_payloads(html: str) -> Iterator[Dict[str, Any]]:
    """Every GraphQL response embedded in the page, decoded from its JSON string."""
    pos = 0
    while True:
        mark = PAYLOAD_RE.search(html, pos)
        if mark is None:
            return
        k, start = mark.span()
        pos = start
        try:
            raw = _read_js_string(html, start)
            # \uXXXX escapes of the JS layer can leave UTF-16 surrogate halves; join them.
            raw = raw.encode("utf-16", "surrogatepass").decode("utf-16")
            value = json.loads(raw)
        except (ValueError, IndexError) as exc:
            _log(logging.WARNING, "x page payload unreadable", offset=k, error=f"{type(exc).__name__}: {exc}"[:200])
            continue
        if isinstance(value, dict):
            yield value


# ------------------------------------------------------------------ post normalization
def _unwrap(result: Any) -> Optional[Dict[str, Any]]:
    if isinstance(result, dict) and result.get("__typename") == "TweetWithVisibilityResults":
        result = result.get("tweet")
    if isinstance(result, dict) and result.get("__typename") == "Tweet" and result.get("rest_id"):
        return result
    return None


def _entry_tweet(holder: Any) -> Optional[Dict[str, Any]]:
    """The post a timeline entry or a conversation item holds: under ``itemContent`` since December 2026, under
    ``content`` before."""
    holder = holder if isinstance(holder, dict) else {}
    inner = holder.get("itemContent") or holder.get("content") or {}
    return _unwrap((inner.get("tweet_results") or {}).get("result"))


def _user_of(tweet: Dict[str, Any]) -> Dict[str, Any]:
    return ((tweet.get("core") or {}).get("user_results") or {}).get("result") or {}


def _clean_text(text: str, media_ranges: List[Any], url_entities: List[Dict[str, Any]],
                display_range: Any = None) -> Tuple[str, List[str]]:
    """The text x.com displays: inside ``display_text_range`` (which leaves out a reply's leading
    @mentions and the links x.com appends for media and quoted posts), without media t.co links, and
    with the other t.co links expanded."""
    points = list(text)                       # entity indices count code points
    if (isinstance(display_range, list) and len(display_range) == 2
            and all(isinstance(x, int) for x in display_range) and 0 <= display_range[0] <= display_range[1]):
        text = "".join(points[display_range[0]:display_range[1]])
    media_links = set()
    for ind in media_ranges:
        if isinstance(ind, list) and len(ind) == 2 and all(isinstance(x, int) for x in ind):
            link = "".join(points[ind[0]:ind[1]])
            if link.startswith("https://t.co/"):
                media_links.add(link)
    for link in media_links:
        text = text.replace(link, "")
    links: List[str] = []
    for ent in url_entities or []:
        short, full = ent.get("url"), ent.get("expanded_url")
        if short and full:
            text = text.replace(short, full)
            if full not in links:
                links.append(full)
    return text.strip(), links


def _media(entities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for m in entities or []:
        kind = str(m.get("type") or "")
        info = m.get("original_info") or {}
        item: Dict[str, Any] = {"type": MEDIA_TYPES.get(kind, kind),
                                "url": m.get("media_url_https"),
                                "width": info.get("width"), "height": info.get("height")}
        variants = [v for v in ((m.get("video_info") or {}).get("variants") or [])
                    if v.get("content_type") == "video/mp4" and v.get("url")]
        if variants:
            item["poster"] = item["url"]
            item["url"] = max(variants, key=lambda v: v.get("bitrate") or 0)["url"]
            item["duration_ms"] = (m.get("video_info") or {}).get("duration_millis")
        if item["url"]:
            out.append(item)
    return out


def web_post(tweet: Dict[str, Any], *, pinned: bool = False, with_quote: bool = True) -> Post:
    """One logged-out-page post (a GraphQL ``Tweet``) as the canonical ``Post``."""
    details = tweet.get("details") or {}
    user = _user_of(tweet)
    core = user.get("core") or {}
    note = ((tweet.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {}
    media_entities = tweet.get("media_entities2") or []
    if isinstance(note.get("text"), str) and note["text"]:
        text, links = _clean_text(note["text"], [], (note.get("entity_set") or {}).get("urls") or [])
    else:
        text, links = _clean_text(details.get("full_text") or "", [m.get("indices") for m in media_entities],
                                  tweet.get("url_entities") or [], details.get("display_text_range"))
    counts = tweet.get("counts") or {}
    quote = None
    if with_quote:
        q = _unwrap((tweet.get("quoted_tweet_results") or {}).get("result"))
        if q:
            qp = web_post(q, with_quote=False)
            quote = {"id": qp.id, "permalink": f"https://x.com/{qp.handle}/status/{qp.id}" if qp.handle else None,
                     "author": {"handle": qp.handle, "fullname": qp.name}, "text": qp.text}
    reply_user = ((tweet.get("reply_to_user_results") or {}).get("result") or {}).get("core") or {}
    return Post(
        id=str(tweet["rest_id"]),
        handle=core.get("screen_name"),
        name=core.get("name"),
        author_id=str(user["rest_id"]) if user.get("rest_id") else None,
        created_ms=to_int(details.get("created_at_ms")),
        text=text,
        backend="web",
        lang=(tweet.get("legacy") or {}).get("lang"),
        likes=to_int(counts.get("favorite_count")),
        retweets=to_int(counts.get("retweet_count")),
        replies=to_int(counts.get("reply_count")),
        quotes=to_int(counts.get("quote_count")),
        bookmarks=to_int(counts.get("bookmark_count")),
        views=to_int((tweet.get("views") or {}).get("count")),
        media=_media(media_entities),
        quote=quote,
        links=links,
        is_pinned=pinned,
        in_reply_to_id=(tweet.get("reply_to_results") or {}).get("rest_id"),
        replying_to=[reply_user["screen_name"]] if reply_user.get("screen_name") else [],
    )


# ------------------------------------------------------------------ page parsing
@dataclass
class PageRead:
    kind: str
    http_status: Optional[int] = None
    egress: Optional[str] = None
    elapsed_ms: int = 0
    n_bytes: int = 0
    user: Optional[Dict[str, Any]] = None        # {id, handle, name, protected}
    posts: List[Post] = field(default_factory=list)
    focal: Optional[Post] = None                 # status pages
    reason: Optional[str] = None                 # unavailable reason, transport error text
    fetched_at: float = field(default_factory=time.time)

    @property
    def ok(self) -> bool:
        return self.kind == "ok"

    @property
    def structural(self) -> bool:
        return self.kind in STRUCTURAL_KINDS or self.kind.startswith("http_")


def _user_info(result: Dict[str, Any]) -> Dict[str, Any]:
    core = result.get("core") or {}
    privacy = result.get("privacy") or {}
    legacy = result.get("legacy") or {}
    protected = privacy.get("protected") if "protected" in privacy else legacy.get("protected")
    return {"id": str(result["rest_id"]) if result.get("rest_id") else None,
            "handle": core.get("screen_name"), "name": core.get("name"), "protected": protected}


def parse_profile_page(html: str, http_status: int) -> PageRead:
    payloads = list(iter_payloads(html))
    if http_status == 404:
        # x.com's answer for an unknown account: 404 and an empty data object.
        if any(p.get("data") == {} for p in payloads):
            return PageRead("not_found", http_status)
        return PageRead("http_404", http_status, reason="404 without x.com's empty answer")
    if http_status != 200:
        return PageRead(f"http_{http_status}", http_status)
    if not payloads:
        return PageRead("no_payload", http_status)
    user: Optional[Dict[str, Any]] = None
    instructions: Optional[List[Dict[str, Any]]] = None
    for p in payloads:
        res = ((p.get("data") or {}).get("user_result_by_screen_name") or {}).get("result")
        if not isinstance(res, dict):
            continue
        if res.get("__typename") == "UserUnavailable":
            return PageRead("unavailable", http_status, reason=str(res.get("reason") or res.get("message") or "unavailable"))
        info = _user_info(res) if res.get("rest_id") else None
        if info and (user is None or (info.get("protected") is not None and user.get("protected") is None)):
            user = {**(user or {}), **{k: v for k, v in info.items() if v is not None}}
        tl = (res.get("profile_user_originals_timeline") or {}).get("timeline") or {}
        if isinstance(tl.get("instructions"), list):
            instructions = tl["instructions"]
    if user is None:
        return PageRead("no_user", http_status)
    if user.get("protected"):
        return PageRead("protected", http_status, user=user)
    if instructions is None:
        return PageRead("no_timeline", http_status, user=user)
    posts: Dict[str, Post] = {}
    for ins in instructions:
        if not isinstance(ins, dict):
            continue
        pinned = ins.get("__typename") == "TimelinePinEntry"
        entries = ([ins["entry"]] if pinned and isinstance(ins.get("entry"), dict) else []) + list(ins.get("entries") or [])
        for e in entries:
            if not str(e.get("entry_id") or "").startswith("tweet-"):
                continue
            t = _entry_tweet(e.get("content"))
            if t and str(t["rest_id"]) not in posts:
                posts[str(t["rest_id"])] = web_post(t, pinned=pinned)
    if not posts:
        return PageRead("empty", http_status, user=user)
    return PageRead("ok", http_status, user=user, posts=sorted(posts.values(), key=lambda p: p.sort_key, reverse=True))


def parse_status_page(html: str, http_status: int, post_id: str) -> PageRead:
    payloads = list(iter_payloads(html))
    if http_status not in (200, 404):
        return PageRead(f"http_{http_status}", http_status)
    if not payloads:
        return PageRead("no_payload" if http_status == 200 else "http_404", http_status)
    focal: Optional[Post] = None
    replies: Dict[str, Post] = {}
    saw_post_data = False
    for p in payloads:
        data = p.get("data") or {}
        saw_post_data = saw_post_data or "tweet_result_by_rest_id" in data \
            or "threaded_conversation_with_injections_v2" in data
        t = _unwrap((data.get("tweet_result_by_rest_id") or {}).get("result"))
        if t and str(t["rest_id"]) == post_id and focal is None:
            focal = web_post(t)
        conv = data.get("threaded_conversation_with_injections_v2") or {}
        for ins in conv.get("instructions") or []:
            for e in ins.get("entries") or []:
                eid = str(e.get("entry_id") or "")
                content = e.get("content") or {}
                if eid == f"tweet-{post_id}" and focal is None:
                    ft = _entry_tweet(content)
                    if ft:
                        focal = web_post(ft)
                if eid.startswith("conversationthread-"):
                    for item in content.get("items") or []:
                        rt = _entry_tweet(item.get("item"))
                        if rt and str(rt["rest_id"]) != post_id and str(rt["rest_id"]) not in replies:
                            replies[str(rt["rest_id"])] = web_post(rt)
    if focal is None:
        # x.com answered about the post (tombstone, withheld, deleted) versus a page without post data.
        return PageRead("post_missing" if saw_post_data else "no_post_data", http_status)
    return PageRead("ok", http_status, focal=focal, posts=list(replies.values()))


# ------------------------------------------------------------------ fetching
class XWebClient:
    """Paced, single-flight reads of x.com's logged-out pages over the configured egress order."""

    def __init__(self, proxy_url_fn) -> None:
        self._proxy_url_fn = proxy_url_fn          # read late: the registry stamps the proxy after construction
        self.min_interval = float(os.environ.get("X_WEB_MIN_INTERVAL_SEC", "0.5"))
        self.reuse_sec = float(os.environ.get("X_WEB_REUSE_SEC", "60"))
        self.timeout = float(os.environ.get("X_WEB_TIMEOUT_SEC", "15"))
        self.egress_order = [e.strip() for e in os.environ.get("X_WEB_EGRESS", "direct").split(",")
                             if e.strip() in ("vpn", "direct")] or ["direct"]
        self._clients: Dict[str, httpx.AsyncClient] = {}
        self._pace_lock = asyncio.Lock()
        self._next_start = 0.0
        self._inflight: Dict[str, asyncio.Future] = {}
        self._recent: Dict[str, PageRead] = {}
        self.stats = {"fetches": 0, "egress_failovers": 0, "reused": 0, "by_kind": {}}

    def _client(self, egress: str) -> Optional[httpx.AsyncClient]:
        proxy = self._proxy_url_fn() if egress == "vpn" else None
        if egress == "vpn" and not proxy:
            return None
        key = f"{egress}:{proxy or ''}"
        if key not in self._clients:
            self._clients[key] = httpx.AsyncClient(
                timeout=self.timeout, proxy=proxy, follow_redirects=False,
                headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9",
                         "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"})
        return self._clients[key]

    async def _pace(self) -> None:
        async with self._pace_lock:
            now = time.monotonic()
            wait = self._next_start - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_start = max(now, self._next_start) + self.min_interval

    async def _fetch(self, client: httpx.AsyncClient, egress: str, path: str) -> httpx.Response:
        resp = await upstream_call("x", client.get, BASE + path)
        if egress == "vpn":
            try:
                from gateway.util import egress as egress_mod
                egress_mod.record_vpn_request("x")
            except Exception:  # accounting must never fail a read
                pass
        return resp

    @staticmethod
    def _same_post_redirect(path: str, resp: httpx.Response) -> Optional[str]:
        """The path to follow when a status page redirects to the same post on x.com, else None.

        ``/i/status/<id>`` answers 307 to ``/<handle>/status/<id>``. Anything else (a login wall, another
        host, another post, a redirect of a profile page) is not followed and reads as ``http_<status>``."""
        if resp.status_code not in REDIRECT_STATUSES:
            return None
        source = STATUS_PATH_RE.match(path)
        location = resp.headers.get("location")
        if source is None or not location:
            return None
        target = urlsplit(urljoin(BASE + path, location))
        if target.scheme != "https" or target.netloc not in ("x.com", "www.x.com"):
            return None
        m = STATUS_PATH_RE.match(target.path)
        if m is None or m.group(1) != source.group(1) or target.path.rstrip("/") == path.rstrip("/"):
            return None
        return target.path

    async def _get(self, path: str) -> Tuple[Optional[int], str, Optional[str], int, Optional[str]]:
        """(status, body, egress used, elapsed ms, transport error) after trying each egress in order."""
        errors: List[str] = []
        started = time.perf_counter()
        for n, egress in enumerate(self.egress_order):
            client = self._client(egress)
            if client is None:
                errors.append(f"{egress}: not configured")
                continue
            await self._pace()
            try:
                resp = await self._fetch(client, egress, path)
                target = self._same_post_redirect(path, resp)
                if target is not None:
                    _log(logging.INFO, "x page redirect followed", path=path, to=target, egress=egress,
                         status=resp.status_code)
                    self.stats["redirects_followed"] = self.stats.get("redirects_followed", 0) + 1
                    await self._pace()
                    resp = await self._fetch(client, egress, target)
            except httpx.HTTPError as exc:
                errors.append(f"{egress}: {type(exc).__name__}: {str(exc)[:120]}")
                _log(logging.WARNING, "x page transport error", path=path, egress=egress, error=errors[-1])
                if n + 1 < len(self.egress_order):
                    self.stats["egress_failovers"] += 1
                continue
            if resp.status_code in (403, 429) or resp.status_code >= 500:
                # An error answer on this egress: try the next one.
                errors.append(f"{egress}: HTTP {resp.status_code}")
                _log(logging.WARNING, "x page error on egress", path=path, egress=egress, status=resp.status_code)
                if n + 1 < len(self.egress_order):
                    self.stats["egress_failovers"] += 1
                    continue
            return resp.status_code, resp.text, egress, int((time.perf_counter() - started) * 1000), None
        return None, "", None, int((time.perf_counter() - started) * 1000), "; ".join(errors)[:400] or "no egress"

    async def read(self, key: str, path: str, parse) -> PageRead:
        """Read ``path`` once for every concurrent caller of ``key`` and keep it for ``reuse_sec``."""
        recent = self._recent.get(key)
        if recent is not None and time.time() - recent.fetched_at < self.reuse_sec:
            self.stats["reused"] += 1
            return recent
        fut = self._inflight.get(key)
        if fut is not None:
            self.stats["reused"] += 1
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            status, body, egress, ms, transport_error = await self._get(path)
            if status is None:
                page = PageRead("transport", None, reason=transport_error, elapsed_ms=ms)
            else:
                page = parse(body, status)
                page.egress, page.elapsed_ms, page.n_bytes = egress, ms, len(body)
            self.stats["fetches"] += 1
            self.stats["by_kind"][page.kind] = self.stats["by_kind"].get(page.kind, 0) + 1
            if page.ok or not page.structural:
                self._recent[key] = page
                if len(self._recent) > 2000:
                    for k in sorted(self._recent, key=lambda k: self._recent[k].fetched_at)[:500]:
                        self._recent.pop(k, None)
            fut.set_result(page)
            return page
        except asyncio.CancelledError:
            fut.cancel()
            raise
        except Exception as exc:
            fut.set_exception(exc)
            raise
        finally:
            self._inflight.pop(key, None)
            if fut.done() and not fut.cancelled():
                fut.exception()                     # mark retrieved so a lone failure is not logged as unhandled

    async def profile(self, handle: str) -> PageRead:
        return await self.read(f"profile:{handle.lower()}", f"/{handle}", parse_profile_page)

    async def status(self, post_id: str, handle: Optional[str] = None) -> PageRead:
        """The post's page: the canonical ``/<handle>/status/<id>`` when the handle is known (one request),
        else ``/i/status/<id>`` and its redirect."""
        path = f"/{handle}/status/{post_id}" if handle else f"/i/status/{post_id}"
        return await self.read(f"status:{post_id}", path,
                               lambda body, status: parse_status_page(body, status, post_id))

    async def close(self) -> None:
        for c in self._clients.values():
            await c.aclose()
        self._clients.clear()
