"""The caller's provider key: forwarded on every model call a v2 request or job causes, never logged or stored, the
billing label in responses and health, jobs holding it in memory only and pausing without it, and the client
library sending it."""
import asyncio
import json
import logging
import sqlite3
import time

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from gateway.v2 import jobs, ops
from gateway.v2.llm import LLMClient, key_label, llm_ledger, llm_provider_key
from gateway.v2.settings import reset_settings
from search_gateway_client import SearchGateway
from v2_support import ARTICLE, H, LLMResult, env  # noqa: F401

KEY = "caller-provider-key"
LABEL = key_label(KEY)
SCHEMA = {"type": "object", "properties": {"amount": {"type": "number"}}}
ANSWER = {"amount": {"value": 40000000, "quote": "a $40 million technology bond"}}


@pytest.fixture
def keyed(env):
    """The fake model records the provider key each call was made under, and bills its ledger as the real one does."""
    seen = []

    async def chat_structured(model, messages, schema, *, name, purpose, max_output_tokens=4000, thinking=None):
        seen.append(llm_provider_key.get())
        ledger = llm_ledger.get()
        if ledger is not None:
            ledger.add(purpose, 0.001, True)
        return LLMResult(True, ANSWER)

    env["llm"].chat_structured = chat_structured
    return {**env, "seen": seen}


def test_key_label_names_the_key_without_revealing_it():
    assert LABEL.startswith("caller:") and len(LABEL) == len("caller:") + 10 and KEY not in LABEL
    assert key_label(None) == key_label("") == "gateway"
    assert key_label(KEY + "x") != LABEL


def test_model_calls_forward_the_callers_key_and_log_only_its_label(monkeypatch, caplog):
    monkeypatch.setenv("V2_LLM_ENABLED", "true")
    monkeypatch.setenv("GENERATIVE_GATEWAY_URL", "http://gg.test")
    reset_settings()
    client = LLMClient()
    answer = {"output": {"content": json.dumps({"ok": True})}, "usd_estimate": 0.0002}

    async def call():
        with ops.request_scope(None, "app-a") as ledger:
            res = await client.chat_structured("m", [{"role": "user", "content": "x"}], {"type": "object"}, name="n",
                                               purpose="fields")
        await client.aclose()
        return res, ledger

    with respx.mock(assert_all_called=True) as mock, caplog.at_level(logging.INFO, logger="gateway.v2.llm"):
        route = mock.post("http://gg.test/v1/chat").mock(return_value=httpx.Response(200, json=answer))
        with ops.provider_key_scope(KEY):
            res, ledger = asyncio.run(call())
        sent = route.calls.last.request.headers
        assert res.ok and sent["X-Provider-Api-Key"] == KEY and sent["X-Project-Id"] == "search-gateway:app-a"
        assert ledger.billed_to == LABEL and ops.cost_of(ops.CallTrace(), ledger)["llm_billed_to"] == LABEL
        res, ledger = asyncio.run(call())
        assert "X-Provider-Api-Key" not in route.calls.last.request.headers and ledger.billed_to == "gateway"
    logged = " ".join(json.dumps(getattr(r, "extra_fields", {})) + r.getMessage() for r in caplog.records)
    assert LABEL in logged and KEY not in logged
    assert "llm_billed_to" not in ops.cost_of(ops.CallTrace(), ops.LLMLedger())   # no model call, no billing line
    reset_settings()


