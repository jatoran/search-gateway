"""v2 discovery: feeds, sitemaps, listing-page items, map mode, seen streams, Google News decoding, /v2/resolve."""
import asyncio
import gzip
import json

import pytest

from gateway.v2 import discover as v2_discover
from gateway.v2 import gnews, streams
from gateway.v2.feeds import feed_links, parse_feed, parse_sitemap, robots_sitemaps, wordpress_feed_guess, xml_kind
from gateway.v2.links import html_links, item_groups, select_items, url_signature
from v2_support import H, FakeKeenable, env  # noqa: F401

RSS = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>District News</title>
<item><title>Board approves standing desks</title><link>https://dist.example.org/news/board-approves-standing-desks</link>
<pubDate>Wed, 21 Oct 2026 14:00:00 GMT</pubDate><description>&lt;p&gt;The board voted 5-0.&lt;/p&gt;</description></item>
<item><title>Bond election results</title><link>https://dist.example.org/news/bond-election-results</link>
<pubDate>Tue, 20 Oct 2026 09:00:00 GMT</pubDate></item>
<item><title>Sports recap</title><link>https://dist.example.org/sports/recap-week-8</link>
<pubDate>Mon, 19 Oct 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""

GN_RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>Google News</title>
<item><title>District buys carts - Local Paper</title><link>https://news.google.com/rss/articles/CBMiAbc?oc=5</link>
<pubDate>Wed, 21 Oct 2026 14:00:00 GMT</pubDate><source url="https://localpaper.example">Local Paper</source></item>
</channel></rss>"""

NAV = "<nav><a href='/'>Home</a><a href='/news'>News</a><a href='/about'>About</a><a href='/contact'>Contact</a></nav>"
FOOTER = "<footer><a href='/privacy'>Privacy</a><a href='/terms'>Terms</a></footer>"


def listing(feed: bool = True, items=None) -> str:
    items = items or [("board-approves-standing-desks", "Board approves standing desks for all schools", "2026-10-21"),
                      ("bond-election-results", "Bond election results are in for the district", "2026-10-20"),
                      ("new-superintendent-named", "New superintendent named after national search", "2026-10-18"),
                      ("winter-break-schedule", "Winter break schedule and bus changes announced", "2026-10-15")]
    cards = "".join(f"<li class='card'><article><header><h3><a href='/news/{slug}'>{title}</a></h3></header>"
                    f"<time datetime='{d}'>{d}</time><a href='/news/{slug}'>Read More about {title}</a></article></li>"
                    for slug, title, d in items)
    head = "<link rel='alternate' type='application/rss+xml' title='News' href='/news/feed.xml'>" if feed else ""
    return (f"<html><head><title>News</title>{head}</head><body><header class='site'>{NAV}</header>"
            f"<main><h1>District News</h1><ul class='list'>{cards}</ul>"
            f"<a href='/news?page=2'>Next page</a></main>{FOOTER}</body></html>")


# ------------------------------------------------------------------ units

def test_xml_kind_and_feed_parsing():
    assert xml_kind(RSS) == "feed" and xml_kind("<?xml version='1.0'?><urlset></urlset>") == "sitemap"
    assert xml_kind("<?xml version='1.0'?><!DOCTYPE html><html><body></body></html>") is None
    feed = parse_feed(RSS.encode(), "https://dist.example.org/news/feed.xml")
    assert feed.title == "District News" and len(feed.items) == 3
    assert feed.items[0].published == "2026-10-21T14:00:00Z" and feed.items[0].summary == "The board voted 5-0."


def test_sitemaps_and_robots():
    index = ("<sitemapindex xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'><sitemap><loc>https://x.org/s1.xml</loc>"
             "<lastmod>2026-10-01</lastmod></sitemap></sitemapindex>")
    news = ("<urlset xmlns:news='http://www.google.com/schemas/sitemap-news/0.9'><url><loc>https://x.org/a</loc>"
            "<news:news><news:publication_date>2026-10-21T10:00:00Z</news:publication_date>"
            "<news:title>Story A &amp; B</news:title></news:news></url><url><loc>https://x.org/b</loc>"
            "<lastmod>2026-10-20</lastmod></url></urlset>")
    assert [c.url for c in parse_sitemap(index).children] == ["https://x.org/s1.xml"]
    sm = parse_sitemap(news)
    assert sm.urls[0].title == "Story A & B" and sm.urls[0].published == "2026-10-21T10:00:00Z"
    assert sm.urls[1].lastmod == "2026-10-20"
    assert robots_sitemaps("User-agent: *\nSitemap: https://x.org/sitemap.xml\nsitemap:https://x.org/news.xml") == [
        "https://x.org/sitemap.xml", "https://x.org/news.xml"]


def test_feed_links_and_wordpress_guess():
    html = ("<link rel='alternate' type='application/rss+xml' href='/feed/'>"
            "<link rel='alternate' type='application/rss+xml' title='Comments Feed' href='/comments/feed/'>")
    assert [f["url"] for f in feed_links(html, "https://b.org/x")] == ["https://b.org/feed/"]
    assert wordpress_feed_guess("<link href='/wp-content/x.css'>", "https://b.org/category/deals") == \
        "https://b.org/category/deals/feed/"


def test_listing_items_skip_chrome_and_clean_titles():
    links = html_links(listing(), "https://dist.example.org/news")
    groups = item_groups(links, "https://dist.example.org/news")
    chosen, verdict = select_items(groups)
    urls = {lk.url for g in chosen for lk in g.links}
    assert verdict == "clear" and urls == {f"https://dist.example.org/news/{s}" for s in (
        "board-approves-standing-desks", "bond-election-results", "new-superintendent-named", "winter-break-schedule")}
    assert all(not lk.title.startswith("Read More") for g in chosen for lk in g.links)
    assert url_signature("https://x.org/news/2026/10/board-approves-bond") == "/news/{n}/{n}/{slug}"


# ------------------------------------------------------------------ /v2/discover

def _discover(env, **body):
    r = env["client"].post("/v2/discover", headers=H, json=body)
    return r.status_code, r.json()


def test_discover_merges_feed_and_page_items(env):
    env["fetcher"].pages["https://dist.example.org/news"] = (200, listing())
    env["fetcher"].pages["https://dist.example.org/news/feed.xml"] = (200, RSS, {"content-type": "application/rss+xml"})
    status, body = _discover(env, url="https://dist.example.org/news")
    assert status == 200, body
    by_url = {it["url"]: it for it in body["items"]}
    item = by_url["https://dist.example.org/news/board-approves-standing-desks"]
    assert item["source"] == "feed" and item["published_at"] == "2026-10-21T14:00:00Z" and item["summary"]
    assert by_url["https://dist.example.org/news/new-superintendent-named"]["source"] == "page"
    assert by_url["https://dist.example.org/news/new-superintendent-named"]["published_at"].startswith("2026-10-18")
    assert body["items"][0]["url"].endswith("board-approves-standing-desks")  # newest first
    assert body["sources"]["page"]["verdict"] == "clear" and "discover_items" not in env["llm"].calls


def test_site_wide_feed_is_cut_to_the_section(env):
    site_wide = RSS.replace("/news/bond-election-results", "/sports/game-night")
    env["fetcher"].pages["https://dist.example.org/news"] = (200, listing())
    env["fetcher"].pages["https://dist.example.org/news/feed.xml"] = (200, site_wide)
    _, body = _discover(env, url="https://dist.example.org/news")
    urls = {it["url"] for it in body["items"]}
    assert not any("/sports/" in u for u in urls) and "site_wide_feed_filtered_to_section" in body["warnings"]
    assert body["sources"]["feed"]["feeds"][0]["site_wide"] is True


def test_discover_stream_marks_new_and_seen(env):
    env["fetcher"].pages["https://dist.example.org/news"] = (200, listing(feed=False))
    _, first = _discover(env, url="https://dist.example.org/news", stream="dist-news")
    assert first["stream"]["new"] == 4 and all(it["new"] for it in first["items"])
    more = listing(feed=False, items=[("budget-hearing", "Budget hearing set for next Tuesday evening", "2026-10-23"),
                                      ("bond-election-results", "Bond election results are in for the district", "2026-10-20"),
                                      ("board-approves-standing-desks", "Board approves standing desks for all schools", "2026-10-21")])
    env["fetcher"].pages["https://dist.example.org/news"] = (200, more)
    _, second = _discover(env, url="https://dist.example.org/news", stream="dist-news", max_age_s=0,
                          since=first["stream"]["cursor"], only_new=True)
    assert [it["url"] for it in second["items"]] == ["https://dist.example.org/news/budget-hearing"]
    # A caller that crashed before processing asks again with its old cursor and still gets the item as new.
    _, again = _discover(env, url="https://dist.example.org/news", stream="dist-news",
                         since=first["stream"]["cursor"], only_new=True)
    assert [it["url"] for it in again["items"]] == ["https://dist.example.org/news/budget-hearing"]
    listed = env["client"].get("/v2/streams", headers=H).json()["streams"]
    assert listed[0]["name"] == "dist-news" and listed[0]["tracked"] == 5
    assert env["client"].delete("/v2/streams/dist-news", headers=H).json()["items"] == 5
    assert env["client"].delete("/v2/streams/dist-news", headers=H).status_code == 404


def test_discover_asks_the_model_when_groups_compete(env):
    promos = "".join(f"<div class='promo'><h4><a href='/events/{i}-summit-on-learning'>Regional summit on learning "
                     f"number {i} this fall</a></h4></div>" for i in range(6))
    html = listing(feed=False).replace("</main>", promos + "</main>")
    env["fetcher"].pages["https://dist.example.org/news"] = (200, html)
    env["llm"].items_choice = "group2"
    status, body = _discover(env, url="https://dist.example.org/news", model="auto")
    assert body["sources"]["page"]["verdict"] == "ambiguous" and body["sources"]["page"]["method"] == "model"
    assert "discover_items" in env["llm"].calls


def test_discover_sitemap_index_and_map_crawl(env):
    v2_discover._ROBOTS.clear()
    env["fetcher"].pages.update({
        "https://site.example.com/robots.txt": (200, "Sitemap: https://site.example.com/idx.xml"),
        "https://site.example.com/": (200, "<html><body><a href='/about-our-schools'>About our schools</a></body></html>"),
        "https://site.example.com/idx.xml": (200, "<sitemapindex><sitemap><loc>https://site.example.com/news.xml.gz</loc>"
                                                  "</sitemap></sitemapindex>"),
        "https://site.example.com/news.xml.gz": (200, gzip.compress(
            b"<urlset><url><loc>https://site.example.com/news/a</loc><lastmod>2026-10-20</lastmod></url>"
            b"<url><loc>https://site.example.com/news/b</loc><lastmod>2026-10-22</lastmod></url></urlset>"),
            {"content-type": "application/x-gzip"}),
    })
    status, body = _discover(env, url="https://site.example.com/", sources=["sitemap"])
    assert status == 200 and [it["url"] for it in body["items"]] == ["https://site.example.com/news/b",
                                                                      "https://site.example.com/news/a"]
    status, mapped = _discover(env, url="https://site.example.com/", mode="map", max_items=10)
    urls = {it["url"] for it in mapped["items"]}
    assert {"https://site.example.com/news/a", "https://site.example.com/about-our-schools"} <= urls


def test_discover_rejects_documents_and_reports_errors(env):
    env["fetcher"].pages["https://dist.example.org/gone"] = (404, "<html><title>Not found</title></html>")
    status, body = _discover(env, url="https://dist.example.org/gone")
    assert status == 502 and body["error"]["code"] == "not_found"
    assert env["client"].post("/v2/discover", headers=H, json={"url": "https://x.org", "match": "(("}).status_code == 422


# ------------------------------------------------------------------ search streams

def test_search_stream_cursor(env):
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A", "s"), ("https://www.a.org/2/", "B", "s")])
    first = env["client"].post("/v2/search", headers=H, json={"query": "bond", "kind": "web", "stream": "q1"}).json()
    assert first["stream"]["new"] == 2 and all(r["new"] for r in first["results"])
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/2", "B", "s"), ("https://a.org/3", "C", "s")])
    second = env["client"].post("/v2/search", headers=H, json={
        "query": "bond", "kind": "web", "stream": "q1", "since": first["stream"]["cursor"]}).json()
    assert [(r["url"], r["new"]) for r in second["results"]] == [("https://a.org/2", False), ("https://a.org/3", True)]
    assert second["results"][0]["first_seen_at"] < second["results"][1]["first_seen_at"]
    assert env["client"].post("/v2/search", headers=H, json={"query": "x", "stream": "bad name!"}).status_code == 422


def test_stream_retention_prunes(env, monkeypatch):
    streams.observe("c1", "old", ["https://a.org/x"], now_ms=1000)
    streams.observe("c1", "live", ["https://a.org/y"])
    out = streams._maintain(force=True)
    assert out["streams_expired"] == 1 and [s["name"] for s in streams.list_streams("c1")] == ["live"]


# ------------------------------------------------------------------ Google News

class FakeGoogle:
    """Signature pages and the batchexecute answer."""

    def __init__(self, refuse=False):
        self.refuse, self.gets, self.posts = refuse, [], 0

    async def get(self, url, **kw):
        self.gets.append(url)
        aid = url.split("/articles/")[1].split("?")[0]
        if self.refuse:
            return type("R", (), {"status_code": 429, "url": url, "text": ""})()
        return type("R", (), {"status_code": 200, "url": url,
                              "text": f'<c-wiz><div jscontroller="x" data-n-a-sg="sig{aid}" data-n-a-ts="17"></div></c-wiz>'})()

    async def post(self, url, data=None, **kw):
        self.posts += 1
        rows = [["wrb.fr", "Fbv4je", json.dumps(["garturlres", f"https://publisher.example/{i}"]), None, None, None, str(i)]
                for i in range(1, 4)]
        return type("R", (), {"status_code": 200, "url": url, "text": ")]}'\n\n" + json.dumps(rows)})()


def test_google_news_decode_budget_cache_and_refusal(env, monkeypatch):
    monkeypatch.setenv("V2_GNEWS_INTERVAL_S", "0")
    monkeypatch.setenv("V2_GNEWS_DAILY_DECODES", "2")
    from gateway.v2.settings import reset_settings
    reset_settings()
    urls = [f"https://news.google.com/rss/articles/ID{i}?oc=5" for i in (1, 2, 3)]
    g = FakeGoogle()
    out = asyncio.run(gnews.decode(urls, session=g))
    assert out.decoded == 2 and out.skipped == 1 and len(g.gets) == 2 and g.posts == 1
    assert out.urls[urls[0]] == "https://publisher.example/1" and out.budget["remaining"] == 0
    again = asyncio.run(gnews.decode(urls[:2], session=FakeGoogle()))
    assert again.from_cache == 2 and again.decoded == 0
    monkeypatch.setenv("V2_GNEWS_DAILY_DECODES", "10")
    reset_settings()
    refused = asyncio.run(gnews.decode([urls[2]], session=FakeGoogle(refuse=True)))
    assert refused.decoded == 0 and refused.budget["open"] and refused.errors == {urls[2]: "refused"}
    closed = asyncio.run(gnews.decode(["https://news.google.com/rss/articles/ID9"], session=FakeGoogle()))
    assert closed.skipped == 1 and closed.errors == {"https://news.google.com/rss/articles/ID9": "refused"}


def test_google_news_says_why_a_link_was_not_decoded(env, monkeypatch):
    # Only a link's own failure says anything about it; a client counts those as attempts and nothing else.
    monkeypatch.setenv("V2_GNEWS_INTERVAL_S", "0")
    monkeypatch.setenv("V2_GNEWS_DAILY_DECODES", "3")
    from gateway.v2.settings import reset_settings
    reset_settings()

    class Unsigned(FakeGoogle):
        async def get(self, url, **kw):
            r = await super().get(url, **kw)
            if "NOSIG" in url:
                r.text = "<html>no signature here</html>"
            return r

    urls = [f"https://news.google.com/rss/articles/{x}" for x in ("OK1", "NOSIG", "OK2", "OK3", "OK4")]
    out = asyncio.run(gnews.decode(urls, max_new=2, session=Unsigned()))
    assert out.errors == {urls[1]: "decode_failed", urls[2]: "deferred", urls[3]: "budget_spent",
                          urls[4]: "budget_spent"}
    assert out.failure[urls[1]] == "no decode signature on the article page"
    again = asyncio.run(gnews.decode(urls[:2], session=Unsigned()))
    assert again.errors == {urls[1]: "decode_failed"} and "retried a week after" in again.failure[urls[1]]
    bare = asyncio.run(gnews.decode(["https://news.google.com/rss/articles/"], session=Unsigned()))
    assert bare.errors == {"https://news.google.com/rss/articles/": "not_an_article"}


class BatchGoogle(FakeGoogle):
    """Answers each decode call for the envelopes it carries, and records how many each carried."""

    def __init__(self):
        super().__init__()
        self.batches = []

    async def post(self, url, data=None, **kw):
        from urllib.parse import unquote
        envelopes = json.loads(unquote(data[len("f.req="):]))[0]
        self.batches.append(len(envelopes))
        rows = [["wrb.fr", "Fbv4je", json.dumps(["garturlres", f"https://publisher.example/b{len(self.batches)}-{e[3]}"]),
                 None, None, None, e[3]] for e in envelopes]
        return type("R", (), {"status_code": 200, "url": url, "text": ")]}'\n\n" + json.dumps(rows)})()


def test_google_news_decodes_ten_to_a_call(env, monkeypatch):
    # Ten to a call has worked every day since 2026-10-10; more in one call was never tried.
    monkeypatch.setenv("V2_GNEWS_INTERVAL_S", "0")
    from gateway.v2.settings import reset_settings
    reset_settings()
    urls = [f"https://news.google.com/rss/articles/BATCH{i}" for i in range(23)]
    g = BatchGoogle()
    out = asyncio.run(gnews.decode(urls, max_new=50, session=g))
    assert g.batches == [10, 10, 3] and out.decoded == 23 and len(g.gets) == 23
    assert out.urls[urls[12]] == "https://publisher.example/b2-3"
    assert gnews.budget_state()["limit"] == 600 and gnews.budget_state()["used"] == 23


def test_google_news_feed_titles_and_resolve(env, monkeypatch):
    env["fetcher"].pages["https://news.google.com/rss/search?q=carts"] = (200, GN_RSS, {"content-type": "application/rss+xml"})
    status, body = _discover(env, url="https://news.google.com/rss/search?q=carts")
    assert status == 200 and body["items"][0]["title"] == "District buys carts" and body["items"][0]["publisher"] == "Local Paper"

    async def fake_decode(urls, *, max_new=25, session=None):
        return gnews.DecodeOutcome(urls={u: "https://localpaper.example/carts" for u in urls}, decoded=len(urls),
                                   budget={"remaining": 299})

    monkeypatch.setattr(gnews, "decode", fake_decode)
    env["fetcher"].pages["https://bit.example/x"] = (200, "<html><body>landed</body></html>")
    r = env["client"].post("/v2/resolve", headers=H, json={"urls": ["https://news.google.com/rss/articles/CBMiAbc",
                                                                    "https://bit.example/x"]}).json()
    assert [(i["method"], i["resolved_url"]) for i in r["items"]] == [
        ("google_news", "https://localpaper.example/carts"), ("redirect", "https://bit.example/x")]


@pytest.mark.parametrize("url,expected", [("https://news.google.com/rss/articles/CBMiAbc?oc=5", "CBMiAbc"),
                                          ("https://news.google.com/articles/XYZ", "XYZ"),
                                          ("https://example.com/articles/XYZ", None)])
def test_google_news_ids(url, expected):
    assert gnews.article_id(url) == expected
