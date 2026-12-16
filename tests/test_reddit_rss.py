"""Tests for the Reddit RSS adapter and the archive/RSS composite router.

Everything here is offline: feed parsing runs against captured fixtures
(``tests/fixtures/reddit_rss_*.xml``, pulled from reddit.com on 2026-09-18) and
the composite is exercised against fake backends, so the 1-request-per-minute
upstream budget is never spent by the test suite.
"""

import asyncio
import pathlib
import time

import pytest

from gateway.adapters.reddit_composite import RedditCompositeAdapter
from gateway.adapters.reddit_rss import RedditRssAdapter, RedditRssRateLimiter
from gateway.models.models import SearchRequestModel

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _fixture(name: str) -> str:
    if not (FIXTURES / name).exists():
        pytest.skip(f"{name}: a captured page, left out of the public repository: other people's posts")
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture
def rss(monkeypatch):
    """An RSS adapter whose HTTP layer is replaced by the captured fixtures."""
    adapter = RedditRssAdapter()

    async def fake_fetch(url, max_wait=None):
        if "/comments/" in url:
            return "ok", _fixture("reddit_rss_comments.xml")
        if "search.rss" in url:
            return "ok", _fixture("reddit_rss_search.xml")
        return "ok", _fixture("reddit_rss_listing.xml")

    monkeypatch.setattr(adapter, "_fetch", fake_fetch)
    return adapter


# --------------------------------------------------------------------- parsing
@pytest.mark.asyncio
async def test_listing_shape_matches_the_archive_contract(rss):
    kind, payload = await rss.listing_raw("LocalLLaMA", "hot", None, 25)
    assert kind == "ok"
    assert payload["kind"] == "Listing"
    children = payload["data"]["children"]
    assert len(children) == 25
    assert payload["data"]["dist"] == 25
    assert payload["data"]["after"] == children[-1]["data"]["name"]

    post = children[0]["data"]
    # The key set downstream consumers rely on (see reddit_arctic._normalize_post).
    for key in ("id", "name", "title", "author", "subreddit", "subreddit_name_prefixed",
                "permalink", "url", "url_overridden_by_dest", "domain", "score", "ups",
                "num_comments", "created_utc", "created", "over_18", "is_self",
                "is_gallery", "is_video", "thumbnail", "selftext"):
        assert key in post, f"missing {key}"
    assert post["name"] == f"t3_{post['id']}"
    assert post["subreddit"] == "LocalLLaMA"
    assert post["permalink"].startswith("/r/LocalLLaMA/comments/")
    assert post["created_utc"] > 1_700_000_000
    # Metrics are unknown over RSS and must be flagged, never fabricated.
    assert post["score"] == 0 and post["num_comments"] == 0
    assert post["_metrics_known"] is False
    assert post["_source"] == "rss"


@pytest.mark.asyncio
async def test_listing_separates_self_posts_from_link_posts(rss):
    _, payload = await rss.listing_raw("LocalLLaMA", "new", None, 25)
    posts = [c["data"] for c in payload["data"]["children"]]
    selfies = [p for p in posts if p["is_self"]]
    links = [p for p in posts if not p["is_self"]]
    assert selfies and links
    assert all(p["selftext"] for p in selfies), "self posts must carry their body text"
    assert all(not p["url"].endswith(p["permalink"]) for p in links)
    assert any(p["url"].startswith("https://i.redd.it/") for p in links)


def test_listing_url_mapping():
    a = RedditRssAdapter()
    assert a._listing_url("x", "hot", None, 25)[0].endswith("/r/x/hot/.rss?limit=25")
    assert a._listing_url("x", "new", None, 10)[1] == "new"
    # The combined `top:week` form the models document must survive.
    url, feed = a._listing_url("x", "top:week", None, 25)
    assert feed == "top" and url.endswith("&t=week")
    # An unknown time filter falls back rather than passing garbage upstream.
    url, _ = a._listing_url("x", "top", "century", 25)
    assert url.endswith("&t=day")
    # `best` is not a subreddit feed; hot is the same listing.
    assert a._listing_url("x", "best", None, 25)[1] == "hot"


