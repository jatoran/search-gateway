"""v2 dates: sources, confidence, consistency rules, and their use in extract items and search results."""
from datetime import datetime, timedelta, timezone

from gateway.v2.dates import document_dates, html_dates, pdf_date, text_date, url_date
from v2_support import ARTICLE, FakeKeenable, H, _extract, env  # noqa: F401

FETCHED = int(datetime(2026, 10, 24, 16, 0, tzinfo=timezone.utc).timestamp())


def _page(head: str = "", body: str = "") -> str:
    return f"<html><head><title>T</title>{head}</head><body><h1>Headline</h1>{body}<p>Text.</p></body></html>"


def test_json_ld_wins_and_meta_modified_is_kept():
    html = _page('<meta property="article:published_time" content="2026-10-23T22:27:45+00:00">'
                 '<meta property="article:modified_time" content="2026-10-23T22:27:50+00:00">')
    d = html_dates(html, "https://x.org/a", fetched_at=FETCHED,
                   structured={"_dates": {"published": "2026-10-23T22:27:45Z"}}, htmldate="2026-10-23")
    assert d["published"] == {"value": "2026-10-23T22:27:45Z", "source": "json_ld", "confidence": "high",
                              "precision": "datetime"}
    assert d["modified"]["source"] == "meta" and d["modified"]["confidence"] == "high"


def test_offsets_without_colon_and_naive_times_parse():
    html = _page('<meta itemprop="datePublished" content="2026-08-28T09:48:02-0500">')
    d = html_dates(html, "https://x.org/a", fetched_at=FETCHED)
    assert d["published"]["value"] == "2026-08-28T09:48:02-05:00" and d["published"]["source"] == "microdata"


def test_updated_only_page_falls_back_to_htmldate_for_published():
    html = _page('<meta property="og:updated_time" content="2026-09-17T10:41:34-05:00">')
    d = html_dates(html, "https://nisd.net/news/bond", fetched_at=FETCHED, htmldate="2026-09-17")
    assert d["published"] == {"value": "2026-09-17", "source": "htmldate", "confidence": "low", "precision": "day"}
    assert d["modified"]["source"] == "meta" and d["modified"]["confidence"] == "medium"


def test_url_date_corroborated_by_time_element_is_high():
    html = _page(body='<time class="entry-date published" datetime="2026-10-20">Oct 20</time>')
    d = html_dates(html, "https://tcpalm.com/story/news/2026/10/20/nch-launches/9234", fetched_at=FETCHED)
    assert d["published"]["confidence"] == "high"
    assert url_date("https://x.org/new-blog-1/2026/8/28/slug").when.date().isoformat() == "2026-08-28"
    assert url_date("https://x.org/2026/10/slug").precision == "month"
    assert url_date("https://x.org/products/12345678") is None


def test_htmldate_never_corroborates():
    d = html_dates(_page(), "https://x.org/2026/10/20/a", fetched_at=FETCHED, htmldate="2026-10-20")
    assert d["published"]["source"] == "url" and d["published"]["confidence"] == "medium"


def test_text_dates_are_anchored_to_the_fetch():
    anchor = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    rel = text_date("By Jane Doe. Updated 3 hours ago. The board met...", anchor)
    assert rel.when.replace(tzinfo=None) == datetime(2026, 1, 10, 9, 0) and rel.anchored and rel.confidence == "low"
    yearless = text_date("Published March 5 - The district said", anchor)
    assert yearless.when.date().isoformat() == "2025-03-05" and yearless.anchored
    explicit = text_date("Posted on Oct 12, 2025 by staff", anchor)
    assert explicit.when.date().isoformat() == "2025-10-12" and not explicit.anchored


def test_text_date_used_only_when_nothing_else():
    d = html_dates(_page(), "https://x.org/a", fetched_at=FETCHED, main_text="Published October 2 by the district.")
    assert d["published"]["source"] == "text" and d["published"]["value"] == "2026-10-02"


def test_implausible_and_inconsistent_dates_are_dropped():
    html = _page('<meta property="article:published_time" content="2031-01-01T00:00:00Z">'
                 '<meta name="dc.date" content="1980-05-01">')
    assert html_dates(html, "https://x.org/a", fetched_at=FETCHED) == {}
    html = _page('<meta property="article:published_time" content="2026-10-20T00:00:00Z">'
                 '<meta property="article:modified_time" content="2026-10-01T00:00:00Z">')
    assert "modified" not in html_dates(html, "https://x.org/a", fetched_at=FETCHED)


def test_generation_timestamp_modified_is_low():
    stamp = datetime.fromtimestamp(FETCHED - 60, tz=timezone.utc).isoformat()
    html = _page('<meta property="article:published_time" content="2026-10-21T15:32:30Z">'
                 f'<meta property="article:modified_time" content="{stamp}">')
    assert html_dates(html, "https://x.org/a", fetched_at=FETCHED)["modified"]["confidence"] == "low"


def test_pdf_and_document_dates():
    when, precision = pdf_date("D:20240115103000-05'00'")
    assert when.isoformat() == "2024-01-15T10:30:00-05:00" and precision == "datetime"
    d = document_dates(fetched_at=FETCHED, created="D:20240115103000-05'00'",
                       last_modified="Thu, 01 Jan 1970 00:00:00 GMT")
    assert d["published"]["source"] == "pdf_metadata" and "modified" not in d


def test_extract_item_carries_dates(env):
    html = ARTICLE.replace("</head>", '<meta property="article:published_time" content="2026-10-20T08:00:00Z"></head>')
    env["fetcher"].pages["https://news.example.com/2026/10/20/bond"] = (200, html)
    item = _extract(env, ["https://news.example.com/2026/10/20/bond"])["items"][0]
    assert item["published_at"] == "2026-10-20T08:00:00Z"
    assert item["dates"]["published"]["confidence"] == "high"  # meta plus the URL
    assert "Published: 2026-10-20T08:00:00Z" in item["content"]
    assert "_dates" not in item.get("structured", {})


def test_search_page_dates_fill_and_filter(env):
    # Relative to today: freshness_days filters against the real clock, so a fixed date ages out.
    published = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT08:00:00Z")
    fresh = ARTICLE.replace("</head>", f'<meta property="article:published_time" content="{published}"></head>')
    stale = ARTICLE.replace("</head>", '<meta property="article:published_time" content="2019-01-01T08:00:00Z"></head>')
    env["fetcher"].pages.update({"https://a.org/fresh": (200, fresh), "https://a.org/stale": (200, stale)})
    kee = FakeKeenable([("https://a.org/fresh", "F", "s"), ("https://a.org/stale", "S", "s"),
                        ("https://a.org/unknown", "U", "s")])
    env["fakes"]["keenable"] = kee
    r = env["client"].post("/v2/search", headers=H, json={"query": "bond", "kind": "web", "page_dates": True,
                                                           "freshness_days": 30})
    body = r.json()
    assert [x["url"] for x in body["results"]] == ["https://a.org/fresh", "https://a.org/unknown"]
    assert body["results"][0]["date_source"] == "page" and body["results"][0]["published_at"] == published
    assert "page_dates_dropped_stale:1" in body["warnings"] and "page_dates_unknown:1" in body["warnings"]
    assert kee.fetches == []  # dating never spends Keenable credits
