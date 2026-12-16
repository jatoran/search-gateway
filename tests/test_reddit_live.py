"""Tests for the live reddit.com session and its place in the composite.

Offline throughout: markup parsing runs against partials captured from
logged-out www.reddit.com on 2026-10-21 (``tests/fixtures/reddit_live_*.html``,
trimmed), the session is driven through a fake page, and the composite gets
fake live/archive/RSS backends. No test spends the real 225-per-10-minute budget.
"""

import asyncio
import pathlib
import time

import pytest

from gateway.adapters.reddit_arctic import (
    ArcticShiftAdapter,
    archive_metrics_measured_at,
    archive_metrics_settled,
)
from gateway.adapters.reddit_composite import RedditCompositeAdapter
from gateway.adapters.reddit_live import (
    LiveBudget,
    RedditLiveAdapter,
    RedditLiveSession,
    iso_to_epoch,
    parse_comments,
    parse_listing,
)

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _fixture(name: str) -> str:
    if not (FIXTURES / name).exists():
        pytest.skip(f"{name}: a captured page, left out of the public repository: other people's posts")
    return (FIXTURES / name).read_text(encoding="utf-8")


# --------------------------------------------------------------------- parsing
def test_listing_parser_reads_live_numbers_in_reddits_order():
    posts, cursor = parse_listing(_fixture("reddit_live_listing.html"))
    assert [p["id"] for p in posts] == ["1xawecs", "1xbidfc", "1xbrbsl", "1xbsb7s", "1xbf8f2"]
    # The promoted <shreddit-ad-post> in the fixture is never mistaken for a post.
    assert all(p["score"] is not None and p["score"] != 999 for p in posts)
    video = posts[1]
    assert video["score"] > 100 and video["num_comments"] > 100
    assert 0 < video["upvote_ratio"] <= 1
    assert video["is_video"] and not video["is_self"]
    assert video["created_utc"] == iso_to_epoch("2026-10-21T09:19:49.722000+0000")
    assert video["permalink"].startswith("/r/singularity/comments/1xbidfc/")
    assert posts[0]["stickied"] and not any(p["stickied"] for p in posts[1:])
    assert posts[3]["is_gallery"]


def test_listing_parser_keeps_self_post_bodies_and_the_cursor():
    posts, cursor = parse_listing(_fixture("reddit_live_listing.html"))
    selfie = next(p for p in posts if p["id"] == "1xbrbsl")
    assert selfie["is_self"] and len(selfie["selftext"]) > 100
    assert selfie["selftext_html"] and "<" in selfie["selftext_html"]
    # The cursor is base64("t3_<last id>"), padded the way the site sends it as `after`.
    assert cursor == "dDNfMXhiZjhmMg=="


def test_comment_parser_preserves_threading_scores_and_bodies():
    comments = parse_comments(_fixture("reddit_live_comments.html"))
    assert len(comments) == 7
    by_id = {c["id"]: c for c in comments}
    reply = by_id["19rfgtv7tu0hs"]
    assert reply["parent"] == "t1_19rffjgzvzz0j" and reply["depth"] == 1
    assert by_id["19rffjgzvzz0j"]["parent"] is None and by_id["19rffjgzvzz0j"]["depth"] == 0
    assert all(c["score"] is not None for c in comments)
    assert by_id["19rffjgzvzz0j"]["score"] == 399
    # A parent's body is its own, never its first reply's.
    assert by_id["19rffjgzvzz0j"]["body"] and by_id["19rffjgzvzz0j"]["body"] != reply["body"]
    # Parents always precede their replies (what lets a caller graft in one pass).
    order = [c["id"] for c in comments]
    assert order.index("19rffjgzvzz0j") < order.index("19rfgtv7tu0hs")


def test_parsers_tolerate_empty_and_foreign_markup():
    assert parse_listing("") == ([], None)
    assert parse_listing("<html><body>blocked by network security</body></html>") == ([], None)
    assert parse_comments("<div>nothing</div>") == []
    assert iso_to_epoch("not a date") is None
    assert iso_to_epoch("2026-10-21T00:00:00Z") == iso_to_epoch("2026-10-21T00:00:00.000000+0000")


# ------------------------------------------------------------------- settledness
def test_archive_numbers_count_only_after_the_second_fetch():
    assert archive_metrics_settled({"_meta": {"retrieved_2nd_on": 1792553419}}) is True
    assert archive_metrics_settled({"created_utc": 1000, "retrieved_on": 1025}) is False
    # Ingested a day or more after creation: the only retrieval already saw real numbers.
    assert archive_metrics_settled({"created_utc": 1000, "retrieved_on": 1000 + 2 * 86400}) is True
    assert archive_metrics_settled({}) is False


