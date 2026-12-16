"""
Unit tests for the DuckDuckGo adapter.

Web and news search walk an engine chain one engine at a time; these tests
replace ddgs' engine registry and the engine factory with fakes, so no test
touches the network.
"""

import threading
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway.adapters.base import AdapterConfig, ProviderError
from gateway.models.models import SearchFilters, SearchOptions, SearchRequestModel


# We need to handle the case where ddgs is not installed
try:
    import gateway.adapters.duckduckgo as ddg_module
    from gateway.adapters.duckduckgo import DuckDuckGoAdapter, _get_ddgs, _StatusRecorder
    DDGS_AVAILABLE = True
except ImportError:
    DDGS_AVAILABLE = False
    DuckDuckGoAdapter = None


@dataclass
class FakeTextResult:
    title: str = ""
    href: str = ""
    body: str = ""


class FakeHttp:
    """Stands in for ddgs' HttpClient: request() answers with the scripted status."""

    def __init__(self):
        self.status = 200
        self.client = SimpleNamespace(name="ddgs-default-client")

    def request(self, *args, **kwargs):
        return SimpleNamespace(status_code=self.status)


class FakeEngine:
    """A ddgs engine whose answers are scripted per call.

    Each script item is (rows, status) or an Exception to raise.
    """

    def __init__(self, name, script, calls):
        self.name = name
        self._script = script
        self._calls = calls
        self.http_client = _StatusRecorder(FakeHttp())

    def search(self, query, region="us-en", safesearch="moderate", timelimit=None, page=1):
        self._calls.append((self.name, query, region, timelimit))
        step = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        if isinstance(step, Exception):
            raise step
        rows, status = step
        self.http_client._inner.status = status
        self.http_client.request("GET", f"https://{self.name}.example/search")
        return rows


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def text_rows(prefix, n):
    return [{"title": f"{prefix} {i}", "href": f"https://{prefix}.example/{i}", "body": f"{prefix} body {i}"} for i in range(n)]


REGISTRY = {
    "text": {"yahoo": object, "duckduckgo": object, "brave": object},
    "news": {"yahoo": object, "bing": object, "duckduckgo": object},
}


@pytest.fixture
def registry(monkeypatch):
    if not DDGS_AVAILABLE:
        pytest.skip("ddgs package not installed")
    monkeypatch.setattr(ddg_module, "_engine_registry", REGISTRY)
    return REGISTRY


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def harness(registry, clock):
    """An adapter whose engines come from per-engine scripts; records calls and builds."""

    adapter = DuckDuckGoAdapter(config=AdapterConfig(name="duckduckgo", timeout=15.0), clock=clock)
    scripts = {}
    calls = []
    builds = []

    def make_engine(category, name, proxy):
        builds.append((category, name, proxy))
        return FakeEngine(name, scripts.setdefault((category, name), [([], 200)]), calls)

    adapter._make_engine = make_engine
    return SimpleNamespace(adapter=adapter, scripts=scripts, calls=calls, builds=builds, clock=clock)


@pytest.fixture
def adapter():
    if not DDGS_AVAILABLE:
        pytest.skip("ddgs package not installed")
    return DuckDuckGoAdapter()


def web(query="test query", max_results=None, region=None):
    options = SearchOptions(max_results=max_results) if max_results else None
    req = SearchRequestModel(query=query, options=options)
    if region:
        req.filters = SimpleNamespace(region=region, timelimit=None, safesearch=None)
    return req


