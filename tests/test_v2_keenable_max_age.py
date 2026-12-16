"""Keenable's copy honours the caller's max_age_s (POST /v1/fetch ``retrieval.max_age_hours``).

One client reads a public registry listing weekly with max_age_s 302400 (84 h); both of the gateway's own
tiers are blocked (403) and Keenable answered with an indexed copy of any age, which the item could not tell from a
fresh one (2026-12-08). The index tier now sends the caller's bound, falls back to the any-age copy only when the
bounded read fails, never reads the page live twice, and states the bound as ``cache.age_max_s``.
"""
import asyncio
import json

import httpx
import pytest
import respx

from gateway.adapters.base import ProviderError
from gateway.adapters.keenable import KeenableAdapter, KeenablePageError
from gateway.models.models import ExtractRequestModel
from gateway.rate_limit.breaker import CircuitBreaker
from gateway.v2.extract import keenable_max_age_hours
from gateway.v2.providers import CallTrace, V2Context, call_provider
from v2_support import CHALLENGE, LONG_MD, H, FakeBrowser, FakeKeenable, _extract, env  # noqa: F401

URL = "https://fcc.example.com/FCC-ID/2AXFV"
FETCH = "https://api.keenable.ai/v1/fetch"


def copy(sku, stale=None, content=LONG_MD):
    """Keenable's answer for one page: the content and how it was billed (``fetch`` or ``fetch.live``)."""
    out = {"content": content, "usage": {"sku": sku, "amount": 1, "credits": 1, "paid": False}}
    if stale is not None:
        out["stale"] = stale
    return out


def page_error(status, code):
    return KeenablePageError(status, f"keenable fetch error: {code}", provider="keenable")


def blocked(env, *, browser=False):
    env["fetcher"].pages[URL] = (403, CHALLENGE)
    if browser:
        env["fakes"]["headless_playwright"] = FakeBrowser(CHALLENGE, status=403)


def keenable_attempts(item):
    return [{k: a.get(k) for k in ("tier", "max_age_hours", "read", "stale", "outcome") if k in a}
            for a in item["attempts"] if a["tier"].startswith("keenable")]


# ------------------------------------------------------------------ the bound


def test_max_age_s_becomes_whole_hours_rounded_up():
    assert keenable_max_age_hours(None) is None         # no bound asked: any usable indexed copy
    assert keenable_max_age_hours(0) == 0               # a live read
    assert [keenable_max_age_hours(s) for s in (1, 3600, 3601, 302400)] == [1, 1, 2, 84]
    assert keenable_max_age_hours(10 ** 9) == 720       # Keenable's largest bound


# ------------------------------------------------------------------ the index tier


def test_bounded_read_served_live_states_its_bound(env):
    # That client's request: render always, no paid fallback, 84 h. Browser and static are blocked.
    blocked(env, browser=True)
    kee = FakeKeenable(answers={84: copy("fetch.live", stale=False)})
    env["fakes"]["keenable"] = kee
    item = _extract(env, [URL], mode="full", render="always", paid_fallback=False, max_age_s=302400)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index", item
    assert item["cache"] == {"hit": False, "age_s": 0, "age_max_s": 302400}
    assert [a["tier"] for a in item["attempts"]] == ["browser", "static", "keenable_index"]
    assert keenable_attempts(item) == [{"tier": "keenable_index", "max_age_hours": 84, "read": "live", "outcome": "ok"}]
    assert kee.fetches == [(URL, 84)]


def test_indexed_copy_within_the_bound_has_no_known_age(env):
    blocked(env)
    env["fakes"]["keenable"] = FakeKeenable(answers={6: copy("fetch", stale=False)})
    item = _extract(env, [URL], max_age_s=21600, paid_fallback=False)["items"][0]
    assert item["tier"] == "keenable_index" and item["cache"] == {"hit": False, "age_s": None, "age_max_s": 21600}
    assert keenable_attempts(item) == [{"tier": "keenable_index", "max_age_hours": 6, "read": "index", "outcome": "ok"}]


def test_stale_copy_is_served_without_a_bound_and_without_another_read(env):
    # Keenable's fresh read failed and it returned its older copy itself (wanee.org at 1 h, 2026-12-08).
    blocked(env)
    kee = FakeKeenable(answers={1: copy("fetch", stale=True)})
    env["fakes"]["keenable"] = kee
    item = _extract(env, [URL], max_age_s=3600, paid_fallback=False)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index"
    assert item["cache"] == {"hit": False, "age_s": None}
    assert keenable_attempts(item) == [
        {"tier": "keenable_index", "max_age_hours": 1, "read": "index", "stale": True, "outcome": "ok"}]
    assert kee.fetches == [(URL, 1)]


@pytest.mark.parametrize("failure", [page_error(502, "target_unreachable"),
                                     ProviderError(504, "timed out after 30s", provider="keenable")])
