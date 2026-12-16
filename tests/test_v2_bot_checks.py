"""Bot checks are blocked, never not_found: AWS WAF's challenge and pages that show nothing until their script runs.
Keenable's live fetch, which stalls on such pages, gives up after one timeout, and an item whose deadline expires
returns what the earlier tiers found.

Ballotpedia answers every request with AWS WAF's challenge (HTTP 202, an empty page and a <noscript> "JavaScript is
disabled"); the gate's model, shown that empty page, called all 104 of one app's Ballotpedia pages
not_found (2026-10-26), which its dead-source check would have read as gone.
"""
import asyncio

import httpx
import pytest
import respx

from gateway.adapters.base import ProviderError
from gateway.adapters.keenable import KeenableAdapter
from gateway.v2 import store
from gateway.v2.detect import noscript_text, page_state, structural_block
from gateway.v2.settings import reset_settings
from v2_support import ARTICLE, LONG_MD, SPA, FakeBrowser, FakeKeenable, _extract, env  # noqa: F401

# Ballotpedia's answer of 2026-10-26, with the key and context shortened.
AWS_WAF = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <title></title>
    <script type="text/javascript">
    window.awsWafCookieDomainList = [];
    window.gokuProps = {"key":"AQIDAHjcYu/GjX+Qlghic","iv":"D57mQwCYEQAAEAAm","context":"xnurAW3WqlrhhuF9q3NQ"};
    </script>
    <script src="https://68fb4f98879c.4becc704.us-east-1.token.awswaf.com/68fb4f98879c/3718eb346831/74430e3f1f2d/challenge.js"></script>
</head>
<body>
    <div id="challenge-container"></div>
    <script type="text/javascript">
        AwsWafIntegration.saveReferrer();
        AwsWafIntegration.getToken().then(() => { window.location.reload(true); });
    </script>
    <noscript>
        <h1>JavaScript is disabled</h1>
        In order to continue, we need to verify that you're not a robot.
        This requires JavaScript. Enable JavaScript and then reload the page.
    </noscript>