def test_archive_normalization_flags_placeholder_metrics():
    a = ArcticShiftAdapter()
    fresh = a._normalize_post({"id": "x", "score": 1, "created_utc": 1000, "retrieved_on": 1025}, "sub")
    settled = a._normalize_post({"id": "y", "score": 80, "_meta": {"retrieved_2nd_on": 5}}, "sub")
    assert fresh["_metrics_known"] is False and settled["_metrics_known"] is True
    assert fresh["_source"] == "archive"
    assert fresh["_metrics_measured_at"] == 1025 and settled["_metrics_measured_at"] == 5


def test_archive_numbers_are_dated_by_the_latest_retrieval():
    assert archive_metrics_measured_at({"retrieved_on": 1025, "_meta": {"retrieved_2nd_on": 9000}}) == 9000
    assert archive_metrics_measured_at({"retrieved_on": 1025, "_meta": None}) == 1025
    assert archive_metrics_measured_at({"retrieved_on": "junk"}) is None
    assert archive_metrics_measured_at({}) is None


# ---------------------------------------------------------------------- budget
def test_budget_tracks_reddits_headers_and_holds_a_reserve():
    b = LiveBudget()
    assert b.allows(60), "an unknown budget must not block the first request"
    b.observe({"x-ratelimit-remaining": "70.0", "x-ratelimit-used": "155", "x-ratelimit-reset": "300"})
    assert b.allows(60) and b.allows(10)
    b.observe({"x-ratelimit-remaining": "55.0", "x-ratelimit-used": "170", "x-ratelimit-reset": "290"})
    assert not b.allows(60), "comments stop at their reserve"
    assert b.allows(10), "listings may still draw the budget down"
    b.in_flight = 50
    assert not b.allows(10), "requests already in flight count against the budget"


def test_budget_reopens_when_the_window_resets():
    b = LiveBudget()
    b.observe({"x-ratelimit-remaining": "0", "x-ratelimit-used": "225", "x-ratelimit-reset": "0"})
    assert b.allows(10), "a passed reset time means a fresh, unknown window"


def test_a_429_closes_the_budget_until_reset():
    b = LiveBudget()
    wait = b.on_429({"x-ratelimit-reset": "120"})
    assert wait == 120
    assert not b.allows(0)
    assert b.snapshot()["throttled_for_seconds"] > 100
    assert LiveBudget().on_429({}) == 60.0


# ---------------------------------------------------------------------- session
class FakePage:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def evaluate(self, js, url):
        self.calls.append(url)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _session(responses):
    s = RedditLiveSession()
    page = FakePage(responses)
    resets = []

    async def ensure_page(subreddit):
        s._bootstrapped = True
        return page

    async def reset(reason):
        resets.append(reason)

    s._ensure_page = ensure_page
    s.reset = reset
    return s, page, resets


def _ok(text="<html></html>", remaining="200.0", reset="300"):
    return {"status": 200, "text": text,
            "headers": {"x-ratelimit-remaining": remaining, "x-ratelimit-used": "25",
                        "x-ratelimit-reset": reset}}


@pytest.mark.asyncio
async def test_session_returns_body_and_records_budget():
    s, page, _ = _session([_ok("<b>hi</b>", remaining="123.0")])
    kind, body = await s.fetch("/svc/x", op="listing", reserve=10, subreddit="sub")
    assert kind == "ok" and body == "<b>hi</b>"
    assert page.calls == ["https://www.reddit.com/svc/x"]
    assert s.budget.remaining == 123.0 and s.stats["listing_ok"] == 1


@pytest.mark.asyncio
async def test_session_refuses_what_the_budget_cannot_cover_without_calling_reddit():
    s, page, _ = _session([_ok(remaining="40.0"), _ok()])
    await s.fetch("/svc/a", op="listing", reserve=10, subreddit="sub")
    kind, reason = await s.fetch("/svc/b", op="comments", reserve=60, subreddit="sub")
    assert kind == "throttled" and "reserve" in reason
    assert len(page.calls) == 1, "a refused request never reaches Reddit"
    assert s.stats["comments_refused_budget"] == 1


@pytest.mark.asyncio
async def test_session_429_throttles_until_the_window_resets():
    s, page, _ = _session([{"status": 429, "text": "", "headers": {"x-ratelimit-reset": "200"}}])
    kind, _ = await s.fetch("/svc/a", op="listing", reserve=10, subreddit="sub")
    assert kind == "throttled"
    kind2, _ = await s.fetch("/svc/b", op="listing", reserve=10, subreddit="sub")
    assert kind2 == "throttled" and len(page.calls) == 1


@pytest.mark.asyncio
async def test_session_backs_off_after_a_network_security_block():
    block = {"status": 403, "text": "You've been blocked by network security.", "headers": {}}
    s, page, _ = _session([block])
    kind, _ = await s.fetch("/svc/a", op="listing", reserve=10, subreddit="sub")
    assert kind == "blocked"
    assert 800 < s.blocked_for() <= 900, "first rung of the 15m/30m/60m ladder"
    kind2, _ = await s.fetch("/svc/b", op="listing", reserve=10, subreddit="sub")
    assert kind2 == "blocked" and len(page.calls) == 1


