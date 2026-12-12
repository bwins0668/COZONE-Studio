"""COZONE v1.0.5 S21 regression suite: BulkQueue WAL deterministic drain, task log redaction & monotonic clock tolerance."""
from __future__ import annotations

import errno
import gc
import logging
import os
import shutil
import sqlite3
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from cozone.core import bulk_queue as BQ
from cozone.core import scheduler as S
from cozone.core import scheduler_runner as SR
from cozone.core import task_state as TS
from cozone.core.bulk_queue import BulkQueue
from cozone.core.errors import ErrorKind
from cozone.core.models import TaskOptions, TaskSpec
from tests.test_scheduler_reliability import FakeProc, ev


class VirtualClock:
    """Thread-safe deterministic virtual clock (supports Windows 15.625ms tick simulation)."""

    def __init__(self, initial: float = 100000.0):
        self._lock = threading.Lock()
        self._t = float(initial)

    def __call__(self) -> float:
        with self._lock:
            return self._t

    def set(self, value: float) -> float:
        with self._lock:
            self._t = float(value)
            return self._t

    def advance(self, delta: float) -> float:
        with self._lock:
            self._t += float(delta)
            return self._t


def _links(count: int, start: int = 0) -> str:
    return "\n".join(f"https://x.com/user{i}/status/{1000000 + i}" for i in range(start, start + count))


# ============================================================================
# 1. BulkQueue SQLite WAL deterministic drain & multi-thread connection close
# ============================================================================


def test_bulk_queue_multithread_wal_close_and_rmtree_under_gc_disable(tmp_path: Path) -> None:
    db_dir = tmp_path / "bulk_mt_gc_off"
    db_path = db_dir / "bulk_queue.sqlite3"
    q = BulkQueue(db_path)
    q.ensure_v016_schema()
    q.ensure_v017_schema()
    q.ensure_v018_schema()

    batch = q.import_text(_links(40))
    batch_id = batch["id"]
    errors: list[BaseException] = []
    ready_barrier = threading.Barrier(4)
    keep_alive_stop = threading.Event()

    def kept_writer(idx: int) -> None:
        try:
            q.keep_connection()
            ready_barrier.wait(timeout=5.0)
            items = q.claim(3)
            for item in items:
                q.save_state(item.id, {"status": "running", "worker": idx})
                q.settle(item.id, "done")
            q.note_start("x", 1000.0 + idx, 5.0, day="2026-12-12")
            # Intentionally do NOT call drop_connection(): close() must drain cross-thread kept handles.
            keep_alive_stop.wait(timeout=10.0)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader_worker() -> None:
        try:
            ready_barrier.wait(timeout=5.0)
            for _ in range(5):
                counts = q.platform_counts(batch_id)
                assert "x" in counts
                q.summary()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    gc_was_enabled = gc.isenabled()
    gc.disable()
    threads: list[threading.Thread] = []
    try:
        # Spawn 3 kept-connection writer threads (still alive during close!) + 1 reader thread.
        for i in range(3):
            t = threading.Thread(target=kept_writer, args=(i,), daemon=True)
            t.start()
            threads.append(t)
        rt = threading.Thread(target=reader_worker, daemon=True)
        rt.start()
        threads.append(rt)

        rt.join(timeout=10.0)
        assert not rt.is_alive()
        # Give kept writers a brief moment to finish their DB writes before sleeping on keep_alive_stop.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and q.counts(batch_id)["done"] < 9:
            time.sleep(0.01)
        assert q.counts(batch_id)["done"] >= 9
        assert not errors, errors

        # Even while worker threads remain alive with thread-local references AND gc is disabled,
        # close() MUST checkpoint WAL and close every tracked SQLite handle across threads.
        assert q._read_conn is not None
        assert len(q._connections) >= 4  # 3 kept rw conns + 1 read_conn

        q.close()
        assert q._read_conn is None
        assert len(q._connections) == 0

        # Immediate rmtree on Windows under gc.disable() must succeed with ZERO PermissionError.
        shutil.rmtree(db_dir)
        assert not db_dir.exists()

        # Idempotent second close() after directory deletion must neither raise nor recreate files.
        q.close()
        assert not db_dir.exists()
    finally:
        keep_alive_stop.set()
        for t in threads:
            t.join(timeout=5.0)
        if gc_was_enabled:
            gc.enable()


