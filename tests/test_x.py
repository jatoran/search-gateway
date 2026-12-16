"""The x provider: x.com's logged-out pages first, the X API inside a gateway-wide daily budget.

Fixtures in ``tests/fixtures/x`` are real logged-out pages saved 2026-12-06 (gzipped). Synthetic pages
cover what those cannot show (protected, suspended, format changes). The X API is faked; its JSON is a
real response captured the same day.
"""

import gzip
import json
import pathlib
import time

import pytest

from gateway.adapters.x import XAdapter
from gateway.adapters.x_api import ApiCallError, ApiPage, ApiResourceError, api_post
from gateway.adapters.x_common import (
    Post,
    XAccountNotFound,
    XAccountProtected,
    XAccountUnavailable,
    XApiBudgetExhausted,
    XBadQuery,
    XUnavailable,
    normalize_handle,
    parse_post_query,
    post_to_result,
    snowflake_ms,
)
from gateway.adapters.x_store import BudgetRefused, XStore
from gateway.adapters.x_web import PageRead, parse_profile_page, parse_status_page
from gateway.util.cache_policy import search_cache_ttl
from gateway.util.quota import QuotaContext, quota_context

FIX = pathlib.Path(__file__).parent / "fixtures" / "x"


def page(name: str) -> str:
    if not (FIX / name).exists():
        pytest.skip(f"{name}: a captured page, left out of the public repository: other people's posts")
    return gzip.decompress((FIX / name).read_bytes()).decode("utf-8")


def synthetic(*payloads, kind='"Result.Ok"') -> str:
    """A page carrying ``payloads`` the way x.com does: seroval messages holding JSON strings."""
    scripts = "".join(
        f'<script>($R=>$R[{i}].next($R[{i + 1}]={{kind:{kind},value:{json.dumps(json.dumps(p))}}}))($R["x"])</script>'
        for i, p in enumerate(payloads))
    return f"<html><head></head><body>{scripts}</body></html>"


def user_payload(**result):
    return {"data": {"user_result_by_screen_name": {"result": {"__typename": "User", "rest_id": "42",
                                                               "core": {"screen_name": "someone", "name": "Some One"},
                                                               **result}}}}


def tweet(rest_id, text="hello", **extra):
    return {"__typename": "Tweet", "rest_id": rest_id,
            "core": {"user_results": {"result": {"rest_id": "42", "core": {"screen_name": "someone", "name": "Some One"}}}},
            "details": {"full_text": text, "created_at_ms": snowflake_ms(rest_id), "display_text_range": [0, len(text)]},
            "counts": {"favorite_count": 1}, "views": {"count": "10"}, **extra}


def timeline_payload(*tweets, pinned=None):
    instructions = []
    if pinned:
        instructions.append({"__typename": "TimelinePinEntry",
                             "entry": {"entry_id": f"tweet-{pinned['rest_id']}",
                                       "content": {"content": {"tweet_results": {"result": pinned}}}}})
    instructions.append({"__typename": "TimelineAddEntries",
                         "entries": [{"entry_id": f"tweet-{t['rest_id']}",
                                      "content": {"content": {"tweet_results": {"result": t}}}} for t in tweets]})
    return {"data": {"user_result_by_screen_name": {"result": {
        "__typename": "User", "rest_id": "42", "profile_user_originals_timeline": {"timeline": {"instructions": instructions}}}}}}


# ------------------------------------------------------------------ parsing real pages
def test_profile_page_reads_the_newest_originals_with_numbers_media_and_quotes():
    read = parse_profile_page(page("profile_testingcatalog.html.gz"), 200)
    assert read.kind == "ok"
    assert read.user == {"id": "3980735590", "handle": "testingcatalog", "name": read.user["name"], "protected": False}
    ids = [p.id for p in read.posts]
    assert len(ids) == 5 and ids == sorted(ids, key=int, reverse=True)
    newest = read.posts[0]
    assert newest.id == "2129570244771393983" and newest.handle == "testingcatalog"
    assert abs(newest.created_ms - snowflake_ms(newest.id)) < 1000
    assert newest.views and newest.likes and newest.backend == "web"
    assert [m["type"] for m in newest.media] == ["image", "image"]
    assert all(m["url"].startswith("https://pbs.twimg.com/media/") for m in newest.media)
    assert "Waiting for Grok 4.8 now on December 9!" in newest.text, "a long post carries its full text"
    assert not any("https://t.co/" in p.text for p in read.posts), "media links dropped, other links expanded"
    quoted = [p for p in read.posts if p.quote]
    assert quoted and all(q.quote["id"] and q.quote["text"] is not None for q in quoted)
    assert not any(p.is_pinned for p in read.posts)