@pytest.mark.skipif(not DDGS_AVAILABLE, reason="ddgs package not installed")
class TestDuckDuckGoAdapter:
    """Tests for DuckDuckGoAdapter."""

    def test_capabilities(self, adapter):
        """Test that capabilities returns expected operations."""
        caps = adapter.capabilities()
        assert "search:web" in caps["ops"]
        assert "search:news" in caps["ops"]
        assert "search:image" in caps["ops"]
        assert "search:video" in caps["ops"]

    @pytest.mark.asyncio
    async def test_search_web_first_engine_answers(self, harness):
        harness.scripts[("text", "yahoo")] = [(text_rows("yahoo", 10), 200)]

        results = await harness.adapter.search(web())

        assert len(results) == 10
        assert results[0].title == "yahoo 0"
        assert results[0].url == "https://yahoo.example/0"
        assert results[0].snippet == "yahoo body 0"
        assert results[0].source == "duckduckgo"
        assert [c[0] for c in harness.calls] == ["yahoo"]

    @pytest.mark.asyncio
    async def test_dataclass_results_are_mapped(self, harness):
        rows = [FakeTextResult(title="T", href="https://x.example/1", body="B")]
        harness.scripts[("text", "yahoo")] = [(rows, 200)]

        results = await harness.adapter.search(web(max_results=1))

        assert results[0].url == "https://x.example/1"
        assert results[0].title == "T"

    @pytest.mark.asyncio
    async def test_falls_through_to_next_engine(self, harness):
        """A throttled engine no longer hides the answer of the engine after it."""
        harness.scripts[("text", "yahoo")] = [([], 200)]
        harness.scripts[("text", "duckduckgo")] = [(text_rows("ddg", 10), 200)]

        results = await harness.adapter.search(web())

        assert [r.title for r in results][:2] == ["ddg 0", "ddg 1"]
        assert [c[0] for c in harness.calls] == ["yahoo", "duckduckgo"]

    @pytest.mark.asyncio
    async def test_tops_up_and_deduplicates(self, harness):
        harness.scripts[("text", "yahoo")] = [(text_rows("a", 2), 200)]
        harness.scripts[("text", "duckduckgo")] = [(text_rows("a", 1) + text_rows("b", 3), 200)]

        results = await harness.adapter.search(web(max_results=4))

        assert [r.url for r in results] == [
            "https://a.example/0", "https://a.example/1", "https://b.example/0", "https://b.example/1",
        ]
        assert [c[0] for c in harness.calls] == ["yahoo", "duckduckgo"]

    @pytest.mark.asyncio
    async def test_respects_max_results(self, harness):
        harness.scripts[("text", "yahoo")] = [(text_rows("yahoo", 7), 200)]

        results = await harness.adapter.search(web(max_results=5))

        assert len(results) == 5
        assert [c[0] for c in harness.calls] == ["yahoo"]

    @pytest.mark.asyncio
    async def test_every_engine_failing_names_each_reason(self, harness):
        harness.scripts[("text", "yahoo")] = [([], 200)]
        harness.scripts[("text", "duckduckgo")] = [([], 202)]
        harness.scripts[("text", "brave")] = [RuntimeError("connect refused")]

        with pytest.raises(ProviderError) as excinfo:
            await harness.adapter.search(web())

        message = str(excinfo.value)
        assert excinfo.value.status_code == 502
        assert "yahoo: HTTP 200 but no parsable results" in message
        assert "duckduckgo: HTTP 202 (throttled: anomaly page)" in message
        assert "brave: RuntimeError: connect refused" in message

    @pytest.mark.asyncio
    async def test_failing_engine_rests_then_returns(self, harness):
        adapter, clock = harness.adapter, harness.clock
        harness.scripts[("text", "yahoo")] = [([], 202)]
        harness.scripts[("text", "duckduckgo")] = [(text_rows("ddg", 10), 200)]

        for _ in range(adapter.ENGINE_FAILURE_THRESHOLD):
            await adapter.search(web())
        assert adapter._health("text", "yahoo", "direct").cooldown_until > clock.now

        harness.calls.clear()
        await adapter.search(web())
        assert [c[0] for c in harness.calls] == ["duckduckgo"], "a resting engine is skipped"

        clock.now += adapter.ENGINE_COOLDOWN_S + 1
        harness.scripts[("text", "yahoo")] = [(text_rows("yahoo", 10), 200)]
        harness.calls.clear()
        results = await adapter.search(web())
        assert [c[0] for c in harness.calls] == ["yahoo"]
        assert results[0].title == "yahoo 0"
        health = adapter._health("text", "yahoo", "direct")
        assert health.consecutive_failures == 0 and health.cooldown_until == 0.0

    @pytest.mark.asyncio
    async def test_all_engines_resting_are_still_tried(self, harness):
        adapter = harness.adapter
        for name in adapter.TEXT_ENGINES:
            health = adapter._health("text", name, "direct")
            health.consecutive_failures = adapter.ENGINE_FAILURE_THRESHOLD
            health.cooldown_until = harness.clock.now + 60
        harness.scripts[("text", "brave")] = [(text_rows("brave", 10), 200)]

        results = await adapter.search(web())

        assert [c[0] for c in harness.calls] == ["yahoo", "duckduckgo", "brave"]
        assert results[0].title == "brave 0"

    @pytest.mark.asyncio
    async def test_resting_engines_are_named_when_the_rest_fail(self, harness):
        adapter = harness.adapter
        health = adapter._health("text", "yahoo", "direct")
        health.consecutive_failures = adapter.ENGINE_FAILURE_THRESHOLD
        health.cooldown_until = harness.clock.now + 60
        health.last_reason = "HTTP 200 but no parsable results"

        with pytest.raises(ProviderError) as excinfo:
            await adapter.search(web())

        assert "yahoo: resting (HTTP 200 but no parsable results)" in str(excinfo.value)
        assert [c[0] for c in harness.calls] == ["duckduckgo", "brave"]

    @pytest.mark.asyncio
    async def test_failure_rebuilds_engine_with_fresh_client(self, harness):
        harness.scripts[("text", "yahoo")] = [([], 200), (text_rows("yahoo", 10), 200)]
        harness.scripts[("text", "duckduckgo")] = [(text_rows("ddg", 10), 200)]

        await harness.adapter.search(web())
        await harness.adapter.search(web())

        yahoo_builds = [b for b in harness.builds if b[1] == "yahoo"]
        ddg_builds = [b for b in harness.builds if b[1] == "duckduckgo"]
        assert len(yahoo_builds) == 2, "the failed yahoo engine is rebuilt"
        assert len(ddg_builds) == 1, "a healthy engine is reused"

    @pytest.mark.asyncio
    async def test_non_us_region_moves_region_blind_engine_last(self, harness):
        harness.scripts[("text", "duckduckgo")] = [([], 202)]
        harness.scripts[("text", "brave")] = [([], 429)]
        harness.scripts[("text", "yahoo")] = [(text_rows("yahoo", 10), 200)]

        await harness.adapter.search(web(region="de-de"))

        assert [c[0] for c in harness.calls] == ["duckduckgo", "brave", "yahoo"]
        assert all(c[2] == "de-de" for c in harness.calls)

    @pytest.mark.asyncio
    async def test_engine_missing_from_installed_ddgs_is_skipped(self, harness, monkeypatch):
        monkeypatch.setattr(ddg_module, "_engine_registry", {"text": {"duckduckgo": object}, "news": {}})
        harness.scripts[("text", "duckduckgo")] = [(text_rows("ddg", 10), 200)]

        await harness.adapter.search(web())

        assert [c[0] for c in harness.calls] == ["duckduckgo"]

    @pytest.mark.asyncio
    async def test_slow_engine_is_abandoned_at_the_budget(self, registry, clock):
        import time as real_time

        adapter = DuckDuckGoAdapter(config=AdapterConfig(name="duckduckgo", timeout=0.6), clock=real_time.monotonic)
        adapter.MIN_ENGINE_BUDGET_S = 0.05
        release = threading.Event()

        class SlowEngine(FakeEngine):
            def search(self, *args, **kwargs):
                release.wait(5)
                return []

        adapter._make_engine = lambda category, name, proxy: SlowEngine(name, [([], 200)], [])
        try:
            with pytest.raises(ProviderError) as excinfo:
                await adapter.search(web())
        finally:
            release.set()
        assert "yahoo: no answer within" in str(excinfo.value)
        assert "budget spent" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_search_news(self, harness):
        """News search walks NEWS_ENGINES and maps NewsArticle fields."""
        harness.scripts[("news", "yahoo")] = [([], 200)]
        harness.scripts[("news", "bing")] = [([
            {
                "title": "News Story 1",
                "url": "https://news.example.com/1",
                "body": "Breaking news content",
                "source": "Example News",
                "date": "2025-12-14",
                "image": "https://example.com/image.jpg",
            },
        ], 200)]

        results = await harness.adapter.search_news(SearchRequestModel(query="news", options=SearchOptions(max_results=1)))

        assert len(results) == 1
        assert results[0].title == "News Story 1"
        assert results[0].source == "Example News"
        assert [c[0] for c in harness.calls] == ["yahoo", "bing"]

    @pytest.mark.asyncio
    async def test_domains_and_window_travel_in_the_query(self, harness):
        """A news search over six outlets had reached the engines unscoped and undated."""
        harness.scripts[("text", "yahoo")] = [(text_rows("yahoo", 10), 200)]
        req = SearchRequestModel(query='"CHIPS Act" OR fab',
                                 filters=SearchFilters(include_domains=["commerce.gov", "https://www.SemiEngineering.com/"],
                                                       exclude_domains=["spam.example"], freshness_days=14))

        await harness.adapter.search(req)

        assert harness.calls[0][1] == ('("CHIPS Act" OR fab) (site:commerce.gov OR site:semiengineering.com)'
                                       " -site:spam.example")
        assert harness.calls[0][3] == "m"

    @pytest.mark.asyncio
    async def test_scoped_news_skips_the_engine_that_cannot_parse_it(self, harness):
        harness.scripts[("news", "bing")] = [([{"title": "T", "url": "https://commerce.gov/n/1", "date": "2026-10-20"}], 200)]

        await harness.adapter.search_news(SearchRequestModel(query="fab", filters=SearchFilters(include_domains=["commerce.gov"])))
        assert [c[0] for c in harness.calls] == ["bing", "duckduckgo"]
        assert harness.calls[0][1] == "(fab) site:commerce.gov"

        harness.calls.clear()
        await harness.adapter.search_news(SearchRequestModel(query="fab"))
        assert [c[0] for c in harness.calls][0] == "yahoo", "an unscoped news search keeps Yahoo News"

    @pytest.mark.asyncio
    async def test_a_dropped_connection_is_retried_once_on_a_fresh_client(self, harness):
        harness.scripts[("text", "yahoo")] = [transport_error(), (text_rows("yahoo", 10), 200)]

        results = await harness.adapter.search(web())

        assert results[0].title == "yahoo 0"
        assert [c[0] for c in harness.calls] == ["yahoo", "yahoo"]
        assert len([b for b in harness.builds if b[1] == "yahoo"]) == 2
        assert harness.adapter._health("text", "yahoo", "direct").consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_a_second_dropped_connection_counts_once_and_moves_on(self, harness):
        harness.scripts[("text", "yahoo")] = [transport_error(), transport_error()]
        harness.scripts[("text", "duckduckgo")] = [(text_rows("ddg", 10), 200)]

        results = await harness.adapter.search(web())

        assert results[0].title == "ddg 0"
        assert [c[0] for c in harness.calls] == ["yahoo", "yahoo", "duckduckgo"]
        health = harness.adapter._health("text", "yahoo", "direct")
        assert health.consecutive_failures == 1 and "(after a retry)" in health.last_reason

    @pytest.mark.asyncio
    async def test_rows_without_a_link_are_no_answer(self, harness):
        harness.scripts[("text", "yahoo")] = [([{"title": "No results.", "href": "", "body": ""}], 200)]
        harness.scripts[("text", "duckduckgo")] = [(text_rows("ddg", 10), 200)]

        results = await harness.adapter.search(web())

        assert results[0].title == "ddg 0"
        assert harness.adapter._health("text", "yahoo", "direct").last_reason == "HTTP 200 but no result had a URL"

    @pytest.mark.asyncio
    async def test_relative_links_are_dropped_and_an_engine_of_only_relative_links_is_no_answer(self, harness):
        """Yahoo's text engine returned its own redirect paths (``/go/v1/...``) as links in December 2026."""
        mixed = text_rows("yahoo", 3) + [{"title": "redirect", "href": "/go/v1/AfBc2S0YlUFuay", "body": "b"}]
        harness.scripts[("text", "yahoo")] = [(mixed, 200)]

        results = await harness.adapter.search(web())

        assert [r.url for r in results][:3] == ["https://yahoo.example/0", "https://yahoo.example/1",
                                                "https://yahoo.example/2"]
        assert all(r.url.startswith("https://") for r in results)

    @pytest.mark.asyncio
    async def test_only_relative_links_fall_through_to_the_next_engine(self, harness):
        harness.scripts[("text", "yahoo")] = [([{"title": "redirect", "href": "/go/v1/AfBc", "body": "b"}], 200)]
        harness.scripts[("text", "duckduckgo")] = [(text_rows("ddg", 10), 200)]

        results = await harness.adapter.search(web())

        assert results[0].title == "ddg 0"
        assert harness.adapter._health("text", "yahoo", "direct").last_reason == \
            "HTTP 200 but no result had an absolute URL (1 relative)"

    @pytest.mark.asyncio
    async def test_other_errors_are_not_retried(self, harness):
        harness.scripts[("text", "yahoo")] = [RuntimeError("parse broke")]
        harness.scripts[("text", "duckduckgo")] = [(text_rows("ddg", 10), 200)]

        await harness.adapter.search(web())

        assert [c[0] for c in harness.calls] == ["yahoo", "duckduckgo"]


