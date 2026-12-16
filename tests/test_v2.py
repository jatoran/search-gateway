"""v2 API: search routing and chains, the extraction tiers, the page cache, monitoring, and the Keenable adapter.

Fakes and the ``env`` fixture live in ``v2_support``. v1 endpoints run in the same app, so these tests also show v2
leaves them reachable.
"""
import asyncio
import json
import time

import httpx
import respx

from gateway.adapters.keenable import KeenableAdapter, translate_query
from gateway.adapters.tavily import TavilyAdapter
from gateway.models.models import ExtractOptions, ExtractRequestModel, SearchResult
from gateway.v2 import extract as v2_extract
from gateway.v2 import content, fields, store
from gateway.v2.content import analyze_html, article_output, parse_ranges, visible_labels
from gateway.v2.detect import encoded_paragraphs, looks_js_only, structural_block
from gateway.v2.monitor import fingerprint
from gateway.v2.search import post_filter, rare_terms, scoped_domains
from gateway.v2.models import V2SearchRequest
from v2_support import (ARTICLE, CHALLENGE, LONG_MD, NOT_FOUND, PRODUCT, SPA, STREAMED_TABLE, H, FakeBrowser,  # noqa: F401
                        FakeKeenable, FakeSearch, FakeTavily, ProviderErr, _extract, env)


# ------------------------------------------------------------------ units

def test_translate_query_lifts_single_site_and_maps_freshness():
    fields, rules = translate_query('site:example.org "standing desk" OR locker', freshness_days=30)
    assert fields == {"site": "example.org", "published_after": "30d", "query": '"standing desk" OR locker'}
    assert "site_param" in rules
    fields, rules = translate_query("site:example.org/news bond")
    assert "site" not in fields and "path_site_inline" in rules


def test_several_domains_are_searched_one_site_at_a_time():
    fields, rules = translate_query('"CHIPS Act" fab', include_domains=["commerce.gov", "SemiEngineering.com"])
    assert fields == {"sites": ["commerce.gov", "semiengineering.com"], "query": '"CHIPS Act" fab'}
    assert "include_domains_fanout" in rules
    fields, rules = translate_query("(site:sam.gov OR site:grants.gov) fab")
    assert fields == {"sites": ["sam.gov", "grants.gov"], "query": "fab"} and "multi_site_fanout" in rules
    fields, rules = translate_query("x", include_domains=[f"d{i}.gov" for i in range(12)])
    assert len(fields["sites"]) == 8 and "fanout_capped_at_8" in rules
    adp = KeenableAdapter(api_key="k")
    calls = []

    async def raw_search(query, *, site=None, published_after=None, max_results=10, mode=None):
        calls.append(site)
        if site == "broken.gov":
            raise RuntimeError("boom")
        return [{"url": f"https://{site}/{n}", "title": f"{site} {n}"} for n in range(3)]
    adp.raw_search = raw_search
    from gateway.models.models import SearchFilters, SearchOptions, SearchRequestModel
    req = SearchRequestModel(provider="keenable", query="fab", operation="search:news",
                             filters=SearchFilters(include_domains=["a.gov", "b.gov", "broken.gov"]),
                             options=SearchOptions(max_results=4))
    got = asyncio.run(adp.search(req))
    assert sorted(calls) == ["a.gov", "b.gov", "broken.gov"]
    # Interleaved by rank, so no site crowds the others out; the failed site is skipped and reported.
    assert [r.url for r in got] == ["https://a.gov/0", "https://b.gov/0", "https://a.gov/1", "https://b.gov/1"]
    assert "fanout_sites_failed:1" in got[0].provider_meta["translation"]


def test_structural_block_needs_a_short_page():
    assert "cloudflare_challenge_page" in structural_block(403, {}, CHALLENGE)
    long_article = ARTICLE.replace("</article>", "<p>Access denied to the archive was reported.</p>" * 40 + "</article>")
    assert structural_block(200, {}, long_article) == []


def test_js_only_detection():
    assert looks_js_only(SPA, 0)
    assert not looks_js_only(ARTICLE, 120)


def test_analyze_article_and_product():
    a = analyze_html(ARTICLE, "https://news.example.com/bond")
    assert a.title.startswith("District approves")
    assert a.kept_ratio >= 0.2
    out = article_output(a, "markdown")
    assert "technology bond" in out and "Sports" not in out
    p = analyze_html(PRODUCT % "1299.00", "https://shop.example.com/cart")
    assert p.structured["product"]["price"] == "1299.00"
    assert p.structured["product"]["availability"] == "InStock"
    assert p.structured["labels"] == {"h1": "30 Inch Standing Desk", "sku": "NWD30", "stock": "in stock"}


def test_visible_labels_decode_entities():
    labels = visible_labels("<h1>Desks &amp; Storage</h1><p>SKU: AB-12</p>")
    assert labels["h1"] == "Desks & Storage" and labels["sku"] == "AB-12"


def test_parse_ranges_clamps():
    assert parse_ranges("1-3, 5,9-12", 10) == [1, 2, 3, 5, 9, 10]


def test_url_key_normalization():
    assert store.url_key("HTTPS://Example.COM:443/a?utm_source=x&b=1#frag") == "https://example.com/a?b=1"
    assert store.url_key("http://example.com") == "http://example.com/"


def test_rare_terms_and_scope():
    q = 'site:halifaxhealth.org smartphones nurses OR Vocera OR "Mobile Iron"'
    assert rare_terms(q) == ["Mobile Iron", "Vocera"]
    req = V2SearchRequest(query=q, include_domains=["www.other.org"])
    assert scoped_domains(req) == ["other.org", "halifaxhealth.org"]


def test_post_filter_domains_freshness_and_dedupe():
    req = V2SearchRequest(query="x", include_domains=["a.org"], freshness_days=7)
    old = "2001-01-01T00:00:00Z"
    rows = [{"url": "https://a.org/1", "published_at": old}, {"url": "https://www.a.org/2"},
            {"url": "https://b.org/3"}, {"url": "https://A.org/2"}]
    assert [r["url"] for r in post_filter(rows, req, "gnews", ["a.org"])] == ["https://www.a.org/2"]
    # Keenable applies freshness itself (and back-fills long windows on purpose), so it is not re-filtered.
    assert len(post_filter(rows, req, "keenable", ["a.org"])) == 2


