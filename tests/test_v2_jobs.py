"""v2 background jobs: submission and validation, batches through the endpoint code, results paging, retries,
fairness, budgets, cancel and delete, restart recovery, deadlines and expiry, and the client library's job path."""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from gateway.storage import storage
from gateway.v2 import jobs
from gateway.v2.settings import reset_settings
from search_gateway_client import SearchGateway
from v2_support import ARTICLE, H, NOT_FOUND, FakeKeenable, FakeSearch, ProviderErr, env  # noqa: F401


@pytest.fixture
def live(env, monkeypatch):
    """The app with its lifespan running, so the job runner works on the same event loop as the requests."""
    monkeypatch.setenv("V2_JOBS_BATCH_URLS", "2")
    monkeypatch.setenv("V2_JOBS_WORKERS", "2")
    reset_settings()
    monkeypatch.setattr(jobs, "RETRY_DELAYS_S", (0, 0, 0))
    monkeypatch.setattr(jobs, "POLL_S", 0.05)
    with TestClient(env["client"].app) as client:
        yield {**env, "client": client}


def wait_done(client, job_id, headers=H):
    for _ in range(60):
        r = client.get(f"/v2/jobs/{job_id}", params={"wait_s": 5}, headers=headers)
        assert r.status_code == 200, r.text
        if r.json()["job"]["status"] in jobs.FINAL:
            return r.json()["job"]
    raise AssertionError("job did not finish")


def all_results(client, job_id, limit=2):
    out, offset = [], 0
    while offset is not None:
        page = client.get(f"/v2/jobs/{job_id}/results", params={"offset": offset, "limit": limit}, headers=H).json()
        out += page["items"]
        offset = page["next_offset"]
    return out


# ------------------------------------------------------------------ endpoints

def test_extract_job_runs_in_batches_and_pages_results(live):
    urls = [f"https://news.example.com/j{i}" for i in range(5)]
    for u in urls[:4]:
        live["fetcher"].pages[u] = (200, ARTICLE)
    live["fetcher"].pages[urls[4]] = (404, NOT_FOUND)
    r = live["client"].post("/v2/jobs", headers=H, json={"kind": "extract", "urls": urls, "label": "nightly",
                                                         "params": {"mode": "article", "max_chars": 300}})
    assert r.status_code == 202, r.text
    job = r.json()["job"]
    assert job["status"] in ("queued", "running") and job["total"] == 5 and job["label"] == "nightly"
    assert job["params"] == {"mode": "article", "max_chars": 300}

    done = wait_done(live["client"], job["id"])
    assert done["status"] == "done" and done["done"] == 5 and done["pending"] == 0 and done["batches"] == 3
    assert done["summary"]["ok"] == 4 and done["summary"]["not_found"] == 1
    assert done["finished_at"] and done["expires_at"] == done["finished_at"] + 86400

    items = all_results(live["client"], job["id"])
    assert [it["index"] for it in items] == [0, 1, 2, 3, 4] and [it["input"] for it in items] == urls
    assert all(it["status"] == "done" for it in items)
    assert [it["result"]["status"] for it in items] == ["ok", "ok", "ok", "ok", "not_found"]
    assert items[0]["result"]["truncated"] is True and items[0]["result"]["content_mode"] == "article"

    rows = storage.db_conn.execute("SELECT action, request_id, response_meta FROM usage_events "
                                   "WHERE client_id='v2-test' ORDER BY id").fetchall()
    batch_rows = [r for r in rows if r[0] == "v2:extract"]
    assert sorted(r[1] for r in batch_rows) == [f"{job['id']}:{n}" for n in (1, 2, 3)]
    assert all(job["id"] in r[2] for r in batch_rows)
    assert [r[0] for r in rows].count("v2:jobs") == 1

    listed = live["client"].get("/v2/jobs", headers=H).json()["jobs"]
    assert [j["id"] for j in listed] == [job["id"]]
    assert live["client"].get(f"/v2/jobs/{job['id']}", headers={"X-Client-Id": "someone-else"}).status_code == 404


