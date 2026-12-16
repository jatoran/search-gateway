"""Malformed URLs from pages, feeds, sitemaps, redirects, engines, answers and requests never fail a request.

Nexstar's TV station pages (kark.com, fox16.com) link "https://[ccpa-preferences]/", which urllib rejects with
ValueError; it failed each of those pages as internal_error in one scan (2026-10-26).
"""
import asyncio
import json
import logging
import sys

import pytest

from gateway.util.common import JsonFormatter
from gateway.v2 import fetcher as v2_fetcher
from gateway.v2 import fields, store, urls
from gateway.v2.feeds import feed_links, parse_feed, parse_sitemap, robots_sitemaps
from gateway.v2.fetcher import FetchResult
from gateway.v2.links import attachments, html_links, markdown_links
from gateway.v2.search import normalize
from v2_support import ARTICLE, H, env  # noqa: F401

BAD_HOST = "https://[ccpa-preferences]/"


@pytest.mark.parametrize("bad", [BAD_HOST, "https://[::1/x", "https://example.com:port/", "https://example.com:99999/"])
def test_unparseable_urls_are_none(bad):
    assert urls.split(bad) is None
    assert urls.join("https://site.example/a/", bad) is None
    assert urls.host(bad) == ""


def test_parseable_urls_join_and_split():
    assert urls.join("https://site.example/news/", "../docs/a.pdf#page=2") == "https://site.example/docs/a.pdf"
    assert urls.join("https://site.example/", "/a#b", keep_fragment=True) == "https://site.example/a#b"
    assert urls.host("https://WWW.Site.Example:8443/x") == "www.site.example"
    assert urls.split("https://[2001:db8::1]/x").hostname == "2001:db8::1"


PAGE = ("<html><body><nav><a href='/privacy'>Privacy</a></nav><main>"
        f"<a href='{BAD_HOST}'>Do not sell my information</a>"
        "<p>The board placed a $40 million bond on the November ballot.</p>"
        "<a href='/files/bond-resolution.pdf'>Bond resolution (PDF)</a>"
        "<a href='https://site.example/news/board-places-bond-on-ballot'>Board places bond on ballot</a>"
        "</main></body></html>")


def test_page_links_skip_a_malformed_href_and_keep_the_rest():
    found = [lk.url for lk in html_links(PAGE, "https://site.example/news/")]
    assert found == ["https://site.example/privacy", "https://site.example/files/bond-resolution.pdf",
                     "https://site.example/news/board-places-bond-on-ballot"]
    assert [a["url"] for a in attachments(PAGE, "https://site.example/news/")] == [
        "https://site.example/files/bond-resolution.pdf"]
    md = f"[Do not sell]({BAD_HOST}) and [Board places bond](https://site.example/news/bond)"
    assert [lk.url for lk in markdown_links(md, "https://site.example/")] == ["https://site.example/news/bond"]


def test_extract_reads_a_page_that_links_a_malformed_url(env):
    html = ARTICLE.replace("<footer>", f"<footer><a href='{BAD_HOST}'>Do not sell my information</a>")
    env["fetcher"].pages["https://news.example/bond"] = (200, html)
    r = env["client"].post("/v2/extract", headers=H, json={"urls": ["https://news.example/bond"], "mode": "full"})
    item = r.json()["items"][0]
    assert item["status"] == "ok", item
    assert "$40 million technology bond" in item["content"]


def test_feeds_and_sitemaps_drop_malformed_urls():
    page = ('<link rel="alternate" type="application/rss+xml" href="https://[feeds]/rss">'
            '<link rel="alternate" type="application/rss+xml" href="/feed/">')
    assert [f["url"] for f in feed_links(page, "https://site.example/news/")] == ["https://site.example/feed/"]
    rss = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
           b'<item><title>Bad</title><link>https://[x]/a</link></item>'
           b'<item><title>Good</title><link>https://site.example/a</link></item></channel></rss>')
    assert [i.url for i in parse_feed(rss, "https://site.example/").items] == ["https://site.example/a"]
    sm = ("<urlset><url><loc>https://[x]/a</loc></url><url><loc>https://site.example/b</loc></url></urlset>")
    assert [e.url for e in parse_sitemap(sm).urls] == ["https://site.example/b"]
    assert robots_sitemaps("Sitemap: https://[x]/s.xml\nSitemap: https://site.example/s.xml") == [
        "https://site.example/s.xml"]


def test_an_engines_malformed_url_is_no_result():
    rows = normalize([{"url": BAD_HOST, "title": "Bad"}, {"url": "https://site.example/a", "title": "Good"}], "ddg")
    assert [(r["url"], r["site"]) for r in rows] == [("https://site.example/a", "site.example")]


def test_cache_key_and_answer_keys_of_a_malformed_url():
    assert store.url_key(BAD_HOST) == BAD_HOST
    assert store.url_key("HTTPS://Site.Example:443/a?utm_source=x#f") == "https://site.example/a"
    assert fields.url_keys(BAD_HOST) == ()


def test_a_request_url_that_does_not_parse_is_a_422(env):
    r = env["client"].post("/v2/extract", headers=H, json={"urls": [BAD_HOST]})
    assert r.status_code == 422
    assert "not a valid URL" in r.text
    r = env["client"].post("/v2/discover", headers=H, json={"url": "https://site.example:port/news", "mode": "map"})
    assert r.status_code == 422


def test_a_redirect_to_a_malformed_location_ends_the_fetch(monkeypatch):
    monkeypatch.setattr(v2_fetcher, "CURL_AVAILABLE", True)
    monkeypatch.setattr(v2_fetcher, "validate_url", lambda u: type("V", (), {"valid": True, "reason": None})())
    f = v2_fetcher.Fetcher()

    async def one(url, proxy, timeout, headers=None):
        return FetchResult(url, url, 302, headers={"location": BAD_HOST})

    monkeypatch.setattr(f, "_one", one)
    monkeypatch.setattr(f, "_bind_loop", lambda: None)
    r = asyncio.run(f.fetch("https://site.example/a"))
    assert (r.status, r.error, r.redirects) == (302, "bad_redirect", 0)


def test_json_log_lines_keep_a_logged_exceptions_traceback():
    try:
        raise ValueError("'ccpa-preferences' does not appear to be an IPv4 or IPv6 address")
    except ValueError:
        record = logging.LogRecord("gateway.v2.extract", logging.ERROR, __file__, 1, "v2 extract item failed", None,
                                   sys.exc_info())
    record.extra_fields = {"component": "v2_extract", "url": "https://kark.com/video/x"}
    line = json.loads(JsonFormatter().format(record))
    assert line["msg"] == "v2 extract item failed" and line["url"] == "https://kark.com/video/x"
    assert line["exc_type"] == "ValueError"
    assert line["exc"].startswith("Traceback") and "ccpa-preferences" in line["exc"]