def test_bulk_queue_context_manager_drains_wal_and_propagates_exceptions(tmp_path: Path) -> None:
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        db_dir = tmp_path / "bulk_ctx_ok"
        with BulkQueue(db_dir / "q.sqlite3") as q:
            q.keep_connection()
            b = q.import_text(_links(5))
            assert q.platform_counts(b["id"])["x"]["pending"] == 5
        # Exiting context manager must have closed all connections and drained WAL.
        assert q._read_conn is None
        assert len(q._connections) == 0
        shutil.rmtree(db_dir)
        assert not db_dir.exists()

        db_dir2 = tmp_path / "bulk_ctx_err"
        with pytest.raises(RuntimeError, match="expected boom"):
            with BulkQueue(db_dir2 / "q2.sqlite3") as q2:
                q2.keep_connection()
                b2 = q2.import_text(_links(3, start=20))
                q2.platform_counts(b2["id"])
                raise RuntimeError("expected boom")
        assert q2._read_conn is None
        assert len(q2._connections) == 0
        shutil.rmtree(db_dir2)
        assert not db_dir2.exists()
    finally:
        if gc_was_enabled:
            gc.enable()


def test_bulk_queue_close_degrades_safely_when_busy_or_readonly(tmp_path: Path) -> None:
    # 1. Busy external EXCLUSIVE lock: close() must remain non-blocking and must not raise.
    busy_dir = tmp_path / "bulk_busy"
    q_busy = BulkQueue(busy_dir / "busy.sqlite3")
    q_busy.keep_connection()
    b = q_busy.import_text(_links(4, start=100))
    q_busy.platform_counts(b["id"])

    ext = sqlite3.connect(str(q_busy.path), timeout=5.0, isolation_level=None)
    try:
        ext.execute("BEGIN EXCLUSIVE")
        t0 = time.monotonic()
        q_busy.close()
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"close() blocked on busy WAL checkpoint: {elapsed:.3f}s"
        assert q_busy._read_conn is None
        assert len(q_busy._connections) == 0
    finally:
        try:
            ext.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        ext.close()
    shutil.rmtree(busy_dir)
    assert not busy_dir.exists()

    # 2. Read-only DB file: close() must safely degrade WAL checkpoint without raising.
    ro_dir = tmp_path / "bulk_ro"
    q_ro = BulkQueue(ro_dir / "ro.sqlite3")
    q_ro.keep_connection()
    b_ro = q_ro.import_text(_links(2, start=200))
    q_ro.platform_counts(b_ro["id"])
    os.chmod(q_ro.path, stat.S_IREAD)
    try:
        q_ro.close()
        assert q_ro._read_conn is None
        assert len(q_ro._connections) == 0
    finally:
        os.chmod(q_ro.path, stat.S_IWRITE | stat.S_IREAD)
    shutil.rmtree(ro_dir)
    assert not ro_dir.exists()


