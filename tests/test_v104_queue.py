"""COZONE v1.0.4 queue persistence & task archive regression suite (A02 + B15)."""
from __future__ import annotations

import contextlib
import ctypes
import json
import msvcrt
import os
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import durable
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, PAUSED, QUEUED, TaskState
from cozone.core.settings import Settings, tasks_file
from cozone.gui import task_archive as TA
from cozone.gui.studio import engine_host as EH
from cozone.gui.studio.engine_host import StudioHost


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_settings(tmp_path: Path, *, archive_keep: int = 2000, archive_days: int = 30) -> Settings:
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    s = Settings(out_dir=str(out_dir), check_updates=False, restore_tasks=True)
    s.archive_keep = archive_keep
    s.archive_days = archive_days
    return s


def _make_task_dict(
    tid: str,
    url: str,
    *,
    platform: str = "youtube",
    kind: str = "single",
    status: str = DONE,
    ended: float = 100.0,
    out_dir: str = "",
) -> dict:
    spec = TaskSpec(id=tid, url=url, platform=platform, kind=kind, out_dir=out_dir)
    st = TaskState(spec=spec, status=status, ok=1 if status == DONE else 0)
    st.started = max(1.0, ended - 5.0)
    st.ended = ended if status == DONE else 0.0
    return st.to_dict()


def _new_host(s: Settings) -> StudioHost:
    host = StudioHost(s)
    # Pause background scheduler execution so queued admissions remain deterministic offline.
    host.sched.set_paused(True)
    return host


def _close_host(host: StudioHost) -> None:
    try:
        host.shutdown()
    except Exception:
        pass


@contextlib.contextmanager
def _hold_msvcrt_lock(path: Path):
    """Acquire a real Windows mandatory byte-range lock on ``path``."""
    fh = path.open("r+b")
    size = max(1, path.stat().st_size)
    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, size)
    locked = True

    def read_while_locked() -> bytes:
        fh.seek(0)
        return fh.read()

    def unlock() -> None:
        nonlocal locked
        if not locked:
            return
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, size)
        fh.close()
        locked = False

    try:
        yield unlock, read_while_locked
    finally:
        unlock()