@pytest.mark.asyncio
async def test_comments_are_flat_but_complete(rss):
    kind, payload = await rss.comments_raw("LocalLLaMA", "1wj6c4l", 500)
    assert kind == "ok"
    post = payload[0]["data"]["children"][0]["data"]
    comments = [c["data"] for c in payload[1]["data"]["children"]]
    assert post["id"] == "1wj6c4l"
    assert len(comments) > 100
    assert all(c["link_id"] == "t3_1wj6c4l" for c in comments)
    assert all(c["parent_id"] == "t3_1wj6c4l" for c in comments), "RSS carries no threading"
    assert all(c["depth"] == 0 and c["replies"] == "" for c in comments)
    assert all(c["body"] for c in comments)
    assert comments == sorted(comments, key=lambda c: c["created_utc"], reverse=True)
    # num_comments is a floor derived from what the feed returned, not a guess.
    assert post["num_comments"] == len(comments)


@pytest.mark.asyncio
async def test_comments_reject_a_feed_without_the_post(rss, monkeypatch):
    async def fake_fetch(url, max_wait=None):
        return "ok", _fixture("reddit_rss_comments.xml")

    monkeypatch.setattr(rss, "_fetch", fake_fetch)
    kind, reason = await rss.comments_raw("LocalLLaMA", "someotherid", 500)
    assert kind == "terminal" and "not_found" in reason


@pytest.mark.asyncio
async def test_search_drops_subreddit_hits(rss):
    req = SearchRequestModel(query="llama cpp", operation="search:social", providers=["reddit"])
    results = await rss.search(req)
    assert results
    # The captured feed mixes 3 t5 (subreddit) entries into 25; only posts survive.
    assert all("/comments/" in r.url for r in results)
    assert all(r.provider_meta["score"] is None for r in results)
    assert all(r.provider_meta["metrics_known"] is False for r in results)


# ---------------------------------------------------------------- rate limiter
@pytest.mark.asyncio
async def test_limiter_refuses_a_slot_beyond_the_callers_budget():
    limiter = RedditRssRateLimiter(interval=60.0)
    assert await limiter.acquire(max_wait=5.0) is True
    limiter.release()
    # The window is now closed for ~60s; a caller willing to wait 1s must be told no.
    assert await limiter.acquire(max_wait=1.0) is False
    assert limiter.throttle_events == 1
    assert 55 < limiter.seconds_until_open() <= 60


@pytest.mark.asyncio
async def test_limiter_pins_the_next_slot_to_reddits_header():
    class FakeResponse:
        headers = {"x-ratelimit-reset": "12"}

    limiter = RedditRssRateLimiter(interval=60.0, margin=2.0)
    assert await limiter.acquire(max_wait=1.0) is True
    limiter.observe(FakeResponse())
    limiter.release()
    # 12s to the window boundary + 2s margin beats the blind 60s interval.
    assert 13 <= limiter.seconds_until_open() <= 14


@pytest.mark.asyncio
async def test_limiter_ignores_a_nonsense_header():
    class FakeResponse:
        headers = {"x-ratelimit-reset": "not-a-number"}

    limiter = RedditRssRateLimiter(interval=60.0)
    assert await limiter.acquire(max_wait=1.0) is True
    limiter.observe(FakeResponse())
    limiter.release()
    assert 55 < limiter.seconds_until_open() <= 60


@pytest.mark.asyncio
async def test_concurrent_identical_fetches_cost_one_request(monkeypatch):
    adapter = RedditRssAdapter()
    calls = []

    async def fake_uncoalesced(url, max_wait):
        calls.append(url)
        await asyncio.sleep(0.05)
        return "ok", _fixture("reddit_rss_listing.xml")

    monkeypatch.setattr(adapter, "_fetch_uncoalesced", fake_uncoalesced)
    results = await asyncio.gather(*[
        adapter._fetch("https://www.reddit.com/r/x/hot/.rss") for _ in range(5)
    ])
    assert len(calls) == 1
    assert all(kind == "ok" for kind, _ in results)