@pytest.mark.asyncio
async def test_session_retries_a_plain_403_after_renavigating():
    s, page, _ = _session([{"status": 403, "text": "interstitial", "headers": {}}, _ok("<p>after</p>")])
    kind, body = await s.fetch("/svc/a", op="listing", reserve=10, subreddit="sub")
    assert kind == "ok" and body == "<p>after</p>"
    assert s.stats["reloads_after_403"] == 1 and len(page.calls) == 2


@pytest.mark.asyncio
async def test_session_rebuilds_after_a_dead_page():
    s, page, resets = _session([RuntimeError("Target closed"), _ok("<p>ok</p>")])
    kind, body = await s.fetch("/svc/a", op="comments", reserve=60, subreddit="sub")
    assert kind == "ok" and resets == ["fetch_failed"]
    s2, _, _ = _session([RuntimeError("x"), RuntimeError("y")])
    kind2, reason = await s2.fetch("/svc/a", op="comments", reserve=60, subreddit="sub")
    assert kind2 == "transient" and "in-page fetch failed" in reason


# ---------------------------------------------------------------------- adapter
class ScriptedSession:
    """A session double: returns scripted (kind, body) pairs and records paths."""

    def __init__(self, results):
        self.results = list(results)
        self.paths = []
        self.budget = LiveBudget()
        self.invalidated = []
        self.concurrency = 3
        self.stats = {}

    async def fetch(self, path, *, op, reserve, subreddit):
        self.paths.append((op, reserve, path))
        return self.results.pop(0)

    def blocked_for(self):
        return 0.0

    def invalidate(self, reason):
        self.invalidated.append(reason)

    def _note_error(self, reason):
        pass

    def health(self):
        return {}

    async def close(self):
        pass


def _post_el(pid, score=10, comments=2, cursor=None, created="2026-10-21T09:00:00.000000+0000"):
    cur = f' more-posts-cursor="{cursor}"' if cursor else ""
    sc = f' score="{score}"' if score is not None else ""
    return (f'<shreddit-post id="t3_{pid}"{sc} comment-count="{comments}" upvote-ratio="0.9" '
            f'created-timestamp="{created}" post-title="title {pid}" author="a" subreddit-name="sub" '
            f'permalink="/r/sub/comments/{pid}/x/" content-href="https://example.com/{pid}" '
            f'domain="example.com" post-type="link"{cur}></shreddit-post>')


def _page(ids, cursor=None, score=10):
    els = [_post_el(i, score=score, cursor=(cursor if n == len(ids) - 1 else None))
           for n, i in enumerate(ids)]
    return "<html><body>" + "".join(els) + "</body></html>"


@pytest.mark.asyncio
async def test_listing_pages_until_the_limit_with_reddits_cursor():
    page1 = _page([f"a{i}" for i in range(24)], cursor="CUR1")
    page2 = _page([f"b{i}" for i in range(24)], cursor="CUR2")
    sess = ScriptedSession([("ok", page1), ("ok", page2)])
    live = RedditLiveAdapter(session=sess)
    kind, posts = await live.listing("sub", "hot", None, 25)
    assert kind == "ok" and len(posts) == 25
    assert [p for _, _, p in sess.paths][1].endswith("&after=CUR1")
    assert posts[24]["id"] == "b0"
    assert "feedLength=24" in sess.paths[1][2]
    assert all(r == live.listing_reserve for _, r, _ in sess.paths)


def test_listing_paths_map_sorts_and_time_windows():
    live = RedditLiveAdapter(session=ScriptedSession([]))
    assert live.listing_path("x", "top:week", None, 0, None).startswith(
        "/svc/shreddit/community-more-posts/top/?name=x&feedLength=0")
    assert live.listing_path("x", "top:week", None, 0, None).endswith("&t=WEEK")
    assert live.listing_path("x", "controversial", "bogus", 0, None).endswith("&t=DAY")
    assert "/hot/" in live.listing_path("x", "best", None, 0, None)
    assert "&t=" not in live.listing_path("x", "hot", "week", 0, None), "hot is not windowed"


@pytest.mark.asyncio
async def test_listing_keeps_a_short_page_when_page_two_is_refused():
    sess = ScriptedSession([("ok", _page(["a", "b"], cursor="C")), ("throttled", "budget")])
    kind, posts = await RedditLiveAdapter(session=sess).listing("sub", "hot", None, 25)
    assert kind == "ok" and [p["id"] for p in posts] == ["a", "b"]


