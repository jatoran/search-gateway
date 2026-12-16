"""Playwright-backed headless extraction.

Memory model (why this file looks the way it does)
--------------------------------------------------
Every extract used to start its own Playwright node driver (~130 MB) and its
own Chromium (~150-300 MB), with no cap on how many ran at once. In steady
state that cost ~0.3 concurrent sessions, but any slowdown made in-flight
requests pile up: callers kept arriving every few seconds, each one launched
another driver + browser, and on 2026-10-01 the container reached ~5 GB of
browser processes and helped wedge its host.

Now there is exactly one driver and one Chromium per gateway process. Each
request gets a fresh, isolated BrowserContext (its own cookies, storage and
renderer), which is always closed when the request ends - including on
cancellation. Concurrency is capped by a semaphore with a bounded wait queue;
a request that cannot get a slot fails fast with 503 instead of queueing
without limit. The browser is recycled after a number of uses or an age, and
relaunched if it disconnects, so renderer-side growth cannot accumulate.
"""

from typing import Any, Dict, List, Optional, Tuple
import asyncio
import logging
import os
import re
import sys
import time
import urllib.parse

from gateway.models.models import ExtractRequestModel, ExtractResult
from gateway.security.url_validator import validate_url
from gateway.security.resource_limits import DEFAULT_LIMITS
from gateway.util.extraction import get_extractor

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


class ProviderError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


class _BrowserSlot:
    """One launched Chromium and the bookkeeping needed to retire it safely."""

    def __init__(self, browser: Any, generation: int):
        self.browser = browser
        self.generation = generation
        self.launched_at = time.monotonic()
        self.uses = 0          # contexts ever opened on this browser
        self.active = 0        # contexts currently open
        self.retiring = False  # no new contexts; close when active hits 0
        self.closed = False
        self.disconnected = False


# Headers sent with every request of a page (Playwright's extra_http_headers apply to all of them, not only the
# navigation). Those Chromium sets per request (Accept, Accept-Encoding, Sec-Fetch-*, Upgrade-Insecure-Requests) are
# left to it: a navigation's "Sec-Fetch-Mode: navigate" / "Sec-Fetch-Dest: document" forced onto every script and
# stylesheet made Chromium refuse them (net::ERR_INVALID_ARGUMENT), 26 to 67 per page on react.dev,
# Spectrum and two more sites, so pages rendered without their JavaScript (2026-10-26).
CONTEXT_HEADERS = {
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Sec-Ch-Ua": '"Chromium";v="120", "Google Chrome";v="120", "Not?A_Brand";v="99"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
}
# A page's data requests (XHR, fetch) count as settled once none has been in flight for this long.
DATA_QUIET_S = 0.5