@pytest.mark.asyncio
async def test_cached_feed_is_reused_then_expires(monkeypatch):
    adapter = RedditRssAdapter()
    adapter._cache_ttl = 60.0
    adapter._limiter.interval = 0.0  # the budget itself is tested separately
    adapter._limiter.margin = 0.0
    calls = []
    feed = _fixture("reddit_rss_listing.xml")

    class FakeResponse:
        status_code = 200
        text = feed
        headers = {"x-ratelimit-reset": "0"}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            calls.append(url)
            return FakeResponse()

    monkeypatch.setattr("gateway.adapters.reddit_rss.httpx.AsyncClient", lambda **kw: FakeClient())
    url = "https://www.reddit.com/r/x/hot/.rss"
    await adapter._fetch(url)
    await adapter._fetch(url)
    assert len(calls) == 1 and adapter.cache_hits == 1

    # Age the entry past the fresh window; it must be refetched, not served blind.
    body, _ = adapter._cache[url]
    adapter._cache[url] = (time.time() - 120, body)
    await adapter._fetch(url)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_exhausted_budget_serves_a_stale_feed_before_giving_up(monkeypatch):
    adapter = RedditRssAdapter()
    adapter._cache["u"] = (time.time() - 900, _fixture("reddit_rss_listing.xml"))

    async def no_slot(max_wait):
        return False

    monkeypatch.setattr(adapter._limiter, "acquire", no_slot)
    kind, body = await adapter._fetch("u")
    assert kind == "ok" and "<feed" in body

    adapter._cache.clear()
    kind, reason = await adapter._fetch("u")
    assert kind == "throttled" and "1 request/60s" in reason


@pytest.mark.parametrize("status,expected", [(404, "retry_later"), (403, "transient"), (500, "transient")])
@pytest.mark.asyncio
async def test_status_classification(monkeypatch, status, expected):
    """Neither status may declare a subreddit dead. 403 is Reddit's answer for WAF
    blocks as well as private subreddits; 404 is its answer for every feed,
    live subreddits included (measured 2026-11-29)."""
    adapter = RedditRssAdapter()

    class FakeResponse:
        status_code = status
        text = "<html>nope</html>"
        headers = {}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return FakeResponse()

    monkeypatch.setattr("gateway.adapters.reddit_rss.httpx.AsyncClient", lambda **kw: FakeClient())
    kind, _ = await adapter._fetch("https://www.reddit.com/r/x/hot/.rss")
    assert kind == expected


@pytest.mark.asyncio
async def test_interstitial_200_is_transient_not_terminal(monkeypatch):
    """Reddit answers a block with 200 + HTML; that is an egress problem."""
    adapter = RedditRssAdapter()

    class FakeResponse:
        status_code = 200
        text = "<!doctype html><html><body>whoa there, pardner</body></html>"
        headers = {}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return FakeResponse()

    monkeypatch.setattr("gateway.adapters.reddit_rss.httpx.AsyncClient", lambda **kw: FakeClient())
    kind, reason = await adapter._fetch("https://www.reddit.com/r/x/hot/.rss")
    assert kind == "transient" and "interstitial" in reason


# ------------------------------------------------------------------- composite
def _listing(newest_age_seconds: float, count: int = 3, score: int = 0, source: str = "archive"):
    now = int(time.time())
    children = []
    for i in range(count):
        pid = f"p{i}"
        children.append({"kind": "t3", "data": {
            "id": pid, "name": f"t3_{pid}", "title": f"post {i}",
            "created_utc": int(now - newest_age_seconds - i * 60),
            "score": score, "num_comments": 0, "subreddit": "sub",
            "_metrics_known": source == "archive",
        }})
    return {"kind": "Listing", "data": {"children": children, "after": None, "dist": count}}