def test_profile_page_flags_the_pinned_post_and_expands_links():
    read = parse_profile_page(page("profile_openai.html.gz"), 200)
    assert read.kind == "ok"
    assert sum(p.is_pinned for p in read.posts) == 1
    assert sum(not p.is_pinned for p in read.posts) == 4
    with_links = [p for p in read.posts if p.links]
    assert with_links and all(link.startswith("http") and "t.co/" not in link for p in with_links for link in p.links)


def test_profile_page_gives_videos_as_mp4_with_a_poster():
    read = parse_profile_page(page("profile_claudedevs.html.gz"), 200)
    videos = [m for p in read.posts for m in p.media if m["type"] == "video"]
    assert videos and all(v["url"].startswith("https://video.twimg.com/") and ".mp4" in v["url"] for v in videos)
    assert all(v["poster"].startswith("https://pbs.twimg.com/") for v in videos)


def test_an_unknown_account_is_not_found():
    assert parse_profile_page(page("profile_not_found_404.html.gz"), 404).kind == "not_found"


def test_status_page_reads_the_post_and_its_replies():
    read = parse_status_page(page("status_karpathy_2125779541952246039.html.gz"), 200, "2125779541952246039")
    assert read.kind == "ok" and read.focal.id == "2125779541952246039" and read.focal.handle == "karpathy"
    assert len(read.posts) == 3
    for reply in read.posts:
        assert reply.in_reply_to_id == "2125779541952246039"
        assert reply.replying_to == ["karpathy"]
        assert not reply.text.startswith("@karpathy"), "the display range drops the reply's leading mention"


# ------------------------------------------------------------------ parsing: what real pages could not show
def test_a_protected_account_is_reported_as_protected():
    html = synthetic(user_payload(privacy={"protected": True}))
    read = parse_profile_page(html, 200)
    assert read.kind == "protected" and read.user["id"] == "42"


def test_an_unavailable_account_carries_x_coms_reason():
    html = synthetic({"data": {"user_result_by_screen_name": {"result": {"__typename": "UserUnavailable", "reason": "Suspended"}}}})
    read = parse_profile_page(html, 200)
    assert read.kind == "unavailable" and read.reason == "Suspended"


@pytest.mark.parametrize("html,status,kind", [
    ("<html><body>Something went wrong</body></html>", 200, "no_payload"),
    (synthetic({"data": {"something_else": {}}}), 200, "no_user"),
    (synthetic(user_payload(privacy={"protected": False})), 200, "no_timeline"),
    (synthetic(user_payload(privacy={"protected": False}), timeline_payload()), 200, "empty"),
    ("<html>gateway error</html>", 404, "http_404"),
    ("", 503, "http_503"),
])
def test_unreadable_pages_are_structural_failures_never_an_empty_timeline(html, status, kind):
    read = parse_profile_page(html, status)
    assert read.kind == kind and read.structural and not read.posts


def test_synthetic_timeline_with_pin_and_escapes():
    html = synthetic(user_payload(privacy={"protected": False}),
                     timeline_payload(tweet("2000000000000000002", "new <b>   café"),
                                      tweet("2000000000000000001"), pinned=tweet("1000000000000000001", "pinned")))
    html = html.replace("<b>", "\\x3Cb>")       # seroval escapes '<' inside scripts
    read = parse_profile_page(html, 200)
    assert read.kind == "ok"
    assert [p.id for p in read.posts] == ["2000000000000000002", "2000000000000000001", "1000000000000000001"]
    assert read.posts[0].text.startswith("new <b>") and "café" in read.posts[0].text
    assert read.posts[2].is_pinned


def test_payloads_are_read_whatever_tag_x_gives_them():
    # x.com renamed the tag from "Result.Ok" to 0 in December 2026, and every page read as no_payload.
    tomb = {"data": {"tweet_result_by_rest_id": {"result": {"__typename": "TweetTombstone"}}}}
    for kind in ('"Result.Ok"', "0"):
        assert parse_status_page(synthetic(tomb, kind=kind), 200, "5").kind == "post_missing"


