"""v2 snapshots: archiving on change, reuse and extension, rendering, history and diffs, isolation, shared bodies,
deletion, expiry, provider copies, the size cap, monitoring and documents."""
import time

from gateway.v2 import snapshots
from gateway.v2.settings import reset_settings
from v2_support import ARTICLE, CHALLENGE, H, LONG_MD, FakeKeenable, _extract, env  # noqa: F401

URL = "https://news.example.com/levy"


def archive(env, url=URL, **kw):
    return _extract(env, [url], archive=True, max_age_s=0, **kw)["items"][0]


def get(env, path, headers=H, **params):
    return env["client"].get(path, headers=headers, params=params)


def test_archive_keeps_one_snapshot_per_content_version(env):
    page = {"html": ARTICLE}
    env["fetcher"].pages[URL] = lambda: (200, page["html"])
    first = archive(env, archive_days=10)
    snap = first["snapshot"]
    assert snap["new"] is True and snap["id"].startswith("snap_") and "previous_id" not in snap
    assert snap["expires_at"] - snap["taken_at"] == 10 * 86400

    page["html"] = ARTICLE.replace("</body>", "<script>var nonce='b2';</script></body>")  # markup churn only
    again = archive(env, archive_days=30)["snapshot"]
    assert again["id"] == snap["id"] and again["new"] is False
    assert again["expires_at"] >= int(time.time()) + 30 * 86400 - 5   # extended by the request that saw it

    page["html"] = ARTICLE.replace("$40 million", "$45 million")
    changed = archive(env)["snapshot"]
    assert changed["new"] is True and changed["previous_id"] == snap["id"]

    cached = _extract(env, [URL], archive=True)["items"][0]   # a cache hit archives too, reusing the snapshot
    assert cached["cache"]["hit"] and cached["snapshot"]["id"] == changed["id"]
    assert "snapshot" not in _extract(env, [URL])["items"][0]  # only when asked


def test_snapshot_rendering_history_and_diff(env):
    page = {"html": ARTICLE}
    env["fetcher"].pages[URL] = lambda: (200, page["html"])
    old = archive(env)["snapshot"]["id"]
    page["html"] = ARTICLE.replace("$40 million", "$45 million")
    new = archive(env)["snapshot"]["id"]

    full = get(env, f"/v2/snapshots/{new}").json()["snapshot"]
    assert full["url"] == URL and full["kind"] == "html" and full["format"] == "markdown" and full["mode"] == "full"
    assert "$45 million" in full["content"] and full["previous_id"] == old and full["http_status"] == 200
    assert full["title"] == "District approves $40M bond" and full["fetched_at_iso"].endswith("Z")
    article = get(env, f"/v2/snapshots/{new}", mode="article", format="text").json()["snapshot"]
    assert "Superintendent Jane Doe" in article["content"] and "Copyright Local News" not in article["content"]
    raw = get(env, f"/v2/snapshots/{new}", format="raw").json()["snapshot"]
    assert raw["content"].startswith("<html>") and "mode" not in raw
    assert get(env, f"/v2/snapshots/{new}", format="pdf").status_code == 422

    history = get(env, "/v2/snapshots", url=URL).json()["snapshots"]
    assert [s["id"] for s in history] == [new, old]
    assert [s["id"] for s in get(env, "/v2/snapshots").json()["snapshots"]] == [new, old]

    d = get(env, f"/v2/snapshots/{new}/diff").json()
    assert d["from"]["id"] == old and d["to"]["id"] == new and d["changed"] is True
    assert d["added_lines"] >= 1 and d["removed_lines"] >= 1
    assert "-" in d["diff"] and "$45 million" in d["diff"] and "$40 million" in d["diff"]
    same = get(env, f"/v2/snapshots/{new}/diff", against=new).json()
    assert same["changed"] is False and same["diff"] == ""
    first = get(env, f"/v2/snapshots/{old}/diff")
    assert first.status_code == 404 and first.json()["detail"]["code"] == "no_previous_snapshot"


def test_clients_are_isolated_and_share_bodies(env):
    env["fetcher"].pages[URL] = (200, ARTICLE)
    mine = archive(env)["snapshot"]["id"]
    other = {"X-Client-Id": "other-app"}
    r = env["client"].post("/v2/extract", headers=other, json={"urls": [URL], "archive": True})
    theirs = r.json()["items"][0]["snapshot"]["id"]
    assert theirs != mine
    assert get(env, f"/v2/snapshots/{mine}", headers=other).status_code == 404
    assert [s["id"] for s in get(env, "/v2/snapshots", headers=other).json()["snapshots"]] == [theirs]
    assert snapshots.stats() == {"snapshots": 2, "bodies": 1, "raw_bytes": len(ARTICLE.encode()),
                                 "stored_bytes": snapshots.stored_bytes()}

    assert env["client"].delete(f"/v2/snapshots/{mine}", headers=H).json() == {"deleted": mine}
    assert snapshots.stats()["bodies"] == 1                    # still held by the other client's snapshot
    assert env["client"].delete(f"/v2/snapshots/{theirs}", headers=other).status_code == 200
    assert snapshots.stats()["bodies"] == 0
    assert env["client"].delete(f"/v2/snapshots/{theirs}", headers=other).status_code == 404


