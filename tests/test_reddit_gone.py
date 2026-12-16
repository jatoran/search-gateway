"""When may the gateway tell a consumer a subreddit is gone?

Only when a source that can tell says so: the archive's ``subreddit_verdict``
(absent from its subreddit index, or listed there as private, and nothing
archived recently). Everything else, an archive that ran out of time and a feed
404 in particular, is a retryable 503. The 2026-11-29 incident: r/woodworking
(alive, 300 posts synced minutes earlier) was answered ``subreddit_unavailable /
HTTP 404`` after the archive slept a 56 s rate-limit hint past its 45 s media
budget and the RSS fallback answered 404, which Reddit's feed now answers for
every subreddit.

Offline: the archive's HTTP layer and the feed are scripted.
"""

import asyncio
import re
import time

import pytest

from gateway.adapters import reddit_arctic
from gateway.adapters.reddit_arctic import ArcticShiftAdapter, RetryLater, Verdict
from gateway.adapters.reddit_composite import RedditCompositeAdapter
from gateway.adapters.reddit_rss import RedditRssAdapter

# A consumer's terminal test on the reason: a
# `subreddit_unavailable` whose reason matches this disables the source.
CONSUMER_TERMINAL = re.compile(r"\b404\b|not found|banned|private|redirect to subreddit search", re.I)

DAY = 86400


# ------------------------------------------------------------------ helpers
class FakeResponse:
    def __init__(self, status, data=None, text=None, headers=None):
        self.status_code = status
        self._data = data
        self.text = text if text is not None else ("" if data is None else "json")
        self.headers = headers or {}

    def json(self):
        return {"data": self._data}


def _script_http(monkeypatch, responses, calls=None):
    """Make the archive's httpx client answer from ``responses`` in order."""
    queue = list(responses)

    class FakeClient:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            if calls is not None:
                calls.append((url, dict(params or {})))
            return queue.pop(0)

    monkeypatch.setattr(reddit_arctic.httpx, "AsyncClient", FakeClient)


@pytest.fixture
def sleeps(monkeypatch):
    """Record every archive backoff instead of sleeping."""
    waits = []
    monkeypatch.setattr(ArcticShiftAdapter, "_backoff", staticmethod(_recording_backoff(waits)))
    return waits


def _recording_backoff(waits):
    real = ArcticShiftAdapter._backoff

    async def backoff(wait, deadline):
        if deadline is not None and time.monotonic() + wait >= deadline - 1.0:
            return await real(wait, deadline)  # refuses without sleeping
        waits.append(wait)
        return True

    return backoff


def _archive():
    a = ArcticShiftAdapter()
    a._min_interval = 0
    return a


def _post(pid, age_s, url="https://i.redd.it/x.jpg"):
    created = int(time.time() - age_s)
    return {"id": pid, "title": pid, "subreddit": "sub", "url": url, "created_utc": created,
            "retrieved_on": created + 30, "score": 1, "permalink": f"/r/sub/comments/{pid}/"}


# ------------------------------------------------------- archive rate limits
@pytest.mark.asyncio
async def test_a_slow_down_422_gets_a_short_backoff_not_the_window_reset(monkeypatch, sleeps):
    """The incident's first step: a 422 'slow down' carrying x-ratelimit-reset: 56
    was slept for 56 s. The next request seconds later succeeds (measured)."""
    slow_down = FakeResponse(422, text='{"data":null,"error":"Timeout. Maybe slow down a bit"}',
                             headers={"x-ratelimit-reset": "56"})
    _script_http(monkeypatch, [slow_down, FakeResponse(200, data=[{"id": "a"}])])
    a = _archive()
    kind, data = await a._get("/api/posts/search", {"subreddit": "sub"})
    assert kind == "ok" and data == [{"id": "a"}]
    assert sleeps and max(sleeps) < 10, sleeps
    assert a.stats["slow_down_422"] == 1


@pytest.mark.asyncio
async def test_a_real_429_waits_for_the_reset_but_never_past_the_callers_deadline(monkeypatch, sleeps):
    limited = FakeResponse(429, text="rate limited", headers={"x-ratelimit-reset": "56"})
    _script_http(monkeypatch, [limited, FakeResponse(200, data=[])])
    a = _archive()
    kind, data = await a._get("/api/posts/search", {"subreddit": "sub"})
    assert kind == "ok" and sleeps == [56.0], "no deadline: wait for the window as documented"

    sleeps.clear()
    _script_http(monkeypatch, [limited])
    kind, data = await a._get("/api/posts/search", {"subreddit": "sub"},
                              deadline=time.monotonic() + 45)
    assert kind == "retry_later" and isinstance(data, RetryLater)
    assert data.retry_after == 56.0 and sleeps == [], "a wait past the deadline is not started"


