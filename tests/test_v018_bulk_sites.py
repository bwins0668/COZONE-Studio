"""Deferred site recognition and fair per-domain bulk lanes, all with offline verdicts."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from cozone.core import bulk_dispatch as D, bulk_queue as B, scheduler as S, sites
from cozone.core.models import LinkKind, Platform
from cozone.core.router import Route


@pytest.fixture
def queue(og_tmp, monkeypatch):
    monkeypatch.setattr(B, "SITES_IMPORT", True)
    q = B.BulkQueue(og_tmp / "queue.db")
    q.ensure_v016_schema()
    q.ensure_v017_schema()
    yield q
    q.close()


def test_import_defers_site_recognition_and_keeps_case_sensitive_paths(queue, monkeypatch):
    monkeypatch.setattr(sites, "match", lambda url: pytest.fail("no matcher while importing"))
    b = queue.import_text("https://a.test/Case\nhttps://a.test/case\nhttps://b.test/user")
    assert b["accepted"] == 3 and b["undecided"] == 3 and b["invalid_reasons"] == {}
    items = queue.claim(3)
    assert {i.site for i in items} == {"a.test", "b.test"}
    assert all(i.platform == "sites" and i.kind == "unknown" for i in items)


def test_import_in_a_clean_process_does_not_import_either_kernel(og_tmp):
    script = """
import json,sys
sys.path.insert(0,sys.argv[1])
from cozone.core import bulk_queue as B
B.SITES_IMPORT=True
q=B.BulkQueue(sys.argv[2])
b=q.import_text('https://a.test/user')
print(json.dumps([b['undecided'], 'gallery_dl' in sys.modules, 'yt_dlp' in sys.modules]))
q.close()
"""
    p = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", script, str(Path.cwd()), str(og_tmp / "q.db")],
                       env=dict(os.environ), capture_output=True, text=True, timeout=20)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == [1, False, False]


def test_site_holds_and_quotas_do_not_block_the_other_sites(queue):
    b = queue.import_text("\n".join(f"https://{host}.test/{n}" for host in "abc" for n in range(3)))
    assert queue.hold_platform(b["id"], "sites:a.test", "need_login") == 3
    got = queue.claim(4, quotas={"sites": 4, "sites:b.test": 1, "sites:c.test": 2}, resident={})
    assert [i.site for i in got].count("b.test") == 1 and [i.site for i in got].count("c.test") == 2
    assert all(i.site != "a.test" for i in got)
    assert queue.summary()["held"] == 3


def test_bulk_pacing_daily_count_and_cooldown_are_per_site(queue, monkeypatch, og_tmp):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (5, {"sites": 3}), lambda st: None)
    now = 1_800_000_000.0
    s.clock = lambda: now
    queue.import_text("https://a.test/1\nhttps://a.test/2\nhttps://b.test/1\nhttps://c.test/1")
    d = D.BulkDispatcher(queue, s, pacing=lambda p: {"gap_s": (10, 10), "daily_cap": 1})
    d._prepare()
    item = next(i for i in queue.claim(1) if i.site == "a.test")
    d._waiting[item.task_id] = "sites:a.test"
    d._note_start(item.task_id, item, S.RUNNING, now)
    quotas = d._quotas(now, {})
    assert quotas["sites:a.test"] == 0 and quotas["sites:b.test"] == quotas["sites:c.test"] == 1
    assert queue.daily_count("sites:a.test", D._day(now)) == 1
    s.cool_down("sites:b.test", 900)
    assert d._blocks(now)["sites:b.test"] == "cooldown" and "sites" not in d._blocks(now)
    got = queue.claim(3, quotas=quotas, blocked=d._blocks(now), resident={})
    assert [i.site for i in got] == ["c.test"]
    s.shutdown()


def test_rejected_site_is_counted_before_any_worker_and_other_rows_keep_running(queue, monkeypatch):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (5, {"sites": 3}), lambda st: None)
    b = queue.import_text("https://a.test/user\nhttps://b.test/user")
    def judge(url):
        return sites.SiteMatch(url, "unsupported", "a.test", reason="不支持的网站") if "a.test" in url else \
            sites.SiteMatch(url, "ok", "b.test", kind="profile", extractor="gdl:example:user")
    monkeypatch.setattr(sites, "match", judge)
    d = D.BulkDispatcher(queue, s)
    d.tick()
    after = queue.get_batch(b["id"])
    assert after["invalid_reasons"] == {"不支持的网站": 1} and after["undecided"] == 0
    assert len(s.tasks) == 1 and next(iter(s.tasks.values())).spec.url == "https://b.test/user"
    s.shutdown()


def test_a_now_builtin_link_is_promoted_before_task_creation_without_changing_id(queue, monkeypatch):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (5, {}), lambda st: None)
    queue.import_text("https://a.test/user")
    item = queue.claim(1)[0]
    monkeypatch.setattr(D, "safe_classify",
                        lambda url: Route("https://x.com/user", Platform.X, LinkKind.PROFILE, "user"))
    d = D.BulkDispatcher(queue, s)
    d._admit(item)
    st = s.tasks[item.task_id]
    assert st.spec.platform == "x" and st.id == item.task_id
    assert queue.get_batch(item.batch_id)["platforms"]["x"] == 1
    s.shutdown()


def test_a_temporary_schema_failure_retries_before_admitting_held_rows(queue, monkeypatch):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (5, {}), lambda st: None)
    b = queue.import_text("https://x.com/held/status/1")
    queue.hold_platform(b["id"], "x", "need_login")
    original = queue.ensure_v017_schema
    attempts = []

    def busy_once():
        attempts.append(1)
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        return original()

    monkeypatch.setattr(queue, "ensure_v017_schema", busy_once)
    d = D.BulkDispatcher(queue, s)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            d.tick()
        assert not d._prepared and not s.tasks
        d.tick()
        assert d._prepared and len(attempts) == 2 and not s.tasks
        assert queue.summary()["held"] == 1 and queue.recovery is None
    finally:
        s.shutdown()