def test_timeline_posts_are_read_under_either_name_of_their_content():
    # "content" inside an entry became "itemContent" in December 2026, and every timeline read as empty.
    for key in ("content", "itemContent"):
        entry = {"entry_id": "tweet-7", "content": {key: {"tweet_results": {"result": tweet("7")}}}}
        timeline = {"timeline": {"instructions": [{"__typename": "TimelineAddEntries", "entries": [entry]}]}}
        read = parse_profile_page(synthetic(user_payload(), user_payload(profile_user_originals_timeline=timeline)), 200)
        assert read.kind == "ok" and [p.id for p in read.posts] == ["7"], key


def test_a_status_page_without_post_data_is_structural_but_a_tombstone_is_post_missing():
    assert parse_status_page(synthetic({"data": {}}), 200, "5").kind == "no_post_data"
    tomb = synthetic({"data": {"tweet_result_by_rest_id": {"result": {"__typename": "TweetTombstone"}}}})
    assert parse_status_page(tomb, 200, "5").kind == "post_missing"


# ------------------------------------------------------------------ identifiers and output shape
@pytest.mark.parametrize("raw,handle", [("karpathy", "karpathy"), ("@OpenAI", "OpenAI"),
                                        ("https://x.com/DrJimFan", "DrJimFan"), ("twitter.com/gdb/", "gdb")])
def test_handles(raw, handle):
    assert normalize_handle(raw) == handle


@pytest.mark.parametrize("raw", ["", "a b", "x" * 16, "https://example.com/x"])
def test_bad_handles(raw):
    with pytest.raises(XBadQuery):
        normalize_handle(raw)


def test_post_queries():
    assert parse_post_query("123") == (None, "123")
    assert parse_post_query("karpathy/123") == ("karpathy", "123")
    assert parse_post_query("https://x.com/karpathy/status/123?s=20") == ("karpathy", "123")
    assert parse_post_query("https://x.com/i/web/status/123") == (None, "123")
    with pytest.raises(XBadQuery):
        parse_post_query("not a post")


def test_results_keep_the_shape_of_the_nitter_provider():
    read = parse_profile_page(page("profile_testingcatalog.html.gz"), 200)
    r = post_to_result(read.posts[0]).model_dump()
    meta = r["provider_meta"]
    for key in ("id", "permalink", "twitter_url", "author", "date_iso", "engagement", "media", "quote",
                "is_retweet", "is_pinned", "replying_to"):
        assert key in meta
    assert r["url"] == meta["twitter_url"] == "https://x.com/testingcatalog/status/2129570244771393983"
    assert meta["author"]["handle"] == "testingcatalog" and meta["date_iso"].endswith("Z")
    assert set(meta["engagement"]) >= {"likes", "retweets", "replies", "views"}
    assert r["result_type"] == "tweet" and r["published_at"] == meta["date_iso"]


# ------------------------------------------------------------------ the API mapping (real response, 2026-12-06)
API_RESPONSE = {
    "data": [
        {"author_id": "3980735590", "conversation_id": "2129570244771393983", "created_at": "2026-12-06T13:34:47.000Z",
         "entities": {"urls": [{"display_url": "testingcatalog.com/grok-4-8-tease…", "end": 51, "start": 28,
                                "expanded_url": "https://www.testingcatalog.com/grok-4-8-teaser-hints-at-december-9-release-date/",
                                "url": "https://t.co/jOztygsHYg"}]},
         "id": "2129570248584053192", "in_reply_to_user_id": "3980735590", "lang": "en",
         "public_metrics": {"bookmark_count": 3, "impression_count": 4191, "like_count": 20, "quote_count": 0,
                            "reply_count": 0, "repost_count": 2},
         "referenced_tweets": [{"id": "2129570244771393983", "type": "replied_to"}],
         "text": "More details on Grok 4.8 🗞️\nhttps://t.co/jOztygsHYg"},
        {"attachments": {"media_keys": ["3_2129570240396718080", "3_2129570240405053440"]},
         "author_id": "3980735590", "created_at": "2026-12-06T13:34:46.000Z",
         "entities": {"urls": [
             {"display_url": "pic.x.com/UGD7Yx5DHk", "end": 303, "start": 280, "media_key": "3_2129570240396718080",
              "expanded_url": "https://x.com/testingcatalog/status/2129570244771393983/photo/1", "url": "https://t.co/UGD7Yx5DHk"},
             {"display_url": "pic.x.com/UGD7Yx5DHk", "end": 303, "start": 280, "media_key": "3_2129570240405053440",
              "expanded_url": "https://x.com/testingcatalog/status/2129570244771393983/photo/2", "url": "https://t.co/UGD7Yx5DHk"}]},
         "id": "2129570244771393983", "lang": "en",
         "note_tweet": {"text": "ICYMI 👀: Grok Bot uses Grok Build agents ... Waiting for Grok 4.8 now on December 9!"},
         "public_metrics": {"bookmark_count": 47, "impression_count": 21101, "like_count": 256, "quote_count": 8,
                            "reply_count": 64, "repost_count": 11},
         "text": "ICYMI 👀: Grok Bot uses Grok Build agents ... https://t.co/UGD7Yx5DHk"},
    ],
    "includes": {"media": [
        {"height": 2034, "media_key": "3_2129570240396718080", "type": "photo",
         "url": "https://pbs.twimg.com/media/HY3A2ccW8AAJwj3.jpg", "width": 1398},
        {"height": 2034, "media_key": "3_2129570240405053440", "type": "photo",
         "url": "https://pbs.twimg.com/media/HY3A2ceWIAA04z4.jpg", "width": 1398}]},
    "meta": {"newest_id": "2129570248584053192", "oldest_id": "2129570244771393983", "result_count": 2},
}