# ------------------------------------------------------------- the verdict
def _verdict_archive(index, posts, kind="ok"):
    """An archive whose index and post lookups are scripted per endpoint."""
    a = _archive()
    a.calls = []

    async def fake_get(path, params, deadline=None):
        a.calls.append(path)
        if kind != "ok":
            return kind, "archive down"
        return "ok", index if path == "/api/subreddits/search" else posts

    a._get = fake_get
    return a


@pytest.mark.asyncio
async def test_a_live_subreddit_in_the_index_is_never_gone():
    a = _verdict_archive([{"display_name": "woodworking", "subreddit_type": "public", "over18": False}], [])
    assert (await a.subreddit_verdict("woodworking")).state == "alive"
    # "restricted" means anyone reads, approved users post: alive.
    b = _verdict_archive([{"display_name": "modnews", "subreddit_type": "restricted"}], [])
    assert (await b.subreddit_verdict("modnews")).state == "alive"


@pytest.mark.asyncio
async def test_a_nonexistent_or_banned_subreddit_is_gone_with_a_reason_consumers_treat_as_terminal():
    nonexistent = _verdict_archive([], [])
    verdict = await nonexistent.subreddit_verdict("zzqqxxnotarealsub123")
    assert verdict.gone
    reason = verdict.reason
    assert reason and reason.startswith("not found") and CONSUMER_TERMINAL.search(reason)

    banned = _verdict_archive([], [_post("old", 10 * 365 * DAY)])  # a banned subreddit's old posts
    verdict = await banned.subreddit_verdict("bannedsub")
    assert verdict.gone
    reason = verdict.reason
    assert reason and "not found" in reason and CONSUMER_TERMINAL.search(reason)


@pytest.mark.asyncio
async def test_a_private_subreddit_is_gone_with_a_reason_consumers_treat_as_terminal():
    a = _verdict_archive([{"display_name": "lounge", "subreddit_type": "gold_restricted"}],
                         [_post("old", 400 * DAY)])
    verdict = await a.subreddit_verdict("lounge")
    assert verdict.gone
    reason = verdict.reason
    assert reason and reason.startswith("private") and CONSUMER_TERMINAL.search(reason)


@pytest.mark.asyncio
async def test_a_new_subreddit_the_weekly_index_lacks_is_not_gone():
    a = _verdict_archive([], [_post("fresh", 2 * DAY)])
    assert (await a.subreddit_verdict("brandnewsub")).state == "alive"


@pytest.mark.asyncio
async def test_a_failed_lookup_is_no_verdict_and_is_asked_again():
    a = _verdict_archive(None, None, kind="transient")
    assert (await a.subreddit_verdict("sub")).state == "unknown"
    assert (await a.subreddit_verdict("sub")).state == "unknown"
    assert len(a.calls) == 2, "an inconclusive lookup must not be cached"

    r = _verdict_archive(None, None, kind="retry_later")
    assert (await r.subreddit_verdict("sub")).state == "unknown"


@pytest.mark.asyncio
async def test_posts_the_caller_already_saw_settle_the_verdict_without_a_request():
    a = _verdict_archive([], [])
    assert (await a.subreddit_verdict("sub", newest_seen=int(time.time() - DAY))).state == "alive"
    assert a.calls == []


# ------------------------------------------------------- archive media path
def _media_archive(monkeypatch, pages, verdict=Verdict("alive"), resolve=None):
    a = _archive()
    a.verdict_calls = 0
    queue = list(pages)

    async def fake_get(path, params, deadline=None):
        return queue.pop(0) if queue else ("ok", [])

    async def fake_verdict(subreddit, deadline=None, newest_seen=None):
        a.verdict_calls += 1
        return verdict

    async def fake_extract(p, links, gallerydl):
        if resolve is not None:
            return await resolve(p)
        return [{"type": "image", "url": p["url"]}]

    a._get = fake_get
    a.subreddit_verdict = fake_verdict
    monkeypatch.setattr(reddit_arctic, "extract_post_media", fake_extract)
    monkeypatch.setattr(reddit_arctic, "build_post",
                        lambda p, media: {"external_id": p["id"], "created_at": p["created_utc"]})
    return a