class FakeArchive:
    """Stands in for ArcticShiftAdapter with scriptable freshness and failures."""

    def __init__(self, lag=60.0, kind="ok", ids_data=None):
        self.lag = lag
        self.kind = kind
        self.ids_data = ids_data if ids_data is not None else []
        self.listing_calls = 0
        self.comments_calls = 0
        self.comments_result = ("ok", [{"kind": "Listing", "data": {"children": []}},
                                       {"kind": "Listing", "data": {"children": []}}])

    async def listing_raw(self, subreddit, sort="hot", time_filter=None, limit=100):
        self.listing_calls += 1
        if self.kind != "ok":
            return self.kind, f"archive {self.kind}"
        return "ok", _listing(self.lag, score=42)

    async def comments_raw(self, subreddit, post_id, limit=500, depth=5, sort="top"):
        self.comments_calls += 1
        return self.comments_result

    async def media_listing(self, subreddit, sort="hot", time_filter=None, limit=100):
        return {"subreddit": subreddit, "sort": sort, "posts": [{"external_id": "a"}]}

    async def search(self, req):
        return ["archive-result"]

    async def _get(self, path, params):
        return "ok", self.ids_data

    async def close(self):
        pass


class FakeRss:
    def __init__(self, lag=60.0, kind="ok"):
        self.lag = lag
        self.kind = kind
        self.listing_calls = 0
        self.comments_calls = 0
        self.comments_result = ("ok", [{"kind": "Listing", "data": {"children": []}},
                                       {"kind": "Listing", "data": {"children": []}}])

    async def listing_raw(self, subreddit, sort="hot", time_filter=None, limit=100, max_wait=None):
        self.listing_calls += 1
        if self.kind != "ok":
            return self.kind, f"rss {self.kind}"
        return "ok", _listing(self.lag, source="rss")

    async def comments_raw(self, subreddit, post_id, limit=500, depth=5, sort="top", max_wait=None):
        self.comments_calls += 1
        return self.comments_result

    async def media_listing(self, subreddit, sort="hot", time_filter=None, limit=100, max_wait=None):
        return {"subreddit": subreddit, "sort": sort, "posts": [{"external_id": "r"}],
                "source": "rss", "degraded": True}

    async def search(self, req):
        return ["rss-result"]

    def retry_after_seconds(self):
        return 30

    def health(self):
        return {"backend": "rss"}

    async def close(self):
        pass


def _composite(archive, rss):
    # These tests cover the archive/RSS fallback path; the live tier is tested
    # in test_reddit_live.py.
    return RedditCompositeAdapter(archive=archive, rss=rss, live=None)


@pytest.mark.asyncio
async def test_fresh_archive_is_used_without_spending_an_rss_request():
    archive, rss = FakeArchive(lag=120), FakeRss()
    c = _composite(archive, rss)
    kind, payload = await c.listing_raw("sub", "hot")
    assert kind == "ok"
    assert payload["_gateway"]["source"] == "archive"
    assert payload["_gateway"]["stale"] is False
    assert rss.listing_calls == 0
    assert c._health.state == "healthy"


@pytest.mark.asyncio
async def test_a_stalled_archive_is_detected_and_routed_around():
    """The 2026-09-18 failure: archive answers 200 with 10h-old posts."""
    archive, rss = FakeArchive(lag=10 * 3600), FakeRss(lag=120)
    c = _composite(archive, rss)
    kind, payload = await c.listing_raw("sub", "hot")
    assert kind == "ok"
    assert payload["_gateway"]["source"] == "rss"
    assert payload["_gateway"]["lag_seconds"] < 300
    assert c._health.state == "degraded"

    # Health is global, so the next subreddit goes straight to RSS: no repeated
    # probe, no repeated stale answer.
    before = archive.listing_calls
    _, payload2 = await c.listing_raw("other", "hot")
    assert payload2["_gateway"]["source"] == "rss"
    assert archive.listing_calls == before


