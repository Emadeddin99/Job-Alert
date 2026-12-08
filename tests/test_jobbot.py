import sqlite3
import sys, pathlib
import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import jobbot

GH = {"jobs": [
    {"id": 1, "title": "Backend Engineer", "location": {"name": "Remote - US"},
     "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
     "content": "&lt;p&gt;Build &lt;b&gt;Python&lt;/b&gt; &amp;amp; APIs&lt;/p&gt;"},
    {"id": 2, "title": "Designer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/2"},
    {"id": 3, "title": "Python Dev (clearance)", "absolute_url": "https://boards.greenhouse.io/acme/jobs/3"},
    {"id": 4, "title": "Python Ghost", "absolute_url": "javascript:alert(1)"},
]}
LEVER = [{"id": "a", "text": "Python Developer", "workplaceType": "remote",
          "categories": {"location": "Berlin"}, "descriptionPlain": "Hi",
          "hostedUrl": "https://jobs.lever.co/b/a"}, {"id": "b", "text": "No url"}]
CFG = {"sources": {"greenhouse": ["acme"]},
       "filters": {"include": ["PYTHON"], "exclude": ["Clearance"]},
       "skip_existing_on_first_scan": False}


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def ok(payload):
    return lambda r: httpx.Response(200, json=payload)


@pytest.fixture
def db(tmp_path):
    return jobbot.open_db(str(tmp_path / "t.db"))


async def run(cfg, db, handler, sent):
    async def send(job):
        sent.append(job)
    async with client(handler) as c:
        return await jobbot.scan(c, cfg, db, send)


async def test_normalize_filter_and_dedupe(db):
    sent = []
    stats = await run(CFG, db, ok(GH), sent)
    assert [j["title"] for j in sent] == ["Backend Engineer"]  # excluded/unmatched/bad URL dropped
    assert sent[0]["description"] == "Build Python & APIs"
    assert stats["announced"] == 1
    await run(CFG, db, ok(GH), sent)  # second scan: no duplicates
    assert len(sent) == 1


async def test_survives_restart(tmp_path):
    path = str(tmp_path / "r.db")
    sent = []
    await run(CFG, jobbot.open_db(path), ok(GH), sent)
    await run(CFG, jobbot.open_db(path), ok(GH), sent)
    assert len(sent) == 1


async def test_first_scan_baseline(db):
    cfg = {**CFG, "skip_existing_on_first_scan": True}
    sent = []
    await run(cfg, db, ok(GH), sent)
    assert sent == []
    GH["jobs"].append({"id": 9, "title": "New Python Role", "absolute_url": "https://x.example/9"})
    try:
        await run(cfg, db, ok(GH), sent)
    finally:
        GH["jobs"].pop()
    assert [j["title"] for j in sent] == ["New Python Role"]


async def test_failed_send_retried_next_scan(db):
    calls = []

    async def flaky(job):
        calls.append(job["uid"])
        if len(calls) == 1:
            raise RuntimeError("discord down")
    async with client(ok(GH)) as c:
        await jobbot.scan(c, CFG, db, flaky)
        await jobbot.scan(c, CFG, db, flaky)
    assert len(calls) == 2 and db.execute("SELECT announced FROM jobs WHERE uid=?", (calls[0],)).fetchone()[0] == 1


async def test_one_broken_source_does_not_stop_others(db):
    cfg = {**CFG, "sources": {"greenhouse": ["bad"], "lever": ["b"]}}

    def handler(r):
        return httpx.Response(500) if "greenhouse" in str(r.url) else httpx.Response(200, json=LEVER)
    sent = []
    stats = await run(cfg, db, handler, sent)
    assert stats["errors"] == 1 and [j["title"] for j in sent] == ["Python Developer"]


@pytest.mark.parametrize("payload", ["<html>", {"nope": 1}, []])
async def test_malformed_response_is_handled(db, payload):
    handler = (lambda r: httpx.Response(200, text=payload)) if isinstance(payload, str) else ok(payload)
    stats = await run(CFG, db, handler, [])
    assert stats["errors"] == 1


async def test_max_per_scan_and_dry_run(db):
    cfg = {**CFG, "filters": {}, "max_per_scan": 1}
    sent = []
    await run(cfg, db, ok(GH), sent)
    assert len(sent) == 1
    async with client(ok(GH)) as c:  # dry run never touches the database
        await jobbot.scan(c, cfg, None, send=None)


def test_matches_rules():
    job = {"title": "SRE", "description": "Go and Kubernetes", "location": "NYC", "remote": False}
    assert jobbot.matches(job, {"include": ["kubernetes"]})
    assert not jobbot.matches(job, {"include": ["java"]})
    assert not jobbot.matches(job, {"exclude": ["GO"]})
    assert not jobbot.matches(job, {"remote_only": True})
    assert jobbot.matches({**job, "remote": True}, {"remote_only": True})
    assert not jobbot.matches(job, {"locations": ["london"]})
    assert jobbot.matches(job, {})


def test_config_validation(tmp_path):
    bad = tmp_path / "c.yaml"
    bad.write_text("sources: {monster: [x]}")
    with pytest.raises(SystemExit):
        jobbot.load_config(str(bad))