@pytest.mark.asyncio
async def test_listing_reports_empty_and_markup_changes_distinctly():
    live = RedditLiveAdapter(session=ScriptedSession([("ok", "<html></html>")]))
    assert (await live.listing("sub", "hot", None, 25))[0] == "empty"
    live2 = RedditLiveAdapter(session=ScriptedSession([("ok", _page(["a", "b"], score=None))]))
    kind, reason = await live2.listing("sub", "hot", None, 25)
    assert kind == "markup" and live2.stats["listing_markup"] == 1


@pytest.mark.asyncio
async def test_comments_spend_the_comment_reserve():
    sess = ScriptedSession([("ok", _fixture("reddit_live_comments.html"))])
    live = RedditLiveAdapter(session=sess)
    kind, comments = await live.comments("singularity", "1xbidfc")
    assert kind == "ok" and len(comments) == 7
    op, reserve, path = sess.paths[0]
    assert op == "comments" and reserve == live.comment_reserve > live.listing_reserve
    assert path == "/svc/shreddit/comments/r/singularity/t3_1xbidfc?render-mode=partial"


# ------------------------------------------------------------------- composite
class FakeLive:
    def __init__(self, listing=None, comments=None, can_serve=True):
        self.listing_result = listing
        self.comments_result = comments
        self._can_serve = can_serve
        self.listing_calls = 0
        self.comments_calls = 0
        self.suspect = []

    async def listing(self, subreddit, sort="hot", time_filter=None, limit=25):
        self.listing_calls += 1
        return self.listing_result

    async def comments(self, subreddit, post_id):
        self.comments_calls += 1
        return self.comments_result

    def can_serve(self, op):
        return self._can_serve

    def note_suspect_empty(self, subreddit):
        self.suspect.append(subreddit)

    def health(self):
        return {"enabled": True}

    async def close(self):
        pass


def _live_post(pid, score, comments, age=600.0, stickied=False):
    return {"id": pid, "title": f"t {pid}", "author": "a", "subreddit": "sub",
            "permalink": f"/r/sub/comments/{pid}/x/", "url": f"https://example.com/{pid}",
            "domain": "example.com", "post_type": "link", "score": score, "num_comments": comments,
            "upvote_ratio": 0.9, "created_utc": int(time.time() - age), "stickied": stickied,
            "over_18": False, "spoiler": False, "is_gallery": False, "is_video": False,
            "is_self": False, "flair": "News", "selftext": "", "selftext_html": None}


class FakeArchive(ArcticShiftAdapter):
    """Real normalization, scripted data."""

    def __init__(self, ids_data=None, ids_kind="ok", listing=None, comments=None):
        super().__init__()
        self.ids_data = ids_data or []
        self.ids_kind = ids_kind
        self.listing_result = listing
        self.comments_result = comments
        self.listing_calls = 0
        self.ids_calls = []

    async def _get(self, path, params):
        self.ids_calls.append(params)
        if self.ids_kind != "ok":
            return self.ids_kind, "archive down"
        wanted = set(params["ids"].split(","))
        return "ok", [p for p in self.ids_data if p["id"] in wanted]

    async def listing_raw(self, subreddit, sort="hot", time_filter=None, limit=100):
        self.listing_calls += 1
        return self.listing_result

    async def comments_raw(self, subreddit, post_id, limit=500, depth=5, sort="top"):
        return self.comments_result

    async def close(self):
        pass


class FakeRss:
    def __init__(self, listing=("transient", "rss down"), comments=("transient", "rss down")):
        self.listing_result = listing
        self.comments_result = comments
        self.listing_calls = 0
        self.comments_calls = 0

    async def listing_raw(self, subreddit, sort="hot", time_filter=None, limit=100, max_wait=None):
        self.listing_calls += 1
        return self.listing_result

    async def comments_raw(self, subreddit, post_id, limit=500, depth=5, sort="top", max_wait=None):
        self.comments_calls += 1
        return self.comments_result

    def retry_after_seconds(self):
        return 30

    def health(self):
        return {"backend": "rss"}

    async def close(self):
        pass


def _archive_raw(pid, score=1, age=600.0, settled=False, **extra):
    created = int(time.time() - age)
    raw = {"id": pid, "name": f"t3_{pid}", "title": f"archived {pid}", "author": "a", "subreddit": "sub",
           "permalink": f"/r/sub/comments/{pid}/x/", "url": f"https://example.com/{pid}",
           "score": score, "num_comments": 0, "created_utc": created, "retrieved_on": created + 25,
           "selftext": f"body of {pid}", "media_metadata": {"m": 1}, **extra}
    if settled:
        raw["_meta"] = {"retrieved_2nd_on": created + 36 * 3600}
    return raw


