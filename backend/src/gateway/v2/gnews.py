"""Google News links: decoding ``news.google.com/rss/articles/<id>`` to the publisher's URL, once for every app.

Google News feed items carry an opaque id; the publisher URL comes only from Google: the article's signature page
(``data-n-a-sg``, ``data-n-a-ts``), then one ``batchexecute`` call (RPC ``Fbv4je``) for many ids. The protocol and
its limits were worked out in use: Google refused an address after about
1,400 decodes in ten minutes, a refusal (HTTP 429 or a redirect to ``/sorry/``) lasted at least twelve hours, and
it always cleared overnight.

So the gateway holds one budget for every app: ``V2_GNEWS_DAILY_DECODES`` signature pages per UTC day (default 600,
one address's budget), signed one at a time ``V2_GNEWS_INTERVAL_S`` apart and sent ten to a decode call,
and the first refusal closes decoding until the next UTC day.
Decoded URLs never change and are kept (``v2_gnews``), so an id is paid for once across all apps. Apps should decode
only the items they keep (``/v2/resolve``), after filtering on the headline.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlsplit

from gateway.storage import storage
from gateway.v2 import urls as url_tools
from gateway.v2.settings import get_settings

logger = logging.getLogger("gateway.v2.gnews")

SIGNATURE_URL = "https://news.google.com/rss/articles/{}?hl=en-US&gl=US&ceid=US:en"
DECODE_ENDPOINT = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
SIG_RE = re.compile(r'data-n-a-sg="([^"]+)"')
TS_RE = re.compile(r'data-n-a-ts="([^"]+)"')
TIMEOUT_S = 20
BATCH = 10          # items per decode call
_initialized_for: Any = None
_lock: Optional[asyncio.Lock] = None
_lock_loop: Any = None


def is_google_news(url: Optional[str]) -> bool:
    p = url_tools.split(url or "")
    return p is not None and (p.hostname or "").lower().endswith("news.google.com") and "/articles/" in p.path


def article_id(url: Optional[str]) -> Optional[str]:
    if not is_google_news(url):
        return None
    parts = urlsplit(url).path.split("/")
    return parts[-1] if len(parts) > 1 and parts[-2] in ("articles", "read") and parts[-1] else None


def strip_publisher(title: Optional[str], publisher: Optional[str]) -> Optional[str]:
    """Google News titles end with `` - Publisher``."""
    t, p = (title or "").strip(), (publisher or "").strip()
    if p and t.endswith(" - " + p):
        t = t[: -len(p) - 3].rstrip()
    return t or None


def _conn():
    global _initialized_for
    conn = storage.db_conn
    if _initialized_for is not conn:
        conn.execute("CREATE TABLE IF NOT EXISTS v2_gnews(article_id TEXT PRIMARY KEY, url TEXT, failure TEXT, "
                     "decoded_at INTEGER NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS v2_gnews_budget(day TEXT PRIMARY KEY, used INTEGER NOT NULL, "
                     "refused_until INTEGER NOT NULL DEFAULT 0)")
        conn.commit()
        _initialized_for = conn
    return conn


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _next_day_ts() -> int:
    now = datetime.now(timezone.utc)
    return int((now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp())


def budget_state() -> Dict[str, Any]:
    row = _conn().execute("SELECT used, refused_until FROM v2_gnews_budget WHERE day=?", (_today(),)).fetchone()
    used, refused_until = (int(row[0]), int(row[1])) if row else (0, 0)
    limit = get_settings().gnews_daily_decodes
    return {"day": _today(), "used": used, "limit": limit, "remaining": max(0, limit - used),
            "refused_until": refused_until or None, "open": refused_until > time.time()}


def _spend(n: int, refused: bool) -> None:
    conn = _conn()
    conn.execute("INSERT INTO v2_gnews_budget(day, used, refused_until) VALUES(?,?,?) ON CONFLICT(day) DO UPDATE SET "
                 "used=used+excluded.used, refused_until=MAX(refused_until, excluded.refused_until)",
                 (_today(), n, _next_day_ts() if refused else 0))
    conn.commit()


FAILURE_RETRY_S = 7 * 86400


def note_refusal() -> None:
    """Google refused this address on some other news.google.com request (a feed fetch answered 429 or its
    "Sorry..." page): close decoding until the next UTC day as well."""
    _spend(0, True)
    logger.warning("google news refused this address", extra={"extra_fields": {"component": "v2_gnews",
                                                                                "until": _next_day_ts()}})


def cached(ids: List[str]) -> Dict[str, Optional[str]]:
    """Known answers: decoded URLs (kept for good) and recent failures (None; retried after a week)."""
    out: Dict[str, Optional[str]] = {}
    conn = _conn()
    cutoff = int(time.time()) - FAILURE_RETRY_S
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for aid, url, at in conn.execute(f"SELECT article_id, url, decoded_at FROM v2_gnews WHERE article_id IN "
                                         f"({','.join('?' * len(chunk))})", chunk).fetchall():
            if url or int(at) >= cutoff:
                out[aid] = url
    return out


def _remember(results: Dict[str, Optional[str]], failures: Dict[str, str]) -> None:
    now = int(time.time())
    conn = _conn()
    conn.executemany("INSERT OR REPLACE INTO v2_gnews(article_id, url, failure, decoded_at) VALUES(?,?,?,?)",
                     [(aid, url, None, now) for aid, url in results.items() if url] +
                     [(aid, None, why, now) for aid, why in failures.items()])
    conn.commit()


def _envelope(item_id: str, ts: str, sig: str, index: int) -> list:
    args = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
            f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{item_id}",{ts},"{sig}"]')
    return ["Fbv4je", args, None, str(index)]


def parse_decode_answer(text: str, count: int) -> Dict[int, str]:
    """``{envelope index: publisher URL}`` from a ``batchexecute`` answer (``)]}'`` then JSON rows)."""
    found: Dict[int, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("[["):
            continue
        try:
            rows = json.loads(line)
        except ValueError:
            continue
        for row in rows:
            if not (isinstance(row, list) and len(row) > 2 and row[0] == "wrb.fr" and row[1] == "Fbv4je"):
                continue
            try:
                url = json.loads(row[2])[1]
            except (TypeError, ValueError, IndexError):
                continue
            tag = row[-1]
            index = int(tag) if isinstance(tag, str) and tag.isdigit() else (1 if count == 1 else None)
            if index is not None and isinstance(url, str) and url.startswith("http"):
                found[index] = url
    return found


def _refused(resp: Any) -> bool:
    return getattr(resp, "status_code", 0) == 429 or "/sorry/" in str(getattr(resp, "url", "") or "")


@dataclass
class DecodeOutcome:
    urls: Dict[str, Optional[str]] = field(default_factory=dict)   # Google News URL -> publisher URL (None: not decoded)
    # Why a link was not decoded: ``decode_failed`` (the link's own: no signature on its page, an answer without its
    # URL, now or within the last week), ``refused`` (Google refused the address; closed until the next UTC day),
    # ``budget_spent`` (the day's budget is used up) or ``deferred`` (over this call's cap, or not reached because of
    # a network or server error); only ``decode_failed`` says anything about the link. ``failure`` holds its reason.
    errors: Dict[str, str] = field(default_factory=dict)
    failure: Dict[str, str] = field(default_factory=dict)
    decoded: int = 0
    from_cache: int = 0
    failed: int = 0
    skipped: int = 0                                               # budget spent, refused, or over this call's cap
    budget: Dict[str, Any] = field(default_factory=dict)


def _get_lock() -> asyncio.Lock:
    """One decode at a time per process, so concurrent requests cannot overspend the budget."""
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock, _lock_loop = asyncio.Lock(), loop
    return _lock


async def decode(urls: List[str], *, max_new: int = 25, session: Any = None) -> DecodeOutcome:
    """Publisher URLs for Google News links: from the store, else decoded within the daily budget (at most
    ``max_new`` new signature pages in this call)."""
    out = DecodeOutcome()
    ids = {u: article_id(u) for u in urls if article_id(u)}
    known = cached(list(set(ids.values())))
    out.urls = {u: known.get(aid) for u, aid in ids.items()}
    out.from_cache = sum(1 for aid in set(ids.values()) if known.get(aid))
    reason: Dict[str, str] = {aid: "decode_failed" for aid in set(ids.values()) if aid in known and not known[aid]}
    why: Dict[str, str] = {aid: _known_failure(aid) for aid in reason}
    todo = [aid for aid in dict.fromkeys(ids.values()) if aid not in known]
    if todo:
        async with _get_lock():
            state = budget_state()
            if state["open"]:
                out.skipped = len(todo)
                reason.update({aid: "refused" for aid in todo})
            else:
                take = todo[:max(0, min(max_new, state["remaining"]))]
                reason.update({aid: "budget_spent" if state["remaining"] < len(todo) and i >= state["remaining"]
                               else "deferred" for i, aid in enumerate(todo[len(take):], start=len(take))})
                out.skipped = len(todo) - len(take)
                if take:
                    decoded, failures, used, refused = await _decode_ids(take, session)
                    _spend(used, refused)
                    _remember(decoded, failures)
                    out.decoded, out.failed = len(decoded), len(failures)
                    out.skipped += len(take) - len(decoded) - len(failures)
                    for aid in todo:
                        if aid in failures:
                            reason[aid], why[aid] = "decode_failed", failures[aid]
                        elif aid not in decoded and (refused or aid in take):
                            reason[aid] = "refused" if refused else "deferred"
                    for u, aid in ids.items():
                        if aid in decoded:
                            out.urls[u] = decoded[aid]
                    logger.info("v2 google news decode", extra={"extra_fields": {
                        "component": "v2_gnews", "asked": len(take), "decoded": len(decoded), "failed": len(failures),
                        "signature_pages": used, "refused": refused}})
    out.errors = {u: reason[aid] for u, aid in ids.items() if not out.urls.get(u) and aid in reason}
    out.errors.update({u: "not_an_article" for u in urls if is_google_news(u) and u not in ids})
    out.failure = {u: why[aid] for u, aid in ids.items() if out.errors.get(u) == "decode_failed" and why.get(aid)}
    out.budget = budget_state()
    return out


def _known_failure(aid: str) -> str:
    row = _conn().execute("SELECT failure FROM v2_gnews WHERE article_id=?", (aid,)).fetchone()
    return (row[0] if row and row[0] else "failed within the last week") + " (retried a week after)"


async def _decode_ids(ids: List[str], session: Any):
    """(decoded {id: url}, failures {id: reason}, signature pages fetched, refused)."""
    s = get_settings()
    own = session is None
    if own:
        from curl_cffi.requests import AsyncSession
        session = AsyncSession(impersonate="chrome")
    decoded: Dict[str, str] = {}
    failures: Dict[str, str] = {}
    used, refused = 0, False
    try:
        # Signed and sent BATCH at a time, which has run every day since 2026-10-10 with no refusal:
        # one decode call carrying more than ten items was never tried.
        for start in range(0, len(ids), BATCH):
            signed: Dict[str, tuple] = {}
            for aid in ids[start:start + BATCH]:
                used += 1
                try:
                    page = await session.get(SIGNATURE_URL.format(aid), timeout=TIMEOUT_S, allow_redirects=True)
                except Exception as e:  # a network error is not the item's fault; it is asked again next time
                    logger.info("google news signature fetch failed: %r", e)
                    await asyncio.sleep(s.gnews_interval_s)
                    continue
                if _refused(page):
                    refused = True
                    break
                if page.status_code >= 400:
                    failures[aid] = f"signature page HTTP {page.status_code}"
                else:
                    sig, ts = SIG_RE.search(page.text or ""), TS_RE.search(page.text or "")
                    if sig and ts:
                        signed[aid] = (ts.group(1), sig.group(1))
                    else:
                        failures[aid] = "no decode signature on the article page"
                await asyncio.sleep(s.gnews_interval_s)
            if refused:
                break
            if not signed:
                continue
            ordered = list(signed)
            envelopes = [_envelope(aid, *signed[aid], i) for i, aid in enumerate(ordered, start=1)]
            try:
                answer = await session.post(DECODE_ENDPOINT, data=f"f.req={quote(json.dumps([envelopes]))}",
                                            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                                            timeout=TIMEOUT_S)
            except Exception as e:  # not the items' fault: they are asked again next time
                logger.info("google news decode call failed: %r", e)
                break
            if _refused(answer):
                refused = True
                break
            if answer.status_code < 400:
                found = parse_decode_answer(answer.text, len(ordered))
                for i, aid in enumerate(ordered, start=1):
                    url = found.get(i)
                    if url and not is_google_news(url) and len(url) <= 2048:
                        decoded[aid] = url
                    else:
                        failures[aid] = "decode answer held no usable URL"
            elif answer.status_code < 500:
                for aid in ordered:
                    failures[aid] = f"decode call HTTP {answer.status_code}"
            else:
                break   # Google's server error: the rest wait for the next call
    finally:
        if own:
            try:
                await session.close()
            except Exception:
                pass
    return decoded, failures, used, refused