@pytest.mark.asyncio
async def test_a_quiet_subreddit_is_not_mistaken_for_a_stall():
    """Both backends agree the newest post is 3 days old — nothing is broken."""
    archive, rss = FakeArchive(lag=3 * 86400), FakeRss(lag=3 * 86400)
    c = _composite(archive, rss)
    kind, payload = await c.listing_raw("sub", "hot")
    assert kind == "ok"
    assert payload["_gateway"]["source"] == "archive"
    assert rss.listing_calls == 1, "one probe to tell quiet apart from stalled"
    assert c._health.state == "healthy"


@pytest.mark.asyncio
async def test_archive_failure_falls_back_to_rss():
    archive, rss = FakeArchive(kind="transient"), FakeRss(lag=60)
    c = _composite(archive, rss)
    kind, payload = await c.listing_raw("sub", "hot")
    assert kind == "ok" and payload["_gateway"]["source"] == "rss"
    assert c._health.state == "down"


@pytest.mark.asyncio
async def test_a_subreddit_missing_from_the_archive_is_confirmed_against_rss():
    archive, rss = FakeArchive(kind="terminal"), FakeRss(lag=60)
    c = _composite(archive, rss)
    kind, payload = await c.listing_raw("brandnewsub", "hot")
    assert kind == "ok" and payload["_gateway"]["source"] == "rss"

    # When RSS agrees the subreddit is gone, the terminal verdict stands.
    archive2, rss2 = FakeArchive(kind="terminal"), FakeRss(kind="terminal")
    kind2, _ = await _composite(archive2, rss2).listing_raw("deadsub", "hot")
    assert kind2 == "terminal"


@pytest.mark.asyncio
async def test_throttled_rss_falls_back_to_the_stale_archive():
    archive, rss = FakeArchive(lag=10 * 3600), FakeRss(kind="throttled")
    c = _composite(archive, rss)
    c._health.record("degraded", 10 * 3600, "test")
    kind, payload = await c.listing_raw("sub", "hot")
    assert kind == "ok"
    assert payload["_gateway"]["source"] == "archive"
    assert payload["_gateway"]["stale"] is True, "a stale answer must be labelled"


@pytest.mark.asyncio
async def test_throttled_rss_with_no_archive_reports_throttled_not_failure():
    archive, rss = FakeArchive(kind="transient"), FakeRss(kind="throttled")
    c = _composite(archive, rss)
    c._health.record("degraded", 10 * 3600, "test")
    kind, reason = await c.listing_raw("sub", "hot")
    # `throttled` is our own budget, not an upstream failure: the router turns it
    # into 429 + Retry-After instead of tripping the circuit breaker.
    assert kind == "throttled"


@pytest.mark.asyncio
async def test_windowed_sorts_stay_on_the_archive():
    archive, rss = FakeArchive(lag=10 * 3600), FakeRss(lag=60)
    c = _composite(archive, rss)
    kind, payload = await c.listing_raw("sub", "top", "week")
    assert kind == "ok"
    assert payload["_gateway"]["source"] == "archive"
    assert rss.listing_calls == 0, "a ranked historical window is the archive's job"


@pytest.mark.asyncio
async def test_metrics_are_backfilled_from_the_archive_but_never_invented():
    # A stalled (not dead) archive: it cannot serve fresh posts but it can still
    # answer a bulk id lookup for the ones it already has.
    archive = FakeArchive(lag=10 * 3600, ids_data=[
        {"id": "p0", "score": 314, "num_comments": 7, "over_18": True,
         "_meta": {"retrieved_2nd_on": 1792553419}},
        # Archived but not yet re-fetched: its score is the ingest placeholder.
        {"id": "p1", "score": 1, "num_comments": 0, "created_utc": 1000, "retrieved_on": 1025},
    ])
    rss = FakeRss(lag=60)
    c = _composite(archive, rss)
    kind, payload = await c.listing_raw("sub", "hot")
    assert kind == "ok"
    posts = {c_["data"]["id"]: c_["data"] for c_ in payload["data"]["children"]}
    assert posts["p0"]["score"] == 314 and posts["p0"]["num_comments"] == 7
    assert posts["p0"]["over_18"] is True and posts["p0"]["_metrics_known"] is True
    assert posts["p1"]["score"] == 1 and posts["p1"]["_metrics_known"] is False
    # p2 is not in the archive yet: no fabricated numbers.
    assert posts["p2"]["score"] == 0 and posts["p2"]["_metrics_known"] is False
    assert payload["_gateway"]["metrics_known"] is False