@pytest.mark.asyncio
async def test_live_listing_carries_live_numbers_on_archive_objects():
    live = FakeLive(listing=("ok", [_live_post("p1", 812, 140), _live_post("p2", 33, 5)]))
    archive = FakeArchive(ids_data=[_archive_raw("p1"), _archive_raw("p2")])
    c = RedditCompositeAdapter(archive=archive, rss=FakeRss(), live=live)
    kind, payload = await c.listing_raw("sub", "hot", None, 25)
    assert kind == "ok"
    posts = [ch["data"] for ch in payload["data"]["children"]]
    assert [p["id"] for p in posts] == ["p1", "p2"], "Reddit's ranking is kept"
    assert posts[0]["score"] == 812 and posts[0]["ups"] == 812 and posts[0]["num_comments"] == 140
    assert posts[0]["_metrics_known"] is True and posts[0]["_metrics_source"] == "live"
    assert abs(posts[0]["_metrics_measured_at"] - time.time()) < 5, "live numbers are dated now"
    # Everything the archive knows that the live page does not is preserved.
    assert posts[0]["selftext"] == "body of p1" and posts[0]["media_metadata"] == {"m": 1}
    assert posts[0]["_source"] == "live+archive"
    gw = payload["_gateway"]
    assert gw["source"] == "live" and gw["metrics_known"] is True and gw["stale"] is False
    assert gw["archive_coverage"] == "2/2"
    assert len(archive.ids_calls) == 1, "one bulk lookup per page"
    assert archive.listing_calls == 0


@pytest.mark.asyncio
async def test_a_post_the_archive_lacks_is_built_from_the_live_element():
    live = FakeLive(listing=("ok", [_live_post("new1", 5, 1, age=30)]))
    c = RedditCompositeAdapter(archive=FakeArchive(ids_data=[]), rss=FakeRss(), live=live)
    _, payload = await c.listing_raw("sub", "hot", None, 25)
    post = payload["data"]["children"][0]["data"]
    for key in ("id", "name", "title", "author", "subreddit", "subreddit_name_prefixed",
                "permalink", "url", "url_overridden_by_dest", "domain", "score", "ups",
                "num_comments", "created_utc", "created", "over_18", "is_self",
                "is_gallery", "is_video", "thumbnail", "selftext"):
        assert key in post, f"missing {key}"
    assert post["score"] == 5 and post["_source"] == "live" and post["_metrics_known"] is True
    assert post["link_flair_text"] == "News"


@pytest.mark.asyncio
async def test_live_listing_still_works_when_the_archive_is_down():
    live = FakeLive(listing=("ok", [_live_post("p1", 9, 2)]))
    c = RedditCompositeAdapter(archive=FakeArchive(ids_kind="transient"), rss=FakeRss(), live=live)
    kind, payload = await c.listing_raw("sub", "hot", None, 25)
    assert kind == "ok" and payload["data"]["children"][0]["data"]["score"] == 9
    assert c._health.state == "down"


@pytest.mark.asyncio
async def test_the_bulk_lookup_detects_an_archive_stall():
    old = [_live_post(f"o{i}", 50, 5, age=3 * 3600) for i in range(4)]
    present = [_archive_raw("o0", age=3 * 3600)]
    c = RedditCompositeAdapter(archive=FakeArchive(ids_data=present), rss=FakeRss(),
                               live=FakeLive(listing=("ok", old)))
    await c.listing_raw("sub", "hot", None, 25)
    assert c._health.state == "degraded" and "missing from the archive" in c._health.reason

    # A subreddit the archive holds nothing for proves nothing about a stall.
    c2 = RedditCompositeAdapter(archive=FakeArchive(ids_data=[]), rss=FakeRss(),
                                live=FakeLive(listing=("ok", old)))
    await c2.listing_raw("sub", "hot", None, 25)
    assert c2._health.state == "unknown"


@pytest.mark.asyncio
async def test_unavailable_live_falls_back_to_the_archive_with_honest_flags():
    raw = [_archive_raw("p1", score=1), _archive_raw("p2", score=70, settled=True)]
    a = ArcticShiftAdapter()
    listing = {"kind": "Listing", "data": {"children": [
        {"kind": "t3", "data": a._normalize_post(r, "sub")} for r in raw]}}
    c = RedditCompositeAdapter(archive=FakeArchive(listing=("ok", listing)), rss=FakeRss(),
                               live=FakeLive(listing=("throttled", "budget")))
    kind, payload = await c.listing_raw("sub", "hot", None, 25)
    assert kind == "ok" and payload["_gateway"]["source"] == "archive"
    posts = {ch["data"]["id"]: ch["data"] for ch in payload["data"]["children"]}
    assert posts["p1"]["_metrics_known"] is False, "an ingest placeholder is not a measurement"
    assert posts["p2"]["_metrics_known"] is True
    assert payload["_gateway"]["metrics_known"] is False