def test_failed_or_stalled_bounded_read_falls_back_to_the_any_age_copy(env, failure):
    # A school site failed live at a 0 s bound; its indexed copy was there (2026-12-08).
    blocked(env)
    kee = FakeKeenable(answers={0: failure, -1: copy("fetch")})
    env["fakes"]["keenable"] = kee
    item = _extract(env, [URL], max_age_s=0, paid_fallback=False)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index"
    assert item["cache"] == {"hit": False, "age_s": None}       # the any-age copy states no bound
    assert keenable_attempts(item) == [
        {"tier": "keenable_index", "max_age_hours": 0, "outcome": "error"},
        {"tier": "keenable_index", "max_age_hours": -1, "read": "index", "outcome": "ok"}]
    assert kee.fetches == [(URL, 0), (URL, -1)]                 # never a second live read


def test_thin_live_copy_falls_back_to_the_any_age_copy(env):
    blocked(env)
    kee = FakeKeenable(answers={1: copy("fetch.live", stale=False, content="Just a moment"), -1: copy("fetch")})
    env["fakes"]["keenable"] = kee
    item = _extract(env, [URL], max_age_s=3600, paid_fallback=False)["items"][0]
    assert item["status"] == "ok" and item["cache"] == {"hit": False, "age_s": None}
    assert kee.fetches == [(URL, 1), (URL, -1)]


def test_thin_indexed_copy_within_the_bound_goes_to_the_live_tier(env):
    # The indexed copy is the latest one Keenable holds: asking for it again would return it again.
    blocked(env)
    kee = FakeKeenable(answers={1: copy("fetch", stale=False, content="Just a moment"), 0: copy("fetch.live")})
    env["fakes"]["keenable"] = kee
    item = _extract(env, [URL], max_age_s=3600, paid_fallback=False)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_live"
    assert item["cache"] == {"hit": False, "age_s": 0, "age_max_s": 3600}
    assert kee.fetches == [(URL, 1), (URL, 0)]


def test_no_second_live_read_when_every_keenable_read_fails(env):
    blocked(env, browser=True)
    kee = FakeKeenable(answers={0: page_error(403, "target_blocked"), -1: page_error(404, "not_stored")})
    env["fakes"]["keenable"] = kee
    item = _extract(env, [URL], max_age_s=0, paid_fallback=False)["items"][0]
    assert item["status"] == "blocked"
    assert [a["tier"] for a in item["attempts"]] == ["static", "keenable_index", "keenable_index", "browser"]
    assert kee.fetches == [(URL, 0), (URL, -1)]


def test_refused_bounded_read_does_not_fall_back(env):
    # Out of credits: no page was read, and the index-only read would be refused the same way.
    blocked(env)
    kee = FakeKeenable(answers={1: ProviderError(402, "insufficient_credits", provider="keenable")})
    env["fakes"]["keenable"] = kee
    _extract(env, [URL], max_age_s=3600, paid_fallback=False)
    assert kee.fetches == [(URL, 1)]


def test_without_max_age_s_the_reads_are_unchanged(env):
    blocked(env)
    kee = FakeKeenable()
    env["fakes"]["keenable"] = kee
    item = _extract(env, [URL], paid_fallback=False)["items"][0]
    assert kee.fetches == [(URL, None), (URL, 0)]     # Keenable's choice of copy, then its live fetch
    assert "max_age_hours" not in item["attempts"][1]
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    item = _extract(env, [URL], paid_fallback=False)["items"][0]
    assert item["tier"] == "keenable_index" and item["cache"] == {"hit": False, "age_s": None}


def test_unreachable_host_honours_the_bound_too(env):
    env["fetcher"].pages[URL] = ("CertificateVerifyError: Failed to perform, curl: (60) SSL: no alternative "
                                 "certificate subject name matches")
    kee = FakeKeenable(answers={2: page_error(502, "target_unreachable"), -1: copy("fetch")})
    env["fakes"]["keenable"] = kee
    item = _extract(env, [URL], max_age_s=3601)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index" and "age_max_s" not in item["cache"]
    assert kee.fetches == [(URL, 2), (URL, -1)]


def test_monitor_items_carry_the_bound(env):
    blocked(env)
    env["fakes"]["keenable"] = FakeKeenable(answers={84: copy("fetch.live", stale=False)})
    r = env["client"].post("/v2/monitor", headers=H, json={"urls": [URL], "max_age_s": 302400, "paid_fallback": False})
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert item["tier"] == "keenable_index" and item["cache"] == {"hit": False, "age_s": 0, "age_max_s": 302400}


# ------------------------------------------------------------------ the adapter


def _adapter():
    adp = KeenableAdapter(api_key="k")
    adp.config.base_backoff, adp.MIN_INTERVAL_S = 0, 0
    return adp


def _page(**kw):
    return {"url": URL, "title": "Grantee", "content": LONG_MD, "description": "", "image": None, "favicon": None, **kw}