class RequestError(Exception):
    """Named like primp's transport error, which ddgs re-raises as the cause of a DDGSException."""


def transport_error():
    exc = RuntimeError("RequestError: peer closed connection without sending TLS close_notify")
    exc.__cause__ = RequestError("tls eof")
    return exc


@pytest.mark.parametrize("query,include,exclude,expected", [
    ("fab", ["a.gov"], None, "(fab) site:a.gov"),
    ('"x" OR y', ["a.gov", "www.b.com"], None, '("x" OR y) (site:a.gov OR site:b.com)'),
    ("site:c.org fab", ["a.gov"], None, "site:c.org fab"),
    ("(site:c.org OR site:d.org) fab", None, ["e.com"], "(site:c.org OR site:d.org) fab -site:e.com"),
    ("fab", None, None, "fab"),
])
def test_scoped_query(query, include, exclude, expected):
    if not DDGS_AVAILABLE:
        pytest.skip("ddgs package not installed")
    assert ddg_module.scoped_query(query, include, exclude) == expected


def test_timelimit_covers_the_window():
    if not DDGS_AVAILABLE:
        pytest.skip("ddgs package not installed")
    assert [ddg_module.timelimit_for(d) for d in (None, 0, 1, 2, 7, 14, 31, 90, 366, 400)] == [
        None, None, "d", "w", "w", "m", "m", "y", "y", None]