@pytest.mark.asyncio
async def test_archive_out_of_time_is_retry_later_not_an_empty_page(monkeypatch):
    """The incident: the archive could not answer inside the 45 s budget."""
    a = _media_archive(monkeypatch, [("retry_later", RetryLater("rate limited", 56.0))])
    result = await a.media_listing("woodworking", "top", "year", 300)
    assert result["error"] == "upstream_unavailable" and result["posts"] == []
    assert result["_transient"] and result["_retry_later"] and result["retry_after"] == 56
    assert a.verdict_calls == 0, "running out of time is not evidence about the subreddit"


@pytest.mark.asyncio
async def test_a_budget_spent_before_anything_resolved_is_retry_later(monkeypatch):
    async def slow(p):
        await asyncio.sleep(0.1)
        return []

    a = _media_archive(monkeypatch, [("ok", [_post(f"p{i}", 3600 + i) for i in range(20)])], resolve=slow)
    a._media_budget = 0.05
    result = await a.media_listing("sub", "hot", None, 300)
    assert result.get("_retry_later") and result["posts"] == []
    assert "examined" in result["reason"] and a.verdict_calls == 0


@pytest.mark.asyncio
async def test_a_page_the_budget_cut_short_is_served_but_marked(monkeypatch):
    calls = {"n": 0}

    async def first_fast_then_slow(p):
        calls["n"] += 1
        if calls["n"] > 8:
            await asyncio.sleep(0.1)
        return [{"type": "image", "url": p["url"]}]

    a = _media_archive(monkeypatch, [("ok", [_post(f"p{i}", 3600 + i) for i in range(40)])],
                       resolve=first_fast_then_slow)
    a._media_budget = 0.15
    result = await a.media_listing("sub", "hot", None, 300)
    assert result.get("error") is None and 0 < len(result["posts"]) < 300
    assert result["truncated"] is True


@pytest.mark.asyncio
async def test_a_live_subreddit_with_no_media_is_an_empty_page_not_gone(monkeypatch):
    async def no_media(p):
        return []

    a = _media_archive(monkeypatch, [("ok", [_post("self1", 3600, url="https://reddit.com/r/sub/x")])],
                       resolve=no_media, verdict=Verdict("alive"))
    result = await a.media_listing("sub", "hot", None, 25)
    assert result.get("error") is None and result["posts"] == [] and "truncated" not in result


@pytest.mark.asyncio
async def test_a_confirmed_gone_subreddit_stays_terminal_in_the_archive(monkeypatch):
    a = _media_archive(monkeypatch, [("ok", [])],
                       verdict=Verdict("gone", "not found: r/dead is absent from the Arctic Shift "
                                               "subreddit index and it has no archived posts"))
    result = await a.media_listing("dead", "top", "year", 300)
    assert result["error"] == "subreddit_unavailable" and CONSUMER_TERMINAL.search(result["reason"])


@pytest.mark.asyncio
async def test_no_media_and_no_verdict_is_retry_later_not_an_empty_page(monkeypatch):
    """Measured in production on 2026-11-29: the archive 422'd the index lookup four
    times running, and the empty page that followed would have been cached for 12 h."""
    a = _media_archive(monkeypatch, [("ok", [])],
                       verdict=Verdict("unknown", "the archive's subreddit index could not be read"))
    result = await a.media_listing("zzqqxxnotarealsub123", "top", "year", 10)
    assert result["error"] == "upstream_unavailable" and result["_retry_later"]
    assert "could not be read" in result["reason"]


@pytest.mark.asyncio
async def test_a_query_the_archive_rejects_is_not_a_verdict_by_itself(monkeypatch):
    a = _media_archive(monkeypatch, [("terminal", "HTTP 400: bad subreddit")], verdict=Verdict("alive"))
    result = await a.media_listing("sub", "hot", None, 25)
    assert result["error"] == "upstream_unavailable" and result["_transient"]


# ------------------------------------------------------------------- feed
@pytest.mark.asyncio
async def test_feed_404s_across_subreddits_mark_the_feed_not_serving(monkeypatch):
    rss = RedditRssAdapter()
    rss._dark_after = 3
    requested = []

    async def fake_uncoalesced(url, max_wait):
        requested.append(url)
        return "retry_later", rss._note_404(url)

    monkeypatch.setattr(rss, "_fetch_uncoalesced", fake_uncoalesced)
    for sub in ("a", "a", "b", "c"):
        kind, _ = await rss._fetch(f"https://www.reddit.com/r/{sub}/hot/.rss?limit=100")
        assert kind == "retry_later"
    assert len(requested) == 4 and rss.dark_for_seconds() > 0, "three distinct subreddits 404'd"

    kind, reason = await rss._fetch("https://www.reddit.com/r/d/top/.rss?limit=100&t=year")
    assert kind == "retry_later" and "not serving" in reason
    assert len(requested) == 4, "no slot is spent while the feed is not serving"
    assert rss.health()["not_serving_for_seconds"] > 0

    rss._note_served()
    assert rss.dark_for_seconds() == 0 and rss.health()["not_found_streak"] == 0