@pytest.mark.asyncio
async def test_recent_live_numbers_are_reapplied_to_fallback_answers():
    live = FakeLive(listing=("ok", [_live_post("p1", 812, 140)]))
    archive = FakeArchive(ids_data=[_archive_raw("p1")])
    c = RedditCompositeAdapter(archive=archive, rss=FakeRss(), live=live)
    await c.listing_raw("sub", "hot", None, 25)

    # Next cycle the live budget is spent; the archive page still says score 1.
    live.listing_result = ("throttled", "budget")
    listing = {"kind": "Listing", "data": {"children": [
        {"kind": "t3", "data": archive._normalize_post(_archive_raw("p1"), "sub")}]}}
    archive.listing_result = ("ok", listing)
    _, payload = await c.listing_raw("sub", "hot", None, 25)
    post = payload["data"]["children"][0]["data"]
    assert post["score"] == 812 and post["_metrics_known"] is True
    assert post["_metrics_source"] == "live_cache"
    seen_at = c._live_metrics["p1"][0]
    assert post["_metrics_measured_at"] == int(seen_at), "dated when the live page was read"

    # Past the TTL the cached number is no longer trusted.
    c._live_metrics_ttl = 0
    archive.listing_result = ("ok", {"kind": "Listing", "data": {"children": [
        {"kind": "t3", "data": archive._normalize_post(_archive_raw("p1"), "sub")}]}})
    _, payload2 = await c.listing_raw("sub", "hot", None, 25)
    assert payload2["data"]["children"][0]["data"]["_metrics_known"] is False


@pytest.mark.asyncio
async def test_an_empty_live_page_contradicted_by_the_archive_renavigates():
    a = ArcticShiftAdapter()
    listing = {"kind": "Listing", "data": {"children": [
        {"kind": "t3", "data": a._normalize_post(_archive_raw("p1", age=600), "sub")}]}}
    live = FakeLive(listing=("empty", "no posts"))
    c = RedditCompositeAdapter(archive=FakeArchive(listing=("ok", listing)), rss=FakeRss(), live=live)
    kind, _ = await c.listing_raw("sub", "hot", None, 25)
    assert kind == "ok" and live.suspect == ["sub"]