@pytest.mark.asyncio
async def test_comments_prefer_the_archive_and_fall_back_to_rss():
    archive, rss = FakeArchive(), FakeRss()
    c = _composite(archive, rss)
    kind, payload = await c.comments_raw("sub", "abc")
    assert kind == "ok" and payload[0]["_gateway"]["source"] == "archive"
    assert rss.comments_calls == 0

    # A post the stalled archive has not ingested yet is still readable on RSS.
    archive2, rss2 = FakeArchive(), FakeRss()
    archive2.comments_result = ("terminal", "not_found (404)")
    c2 = _composite(archive2, rss2)
    kind2, payload2 = await c2.comments_raw("sub", "abc")
    assert kind2 == "ok" and payload2[0]["_gateway"]["source"] == "rss"
    assert payload2[0]["_gateway"]["metrics_known"] is False


@pytest.mark.asyncio
async def test_comments_never_jump_the_queue_ahead_of_listings():
    """Comments are per-post and unbounded; letting them queue for the 1/min feed
    budget would starve listings, which is what a stalled archive actually breaks."""
    archive, rss = FakeArchive(), FakeRss()
    c = _composite(archive, rss)
    c._health.record("degraded", 10 * 3600, "test")
    waits = []

    async def record_wait(subreddit, post_id, limit=500, depth=5, sort="top", max_wait=None):
        waits.append(max_wait)
        return "ok", [{"kind": "Listing", "data": {"children": []}},
                      {"kind": "Listing", "data": {"children": []}}]

    rss.comments_raw = record_wait
    archive.comments_result = ("terminal", "not_found (404)")
    kind, payload = await c.comments_raw("sub", "abc")
    assert kind == "ok"
    assert archive.comments_calls == 1, "the free backend is always tried first"
    assert waits == [c._comment_wait] and c._comment_wait <= 10


@pytest.mark.asyncio
async def test_reddit_wide_search_goes_to_rss():
    archive, rss = FakeArchive(), FakeRss()
    c = _composite(archive, rss)
    req = SearchRequestModel(query="anything", operation="search:social", providers=["reddit"])
    assert await c.search(req) == ["rss-result"]


@pytest.mark.asyncio
async def test_scoped_search_prefers_the_archive_for_its_metrics():
    archive, rss = FakeArchive(), FakeRss()
    c = _composite(archive, rss)
    req = SearchRequestModel(query="anything", operation="search:social",
                             providers=["reddit"], filters={"subreddit": "sub"})
    assert await c.search(req) == ["archive-result"]


@pytest.mark.asyncio
async def test_media_prefers_the_archive_for_gallery_and_video_manifests():
    archive, rss = FakeArchive(), FakeRss()
    c = _composite(archive, rss)
    result = await c.media_listing("sub", "hot")
    assert result["posts"][0]["external_id"] == "a"
    assert result["source"] == "archive"


@pytest.mark.asyncio
async def test_health_snapshot_explains_the_current_route():
    archive, rss = FakeArchive(lag=10 * 3600), FakeRss(lag=60)
    c = _composite(archive, rss)
    await c.listing_raw("sub", "hot")
    health = c.health()
    assert health["backend"] == "auto"
    assert health["archive"]["state"] == "degraded"
    assert health["archive"]["prefer_rss"] is True
    assert health["routes"]["listing:rss"] == 1
