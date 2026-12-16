"""The v2 client library (clients/python), run against the real app with v2's upstreams faked, plus its retry policy
against scripted responses."""
import asyncio
import hashlib
import hmac
import json

import httpx
import pytest

from gateway.security import auth
from search_gateway_client import (AsyncSearchGateway, BudgetExceeded, InvalidRequest, RateLimited, SearchGateway,
                                   ServerError, UnanswerableQuery)
from search_gateway_client import _core
from v2_support import ARTICLE, FakeKeenable, env  # noqa: F401


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(_core.random, "uniform", lambda a, b: 0.0)
    monkeypatch.setattr("search_gateway_client.client.time.sleep", lambda s: slept.append(s))
    return slept


def _client(env, **kw):
    return SearchGateway("v2-client-test", base_url="http://testserver", http=env["client"], **kw)


def test_app_defaults_reach_the_gateway_and_calls_override_them(env):
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A", "s")])
    seen = []
    real = env["llm"].decide

    async def spy(model, state, questions, *, purpose):
        seen.append(state)
        return await real(model, state, questions, purpose=purpose)

    env["llm"].decide = spy
    gw = _client(env, purpose="Tracks school bond elections.")
    body = gw.search("Springfield bond results")
    assert body["provider"] == "keenable" and "Tracks school bond elections." in seen[0]
    gw.search("Springfield bond results", purpose="Something else.")
    assert "Something else." in seen[1]


def test_extract_splits_large_url_lists_and_merges_in_order(env):
    urls = [f"https://news.example.com/a{i}" for i in range(45)]
    for u in urls:
        env["fetcher"].pages[u] = (200, ARTICLE)
    # One request at a time: TestClient runs each request on its own thread, unlike the server's single event loop,
    # and the gateway's SQLite connection is not shared across threads. The async test covers concurrent chunks.
    gw = _client(env, max_age_s=3600, max_concurrency=1)
    body = gw.extract(urls, mode="article")
    assert [it["url"] for it in body["items"]] == urls
    assert body["count"] == 45 and len(body["request_ids"]) == 3
    assert body["summary"]["ok"] == 45 and body["summary"]["cache_hits"] == 0
    again = gw.extract(urls[:5])
    assert again["summary"]["cache_hits"] == 5  # the client's max_age_s default reached the gateway


def test_unanswerable_query_raises_with_route(env):
    env["llm"].intent = "unanswerable"
    env["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A", "s")])
    with pytest.raises(UnanswerableQuery) as exc:
        _client(env).search("What is the scope of the Phase 1 expansion?")
    assert exc.value.status == 422 and exc.value.route["intent"] == "unanswerable" and exc.value.request_id
    assert _client(env).search("What is the scope?", force=True)["success"]


def test_hmac_signature_is_accepted(env, monkeypatch):
    monkeypatch.setitem(auth.HMAC_SECRETS, "v2-client-test", "s3cret")
    env["fetcher"].pages["https://news.example.com/x"] = (200, ARTICLE)
    assert _client(env, hmac_secret="s3cret").extract("https://news.example.com/x")["items"][0]["status"] == "ok"
    with pytest.raises(Exception) as exc:
        _client(env, hmac_secret="wrong").extract("https://news.example.com/x")
    assert getattr(exc.value, "status", None) == 401


