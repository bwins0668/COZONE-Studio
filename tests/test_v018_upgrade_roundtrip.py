"""Synthetic v0.18 data opened by each released GUI and then by current code.

All tasks/subscriptions/batches are paused. This checks preservation, not safe automatic
downloads by an old version that does not know the new platforms or site cooldowns.
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

import test_v016_e2e_upgrade_v015 as legacy
from cozone.core import bulk_queue as BQ
from cozone.core import settings as SET
from cozone.core.library import Library
from cozone.core.models import TaskSpec
from cozone.core.subscriptions import Subscription, SubscriptionStore
from cozone.core.task_state import PAUSED, TaskState
from tools.archive_package import ARCHIVE_PACKAGE

ROOT = Path(__file__).resolve().parents[1]
RELEASES = [("0.17.0", "a1f8978"), ("0.16.0", "51a023a"), ("0.15.0", "6c76890")]


@pytest.fixture(autouse=True)
def legacy_shared_profile(monkeypatch):
    r"""The released GUIs below write %APPDATA%\OmniGrab; the seeding code in this file must
    write the same sandbox profile so the old GUI can open the data. The current GUI is then
    reached through the product's real bridge: the one-shot first-start migration (run in a
    child process below), which copies the legacy profile to %APPDATA%\COZONE."""
    from cozone.core import legacy_names

    monkeypatch.setattr(legacy_names, "profile_directory", legacy_names.legacy_profile_directory)
    monkeypatch.setenv("OG_E2E_LEGACY_PROFILE", "1")


def _source(root: Path, ref: str) -> Path:
    result = subprocess.run(["git", "archive", "--format=tar", ref, ARCHIVE_PACKAGE], cwd=ROOT,
                            capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        archive.extractall(root, filter="data")
    return root


def _seed(app: Path, out: Path) -> dict:
    settings = SET.Settings()
    settings.out_dir = str(out)
    settings.check_updates = settings.auto_update_kernel = settings.health_probe = False
    settings.sub_auto_hours = 0
    settings.watch_clipboard = False
    settings.archive_days = 0
    settings.save()
    media = out / "sites" / "public.example" / "alice" / "20260101_A_1.jpg"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"synthetic image for index preservation")
    lib = Library(app / "library.db")
    try:
        lib.scan(out)
        item = lib.item_ids()[0]
        lib.set_favorite(item)
        lib.add_tags(item, ["往返保留"])
    finally:
        lib.close()
    specs = [TaskSpec("https://www.instagram.com/og_roundtrip/", "instagram", "profile", str(out)),
             TaskSpec("https://www.pinterest.com/pin/123456789/", "sites", "single", str(out)),
             TaskSpec("https://www.nicovideo.jp/watch/sm9", "niconico", "single", str(out))]
    states = [TaskState(spec) for spec in specs]
    for state in states:
        state.status, state.message = PAUSED, "用户暂停，往返测试"
    SET.tasks_file().write_text(json.dumps([s.to_dict() for s in states]), "utf-8")
    subs = SubscriptionStore()
    subs.items = [Subscription("https://www.instagram.com/og_roundtrip/", "instagram", "og_roundtrip",
                               name="旧平台收藏作者", paused=True),
                  Subscription("https://www.pinterest.com/og_roundtrip/", "pinterest", "og_roundtrip",
                               name="新平台收藏作者", paused=True)]
    assert subs.save()
    queue = BQ.BulkQueue(app / "bulk_queue.db")
    try:
        batch = queue.import_text("https://public.example/a\nhttps://www.pinterest.com/pin/123456789/\n",
                                  {"platforms": {}})
        assert batch["status"] == "ready"
        with queue._connection() as conn:
            conn.execute("UPDATE bulk_batches SET status='paused' WHERE id=?", (batch["id"],))
        rows = queue.page_items(batch["id"])
        row_ids = [r["id"] for r in rows]
    finally:
        queue.close()
    now = time.time()
    SET.scheduler_state_file().write_text(json.dumps({"saved": now, "paused": True,
        "cooldown_until": {"instagram": now + 3600}, "throttle": {}, "throttle_raised": {}, "soft_block": {},
        "site_cooldown": {"public.example": now + 3600}}), "utf-8")
    return {"tasks": {s.id: s.spec.url for s in states}, "media": media,
            "hash": hashlib.sha256(media.read_bytes()).hexdigest(), "item": item,
            "batch": batch["id"], "rows": row_ids}


@pytest.mark.parametrize(("version", "ref"), RELEASES)
def test_released_gui_roundtrip_keeps_paused_data_and_documents_lost_site_waits(
        fresh_appdata, og_tmp, child_env, version, ref):
    old = _source(og_tmp / "old", ref)
    evidence = _seed(fresh_appdata, og_tmp / "downloads")
    env = child_env(fresh_appdata.parent)
    steps = {"steps": [{"op": "state"}, {"op": "settings", "keys": ["out_dir", "check_updates"]}]}
    previous = legacy.run_v015(old, env, steps, og_tmp / "old_run")
    assert not previous.get("error"), previous
    assert previous["version"] == version
    assert previous["registry"] == []
    before = previous["states"][0]
    assert {t["id"]: t["url"] for t in before["tasks"]} == evidence["tasks"]
    assert {t["status"] for t in before["tasks"]} == {PAUSED}
    assert {s["name"] for s in before["subs"]} == {"旧平台收藏作者", "新平台收藏作者"}
    # The old scheduler ignores site_cooldown and drops it on its normal exit. Pin this limitation.
    waits = json.loads(SET.scheduler_state_file().read_text("utf-8"))
    assert "site_cooldown" not in waits
    assert waits["cooldown_until"]["instagram"] > time.time()
    # The product's real first-start bridge: the released GUI left its data in the legacy
    # profile; the current build starts on its own profile through the one-shot migration.
    migration = subprocess.run(
        [sys.executable, "-X", "utf8", "-c",
         "import json; from cozone.core import data_migration; r = data_migration.migrate_profile(); "
         "print(json.dumps({'ready': r.ready, 'reason': r.reason, 'copied': r.copied}))"],
        env={k: v for k, v in env.items()
             if k not in ("PYTHONPATH", "PYTEST_CURRENT_TEST", "OG_E2E_LEGACY_PROFILE")},
        cwd=str(ROOT), capture_output=True, timeout=240)
    assert migration.returncode == 0, migration.stderr.decode("utf-8", "replace")[-2000:]
    report = json.loads(migration.stdout.decode("utf-8"))
    assert report["ready"], report
    current = legacy.run_v015(ROOT, env, steps, og_tmp / "current_run")
    assert not current.get("error"), current
    assert current["registry"] == []
    after = current["states"][0]
    assert {t["id"]: t["url"] for t in after["tasks"]} == evidence["tasks"]
    assert {t["status"] for t in after["tasks"]} == {PAUSED}
    assert {s["name"] for s in after["subs"]} == {"旧平台收藏作者", "新平台收藏作者"}
    assert len(after["posts"]) == 1
    assert after["posts"][0]["favorite"] and after["posts"][0]["tags"] == ["往返保留"]
    assert hashlib.sha256(evidence["media"].read_bytes()).hexdigest() == evidence["hash"]
    queue = BQ.BulkQueue(fresh_appdata / "bulk_queue.db")
    try:
        assert [r["id"] for r in queue.page_items(evidence["batch"])] == evidence["rows"]
        assert queue.counts(evidence["batch"])["pending"] == 2
    finally:
        queue.close()
    if output := __import__("os").environ.get("OG_V018_UPGRADE_EVIDENCE"):
        dest = Path(output)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{version}.json").write_text(json.dumps({"previous": previous, "current": current},
                                                       ensure_ascii=False, indent=1), "utf-8")