@pytest.mark.asyncio
async def test_feed_404_never_becomes_subreddit_unavailable(monkeypatch):
    rss = RedditRssAdapter()

    async def fake_fetch(url, max_wait=None):
        return "retry_later", "HTTP 404 from reddit's feed"

    monkeypatch.setattr(rss, "_fetch", fake_fetch)
    result = await rss.media_listing("woodworking", "top", "year", 300)
    assert result["error"] == "upstream_unavailable" and result["_retry_later"]


# -------------------------------------------------------------- composite
class ScriptedArchive:
    def __init__(self, media=None, listing=("ok", None)):
        self.media = media
        self.listing = listing
        self.media_calls = 0
        self.listing_calls = 0
        self.stats = {}

    async def media_listing(self, subreddit, sort="hot", time_filter=None, limit=100):
        self.media_calls += 1
        return dict(self.media)

    async def listing_raw(self, subreddit, sort="hot", time_filter=None, limit=100):
        self.listing_calls += 1
        return self.listing

    async def _get(self, path, params, deadline=None):
        return "ok", []

    async def close(self):
        pass


class Feed404:
    """Reddit's feed as measured on 2026-11-29: 404 for everything."""

    def __init__(self):
        self.calls = 0

    async def listing_raw(self, subreddit, sort="hot", time_filter=None, limit=100, max_wait=None):
        self.calls += 1
        return "retry_later", "HTTP 404 from reddit's feed"

    async def media_listing(self, subreddit, sort="hot", time_filter=None, limit=100, max_wait=None):
        self.calls += 1
        return {"subreddit": subreddit, "sort": sort, "error": "upstream_unavailable",
                "reason": "HTTP 404 from reddit's feed", "posts": [], "_transient": True,
                "_retry_later": True}

    def retry_after_seconds(self):
        return 30

    def health(self):
        return {"backend": "rss"}

    async def close(self):
        pass


_ARCHIVE_OUT_OF_TIME = {"subreddit": "woodworking", "sort": "top", "error": "upstream_unavailable",
                        "reason": "arctic-shift could not answer within the request budget", "posts": [],
                        "_transient": True, "_retry_later": True, "retry_after": 56}
_ARCHIVE_GONE = {"subreddit": "dead", "sort": "top", "error": "subreddit_unavailable",
                 "reason": "not found: r/dead is absent from the Arctic Shift subreddit index", "posts": []}


def _composite(archive, rss):
    return RedditCompositeAdapter(archive=archive, rss=rss, live=None)


@pytest.mark.asyncio
async def test_archive_timeout_plus_feed_404_is_retry_later_not_gone():
    result = await _composite(ScriptedArchive(_ARCHIVE_OUT_OF_TIME), Feed404()).media_listing(
        "woodworking", "top", "year", 300)
    assert result.get("error") == "upstream_unavailable"
    assert result["_retry_later"] and result["retry_after"] == 56
    assert "feed:" in result["reason"]


@pytest.mark.asyncio
async def test_archive_failure_plus_feed_404_is_transient_not_gone():
    failed = {"subreddit": "sub", "sort": "hot", "error": "upstream_unavailable",
              "reason": "arctic-shift unavailable after 4 attempts", "posts": [], "_transient": True}
    result = await _composite(ScriptedArchive(failed), Feed404()).media_listing("sub", "hot", None, 100)
    assert result["error"] == "upstream_unavailable" and result["_transient"]
    assert not result.get("_retry_later"), "a failing archive is a real failure"


@pytest.mark.asyncio
async def test_a_confirmed_gone_subreddit_stays_terminal_through_the_composite():
    archive, rss = ScriptedArchive(_ARCHIVE_GONE), Feed404()
    result = await _composite(archive, rss).media_listing("dead", "top", "year", 300)
    assert result["error"] == "subreddit_unavailable" and CONSUMER_TERMINAL.search(result["reason"])
    assert rss.calls == 0, "the archive's verdict needs no confirmation from a feed that cannot tell"


@pytest.mark.asyncio
async def test_alive_but_no_media_plus_feed_404_is_an_empty_page():
    empty = {"subreddit": "sub", "sort": "hot", "fetched_at": 1, "posts": []}
    result = await _composite(ScriptedArchive(empty), Feed404()).media_listing("sub", "hot", None, 25)
    assert result.get("error") is None and result["posts"] == [] and result["source"] == "archive"