def test_bulk_queue_reader_only_close_drains_wal_and_reopens_transparently(tmp_path: Path) -> None:
    db_dir = tmp_path / "bulk_reopen"
    q = BulkQueue(db_dir / "reopen.sqlite3")
    b = q.import_text(_links(3, start=300))
    # Open long-lived _read_conn first, then perform a per-call write so -wal exists while reader is open.
    assert q.platform_counts(b["id"])["x"]["pending"] == 3
    item = q.claim(1)[0]
    q.settle(item.id, "done")
    assert q._read_conn is not None
    wal_path = Path(f"{q.path}-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 0

    q.close()
    assert q._read_conn is None
    assert len(q._connections) == 0
    assert not wal_path.exists() or wal_path.stat().st_size == 0

    # Backward compatibility: queue transparently reopens on subsequent use.
    assert q.counts(b["id"])["done"] == 1
    assert q.platform_counts(b["id"])["x"]["done"] == 1
    q.close()

    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        shutil.rmtree(db_dir)
        assert not db_dir.exists()
    finally:
        if gc_was_enabled:
            gc.enable()


# ============================================================================
# 2. Task log OSError isolation & proxy/token redaction
# ============================================================================


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: OSError(errno.ENOSPC, "No space left on device"),
        lambda: PermissionError(errno.EACCES, "Permission denied"),
    ],
)
def test_write_log_isolates_oserror_without_crashing_or_corrupting_task_fsm(
    tmp_path: Path, fresh_appdata: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, exc_factory
) -> None:
    log_root = tmp_path / "isolated_logs"
    monkeypatch.setattr(TS, "logs_dir", lambda: log_root)

    real_write_text = Path.write_text

    def failing_write_text(self: Path, *args, **kwargs):
        if str(self).startswith(str(log_root)):
            raise exc_factory()
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", failing_write_text)

    # Direct _write_log must swallow OSError cleanly and log a warning without mutating TaskState.
    sp = TaskSpec(url="https://x.com/nasa/status/9001", platform="x", kind="single", out_dir=str(tmp_path))
    st = TS.TaskState(spec=sp, status=TS.DONE, ok=3, skip=1, fail=0, message="完成：新下载 3，已存在 1", started=10.0, ended=20.0)
    st.logs.append(("12:00:00", "info", "all done"))
    with caplog.at_level(logging.WARNING, logger="cozone.task_state"):
        TS._write_log(st)
    assert st.status == TS.DONE
    assert st.ok == 3 and st.skip == 1 and st.message == "完成：新下载 3，已存在 1"
    assert any("日志" in rec.getMessage() for rec in caplog.records)

    # End-to-end inside Scheduler._finish_guard: OSError from task log write must NEVER flip DONE -> FAILED/QUEUED!
    changes: list[TS.TaskState] = []
    sched = S.Scheduler(lambda: (0, {}), changes.append, auto_retry=lambda: 2)
    sched.set_paused(True)
    try:
        st2 = sched.add(TaskSpec(url="https://x.com/nasa/status/9002", platform="x", kind="single", out_dir=str(tmp_path)))
        st2.status = S.RUNNING
        st2.ok = 2
        st2.total = 2
        sched._finish_guard(st2, [], False, completed=True, root_ok=True)
        assert st2.status == S.DONE
        assert st2.ok == 2
        assert st2.retries == 0
        assert "内部错误" not in st2.message
        assert st2 in changes
    finally:
        sched.shutdown()


