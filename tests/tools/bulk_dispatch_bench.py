"""Offline million-backlog / real Qt paste acceptance, using isolated profiles."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("batch_id")
    args = parser.parse_args()
    directory = Path(tempfile.mkdtemp(prefix="bulk_dispatch_acceptance_", dir=args.database.parent.parent))
    local = directory / "home" / "AppData" / "Local"
    local.mkdir(parents=True)
    os.environ.update(APPDATA=str(directory / "appdata"), USERPROFILE=str(directory / "home"),
                      LOCALAPPDATA=str(local),
                      QT_QPA_PLATFORM="offscreen", OG_VISITOR="0")
    if os.name == "nt":
        os.environ["QT_QPA_FONTDIR"] = str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts")
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from cozone.core.bulk_dispatch import BulkDispatcher
    from cozone.core.bulk_queue import BulkQueue
    from cozone.core.scheduler import Scheduler
    from cozone.core.task_state import DONE, NEED_LOGIN
    from cozone.gui.bulk_dialog import BulkDialog
    from cozone.gui.bulk_input import LinkInput, preview_source
    from tests.tools.bulk_queue_bench import memory

    store = BulkQueue(args.database)
    assert store.get_batch(args.batch_id)["accepted"] == 1_000_000
    # Stress the full 200-row window: each platform's resident cap is twice
    # its concurrency. Neither paused scheduler is started, so no download runs.
    def capacity_limits():
        return 0, {"instagram": 100}
    scheduler = Scheduler(capacity_limits, lambda st: None)
    scheduler.paused = True
    dispatch = BulkDispatcher(store, scheduler)
    store.resume_batch(args.batch_id)
    started = time.perf_counter()
    for _ in range(8):
        dispatch.tick()
    assert len(scheduler.tasks) == len(dispatch.task_ids) == 200
    old_ids = dispatch.task_ids
    assert not dispatch.regular_snapshot()
    timings = {}
    for label, offset in (("first", 0), ("middle", 500_000), ("last", 999_900)):
        before = time.perf_counter()
        rows = store.page_items(args.batch_id, offset=offset, limit=100)
        timings[label] = round((time.perf_counter() - before) * 1000, 3)
        assert len(rows) == 100
    dispatch.action(args.batch_id, "pause")
    dispatch.tick()
    assert not scheduler.tasks
    assert store.get_batch(args.batch_id)["counts"]["pending"] == 1_000_000
    dispatch.action(args.batch_id, "resume")
    for _ in range(8):
        dispatch.tick()
    assert dispatch.task_ids == old_ids
    ids = sorted(old_ids)
    scheduler.tasks[ids[0]].status = DONE
    scheduler.tasks[ids[1]].status = NEED_LOGIN
    scheduler.tasks[ids[1]].message = "需要登录 Instagram"
    dispatch.tick()
    assert store.get_item_by_task_id(ids[0]).status == "done"
    assert store.get_item_by_task_id(ids[1]).status == "failed"
    active = dispatch.task_ids
    scheduler.shutdown()
    dispatch.checkpoint()
    store.recover_claims()
    again = Scheduler(capacity_limits, lambda st: None)
    again.paused = True
    restored = BulkDispatcher(store, again)
    for _ in range(8):
        restored.tick()
    assert restored.task_ids == active
    assert all(st.interrupted for st in again.tasks.values())
    restored.action(args.batch_id, "pause")
    restored.tick()
    again.shutdown()
    report = {"million_backlog": {"accepted": 1_000_000, "resident_max": 200,
                                  "pause_resume_identity": True, "restart_identity": True,
                                  "interrupted_rescan": True, "legacy_json_bulk_rows": 0,
                                  "page_ms": timings, "wall_seconds": round(time.perf_counter() - started, 3),
                                  **memory()}}
    print(json.dumps(report, ensure_ascii=False), flush=True)

    app = QApplication.instance() or QApplication([])
    paste_store = BulkQueue(directory / "paste_gui.db")
    template = {"_start_paused": True, "platforms": {"instagram": {"out_dir": str(directory / "media")}}}
    dialog = BulkDialog(paste_store, task_defaults=template)
    editor = LinkInput()
    text = "\n".join(f"https://www.instagram.com/p/QtBulk{i:07d}/" for i in range(100_000))
    before = time.perf_counter()
    assert editor.append_text(text)
    source, count = preview_source(editor)
    assert count == 100_000 and len(source.splitlines()) == 6
    input_seconds = time.perf_counter() - before
    gaps = []
    last = [time.perf_counter()]
    def heartbeat():
        now = time.perf_counter()
        gaps.append(now - last[0])
        last[0] = now
    timer = QTimer(interval=10)
    timer.timeout.connect(heartbeat)
    timer.start()
    dialog.show()
    started = time.perf_counter()
    assert dialog.import_text(editor.toPlainText())
    while not dialog.wait_idle(0.02):
        app.processEvents()
        assert time.perf_counter() - started < 120
    app.processEvents()
    timer.stop()
    batches = paste_store.list_batches()
    assert len(batches) == 1 and batches[0]["accepted"] == 100_000
    assert batches[0]["status"] == "paused" and paste_store.count_active() == 0
    assert dialog.item_table.rowCount() == 100
    assert gaps and max(gaps) < 1.0
    report["qt_paste"] = {"accepted": 100_000, "table_rows": dialog.item_table.rowCount(),
                          "input_seconds": round(input_seconds, 3),
                          "wall_seconds": round(time.perf_counter() - started, 3),
                          "heartbeat_max_gap_ms": round(max(gaps) * 1000, 3), **memory()}
    dialog.shutdown()
    dialog.hide()
    editor.close()
    output = directory / "report.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps({"report": str(output), **report}, ensure_ascii=False), flush=True)
    # Qt teardown can outlive Python without a running top-level event loop.
    from cozone.gui.qthreads import wait_orphans
    assert wait_orphans()
    sys.stdout.flush()
    from tests.qt_helpers import end_process
    end_process(0)


if __name__ == "__main__":
    main()