def test_monitor_job_and_idempotent_submission(live):
    urls = [f"https://shop.example.com/m{i}" for i in range(3)]
    for u in urls:
        live["fetcher"].pages[u] = (200, ARTICLE)
    body = {"kind": "monitor", "urls": urls, "params": {"max_age_s": 0}}
    first = live["client"].post("/v2/jobs", headers={**H, "Idempotency-Key": "k-1"}, json=body).json()["job"]
    replay = live["client"].post("/v2/jobs", headers={**H, "Idempotency-Key": "k-1"}, json=body)
    assert replay.status_code == 202 and replay.json()["job"]["id"] == first["id"] and replay.json()["idempotent_replay"]
    wait_done(live["client"], first["id"])
    assert {it["result"]["change"] for it in all_results(live["client"], first["id"])} == {"new"}
    second = live["client"].post("/v2/jobs", headers=H, json=body).json()["job"]
    done = wait_done(live["client"], second["id"])
    assert done["summary"]["changes"] == {"unchanged": 3}


def test_search_job_retries_transient_failures_and_keeps_final_ones(live):
    failed_once = set()

    class Flaky(FakeKeenable):
        async def search(self, req, **kw):
            if "Springfield" in req.query and req.query not in failed_once:
                failed_once.add(req.query)
                raise ProviderErr(503)
            return await super().search(req, **kw)

    live["fakes"]["keenable"] = Flaky([("https://a.org/1", "A", "s")])
    for name in ("brave", "tavily", "duckduckgo", "jina"):
        live["fakes"][name] = FakeSearch(name)
        live["fakes"][name].error = ProviderErr(500)
    requests = [{"query": "Springfield bond results", "kind": "web"}, {"query": "Keller ISD bond", "kind": "web"}]
    job = live["client"].post("/v2/jobs", headers=H, json={"kind": "search", "requests": requests,
                                                           "params": {"max_results": 5}}).json()["job"]
    done = wait_done(live["client"], job["id"])
    assert done["status"] == "done" and done["done"] == 2 and done["summary"]["ok"] == 2
    items = all_results(live["client"], job["id"])
    assert items[0]["attempts"] == 2 and items[1]["attempts"] == 1   # the first answer was a 502, retried
    assert items[0]["result"]["provider"] == "keenable" and items[0]["result"]["query"] == "Springfield bond results"

    live["llm"].intent = "unanswerable"
    job = live["client"].post("/v2/jobs", headers=H, json={"kind": "search", "requests": [
        {"query": "What is the scope of the Phase 1 expansion?"}]}).json()["job"]
    done = wait_done(live["client"], job["id"])
    item = all_results(live["client"], job["id"])[0]
    assert done["failed"] == 1 and item["status"] == "failed" and item["attempts"] == 1
    assert item["error"] == "unanswerable_query" and item["http_status"] == 422


def test_job_validation(live, monkeypatch):
    post = lambda body: live["client"].post("/v2/jobs", headers=H, json=body)  # noqa: E731
    assert post({"kind": "extract", "requests": [{"query": "x"}]}).status_code == 422
    assert post({"kind": "search", "urls": ["https://a.org/"]}).status_code == 422
    assert post({"kind": "extract", "urls": ["ftp://a.org/"]}).status_code == 422
    bad_schema = post({"kind": "extract", "urls": ["https://a.org/"], "params": {"schema": {"type": "string"}}})
    assert bad_schema.status_code == 422 and bad_schema.json()["detail"]["code"] == "invalid_job_request"
    bad_item = post({"kind": "search", "requests": [{"query": "fine"}, {"query": ""}]})
    assert bad_item.status_code == 422 and bad_item.json()["detail"]["index"] == 1
    monkeypatch.setenv("V2_JOBS_MAX_ITEMS", "2")
    reset_settings()
    too_many = post({"kind": "extract", "urls": ["https://a.org/1", "https://a.org/2", "https://a.org/3"]})
    assert too_many.status_code == 422 and too_many.json()["detail"]["code"] == "too_many_items"


