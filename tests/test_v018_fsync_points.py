from __future__ import annotations

import json
import os
import time

from cozone.core import cleanup, durable, torrent_meta, trash
from cozone.engines import bt_storage, th_api


def test_binary_and_deleted_records_flush_before_replacing(og_tmp, monkeypatch):
    calls = []
    original = durable.fsync_replace
    def replace(src, dst, **kw):
        calls.append(str(dst))
        return original(src, dst, **kw)
    monkeypatch.setattr(durable, "fsync_replace", replace)
    bt_storage._write_atomic(og_tmp / "resume.fastresume", b"resume")
    torrent_meta._write_bytes(og_tmp / "test.torrent", b"torrent")
    names = ["20240101_1_1.jpg", "20240101_2_1.jpg"]
    trash.record_deleted([str(og_tmp / n) for n in names])
    assert trash.forget_deleted(og_tmp, names=[names[0]]) == 1
    assert len(calls) == 3 and calls[-1].endswith(".og_deleted.txt")


def test_threads_cache_uses_atomic_write_and_recovers_the_public_doc_id(og_tmp, monkeypatch):
    path = og_tmp / "local" / "OmniGrab" / "cache" / "threads_docs.json"
    monkeypatch.setattr(th_api, "_CACHE_FILE", str(path))
    th_api.Client._store_doc(th_api.Q_POST, "123")
    assert th_api.Client.cached_doc(th_api.Q_POST) == "123"
    th_api.Client._store_doc(th_api.Q_POST, "456")
    assert json.loads(durable.bak_path(path).read_text("utf-8"))[th_api.Q_POST] == "123"
    assert not list(path.parent.glob("*.tmp"))


def test_cleanup_lists_old_config_temps_and_bad_files_but_never_backup_or_fresh_temp(og_tmp):
    app = og_tmp / "app"
    app.mkdir()
    for name in ("tasks.json.42.tmp", "subscriptions.json.bad-20261110-120000", "tasks.json.bak", "fresh.tmp"):
        path = app / name
        path.write_text("fixture", encoding="utf-8")
        if name != "fresh.tmp":
            os.utime(path, (time.time() - 172800,) * 2)
    plan = cleanup.scan(og_tmp / "dl", app)
    assert {os.path.basename(i.path) for i in plan.get("config_files").items} == \
        {"tasks.json.42.tmp", "subscriptions.json.bad-20261110-120000"}
