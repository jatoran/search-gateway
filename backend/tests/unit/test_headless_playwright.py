"""Unit tests for Playwright Headless adapter."""
import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock
from gateway.models.models import ExtractRequestModel, ExtractOptions
from gateway.adapters import base as base_mod
from gateway.adapters.headless_playwright import PlaywrightHeadlessAdapter, ProviderError


class FakePlaywright:
    """Stands in for async_playwright(): .start() returns a driver whose
    chromium.launch() hands out fresh mock browsers, recorded in order."""

    def __init__(self, page_factory=None):
        self.browsers = []
        self.contexts = []
        self.starts = 0
        self.stops = 0
        self.page_factory = page_factory or self._default_page

        self.instance = MagicMock()
        self.instance.chromium = MagicMock()
        self.instance.chromium.launch = AsyncMock(side_effect=self._launch)
        self.instance.stop = AsyncMock(side_effect=self._stop)

    @staticmethod
    def _default_page():
        page = AsyncMock()
        page.title = AsyncMock(return_value="Test Title")
        page.inner_text = AsyncMock(return_value="Test Content")
        page.content = AsyncMock(return_value="<html></html>")
        page.goto = AsyncMock()
        return page

    async def _launch(self, **kwargs):
        browser = MagicMock()
        browser.launch_kwargs = kwargs
        browser.connected = True
        browser.is_connected = MagicMock(side_effect=lambda: browser.connected)
        browser.close = AsyncMock()
        browser.on = MagicMock()

        async def new_context(**ctx_kwargs):
            ctx = MagicMock()
            ctx.kwargs = ctx_kwargs
            ctx.page = self.page_factory()
            ctx.new_page = AsyncMock(return_value=ctx.page)
            ctx.add_cookies = AsyncMock()
            ctx.close = AsyncMock()
            self.contexts.append(ctx)
            return ctx

        browser.new_context = AsyncMock(side_effect=new_context)
        self.browsers.append(browser)
        return browser

    async def _stop(self):
        self.stops += 1

    def __call__(self):
        fake = self

        class _CM:
            async def start(self_inner):
                fake.starts += 1
                return fake.instance

        return _CM()


def waits_on(event: asyncio.Event):
    """An async goto() that blocks until `event` is set."""
    async def goto(*_a, **_k):
        await event.wait()
    return goto