@contextlib.contextmanager
def _hold_win32_exclusive_handle(path: Path):
    """Acquire a real Win32 CreateFileW handle with dwShareMode=0 (blocks even open('rb'))."""
    assert sys.platform == "win32"
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    k32 = ctypes.windll.kernel32
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int

    handle = k32.CreateFileW(
        str(path),
        GENERIC_READ | GENERIC_WRITE,
        0,  # dwShareMode = 0 -> exclusive lock
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    assert handle and handle != INVALID_HANDLE_VALUE, f"CreateFileW failed for {path}"
    closed = False

    def unlock() -> None:
        nonlocal closed
        if not closed:
            k32.CloseHandle(handle)
            closed = True

    try:
        yield unlock
    finally:
        unlock()


# ====================================================================== A02: read-only lock protection & delta merge


def test_a02_exclusive_lock_enters_readonly_and_protects_tasks_and_bak_on_force_save_and_exits(
    qapp, fresh_appdata, tmp_path
):
    now = time.time()
    s = _make_settings(tmp_path)
    tf = tasks_file()
    tf.parent.mkdir(parents=True, exist_ok=True)
    old_records = [
        _make_task_dict("old_done1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", status=DONE, ended=now - 100.0, out_dir=s.out_dir),
        _make_task_dict("old_pause", "https://www.bilibili.com/video/BV1GJ411x7h7", platform="bilibili", status=PAUSED, ended=0.0, out_dir=s.out_dir),
    ]
    tf.write_text(json.dumps(old_records, ensure_ascii=False), encoding="utf-8")
    bak = durable.bak_path(tf)
    bak_records = [old_records[0]]
    bak.write_text(json.dumps(bak_records, ensure_ascii=False), encoding="utf-8")

    orig_tf_bytes = tf.read_bytes()
    orig_bak_bytes = bak.read_bytes()

    with _hold_msvcrt_lock(tf) as (unlock, read_while_locked):
        # Crosses real durable.read_json retry loop under mandatory Windows file lock.
        host = _new_host(s)
        try:
            assert host.tasks_readonly is True
            status = host.queue_persistence_status()
            assert status["readonly"] is True
            assert status["lock_error"]
            assert status["pending_retry"] is True
            assert status["banner_text"]
            assert status["action_label"]

            readonly_notices = [n for n in host.notifications if n.key == "tasks.readonly"]
            assert readonly_notices, "StudioHost should emit a visible notification when entering read-only lock protection"
            assert readonly_notices[0].actions, "Read-only notice should carry a clickable retry action"

            # B05 admission return protocol must stay intact: (added: int, dup: int, errors: list[str]).
            ret = host.admit_text("https://x.com/nasa/status/1800000001")
            assert isinstance(ret, tuple) and len(ret) == 3
            added, dup, errs = ret
            assert (added, dup, errs) == (1, 0, [])

            # Normal save + tray-style force save while locked must never overwrite tasks.json or .bak.
            host.save_tasks(force=False)
            host.save_tasks(force=True)
            assert read_while_locked() == orig_tf_bytes
            assert bak.read_bytes() == orig_bak_bytes

            delta_path = host.tasks_delta_path()
            assert delta_path.is_file()
            staged = json.loads(delta_path.read_text(encoding="utf-8"))
            assert len(staged) == 1 and "1800000001" in staged[0]["spec"]["url"]

            # Even if the external lock releases right before exit (before user retried restore),
            # shutdown / force save must still respect read-only protection and never clobber tasks.json with partial memory.
            unlock()
            host.save_tasks(force=True)
            host.shutdown()
            assert tf.read_bytes() == orig_tf_bytes
            assert bak.read_bytes() == orig_bak_bytes
            assert delta_path.is_file()
        finally:
            _close_host(host)

    # Reopening after "unlock-then-exit" must preserve old tasks + .bak safety and merge the staged delta task once.
    host_after = _new_host(s)
    try:
        assert host_after.tasks_readonly is False
        urls = [st.spec.url for st in host_after.sched.tasks.values()]
        assert len(host_after.sched.tasks) == 3
        assert "old_done1" in host_after.sched.tasks and "old_pause" in host_after.sched.tasks
        assert sum("1800000001" in u for u in urls) == 1
        assert not host_after.tasks_delta_path().exists()
    finally:
        _close_host(host_after)


def test_a02_locked_add_exit_before_unlock_and_reopen_merges_without_duplicates(
    qapp, fresh_appdata, tmp_path
):
    now = time.time()
    s = _make_settings(tmp_path)
    tf = tasks_file()
    tf.parent.mkdir(parents=True, exist_ok=True)
    old_records = [
        _make_task_dict("old_yt001", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", status=DONE, ended=now - 120.0, out_dir=s.out_dir),
        _make_task_dict("old_bi002", "https://www.bilibili.com/video/BV1GJ411x7h7", platform="bilibili", status=PAUSED, ended=0.0, out_dir=s.out_dir),
    ]
    tf.write_text(json.dumps(old_records, ensure_ascii=False), encoding="utf-8")
    orig_tf_bytes = tf.read_bytes()

    # Use real Win32 share-mode exclusive handle (dwShareMode=0).
    with _hold_win32_exclusive_handle(tf):
        host1 = _new_host(s)
        try:
            assert host1.tasks_readonly is True
            added, dup, errs = host1.admit_text("https://x.com/nasa/status/1800000002")
            assert (added, dup, errs) == (1, 0, [])
            new_tid = next(iter(host1.sched.tasks.keys()))

            # Exit while lock is still held (tray force save + normal shutdown).
            host1.save_tasks(force=True)
            host1.shutdown()
            assert host1.tasks_delta_path().is_file()
        finally:
            _close_host(host1)

    # Confirm tasks.json bytes were untouched by locked session + force save + shutdown.
    assert tf.read_bytes() == orig_tf_bytes

    # Lock is now released; reopen must preserve old tasks and merge delta task without duplicates.
    host2 = _new_host(s)
    try:
        assert host2.tasks_readonly is False
        assert set(host2.sched.tasks.keys()) == {"old_yt001", "old_bi002", new_tid}
        assert not host2.tasks_delta_path().exists()

        saved = json.loads(tf.read_text(encoding="utf-8"))
        saved_ids = [d["spec"]["id"] for d in saved]
        assert len(saved_ids) == 3 and set(saved_ids) == {"old_yt001", "old_bi002", new_tid}
    finally:
        _close_host(host2)

    # Second reopen verifies delta will not re-merge or duplicate.
    host3 = _new_host(s)
    try:
        assert list(host3.sched.tasks.keys()) == ["old_yt001", "old_bi002", new_tid]
    finally:
        _close_host(host3)


def test_a02_online_retry_restore_merges_live_delta_and_emits_state_signal(
    qapp, fresh_appdata, tmp_path
):
    now = time.time()
    s = _make_settings(tmp_path)
    tf = tasks_file()
    tf.parent.mkdir(parents=True, exist_ok=True)
    old_records = [
        _make_task_dict("old_yt010", "https://www.youtube.com/watch?v=9bZkp7q19f0", status=DONE, ended=now - 150.0, out_dir=s.out_dir),
        _make_task_dict("old_x0020", "https://x.com/nasa/status/1800000010", platform="x", status=QUEUED, ended=0.0, out_dir=s.out_dir),
    ]
    tf.write_text(json.dumps(old_records, ensure_ascii=False), encoding="utf-8")

    state_events: list[dict] = []
    with _hold_msvcrt_lock(tf) as (unlock, _read_while_locked):
        host = _new_host(s)
        try:
            host.persistence_state_changed.connect(state_events.append)
            assert host.tasks_readonly is True

            added, dup, errs = host.admit_text("https://x.com/nasa/status/1800000099")
            assert (added, dup, errs) == (1, 0, [])
            new_tid = next(iter(host.sched.tasks.keys()))
            # Also admit the exact same URL as an already-unfinished task in locked tasks.json:
            # merge must fold the untouched duplicate into old_x0020 rather than creating two active tasks.
            added_dup, _, errs_dup = host.admit_text("https://x.com/nasa/status/1800000010")
            assert (added_dup, errs_dup) == (1, [])
            host.save_tasks(force=False)
            assert host.queue_persistence_status()["staged_count"] == 2

            # Retry while lock is STILL held -> fails cleanly, stays read-only, keeps staged tasks.
            res_locked = host.retry_restore_tasks(retries=1, max_wait=0.05)
            assert bool(res_locked) is False
            assert res_locked.ok is False and res_locked.readonly is True
            assert host.tasks_readonly is True
            assert new_tid in host.sched.tasks

            # Release lock and invoke the notification's built-in retry action callback -> merges without duplicates.
            unlock()
            readonly_notice = next(n for n in host.notifications if n.key == "tasks.readonly")
            readonly_notice.actions[0][1]()
            assert host.tasks_readonly is False
            assert host.queue_persistence_status()["readonly"] is False
            assert set(host.sched.tasks.keys()) == {"old_yt010", "old_x0020", new_tid}
            assert not host.tasks_delta_path().exists()
            assert any(ev.get("readonly") is False for ev in state_events)

            # Calling retry_restore_tasks() again after recovery is idempotent and creates no duplicates.
            res_again = host.retry_restore_tasks()
            assert bool(res_again) is True
            assert len(host.sched.tasks) == 3

            saved = json.loads(tf.read_text(encoding="utf-8"))
            assert [d["spec"]["id"] for d in saved] == ["old_yt010", "old_x0020", new_tid]
        finally:
            _close_host(host)


# ====================================================================== B15: ID-idempotent archive & 2-phase commit


def test_b15_two_finished_keep_one_double_force_save_is_idempotent_by_task_id(
    qapp, fresh_appdata, tmp_path
):
    now = time.time()
    s = _make_settings(tmp_path, archive_keep=1, archive_days=30)
    tf = tasks_file()
    tf.parent.mkdir(parents=True, exist_ok=True)
    t1 = _make_task_dict("b15_done1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", status=DONE, ended=now - 200.0, out_dir=s.out_dir)
    t2 = _make_task_dict("b15_done2", "https://www.youtube.com/watch?v=9bZkp7q19f0", status=DONE, ended=now - 50.0, out_dir=s.out_dir)
    tf.write_text(json.dumps([t1, t2], ensure_ascii=False), encoding="utf-8")

    host = _new_host(s)
    try:
        assert set(host.sched.tasks.keys()) == {"b15_done1", "b15_done2"}

        # Consecutive force saves must archive b15_done1 exactly once and keep b15_done2 in main snapshot.
        host.save_tasks(force=True)
        host.save_tasks(force=True)

        # Direct idempotent append with the same task ID must also not append a duplicate JSONL line.
        assert TA.append_archive([t1], now=now) == 1

        arch_lines = [json.loads(ln) for ln in TA.archive_file().read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert [d["spec"]["id"] for d in arch_lines] == ["b15_done1"]
        assert [d["spec"]["id"] for d in TA.read_archive()] == ["b15_done1"]

        saved = json.loads(tf.read_text(encoding="utf-8"))
        assert [d["spec"]["id"] for d in saved] == ["b15_done2"]
        assert list(host.sched.tasks.keys()) == ["b15_done2"]
    finally:
        _close_host(host)


def test_b15_archive_append_failure_zero_or_oserror_keeps_tasks_and_is_retryable(
    qapp, fresh_appdata, tmp_path, monkeypatch
):
    now = time.time()
    s = _make_settings(tmp_path, archive_keep=1, archive_days=30)
    tf = tasks_file()
    tf.parent.mkdir(parents=True, exist_ok=True)
    t1 = _make_task_dict("b15_fail1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", status=DONE, ended=now - 300.0, out_dir=s.out_dir)
    t2 = _make_task_dict("b15_fail2", "https://www.youtube.com/watch?v=9bZkp7q19f0", status=DONE, ended=now - 60.0, out_dir=s.out_dir)
    tf.write_text(json.dumps([t1, t2], ensure_ascii=False), encoding="utf-8")

    host = _new_host(s)
    real_append = EH.append_archive
    try:
        # Case 1: append_archive returns 0 -> main snapshot MUST retain both b15_fail1 and b15_fail2.
        monkeypatch.setattr(EH, "append_archive", lambda rows, *a, **k: 0)
        host.save_tasks(force=True)

        saved_after_zero = json.loads(tf.read_text(encoding="utf-8"))
        assert {d["spec"]["id"] for d in saved_after_zero} == {"b15_fail1", "b15_fail2"}
        assert set(host.sched.tasks.keys()) == {"b15_fail1", "b15_fail2"}
        st_zero = host.queue_persistence_status()
        assert st_zero["archive_error"]
        assert st_zero["pending_retry"] is True
        assert any(n.key == "tasks.archive" for n in host.notifications)

        # Case 2: append_archive raises OSError -> still retains both tasks, failure visible.
        def _raise_oserror(rows, *a, **k):
            raise OSError("simulated archive disk full")

        monkeypatch.setattr(EH, "append_archive", _raise_oserror)
        host.save_tasks(force=True)

        saved_after_err = json.loads(tf.read_text(encoding="utf-8"))
        assert {d["spec"]["id"] for d in saved_after_err} == {"b15_fail1", "b15_fail2"}
        assert set(host.sched.tasks.keys()) == {"b15_fail1", "b15_fail2"}
        assert host.queue_persistence_status()["archive_error"]

        # Retry after restoring real append_archive -> archives b15_fail1 once, trims main table to b15_fail2.
        monkeypatch.setattr(EH, "append_archive", real_append)
        assert host.retry_persistence() is True
        assert host.queue_persistence_status()["archive_error"] == ""
        assert [d["spec"]["id"] for d in TA.read_archive()] == ["b15_fail1"]
        assert [d["spec"]["id"] for d in json.loads(tf.read_text(encoding="utf-8"))] == ["b15_fail2"]
        assert list(host.sched.tasks.keys()) == ["b15_fail2"]
    finally:
        monkeypatch.setattr(EH, "append_archive", real_append)
        _close_host(host)


def test_b15_main_table_commit_failure_is_visible_and_retry_or_reopen_has_no_duplicates(
    qapp, fresh_appdata, tmp_path, monkeypatch
):
    now = time.time()
    s = _make_settings(tmp_path, archive_keep=1, archive_days=30)
    tf = tasks_file()
    tf.parent.mkdir(parents=True, exist_ok=True)
    t1 = _make_task_dict("b15_main1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", status=DONE, ended=now - 300.0, out_dir=s.out_dir)
    t2 = _make_task_dict("b15_main2", "https://www.youtube.com/watch?v=9bZkp7q19f0", status=DONE, ended=now - 60.0, out_dir=s.out_dir)
    tf.write_text(json.dumps([t1, t2], ensure_ascii=False), encoding="utf-8")

    host = _new_host(s)
    real_atomic_write = durable.atomic_write_text
    try:
        # Archive write succeeds, but main table tasks.json commit raises OSError.
        def _fail_tasks_write(path: Path, text: str, *a, **k):
            if Path(path) == tf:
                raise OSError("simulated main table commit failure")
            return real_atomic_write(path, text, *a, **k)

        monkeypatch.setattr(durable, "atomic_write_text", _fail_tasks_write)
        host.save_tasks(force=True)

        # Archive already received b15_main1; main table file on disk still has [t1, t2]; failure is visible.
        assert [d["spec"]["id"] for d in TA.read_archive()] == ["b15_main1"]
        assert {d["spec"]["id"] for d in json.loads(tf.read_text(encoding="utf-8"))} == {"b15_main1", "b15_main2"}
        st_err = host.queue_persistence_status()
        assert st_err["save_error"]
        assert st_err["pending_retry"] is True
        assert any(n.key == "tasks.save" for n in host.notifications)

        # Retry after restoring atomic_write_text -> commits [b15_main2] to tasks.json WITHOUT duplicating b15_main1 in archive!
        monkeypatch.setattr(durable, "atomic_write_text", real_atomic_write)
        assert host.retry_persistence() is True
        assert host.queue_persistence_status()["save_error"] == ""

        arch_lines = [json.loads(ln) for ln in TA.archive_file().read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert [d["spec"]["id"] for d in arch_lines] == ["b15_main1"]
        assert [d["spec"]["id"] for d in json.loads(tf.read_text(encoding="utf-8"))] == ["b15_main2"]
        assert list(host.sched.tasks.keys()) == ["b15_main2"]
    finally:
        monkeypatch.setattr(durable, "atomic_write_text", real_atomic_write)
        _close_host(host)


def test_b15_crash_between_archive_and_main_commit_recovers_on_reopen_without_cleaning_history(
    qapp, fresh_appdata, tmp_path, monkeypatch
):
    now = time.time()
    s = _make_settings(tmp_path, archive_keep=1, archive_days=30)
    tf = tasks_file()
    tf.parent.mkdir(parents=True, exist_ok=True)

    # Seed historical archive with valid record, legacy duplicate IDs, and a corrupt historical line.
    af = TA.archive_file()
    hist_ok = dict(
        _make_task_dict("hist_0001", "https://x.com/nasa/status/10", platform="x", status=DONE, ended=now - 900.0, out_dir=s.out_dir),
        archived_at=now - 800.0,
    )
    hist_dup_old = dict(
        _make_task_dict("hist_dup1", "https://x.com/nasa/status/20", platform="x", status=DONE, ended=now - 700.0, out_dir=s.out_dir),
        message="older_copy",
        archived_at=now - 600.0,
    )
    hist_dup_new = dict(
        _make_task_dict("hist_dup1", "https://x.com/nasa/status/20", platform="x", status=DONE, ended=now - 700.0, out_dir=s.out_dir),
        message="newer_copy",
        archived_at=now - 500.0,
    )
    historical_prefix = (
        json.dumps(hist_ok, ensure_ascii=False) + "\n"
        + "{corrupt_historical_line_must_not_be_deleted\n"
        + json.dumps(hist_dup_old, ensure_ascii=False) + "\n"
        + json.dumps(hist_dup_new, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    af.write_bytes(historical_prefix)

    t1 = _make_task_dict("b15_crash1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", status=DONE, ended=now - 200.0, out_dir=s.out_dir)
    t2 = _make_task_dict("b15_crash2", "https://www.youtube.com/watch?v=9bZkp7q19f0", status=DONE, ended=now - 40.0, out_dir=s.out_dir)
    tf.write_text(json.dumps([t1, t2], ensure_ascii=False), encoding="utf-8")

    class _SimulatedProcessCrash(BaseException):
        pass

    host1 = _new_host(s)
    real_atomic_write = durable.atomic_write_text
    try:
        def _crash_before_main_commit(path: Path, text: str, *a, **k):
            if Path(path) == tf:
                raise _SimulatedProcessCrash("abrupt exit right after append_archive before tasks.json commit")
            return real_atomic_write(path, text, *a, **k)

        monkeypatch.setattr(durable, "atomic_write_text", _crash_before_main_commit)
        with pytest.raises(_SimulatedProcessCrash):
            host1.save_tasks(force=True)

        # Intermediate crashed state on disk: b15_crash1 is in archive AND still in tasks.json.
        assert {d["spec"]["id"] for d in json.loads(tf.read_text(encoding="utf-8"))} == {"b15_crash1", "b15_crash2"}
    finally:
        monkeypatch.setattr(durable, "atomic_write_text", real_atomic_write)
        # Stop host1 timers without letting shutdown overwrite our crashed disk state before reopen test.
        host1._exit_saved = True
        _close_host(host1)

    # Reopen after crash: reconciles half-committed archive without duplicating or cleaning historical data.
    host2 = _new_host(s)
    try:
        raw_arch_bytes = af.read_bytes()
        assert raw_arch_bytes.startswith(historical_prefix), "Historical archive bytes must not be altered or purged"
        tail_lines = [
            json.loads(ln)
            for ln in raw_arch_bytes[len(historical_prefix):].decode("utf-8").splitlines()
            if ln.strip()
        ]
        assert [d["spec"]["id"] for d in tail_lines] == ["b15_crash1"]

        active_ids = list(host2.sched.tasks.keys())
        archived_rows = TA.read_archive()
        archived_ids = [d["spec"]["id"] for d in archived_rows]

        assert active_ids == ["b15_crash2"]
        assert archived_ids == ["b15_crash1", "hist_dup1", "hist_0001"]
        assert next(d for d in archived_rows if d["spec"]["id"] == "hist_dup1")["message"] == "newer_copy"
        assert set(active_ids).isdisjoint(archived_ids)
        assert [d["spec"]["id"] for d in json.loads(tf.read_text(encoding="utf-8"))] == ["b15_crash2"]
    finally:
        _close_host(host2)


def test_a02_b15_studio_notifications_and_palette_recovery_ui(qapp, fresh_appdata, tmp_path, monkeypatch):
    """Verify StudioWindow surfaces A02 read-only & B15 archive-failure notices + retry actions."""
    from cozone.gui.studio.window import StudioWindow

    now = time.time()
    s = _make_settings(tmp_path, archive_keep=1)
    tf = tasks_file()
    tf.parent.mkdir(parents=True, exist_ok=True)
    old_records = [
        _make_task_dict("ui_done1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", status=DONE, ended=now - 200.0, out_dir=s.out_dir),
        _make_task_dict("ui_done2", "https://www.youtube.com/watch?v=9bZkp7q19f0", status=DONE, ended=now - 20.0, out_dir=s.out_dir),
    ]
    tf.write_text(json.dumps(old_records, ensure_ascii=False), encoding="utf-8")

    shots_dir = os.environ.get("V104_SHOTS", "").strip()

    with _hold_msvcrt_lock(tf) as (unlock, _read_locked):
        win = StudioWindow(s)
        win.host.sched.set_paused(True)
        win.resize(1280, 780)
        win.show()
        QApplication.processEvents()
        try:
            assert win.host.tasks_readonly is True
            palette_labels = [lbl for lbl, _h, _fn in win._palette_commands()]
            assert "队列 · 重试队列与归档持久化" in palette_labels

            win._open_notifications_drawer()
            QApplication.processEvents()
            if shots_dir:
                out_a02 = Path(shots_dir) / "A02-readonly-notice.png"
                out_a02.parent.mkdir(parents=True, exist_ok=True)
                assert win.grab().save(str(out_a02))
            win.drawer.dismiss()
            QApplication.processEvents()

            unlock()
            assert win.host.retry_persistence() is True
            assert win.host.tasks_readonly is False

            # Now inject B15 archive append failure and verify visible retry notice in drawer.
            def _deny_archive(_items, **_kw):
                raise OSError("Permission denied: archive.jsonl")

            monkeypatch.setattr(EH, "append_archive", _deny_archive)
            win.host.admit_text("https://x.com/nasa/status/1800000999")
            win.host.admit_text("https://x.com/nasa/status/1800001000")
            for idx, st in enumerate(win.host.sched.tasks.values()):
                st.status = DONE
                st.ended = now + idx
            win.host.save_tasks(force=True)
            QApplication.processEvents()
            assert win.host.queue_persistence_status()["archive_error"]

            win._open_notifications_drawer()
            QApplication.processEvents()
            if shots_dir:
                out_b15 = Path(shots_dir) / "B15-archive-retry-notice.png"
                assert win.grab().save(str(out_b15))
            win.drawer.dismiss()
        finally:
            win._shut = True
            _close_host(win.host)
            win.close()