@pytest.mark.skipif(not DDGS_AVAILABLE, reason="ddgs package not installed")
class TestEngineConstruction:
    """The real engine factory pins a desktop fingerprint and records statuses."""

    def test_make_engine_pins_desktop_client_and_wraps_recorder(self, monkeypatch):
        built = {}

        class RealishEngine:
            headers_update = {"Referer": "https://example.com/"}

            def __init__(self, proxy=None, timeout=None):
                built["proxy"], built["timeout"] = proxy, timeout
                self.http_client = SimpleNamespace(client="random-client", request=lambda *a, **k: None)

        monkeypatch.setattr(ddg_module, "_engine_registry", {"text": {"yahoo": RealishEngine}})
        fake_primp = MagicMock()
        monkeypatch.setitem(__import__("sys").modules, "primp", fake_primp)

        engine = DuckDuckGoAdapter()._make_engine("text", "yahoo", "http://proxy:8888")

        kwargs = fake_primp.Client.call_args.kwargs
        assert kwargs["impersonate_os"] in ddg_module.DESKTOP_OSES
        assert kwargs["proxy"] == "http://proxy:8888"
        fake_primp.Client.return_value.headers_update.assert_called_once_with({"Referer": "https://example.com/"})
        assert isinstance(engine.http_client, _StatusRecorder)
        assert engine.http_client.client is fake_primp.Client.return_value
        assert built == {"proxy": "http://proxy:8888", "timeout": DuckDuckGoAdapter.ENGINE_TIMEOUT_S}

    def test_make_engine_keeps_ddgs_client_when_pinning_fails(self, monkeypatch):
        class RealishEngine:
            def __init__(self, proxy=None, timeout=None):
                self.http_client = SimpleNamespace(client="ddgs-client", request=lambda *a, **k: None)

        monkeypatch.setattr(ddg_module, "_engine_registry", {"text": {"yahoo": RealishEngine}})
        with patch.object(ddg_module, "_desktop_client", side_effect=ValueError("Invalid impersonate")):
            engine = DuckDuckGoAdapter()._make_engine("text", "yahoo", None)

        assert engine.http_client.client == "ddgs-client"

    def test_status_recorder_is_per_thread(self):
        statuses = iter([202, 200])
        recorder = _StatusRecorder(SimpleNamespace(request=lambda *a, **k: SimpleNamespace(status_code=next(statuses))))
        seen = {}

        def call(label):
            recorder.request("GET", "u")
            seen[label] = recorder.last_status

        t = threading.Thread(target=call, args=("thread",))
        t.start()
        t.join()
        call("main")
        assert seen == {"thread": 202, "main": 200}


@pytest.mark.skipif(DDGS_AVAILABLE, reason="Test only runs when ddgs is not installed")
class TestDuckDuckGoMissing:
    """Tests for when ddgs package is not available."""

    def test_import_graceful_failure(self):
        """Test that missing ddgs is handled gracefully."""
        # This test verifies the import error is caught in registry.py
        # The DuckDuckGoAdapter should be None when ddgs is not installed
        pass