def make_adapter(monkeypatch, fake, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    adapter = PlaywrightHeadlessAdapter()
    adapter._available = True
    adapter._async_playwright = fake
    return adapter


def req(url="https://example.com", **opts):
    return ExtractRequestModel(urls=[url], options=ExtractOptions(timeout_ms=5000, **opts))


@pytest.mark.asyncio
async def test_playwright_adapter_success(monkeypatch):
    fake = FakePlaywright()
    adapter = make_adapter(monkeypatch, fake)

    results = await adapter.extract(req())

    assert len(results) == 1
    assert results[0].title == "Test Title"
    assert results[0].content == "Test Content"
    assert results[0].url == "https://example.com"
    ctx = fake.contexts[0]
    ctx.page.goto.assert_called_once()
    ctx.close.assert_awaited_once()
    # The browser is shared and stays up for the next request.
    fake.browsers[0].close.assert_not_awaited()
    assert adapter.health()["browser"]["active_contexts"] == 0


@pytest.mark.asyncio
async def test_context_headers_leave_per_request_headers_to_chromium(monkeypatch):
    # Forcing a navigation's Sec-Fetch-* onto every request made Chromium refuse every script and stylesheet.
    fake = FakePlaywright()
    adapter = make_adapter(monkeypatch, fake)
    await adapter.extract(req(headers={"X-Test": "1"}))
    headers = fake.contexts[0].kwargs["extra_http_headers"]
    assert headers["X-Test"] == "1" and headers["Accept-Language"] == "en-US,en;q=0.9"
    assert not {"Accept", "Accept-Encoding", "Upgrade-Insecure-Requests"} & set(headers)
    assert not [h for h in headers if h.lower().startswith("sec-fetch-")]


class EventPage:
    """A page whose request events can be fired: its script asks for its data after load."""

    def __init__(self, requests):
        self.handlers = {}
        self.requests = requests      # (delay after load in s, duration in s)
        self.url = "https://shop.test/p"
        self.title = AsyncMock(return_value="Product")
        self.inner_text = AsyncMock(return_value="Specs")
        self.content = AsyncMock(return_value="<html></html>")

    def on(self, event, fn):
        # Playwright marks each handler with an attribute, which a built-in method cannot take.
        fn._pw_impl_instance_ = None
        self.handlers.setdefault(event, []).append(fn)

    def remove_listener(self, event, fn):
        self.handlers[event].remove(fn)

    def fire(self, event, request):
        for fn in list(self.handlers.get(event, [])):
            fn(request)

    async def goto(self, *_a, **_k):
        loop = asyncio.get_running_loop()
        for delay, duration in self.requests:
            request = MagicMock(resource_type="xhr")
            loop.call_later(delay, self.fire, "request", request)
            loop.call_later(delay + duration, self.fire, "requestfinished", request)
        return MagicMock(status=200)


@pytest.mark.asyncio
async def test_data_wait_reads_the_page_once_its_requests_settle(monkeypatch):
    page = EventPage([(0.1, 0.3), (0.3, 0.4)])     # the last one ends 0.7 s after load
    fake = FakePlaywright(page_factory=lambda: page)
    adapter = make_adapter(monkeypatch, fake)
    started = asyncio.get_running_loop().time()
    result = (await adapter.extract(req(wait_for_data_ms=5000)))[0]
    took = asyncio.get_running_loop().time() - started
    raw = result.provider_meta["raw"]
    assert raw["data_settled"] is True and 1.1 <= took < 2.5, (raw, took)
    assert all(not fns for fns in page.handlers.values())     # listeners removed

    # A request that never ends: read at the cap, not settled.
    page = EventPage([(0.05, 60)])
    fake = FakePlaywright(page_factory=lambda: page)
    adapter = make_adapter(monkeypatch, fake)
    result = (await adapter.extract(req(wait_for_data_ms=600)))[0]
    assert result.provider_meta["raw"]["data_settled"] is False and result.title == "Product"

    # Without the option no listener is attached and nothing is waited for.
    page = EventPage([(0.05, 60)])
    fake = FakePlaywright(page_factory=lambda: page)
    adapter = make_adapter(monkeypatch, fake)
    result = (await adapter.extract(req()))[0]
    assert "data_settled" not in result.provider_meta["raw"] and not page.handlers


@pytest.mark.asyncio
async def test_browser_and_driver_are_reused_across_requests(monkeypatch):
    fake = FakePlaywright()
    adapter = make_adapter(monkeypatch, fake)

    for _ in range(5):
        await adapter.extract(req())

    assert fake.starts == 1
    assert len(fake.browsers) == 1
    assert len(fake.contexts) == 5
    assert all(c.close.await_count == 1 for c in fake.contexts)


@pytest.mark.asyncio
async def test_playwright_adapter_homepage_overrides_nav(monkeypatch):
    fake = FakePlaywright()
    adapter = make_adapter(monkeypatch, fake)

    results = await adapter.extract(req("https://gethomepage.dev", wait_until="networkidle"))

    assert len(results) == 1
    # Homepage detection should override to domcontentloaded with max 10000ms timeout
    fake.contexts[0].page.goto.assert_called_with(
        "https://gethomepage.dev", timeout=10000, wait_until="domcontentloaded"
    )


@pytest.mark.asyncio
async def test_playwright_not_available():
    """Test error when playwright is not installed."""
    adapter = PlaywrightHeadlessAdapter()
    adapter._available = False
    adapter._err = ImportError("No playwright")

    with pytest.raises(ProviderError) as exc:
        await adapter.extract(ExtractRequestModel(urls=["https://x.com"]))
    assert "playwright_not_available" in str(exc.value)


@pytest.mark.asyncio
async def test_playwright_ssrf_blocked():
    """Test that internal URLs are blocked by SSRF protection."""
    adapter = PlaywrightHeadlessAdapter()
    adapter._available = True
    # Don't need to set _async_playwright since URL validation happens first

    results = await adapter.extract(ExtractRequestModel(urls=["http://localhost/admin"]))

    assert len(results) == 1
    assert results[0].content_type == "error"
    assert "ssrf_blocked" in str(results[0].provider_meta)


@pytest.mark.asyncio
async def test_concurrency_is_capped_and_queue_rejects(monkeypatch):
    gate = asyncio.Event()
    peak = {"now": 0, "max": 0}

    def slow_page():
        page = FakePlaywright._default_page()

        async def goto(*a, **k):
            peak["now"] += 1
            peak["max"] = max(peak["max"], peak["now"])
            await gate.wait()
            peak["now"] -= 1

        page.goto = AsyncMock(side_effect=goto)
        return page

    fake = FakePlaywright(page_factory=slow_page)
    adapter = make_adapter(
        monkeypatch, fake,
        HEADLESS_MAX_CONCURRENCY=2, HEADLESS_MAX_QUEUE=1, HEADLESS_QUEUE_TIMEOUT_S=30,
    )

    running = [asyncio.create_task(adapter.extract(req())) for _ in range(3)]
    await asyncio.sleep(0.05)  # 2 in flight, 1 waiting
    assert adapter.health()["in_flight"] == 2
    assert adapter.health()["waiting"] == 1

    with pytest.raises(ProviderError) as exc:
        await adapter.extract(req())  # queue full
    assert exc.value.status_code == 503
    assert "queue full" in str(exc.value)

    gate.set()
    results = await asyncio.gather(*running)
    assert all(r[0].title == "Test Title" for r in results)
    assert peak["max"] == 2
    assert adapter.health()["stats"]["rejected_queue_full"] == 1


@pytest.mark.asyncio
async def test_queue_timeout_rejects(monkeypatch):
    gate = asyncio.Event()

    def blocked_page():
        page = FakePlaywright._default_page()
        page.goto = AsyncMock(side_effect=waits_on(gate))
        return page

    fake = FakePlaywright(page_factory=blocked_page)
    adapter = make_adapter(
        monkeypatch, fake,
        HEADLESS_MAX_CONCURRENCY=1, HEADLESS_MAX_QUEUE=5, HEADLESS_QUEUE_TIMEOUT_S=0.1,
    )
    holder = asyncio.create_task(adapter.extract(req()))
    await asyncio.sleep(0.02)

    with pytest.raises(ProviderError) as exc:
        await adapter.extract(req())
    assert "queue timeout" in str(exc.value)
    assert adapter.health()["waiting"] == 0

    gate.set()
    await holder


@pytest.mark.asyncio
async def test_browser_recycled_after_max_uses(monkeypatch):
    fake = FakePlaywright()
    adapter = make_adapter(monkeypatch, fake, HEADLESS_BROWSER_MAX_USES=2)

    for _ in range(5):
        await adapter.extract(req())
    await asyncio.sleep(0)  # let background closes run

    assert len(fake.browsers) == 3  # uses: 2 + 2 + 1
    fake.browsers[0].close.assert_awaited_once()
    fake.browsers[1].close.assert_awaited_once()
    fake.browsers[2].close.assert_not_awaited()
    assert adapter.health()["stats"]["browser_recycles"] == 2


@pytest.mark.asyncio
async def test_retiring_browser_closes_only_after_last_context(monkeypatch):
    gate = asyncio.Event()

    def blocked_page():
        page = FakePlaywright._default_page()
        page.goto = AsyncMock(side_effect=waits_on(gate))
        return page

    fake = FakePlaywright(page_factory=blocked_page)
    adapter = make_adapter(monkeypatch, fake, HEADLESS_BROWSER_MAX_USES=1)

    first = asyncio.create_task(adapter.extract(req()))
    await asyncio.sleep(0.02)
    second = asyncio.create_task(adapter.extract(req()))  # forces a new browser
    await asyncio.sleep(0.02)
    assert len(fake.browsers) == 2
    fake.browsers[0].close.assert_not_awaited()  # still serving `first`

    gate.set()
    await asyncio.gather(first, second)
    fake.browsers[0].close.assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnected_browser_is_relaunched(monkeypatch):
    fake = FakePlaywright()
    adapter = make_adapter(monkeypatch, fake)

    await adapter.extract(req())
    fake.browsers[0].connected = False
    await adapter.extract(req())

    assert len(fake.browsers) == 2


@pytest.mark.asyncio
async def test_launch_failure_restarts_driver_once(monkeypatch):
    fake = FakePlaywright()
    real_launch = fake._launch
    calls = {"n": 0}

    async def flaky_launch(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("driver gone")
        return await real_launch(**kwargs)

    fake.instance.chromium.launch = AsyncMock(side_effect=flaky_launch)
    adapter = make_adapter(monkeypatch, fake)

    results = await adapter.extract(req())

    assert results[0].title == "Test Title"
    assert fake.starts == 2
    assert fake.stops == 1


@pytest.mark.asyncio
async def test_cancelled_request_still_closes_context(monkeypatch):
    def hanging_page():
        page = FakePlaywright._default_page()
        page.goto = AsyncMock(side_effect=waits_on(asyncio.Event()))
        return page

    fake = FakePlaywright(page_factory=hanging_page)
    adapter = make_adapter(monkeypatch, fake)

    task = asyncio.create_task(adapter.extract(req()))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    fake.contexts[0].close.assert_awaited_once()
    health = adapter.health()
    assert health["in_flight"] == 0
    assert health["browser"]["active_contexts"] == 0


@pytest.mark.asyncio
async def test_url_deadline_frees_the_slot(monkeypatch):
    def hanging_page():
        page = FakePlaywright._default_page()
        page.goto = AsyncMock(side_effect=waits_on(asyncio.Event()))
        return page

    fake = FakePlaywright(page_factory=hanging_page)
    adapter = make_adapter(monkeypatch, fake)
    # Shrink the hard deadline: (3*timeout + wait)/1000 + 30 -> force tiny value
    monkeypatch.setattr(
        "gateway.adapters.headless_playwright.asyncio.timeout",
        lambda _s, _real=asyncio.timeout: _real(0.05),
    )

    results = await adapter.extract(req())

    assert results[0].title == "Error"
    assert "deadline_exceeded" in results[0].provider_meta["error"]
    assert adapter.health()["stats"]["url_deadline_exceeded"] == 1
    fake.contexts[0].close.assert_awaited_once()


@pytest.mark.asyncio
async def test_proxy_is_applied_per_context(monkeypatch):
    fake = FakePlaywright()
    adapter = make_adapter(monkeypatch, fake)
    adapter._proxy_url = "http://gluetun:8888"
    adapter._use_proxy_default = False

    await adapter.extract(req())
    token = base_mod._proxy_override.set(True)
    try:
        await adapter.extract(req())
    finally:
        base_mod._proxy_override.reset(token)

    assert "proxy" not in fake.contexts[0].kwargs
    assert fake.contexts[1].kwargs["proxy"] == {"server": "http://gluetun:8888"}
    assert len(fake.browsers) == 1  # one browser serves both routes


@pytest.mark.asyncio
async def test_aclose_closes_browser_and_driver(monkeypatch):
    fake = FakePlaywright()
    adapter = make_adapter(monkeypatch, fake)
    await adapter.extract(req())

    await adapter.aclose()

    fake.browsers[0].close.assert_awaited_once()
    assert fake.stops == 1
    assert adapter.health()["driver_running"] is False