def test_cancel_keeps_results_and_delete_removes_the_job(env, monkeypatch):
    # No runner here: the job stays queued, so cancel and delete are deterministic.
    monkeypatch.setattr(jobs.JobRunner, "start", lambda self: None)
    urls = [f"https://news.example.com/c{i}" for i in range(4)]
    job = env["client"].post("/v2/jobs", headers=H, json={"kind": "extract", "urls": urls}).json()["job"]
    batch_no, items = jobs.claim(job["id"], 2, int(time.time()))
    jobs.complete(job["id"], [jobs.ItemOutcome(items[0][0], "done", 200, {"url": urls[0], "status": "ok"})], 0.001, {"ok": 1})

    cancelled = env["client"].post(f"/v2/jobs/{job['id']}/cancel", headers=H).json()["job"]
    assert cancelled["status"] == "cancelled" and cancelled["done"] == 1 and cancelled["skipped"] == 2
    assert cancelled["running"] == 1 and cancelled["cost"]["usd"] == 0.001
    # The batch still running when the job was cancelled finishes and keeps its result; the job stays cancelled.
    assert jobs.complete(job["id"], [jobs.ItemOutcome(items[1][0], "done", 200, {"url": urls[1]})], 0.0, {}) is None
    view = env["client"].get(f"/v2/jobs/{job['id']}", headers=H).json()["job"]
    assert view["status"] == "cancelled" and view["done"] == 2
    page = env["client"].get(f"/v2/jobs/{job['id']}/results", headers=H).json()
    assert [it["status"] for it in page["items"]] == ["done", "done", "skipped", "skipped"]

    gone = env["client"].delete(f"/v2/jobs/{job['id']}", headers=H)
    assert gone.status_code == 200 and gone.json() == {"deleted": job["id"], "status": "cancelled"}
    assert env["client"].get(f"/v2/jobs/{job['id']}", headers=H).status_code == 404
    assert env["client"].delete(f"/v2/jobs/{job['id']}", headers=H).status_code == 404


def test_active_job_and_storage_limits(env, monkeypatch):
    monkeypatch.setattr(jobs.JobRunner, "start", lambda self: None)
    monkeypatch.setenv("V2_JOBS_MAX_ACTIVE", "1")
    reset_settings()
    body = {"kind": "extract", "urls": ["https://a.org/1"]}
    assert env["client"].post("/v2/jobs", headers=H, json=body).status_code == 202
    limited = env["client"].post("/v2/jobs", headers=H, json=body)
    assert limited.status_code == 429 and limited.json()["detail"]["code"] == "too_many_jobs"
    assert env["client"].post("/v2/jobs", headers={"X-Client-Id": "other-app"}, json=body).status_code == 202
    monkeypatch.setenv("V2_JOBS_MAX_BYTES", "0")
    reset_settings()
    full = env["client"].post("/v2/jobs", headers={"X-Client-Id": "third-app"}, json=body)
    assert full.status_code == 503 and full.headers["Retry-After"] == "600"


# ------------------------------------------------------------------ store and runner

def test_restart_resets_running_items(env):
    job = jobs.create("app", None, "extract", None, {}, ["https://a.org/1", "https://a.org/2"])
    jobs.claim(job["id"], 2, int(time.time()))  # both items running, as if the process died mid-batch
    conn = jobs._DB.get()
    conn.execute("UPDATE v2_job_items SET attempts=3 WHERE job_id=? AND idx=1", (job["id"],))
    assert jobs.reset_running() == 1
    view = jobs.get("app", job["id"])
    assert view["status"] == "queued" and view["pending"] == 1 and view["failed"] == 1
    assert jobs.results("app", job["id"], 0, 10)[1]["error"] == "interrupted"


def test_deadline_and_expiry(env):
    job = jobs.create("app", None, "extract", None, {}, ["https://a.org/1"])
    conn = jobs._DB.get()
    conn.execute("UPDATE v2_jobs SET deadline_at=? WHERE id=?", (int(time.time()) - 1, job["id"]))
    out = jobs.maintain(int(time.time()))
    view = jobs.get("app", job["id"])
    assert out["deadline_failed"][0][0] == job["id"]
    assert view["status"] == "failed" and view["error"] == "deadline_exceeded" and view["skipped"] == 1
    conn.execute("UPDATE v2_jobs SET expires_at=? WHERE id=?", (int(time.time()) - 1, job["id"]))
    assert jobs.maintain(int(time.time()))["expired"] == 1 and jobs.get("app", job["id"]) is None


def test_fair_share_picks_the_client_with_fewest_running_batches():
    runner = jobs.JobRunner(execute=None, budget=lambda c: (None, None))  # type: ignore[arg-type]
    cands = [{"id": "j1", "client_id": "big"}, {"id": "j2", "client_id": "big"}, {"id": "j3", "client_id": "small"}]
    runner.inflight = {object(): "big", object(): "big"}  # type: ignore[dict-item]
    assert runner._pick(cands, set())["id"] == "j3"
    runner.inflight = {object(): "small"}  # type: ignore[dict-item]
    assert runner._pick(cands, set())["id"] == "j1"            # within a client, its oldest job
    runner.inflight = {}
    runner.last_served = {"big": 10.0, "small": 20.0}
    assert runner._pick(cands, set())["id"] == "j1"            # tie: the client served longest ago
    assert runner._pick(cands, {"j1", "j2"})["id"] == "j3"
    # One worker stays free for other apps: with four workers a client runs at most three batches.
    runner.inflight = {object(): "big", object(): "big", object(): "big"}  # type: ignore[dict-item]
    assert runner._pick(cands, set())["id"] == "j3" and runner._pick(cands, {"j3"}) is None