def test_fingerprint_ignores_word_count():
    assert fingerprint("ok", {"title": "t", "words": 10}) == fingerprint("ok", {"title": "t", "words": 11})
    assert fingerprint("ok", {"price": 1.0}) != fingerprint("ok", {"price": 2.0})


def test_page_cache_ttl_and_derived(env):
    page = store.CachedPage(url="https://example.com/x", final_url=None, status=200, tier="static", kind="html",
                            content_type="text/html", body=ARTICLE, meta={"state": "ok"})
    store.page_put(page)
    got = store.page_get("https://example.com/x", 60)
    assert got is not None and got.body == ARTICLE
    store.page_set_derived("https://example.com/x", got.fetched_at, "complete_p", 0.8)
    assert store.page_get("https://example.com/x", 60).derived["complete_p"] == 0.8
    assert store.page_get("https://example.com/x", 0) is None


def test_tavily_extract_reads_results_and_failures():
    adp = TavilyAdapter(api_key="k")
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://api.tavily.com/extract").mock(return_value=httpx.Response(200, json={
            "results": [{"url": "https://a.org", "raw_content": "# Hello\n\nbody"}],
            "failed_results": [{"url": "https://b.org", "error": "timeout"}]}))
        out = asyncio.run(adp.extract(ExtractRequestModel(urls=["https://a.org", "https://b.org"],
                                                          options=ExtractOptions(format="markdown"))))
    assert out[0].content == "# Hello\n\nbody" and out[0].content_type == "text/markdown"
    assert out[1].content_type == "error" and out[1].provider_meta["error"] == "timeout"


def test_keenable_search_drops_cards_and_backfills():
    adp = KeenableAdapter(api_key="k")
    adp.MIN_INTERVAL_S = 0
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "published_after" in body:
            return httpx.Response(200, json={"results": [{"url": "https://cards.keenable.ai/x"},
                                                         {"url": "https://a.org/1", "title": "A"}]})
        return httpx.Response(200, json={"results": [{"url": "https://a.org/1"}, {"url": "https://a.org/2"}]})

    from gateway.models.models import SearchFilters, SearchRequestModel
    with respx.mock() as mock:
        mock.post("https://api.keenable.ai/v1/search").mock(side_effect=handler)
        res = asyncio.run(adp.search(SearchRequestModel(query="bond", filters=SearchFilters(freshness_days=365))))
    assert [r.url for r in res] == ["https://a.org/1", "https://a.org/2"]
    assert bodies[0]["published_after"] == "365d" and "published_after" not in bodies[1]


# ------------------------------------------------------------------ /v2/search