async def wait_for_data(pending: set, cap_ms: int) -> Tuple[bool, int]:
    """Wait until none of ``pending`` (the page's XHR and fetch requests, kept current by its request events) has been
    in flight for ``DATA_QUIET_S``, at most ``cap_ms``. Returns whether the page settled, and how long it took."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    end = start + cap_ms / 1000
    quiet_since: Optional[float] = None
    while True:
        now = loop.time()
        if pending:
            quiet_since = None
        elif quiet_since is None:
            quiet_since = now
        elif now - quiet_since >= DATA_QUIET_S:
            return True, int((now - start) * 1000)
        if now >= end:
            return False, int((now - start) * 1000)
        await asyncio.sleep(0.05)


class PlaywrightHeadlessAdapter:
    name = "headless_playwright"

    @staticmethod
    def _is_homepage_dashboard(url: str) -> bool:
        """
        Detect self-hosted Homepage (gethomepage.dev) dashboards that aggressively poll
        backends, which keeps the network busy and makes 'networkidle' unreliable.
        """
        try:
            host = (urllib.parse.urlparse(url).hostname or "").lower()
        except Exception:
            return False
        if host.startswith("www."):
            host = host[4:]
        return (
            host == "gethomepage.dev"
            or host.endswith(".gethomepage.dev")
            or host.startswith("homepage.")
            or host == "homepage"
        )

    def __init__(self):
        # lazy import; playwright might not be installed
        try:
            from playwright.async_api import async_playwright  # type: ignore
        except Exception as e:  # pragma: no cover
            self._available = False
            self._err = e
            return
        self._available = True
        self._async_playwright = async_playwright
        self._extractor = None

        # Hard ceiling on simultaneously open browser contexts (= pages).
        self.max_concurrency = _env_int("HEADLESS_MAX_CONCURRENCY", 3, 1)
        # Requests allowed to wait for a slot; beyond this they are rejected.
        self.max_queue = _env_int("HEADLESS_MAX_QUEUE", 20, 0)
        # Longest a request waits for a slot before giving up.
        self.queue_timeout_s = _env_float("HEADLESS_QUEUE_TIMEOUT_S", 30.0, 0.1)
        # Recycle the browser after this many contexts or this much uptime.
        self.browser_max_uses = _env_int("HEADLESS_BROWSER_MAX_USES", 100, 1)
        self.browser_max_age_s = _env_float("HEADLESS_BROWSER_MAX_AGE_S", 1800.0, 1.0)

        self._slots = asyncio.Semaphore(self.max_concurrency)
        self._launch_lock = asyncio.Lock()
        self._pw: Any = None          # running Playwright driver
        self._current: Optional[_BrowserSlot] = None
        self._retired: List[_BrowserSlot] = []
        self._generation = 0
        self._waiting = 0
        self._in_flight = 0
        self._background: set = set()
        self._stats: Dict[str, int] = {
            "requests": 0,
            "rejected_queue_full": 0,
            "rejected_queue_timeout": 0,
            "url_deadline_exceeded": 0,
            "driver_starts": 0,
            "browser_launches": 0,
            "browser_recycles": 0,
            "browser_disconnects": 0,
            "context_close_errors": 0,
        }
        logger.info(
            "PlaywrightHeadlessAdapter ready: max_concurrency=%d max_queue=%d "
            "queue_timeout=%.0fs browser_max_uses=%d browser_max_age=%.0fs",
            self.max_concurrency, self.max_queue, self.queue_timeout_s,
            self.browser_max_uses, self.browser_max_age_s,
        )

    @property
    def extractor(self):
        """Lazy-load extractor to avoid import issues."""
        if self._extractor is None:
            self._extractor = get_extractor()
        return self._extractor

    def capabilities(self) -> Dict[str, Any]:
        return {"ops": ["extract:web"], "filters_supported": [], "options_supported": ["render", "timeout_ms", "format"]}

    # ------------------------------------------------------------------ health

    def health(self) -> Dict[str, Any]:
        """Pool state for /v1/admin/headless-health."""
        cur = self._current
        browser = None
        if cur is not None:
            browser = {
                "generation": cur.generation,
                "uses": cur.uses,
                "active_contexts": cur.active,
                "age_s": round(time.monotonic() - cur.launched_at, 1),
                "disconnected": cur.disconnected,
            }
        return {
            "available": self._available,
            "max_concurrency": self.max_concurrency,
            "max_queue": self.max_queue,
            "queue_timeout_s": self.queue_timeout_s,
            "browser_max_uses": self.browser_max_uses,
            "browser_max_age_s": self.browser_max_age_s,
            "in_flight": self._in_flight,
            "waiting": self._waiting,
            "driver_running": self._pw is not None,
            "browser": browser,
            "retiring_browsers": len([s for s in self._retired if not s.closed]),
            "stats": dict(self._stats),
        }

    # --------------------------------------------------------------- lifecycle

    def _spawn(self, coro) -> None:
        """Run a cleanup coroutine in the background, holding a strong ref."""
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _start_driver(self) -> None:
        self._pw = await self._async_playwright().start()
        self._stats["driver_starts"] += 1
        logger.info("Playwright driver started (start #%d)", self._stats["driver_starts"])

    async def _stop_driver(self) -> None:
        pw, self._pw = self._pw, None
        if pw is None:
            return
        try:
            await asyncio.wait_for(pw.stop(), timeout=15)
        except Exception as e:
            logger.warning("Playwright driver stop failed: %r", e)

    async def _launch_browser(self) -> _BrowserSlot:
        launch_kwargs: Dict[str, Any] = {
            "headless": True,
            "args": [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
            ],
        }
        if sys.platform == "win32":
            # Chromium on Windows only honours per-context proxies when the
            # browser itself was launched with a (placeholder) proxy.
            launch_kwargs["proxy"] = {"server": "http://per-context"}

        last_err: Optional[BaseException] = None
        for attempt in (1, 2):
            if self._pw is None:
                await self._start_driver()
            try:
                browser = await self._pw.chromium.launch(**launch_kwargs)
                break
            except Exception as e:
                # A dead driver makes every launch fail; restart it once.
                last_err = e
                logger.warning("Browser launch failed (attempt %d): %r", attempt, e)
                await self._stop_driver()
        else:
            raise ProviderError(503, f"browser_launch_failed: {last_err!r}")

        self._generation += 1
        slot = _BrowserSlot(browser, self._generation)

        def _on_disconnected(*_args):
            if not slot.disconnected:
                slot.disconnected = True
                if not slot.closed:
                    self._stats["browser_disconnects"] += 1
                    logger.warning("Browser generation %d disconnected unexpectedly", slot.generation)

        try:
            browser.on("disconnected", _on_disconnected)
        except Exception:  # pragma: no cover - mocks without event support
            pass
        self._stats["browser_launches"] += 1
        logger.info("Browser launched (generation %d)", slot.generation)
        return slot

    async def _close_browser(self, slot: _BrowserSlot, reason: str) -> None:
        if slot.closed:
            return
        slot.closed = True
        try:
            await asyncio.wait_for(slot.browser.close(), timeout=15)
        except Exception as e:
            logger.warning("Browser generation %d close failed: %r", slot.generation, e)
        if slot in self._retired:
            self._retired.remove(slot)
        logger.info(
            "Browser generation %d closed (%s; uses=%d, age=%.0fs)",
            slot.generation, reason, slot.uses, time.monotonic() - slot.launched_at,
        )

    def _retire(self, slot: _BrowserSlot, reason: str) -> None:
        """Stop handing out `slot`; close it once its last context is gone."""
        if slot.retiring:
            return
        slot.retiring = True
        self._stats["browser_recycles"] += 1
        logger.info(
            "Retiring browser generation %d (%s; uses=%d, active=%d)",
            slot.generation, reason, slot.uses, slot.active,
        )
        if slot.active == 0:
            self._spawn(self._close_browser(slot, reason))
        else:
            self._retired.append(slot)

    async def _checkout_browser(self) -> _BrowserSlot:
        """Return a healthy browser with one more active context reserved."""
        async with self._launch_lock:
            cur = self._current
            if cur is not None:
                reason = None
                if cur.disconnected or not self._is_connected(cur):
                    reason = "disconnected"
                elif cur.uses >= self.browser_max_uses:
                    reason = f"max_uses={self.browser_max_uses}"
                elif time.monotonic() - cur.launched_at >= self.browser_max_age_s:
                    reason = f"max_age={self.browser_max_age_s:.0f}s"
                if reason:
                    self._current = None
                    self._retire(cur, reason)
            if self._current is None:
                self._current = await self._launch_browser()
            slot = self._current
            slot.uses += 1
            slot.active += 1
            return slot

    @staticmethod
    def _is_connected(slot: _BrowserSlot) -> bool:
        try:
            connected = slot.browser.is_connected()
        except Exception:
            return False
        # Mocks return non-bool objects; only an explicit False means dead.
        return connected is not False

    async def _release(self, slot: _BrowserSlot, context: Any) -> None:
        """Close a request's context and drop its reservation on the browser."""
        try:
            if context is not None:
                try:
                    await asyncio.wait_for(context.close(), timeout=10)
                except Exception as e:
                    self._stats["context_close_errors"] += 1
                    logger.warning(
                        "Context close failed on browser generation %d: %r", slot.generation, e
                    )
                    # A context we cannot close may leak a renderer; recycle.
                    if slot is self._current:
                        self._current = None
                        self._retire(slot, "context_close_failed")
        finally:
            slot.active -= 1
            if slot.retiring and slot.active <= 0:
                await self._close_browser(slot, "retired")

    async def aclose(self) -> None:
        """Close every browser and the driver (app shutdown)."""
        if not getattr(self, "_available", False):
            return
        async with self._launch_lock:
            slots = [s for s in [self._current, *self._retired] if s is not None]
            self._current = None
            for s in slots:
                await self._close_browser(s, "shutdown")
            await self._stop_driver()

    # ----------------------------------------------------------------- extract

    async def _acquire_slot(self) -> None:
        if self._waiting >= self.max_queue and self._slots.locked():
            self._stats["rejected_queue_full"] += 1
            logger.warning(
                "headless busy: rejecting request (in_flight=%d, waiting=%d, max_queue=%d)",
                self._in_flight, self._waiting, self.max_queue,
            )
            raise ProviderError(503, "headless_busy: queue full")
        self._waiting += 1
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=self.queue_timeout_s)
        except asyncio.TimeoutError:
            self._stats["rejected_queue_timeout"] += 1
            logger.warning(
                "headless busy: no slot within %.0fs (in_flight=%d, waiting=%d)",
                self.queue_timeout_s, self._in_flight, self._waiting - 1,
            )
            raise ProviderError(503, "headless_busy: queue timeout")
        finally:
            self._waiting -= 1

    async def extract(self, req: ExtractRequestModel) -> List[ExtractResult]:
        if not self._available:
            raise ProviderError(501, f"playwright_not_available: {self._err}")
        out: List[ExtractResult] = []

        # Enforce URL limit and validate all URLs BEFORE launching browser
        urls = req.urls[:DEFAULT_LIMITS.max_urls_per_extract]
        if len(req.urls) > DEFAULT_LIMITS.max_urls_per_extract:
            logger.warning(f"URL limit exceeded: {len(req.urls)} > {DEFAULT_LIMITS.max_urls_per_extract}")

        # Pre-validate all URLs for SSRF protection
        validated_urls: List[str] = []
        for url in urls:
            validation = validate_url(url)
            if not validation.valid:
                logger.warning(f"URL blocked by SSRF protection: {url} - {validation.reason}")
                out.append(
                    ExtractResult(
                        url=url,
                        title="",
                        content=f"URL blocked: {validation.reason}",
                        content_type="error",
                        rights={"cache_ok": False, "display_ok": False},
                        provider_meta={"error": "ssrf_blocked", "reason": validation.reason},
                    )
                )
            else:
                validated_urls.append(url)

        # If no valid URLs, return early (don't touch the browser)
        if not validated_urls:
            return out

        self._stats["requests"] += 1
        await self._acquire_slot()
        self._in_flight += 1
        try:
            return out + await self._extract_with_slot(req, validated_urls)
        finally:
            self._in_flight -= 1
            self._slots.release()

    async def _extract_with_slot(self, req: ExtractRequestModel, validated_urls: List[str]) -> List[ExtractResult]:
        out: List[ExtractResult] = []

        # Extract options
        opts = req.options or type("Opts", (), {"timeout_ms": 15000, "headers": None, "cookies": None, "wait_until": None, "wait_for_selector": None, "wait_for_text": None, "wait_for_timeout_ms": None, "include_html": False, "format": "text"})()

        # Merge user headers over defaults (user headers take precedence)
        extra_headers = {**CONTEXT_HEADERS}
        if getattr(opts, "headers", None):
            extra_headers.update(opts.headers)

        # Determine context options with realistic User-Agent
        ctx_args: Dict[str, Any] = {
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "extra_http_headers": extra_headers,
        }
        if getattr(opts, "ignore_https_errors", False):
            ctx_args["ignore_https_errors"] = True

        # Egress proxy is per request (ContextVar override), so it is set on
        # the context rather than on the shared browser.
        from gateway.adapters.base import resolve_proxy
        proxy = resolve_proxy(
            getattr(self, "_proxy_url", None),
            getattr(self, "_use_proxy_default", False),
        )
        if proxy:
            ctx_args["proxy"] = {"server": proxy}
            logger.debug("Routing context through proxy %s", proxy)

        # Initialize logs early to prevent UnboundLocalError
        console_logs: List[Dict[str, Any]] = []
        network_errors: List[Dict[str, Any]] = []

        logger.debug("Starting extraction for %d URLs", len(validated_urls))
        try:
            slot = await self._checkout_browser()
        except ProviderError as e:
            logger.error("Browser launch failed: %s", e)
            return out + [ExtractResult(
                url=validated_urls[0],
                title="Initialization Error",
                content="",
                content_type="text/plain",
                provider_meta={"error": f"Browser launch failed: {e}"}
            )]

        context = None
        try:
            try:
                context = await slot.browser.new_context(**ctx_args)
                if getattr(opts, "cookies", None):
                    await context.add_cookies(opts.cookies)
                page = await context.new_page()
            except Exception as e:
                logger.error("Context/page creation failed: %r", e)
                return out + [ExtractResult(
                    url=validated_urls[0],
                    title="Context Error",
                    content="",
                    content_type="text/plain",
                    provider_meta={"error": f"Context creation failed: {e!r}"}
                )]

            for url in validated_urls:
                out.append(await self._extract_url(page, url, opts, console_logs, network_errors))
        finally:
            # Shield the cleanup: if this request is cancelled while closing,
            # the close still completes in the background instead of leaking
            # the context's renderer process.
            release = asyncio.ensure_future(self._release(slot, context))
            self._background.add(release)
            release.add_done_callback(self._background.discard)
            await asyncio.shield(release)
        return out

    async def _extract_url(self, page: Any, url: str, opts: Any, console_logs: list, network_errors: list) -> ExtractResult:
        # Prepare meta containers for this specific page run
        current_meta: Dict[str, Any] = {"raw": {"rendered": True}}
        if getattr(opts, "include_console_logs", False):
            current_meta["console_logs"] = list(console_logs)
        if getattr(opts, "include_network_errors", False):
            current_meta["network_errors"] = list(network_errors)

        try:
            to = getattr(opts, "timeout_ms", 15000) or 15000
        except Exception:
            to = 15000

        wait_until = getattr(opts, "wait_until", None) or "load"
        if self._is_homepage_dashboard(url):
            wait_until = "domcontentloaded"
            to = max(10000, min(to, 15000))
            logger.debug(
                "Homepage dashboard detected; overriding navigation to wait_until=%s, timeout=%s",
                wait_until, to,
            )

        # Hard ceiling for the whole URL: navigation, the optional selector and
        # text waits (each bounded by `to`), the fixed sleep, and up to 30s for
        # content reads. Nothing may hold a concurrency slot past this.
        wait_ms = getattr(opts, "wait_for_timeout_ms", None) or 0
        data_ms = getattr(opts, "wait_for_data_ms", None) or 0
        deadline_s = (3 * to + wait_ms + data_ms) / 1000 + 30

        # The page's XHR and fetch requests in flight, for the wait for its data after load.
        pending: set = set()

        def track(request: Any) -> None:
            if request.resource_type in ("xhr", "fetch"):
                pending.add(request)

        # Plain functions: Playwright marks each handler with an attribute, which a built-in method (set.discard)
        # cannot take ("'builtin_function_or_method' object has no attribute '_pw_impl_instance_'").
        def done(request: Any) -> None:
            pending.discard(request)

        listeners = [("request", track), ("requestfinished", done), ("requestfailed", done)]
        if data_ms:
            for event, fn in listeners:
                page.on(event, fn)

        deadline = asyncio.timeout(deadline_s)
        try:
            async with deadline:
                logger.debug("Navigating to %s (timeout=%s, wait_until=%s)", url, to, wait_until)
                nav_resp = await page.goto(url, timeout=to, wait_until=wait_until)
                # Record the document's HTTP status and final URL: without them a
                # rendered 404 page is indistinguishable from content (v2 reads these;
                # v1 output is unchanged apart from the extra meta fields).
                current_meta["raw"]["status"] = nav_resp.status if nav_resp is not None else None
                current_meta["raw"]["final_url"] = page.url
                logger.debug("Navigation complete: %s", url)

                # Post-load waits
                if getattr(opts, "wait_for_selector", None):
                    logger.debug("Waiting for selector: %s", opts.wait_for_selector)
                    await page.wait_for_selector(opts.wait_for_selector, timeout=to)

                # Playwright doesn't have wait_for_text, implement via locator
                text_regex = getattr(opts, "wait_for_text", None)
                if text_regex:
                    try:
                        logger.debug("Waiting for text regex: %s", text_regex)
                        await page.get_by_text(re.compile(text_regex)).first.wait_for(timeout=to)
                    except Exception as e:
                        logger.warning("Wait for text failed on %s: %r", url, e)

                if wait_ms:
                    logger.debug("Sleeping %sms", wait_ms)
                    await page.wait_for_timeout(wait_ms)

                # A script-built page fills itself in after load from its own requests (one shop's product page
                # asks its API for the product about a second in): read it once they have settled, or at the cap.
                if data_ms:
                    settled, waited = await wait_for_data(pending, data_ms)
                    current_meta["raw"]["data_settled"] = settled
                    current_meta["raw"]["data_wait_ms"] = waited

                # Determine output format
                output_format = getattr(opts, "format", "text") or "text"

                # Extract content
                logger.debug("Extracting content from %s", url)
                title = await page.title()
                html = await page.content()

                # Convert based on format
                if output_format == "markdown":
                    # Use ContentExtractor for markdown conversion
                    content = self.extractor.html_to_markdown(html)
                    content_type = "text/markdown"
                    logger.debug("Converted to markdown (%d chars)", len(content))
                else:
                    # Plain text extraction
                    content = await page.inner_text("body")
                    content_type = "text/plain"

            logger.debug("Extraction done for %s. Title: %s", url, title)

            # Optional: include HTML in meta
            if getattr(opts, "include_html", False):
                current_meta["html"] = html

            # Update logs
            if getattr(opts, "include_console_logs", False):
                current_meta["console_logs"] = list(console_logs)
            if getattr(opts, "include_network_errors", False):
                current_meta["network_errors"] = list(network_errors)

            return ExtractResult(
                url=url,
                title=title,
                content=content,
                content_type=content_type,
                rights={"cache_ok": False, "display_ok": True, "tos_version": "headless-1.1"},
                provider_meta=current_meta,
            )
        except Exception as e:
            # asyncio.timeout raises the builtin TimeoutError; Playwright's own
            # TimeoutError is a different class, so only an expired deadline
            # counts as one.
            if isinstance(e, TimeoutError) and deadline.expired():
                self._stats["url_deadline_exceeded"] += 1
                logger.warning("URL deadline (%.0fs) exceeded for %s", deadline_s, url)
                current_meta["error"] = f"deadline_exceeded after {deadline_s:.0f}s"
            else:
                logger.warning("URL processing failed for %s: %r", url, e)
                current_meta["error"] = str(e)
        finally:
            if data_ms:
                for event, fn in listeners:
                    try:
                        page.remove_listener(event, fn)
                    except Exception as e:  # the page may be gone; its listeners went with it
                        logger.debug("remove_listener(%s) failed: %r", event, e)
        return ExtractResult(
            url=url,
            title="Error",
            content="",
            content_type="text/plain",
            rights={"cache_ok": False, "display_ok": False},
            provider_meta=current_meta,
        )