def test_async_client_runs_chunks_concurrently(env):
    urls = [f"https://news.example.com/b{i}" for i in range(30)]
    for u in urls:
        env["fetcher"].pages[u] = (200, ARTICLE)

    async def run():
        transport = httpx.ASGITransport(app=env["client"].app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            gw = AsyncSearchGateway("v2-client-test", base_url="http://testserver", http=http, max_concurrency=2)
            return await gw.extract(urls)

    body = asyncio.run(run())
    assert [it["url"] for it in body["items"]] == urls and body["summary"]["ok"] == 30
    assert len(body["request_ids"]) == 2


# ------------------------------------------------------------------ retry policy (scripted responses)

class Script:
    """An httpx transport answering from a list of (status, json, headers)."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body, headers = self.responses.pop(0)
        return httpx.Response(status, json=body, headers=headers)


def _scripted(*responses, **kw):
    script = Script(*responses)
    http = httpx.Client(transport=httpx.MockTransport(script))
    return SearchGateway("c", base_url="http://gw", http=http, **kw), script


def test_retries_503_then_succeeds_with_one_idempotency_key(no_sleep):
    gw, script = _scripted((503, {"detail": "busy"}, {}), (502, {"error": {"code": "all_providers_failed"}}, {}),
                           (200, {"success": True}, {"X-Request-Id": "r1"}))
    assert gw.search("q") == {"success": True}
    keys = {r.headers["Idempotency-Key"] for r in script.requests}
    assert len(script.requests) == 3 and len(keys) == 1
    assert no_sleep == [0.5, 1.0]  # equal-jitter backoff with the jitter pinned to zero


def test_retry_after_is_honoured_and_long_waits_raise(no_sleep):
    gw, _ = _scripted((429, {"detail": "rate"}, {"Retry-After": "3"}), (200, {"ok": 1}, {}))
    assert gw.search("q") == {"ok": 1} and no_sleep == [3.0]
    gw, script = _scripted((429, {"error": {"code": "providers_rate_limited"}}, {"Retry-After": "86400"}))
    with pytest.raises(RateLimited) as exc:
        gw.search("q")
    assert exc.value.retry_after == 86400 and len(script.requests) == 1


def test_budget_exceeded_is_not_retried(no_sleep):
    gw, script = _scripted((429, {"detail": "budget_exceeded"}, {"X-Budget-Reset-At": "2026-10-25T00:00:00Z"}))
    with pytest.raises(BudgetExceeded) as exc:
        gw.search("q")
    assert exc.value.reset_at == "2026-10-25T00:00:00Z" and len(script.requests) == 1 and no_sleep == []


def test_client_errors_are_not_retried_and_retries_run_out(no_sleep):
    gw, script = _scripted((400, {"detail": {"code": "invalid_providers", "message": "nope"}}, {}))
    with pytest.raises(InvalidRequest) as exc:
        gw.search("q")
    assert exc.value.code == "invalid_providers" and len(script.requests) == 1
    gw, script = _scripted(*[(503, {"detail": "down"}, {})] * 3, max_retries=2)
    with pytest.raises(ServerError):
        gw.search("q")
    assert len(script.requests) == 3


def test_signature_covers_the_exact_body():
    gw, script = _scripted((200, {}, {}), hmac_secret="k", api_key="key1", project_id="p")
    gw.extract("https://a.org", max_age_s=60)
    req = script.requests[0]
    assert req.headers["X-Signature"] == hmac.new(b"k", req.content, hashlib.sha256).hexdigest()
    assert req.headers["X-Api-Key"] == "key1" and req.headers["X-Project-Id"] == "p"
    assert json.loads(req.content) == {"max_age_s": 60, "urls": ["https://a.org"]}


def test_discover_and_streams_through_the_client(env):
    html = ("<html><body><main><ul>" + "".join(
        f"<li><h3><a href='/news/story-number-{i}-about-the-board'>Story number {i} about the school board vote</a>"
        f"</h3></li>" for i in range(6)) + "</ul></main></body></html>")
    env["fetcher"].pages["https://dist.example.org/news"] = (200, html)
    gw = _client(env, max_age_s=600)
    first = gw.discover("https://dist.example.org/news", stream="dist/news")
    assert first["count"] == 6 and first["stream"]["new"] == 6
    again = gw.discover("https://dist.example.org/news", stream="dist/news", since=first["stream"]["cursor"],
                        only_new=True)
    assert again["count"] == 0
    assert gw.streams()["streams"][0]["name"] == "dist/news"
    assert gw.delete_stream("dist/news")["items"] == 6


def test_gateway_serves_the_library_as_an_installable_archive(env):
    import io
    import tarfile
    from search_gateway_client import __version__
    r = env["client"].get("/v2/client/python/search_gateway_client.tar.gz")
    assert r.status_code == 200 and r.headers["X-Client-Version"] == __version__
    names = tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz").getnames()
    top = f"search_gateway_client-{__version__}"
    assert f"{top}/pyproject.toml" in names and f"{top}/search_gateway_client/client.py" in names
    assert not any("__pycache__" in n or "/releases/" in n for n in names)
    # The versioned URL is the same bytes, and a version the gateway does not have is a 404 naming the current one.
    versioned = env["client"].get(f"/v2/client/python/search_gateway_client-{__version__}.tar.gz")
    assert versioned.status_code == 200 and versioned.content == r.content
    missing = env["client"].get("/v2/client/python/search_gateway_client-0.0.1.tar.gz")
    assert missing.status_code == 404 and __version__ in str(missing.json())
    assert env["client"].get("/v2/client/python/search_gateway_client-x.tar.gz").status_code == 404


def test_the_current_version_is_released_and_matches_its_source():
    # A version is one set of bytes: apps lock the archive's hash. When this fails, the client changed without a
    # version bump (bump clients/python/search_gateway_client/_version.py), or the release archive was not written
    # (python scripts/release_client.py) and committed.
    from gateway.v2 import client_dist
    version, built = client_dist.build()
    release = client_dist.releases().get(version)
    assert release is not None, f"no release archive for {version}: run python scripts/release_client.py"
    assert release.read_bytes() == built, f"clients/python changed since {version} was released: bump the version"


def test_library_archives_are_the_same_bytes_from_any_checkout(tmp_path):
    import shutil
    from gateway.v2 import client_dist
    lf = tmp_path / "lf"
    shutil.copytree(client_dist.client_root(), lf, ignore=shutil.ignore_patterns("__pycache__", "releases"))
    crlf = tmp_path / "crlf"
    shutil.copytree(lf, crlf)
    for path in crlf.rglob("*.py"):
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert client_dist.build(lf) == client_dist.build(lf) == client_dist.build(crlf)


def test_defaults_validation():
    with pytest.raises(ValueError):
        SearchGateway("c", defaults={"nope": {}})