@pytest.mark.asyncio
async def test_rss_first_media_still_takes_the_archives_answer():
    """A degraded archive sends freshness sorts to the feed first; its 404 must not stand."""
    archive, rss = ScriptedArchive(_ARCHIVE_GONE), Feed404()
    c = _composite(archive, rss)
    c._health.record("degraded", 10 * 3600, "test")
    result = await c.media_listing("dead", "hot", None, 100)
    assert result["error"] == "subreddit_unavailable" and archive.media_calls == 1


@pytest.mark.asyncio
async def test_listing_archive_failure_plus_feed_404_is_transient_and_asks_the_archive_once():
    archive = ScriptedArchive(listing=("transient", "arctic-shift unavailable after 4 attempts"))
    kind, reason = await _composite(archive, Feed404()).listing_raw("sub", "hot")
    assert kind == "transient" and "feed:" in reason
    assert archive.listing_calls == 1, "the failed answer in hand is reused, not re-requested"


@pytest.mark.asyncio
async def test_listing_confirmed_gone_stays_terminal_with_the_archives_reason():
    archive = ScriptedArchive(listing=("terminal", _ARCHIVE_GONE["reason"]))
    kind, reason = await _composite(archive, Feed404()).listing_raw("dead", "hot")
    assert kind == "terminal" and reason == _ARCHIVE_GONE["reason"]


# ----------------------------------------------------------------- router
class _MediaReddit:
    """Stands in for the composite at the router: one scripted media answer."""

    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def media_listing(self, subreddit, sort="hot", time_filter=None, limit=100):
        self.calls += 1
        return dict(self.result)

    def retry_after_seconds(self):
        return 30


@pytest.fixture
def media_app(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from gateway.config.registry import ProviderRegistry
    from gateway.storage import storage

    monkeypatch.setattr(storage, "DB_PATH", str(tmp_path / "gateway.db"))
    monkeypatch.setattr(storage, "db_conn", storage.init_db())
    fakes = {"reddit": _MediaReddit(_ARCHIVE_OUT_OF_TIME)}
    real_get = ProviderRegistry.get
    monkeypatch.setattr(ProviderRegistry, "get", lambda self, name: fakes.get(name) or real_get(self, name))

    from gateway.routers.api import create_app
    yield TestClient(create_app()), fakes
    storage.db_conn.close()


_BODY = {"subreddit": "woodworking", "sort": "top", "time": "year", "limit": 300}


def test_router_answers_retry_later_with_503_and_retry_after_and_spares_the_breaker(media_app):
    client, fakes = media_app
    h = {"X-Client-Id": "media-test"}
    for _ in range(4):  # past the breaker's three-failure threshold
        r = client.post("/v1/reddit/media", headers=h, json=_BODY)
        assert r.status_code == 503, r.text
        assert r.json()["detail"]["error"] == "upstream_unavailable"
        assert r.headers["Retry-After"] == "56"
    assert fakes["reddit"].calls == 4, "the breaker stayed closed: every request reached the backend"


def test_router_keeps_a_confirmed_gone_subreddit_terminal(media_app):
    client, fakes = media_app
    fakes["reddit"] = _MediaReddit(_ARCHIVE_GONE)
    r = client.post("/v1/reddit/media", headers={"X-Client-Id": "media-test"},
                    json={**_BODY, "subreddit": "dead"})
    assert r.status_code == 200
    body = r.json()
    assert body["error"] == "subreddit_unavailable" and CONSUMER_TERMINAL.search(body["reason"])


def test_router_caches_a_truncated_page_only_briefly(media_app, monkeypatch):
    client, fakes = media_app
    monkeypatch.setenv("REDDIT_STALE_CACHE_TTL_SECONDS", "900")
    stored = {}
    import gateway.routers.api as api_mod
    real_put = api_mod.cache_put

    def spy_put(key, payload, content_type, ttl):
        stored["ttl"] = ttl
        return real_put(key, payload, content_type, ttl)

    monkeypatch.setattr(api_mod, "cache_put", spy_put)
    fakes["reddit"] = _MediaReddit({"subreddit": "sub", "sort": "hot", "fetched_at": 1,
                                    "posts": [{"external_id": "a"}], "truncated": True})
    r = client.post("/v1/reddit/media", headers={"X-Client-Id": "media-test"},
                    json={"subreddit": "sub", "limit": 300})
    assert r.status_code == 200 and stored["ttl"] == 900