def _comments_payload(post, forest):
    return [
        {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": post}]}},
        {"kind": "Listing", "data": {"children": forest}},
    ]


def _t1(cid, score, depth=0, parent=None, replies=None):
    return {"kind": "t1", "data": {
        "id": cid, "name": f"t1_{cid}", "score": score, "ups": score, "depth": depth,
        "parent_id": parent or "t3_p1", "created_utc": 1000, "body": f"archived {cid}",
        "replies": {"kind": "Listing", "data": {"children": replies}} if replies else "",
    }}


def _live_c(cid, score, parent=None, depth=0):
    return {"id": cid, "parent": parent, "depth": depth, "score": score, "author": "u",
            "created_utc": 2000, "permalink": "", "is_submitter": False, "distinguished": None,
            "body": f"live {cid}", "body_html": f"<p>live {cid}</p>"}


@pytest.mark.asyncio
async def test_live_comment_scores_overlay_and_rerank_the_archive_tree():
    post = ArcticShiftAdapter()._normalize_post(_archive_raw("p1"), "sub")
    forest = [_t1("c1", 1), _t1("c2", 1, replies=[_t1("c3", 1, depth=1, parent="t1_c2")])]
    live = FakeLive(comments=("ok", [
        _live_c("c2", 300), _live_c("c3", 40, parent="t1_c2", depth=1),
        _live_c("c1", 12),
        _live_c("c9", 90),                               # archive missed it
        _live_c("c10", 7, parent="t1_c2", depth=1),      # a reply the archive missed
    ]))
    archive = FakeArchive(comments=("ok", _comments_payload(post, forest)))
    c = RedditCompositeAdapter(archive=archive, rss=FakeRss(), live=live)
    kind, payload = await c.comments_raw("sub", "p1", limit=500, depth=5, sort="top")
    assert kind == "ok"
    top = [ch["data"] for ch in payload[1]["data"]["children"]]
    assert [d["id"] for d in top] == ["c2", "c9", "c1"], "re-ranked by live score"
    assert top[0]["score"] == 300 and top[0]["_score_live"] is True
    replies = [ch["data"] for ch in top[0]["replies"]["data"]["children"]]
    assert [d["id"] for d in replies] == ["c3", "c10"]
    assert replies[1]["parent_id"] == "t1_c2" and replies[1]["depth"] == 1
    assert top[1]["body"] == "live c9" and top[1]["link_id"] == "t3_p1"
    gw = payload[0]["_gateway"]
    assert gw["live_comments"] == {"status": "ok", "overlaid": 3, "grafted": 2}
    assert top[2]["body"] == "archived c1", "archive bodies are kept"


@pytest.mark.asyncio
async def test_live_comments_respect_the_limit_and_depth():
    post = ArcticShiftAdapter()._normalize_post(_archive_raw("p1"), "sub")
    live = FakeLive(comments=("ok", [_live_c("a", 5), _live_c("b", 4),
                                     _live_c("deep", 3, parent="t1_a", depth=1)]))
    archive = FakeArchive(comments=("ok", _comments_payload(post, [_t1("x", 1)])))
    c = RedditCompositeAdapter(archive=archive, rss=FakeRss(), live=live)
    _, payload = await c.comments_raw("sub", "p1", limit=2, depth=0, sort="top")
    ids = [ch["data"]["id"] for ch in payload[1]["data"]["children"]]
    assert sorted(ids) == ["a", "x"], "one graft fills the limit; depth 0 forbids replies"


@pytest.mark.asyncio
async def test_old_posts_and_a_spent_budget_skip_the_live_request():
    old_post = ArcticShiftAdapter()._normalize_post(_archive_raw("p1", age=4 * 86400, settled=True), "sub")
    live = FakeLive(comments=("ok", [_live_c("c1", 99)]))
    archive = FakeArchive(comments=("ok", _comments_payload(old_post, [_t1("c1", 50)])))
    c = RedditCompositeAdapter(archive=archive, rss=FakeRss(), live=live)
    _, payload = await c.comments_raw("sub", "p1")
    assert live.comments_calls == 0
    assert payload[0]["_gateway"]["live_comments"]["status"] == "skipped_old_post"

    fresh = ArcticShiftAdapter()._normalize_post(_archive_raw("p2"), "sub")
    live2 = FakeLive(comments=("ok", []), can_serve=False)
    c2 = RedditCompositeAdapter(archive=FakeArchive(comments=("ok", _comments_payload(fresh, []))),
                                rss=FakeRss(), live=live2)
    _, payload2 = await c2.comments_raw("sub", "p2")
    assert live2.comments_calls == 0
    assert payload2[0]["_gateway"]["live_comments"]["status"] == "skipped_budget"


@pytest.mark.asyncio
async def test_a_post_missing_from_the_archive_gets_live_comments_before_rss():
    live = FakeLive(comments=("ok", [_live_c("a", 10), _live_c("b", 3, parent="t1_a", depth=1)]))
    rss = FakeRss(comments=("ok", _comments_payload({"id": "p1", "_metrics_known": False}, [])))
    c = RedditCompositeAdapter(archive=FakeArchive(comments=("terminal", "not_found (404)")),
                               rss=rss, live=live)
    kind, payload = await c.comments_raw("sub", "p1")
    assert kind == "ok" and payload[0]["_gateway"]["source"] == "live"
    assert rss.comments_calls == 0
    top = payload[1]["data"]["children"]
    assert top[0]["data"]["id"] == "a"
    assert top[0]["data"]["replies"]["data"]["children"][0]["data"]["id"] == "b"


@pytest.mark.asyncio
async def test_the_comments_post_gets_live_numbers_from_a_recent_listing():
    live = FakeLive(listing=("ok", [_live_post("p1", 812, 140)]), comments=("ok", []))
    post = ArcticShiftAdapter()._normalize_post(_archive_raw("p1"), "sub")
    archive = FakeArchive(ids_data=[_archive_raw("p1")], comments=("ok", _comments_payload(post, [])))
    c = RedditCompositeAdapter(archive=archive, rss=FakeRss(), live=live)
    await c.listing_raw("sub", "hot", None, 25)
    _, payload = await c.comments_raw("sub", "p1")
    head = payload[0]["data"]["children"][0]["data"]
    assert head["score"] == 812 and head["num_comments"] == 140
    assert payload[0]["_gateway"]["metrics_known"] is True


def test_health_reports_the_live_session():
    c = RedditCompositeAdapter(archive=FakeArchive(), rss=FakeRss(), live=FakeLive())
    h = c.health()
    assert h["live"] == {"enabled": True}
    c2 = RedditCompositeAdapter(archive=FakeArchive(), rss=FakeRss(), live=None)
    assert c2.health()["live"] == {"enabled": False}


def test_live_can_be_disabled_by_environment(monkeypatch):
    monkeypatch.setenv("REDDIT_LIVE_ENABLED", "false")
    c = RedditCompositeAdapter(archive=FakeArchive(), rss=FakeRss())
    assert c.live is None


# ------------------------------------------------------------------ posts by id
@pytest.mark.asyncio
async def test_posts_by_id_returns_settled_archive_numbers_in_request_order():
    old = 40 * 3600
    archive = FakeArchive(ids_data=[
        _archive_raw("s1", score=2394, age=old, settled=True, num_comments=211),
        _archive_raw("u1", score=1, age=600),
    ])
    live = FakeLive()
    c = RedditCompositeAdapter(archive=archive, rss=FakeRss(), live=live)
    kind, payload = await c.posts_by_ids(["u1", "gone", "s1"])
    assert kind == "ok"
    posts = [ch["data"] for ch in payload["data"]["children"]]
    assert [p["id"] for p in posts] == ["u1", "s1"], "request order, unknown ids absent"
    settled, fresh = posts[1], posts[0]
    assert settled["score"] == 2394 and settled["num_comments"] == 211
    assert settled["_metrics_known"] is True and settled["_metrics_source"] == "archive"
    assert settled["_metrics_measured_at"] == settled["created_utc"] + 36 * 3600
    assert fresh["_metrics_known"] is False, "an unsettled archive number stays a placeholder"
    gw = payload["_gateway"]
    assert gw["requested"] == 3 and gw["found"] == 2 and gw["missing"] == ["gone"]
    assert gw["metrics_known_count"] == 1 and gw["metrics_known"] is False
    assert len(archive.ids_calls) == 1, "one bulk lookup"
    assert live.listing_calls == 0 and live.comments_calls == 0, "no live budget spent"


@pytest.mark.asyncio
async def test_posts_by_id_prefers_a_recent_live_reading():
    live = FakeLive(listing=("ok", [_live_post("p1", 812, 140)]))
    archive = FakeArchive(ids_data=[_archive_raw("p1")])
    c = RedditCompositeAdapter(archive=archive, rss=FakeRss(), live=live)
    await c.listing_raw("sub", "hot", None, 25)
    _, payload = await c.posts_by_ids(["p1"])
    post = payload["data"]["children"][0]["data"]
    assert post["score"] == 812 and post["_metrics_source"] == "live_cache"
    assert payload["_gateway"]["metrics_known"] is True


@pytest.mark.asyncio
async def test_posts_by_id_reports_an_archive_outage_as_transient():
    c = RedditCompositeAdapter(archive=FakeArchive(ids_kind="transient"), rss=FakeRss(), live=FakeLive())
    kind, _ = await c.posts_by_ids(["p1"])
    assert kind == "transient"
    assert c._health.state == "down"
    assert c.route_counts.get("posts:none") == 1


class _PostsOnlyReddit:
    """Router-level stand-in exposing just the by-id lookup."""

    def __init__(self):
        self.calls = []

    async def posts_by_ids(self, ids):
        self.calls.append(list(ids))
        children = [{"kind": "t3", "data": {"id": i, "score": 5, "_metrics_known": True}} for i in ids]
        return "ok", {"kind": "Listing", "data": {"children": children}, "_gateway": {"source": "archive"}}


@pytest.fixture
def reddit_app(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from gateway.config.registry import ProviderRegistry
    from gateway.storage import storage

    monkeypatch.setattr(storage, "DB_PATH", str(tmp_path / "gateway.db"))
    monkeypatch.setattr(storage, "db_conn", storage.init_db())
    fakes = {"reddit": _PostsOnlyReddit()}
    real_get = ProviderRegistry.get
    monkeypatch.setattr(ProviderRegistry, "get", lambda self, name: fakes.get(name) or real_get(self, name))

    from gateway.routers.api import create_app
    yield TestClient(create_app()), fakes
    storage.db_conn.close()


def test_posts_endpoint_normalizes_ids_and_caches(reddit_app):
    client, fakes = reddit_app
    h = {"X-Client-Id": "posts-test"}
    r = client.post("/v1/reddit/posts", headers=h, json={"ids": ["T3_AbC1", "abc1", " xyz9 "]})
    assert r.status_code == 200, r.text
    assert fakes["reddit"].calls == [["abc1", "xyz9"]], "t3_ prefix, case and duplicates are folded"
    assert [ch["data"]["id"] for ch in r.json()["data"]["children"]] == ["abc1", "xyz9"]
    assert r.headers["X-Cache"] == "MISS"
    again = client.post("/v1/reddit/posts", headers=h, json={"ids": ["abc1", "xyz9"]})
    assert again.headers["X-Cache"] == "HIT" and len(fakes["reddit"].calls) == 1


def test_posts_endpoint_rejects_bad_ids(reddit_app):
    client, fakes = reddit_app
    h = {"X-Client-Id": "posts-test"}
    assert client.post("/v1/reddit/posts", headers=h, json={"ids": []}).status_code == 422
    assert client.post("/v1/reddit/posts", headers=h, json={"ids": ["not an id"]}).status_code == 422
    too_many = [f"a{i}" for i in range(101)]
    assert client.post("/v1/reddit/posts", headers=h, json={"ids": too_many}).status_code == 422
    assert fakes["reddit"].calls == []


def test_posts_endpoint_says_when_the_backend_cannot_look_up_ids(reddit_app):
    client, fakes = reddit_app
    fakes["reddit"] = object()
    r = client.post("/v1/reddit/posts", headers={"X-Client-Id": "posts-test"}, json={"ids": ["abc1"]})
    assert r.status_code == 501