def test_search_uses_keenable_first(env):
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A", "s")])
    env["fakes"]["brave"] = FakeSearch("brave", [("https://b.org", "B", "s")])
    r = env["client"].post("/v2/search", headers=H, json={"query": "Springfield bond results"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "keenable" and body["results"][0]["rank"] == 1
    assert body["route"]["source"] == "model" and body["route"]["intent"] == "entity_fact"
    assert env["fakes"]["brave"].calls == []


def test_search_falls_back_and_never_uses_google_cse(env):
    env["fakes"]["keenable"] = FakeKeenable()
    env["fakes"]["keenable"].error = ProviderErr(503)
    env["fakes"]["brave"] = FakeSearch("brave", [("https://b.org", "B", "s")])
    r = env["client"].post("/v2/search", headers=H, json={"query": "x", "kind": "web"})
    body = r.json()
    assert body["provider"] == "brave" and body["fallback"] == "chain"
    assert [e["provider"] for e in body["routing"]] == ["keenable", "brave"]
    bad = env["client"].post("/v2/search", headers=H, json={"query": "x", "providers": ["google_cse"]})
    assert bad.status_code == 400


def test_search_rejects_unanswerable_unless_forced(env):
    env["llm"].intent = "unanswerable"
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A", "s")])
    r = env["client"].post("/v2/search", headers=H, json={"query": "What is the scope of the Phase 1 expansion?"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unanswerable_query"
    forced = env["client"].post("/v2/search", headers=H, json={"query": "What is the scope?", "force": True})
    assert forced.status_code == 200 and "router_judged_query_unanswerable" in forced.json()["warnings"]


def test_site_search_consults_brave_on_lexical_miss(env):
    env["fakes"]["keenable"] = FakeKeenable([("https://halifaxhealth.org/careers", "Careers", "nursing jobs")])
    env["fakes"]["brave"] = FakeSearch("brave", [("https://halifaxhealth.org/vocera", "Vocera badges", "nurses")])
    r = env["client"].post("/v2/search", headers=H,
                           json={"query": 'site:halifaxhealth.org nurses OR Vocera OR "Mobile Iron"'})
    body = r.json()
    assert body["fallback"] == "lexical_miss" and body["route"]["source"] == "site_scope"
    assert [x["url"] for x in body["results"]] == ["https://halifaxhealth.org/vocera", "https://halifaxhealth.org/careers"]
    assert [x["term_match"] for x in body["results"]] == [True, False]
    assert env["llm"].calls == []  # site-scoped queries route without the model


def test_an_unrepaired_lexical_miss_is_reported_and_duckduckgo_is_asked(env):
    # An exact solicitation-number search: Keenable returned ten neighbouring notices, Brave was out
    # of quota, and the answer looked clean.
    query = {"query": '"80ZZZ026R0001"', "kind": "web", "include_domains": ["sam.gov", "govtribe.com"]}
    env["fakes"]["keenable"] = FakeKeenable([("https://govtribe.com/opp/h9821027ss0001", "H9821027SS0001 web development", "s")])
    env["fakes"]["brave"] = FakeSearch("brave")
    env["fakes"]["brave"].error = ProviderErr(429)
    env["fakes"]["duckduckgo"] = FakeSearch("duckduckgo", [("https://govtribe.com/opp/other", "Other notice", "s")])
    body = env["client"].post("/v2/search", headers=H, json=query).json()
    assert body["provider"] == "keenable" and body["fallback"] is None
    assert "lexical_miss_unrepaired:brave_429,duckduckgo_no_match" in body["warnings"]
    assert [x["term_match"] for x in body["results"]] == [False]
    # DuckDuckGo finds the notice: it leads the answer.
    env["fakes"]["duckduckgo"] = FakeSearch("duckduckgo", [("https://sam.gov/opp/80zzz026r0001/view", "80ZZZ026R0001 Lab Services", "s")])
    body = env["client"].post("/v2/search", headers=H, json=query).json()
    assert body["fallback"] == "lexical_miss" and not body.get("warnings")
    assert [x["url"] for x in body["results"]][0] == "https://sam.gov/opp/80zzz026r0001/view"
    assert body["results"][0]["term_match"] is True


def test_merge_fuses_engines_by_rank(env):
    # Keenable and DuckDuckGo index different pages.
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A1", "s"), ("https://both.org/x", "Both", "s"),
                                             ("https://a.org/3", "A3", "s")])
    env["fakes"]["duckduckgo"] = FakeSearch("duckduckgo", [("https://www.both.org/x/", "Both", "longer snippet"),
                                                           ("https://d.org/2", "D2", "s")])
    env["fakes"]["brave"] = FakeSearch("brave", [("https://b.org", "B", "s")])
    body = env["client"].post("/v2/search", headers=H, json={"query": "Noveon Magnetics award", "kind": "news",
                                                             "merge": True}).json()
    assert body["provider"] == "merge" and body["merged"] == ["keenable", "duckduckgo"] and body["fallback"] is None
    # The page both engines return leads; then each engine's first result, Keenable's before DuckDuckGo's on a tie.
    # Keenable's record carries the address as the site writes it, from DuckDuckGo (Keenable drops "www." and "/").
    assert [x["url"] for x in body["results"]] == ["https://www.both.org/x/", "https://a.org/1", "https://d.org/2",
                                                  "https://a.org/3"]
    assert body["results"][0]["found_by"] == ["keenable", "duckduckgo"] and body["results"][0]["source"] == "keenable"
    assert body["results"][2]["found_by"] == ["duckduckgo"] and body["results"][2]["source"] == "duckduckgo"
    assert [e["tier"] for e in body["routing"]] == ["merge", "merge"] and env["fakes"]["brave"].calls == []
    # max_results applies per engine: the answer is the union of each engine's top results.
    body = env["client"].post("/v2/search", headers=H, json={"query": "Noveon", "kind": "web", "merge": True,
                                                             "max_results": 2}).json()
    assert [x["url"] for x in body["results"]] == ["https://www.both.org/x/", "https://a.org/1", "https://d.org/2"]


def test_merge_keeps_the_lexical_miss_check(env):
    # Neither merged engine names the solicitation number; Brave does, and leads a union that loses nothing.
    query = {"query": '"80ZZZ026R0001"', "kind": "web", "include_domains": ["sam.gov"], "merge": True, "max_results": 1}
    env["fakes"]["keenable"] = FakeKeenable([("https://sam.gov/opp/a", "Other notice A", "s")])
    env["fakes"]["duckduckgo"] = FakeSearch("duckduckgo", [("https://sam.gov/opp/b", "Other notice B", "s")])
    env["fakes"]["brave"] = FakeSearch("brave", [("https://sam.gov/opp/80zzz026r0001", "80ZZZ026R0001 Lab Services", "s")])
    body = env["client"].post("/v2/search", headers=H, json=query).json()
    assert body["merged"] == ["keenable", "duckduckgo"] and body["fallback"] == "lexical_miss"
    assert [x["url"] for x in body["results"]] == ["https://sam.gov/opp/80zzz026r0001", "https://sam.gov/opp/a",
                                                  "https://sam.gov/opp/b"]
    assert [x["term_match"] for x in body["results"]] == [True, False, False]


class FakeNewsSearch(FakeSearch):
    """An adapter with its own news search, like DuckDuckGo's news engines."""

    def __init__(self, name, results=None, news=None):
        super().__init__(name, results)
        self.news, self.news_calls = news or [], []

    async def search_news(self, req):
        self.news_calls.append(req)
        return [SearchResult(url=u, title=t, snippet=s, source=self.name) for u, t, s in self.news]


def test_news_without_any_provider_key_is_answered_by_duckduckgo(env):
    # A fresh install has no keys; the news chain ended at providers that all need one.
    for name in ("keenable", "gnews", "newsapi", "brave"):
        env["fakes"][name] = None
    env["fakes"]["duckduckgo"] = FakeSearch("duckduckgo", [("https://paper.example/n", "News", "s")])
    body = env["client"].post("/v2/search", headers=H, json={"query": "grid battery projects", "kind": "news"}).json()
    assert body["success"] and body["provider"] == "duckduckgo" and body["results"][0]["url"] == "https://paper.example/n"


def test_duckduckgo_answers_news_with_its_web_engines_and_gets_the_filters(env):
    # News on trade outlets. ddgs' news engines recovered fewer kept pages than
    # its web engines (27 of 65 against 35), so news goes to the web search, which now gets the domains and window.
    query = {"query": '"CHIPS Act" fab', "kind": "news", "merge": True,
             "include_domains": ["commerce.gov", "semiengineering.com"], "freshness_days": 14}
    env["fakes"]["keenable"] = FakeKeenable([("https://commerce.gov/news/1", "CHIPS Act award", "s")])
    ddg = FakeNewsSearch("duckduckgo", results=[("https://semiengineering.com/chips", "CHIPS Act fabs", "s")],
                         news=[("https://semiengineering.com/other", "Other", "s")])
    env["fakes"]["duckduckgo"] = ddg
    body = env["client"].post("/v2/search", headers=H, json=query).json()
    assert body["merged"] == ["keenable", "duckduckgo"] and ddg.news_calls == []
    sreq = ddg.calls[0][0]
    assert sreq.operation == "search:news" and sreq.filters.include_domains == ["commerce.gov", "semiengineering.com"]
    assert sreq.filters.freshness_days == 14


def test_merge_reports_a_failed_engine_and_falls_back_when_empty(env):
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A1", "s")])
    env["fakes"]["duckduckgo"] = FakeSearch("duckduckgo")
    env["fakes"]["duckduckgo"].error = ProviderErr(503)
    body = env["client"].post("/v2/search", headers=H, json={"query": "x", "kind": "web", "merge": True}).json()
    assert body["merged"] == ["keenable"] and "merge_engine_failed:duckduckgo_503" in body["warnings"]
    # Neither merge engine has results: the rest of the web chain answers.
    env["fakes"]["keenable"] = FakeKeenable()
    env["fakes"]["duckduckgo"] = FakeSearch("duckduckgo")
    env["fakes"]["brave"] = FakeSearch("brave", [("https://b.org", "B", "s")])
    body = env["client"].post("/v2/search", headers=H, json={"query": "x", "kind": "web", "merge": True}).json()
    assert body["provider"] == "brave" and body["fallback"] == "chain" and "merged" not in body
    # An explicit providers list is the merge set, with no chain behind it.
    env["fakes"]["tavily"] = FakeSearch("tavily", [("https://t.org", "T", "s")])
    body = env["client"].post("/v2/search", headers=H, json={"query": "x", "merge": True,
                                                             "providers": ["tavily", "brave"]}).json()
    assert body["merged"] == ["tavily", "brave"] and [x["url"] for x in body["results"]] == ["https://t.org", "https://b.org"]


def test_merge_waits_out_a_per_second_refusal(env, monkeypatch):
    from gateway.v2 import search as v2_search
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A1", "s")])
    env["fakes"]["duckduckgo"] = FakeSearch("duckduckgo", [("https://d.org/1", "D1", "s")])
    refusals = iter([(False, 0.4, None)])
    from gateway.rate_limit.rate_limit import RateLimiter
    orig = RateLimiter.check

    def check(self, client_id, provider):
        if provider == "duckduckgo":
            r = next(refusals, None)
            if r:
                return r
        return orig(self, client_id, provider)

    monkeypatch.setattr(RateLimiter, "check", check)
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(v2_search, "_sleep", fake_sleep)
    body = env["client"].post("/v2/search", headers=H, json={"query": "x", "kind": "web", "merge": True}).json()
    assert body["merged"] == ["keenable", "duckduckgo"] and slept == [1] and not body.get("warnings")
    assert [e["status"] for e in body["routing"] if e["provider"] == "duckduckgo"] == ["429", "200"]


def test_search_all_failed_is_502(env):
    for name in ("keenable", "brave", "tavily", "duckduckgo", "jina"):
        env["fakes"][name] = FakeKeenable() if name == "keenable" else FakeSearch(name)
        env["fakes"][name].error = ProviderErr(500)
    r = env["client"].post("/v2/search", headers=H, json={"query": "x", "kind": "web"})
    assert r.status_code == 502 and r.json()["error"]["code"] == "all_providers_failed"


# ------------------------------------------------------------------ /v2/extract



def test_extract_static_article_then_cache_hit(env):
    env["fetcher"].pages["https://news.example.com/bond"] = (200, ARTICLE)
    first = _extract(env, ["https://news.example.com/bond"])
    item = first["items"][0]
    assert item["status"] == "ok" and item["tier"] == "static" and item["http_status"] == 200
    assert item["content_mode"] == "article" and "technology bond" in item["content"]
    assert not item["cache"]["hit"]
    second = _extract(env, ["https://news.example.com/bond"])
    assert second["items"][0]["cache"]["hit"] and second["summary"]["cache_hits"] == 1
    assert env["fetcher"].calls == ["https://news.example.com/bond"]
    fresh = _extract(env, ["https://news.example.com/bond"], max_age_s=0)
    assert not fresh["items"][0]["cache"]["hit"] and len(env["fetcher"].calls) == 2


def test_extract_revalidates_with_conditional_get(env):
    url = "https://news.example.com/bond"
    state = {"n": 0}

    def origin():
        state["n"] += 1
        if state["n"] == 1:
            return (200, ARTICLE, {"etag": '"v1"', "last-modified": "Tue, 20 Oct 2026 10:00:00 GMT"})
        return (304, "", {"etag": '"v1"'})

    env["fetcher"].pages[url] = origin
    first = _extract(env, [url])["items"][0]
    assert first["status"] == "ok" and not first["cache"]["hit"]
    cached = store.page_lookup(url)
    assert cached.meta["validators"] == {"etag": '"v1"', "last_modified": "Tue, 20 Oct 2026 10:00:00 GMT"}
    store.page_set_derived(url, cached.fetched_at, "complete_p", 0.77)
    again = _extract(env, [url], max_age_s=0)
    item = again["items"][0]
    assert env["fetcher"].request_headers[-1] == {"If-None-Match": '"v1"', "If-Modified-Since": "Tue, 20 Oct 2026 10:00:00 GMT"}
    assert item["status"] == "ok" and item["cache"]["hit"] and item["cache"]["revalidated"]
    assert "technology bond" in item["content"] and item["attempts"][0]["outcome"] == "not_modified"
    assert again["summary"]["revalidated"] == 1
    assert store.page_lookup(url).derived["complete_p"] == 0.77  # model results survive a 304


def test_refetch_with_unchanged_text_keeps_model_results(env):
    url = "https://news.example.com/bond"
    page = {"html": ARTICLE.replace("</body>", "<script>var nonce='a1';</script></body>")}
    env["fetcher"].pages[url] = lambda: (200, page["html"])
    _extract(env, [url])
    first = store.page_lookup(url)
    store.page_set_derived(url, first.fetched_at, "complete_p", 0.66)
    page["html"] = ARTICLE.replace("</body>", "<script>var nonce='b2';</script></body>")  # markup churn only
    item = _extract(env, [url], max_age_s=0)["items"][0]
    row = store.page_lookup(url)
    assert not item["cache"]["hit"] and row.derived["complete_p"] == 0.66
    assert row.content_since == first.content_since
    page["html"] = ARTICLE.replace("twelve schools", "fourteen schools")  # a real change
    _extract(env, [url], max_age_s=0)
    assert "complete_p" not in store.page_lookup(url).derived


def test_extract_404_is_not_found_and_cached(env):
    env["fetcher"].pages["https://shop.example.com/gone"] = (404, NOT_FOUND)
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    body = _extract(env, ["https://shop.example.com/gone"])
    item = body["items"][0]
    assert item["status"] == "not_found" and item["http_status"] == 404 and "content" not in item
    assert env["fakes"]["keenable"].fetches == []


def test_redirected_home_rule():
    rh = v2_extract.redirected_home
    assert rh("https://www.citi.com/rewards/thankyou-points/transfer-partners", "https://www.citi.com/")
    assert rh("https://citi.com/rewards/partners", "https://online.citi.com/index.html")
    assert rh("https://example.com/deals/2026", "https://example.com/en-us/?error=404")
    assert not rh("https://example.com/", "https://example.com/en/")             # the home page asked for
    assert not rh("https://example.com/deals/2026", "https://example.com/deals")  # a section, not the home page
    assert not rh("https://example.com/deals/2026", "https://other.org/")          # another site
    assert not rh("https://example.com/deals/2026", None)


def test_extract_deep_link_redirected_home_is_not_found(env):
    url = "https://bank.example.com/rewards/transfer-partners"
    env["fetcher"].pages[url] = (200, ARTICLE, {"_final_url": "https://www.bank.example.com/"})
    env["fakes"]["headless_playwright"] = FakeBrowser(ARTICLE)
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    item = _extract(env, [url], mode="full")["items"][0]
    assert item["status"] == "not_found" and "content" not in item
    assert item["error"]["code"] == "redirected_to_home" and "redirected_to_home" in item["warnings"]
    assert item["attempts"][0]["outcome"] == "redirected_home"
    assert env["fakes"]["headless_playwright"].calls == 0 and env["fakes"]["keenable"].fetches == []
    again = _extract(env, [url], mode="full")["items"][0]
    assert again["cache"]["hit"] and again["status"] == "not_found" and again["error"]["code"] == "redirected_to_home"


def test_streamed_page_is_resolved_at_fetch_and_old_cached_copies_are_fetched_again(env):
    url = "https://points.example.com/transfer-partners"
    env["fetcher"].pages[url] = (200, STREAMED_TABLE, {"etag": '"v1"'})
    item = _extract(env, [url], mode="full")["items"][0]
    assert item["status"] == "ok" and item["attempts"][0]["streamed"] == {"segments": 4, "boundaries": 1, "unresolved": 0}
    assert "| Emirates Skywards | 5:4 | 1:1 |" in item["content"] and "Loading..." not in item["content"]
    row = store.page_lookup(url)
    assert "$RS(" not in row.body and row.meta["streamed"]["segments"] == 4
    assert _extract(env, [url], mode="full")["items"][0]["cache"]["hit"] and len(env["fetcher"].calls) == 1
    # A copy cached by an earlier release holds the raw stream: it is fetched again in full, not served or revalidated.
    store.page_put(store.CachedPage(url=url, final_url=url, status=200, tier="static", kind="html",
                                    content_type="text/html", body=STREAMED_TABLE, meta={"validators": {"etag": '"v1"'}},
                                    fetched_at=int(time.time())))
    again = _extract(env, [url], mode="full")["items"][0]
    assert not again["cache"]["hit"] and len(env["fetcher"].calls) == 2 and env["fetcher"].request_headers[-1] is None
    assert "| Emirates Skywards | 5:4 | 1:1 |" in again["content"]


def test_full_mode_keeps_content_a_site_puts_in_header_elements():
    body = " ".join(f"Transfer points to partner number {i} at a one to one ratio." for i in range(40))
    html = (f"<html><head><title>Partners</title></head><body><nav>Menu</nav>"
            f"<header><h1>Transfer partners</h1><p>{body}</p></header><footer>Legal</footer></body></html>")
    a = analyze_html(html, "https://bank.example.com/partners")
    assert a.full_words >= a.article_words - 10 and "partner number 39" in a.full_md


def test_extract_blocked_page_goes_to_keenable_index(env):
    env["fetcher"].pages["https://www.forbes.com/a"] = (403, CHALLENGE)
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    item = _extract(env, ["https://www.forbes.com/a"])["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index" and item["content_mode"] == "provider"
    assert [a["tier"] for a in item["attempts"]] == ["static", "keenable_index"]
    assert item["attempts"][0]["outcome"] == "blocked"
    # Keenable copies are not cached (storage terms unpublished): the next call fetches again.
    _extract(env, ["https://www.forbes.com/a"])
    assert len(env["fakes"]["keenable"].fetches) == 2


def test_extract_js_only_page_uses_browser(env):
    env["fetcher"].pages["https://app.example.com/"] = (200, SPA)
    env["fakes"]["headless_playwright"] = FakeBrowser(ARTICLE)
    item = _extract(env, ["https://app.example.com/"])["items"][0]
    assert item["status"] == "ok" and item["tier"] == "browser" and "technology bond" in item["content"]
    assert env["fakes"]["headless_playwright"].calls == 1


def test_render_always_is_not_answered_with_a_cached_static_copy(env):
    # A render "always" came back as the static copy cached minutes before.
    url = "https://news.example.com/rendered"
    env["fetcher"].pages[url] = (200, ARTICLE)
    browser = env["fakes"]["headless_playwright"] = FakeBrowser(ARTICLE)
    assert _extract(env, [url])["items"][0]["tier"] == "static"
    item = _extract(env, [url], render="always", max_age_s=3600)["items"][0]
    assert item["tier"] == "browser" and browser.calls == 1
    # The rendering is cached, and serves the next request for one.
    assert _extract(env, [url], render="always", max_age_s=3600)["items"][0]["cache"]["hit"] and browser.calls == 1


def test_browser_rendering_is_read_without_consent_dialogs(env):
    # The Orlando Business Journal's rendered article began with Fides' "Your Privacy Choices" notice.
    dialog = ('<div id="fides-overlay" class="fides-overlay"><div class="fides-modal-content"><p>Your Privacy Choices. '
              'If you are a resident of California, you have the right to opt-out of Targeted Advertising.</p></div>'
              '</div><div id="onetrust-consent-sdk"><p>We use cookies to improve your experience.</p></div>')
    page = ARTICLE.replace("<body>", "<body>" + dialog, 1)
    assert dialog in page
    env["fetcher"].pages["https://news.example.com/osceola"] = (200, SPA)
    env["fakes"]["headless_playwright"] = FakeBrowser(page)
    for mode in ("article", "full"):
        item = _extract(env, ["https://news.example.com/osceola"], mode=mode, max_age_s=0)["items"][0]
        assert item["tier"] == "browser" and "technology bond" in item["content"], item
        assert "opt-out" not in item["content"] and "cookies" not in item["content"], (mode, item["content"][:300])
    # A page without a dialog is not re-serialized; a page's own words about cookies stay.
    plain = "<html><body><div id='cookie-policy'><p>This site's cookie policy.</p></div></body></html>"
    assert content.strip_consent(plain) is plain
    assert "cookie policy" in content.strip_consent(plain.replace("<body>", '<body><div id="ccc">x</div>'))


def rot47(text):
    return "".join(chr(33 + (ord(c) - 33 + 47) % 94) if 33 <= ord(c) <= 126 else c for c in text)


def test_script_encoded_article_text_is_read_in_the_browser(env):
    # TownNews BLOX newspapers send the article's paragraphs ROT47-encoded for their own script to decode.
    body = "".join(rot47(f"<p>{p}</p>") for p in ("The Beatrice school board approved 300 Chromebooks for students.",
                                                     "Installation of the gym HVAC system begins after school ends in May.",
                                                     "The board also chose the lowest bidder for the HVAC contract."))
    page = ("<html><head><title>Beatrice school board approves Chromebook purchase</title></head><body><article>"
            "<h1>Beatrice school board approves Chromebook purchase</h1><p>The Beatrice Public Schools Board of Education "
            "recognized students and staff, as well as approved Chromebook purchases and an HVAC contract on Monday "
            f"evening.</p><div>{body}</div></article></body></html>")
    assert encoded_paragraphs(page) == 3 and encoded_paragraphs(ARTICLE) == 0
    url = "https://beatricedailysun.com/news/article_1.html"
    env["fetcher"].pages[url] = (200, page)
    env["fakes"]["headless_playwright"] = FakeBrowser(ARTICLE)
    item = _extract(env, [url])["items"][0]
    assert item["status"] == "ok" and item["tier"] == "browser" and "technology bond" in item["content"]
    assert item["attempts"][0]["outcome"] == "encoded_text" and item["attempts"][0]["encoded_paragraphs"] == 3

    # The browser still shows the encoded text (a metered paywall): the static copy is kept, flagged.
    other = "https://beatricedailysun.com/news/article_2.html"
    env["fetcher"].pages[other] = (200, page)
    env["fakes"]["headless_playwright"] = FakeBrowser(page)
    item = _extract(env, [other])["items"][0]
    assert item["status"] == "ok" and item["tier"] == "static" and "encoded_text" in item["warnings"]


def test_extract_paid_fallback_only_when_allowed(env):
    env["fetcher"].pages["https://x.example.com/"] = None
    env["fakes"]["keenable"] = FakeKeenable()
    env["fakes"]["headless_playwright"] = FakeBrowser("", status=None)
    tav = FakeTavily(LONG_MD)
    env["fakes"]["tavily"] = tav
    env["fakes"]["jina"] = FakeTavily(LONG_MD)
    blocked = _extract(env, ["https://x.example.com/"], paid_fallback=False)["items"][0]
    assert blocked["status"] == "error" and tav.calls == 0
    ok = _extract(env, ["https://x.example.com/"])["items"][0]
    assert ok["status"] == "ok" and ok["tier"] == "tavily" and tav.calls == 1


def test_extract_full_mode_when_main_content_is_thin(env):
    listing = "<html><head><title>Products</title></head><body>" + "".join(
        f"<div class='card'><a href='/p{i}'>Cart model {i}</a><span>${i}99</span></div>" for i in range(60)) + "</body></html>"
    env["fetcher"].pages["https://shop.example.com/list"] = (200, listing)
    item = _extract(env, ["https://shop.example.com/list"])["items"][0]
    assert item["status"] == "ok"
    assert item["content_mode"] in ("full", "article")
    if item["quality"]["kept_ratio"] < 0.2:
        assert item["content_mode"] == "full" and item["quality"]["mode_reason"] == "low_kept_ratio"


def test_extract_server_error_is_never_not_found(env):
    # The model reads the body as a not-found page, but a 500 may be transient: it is an error and other tiers run.
    env["llm"].state = "not_found"
    env["fetcher"].pages["https://news.example.com/x"] = (500, NOT_FOUND)
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    item = _extract(env, ["https://news.example.com/x"])["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index"
    assert item["attempts"][0]["outcome"] == "error"


def test_extract_unreachable_host_tries_only_keenable_index(env):
    env["fetcher"].pages["https://dead.example.com/"] = (
        "CertificateVerifyError: Failed to perform, curl: (60) SSL: no alternative certificate subject name matches")
    env["fakes"]["keenable"] = FakeKeenable()
    browser = FakeBrowser(ARTICLE)
    env["fakes"]["headless_playwright"] = browser
    tav = FakeTavily(LONG_MD)
    env["fakes"]["tavily"] = tav
    item = _extract(env, ["https://dead.example.com/"])["items"][0]
    assert item["status"] == "error" and item["error"]["code"] == "tls_certificate_invalid"
    assert [a["tier"] for a in item["attempts"]] == ["static", "keenable_index"]
    assert browser.calls == 0 and tav.calls == 0


def test_extract_page_with_nothing_to_read_is_empty_page(env):
    # Some product pages: HTTP 200 and an empty body to every client, its browser included (2026-10-26).
    url = "https://store.example.com/standing-desk-32"
    env["fetcher"].pages[url] = (200, "")
    env["fakes"]["headless_playwright"] = FakeBrowser("<html><head></head><body></body></html>")
    env["fakes"]["keenable"] = FakeKeenable()
    item = _extract(env, [url], paid_fallback=False)["items"][0]
    assert (item["status"], item["http_status"], item["error"]["code"]) == ("error", 200, "empty_page"), item
    assert [a["tier"] for a in item["attempts"]] == ["static", "browser", "keenable_index", "keenable_live"]
    assert store.page_lookup(url) is None           # never cached as the page
    # A shell with a title is still its static text, flagged.
    shell = "https://app.example.com/"
    env["fetcher"].pages[shell] = (200, SPA)
    item = _extract(env, [shell], paid_fallback=False)["items"][0]
    assert item["status"] == "ok" and "javascript_only_page" in item["warnings"]


def test_extract_host_taking_no_connection_is_host_unreachable(env):
    # One site answers no connection (2026-10-26); the item had come back only as deadline_exceeded.
    url = "http://newsroom.example.com/acquisition/"
    env["fetcher"].pages[url] = ("Timeout: Failed to perform, curl: (28) Connection timed out after 20001 milliseconds. "
                                 "See https://curl.se/libcurl/c/libcurl-errors.html first for more details.")
    env["fakes"]["keenable"] = FakeKeenable()
    browser = FakeBrowser(ARTICLE)
    env["fakes"]["headless_playwright"] = browser
    tav = FakeTavily(LONG_MD)
    env["fakes"]["tavily"] = tav
    item = _extract(env, [url], paid_fallback=False)["items"][0]
    assert item["status"] == "error" and item["error"]["code"] == "host_unreachable", item
    assert [a["tier"] for a in item["attempts"]] == ["static", "keenable_index", "keenable_live"]
    assert browser.calls == 0      # the browser connects from the same address
    # Readers fetching from elsewhere are tried: a paid one when allowed, and a refused connection is the same case.
    env["fetcher"].pages[url] = "ConnectionError: Failed to perform, curl: (7) Failed to connect to newsroom port 80"
    item = _extract(env, [url], paid_fallback=True)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "tavily" and browser.calls == 0
    # A transfer that timed out is not a refused connection: the browser is tried.
    slow = "https://slow.example.com/"
    env["fetcher"].pages[slow] = "Timeout: Failed to perform, curl: (28) Operation timed out after 20000 milliseconds"
    item = _extract(env, [slow], paid_fallback=False)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "browser"


def test_extract_dns_failure_is_host_unresolvable(env, monkeypatch):
    monkeypatch.setattr(v2_extract, "validate_url", lambda url: type(
        "V", (), {"valid": False, "reason": "dns_resolution_failed: [Errno 11002] getaddrinfo failed"})())
    env["fakes"]["keenable"] = FakeKeenable()
    item = _extract(env, ["https://gone.example.net/rfp.pdf"])["items"][0]
    assert item["error"]["code"] == "host_unresolvable"
    assert [a["tier"] for a in item["attempts"]] == ["static", "keenable_index"]


def test_data_uri_images_are_stripped():
    html = ("<html><body><article><p>" + "Real words about the school board meeting. " * 30 + "</p>"
            '<img alt="chart" src="data:image/png;base64,' + "iVBORw0KGgo" * 5000 + '"></article></body></html>')
    a = analyze_html(html, "https://example.com/a")
    assert "base64" not in a.full_md and a.full_words < 400


def test_extract_rejects_non_http_urls(env):
    r = env["client"].post("/v2/extract", headers=H, json={"urls": ["file:///etc/passwd"]})
    assert r.status_code == 422



# ------------------------------------------------------------------ /v2/monitor

def test_monitor_new_unchanged_changed_gone(env):
    url = "https://shop.example.com/cart"
    state = {"spec": (200, PRODUCT % "1299.00")}
    env["fetcher"].pages[url] = lambda: state["spec"]

    def mon():
        r = env["client"].post("/v2/monitor", headers=H, json={"urls": [url], "max_age_s": 0})
        assert r.status_code == 200, r.text
        return r.json()["items"][0]

    first = mon()
    assert first["change"] == "new" and first["state"] == "ok"
    assert first["fields"] == {"kind": "product", "name": "30 Inch Standing Desk", "price": 1299.0, "currency": "USD",
                               "availability": "InStock", "sku": "NWD30", "stock": "in stock"}
    assert mon()["change"] == "unchanged"
    state["spec"] = (200, PRODUCT % "1199.00")
    changed = mon()
    assert changed["change"] == "changed" and changed["changed_fields"] == ["price"]
    assert changed["previous"]["fields"]["price"] == 1299.0
    state["spec"] = (404, NOT_FOUND)
    gone = mon()
    assert gone["state"] == "gone" and gone["change"] == "changed" and "state" in gone["changed_fields"]
    assert mon()["change"] == "unchanged"
    state["spec"] = None  # network failure: nothing observed, stored state untouched
    unknown = mon()
    assert unknown["change"] == "unknown" and unknown["previous"]["state"] == "gone"


def test_monitor_does_not_read_another_rendering_as_a_change(env):
    # B&H's product page: read from its own HTML, then from Keenable's copy while its bot check answered, then from
    # its HTML again; the page never changed, yet each switch hashed differently and read as changed (2026-10-26).
    url = "https://store.example.com/norden-cube-desk"
    state = {"spec": (200, ARTICLE)}
    env["fetcher"].pages[url] = lambda: state["spec"]
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    env["fakes"]["headless_playwright"] = FakeBrowser(CHALLENGE, status=403)

    def mon():
        r = env["client"].post("/v2/monitor", headers=H, json={"urls": [url], "max_age_s": 0, "mode": "full",
                                                                "paid_fallback": False})
        assert r.status_code == 200, r.text
        return r.json()["items"][0]

    assert mon()["change"] == "new"
    state["spec"] = (403, CHALLENGE)
    copy = mon()                                          # the first reading of Keenable's copy: nothing to compare
    assert copy["tier"] == "keenable_index" and copy["change"] == "unknown", copy
    assert copy["error"]["code"] == "reading_changed" and copy["previous"]["state"] == "ok"
    assert mon()["change"] == "unchanged"                 # compared with the copy read before
    state["spec"] = (200, ARTICLE)
    back = mon()                                          # compared with the page's own HTML read first
    assert back["tier"] == "static" and back["change"] == "unchanged", back
    # A real change is a change, whichever rendering it is read from.
    state["spec"] = (200, ARTICLE.replace("school board", "city council"))
    changed = mon()
    assert changed["change"] == "changed" and changed["previous"]["tier"] == "static"
    env["fakes"]["keenable"].fetch_content = LONG_MD.replace("Keenable", "Updated")
    state["spec"] = (403, CHALLENGE)
    assert mon()["change"] == "changed"                   # the copy changed too, against the copy


CARDS = """<html><head><title>DeskCabby range</title></head><body><main><h1>DeskCabby range</h1>
<p>Desktop charging units for classrooms, offices and libraries, with secure storage for every device.</p>
%s</main></body></html>"""
CARD = "<div><h2>%s</h2><p>Charges up to %d devices, with a lockable door and internal cable management.</p></div>"


def test_full_hash_items_survive_a_reorder_of_cards_that_run_into_each_other():
    # LapCabby's cards as full-mode text (images and link targets dropped): a card's last line runs into the next
    # card's first, with no blank line between, so blank-line blocks regrouped when the cards moved.
    from gateway.v2.monitor import _full_hash
    card = lambda name: f"- [ ]\n\n  DESKCABBY\n  [## {name}]"   # noqa: E731
    a = "\n".join(card(n) for n in ("DeskCabby 16", "DeskCabby 16 Mobile Phone", "DeskCabby 10"))
    b = "\n".join(card(n) for n in ("DeskCabby 10", "DeskCabby 16", "DeskCabby 16 Mobile Phone"))
    assert _full_hash(a, "blocks") != _full_hash(b, "blocks")
    assert _full_hash(a, "items") == _full_hash(b, "items")
    assert _full_hash(a, "items") != _full_hash(a.replace("DeskCabby 10", "DeskCabby 12"), "items")


def test_monitor_full_mode_ignores_a_listing_shown_in_another_order(env, monkeypatch):
    # LapCabby's DeskCabby listing shows the same products in a new order on most loads (2026-10-26).
    url = "https://www.lapcabby.example/en/products/filters/range/deskcabby/"
    cards = [("DeskCabby 16", 16), ("DeskCabby 10", 10), ("DeskCabby 5", 5)]
    state = {"cards": cards}
    env["fetcher"].pages[url] = lambda: (200, CARDS % "\n".join(CARD % c for c in state["cards"]))

    def mon():
        r = env["client"].post("/v2/monitor", headers=H, json={"urls": [url], "max_age_s": 0, "mode": "full"})
        assert r.status_code == 200, r.text
        return r.json()["items"][0]

    assert mon()["change"] == "new"
    state["cards"] = [cards[2], cards[0], cards[1]]
    assert mon()["change"] == "unchanged"
    state["cards"] = cards[:2]                              # one product gone
    assert mon()["change"] == "changed"
    # An observation stored when full pages were hashed in order is compared with this page hashed so too: the same
    # page is unchanged, never a change or an unknown because the hash changed.
    from gateway.v2 import monitor as v2_monitor
    full_fields = v2_monitor._full_fields
    monkeypatch.setattr(v2_monitor, "_full_fields", lambda title, text, method: full_fields(title, text, None))
    other = "https://www.lapcabby.example/en/products/filters/range/medilyte/"
    env["fetcher"].pages[other] = lambda: (200, CARDS % "\n".join(CARD % c for c in state["cards"]))
    r = env["client"].post("/v2/monitor", headers=H, json={"urls": [other], "max_age_s": 0, "mode": "full"})
    assert r.json()["items"][0]["change"] == "new" and "hash" not in r.json()["items"][0]["fields"]
    monkeypatch.setattr(v2_monitor, "_full_fields", full_fields)

    def mon_other():
        return env["client"].post("/v2/monitor", headers=H, json={"urls": [other], "max_age_s": 0,
                                                                   "mode": "full"}).json()["items"][0]

    assert mon_other()["change"] == "unchanged"
    state["cards"] = cards
    assert mon_other()["change"] == "changed"


LISTING = """<html><head><title>Active Opportunities</title></head><body>
<nav><a href="/">Home</a> <a href="/about">About</a></nav>
<main><article><h1>Active Opportunities</h1>
<p>Explore current research and prototyping opportunities across our consortia. These opportunities support
mission-critical innovation across the federal space, from hypersonics to biosecurity and manufacturing.</p>
<p>Members apply to relevant Government needs and take part in consortium activities.</p></article>
<aside class="solicitations"><h2>%s</h2><p>Submission due 11/02/2026</p></aside>
<p>To post a notice, contact <a href="/cdn-cgi/l/email-protection#%s">[email&#160;protected]</a></p></main>
<footer><a href="/privacy">Privacy</a> <img src="/rotating-%s.png"></footer></body></html>"""


def test_monitor_full_mode_sees_items_outside_the_main_content(env):
    # The same page watched twice (state is kept per URL): once by its main content, once whole.
    state = {"item": "BioMaP: Gloves", "footer": "1"}
    for u in ("https://consortium.example.org/a", "https://consortium.example.org/b"):
        env["fetcher"].pages[u] = lambda: (200, LISTING % (state["item"], state["footer"] * 12, state["footer"]))

    def mon(mode):
        u = "https://consortium.example.org/" + ("a" if mode == "article" else "b")
        r = env["client"].post("/v2/monitor", headers=H, json={"urls": [u], "max_age_s": 0, "mode": mode})
        assert r.status_code == 200, r.text
        return r.json()["items"][0]

    assert mon("article")["change"] == "new" and "scope" not in mon("article")["fields"]
    assert mon("full")["fields"]["scope"] == "full"
    state["item"] = "TREX: Technical Services"      # a listed solicitation outside the article
    assert mon("article")["change"] == "unchanged"
    changed = mon("full")
    assert changed["change"] == "changed" and changed["changed_fields"] == ["content_hash"]
    state["footer"] = "2"     # a rotating image, or Cloudflare's email link with a new random target, is not a change
    assert mon("full")["change"] == "unchanged"


def test_v2_health_and_v1_still_served(env):
    r = env["client"].get("/v2/health", headers=H)
    assert r.status_code == 200
    body = r.json()
    assert "google_cse" not in body["chains"]["web"] and body["chains"]["web"][0] == "keenable"
    assert body["cache"]["default_max_age_s"] == 300 and "extract_cache_ttl_s" not in body["client"]
    assert body["fields_version"] == fields.FIELDS_VERSION
    assert env["client"].get("/health").json() == {"ok": True}
    paths = {route.path for route in env["client"].app.routes}
    assert {"/v1/search", "/v1/extract", "/v2/search", "/v2/extract", "/v2/monitor"} <= paths