</body>
</html>"""

URL = ("https://ballotpedia.org/Compton_Unified_School_District,_California,_Measure_CPT,_Fund_Repair_and_"
       "Improvements_of_Public_Schools_Bond_Measure_(June_2026)")
SERVER = {"server": "CloudFront", "cache-control": "no-store, max-age=0"}


def test_aws_waf_challenge_is_a_structural_block():
    assert structural_block(202, SERVER, AWS_WAF) == ["aws_waf_challenge"]
    assert "aws_waf_header" in structural_block(405, {"x-amzn-waf-action": "captcha"}, "<html><body></body></html>")
    # A page that embeds AWS WAF's SDK (its challenge.js, no gokuProps) is not a challenge.
    sdk = ARTICLE.replace("</head>", '<script src="https://x.token.awswaf.com/x/y/z/challenge.js" defer></script></head>')
    assert structural_block(200, {}, sdk) == []


def test_the_gate_judges_an_empty_page_by_its_noscript_text_or_not_at_all(env):
    assert noscript_text(AWS_WAF).startswith("JavaScript is disabled In order to continue")
    llm = env["llm"]
    llm.state = "not_found"
    shell = "<html><head><title></title></head><body><div id='app'></div><script src='/a.js'></script></body></html>"
    v = asyncio.run(page_state("https://x.example/a", 200, {}, shell, 0))
    assert (v.state, v.source, v.signals) == ("content", "default", ["no_text"]) and llm.calls == []
    nojs = shell.replace("</body>", "<noscript>Please enable JavaScript to verify you are human.</noscript></body>")
    asyncio.run(page_state("https://x.example/a", 200, {}, nojs, 0))
    assert llm.calls == ["page_state"]


def test_extract_reads_aws_waf_as_blocked_and_tries_the_other_tiers(env):
    env["llm"].state = "not_found"      # what the model said of the empty page; it must not be asked
    env["fetcher"].pages[URL] = (202, AWS_WAF, SERVER)
    browser = FakeBrowser(AWS_WAF, status=202)   # a browser's first load is the same challenge page
    env["fakes"]["headless_playwright"] = browser
    env["fakes"]["keenable"] = FakeKeenable()
    item = _extract(env, [URL], paid_fallback=False)["items"][0]
    assert item["status"] == "blocked" and item["http_status"] == 202, item
    assert [(a["tier"], a["outcome"]) for a in item["attempts"]] == [
        ("static", "blocked"), ("keenable_index", "error"), ("keenable_live", "error"), ("browser", "blocked")]
    assert item["attempts"][0]["signals"] == ["aws_waf_challenge"]
    assert "page_state" not in env["llm"].calls
    assert store.page_lookup(URL) is None           # blocked answers are not cached

    # render: always asks the browser first; its challenge page is blocked too.
    item = _extract(env, [URL], render="always", paid_fallback=False)["items"][0]
    assert item["status"] == "blocked" and item["attempts"][0] == {**item["attempts"][0], "tier": "browser",
                                                                   "outcome": "blocked"}

    # An indexed copy, when Keenable has one, is the page.
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    item = _extract(env, [URL])["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index"


def test_keenable_fetch_is_not_retried_after_a_timeout():
    # Keenable stalls on the page again: the live fetch on Ballotpedia's challenge, the index lookup on ksn.com.
    adp = KeenableAdapter(api_key="k")
    adp.config.base_backoff, adp.MIN_INTERVAL_S = 0, 0
    with respx.mock() as mock:
        route = mock.post("https://api.keenable.ai/v1/fetch").mock(side_effect=httpx.ReadTimeout("stalled"))
        with pytest.raises(ProviderError) as e:
            asyncio.run(adp.fetch(URL, live=True))
        assert e.value.status_code == 504 and route.call_count == 1
        with pytest.raises(ProviderError):
            asyncio.run(adp.fetch(URL))
        assert route.call_count == 2


class StalledKeenable(FakeKeenable):
    async def fetch(self, url, *, live=False, max_age_hours=None, max_chars=50000):
        self.fetches.append((url, 0 if live else max_age_hours))
        await asyncio.sleep(5)


class StalledBrowser(FakeBrowser):
    async def extract(self, req):
        await asyncio.sleep(5)


def test_the_deadline_returns_what_the_earlier_tiers_found(env, monkeypatch):
    monkeypatch.setenv("V2_ITEM_DEADLINE_S", "0.5")
    reset_settings()
    env["fetcher"].pages[URL] = (202, AWS_WAF, SERVER)
    env["fakes"]["keenable"] = StalledKeenable()
    item = _extract(env, [URL], paid_fallback=False)["items"][0]
    assert (item["status"], item["http_status"], item["error"]["code"]) == ("blocked", 202, "blocked"), item
    assert "deadline_exceeded" in item["warnings"]
    assert [(a["tier"], a["outcome"]) for a in item["attempts"]] == [("static", "blocked"),
                                                                     ("keenable_index", "deadline_exceeded")]

    # A JavaScript-only page whose browser never finishes: its static text, flagged, as when every tier fails.
    spa = "https://app.example.com/"
    env["fetcher"].pages[spa] = (200, SPA)
    env["fakes"]["headless_playwright"] = StalledBrowser(ARTICLE)
    item = _extract(env, [spa])["items"][0]
    assert item["status"] == "ok" and item["tier"] == "static"
    assert {"javascript_only_page", "deadline_exceeded"} <= set(item["warnings"])

    # Nothing found before the deadline: deadline_exceeded, naming the tier that was running.
    gone = "https://slow.example.com/"
    env["fetcher"].pages[gone] = None
    item = _extract(env, [gone])["items"][0]
    assert item["status"] == "error" and item["error"]["code"] == "deadline_exceeded"
    assert item["error"]["first_error"] == "ConnectionError: refused"     # why the static tier gave nothing
    assert item["attempts"][-1] == {"tier": "keenable_index", "outcome": "deadline_exceeded"}


def test_a_challenge_cached_as_not_found_is_fetched_again(env):
    store.page_put(store.CachedPage(url=URL, final_url=URL, status=202, tier="static", kind="html",
                                    content_type="text/html", body=AWS_WAF, meta={"state": "not_found"}))
    env["fetcher"].pages[URL] = (202, AWS_WAF, SERVER)
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    item = _extract(env, [URL], max_age_s=86400)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index" and not item["cache"]["hit"]
    assert env["fetcher"].calls == [URL]
    # A real not_found copy is still served from the cache.
    gone = "https://site.example/removed"
    store.page_put(store.CachedPage(url=gone, final_url=gone, status=404, tier="static", kind="html",
                                    content_type="text/html", body="<html><title>Not found</title></html>",
                                    meta={"state": "not_found"}))
    item = _extract(env, [gone], max_age_s=86400)["items"][0]
    assert item["status"] == "not_found" and item["cache"]["hit"]