def test_adapter_posts_the_bound_and_returns_usage_and_stale():
    adp = _adapter()
    with respx.mock() as mock:
        route = mock.post(FETCH).mock(return_value=httpx.Response(200, json={"results": [
            _page(stale=False, usage={"sku": "fetch.live", "amount": 1, "credits": 1, "paid": False})]}))
        got = asyncio.run(adp.fetch(URL, max_age_hours=84))
        assert got["usage"]["sku"] == "fetch.live" and got["stale"] is False and got["content"] == LONG_MD
        asyncio.run(adp.fetch(URL, live=True))
        asyncio.run(adp.fetch(URL))
        bodies = [json.loads(c.request.content) for c in route.calls]
    assert bodies == [
        {"urls": [URL], "content": {"max_chars": 50000}, "retrieval": {"max_age_hours": 84}},
        {"urls": [URL], "content": {"max_chars": 50000}, "retrieval": {"max_age_hours": 0}},
        {"urls": [URL], "content": {"max_chars": 50000}}]


@pytest.mark.parametrize("response,status,page_level", [
    # A page Keenable could not read comes back inside a 200 ...
    (httpx.Response(200, json={"results": [{"url": URL, "error": {
        "status": 502, "code": "target_unreachable", "type": "target_error", "message": "DNS"}}]}), 502, True),
    (httpx.Response(200, json={"results": [{"url": URL, "error": {
        "status": 404, "code": "not_stored", "message": "no indexed copy"}}]}), 404, True),
    # ... or, for a one-URL call failing with a 400 to 403, as the call's own status.
    (httpx.Response(403, json={"code": "target_blocked", "message": "bot check"}), 403, True),
    # Keenable's own trouble, the key and the balance are not about the page.
    (httpx.Response(200, json={"results": [{"url": URL, "error": {
        "status": 500, "code": "fetcher_unavailable", "message": "fetcher down"}}]}), 500, False),
    (httpx.Response(402, json={"code": "insufficient_credits", "message": "top up"}), 402, False),
    (httpx.Response(401, json={"code": "invalid_api_key", "message": "bad key"}), 401, False),
])
def test_adapter_marks_page_errors(response, status, page_level):
    adp = _adapter()
    with respx.mock() as mock:
        mock.post(FETCH).mock(return_value=response)
        with pytest.raises(ProviderError) as e:
            asyncio.run(adp.fetch(URL, max_age_hours=1))
    assert e.value.status_code == status
    assert getattr(e.value, "request_level", False) is page_level


def test_v1_extract_still_reads_the_index_then_live():
    adp = _adapter()
    with respx.mock() as mock:
        route = mock.post(FETCH).mock(side_effect=[
            httpx.Response(200, json={"results": [_page(content="")]}),
            httpx.Response(200, json={"results": [_page()]})])
        out = asyncio.run(adp.extract(ExtractRequestModel(provider="keenable", urls=[URL])))
        bodies = [json.loads(c.request.content) for c in route.calls]
    assert out[0].content == LONG_MD and out[0].content_type == "text/markdown"
    assert [b.get("retrieval") for b in bodies] == [None, {"max_age_hours": 0}]


# ------------------------------------------------------------------ the circuit breaker


class _Catalog:
    def get_providers(self):
        return {}


class _Quotas:
    def check(self, *args):
        return None


class _Limiter:
    def check(self, client_id, pname):
        return True, None, None


class _Registry:
    def get(self, name):
        return object()


def _ctx(breaker):
    return V2Context(catalog=_Catalog(), overrides=None, registry=_Registry(), quotas=_Quotas(), limiter=_Limiter(),
                     breaker=breaker, maybe_idempotent=None, save_idempotency=None)


def _fail_five_times(exc):
    breaker = CircuitBreaker(failure_threshold=5, cooldown_sec=30)
    ctx = _ctx(breaker)

    async def raise_it(adp):
        raise exc

    async def run():
        for _ in range(5):
            out = await call_provider(ctx, "keenable", "extract:web", "c", "r", CallTrace(), raise_it)
            assert not out.ok
    asyncio.run(run())
    return breaker.allow("keenable")


@pytest.mark.parametrize("exc", [page_error(502, "target_unreachable"), page_error(504, "target_timeout"),
                                 page_error(403, "target_blocked"), page_error(422, "content_not_extracted")])
def test_page_errors_never_open_keenables_circuit(exc):
    assert _fail_five_times(exc) is True


@pytest.mark.parametrize("exc", [
    ProviderError(503, "Request failed after 3 attempts: ConnectError", provider="keenable"),   # transport
    ProviderError(504, "timed out after 30s", provider="keenable"),                             # timeout
    ProviderError(500, "keenable fetch error: fetcher_unavailable", provider="keenable"),       # 5xx
    ProviderError(401, "keenable fetch error: invalid_api_key", provider="keenable"),
    ProviderError(402, "keenable fetch error: insufficient_credits", provider="keenable"),
    ProviderError(429, "keenable fetch error: rate_limit_per_second", provider="keenable"),
])
def test_keenables_own_failures_still_open_its_circuit(exc):
    assert _fail_five_times(exc) is False