def test_api_posts_map_to_the_same_canonical_post():
    media = {m["media_key"]: m for m in API_RESPONSE["includes"]["media"]}
    author = {"id": "3980735590", "handle": "testingcatalog", "name": "TestingCatalog"}
    thread, root = (api_post(d, media, author) for d in API_RESPONSE["data"])
    assert root.text.endswith("Waiting for Grok 4.8 now on December 9!") and "t.co" not in root.text
    assert [m["type"] for m in root.media] == ["image", "image"]
    assert (root.likes, root.retweets, root.views, root.bookmarks) == (256, 11, 21101, 47)
    assert abs(root.created_ms - snowflake_ms(root.id)) < 1000
    assert thread.in_reply_to_id == root.id and thread.replying_to == ["testingcatalog"], "a self-thread continuation"
    assert "https://www.testingcatalog.com/grok-4-8-teaser" in thread.text and thread.links
    assert thread.backend == root.backend == "api"


# ------------------------------------------------------------------ the budget ledger
@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("X_DB_PATH", str(tmp_path / "x.db"))
    return XStore(budget_usd=0.10, post_usd=0.005, user_usd=0.010)


def test_reservations_hold_the_worst_case_until_settled(store):
    holds = [store.reserve("users/tweets", max_posts=5, min_posts=5) for _ in range(4)]   # 4 x $0.025 = $0.10
    with pytest.raises(BudgetRefused) as refused:
        store.reserve("users/tweets", max_posts=5, min_posts=5)
    assert refused.value.spent_usd == pytest.approx(0.10) and refused.value.resets_at.endswith("T00:00:00Z")
    for h in holds:
        store.settle(h, http_status=200, post_ids=[])                                     # nothing new: free
    assert store.snapshot()["spent_today_usd"] == 0
    assert store.reserve("users/tweets", max_posts=5, min_posts=5).posts == 5


def test_a_post_is_billed_once_per_day_however_often_it_returns(store):
    a = store.reserve("users/tweets", max_posts=5)
    assert store.settle(a, http_status=200, post_ids=["1", "2"]) == pytest.approx(0.010)
    b = store.reserve("users/tweets", max_posts=5)
    assert store.settle(b, http_status=200, post_ids=["2", "3"]) == pytest.approx(0.005)
    assert store.snapshot()["spent_today_usd"] == pytest.approx(0.015)


def test_the_last_cents_cannot_buy_a_minimum_page(store):
    for n in range(3):
        store.settle(store.reserve("users/tweets", max_posts=5), http_status=200,
                     post_ids=[f"{n}{i}" for i in range(5)])                                 # $0.075 spent
    snap = store.snapshot()
    assert snap["remaining_today_usd"] == pytest.approx(0.025)
    store.settle(store.reserve("users/by/username", users=1), http_status=200, user_ids=["9"])  # $0.085
    with pytest.raises(BudgetRefused):
        store.reserve("users/tweets", max_posts=5, min_posts=5)                            # needs $0.025
    assert store.reserve("tweets/:id", max_posts=1, min_posts=1).posts == 1                # $0.005 still fits