def test_runner_pauses_jobs_while_the_budget_is_spent(env, monkeypatch):
    monkeypatch.setattr(jobs, "POLL_S", 0.02)
    budget = {"left": 0.0}
    ran = []

    async def execute(job, items, request_id):
        ran.append(request_id)
        return [jobs.ItemOutcome(idx, "done", 200, {"i": idx}) for idx, _, _ in items], 0.01, {"ok": len(items)}

    async def scenario():
        job = jobs.create("app", None, "search", None, {}, [{"query": "a"}, {"query": "b"}])
        runner = jobs.JobRunner(execute=execute, budget=lambda c: (budget["left"], "2026-10-25T00:00:00+00:00"))
        runner.start()
        await asyncio.sleep(0.2)
        paused = {**jobs.get("app", job["id"]), "ran": len(ran)}
        jobs._DB.get().execute("UPDATE v2_jobs SET resume_at=? WHERE id=?", (int(time.time()) - 1, job["id"]))
        budget["left"] = 1.0
        runner.wake()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if jobs.get("app", job["id"])["status"] == "done":
                break
        await runner.stop()
        return paused, jobs.get("app", job["id"])

    paused, done = asyncio.run(scenario())
    assert paused["status"] == "paused" and paused["error"] == "budget_exceeded" and paused["ran"] == 0
    assert paused["resume_at"] == 1792886400
    assert done["status"] == "done" and done["done"] == 2 and "error" not in done and done["cost"]["usd"] == 0.02


def test_batch_exception_retries_then_fails(env, monkeypatch):
    monkeypatch.setattr(jobs, "POLL_S", 0.02)
    monkeypatch.setattr(jobs, "RETRY_DELAYS_S", (0, 0, 0))

    async def execute(job, items, request_id):
        raise RuntimeError("boom")

    async def scenario():
        job = jobs.create("app", None, "discover", None, {}, [{"url": "https://a.org/"}])
        runner = jobs.JobRunner(execute=execute, budget=lambda c: (None, None))
        runner.start()
        for _ in range(200):
            await asyncio.sleep(0.02)
            if jobs.get("app", job["id"])["status"] == "done":
                break
        await runner.stop()
        return jobs.get("app", job["id"]), jobs.results("app", job["id"], 0, 1)[0]

    view, item = asyncio.run(scenario())
    assert view["status"] == "done" and view["failed"] == 1
    assert item["attempts"] == 3 and item["error"] == "internal_error: RuntimeError"


# ------------------------------------------------------------------ client library

def test_library_runs_large_lists_as_a_job(live):
    urls = [f"https://news.example.com/L{i}" for i in range(7)]
    for u in urls[:6]:
        live["fetcher"].pages[u] = (200, ARTICLE)
    live["fetcher"].pages[urls[6]] = (404, NOT_FOUND)
    gw = SearchGateway("v2-test", base_url="http://testserver", http=live["client"], job_threshold=5, max_age_s=600)
    body = gw.extract(urls, mode="article")
    assert [it["url"] for it in body["items"]] == urls and body["count"] == 7
    assert body["job"]["status"] == "done" and body["request_ids"] == [body["job"]["id"]]
    assert body["summary"]["ok"] == 6 and body["items"][6]["status"] == "not_found"
    assert live["client"].get(f"/v2/jobs/{body['job']['id']}", headers=H).status_code == 404   # cleaned up
    small = gw.extract(urls[:2])
    assert "job" not in small and small["summary"]["cache_hits"] == 2  # the app's max_age_s reached the job

    live["fakes"]["keenable"] = FakeKeenable([("https://a.org/1", "A", "s")])
    job = gw.submit_job("search", requests=[{"query": "Springfield bond results", "kind": "web"}], label="one")
    view = gw.wait_job(job["id"])
    assert view["status"] == "done" and view["label"] == "one"
    results = list(gw.job_results(job["id"]))
    assert results[0]["result"]["provider"] == "keenable"
    assert [j["id"] for j in gw.jobs()] == [job["id"]]
    assert gw.delete_job(job["id"])["deleted"] == job["id"]