def test_task_log_and_error_strings_redact_proxy_creds_and_sensitive_tokens(
    tmp_path: Path, fresh_appdata: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_root = tmp_path / "redacted_logs"
    monkeypatch.setattr(TS, "logs_dir", lambda: log_root)

    secrets = [
        "alice_proxy",
        "SuperSecretPass99",
        "socks_user",
        "SocksPass!42",
        "ipv6_user",
        "Ipv6Pass#7",
        "TokSecretVal1",
        "AuthSecretVal2",
        "SigSecretVal3",
        "KeySecretVal4",
        "CookieSecretVal5",
        "JwtSecretVal6",
        "SessSecretVal7",
        "ApiKeyCamel8",
        "BearerHeaderSecret9",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
    ]

    raw_url = (
        "https://cdn.example.test/watch?v=dQw4w9WgXcQ"
        "&token=TokSecretVal1&auth=AuthSecretVal2&sig=SigSecretVal3"
        "&key=KeySecretVal4&cookie=CookieSecretVal5&jwt=JwtSecretVal6"
        "&session=SessSecretVal7&apiKey=ApiKeyCamel8&keyword=cats&author=bob"
    )
    proxy_err = (
        "ProxyError via http://alice_proxy:SuperSecretPass99@127.0.0.1:7890/api "
        "and socks5h://socks_user:SocksPass!42@proxy.internal:1080 "
        "and http://ipv6_user:Ipv6Pass#7@[2001:db8::1]:8080/v1 "
        f"fetching {raw_url} "
        "Authorization: Bearer BearerHeaderSecret9 "
        "raw=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )

    # 1. Direct helper preserves safe URLs / paths (@username, non-sensitive params) while stripping secrets.
    safe_url = "https://www.youtube.com/@nasa/videos?v=dQw4w9WgXcQ&keyword=cats&author=bob"
    assert TS.redact_sensitive_url(safe_url) == safe_url
    assert TS.redact_sensitive_text(safe_url) == safe_url

    redacted = TS.redact_sensitive_text(proxy_err)
    for secret in secrets:
        assert secret not in redacted, f"secret {secret!r} leaked in: {redacted}"
    assert "http://[redacted]@127.0.0.1:7890/api" in redacted
    assert "socks5h://[redacted]@proxy.internal:1080" in redacted
    assert "http://[redacted]@[2001:db8::1]:8080/v1" in redacted
    assert "v=dQw4w9WgXcQ" in redacted
    assert "keyword=cats" in redacted
    assert "author=bob" in redacted

    # 2. Scheduler finish + per-task log file + serialized state must redact all secrets while keeping spec.url intact.
    sched = S.Scheduler(lambda: (0, {}), lambda _st: None, auto_retry=lambda: 0)
    sched.set_paused(True)
    try:
        sp = TaskSpec(url=raw_url, platform="sites", kind="single", out_dir=str(tmp_path), options=TaskOptions())
        st = sched.add(sp)
        st.status = S.RUNNING
        st.started = 1.0
        sched._log(st, "error", proxy_err)
        sched._finish_guard(st, [proxy_err], False, kind=ErrorKind.PERMANENT, root_ok=True, completed=True)

        assert st.status == S.FAILED
        # Executable TaskSpec URL must NEVER be mutated!
        assert st.spec.url == raw_url
        assert st.to_dict()["spec"]["url"] == raw_url

        log_files = list(log_root.rglob("*.log"))
        assert len(log_files) == 1
        log_text = log_files[0].read_text("utf-8")
        serialized_msg = st.to_dict()["message"]
        in_mem_logs = "\n".join(m for _, _, m in st.logs)

        for surface_name, surface in (
            ("log_file", log_text),
            ("state.message", st.message),
            ("to_dict.message", serialized_msg),
            ("state.logs", in_mem_logs),
        ):
            for secret in secrets:
                assert secret not in surface, f"secret {secret!r} leaked in {surface_name}: {surface}"
        assert "v=dQw4w9WgXcQ" in log_text
        assert "127.0.0.1:7890" in log_text
    finally:
        sched.shutdown()


# ============================================================================
# 3. Monotonic clock tolerance (1e-6) & deterministic injected-clock tests
# ============================================================================


def test_task_state_probe_cache_and_speed_windows_respect_1e6_clock_tolerance() -> None:
    assert TS.CLOCK_TOLERANCE == pytest.approx(1e-6)
    clk = VirtualClock(100000.0)
    cache = TS.ProbeCache(ttl=30.0, clock=clk)
    calls = 0

    def probe():
        nonlocal calls
        calls += 1
        return f"val-{calls}"

    assert cache.get("k", probe) == "val-1"
    assert calls == 1

    # Clearly inside TTL -> hit
    clk.set(100000.0 + 29.999)
    assert cache.get("k", probe) == "val-1"
    assert calls == 1

    # Within 1e-6 of TTL expiry (simulates float subtraction drift 29.9999995) -> expires deterministically!
    clk.set(100000.0 + 30.0 - 5e-7)
    assert cache.get("k", probe) == "val-2"
    assert calls == 2

    # Speed window tolerance on TaskState.current_speed / current_up_speed
    sp = TaskSpec(url="https://x.com/u/status/1", platform="x", kind="single", out_dir=".")
    st = TS.TaskState(spec=sp, status=TS.RUNNING, speed=1234.0, last_bytes_at=100000.0)
    assert st.current_speed(now=100000.0 + TS.SPEED_WINDOW + 5e-7) == 1234.0
    assert st.current_speed(now=100000.0 + TS.SPEED_WINDOW + 1e-3) == 0.0

    st.xfer_at = 100000.0
    st.xfer_down = 5000.0
    st.xfer_up = 2500.0
    assert st.current_speed(now=100000.0 + TS.XFER_SPEED_WINDOW + 5e-7) == 5000.0
    assert st.current_up_speed(now=100000.0 + TS.XFER_SPEED_WINDOW + 5e-7) == 2500.0
    assert st.current_speed(now=100000.0 + TS.XFER_SPEED_WINDOW + 1e-3) == 0.0
    assert st.current_up_speed(now=100000.0 + TS.XFER_SPEED_WINDOW + 1e-3) == 0.0


def test_scheduler_runner_monotonic_and_clock_boundaries_with_injected_clock(
    tmp_path: Path, fresh_appdata: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert SR.CLOCK_TOLERANCE == pytest.approx(1e-6)
    wall = VirtualClock(1_800_000_000.0)
    mono = VirtualClock(100000.3)

    changes: list[TS.TaskState] = []
    sched = S.Scheduler(lambda: (0, {}), changes.append, auto_retry=lambda: 0)
    sched.set_paused(True)
    sched.clock = wall
    sched.monotonic_clock = mono
    sched.check_updates = lambda: True
    sched.last_update_time = lambda: 0.0
    try:
        sp = TaskSpec(url="https://x.com/u/status/55", platform="x", kind="single", out_dir=str(tmp_path))
        st = sched.add(sp)
        st.status = S.RUNNING

        # 1. _track_bytes: 100000.5 - 100000.3 in float64 is 0.19999999999708962 (< 0.2)!
        #    With 1e-6 clock tolerance, speed MUST still update cleanly.
        sched._track_bytes(st, {"name": "a.mp4", "done": 1000, "total": 10000})
        assert st.speed == 0.0
        mono.set(100000.5)
        sched._track_bytes(st, {"name": "a.mp4", "done": 2000, "total": 10000})
        assert st.speed == pytest.approx(5000.0, rel=1e-4)

        # History sample at SPEED_WINDOW + 5e-7 stays in window (not prematurely evicted).
        mono.set(100000.3 + TS.SPEED_WINDOW + 5e-7)
        sched._track_bytes(st, {"name": "a.mp4", "done": 5000, "total": 10000})
        assert len(st._hist) == 3

        # 2. _run_attempt bytes UI throttle (0.3s): 100000.6 - 100000.3 = 0.29999999998835847 < 0.3!
        #    With 1e-6 tolerance, the bytes event at 100000.6 MUST push on_change without waiting another tick.
        mono_steps = iter([100000.3, 100000.3, 100000.3, 100000.3, 100000.6, 100000.6, 100000.6, 100000.6])
        last_val = [100000.3]

        def step_mono() -> float:
            try:
                last_val[0] = next(mono_steps)
            except StopIteration:
                pass
            return last_val[0]

        sched.monotonic_clock = step_mono
        fake_proc = FakeProc(
            [
                ev(t="total", n=1),
                ev(t="bytes", name="v.mp4", done=500, total=1000),
                ev(t="file", status="ok", path=str(tmp_path / "v.mp4")),
                ev(t="done"),
            ]
        )
        fake_proc._done.set()
        monkeypatch.setattr(S, "spawn_worker", lambda _job, **_kw: fake_proc)
        monkeypatch.setattr(S, "feed_spec", lambda _proc, _spec: None)

        push_times: list[float] = []
        sched.on_change = lambda _st: push_times.append(last_val[0])
        st_run = sched.add(TaskSpec(url="https://x.com/u/status/56", platform="x", kind="single", out_dir=str(tmp_path)))
        st_run.status = S.RUNNING
        sched._run(st_run)
        assert st_run.status == S.DONE
        assert 100000.6 in push_times, f"expected bytes push at 100000.6s boundary, got {push_times}"

        # 3. _may_notify & _may_auto_update & _platform_failure window boundaries with 1e-6 tolerance
        sched.monotonic_clock = mono
        t_base = 1_800_000_000.0
        assert sched._may_notify("x", t_base) is True
        assert sched._may_notify("x", t_base + S.NOTICE_EVERY - 0.01) is False
        assert sched._may_notify("x", t_base + S.NOTICE_EVERY - 5e-7) is True

        sched._last_auto_update["gallery-dl"] = t_base
        assert sched._may_auto_update(t_base + S.UPDATE_COOLDOWN - 0.01, "x") is False
        assert sched._may_auto_update(t_base + S.UPDATE_COOLDOWN - 5e-7, "x") is True

        # FAILURE_WINDOW boundary: 2 prior failures at t_base, 3rd at t_base + FAILURE_WINDOW + 5e-7 stays in window.
        sched._failures.clear()
        f1 = sched.add(TaskSpec(url="https://x.com/u/status/61", platform="x", kind="single", out_dir=str(tmp_path)))
        f2 = sched.add(TaskSpec(url="https://x.com/u/status/62", platform="x", kind="single", out_dir=str(tmp_path)))
        f3 = sched.add(TaskSpec(url="https://x.com/u/status/63", platform="x", kind="single", out_dir=str(tmp_path)))
        for f in (f1, f2, f3):
            f.status = S.FAILED
        sched._last_auto_update["gallery-dl"] = t_base + S.FAILURE_WINDOW  # suppress actual auto-update spawn
        sched._notified_at.clear()
        wall.set(t_base)
        sched._platform_failure(f1, "KeyError: 'timeline'")
        sched._platform_failure(f2, "KeyError: 'timeline'")
        wall.set(t_base + S.FAILURE_WINDOW + 5e-7)
        sched._platform_failure(f3, "KeyError: 'timeline'")
        assert S.PLATFORM_FAIL_NOTE in f3.message
    finally:
        sched.shutdown()


def test_bulk_queue_injected_clock_tolerance_and_run_op_deadline(tmp_path: Path) -> None:
    assert BQ.CLOCK_TOLERANCE == pytest.approx(1e-6)
    wall = VirtualClock(1_800_000_000.0)
    mono = VirtualClock(50000.0)

    with BulkQueue(tmp_path / "clock_q.sqlite3", clock=wall, monotonic_clock=mono) as q:
        q.ensure_v016_schema()
        q.ensure_v017_schema()
        b = q.import_text(_links(10, start=400))

        # 1. Startup hold_at comparison tolerates 5e-7 float noise but clears hold on genuine > 1e-6 update.
        q.hold_ready_batches()
        held = q.get_batch(b["id"])
        assert held["hold"] == "startup"
        with q._connection() as conn:
            conn.execute(
                "UPDATE bulk_batches SET updated_at = hold_at + ? WHERE id=?",
                (5e-7, b["id"]),
            )
        assert q.get_batch(b["id"])["hold"] == "startup"
        assert [bid for bid, _ in q.startup_held()] == [b["id"]]
        with q._connection() as conn:
            conn.execute(
                "UPDATE bulk_batches SET updated_at = hold_at + ? WHERE id=?",
                (0.01, b["id"]),
            )
        assert q.get_batch(b["id"])["hold"] == ""
        assert q.startup_held() == []

        # 2. run_op deterministic monotonic timeout using Windows 15.625ms ticks + -5e-7 drift
        q.resume_batch(b["id"])
        state = q.begin_op(b["id"], "cancel")
        assert state is not None
        step_calls = 0
        real_step = q.step_op

        def stepping(st: dict, rows: int | None = None) -> bool:
            nonlocal step_calls
            step_calls += 1
            res = real_step(st, rows=rows)
            # Advance by 15.625ms (1 Windows tick) minus tiny float noise on the 2nd tick.
            mono.advance(0.015625 - (5e-7 if step_calls == 2 else 0.0))
            return res

        q.step_op = stepping  # type: ignore[method-assign]
        q.run_op(state, timeout=0.03125, rows=1)
        assert step_calls == 2, f"expected stop at 2 ticks (31.25ms - 5e-7), ran {step_calls} steps"
        assert state["finished"] is False

        # Finish remaining chunks without timeout
        q.step_op = real_step  # type: ignore[method-assign]
        q.run_op(state)
        assert state["finished"] is True
        assert q.batch_status(b["id"]) == "canceled"


def test_injected_clock_multithreaded_concurrency_probe_cache_and_bulk_queue(tmp_path: Path) -> None:
    """Deterministic multi-threaded concurrency test driven by a shared virtual clock."""
    clk = VirtualClock(10000.0)
    wall = VirtualClock(1_800_000_000.0)
    cache = TS.ProbeCache(ttl=0.03125, clock=clk)  # 2 Windows ticks (31.25ms)
    probe_count = 0
    probe_lock = threading.Lock()
    probe_gate = threading.Event()

    def slow_probe():
        nonlocal probe_count
        probe_gate.wait(timeout=2.0)
        with probe_lock:
            probe_count += 1
            return probe_count

    # Epoch 1: 8 concurrent threads share one single-flight probe at t=10000.0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(cache.get, "disk:C", slow_probe) for _ in range(8)]
        time.sleep(0.03)
        probe_gate.set()
        results1 = [f.result(timeout=5.0) for f in futs]
    assert probe_count == 1
    assert set(results1) == {1}

    # Advance to 1 tick (15.625ms): still inside 31.25ms TTL -> 8 concurrent threads all hit cache!
    clk.advance(0.015625)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results2 = [f.result(timeout=5.0) for f in [pool.submit(cache.get, "disk:C", slow_probe) for _ in range(8)]]
    assert probe_count == 1
    assert set(results2) == {1}

    # Advance to exact 2-tick TTL minus 5e-7 float drift -> expires; 8 concurrent threads coalesce into probe #2!
    clk.set(10000.0 + 0.03125 - 5e-7)
    probe_gate.clear()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(cache.get, "disk:C", slow_probe) for _ in range(8)]
        time.sleep(0.03)
        probe_gate.set()
        results3 = [f.result(timeout=5.0) for f in futs]
    assert probe_count == 2
    assert set(results3) == {2}

    # Multi-threaded BulkQueue concurrent claims/settles/counts with injected clocks + deterministic close & rmtree.
    db_dir = tmp_path / "mt_clock_bulk"
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        with BulkQueue(db_dir / "mt.sqlite3", clock=wall, monotonic_clock=clk) as q:
            q.ensure_v016_schema()
            q.ensure_v017_schema()
            batch = q.import_text(_links(60, start=500))
            bid = batch["id"]

            def worker(wid: int) -> int:
                q.keep_connection()
                done = 0
                while True:
                    clk.advance(0.015625)
                    wall.advance(0.015625)
                    items = q.claim(2)
                    if not items:
                        break
                    for it in items:
                        q.settle(it.id, "done")
                        done += 1
                    if wid % 2 == 0:
                        q.platform_counts(bid)
                return done

            with ThreadPoolExecutor(max_workers=6) as pool:
                totals = [f.result(timeout=15.0) for f in [pool.submit(worker, i) for i in range(6)]]
            assert sum(totals) == 60
            assert q.batch_status(bid) == "complete"
            assert q.counts(bid)["done"] == 60

        shutil.rmtree(db_dir)
        assert not db_dir.exists()
    finally:
        if gc_was_enabled:
            gc.enable()


# ============================================================================
# 4. Privacy & non-disclosure check on S21 whitelist files
# ============================================================================


def test_s21_files_have_zero_forbidden_disclosure_and_privacy_leaks() -> None:
    from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
    from tools import privacy_gate

    repo_root = Path(__file__).resolve().parent.parent
    needles = privacy_gate.words()
    targets = [
        repo_root / "cozone/core/bulk_queue.py",
        repo_root / "cozone/core/task_state.py",
        repo_root / "cozone/core/scheduler_runner.py",
        Path(__file__).resolve(),
    ]
    for path in targets:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        assert not FORBIDDEN_DISCLOSURE_RE.search(text), f"forbidden disclosure in {path.name}"
        if needles:
            assert not privacy_gate.hit(raw, needles), f"privacy leak in {path.name}"