def test_a_reservation_left_by_a_crash_stays_counted(store):
    store.reserve("users/tweets", max_posts=5, now=time.time() - 3600)
    store._pruned_day = None                    # the next reservation runs the day's housekeeping
    store.reserve("users/tweets", max_posts=1)
    snap = store.snapshot()
    assert snap["calls_today"]["abandoned"]["calls"] == 1
    assert snap["spent_today_usd"] == pytest.approx(0.030)


def test_account_ids_are_remembered_by_handle(store):
    store.remember_user({"id": "42", "handle": "SomeOne", "name": "S", "protected": False}, "web")
    assert store.user("someone") == {"id": "42", "handle": "SomeOne", "name": "S", "protected": False}
    assert store.user_by_id("42")["handle"] == "SomeOne" and store.users_known() == 1


# ------------------------------------------------------------------ routing
def web_page(*posts, user=None, kind="ok"):
    return PageRead(kind, 200, user=user if user is not None else {"id": "42", "handle": "someone", "name": "S", "protected": False},
                    posts=list(posts))


def wpost(pid, pinned=False):
    return Post(id=pid, handle="someone", name="S", author_id="42", created_ms=None, text=f"post {pid}",
                backend="web", is_pinned=pinned)


class FakeApi:
    configured = True

    def __init__(self, pages=None, user=None, error=None):
        self.pages = list(pages or [])
        self.user = user or {"id": "42", "handle": "someone", "name": "S", "protected": False}
        self.error = error
        self.calls = []
        self.last_error = None
        self.last_ok_at = None

    async def timeline(self, user_id, author, *, since_id=None, until_id=None, max_results=5):
        self.calls.append(("timeline", user_id, since_id, until_id, max_results))
        if self.error:
            raise self.error
        posts = self.pages.pop(0) if self.pages else []
        return ApiPage(posts=[Post(id=p, handle=author["handle"], name=author.get("name"), author_id=user_id,
                                   created_ms=None, text=f"api {p}", backend="api") for p in posts],
                       result_count=len(posts))

    async def user_by_username(self, handle):
        self.calls.append(("user", handle))
        return self.user

    async def post(self, post_id, author):
        self.calls.append(("post", post_id))
        return Post(id=post_id, handle=author.get("handle"), name=None, author_id="42", created_ms=None,
                    text="api post", backend="api")

    async def check(self):
        return {"configured": True, "ok": True}

    async def close(self):
        pass


@pytest.fixture
def adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("X_DB_PATH", str(tmp_path / "x.db"))
    adp = XAdapter({"x_api": {"daily_budget_usd": 0.10}})
    adp.api = FakeApi()
    adp.web_reads = []

    def serve(pages):
        queue = list(pages)

        async def profile(handle):
            adp.web_reads.append(handle)
            return queue.pop(0) if len(queue) > 1 else queue[0]
        adp.web.profile = profile
    adp.serve = serve
    return adp


@pytest.mark.asyncio
async def test_a_readable_page_answers_without_touching_the_api(adapter):
    adapter.serve([web_page(wpost("105"), wpost("104"), wpost("90", pinned=True))])
    posts, backend = await adapter.fetch_profile("someone")
    assert backend == "web" and [p.id for p in posts] == ["105", "104", "90"]
    assert adapter.api.calls == [] and adapter.store.user("someone")["id"] == "42"


@pytest.mark.asyncio
async def test_since_id_returns_only_newer_posts_and_drops_the_old_pin(adapter):
    adapter.serve([web_page(wpost("105"), wpost("104"), wpost("103"), wpost("102"), wpost("90", pinned=True))])
    posts, _ = await adapter.fetch_profile("someone", since_id="103")
    assert [p.id for p in posts] == ["105", "104"] and not any(p.gap_before for p in posts)
    assert adapter.api.calls == []


@pytest.mark.asyncio
async def test_a_full_page_newer_than_since_id_is_filled_from_the_api(adapter):
    adapter.serve([web_page(*(wpost(str(i)) for i in (110, 109, 108, 107)))])
    adapter.api.pages = [["106", "105"]]
    ctx = QuotaContext(quotas=None, client_id="c1", request_id="r1")
    token = quota_context.set(ctx)
    try:
        posts, backend = await adapter.fetch_profile("someone", since_id="100")
    finally:
        quota_context.reset(token)
    assert backend == "web" and [p.id for p in posts] == ["110", "109", "108", "107", "106", "105"]
    assert adapter.api.calls == [("timeline", "42", "100", "107", 5)]
    assert not any(p.gap_before for p in posts), "a short API page closed the gap"
    assert ctx.costs["x"] == pytest.approx(0.010), "the request is charged what X bills"


