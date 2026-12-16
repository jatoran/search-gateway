"""Tests for the Nitter adapter — parser correctness and operation dispatch.

Fixtures are captured live from a working Nitter upstream (rendered via
Playwright) so the parser is exercised against current real-world HTML, not
hand-crafted stubs. Tests do not hit the network.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Tuple

import pytest
from bs4 import BeautifulSoup

from gateway.adapters.nitter import (
    DEFAULT_UPSTREAMS,
    NitterAdapter,
    NitterFetchOptions,
    _looks_like_bot_challenge,
    _parse_nitter_date,
    _parse_stat_number,
)
from gateway.models.models import SearchOptions, SearchRequestModel


FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "nitter"


def _load(name: str) -> str:
    if not (FIXTURE_DIR / name).exists():
        pytest.skip(f"{name}: a captured page, left out of the public repository: other people's posts")
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


# ---------------------- helper-level tests ----------------------

class TestStatNumber:
    @pytest.mark.parametrize("text,expected", [
        ("0", 0),
        ("5", 5),
        ("1,234", 1234),
        ("1.2K", 1200),
        ("12.3M", 12_300_000),
        ("3B", 3_000_000_000),
        ("4.9M", 4_900_000),
        ("", None),
        (None, None),
    ])
    def test_parses(self, text, expected):
        assert _parse_stat_number(text) == expected


class TestSplitTweetQuery:
    def setup_method(self):
        self.adp = NitterAdapter.__new__(NitterAdapter)

    @pytest.mark.parametrize("q,user,tid", [
        ("sama/2057218997503086888", "sama", "2057218997503086888"),
        ("@sama/2057218997503086888", "sama", "2057218997503086888"),
        ("https://twitter.com/sama/status/2057218997503086888", "sama", "2057218997503086888"),
        ("https://x.com/sama/status/2057218997503086888", "sama", "2057218997503086888"),
    ])
    def test_known_shapes(self, q, user, tid):
        assert self.adp._split_tweet_query(q) == (user, tid)


class TestBotChallenge:
    def test_short_body_caught_when_not_rendered(self):
        assert _looks_like_bot_challenge("<html>tiny</html>", rendered=False) is True

    def test_short_body_allowed_when_rendered(self):
        # A real Nitter error page can be small; rendered HTML is trusted.
        assert _looks_like_bot_challenge("<html><body>tiny but real</body></html>", rendered=True) is False

    def test_anubis_marker_caught_either_way(self):
        # Marker must land in the first 4000 chars (per _looks_like_bot_challenge).
        page = ("<html><head><title>Making sure you're not a bot</title></head>"
                "<body>" + "x" * 20000 + "</body></html>")
        assert _looks_like_bot_challenge(page, rendered=False) is True
        assert _looks_like_bot_challenge(page, rendered=True) is True

    def test_real_profile_html_not_a_challenge(self):
        assert _looks_like_bot_challenge(_load("profile_sama.html"), rendered=True) is False


# ---------------------- parser tests against real fixtures ----------------------

class TestProfileFixture:
    """nitter.tiekoetter.com/sama as rendered 2026-05-23."""

    def setup_method(self):
        self.adp = NitterAdapter.__new__(NitterAdapter)
        self.adp.upstreams = ["https://nitter.tiekoetter.com"]
        self.adp._renderer = None
        self.html = _load("profile_sama.html")
        self.soup = BeautifulSoup(self.html, "html.parser")

    def test_profile_metadata(self):
        p = self.adp._parse_profile(self.soup)
        assert p["handle"] == "sama"
        assert p["fullname"] == "Sam Altman"
        assert p["bio"]  # bio present, content can change
        assert (p["stats"] or {}).get("followers") and p["stats"]["followers"] > 1_000_000

    def test_timeline_yields_tweets(self):
        opts = NitterFetchOptions(max_tweets=10)
        tweets = self.adp._parse_timeline(
            self.html, upstream="https://nitter.tiekoetter.com",
            limit=10, opts=opts, soup=self.soup,
        )
        assert len(tweets) == 10
        for t in tweets:
            assert t["id"] and t["id"].isdigit(), f"missing/invalid id: {t}"
            assert (t["author"] or {}).get("handle"), f"missing handle: {t}"
            assert t["permalink"] and "/status/" in t["permalink"], f"bad permalink: {t}"

    def test_engagement_is_numeric_when_present(self):
        opts = NitterFetchOptions(max_tweets=5, include_stats=True)
        tweets = self.adp._parse_timeline(
            self.html, upstream="https://nitter.tiekoetter.com",
            limit=5, opts=opts, soup=self.soup,
        )
        non_retweets = [t for t in tweets if not t.get("is_retweet")]
        assert non_retweets, "expected at least one original tweet"
        eng = non_retweets[0]["engagement"]
        # Nitter renders 4 stats on the profile timeline: replies / retweets / likes / views
        for k in ("replies", "retweets", "likes", "views"):
            v = eng.get(k)
            assert v is None or isinstance(v, int), f"{k}={v!r} should be int or None"

    def test_dedupe_by_id(self):
        opts = NitterFetchOptions(max_tweets=50)
        tweets = self.adp._parse_timeline(
            self.html, upstream="https://nitter.tiekoetter.com",
            limit=50, opts=opts, soup=self.soup,
        )
        ids = [t["id"] for t in tweets if t.get("id")]
        assert len(ids) == len(set(ids))


class TestSingleTweetFixture:
    """nitter.tiekoetter.com/sama/status/2057218997503086888 — a real OpenAI post."""

    def setup_method(self):
        self.adp = NitterAdapter.__new__(NitterAdapter)
        self.adp.upstreams = ["https://nitter.tiekoetter.com"]
        self.html = _load("tweet_sama.html")
        self.soup = BeautifulSoup(self.html, "html.parser")
        self.opts = NitterFetchOptions(max_tweets=20, fetch_comments=True)

    def test_main_tweet_present(self):
        main = self.adp._parse_main_tweet(
            self.soup, upstream="https://nitter.tiekoetter.com", opts=self.opts,
        )
        assert main is not None
        assert main["id"] == "2057218997503086888"
        assert (main["author"] or {}).get("handle") == "sama"
        assert main["text"]

    def test_replies_extracted(self):
        # Replies live in .replies > .timeline-item per Nitter's template.
        reply_root = self.soup.select_one(".replies") or self.soup
        items = reply_root.select(".timeline-item")
        # Should have some replies on a major OpenAI announcement post.
        # Even with engagement-zero replies, structural items should be > 0.
        assert len(items) > 0


class TestSearchFixture:
    """nitter.tiekoetter.com/search?q=openai — tweet-search results page."""

    def setup_method(self):
        self.adp = NitterAdapter.__new__(NitterAdapter)
        self.adp.upstreams = ["https://nitter.tiekoetter.com"]
        self.html = _load("search_openai.html")
        self.soup = BeautifulSoup(self.html, "html.parser")

    def test_search_yields_tweets(self):
        opts = NitterFetchOptions(max_tweets=15)
        tweets = self.adp._parse_timeline(
            self.html, upstream="https://nitter.tiekoetter.com",
            limit=15, opts=opts, soup=self.soup,
        )
        assert len(tweets) > 0
        # Search results span many users, so unlike a profile page,
        # author handles should vary.
        handles = {(t["author"] or {}).get("handle") for t in tweets}
        assert len(handles) >= 2, f"expected diverse handles, got {handles}"


# ---------------------- operation dispatch ----------------------

class StubRenderer:
    """Maps URL substrings → fixture filenames, records every call."""
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    async def __call__(self, url: str) -> Tuple[str, int]:
        self.calls.append(url)
        for key, fixture in self.mapping.items():
            if key in url:
                return _load(fixture), 200
        return "", 503


class TestDispatch:
    """search() must route on req.operation, hitting the right Nitter path."""

    def _adapter(self, mapping):
        adp = NitterAdapter()
        adp.upstreams = ["https://nitter.tiekoetter.com"]
        renderer = StubRenderer(mapping)
        adp.set_renderer(renderer)
        return adp, renderer

    @pytest.mark.asyncio
    async def test_fetch_profile_hits_profile_path(self):
        adp, r = self._adapter({"/sama": "profile_sama.html"})
        req = SearchRequestModel(
            provider="nitter", query="sama", operation="fetch:profile",
            options=SearchOptions(max_results=5),
        )
        results = await adp.search(req)
        assert any(url.endswith("/sama") for url in r.calls), (
            f"expected /sama profile fetch, got {r.calls}"
        )
        assert len(results) > 0, "expected parsed tweets in result list"
        assert results[0].result_type == "tweet"

    @pytest.mark.asyncio
    async def test_fetch_profile_strips_at_prefix(self):
        adp, r = self._adapter({"/sama": "profile_sama.html"})
        req = SearchRequestModel(
            provider="nitter", query="@sama", operation="fetch:profile",
            options=SearchOptions(max_results=5),
        )
        await adp.search(req)
        # No URL should contain "@sama" — the leading @ must be stripped.
        assert all("@" not in url.split("/")[-1] for url in r.calls), r.calls

    @pytest.mark.asyncio
    async def test_fetch_tweet_hits_status_path(self):
        adp, r = self._adapter({"/sama/status/2057218997503086888": "tweet_sama.html"})
        req = SearchRequestModel(
            provider="nitter", query="sama/2057218997503086888",
            operation="fetch:tweet",
        )
        results = await adp.search(req)
        assert any("/sama/status/2057218997503086888" in url for url in r.calls), r.calls
        assert len(results) >= 1
        assert results[0].provider_meta["id"] == "2057218997503086888"

    @pytest.mark.asyncio
    async def test_search_social_hits_search_path(self):
        adp, r = self._adapter({"/search": "search_openai.html"})
        req = SearchRequestModel(
            provider="nitter", query="openai", operation="search:social",
            options=SearchOptions(max_results=5),
        )
        results = await adp.search(req)
        assert any("/search" in url and "q=openai" in url for url in r.calls), r.calls
        assert len(results) > 0

    @pytest.mark.asyncio
    async def test_default_operation_is_search_social(self):
        adp, r = self._adapter({"/search": "search_openai.html"})
        req = SearchRequestModel(provider="nitter", query="openai")  # operation=None
        await adp.search(req)
        assert any("/search" in url for url in r.calls), r.calls


class TestUpstreamFallback:
    """Renderer raising on one upstream should advance to the next."""

    @pytest.mark.asyncio
    async def test_falls_through_on_bot_challenge(self):
        adp = NitterAdapter()
        adp.upstreams = ["https://bad.example", "https://nitter.tiekoetter.com"]
        seen = []

        async def renderer(url):
            seen.append(url)
            if "bad.example" in url:
                # Return a marker-bearing challenge page
                return ("<html><head><title>Making sure you're not a bot</title>"
                        "</head><body>" + "x" * 5000 + "</body></html>", 200)
            return _load("profile_sama.html"), 200

        adp.set_renderer(renderer)
        req = SearchRequestModel(
            provider="nitter", query="sama", operation="fetch:profile",
            options=SearchOptions(max_results=3),
        )
        results = await adp.search(req)
        assert len(seen) == 2, f"expected both upstreams tried, got {seen}"
        assert "bad.example" in seen[0]
        assert "tiekoetter" in seen[1]
        assert len(results) > 0


class TestDefaultsAndCapabilities:
    def test_default_upstreams_pool(self):
        for host in ("nitter.tiekoetter.com", "nitter.privacyredirect.com",
                     "nitter.poast.org"):
            assert host in DEFAULT_UPSTREAMS
        # xcancel is documented-bad — must not be in defaults.
        assert "xcancel.com" not in DEFAULT_UPSTREAMS

    def test_capabilities_advertise_three_ops(self):
        adp = NitterAdapter()
        cap = adp.capabilities()
        for op in ("search:social", "fetch:profile", "fetch:tweet"):
            assert op in cap["ops"]


class TestDateParse:
    @pytest.mark.parametrize("title", [
        "May 20, 2026 · 9:56 PM UTC",
        "May 20, 2026  9:56 PM UTC",
    ])
    def test_known_formats(self, title):
        iso = _parse_nitter_date(title)
        assert iso and iso.startswith("2026-05-20")

    def test_unparseable_returns_none(self):
        assert _parse_nitter_date("not a date") is None
        assert _parse_nitter_date("") is None
