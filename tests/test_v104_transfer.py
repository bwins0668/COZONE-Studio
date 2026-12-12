"""v1.0.4 transfer regressions & acceptance suite: A03 (post-queue archive guard) & B14 (pause/resume isolation)."""
from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import shutil
import time
import zipfile

import pytest
from PySide6.QtGui import QDesktopServices, QImage
from PySide6.QtWidgets import QApplication, QPushButton

from cozone.core import archive_extract as AE
from cozone.core import scheduler as S
from cozone.core import settings as settings_mod
from cozone.core import trash as trash_mod
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, tasks_file
from cozone.core.task_results import ResultHistory
from cozone.core.task_state import (
    CANCELED,
    DONE,
    FAILED,
    PAUSED,
    QUEUED,
    RUNNING,
    TaskState,
)
from cozone.gui.studio import page_transfers as PT
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers
from tests.test_scheduler_reliability import FakeProc, ev

qt_helpers.silence_message_boxes(PT)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 6) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def _wait_until(app_inst: QApplication, pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app_inst.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    app_inst.processEvents()
    return bool(pred())


def _write_zip(path: Path, entries: Mapping[str, str | bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data.encode("utf-8") if isinstance(data, str) else data)
    return path


def _write_split_zip(folder: Path, stem: str, entries: Mapping[str, bytes]) -> tuple[Path, Path]:
    """Build a standard 2-volume byte-split ZIP archive (<stem>.zip.001 + <stem>.zip.002)."""
    tmp_full = folder / f"__full_{stem}.zip"
    _write_zip(tmp_full, entries)
    raw = tmp_full.read_bytes()
    tmp_full.unlink()
    cut = max(8, len(raw) // 2)
    vol1 = folder / f"{stem}.zip.001"
    vol2 = folder / f"{stem}.zip.002"
    vol1.write_bytes(raw[:cut])
    vol2.write_bytes(raw[cut:])
    return vol1, vol2


def _record_file(task: TaskState, status: str, path: Path, *, attempt: str = "run-1", at: float = 2000.0) -> None:
    task.result_history = task.result_history.append_event(
        kind="file",
        status=status,
        path=str(path.resolve()),
        message="",
        attempt=attempt,
        at=at,
    )


def _make_win(app_inst: QApplication, tmp_path: Path, **overrides) -> StudioWindow:
    out = tmp_path / "downloads"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = "dark"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    for k, v in overrides.items():
        setattr(s, k, v)
    w = StudioWindow(s)
    if w.page_cinema is not None:
        w.page_cinema._init_load_timer.stop()
    w.resize(1320, 820)
    w.show()
    _flush(app_inst)
    return w


def _close_win(app_inst: QApplication, w: StudioWindow) -> None:
    w.shutdown()
    w.close()
    w.deleteLater()
    _flush(app_inst, 8)
    qt_helpers.flush_deferred_deletes()


def _maybe_grab_shot(app_inst: QApplication, widget, filename: str) -> None:
    shots_dir = os.environ.get("V104_SHOTS", "").strip()
    if not shots_dir:
        return
    out_dir = Path(shots_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _flush(app_inst, 6)
    pix = widget.grab()
    assert pix.width() > 200 and pix.height() > 100
    dest = out_dir / filename
    assert pix.save(str(dest), "PNG")
    img = QImage(str(dest))
    assert not img.isNull() and img.width() > 200 and img.height() > 100


# ==============================================================================
# A03: Post-queue actions strictly bound to current batch success & owned files
# ==============================================================================
def test_a03_pause_cancel_fail_never_trigger_extract_trash_notify_or_sleep(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)

    trashed: list[str] = []
    monkeypatch.setattr(
        trash_mod,
        "trash_files",
        lambda paths: (
            trashed.extend(str(p) for p in paths),
            {"trashed": [str(p) for p in paths], "missing": [], "failed": [], "cancelled": False},
        )[1],
    )
    beeps: list[int] = []
    monkeypatch.setattr(QApplication, "beep", lambda: beeps.append(1))
    sleep_prompts: list[str] = []
    monkeypatch.setattr(PT, "studio_confirm", lambda *_a, **_k: (sleep_prompts.append("confirm"), False)[1])

    w = _make_win(app, tmp_path)
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        toasts: list[str] = []
        w.host.toast_requested.connect(toasts.append)

        # Default recycle after unpack MUST be disabled
        assert page.trash_after_unpack_cb.isChecked() is False
        assert page._act_trash_after_unpack.isChecked() is False

        root = tmp_path / "downloads"
        (root / "mine.mp4").write_bytes(b"0000video")
        unrelated_zip = _write_zip(root / "unrelated.zip", {"secret.txt": "do-not-touch"})
        hist_zip = _write_zip(root / "old_hist.zip", {"old.txt": "already-done-before-batch"})

        # Ensure unrelated.zip has the newest mtime in the folder
        now = time.time()
        os.utime(hist_zip, (now - 30, now - 30))
        os.utime(unrelated_zip, (now + 5, now + 5))

        hist_mp4_task = TaskState(
            TaskSpec(id="hist_mp4", platform="youtube", kind="single", url="https://youtube.com/watch?v=old1", out_dir=str(root)),
            status=DONE,
            folder=str(root),
            cur_name="mine.mp4",
        )
        hist_zip_task = TaskState(
            TaskSpec(id="hist_zip", platform="lanzou", kind="single", url="https://wwa.lanzouy.com/iOldZip", out_dir=str(root)),
            status=DONE,
            folder=str(root),
            cur_name="old_hist.zip",
        )

        # Enable auto-extract AND opt-in trash to prove pause/cancel/fail never touch any file
        page.post_action_combo.setCurrentIndex(page.post_action_combo.findData("extract_zip"))
        page.trash_after_unpack_cb.setChecked(True)

        for terminal_status in (PAUSED, CANCELED, FAILED):
            active_task = TaskState(
                TaskSpec(
                    id=f"act_{terminal_status}",
                    platform="youtube",
                    kind="single",
                    url=f"https://youtube.com/watch?v={terminal_status}",
                    out_dir=str(root),
                ),
                status=QUEUED,
                folder=str(root),
            )
            page._host.sched.tasks = {
                "hist_mp4": hist_mp4_task,
                "hist_zip": hist_zip_task,
                active_task.id: active_task,
            }
            page._sample_speed()
            active_task.status = terminal_status
            page._sample_speed()
            _flush(app)

            assert not (root / "unrelated").exists(), f"unrelated.zip extracted on {terminal_status}"
            assert not (root / "old_hist").exists(), f"historical zip extracted on {terminal_status}"
            assert trashed == [], f"files trashed on {terminal_status}: {trashed}"

        # Notify and Sleep modes MUST NOT treat pause/cancel/fail (or partial batch pause) as queue completion
        for mode in ("notify", "sleep"):
            page.post_action_combo.setCurrentIndex(page.post_action_combo.findData(mode))
            for terminal_status in (PAUSED, CANCELED, FAILED):
                toasts.clear()
                beeps.clear()
                sleep_prompts.clear()
                t_act = TaskState(
                    TaskSpec(
                        id=f"m_{mode}_{terminal_status}",
                        platform="bilibili",
                        kind="single",
                        url=f"https://www.bilibili.com/video/BV1{mode[:2]}{terminal_status[:2]}",
                        out_dir=str(root),
                    ),
                    status=RUNNING,
                    folder=str(root),
                )
                page._host.sched.tasks = {"hist_mp4": hist_mp4_task, t_act.id: t_act}
                page._sample_speed()
                t_act.status = terminal_status
                page._sample_speed()
                _flush(app)
                assert not any("全部下载已完成" in m for m in toasts)
                assert beeps == []
                assert sleep_prompts == []

        # Partial batch pause (1 task succeeded in batch, 2nd task paused -> 1->0 active): still paused, not finished!
        page.post_action_combo.setCurrentIndex(page.post_action_combo.findData("notify"))
        toasts.clear()
        beeps.clear()
        b1 = TaskState(
            TaskSpec(id="b1", platform="youtube", kind="single", url="https://youtube.com/watch?v=b1", out_dir=str(root)),
            status=RUNNING,
            folder=str(root),
            cur_name="b1.mp4",
        )
        b2 = TaskState(
            TaskSpec(id="b2", platform="youtube", kind="single", url="https://youtube.com/watch?v=b2", out_dir=str(root)),
            status=QUEUED,
            folder=str(root),
            cur_name="b2.mp4",
        )
        page._host.sched.tasks = {"b1": b1, "b2": b2}
        page._sample_speed()
        b1.status = DONE
        b2.status = PAUSED
        page._sample_speed()
        assert not any("全部下载已完成" in m for m in toasts)
        assert beeps == []
    finally:
        _close_win(app, w)


def test_a03_batch_manifest_only_processes_current_batch_owned_artifacts_and_dedupes(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)

    trashed: list[str] = []
    monkeypatch.setattr(
        trash_mod,
        "trash_files",
        lambda paths: (
            trashed.extend(str(p) for p in paths),
            {"trashed": [str(p) for p in paths], "missing": [], "failed": [], "cancelled": False},
        )[1],
    )

    root = tmp_path / "downloads"
    root.mkdir(parents=True, exist_ok=True)
    (root / "mine.mp4").write_bytes(b"video-bytes")
    hist_zip = _write_zip(root / "hist_done.zip", {"hist.txt": "historical"})
    unrelated_zip = _write_zip(root / "unrelated_newest.zip", {"unrel.txt": "unowned"})
    same_name_preexisting = _write_zip(root / "conflict.zip", {"from_source_a.txt": "source-a"})
    batch_owned_zip = _write_zip(root / "batch_owned.zip", {"owned.txt": "confirmed-batch-artifact"})

    now = time.time()
    os.utime(batch_owned_zip, (now - 10, now - 10))
    os.utime(unrelated_zip, (now + 20, now + 20))

    # Archive finder itself MUST NOT guess newest archive in directory when cur_name is non-archive or ambiguous
    assert AE.find_extractable_archive(root, "mine.mp4") is None
    assert AE.find_extractable_zip(root, "mine.mp4") is None
    assert AE.find_extractable_archive(root, "nonexistent.zip") is None
    assert AE.find_extractable_archive(root, "") is None

    w = _make_win(app, tmp_path)
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        page.post_action_combo.setCurrentIndex(page.post_action_combo.findData("extract_zip"))
        page.trash_after_unpack_cb.setChecked(True)

        # 1. Historical completed task (already DONE before batch)
        t_hist = TaskState(
            TaskSpec(id="t_hist", platform="lanzou", kind="single", url="https://wwa.lanzouy.com/iHist", out_dir=str(root)),
            status=DONE,
            folder=str(root),
            cur_name="hist_done.zip",
        )
        _record_file(t_hist, "ok", hist_zip, attempt="hist-1", at=1000.0)

        # 2. Historical Source-A owner of conflict.zip
        t_source_a = TaskState(
            TaskSpec(id="t_src_a", platform="lanzou", kind="single", url="https://wwa.lanzouy.com/iSourceA", out_dir=str(root)),
            status=DONE,
            folder=str(root),
            cur_name="conflict.zip",
        )
        _record_file(t_source_a, "ok", same_name_preexisting, attempt="srca-1", at=1002.0)

        # 3. Current batch task with SAME filename from DIFFERENT source, but file was skipped (not produced!)
        t_same_name_b = TaskState(
            TaskSpec(id="t_src_b", platform="quark", kind="single", url="https://pan.quark.cn/s/diffSourceB", out_dir=str(root)),
            status=RUNNING,
            folder=str(root),
            cur_name="conflict.zip",
        )

        # 4. Current batch task with UNKNOWN ownership (cur_name="" and unavailable result history)
        t_unknown = TaskState(
            TaskSpec(id="t_unk", platform="youtube", kind="single", url="https://youtube.com/watch?v=unk", out_dir=str(root)),
            status=RUNNING,
            folder=str(root),
            cur_name="",
        )

        # 5. Current batch task that genuinely succeeds and records confirmed "ok" artifact
        t_batch_ok = TaskState(
            TaskSpec(id="t_ok", platform="lanzou", kind="single", url="https://wwa.lanzouy.com/iBatchOk", out_dir=str(root)),
            status=RUNNING,
            folder=str(root),
            cur_name="batch_owned.zip",
        )

        page._host.sched.tasks = {
            t_hist.id: t_hist,
            t_source_a.id: t_source_a,
            t_same_name_b.id: t_same_name_b,
            t_unknown.id: t_unknown,
            t_batch_ok.id: t_batch_ok,
        }
        page.refresh()

        # Inspector on a non-archive / unknown-ownership task MUST NOT offer to unpack unrelated_newest.zip
        t_mp4 = TaskState(
            TaskSpec(id="t_mp4", platform="youtube", kind="single", url="https://youtube.com/watch?v=mp4", out_dir=str(root)),
            status=DONE,
            folder=str(root),
            cur_name="mine.mp4",
        )
        page.open_inspector(t_mp4)
        _flush(app)
        inspector_btns = [b.text() for b in page.split_inspector.findChildren(QPushButton)]
        assert not any("unrelated_newest.zip" in txt for txt in inspector_btns)

        # Observe active batch
        page._sample_speed()

        # Complete current batch tasks
        _record_file(t_same_name_b, "skip", same_name_preexisting, attempt="srcb-1", at=2000.0)
        t_same_name_b.status = DONE

        t_unknown.result_history = ResultHistory(unavailable=True)
        t_unknown.status = DONE

        _record_file(t_batch_ok, "ok", batch_owned_zip, attempt="ok-1", at=2005.0)
        t_batch_ok.status = DONE

        page._sample_speed()
        page.refresh()
        _flush(app)

        # ONLY batch_owned.zip was extracted and trashed
        assert (root / "batch_owned" / "owned.txt").read_text(encoding="utf-8") == "confirmed-batch-artifact"
        assert not (root / "hist_done").exists()
        assert not (root / "unrelated_newest").exists()
        assert not (root / "conflict").exists()
        assert [Path(p).resolve() for p in trashed] == [batch_owned_zip.resolve()]

        _maybe_grab_shot(app, w, "A03-batch-postprocess-guard.png")

        # Duplicate completion notifications / repeated _run_post_queue_action MUST NOT re-execute on same attempt
        shutil.rmtree(root / "batch_owned")
        trashed.clear()
        page._sample_speed()
        page._on_tasks_updated()
        page._run_post_queue_action([t_batch_ok], sync=True)
        assert not (root / "batch_owned").exists()
        assert trashed == []
    finally:
        _close_win(app, w)


def test_a03_split_volume_ownership_missing_volumes_and_failed_extract_never_trash(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)

    trashed: list[str] = []
    monkeypatch.setattr(
        trash_mod,
        "trash_files",
        lambda paths: (
            trashed.extend(str(p) for p in paths),
            {"trashed": [str(p) for p in paths], "missing": [], "failed": [], "cancelled": False},
        )[1],
    )

    # 1. Trailing incomplete .part volume on disk MUST be flagged as missing_volumes
    part_dir = tmp_path / "trailing_part"
    part_dir.mkdir(parents=True)
    (part_dir / "drama.part1.rar").write_bytes(b"rar1")
    (part_dir / "drama.part2.rar").write_bytes(b"rar2")
    (part_dir / "drama.part3.rar.part").write_bytes(b"partial-rar3")
    grp_partial = AE.detect_split_archive_group(part_dir / "drama.part1.rar")
    assert grp_partial is not None
    assert "drama.part3.rar" in grp_partial.missing_volumes

    w = _make_win(app, tmp_path)
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        page.post_action_combo.setCurrentIndex(page.post_action_combo.findData("extract_zip"))
        page.trash_after_unpack_cb.setChecked(True)

        # 2. Missing split volume (.z01 without .zip) -> never extract, never trash
        miss_dir = tmp_path / "miss_split"
        miss_dir.mkdir()
        miss_z01 = miss_dir / "broken_split.z01"
        miss_z01.write_bytes(b"PK\x07\x08partial")
        t_miss = TaskState(
            TaskSpec(id="t_miss", platform="quark", kind="single", url="https://pan.quark.cn/s/miss1", out_dir=str(miss_dir)),
            status=RUNNING,
            folder=str(miss_dir),
            cur_name="broken_split.z01",
        )

        # 3. Unowned sibling split volume: both unowned_mix.z01 and unowned_mix.zip exist on disk,
        #    but this batch ONLY owns unowned_mix.z01 (unowned_mix.zip was pre-existing/unowned!)
        mix_dir = tmp_path / "mix_split"
        mix_dir.mkdir()
        mix_z01, mix_zip = _write_split_zip(mix_dir, "unowned_mix", {"hello.txt": b"split-payload-1234567890"})
        t_half_owned = TaskState(
            TaskSpec(id="t_half", platform="quark", kind="single", url="https://pan.quark.cn/s/half1", out_dir=str(mix_dir)),
            status=RUNNING,
            folder=str(mix_dir),
            cur_name=mix_z01.name,
        )

        # 4. Corrupted archive -> extraction fails -> NEVER trash source archive!
        bad_dir = tmp_path / "corrupt_arc"
        bad_dir.mkdir()
        bad_zip = bad_dir / "corrupt.zip"
        bad_zip.write_bytes(b"NOT_A_VALID_ZIP_HEADER_AT_ALL")
        t_corrupt = TaskState(
            TaskSpec(id="t_bad", platform="lanzou", kind="single", url="https://wwa.lanzouy.com/iBad", out_dir=str(bad_dir)),
            status=RUNNING,
            folder=str(bad_dir),
            cur_name="corrupt.zip",
        )

        # 5. Fully owned 2-volume split archive across two batch tasks -> verified per-volume, extracted once, both trashed
        ok_split_dir = tmp_path / "ok_split"
        ok_split_dir.mkdir()
        ok_z01, ok_zip = _write_split_zip(ok_split_dir, "verified_pack", {"inside.txt": b"verified-split-archive-ok!"})
        t_vol1 = TaskState(
            TaskSpec(id="t_v1", platform="quark", kind="single", url="https://pan.quark.cn/s/okv1", out_dir=str(ok_split_dir)),
            status=RUNNING,
            folder=str(ok_split_dir),
            cur_name=ok_z01.name,
        )
        t_vol2 = TaskState(
            TaskSpec(id="t_v2", platform="quark", kind="single", url="https://pan.quark.cn/s/okv2", out_dir=str(ok_split_dir)),
            status=RUNNING,
            folder=str(ok_split_dir),
            cur_name=ok_zip.name,
        )

        page._host.sched.tasks = {
            t_miss.id: t_miss,
            t_half_owned.id: t_half_owned,
            t_corrupt.id: t_corrupt,
            t_vol1.id: t_vol1,
            t_vol2.id: t_vol2,
        }
        page._sample_speed()

        for task, fpath in (
            (t_miss, miss_z01),
            (t_half_owned, mix_z01),
            (t_corrupt, bad_zip),
            (t_vol1, ok_z01),
            (t_vol2, ok_zip),
        ):
            _record_file(task, "ok", fpath, attempt=f"att-{task.id}", at=3000.0)
            task.status = DONE

        page._sample_speed()
        _flush(app)

        # Missing volume, half-owned split volume, and corrupt zip were NOT extracted and NOT trashed
        assert not (miss_dir / "broken_split").exists()
        assert not (mix_dir / "unowned_mix").exists()
        assert not (bad_dir / "corrupt").exists()
        assert bad_zip.is_file()
        assert mix_z01.is_file() and mix_zip.is_file()

        # Fully verified split archive WAS extracted once and ONLY its two owned volumes were trashed
        assert (ok_split_dir / "verified_pack" / "inside.txt").read_bytes() == b"verified-split-archive-ok!"
        assert {Path(p).resolve() for p in trashed} == {ok_z01.resolve(), ok_zip.resolve()}
    finally:
        _close_win(app, w)


# ==============================================================================
# B14: Queue pause vs Pause-All (running + non-pausable), single resume isolation
# ==============================================================================
def test_b14_distinguish_pause_queue_vs_pause_all_with_two_running_and_one_queued(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[FakeProc] = []

    def _popen(_cmd, **_kw):
        p = FakeProc([ev(t="total", n=10)], 0.0)
        made.append(p)
        return p

    monkeypatch.setattr(S.subprocess, "Popen", _popen)
    monkeypatch.setattr(S, "_kill_tree", lambda p: p.kill())

    w = _make_win(app, tmp_path, max_tasks=2)
    try:
        sched = w.host.sched
        sched.get_limits = lambda: (2, {"youtube": 2, "bilibili": 2})
        toasts: list[str] = []
        w.host.toast_requested.connect(toasts.append)

        # Enqueue 3 tasks with max_tasks=2 -> 2 RUNNING + 1 QUEUED
        r1 = sched.add(TaskSpec(url="https://youtube.com/watch?v=run1", platform="youtube", kind="single", out_dir=str(tmp_path)))
        r2 = sched.add(TaskSpec(url="https://www.bilibili.com/video/BV1run2", platform="bilibili", kind="single", out_dir=str(tmp_path)))
        q1 = sched.add(TaskSpec(url="https://youtube.com/watch?v=que1", platform="youtube", kind="single", out_dir=str(tmp_path)))
        r1.cur_name = "正在下载-1.mp4"
        r2.cur_name = "收尾封装中-2.mp4"
        q1.cur_name = "排队等待-3.mp4"

        assert _wait_until(app, lambda: r1.status == RUNNING and r2.status == RUNNING and q1.status == QUEUED)

        # 1) CapturePage "全部暂停" when r2 cannot be paused (non-pausable finalizing state):
        #    r1 (running) & q1 (queued) MUST become PAUSED; r2 stays RUNNING and MUST be reported as non-pausable!
        r2.can_pause = False  # type: ignore[attr-defined]
        w.switch_page("capture")
        toasts.clear()
        w.page_capture._toggle_global_pause()
        assert _wait_until(app, lambda: r1.status == PAUSED and q1.status == PAUSED, timeout=1.5), (
            f"expected r1 & q1 PAUSED on 全部暂停, got r1={r1.status}, r2={r2.status}, q1={q1.status}, toasts={toasts}"
        )
        assert r2.status == RUNNING
        assert sched.paused is True
        assert toasts, "expected pause-all toast from CapturePage"
        assert not any(m == "已暂停全部下载" for m in toasts), toasts
        assert any(("2" in m and "1" in m and ("无法暂停" in m or "不能暂停" in m) and "收尾封装中-2.mp4" in m) for m in toasts), toasts

        # Resume all from CapturePage -> back to 2 RUNNING + 1 QUEUED
        r2.can_pause = True  # type: ignore[attr-defined]
        w.page_capture._toggle_global_pause()
        assert _wait_until(
            app,
            lambda: sum(t.status == RUNNING for t in (r1, r2, q1)) == 2
            and sum(t.status == QUEUED for t in (r1, r2, q1)) == 1,
        )

        # 2) TransfersPage: Pause queue dispatch ONLY ("暂停排队"): running tasks keep running, queued task stays held,
        #    and UI MUST NEVER claim all transfers stopped!
        w.switch_page("transfers")
        page_tr = w.page_transfers
        toasts.clear()
        page_tr._pause_queue_only()
        _flush(app)

        assert sched.paused is True
        assert sum(t.status == RUNNING for t in (r1, r2, q1)) == 2
        assert sum(t.status == QUEUED for t in (r1, r2, q1)) == 1
        assert toasts, "expected queue-pause feedback toast"
        assert not any("已暂停全部下载" in m for m in toasts)
        assert any(("排队" in m and "1" in m and "2" in m) for m in toasts), toasts
        assert page_tr.pause_banner.isVisible()
        assert "2" in page_tr._pause_lbl.text() and "1" in page_tr._pause_lbl.text()

        # Resume queue dispatch ONLY: lifts sched.paused and reports affected queued count (1)
        toasts.clear()
        page_tr._resume_queue_only()
        _flush(app)
        assert sched.paused is False
        assert any("1" in m for m in toasts), toasts

        # 3) Full Pause All -> Resume All on TransfersPage (all 3 pausable -> 3 affected)
        toasts.clear()
        page_tr._pause_all_transfers()
        assert _wait_until(app, lambda: all(t.status == PAUSED for t in (r1, r2, q1)))
        assert any("3" in m for m in toasts), toasts
        page_tr.refresh()
        _maybe_grab_shot(app, w, "B14-pause-queue-vs-running.png")

        toasts.clear()
        page_tr._resume_all_transfers()
        assert _wait_until(app, lambda: sched.paused is False and any(t.status in (QUEUED, RUNNING) for t in (r1, r2, q1)))
        assert any("3" in m for m in toasts), toasts
    finally:
        _close_win(app, w)


def test_b14_platform_pause_single_task_resume_isolation_and_affected_counts(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[FakeProc] = []

    def _popen(_cmd, **_kw):
        p = FakeProc([ev(t="total", n=10)], 0.0)
        made.append(p)
        return p

    monkeypatch.setattr(S.subprocess, "Popen", _popen)
    monkeypatch.setattr(S, "_kill_tree", lambda p: p.kill())

    w = _make_win(app, tmp_path, max_tasks=4)
    try:
        sched = w.host.sched
        # Allow 2 concurrent YouTube + 2 concurrent Bilibili -> YouTube has 2 RUNNING + 1 QUEUED, Bilibili has 1 RUNNING
        sched.get_limits = lambda: (4, {"youtube": 2, "bilibili": 2})
        toasts: list[str] = []
        w.host.toast_requested.connect(toasts.append)

        yt1 = sched.add(TaskSpec(url="https://youtube.com/watch?v=yt1", platform="youtube", kind="single", out_dir=str(tmp_path)))
        yt2 = sched.add(TaskSpec(url="https://youtube.com/watch?v=yt2", platform="youtube", kind="single", out_dir=str(tmp_path)))
        yt3 = sched.add(TaskSpec(url="https://youtube.com/watch?v=yt3", platform="youtube", kind="single", out_dir=str(tmp_path)))
        bl1 = sched.add(TaskSpec(url="https://www.bilibili.com/video/BV1bili1", platform="bilibili", kind="single", out_dir=str(tmp_path)))
        yt1.cur_name = "YT-视频1.mp4"
        yt2.cur_name = "YT-视频2.mp4"
        yt3.cur_name = "YT-排队3.mp4"
        bl1.cur_name = "B站-独立运行.mp4"

        assert _wait_until(
            app,
            lambda: yt1.status == RUNNING and yt2.status == RUNNING and yt3.status == QUEUED and bl1.status == RUNNING,
        )

        w.switch_page("transfers")
        page = w.page_transfers

        # 1) Pause YouTube platform: affects 3 YouTube tasks (2 running + 1 queued), leaves Bilibili untouched
        n_paused = sched.pause_platform("youtube")
        assert n_paused == 3
        assert _wait_until(app, lambda: yt1.status == PAUSED and yt2.status == PAUSED and yt3.status == PAUSED)
        assert bl1.status == RUNNING
        assert "youtube" in sched.paused_platforms()

        # Add a 4th YouTube task while platform is paused -> stays QUEUED (held by platform pause)
        yt4 = sched.add(TaskSpec(url="https://youtube.com/watch?v=yt4", platform="youtube", kind="single", out_dir=str(tmp_path)))
        yt4.cur_name = "YT-新入队4.mp4"
        time.sleep(0.15)
        assert yt4.status == QUEUED

        # 2) Open Inspector on yt1 and click single-task "继续下载" (_on_row_action(yt1, "resume")):
        #    MUST resume ONLY yt1! YouTube platform MUST stay paused, yt2 & yt3 MUST stay PAUSED, yt4 MUST stay QUEUED!
        page.open_inspector(yt1)
        _flush(app)
        toasts.clear()
        page._on_row_action(yt1, "resume")
        assert _wait_until(app, lambda: yt1.status == RUNNING)
        time.sleep(0.25)  # give scheduler ticks a chance to verify yt2, yt3, yt4 do NOT wake up
        _flush(app)

        assert "youtube" in sched.paused_platforms(), "single-task resume must NOT lift platform pause"
        assert yt1.status == RUNNING
        assert yt2.status == PAUSED
        assert yt3.status == PAUSED
        assert yt4.status == QUEUED, "other queued task on paused platform must NOT be woken by single-task resume"
        assert bl1.status == RUNNING

        # Affected count for resuming YouTube platform is now 3 (yt2 PAUSED + yt3 PAUSED + yt4 QUEUED-held)
        assert sched.platform_resume_affected_count("youtube") == 3
        page.refresh()
        page.open_inspector(yt2)
        _flush(app)
        banner_btns = [b.text() for b in page.pause_banner.findChildren(QPushButton) if b.isVisible()]
        assert any("3" in txt for txt in banner_btns), banner_btns
        insp_btns = [b.text() for b in page.split_inspector.findChildren(QPushButton)]
        assert any("恢复平台" in txt and "3" in txt for txt in insp_btns), insp_btns

        _maybe_grab_shot(app, w, "B14-platform-pause-single-resume.png")

        # 3) Resume entire YouTube platform -> wakes yt2, yt3, yt4 and reports exact affected count (3)
        toasts.clear()
        page._on_row_action(yt2, "resume_platform")
        assert _wait_until(
            app,
            lambda: "youtube" not in sched.paused_platforms()
            and yt2.status in (RUNNING, QUEUED)
            and yt3.status in (RUNNING, QUEUED)
            and sum(t.status == RUNNING for t in (yt1, yt2, yt3, yt4)) == 2,
        )
        assert any("3" in m for m in toasts), toasts
    finally:
        _close_win(app, w)