@pytest.mark.asyncio
async def test_a_gap_the_budget_cannot_fill_is_flagged_not_failed(adapter):
    adapter.store.budget_micros = 0
    adapter.serve([web_page(*(wpost(str(i)) for i in (110, 109, 108, 107)))])
    posts, backend = await adapter.fetch_profile("someone", since_id="100")
    assert backend == "web" and [p.id for p in posts] == ["110", "109", "108", "107"]
    assert [p.id for p in posts if p.gap_before] == ["107"] and adapter.api.calls == []


@pytest.mark.asyncio
async def test_an_unreadable_page_is_answered_by_the_api(adapter):
    adapter.serve([PageRead("no_payload", 200)])
    adapter.store.remember_user({"id": "42", "handle": "someone", "name": "S", "protected": False}, "web")
    adapter.api.pages = [["205", "204"]]
    posts, backend = await adapter.fetch_profile("someone")
    assert backend == "api" and [p.id for p in posts] == ["205", "204"]
    assert adapter.api.calls == [("timeline", "42", None, None, 5)], "the known id avoids a paid user lookup"
    snap = adapter.store.snapshot()
    assert snap["spent_today_usd"] == pytest.approx(0.010) and snap["calls_today"]["done"]["billed_posts"] == 2


@pytest.mark.asyncio
async def test_an_unknown_account_id_costs_one_user_lookup(adapter):
    adapter.serve([PageRead("transport", None, reason="vpn: ConnectError; direct: ConnectError")])
    adapter.api.pages = [[]]
    posts, backend = await adapter.fetch_profile("someone")
    assert posts == [] and backend == "api", "only the API saying 'no posts' is an empty timeline"
    assert [c[0] for c in adapter.api.calls] == ["user", "timeline"]
    assert adapter.store.snapshot()["spent_today_usd"] == pytest.approx(0.010)


@pytest.mark.asyncio
async def test_an_empty_page_is_never_trusted_as_no_posts(adapter):
    adapter.serve([web_page(kind="empty")])
    adapter.api.pages = [["301"]]
    posts, backend = await adapter.fetch_profile("someone")
    assert backend == "api" and [p.id for p in posts] == ["301"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,error", [("not_found", XAccountNotFound), ("protected", XAccountProtected),
                                        ("unavailable", XAccountUnavailable)])
async def test_answers_about_the_account_spend_nothing_and_are_not_provider_failures(adapter, kind, error):
    adapter.serve([PageRead(kind, 404 if kind == "not_found" else 200, reason="Suspended")])
    with pytest.raises(error) as exc:
        await adapter.fetch_profile("someone")
    assert exc.value.provider_healthy and exc.value.public_detail["code"].startswith("account_")
    assert adapter.api.calls == [] and adapter.store.snapshot()["spent_today_usd"] == 0


@pytest.mark.asyncio
async def test_over_budget_with_the_page_failing_is_a_429_with_the_reason(adapter):
    adapter.store.budget_micros = 20_000                      # $0.02: less than a minimum page
    adapter.store.remember_user({"id": "42", "handle": "someone"}, "web")
    adapter.serve([PageRead("http_503", 503)])
    with pytest.raises(XApiBudgetExhausted) as exc:
        await adapter.fetch_profile("someone")
    detail = exc.value.detail
    assert detail["code"] == "x_api_daily_budget_exhausted" and detail["web_failure"] == "http_503"
    assert detail["budget_usd"] == pytest.approx(0.02) and 1 <= exc.value.retry_after <= 900
    assert exc.value.status_code == 429 and adapter.api.calls == []


@pytest.mark.asyncio
async def test_without_a_token_a_failing_page_is_a_503(adapter):
    adapter.api.configured = False
    adapter.serve([PageRead("no_payload", 200)])
    with pytest.raises(XUnavailable) as exc:
        await adapter.fetch_profile("someone")
    assert exc.value.status_code == 503 and exc.value.public_detail["web_failure"] == "no_payload"