def test_extract_bills_the_callers_key_and_health_reports_it(keyed):
    url = "https://news.example.com/bond"
    keyed["fetcher"].pages[url] = (200, ARTICLE)
    client = keyed["client"]
    r = client.post("/v2/extract", headers={**H, "X-Provider-Api-Key": KEY}, json={"urls": [url], "schema": SCHEMA})
    assert r.status_code == 200, r.text
    assert keyed["seen"] == [KEY] and r.json()["cost"]["llm_billed_to"] == LABEL
    assert r.json()["items"][0]["data"]["values"] == {"amount": 40000000}

    other = "https://news.example.com/levy"
    keyed["fetcher"].pages[other] = (200, ARTICLE)
    r = client.post("/v2/extract", headers=H, json={"urls": [other], "schema": SCHEMA})
    assert keyed["seen"] == [KEY, None] and r.json()["cost"]["llm_billed_to"] == "gateway"

    assert client.get("/v2/health", headers={**H, "X-Provider-Api-Key": KEY}).json()["client"]["model_billing"] == LABEL
    assert client.get("/v2/health", headers=H).json()["client"]["model_billing"] == "gateway"
    bad = client.post("/v2/extract", headers={**H, "X-Provider-Api-Key": "two words"}, json={"urls": [url]})
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "invalid_provider_key"


def test_library_sends_the_key_without_showing_it(keyed):
    url = "https://news.example.com/library"
    keyed["fetcher"].pages[url] = (200, ARTICLE)
    gw = SearchGateway("v2-test", base_url="http://testserver", http=keyed["client"], provider_api_key=KEY)
    body = gw.extract(url, schema=SCHEMA)
    assert keyed["seen"] == [KEY] and body["cost"]["llm_billed_to"] == LABEL
    assert KEY not in repr(gw.config) and gw.health()["client"]["model_billing"] == LABEL


def test_job_bills_the_callers_key_and_never_stores_it(keyed, monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "POLL_S", 0.05)
    urls = [f"https://news.example.com/k{i}" for i in range(3)]
    for u in urls:
        keyed["fetcher"].pages[u] = (200, ARTICLE)
    with TestClient(keyed["client"].app) as client:
        r = client.post("/v2/jobs", headers={**H, "X-Provider-Api-Key": KEY},
                        json={"kind": "extract", "urls": urls, "params": {"schema": SCHEMA}})
        assert r.status_code == 202, r.text
        job = r.json()["job"]
        assert job["model_billing"] == LABEL
        for _ in range(100):
            view = client.get(f"/v2/jobs/{job['id']}", params={"wait_s": 2}, headers=H).json()["job"]
            if view["status"] in jobs.FINAL:
                break
        assert view["status"] == "done" and keyed["seen"] == [KEY] * 3
        assert jobs.provider_key_for(job["id"]) is None          # dropped when the job ended
    raw = sqlite3.connect(jobs.db_path())
    dump = "\n".join(raw.iterdump())
    raw.close()
    assert KEY not in dump and LABEL in dump


def test_a_job_that_lost_the_callers_key_pauses_until_the_caller_sends_it(env, monkeypatch):
    monkeypatch.setattr(jobs, "POLL_S", 0.02)
    ran = []

    async def execute(job, items, request_id):
        ran.append(jobs.provider_key_for(job["id"]))
        return [jobs.ItemOutcome(idx, "done", 200, {"i": idx}) for idx, _, _ in items], 0.0, {"ok": len(items)}

    async def scenario():
        job = jobs.create("app", None, "search", None, {}, [{"query": "a"}], provider_key=KEY)
        jobs._KEYS.clear()                                       # a restart: memory gone, the job row kept
        runner = jobs.JobRunner(execute=execute, budget=lambda c: (None, None))
        runner.start()
        await asyncio.sleep(0.2)
        paused = jobs.get("app", job["id"])
        assert jobs.attach_key("app", KEY + "-other") == 0      # another key resumes nothing
        resumed = jobs.attach_key("app", KEY)
        runner.wake()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if jobs.get("app", job["id"])["status"] == "done":
                break
        await runner.stop()
        return paused, resumed, jobs.get("app", job["id"])

    paused, resumed, done = asyncio.run(scenario())
    assert paused["status"] == "paused" and paused["error"] == "provider_key_unavailable"
    assert paused["resume_at"] >= int(time.time()) + 3600 and resumed == 1
    assert done["status"] == "done" and ran == [KEY] and "error" not in done