def test_expired_snapshots_disappear_and_are_cleaned_up(env):
    env["fetcher"].pages[URL] = (200, ARTICLE)
    snap = archive(env)["snapshot"]["id"]
    conn = snapshots._DB.get()
    conn.execute("UPDATE v2_snapshots SET expires_at=? WHERE id=?", (int(time.time()) - 1, snap))
    assert get(env, f"/v2/snapshots/{snap}").status_code == 404 and get(env, "/v2/snapshots").json()["snapshots"] == []
    fresh = archive(env)["snapshot"]
    assert fresh["new"] is True and fresh["id"] != snap and "previous_id" not in fresh
    assert snapshots.maintain(force=True) == {"expired": 1, "bodies": 0}   # the body is still held by the new one
    assert snapshots.stats()["snapshots"] == 1


def test_provider_copies_are_not_archived(env):
    env["fetcher"].pages["https://www.forbes.com/a"] = (403, CHALLENGE)
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    item = archive(env, "https://www.forbes.com/a")
    assert item["tier"] == "keenable_index" and item["snapshot"] == {"skipped": "provider_copy"}
    assert "not_archived:provider_copy" in item["warnings"] and snapshots.stats()["snapshots"] == 0


def test_size_cap_refuses_new_snapshots_but_extends_current_ones(env, monkeypatch):
    page = {"html": ARTICLE}
    env["fetcher"].pages[URL] = lambda: (200, page["html"])
    snap = archive(env)["snapshot"]["id"]
    monkeypatch.setenv("V2_SNAPSHOTS_MAX_BYTES", "10")
    reset_settings()
    assert archive(env)["snapshot"]["id"] == snap                   # unchanged: no new bytes needed
    page["html"] = ARTICLE.replace("$40 million", "$45 million")
    refused = archive(env)
    assert refused["snapshot"] == {"skipped": "archive_full"} and "not_archived:archive_full" in refused["warnings"]
    assert refused["status"] == "ok" and refused["content"]          # the extraction itself is unaffected
    monkeypatch.setenv("V2_SNAPSHOTS_MAX_BYTES", str(1 << 30))
    monkeypatch.setenv("V2_SNAPSHOTS_MIN_FREE_BYTES", str(1 << 62))
    reset_settings()
    assert archive(env)["snapshot"] == {"skipped": "disk_low"}


def test_monitor_archives_and_documents_render_as_text(env):
    page = {"html": ARTICLE}
    env["fetcher"].pages[URL] = lambda: (200, page["html"])
    mon = lambda: env["client"].post("/v2/monitor", headers=H, json={"urls": [URL], "max_age_s": 0,  # noqa: E731
                                                                      "archive": True}).json()["items"][0]
    first = mon()
    page["html"] = ARTICLE.replace("twelve schools", "fourteen schools")
    second = mon()
    assert first["change"] == "new" and second["change"] == "changed"
    assert second["snapshot"]["new"] and second["snapshot"]["previous_id"] == first["snapshot"]["id"]
    d = get(env, f"/v2/snapshots/{second['snapshot']['id']}/diff").json()
    assert "fourteen schools" in d["diff"]

    csv_url = "https://data.example.com/bids.csv"
    env["fetcher"].pages[csv_url] = (200, "Bid,Due\nRFP 26-04,2026-11-03\n", {"content-type": "text/csv"})
    item = archive(env, csv_url)
    assert item["content_mode"] == "document" and item["snapshot"]["new"]
    text = get(env, f"/v2/snapshots/{item['snapshot']['id']}", format="text").json()["snapshot"]
    assert text["kind"] == "document" and "RFP 26-04\t2026-11-03" in text["content"]


def test_snapshots_through_the_client_library(env):
    from search_gateway_client import NotFound, SearchGateway
    page = {"html": ARTICLE}
    env["fetcher"].pages[URL] = lambda: (200, page["html"])
    gw = SearchGateway("v2-test", base_url="http://testserver", http=env["client"], max_age_s=0)
    first = gw.extract(URL, archive=True, archive_days=7)["items"][0]["snapshot"]
    page["html"] = ARTICLE.replace("$40 million", "$45 million")
    second = gw.extract(URL, archive=True)["items"][0]["snapshot"]
    assert [s["id"] for s in gw.snapshots(URL)] == [second["id"], first["id"]]
    assert "$45 million" in gw.snapshot(second["id"], format="text")["content"]
    assert gw.snapshot_diff(second["id"])["from"]["id"] == first["id"]
    assert gw.delete_snapshot(first["id"]) == {"deleted": first["id"]}
    try:
        gw.snapshot(first["id"])
        raise AssertionError("expected NotFound")
    except NotFound as e:
        assert e.code == "snapshot_not_found"


def test_archive_days_validation(env):
    r = env["client"].post("/v2/extract", headers=H, json={"urls": [URL], "archive": True, "archive_days": 0})
    assert r.status_code == 422
    assert env["client"].get("/v2/snapshots/snap_missing", headers=H).status_code == 404