@pytest.mark.asyncio
async def test_an_api_outage_behind_a_failing_page_is_a_503_and_spends_nothing(adapter):
    adapter.store.remember_user({"id": "42", "handle": "someone"}, "web")
    adapter.api.error = ApiCallError("api_unavailable", 503, "HTTP 503")
    adapter.serve([PageRead("no_payload", 200)])
    with pytest.raises(XUnavailable) as exc:
        await adapter.fetch_profile("someone")
    assert exc.value.public_detail["api_error"] == "api_unavailable"
    assert adapter.store.snapshot()["spent_today_usd"] == 0


@pytest.mark.asyncio
async def test_the_api_saying_an_account_is_gone_is_an_account_answer(adapter):
    adapter.store.remember_user({"id": "42", "handle": "someone"}, "web")
    adapter.api.error = ApiResourceError("suspended", "User has been suspended")
    adapter.serve([PageRead("no_payload", 200)])
    with pytest.raises(XAccountUnavailable):
        await adapter.fetch_profile("someone")


@pytest.mark.asyncio
async def test_structural_failures_on_several_accounts_suspend_the_page_path(adapter):
    adapter.serve([PageRead("no_payload", 200)])
    for handle in ("a1", "a2", "a3"):
        adapter.store.remember_user({"id": "42", "handle": handle}, "web")
        adapter.api.pages = [["1"]]
        await adapter.fetch_profile(handle)
    assert not adapter.web_health.allow()
    reads = len(adapter.web_reads)
    adapter.store.remember_user({"id": "42", "handle": "a4"}, "web")
    adapter.api.pages = [["2"]]
    _, backend = await adapter.fetch_profile("a4")
    assert backend == "api" and len(adapter.web_reads) == reads, "a suspended path is not read"
    adapter.web_health.suspended_until = 0
    adapter.serve([web_page(wpost("9"))])
    _, backend = await adapter.fetch_profile("someone")
    assert backend == "web" and adapter.web_health.level == 0, "one good read restores the path"


@pytest.mark.asyncio
async def test_a_max_results_cut_under_since_id_is_flagged(adapter):
    adapter.serve([web_page(wpost("105"), wpost("104"), wpost("103"))])
    posts, _ = await adapter.fetch_profile("someone", since_id="100", max_results=2)
    assert [p.id for p in posts] == ["105", "104"] and posts[-1].gap_before


@pytest.mark.asyncio
async def test_fetch_tweet_reads_the_status_page(adapter):
    async def status(post_id, handle=None):
        return parse_status_page(page("status_karpathy_2125779541952246039.html.gz"), 200, post_id)
    adapter.web.status = status
    focal, replies, backend = await adapter.fetch_post("2125779541952246039", None)
    assert backend == "web" and focal.handle == "karpathy" and len(replies) == 3


# ------------------------------------------------------------------ status page paths and redirects
POST = "2125779541952246039"


def web_client(monkeypatch, routes):
    """An XWebClient on the direct egress whose requests are answered by ``routes`` (path -> response)."""
    import httpx

    from gateway.adapters.x_web import XWebClient

    monkeypatch.setenv("X_WEB_EGRESS", "direct")
    monkeypatch.setenv("X_WEB_MIN_INTERVAL_SEC", "0")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        status, headers, body = routes.get(request.url.path, (404, {}, ""))
        return httpx.Response(status, headers=headers, text=body)

    client = XWebClient(lambda: None)
    client._clients["direct:"] = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    return client, seen


def test_pages_are_read_directly_unless_the_vpn_is_opted_in(monkeypatch):
    """A configured proxy alone does not move x.com's page reads onto it."""
    from gateway.adapters.x_web import XWebClient

    monkeypatch.delenv("X_WEB_EGRESS", raising=False)
    assert XWebClient(lambda: "http://gluetun:8888").egress_order == ["direct"]
    monkeypatch.setenv("X_WEB_EGRESS", "vpn,direct")
    assert XWebClient(lambda: "http://gluetun:8888").egress_order == ["vpn", "direct"]


@pytest.mark.asyncio
async def test_a_status_page_without_a_handle_follows_x_coms_redirect_to_the_same_post(monkeypatch):
    client, seen = web_client(monkeypatch, {
        f"/i/status/{POST}": (307, {"location": f"/karpathy/status/{POST}"}, ""),
        f"/karpathy/status/{POST}": (200, {}, page("status_karpathy_2125779541952246039.html.gz")),
    })
    read = await client.status(POST)
    assert read.kind == "ok" and read.focal.handle == "karpathy"
    assert seen == [f"/i/status/{POST}", f"/karpathy/status/{POST}"]


@pytest.mark.asyncio
async def test_a_known_handle_reads_the_canonical_status_page_directly(monkeypatch):
    client, seen = web_client(monkeypatch, {
        f"/karpathy/status/{POST}": (200, {}, page("status_karpathy_2125779541952246039.html.gz")),
    })
    assert (await client.status(POST, "karpathy")).kind == "ok" and seen == [f"/karpathy/status/{POST}"]


@pytest.mark.parametrize("location", ["/i/flow/login?redirect_after_login=%2Fi%2Fstatus%2F1",
                                      "https://evil.example/karpathy/status/2125779541952246039",
                                      "/karpathy/status/999", "http://x.com/karpathy/status/2125779541952246039"])
@pytest.mark.asyncio
async def test_other_redirects_are_not_followed(monkeypatch, location):
    client, seen = web_client(monkeypatch, {f"/i/status/{POST}": (307, {"location": location}, "")})
    read = await client.status(POST)
    assert read.kind == "http_307" and read.structural and seen == [f"/i/status/{POST}"]


def test_search_cache_ttl_prefers_the_providers_own_ttl():
    cfg = {"cache_ttl_seconds": {"fetch:profile": 300}}
    assert search_cache_ttl(cfg, "fetch:profile") == 300
    assert search_cache_ttl(cfg, "fetch:tweet") == search_cache_ttl()


# ------------------------------------------------------------------ the endpoint
class ScriptedX:
    """Stands in for the registered x adapter at the router boundary."""

    def __init__(self):
        self.answer = None

    def capabilities(self):
        return {"ops": ["fetch:profile", "fetch:tweet"], "options_supported": ["max_results", "since_id"]}

    async def search(self, req):
        self.last = req
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def health(self):
        return {"web": {}, "api": {}}


@pytest.fixture
def x_app(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from gateway.config.registry import ProviderRegistry
    from gateway.storage import storage

    monkeypatch.setattr(storage, "DB_PATH", str(tmp_path / "gateway.db"))
    monkeypatch.setattr(storage, "db_conn", storage.init_db())
    monkeypatch.setenv("X_DB_PATH", str(tmp_path / "x.db"))
    fake = ScriptedX()
    real_get = ProviderRegistry.get
    monkeypatch.setattr(ProviderRegistry, "get", lambda self, name: fake if name == "x" else real_get(self, name))
    from gateway.routers.api import create_app
    yield TestClient(create_app()), fake
    storage.db_conn.close()


def _profile(client, handle="someone", **options):
    return client.post("/v1/search", headers={"X-Client-Id": "x-test"},
                       json={"query": handle, "operation": "fetch:profile", "provider": "x",
                             "options": {"cache_mode": "bypass", **options}})


def test_endpoint_passes_since_id_and_returns_posts(x_app):
    client, fake = x_app
    fake.answer = [post_to_result(wpost("105"))]
    r = _profile(client, since_id="100", max_results=20)
    body = r.json()
    assert r.status_code == 200 and body["success"] and body["items_count"] == 1
    assert fake.last.options.since_id == "100" and fake.last.options.max_results == 20
    assert body["results"][0]["provider_meta"]["id"] == "105"


def test_endpoint_rejects_a_malformed_since_id(x_app):
    client, _ = x_app
    assert _profile(client, since_id="abc").status_code == 422


def test_an_unknown_account_fails_with_a_reason_and_never_opens_the_circuit(x_app):
    client, fake = x_app
    fake.answer = XAccountNotFound("ghost", "web")
    for _ in range(7):
        body = _profile(client, "ghost").json()
        assert body["success"] is False
        failure = body["error"]["providers"][0]
        assert failure["status"] == "404" and failure["reason"]["code"] == "account_not_found"
    fake.answer = [post_to_result(wpost("1"))]
    assert _profile(client).json()["success"], "seven not-found answers did not open the breaker"


def test_budget_exhaustion_is_a_429_with_retry_after(x_app):
    client, fake = x_app
    fake.answer = XApiBudgetExhausted(needed_usd=0.025, spent_usd=0.09, budget_usd=0.10,
                                      resets_at="2026-12-07T00:00:00Z", retry_after=900, web_failure="no_payload")
    r = _profile(client)
    assert r.status_code == 429 and r.headers["Retry-After"] == "900"
    assert r.json()["error"]["code"] == "x_api_daily_budget_exhausted"
