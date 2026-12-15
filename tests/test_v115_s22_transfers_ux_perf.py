"""COZONE Studio v1.1.5 S22 Transfers UX & Perf suite.

Covers:
1. Incremental diff refresh (< 3ms for 100+ queue rows, zero modelReset, in-place bulk/archive widget reuse).
2. Human-readable failure diagnosis (`format_human_error_hint`) across HTTP 401/403/404/429/5xx, timeout, SSL,
   ENOSPC, permission & network errors while preserving raw error details in logs + paired "重试" / "打开目录" UI.
3. Deduplicated `_wcag_contrast_ratio`, `_ensure_wcag_fg`, `_is_qt_valid` aliases with safe fallback.
4. Zero `#hex` color literals in QSS, `setToolTip` <= 20 non-whitespace chars, zero hype/disclosure leaks.
"""
from __future__ import annotations

import ast
import gc
import os
from pathlib import Path
import re
import shutil
import statistics
import time

import pytest
from PySide6.QtCore import QItemSelectionModel, QRect
from PySide6.QtGui import QColor, QDesktopServices, QImage, QPainter
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QStyle,
    QStyleOptionViewItem,
)

from cozone.core import bulk_queue as BQ
from cozone.core import settings as settings_mod
from cozone.core import task_state as TS
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, tasks_file
from cozone.core.task_state import (
    DONE,
    FAILED,
    NEED_LOGIN,
    PAUSED,
    QUEUED,
    RUNNING,
    TaskState,
    format_human_error_hint,
)
from cozone.gui.studio import page_transfers as PT
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(PT)

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def _make_win(app_inst: QApplication, tmp_path: Path, *, theme: str = "obsidian") -> StudioWindow:
    out = tmp_path / f"downloads_{theme}"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = theme
    s.studio_accent = "cobalt"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    w = StudioWindow(s)
    if w.page_cinema is not None:
        w.page_cinema._init_load_timer.stop()
    w.resize(1280, 820)
    w.show()
    _flush(app_inst, 6)
    return w


def _close_win(app_inst: QApplication, w: StudioWindow) -> None:
    w.shutdown()
    w.close()
    w.deleteLater()
    _flush(app_inst, 6)
    qt_helpers.flush_deferred_deletes()


# ==============================================================================
# 1. Human-Readable Error Diagnosis (`format_human_error_hint`)
# ==============================================================================
@pytest.mark.parametrize(
    ("raw_error", "expected_substrings"),
    [
        ("HTTP Error 401: Unauthorized", ("凭据", "重试")),
        ("status code 401", ("凭据", "重试")),
        ("HTTP Error 403: Forbidden", ("访问受限", "更新站点凭据后重试")),
        ("403 Forbidden: access denied by edge", ("访问受限", "更新站点凭据后重试")),
        ("HTTP Error 404: Not Found", ("不存在", "链接")),
        ("Video unavailable / 404", ("不存在", "失效")),
        ("HTTP Error 429: Too Many Requests", ("频繁", "限流")),
        ("Rate limit exceeded, slow down", ("频繁", "限流")),
        ("HTTPSConnectionPool(host='cdn.example.com'): Read timed out.", ("连接超时", "代理", "重试")),
        ("socket.timeout: [WinError 10060] timed out", ("连接超时", "代理", "重试")),
        ("urllib3.exceptions.SSLError: [SSL: CERTIFICATE_VERIFY_FAILED]", ("SSL", "证书", "重试")),
        ("TLS handshake failed: wrong_version_number", ("SSL", "证书", "重试")),
        ("OSError: [Errno 28] No space left on device", ("磁盘空间不足", "清理后重试")),
        ("[WinError 112] There is not enough space on the disk", ("磁盘空间不足", "清理后重试")),
        ("ENOSPC writing output chunk", ("磁盘空间不足", "清理后重试")),
        ("PermissionError: [Errno 13] Permission denied: 'D:/dl/a.mp4'", ("权限", "重试")),
        ("OSError: [WinError 5] Access is denied", ("权限", "重试")),
        ("ProxyError: Unable to connect to proxy 127.0.0.1:7890", ("网络", "代理")),
        ("HTTP 502 Bad Gateway", ("站点服务", "重试")),
    ],
)
def test_format_human_error_hint_translates_known_errors(raw_error: str, expected_substrings: tuple[str, ...]) -> None:
    hint = format_human_error_hint(raw_error)
    assert hint, f"Expected non-empty hint for {raw_error!r}"
    for token in expected_substrings:
        assert token in hint, f"Expected {token!r} in hint {hint!r} for {raw_error!r}"
    # Exported consistently in both core.task_state and gui.studio.page_transfers
    assert PT.format_human_error_hint(raw_error) == hint


def test_format_human_error_hint_handles_empty_and_redacts_secrets_in_fallback() -> None:
    assert format_human_error_hint("") == ""
    assert format_human_error_hint("   \n\t  ") == ""

    raw_unknown = (
        "CustomParserFault fetching https://user:TopSecretPass@cdn.example.test/v?token=TokSecret99&id=42\n"
        "Traceback second line"
    )
    hint = format_human_error_hint(raw_unknown)
    assert "TopSecretPass" not in hint
    assert "TokSecret99" not in hint
    assert "CustomParserFault" in hint
    assert "\n" not in hint


# ==============================================================================
# 2. Incremental Diff Refresh (< 3ms for 100+ rows, zero resets, widget reuse)
# ==============================================================================
def test_transfers_incremental_diff_refresh_150_rows_under_3ms(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)

    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        root = Path(w.host.s.out_dir)

        tasks: dict[str, TaskState] = {}
        for i in range(150):
            tid = f"t_{i:03d}"
            if i < 12:
                status = RUNNING
                cur_done = (i + 1) * 2 * 1024 * 1024
                cur_total = 100 * 1024 * 1024
                speed = float((i + 2) * 1024 * 1024)
                msg = f"分片拉取中 #{i}"
            elif i < 20:
                status = FAILED
                cur_done = 0
                cur_total = 50 * 1024 * 1024
                speed = 0.0
                msg = "HTTP 403 Forbidden: signature check failed" if i % 2 == 0 else "Read timed out"
            elif i < 80:
                status = QUEUED
                cur_done = 0
                cur_total = 0
                speed = 0.0
                msg = "等待调度"
            else:
                status = DONE
                cur_done = 10 * 1024 * 1024
                cur_total = 10 * 1024 * 1024
                speed = 0.0
                msg = "完成：新下载 1"
            sp = TaskSpec(
                id=tid,
                platform="bilibili" if i % 2 == 0 else "youtube",
                kind="video",
                url=f"https://example.com/media/{tid}",
                out_dir=str(root),
            )
            tasks[tid] = TaskState(
                spec=sp,
                status=status,
                folder=str(root),
                cur_name=f"媒体文件_{i:03d}.mp4",
                cur_done=cur_done,
                cur_total=cur_total,
                speed=speed,
                ok=1 if status == DONE else 0,
                total=1,
                message=msg,
                order=i,
            )

        w.host.sched.tasks = tasks
        page.refresh()
        _flush(app, 4)
        assert page.model.rowCount() == 150

        # Select row 10 so we verify selection persists without reset
        sel_idx = page.model.index(10, 0)
        sel_task_id = page.model.task_at(10).id
        page.list_view.selectionModel().select(sel_idx, QItemSelectionModel.ClearAndSelect)

        spy_reset = QSignalSpy(page.model.modelReset)
        spy_changed = QSignalSpy(page.model.dataChanged)
        in_place_before = page.model._in_place_refresh_count

        # Warm-up 1 incremental tick, then time 20 incremental ticks mutating progress/speed/ETA/message
        samples_ms: list[float] = []
        for tick in range(21):
            for i in range(12):
                st = tasks[f"t_{i:03d}"]
                st.cur_done += 512 * 1024
                st.speed = float((i + 3 + (tick % 4)) * 1024 * 1024)
                st.message = f"分片拉取中 · 第 {tick + 1} 批"
            t0 = time.perf_counter()
            page.refresh()
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if tick > 0:
                samples_ms.append(dt_ms)

        median_ms = statistics.median(samples_ms)
        min_ms = min(samples_ms)
        assert spy_reset.count() == 0, f"Expected 0 modelReset during in-place refresh, got {spy_reset.count()}"
        assert spy_changed.count() >= 20, "Expected surgical dataChanged emissions for updated running rows"
        assert page.model._in_place_refresh_count >= in_place_before + 21
        assert median_ms < 3.0, f"150-row incremental refresh median {median_ms:.3f}ms >= 3.0ms (min={min_ms:.3f}ms)"

        # Selection remains intact on the exact same task ID
        selected = page._selected_tasks()
        assert len(selected) == 1 and selected[0].id == sel_task_id

        # ETA helper formats cleanly for active running tasks
        run_task = tasks["t_000"]
        run_task.cur_done = 50 * 1024 * 1024
        run_task.cur_total = 100 * 1024 * 1024
        run_task.speed = 1024 * 1024
        assert PT._format_task_eta(run_task) == "剩余 50s"
        run_task.xfer_eta = 125
        assert PT._format_task_eta(run_task) == "剩余 2m 05s"
        run_task.xfer_eta = 3900
        assert PT._format_task_eta(run_task) == "剩余 1h 05m"
        assert PT._format_task_eta(tasks["t_080"]) == ""
    finally:
        _close_win(app, w)


def test_bulk_and_archive_incremental_diff_reuses_existing_row_widgets_in_place(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)

    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        root = Path(w.host.s.out_dir)

        # 1) Bulk batches in-place reuse
        batches = [
            {
                "id": f"bulk_{i:02d}",
                "name": f"批量任务清单_{i:02d}.txt",
                "status": "ready",
                "total": 20,
                "pending": 10,
                "claimed": 2,
                "done": 8,
                "failed": 0,
            }
            for i in range(25)
        ]
        monkeypatch.setattr(w.host, "bulk_batches", lambda: list(batches))
        page.switch_sub("bulk")
        _flush(app, 4)

        rebuilds_after_init = page._bulk_full_rebuilds
        card_ids_before = {bid: id(entry["card"]) for bid, entry in page._bulk_row_widgets.items()}
        assert len(card_ids_before) == 25

        # Mutate progress counts while keeping same ordered batch IDs & status
        batches[0]["done"] = 14
        batches[0]["pending"] = 4
        page.refresh_bulk()
        assert page._bulk_full_rebuilds == rebuilds_after_init
        assert page._bulk_in_place_updates >= 1
        card_ids_after = {bid: id(entry["card"]) for bid, entry in page._bulk_row_widgets.items()}
        assert card_ids_after == card_ids_before
        assert "完成 14" in page._bulk_row_widgets["bulk_00"]["cnt_lbl"].text()

        # 2) Archive rows in-place reuse
        arch_rows = [
            {
                "id": f"arch_{i:02d}",
                "status": DONE,
                "folder": str(root),
                "cur_name": f"归档文件_{i:02d}.mp4",
                "ended": 1760000000.0 + i,
                "spec": {"platform": "lanzou", "url": f"https://wwa.lanzouy.com/iArch{i:02d}"},
            }
            for i in range(25)
        ]
        monkeypatch.setattr(PT, "read_archive", lambda: list(arch_rows))
        page.switch_sub("archive")
        page.refresh_archive(sync=True)
        _flush(app, 4)

        arch_rebuilds_before = page._arch_full_rebuilds
        arch_cards_before = {k: id(v["card"]) for k, v in page._arch_row_widgets.items()}
        arch_kpis_before = tuple(id(k) for k in (page._arch_kpi_cards or ()))
        assert len(arch_cards_before) == 25 and len(arch_kpis_before) == 3

        page.refresh_archive(sync=True)
        assert page._arch_full_rebuilds == arch_rebuilds_before
        assert page._arch_in_place_updates >= 1
        assert {k: id(v["card"]) for k, v in page._arch_row_widgets.items()} == arch_cards_before
        assert tuple(id(k) for k in (page._arch_kpi_cards or ())) == arch_kpis_before
    finally:
        _close_win(app, w)


# ==============================================================================
# 3. Failure Diagnosis UI: Hint Display, Raw Log Preservation, Retry & Open Dir
# ==============================================================================
def test_failed_task_shows_human_hint_preserves_raw_logs_and_pairs_retry_open_dir(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    opened_urls: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda u: (opened_urls.append(u.toLocalFile()), True)[1])

    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        root = Path(w.host.s.out_dir)

        raw_403 = "HTTP Error 403: Forbidden from https://cdn.example.com/clip.mp4"
        raw_timeout = "HTTPSConnectionPool(host='media.example.com', port=443): Read timed out."
        raw_enospc = "OSError: [Errno 28] No space left on device"

        t_403 = TaskState(
            TaskSpec(id="f_403", platform="youtube", kind="video", url="https://youtube.com/watch?v=f403", out_dir=str(root)),
            status=FAILED,
            folder=str(root),
            cur_name="受限视频_403.mp4",
            message=raw_403,
            logs=[("12:00:01", "error", raw_403)],
        )
        t_timeout = TaskState(
            TaskSpec(id="f_to", platform="bilibili", kind="video", url="https://www.bilibili.com/video/BV1timeout01", out_dir=str(root)),
            status=FAILED,
            folder=str(root),
            cur_name="超时素材_timeout.mp4",
            message=raw_timeout,
            logs=[("12:00:02", "error", raw_timeout)],
        )
        t_disk = TaskState(
            TaskSpec(id="f_disk", platform="gofile", kind="single", url="https://gofile.io/d/enospc01", out_dir=str(root)),
            status=FAILED,
            folder=str(root),
            cur_name="大型归档_disk.zip",
            message=raw_enospc,
            logs=[("12:00:03", "error", raw_enospc)],
        )
        t_run = TaskState(
            TaskSpec(id="r_live", platform="bilibili", kind="video", url="https://www.bilibili.com/video/BV1runlive01", out_dir=str(root)),
            status=RUNNING,
            folder=str(root),
            cur_name="4K_纪录片_下载中.mp4",
            cur_done=42 * 1024 * 1024,
            cur_total=120 * 1024 * 1024,
            speed=6.5 * 1024 * 1024,
            message="多线程分片下载中",
        )

        w.host.sched.tasks = {t.id: t for t in (t_403, t_timeout, t_disk, t_run)}
        page.refresh()
        _flush(app, 6)

        # Raw TaskState.message and logs MUST remain untouched
        assert t_403.message == raw_403
        assert t_timeout.message == raw_timeout
        assert t_disk.message == raw_enospc

        # Diagnostic banner shows paired Retry and Open Folder controls
        assert page.diag_banner.isVisible()
        banner_btn_texts = [b.text() for b in page.diag_banner.findChildren(QPushButton)]
        assert any("重试" in txt for txt in banner_btn_texts)
        assert "打开目录" in banner_btn_texts

        # Inspector at 1280x820 emits inspect_requested (drawer) and at >=1380px mounts inline split_inspector
        w.resize(1380, 860)
        _flush(app, 6)
        page.open_inspector(t_403)
        _flush(app, 4)
        assert page.split_inspector.isVisible()
        hint_lbl = page.split_inspector.findChild(QLabel, "transfersErrorHintLbl")
        assert hint_lbl is not None
        assert "访问受限，可更新站点凭据后重试" in hint_lbl.text()

        retry_btn = page.split_inspector.findChild(QPushButton, "transfersInspectorRetryBtn")
        open_dir_btn = page.split_inspector.findChild(QPushButton, "transfersInspectorOpenDirBtn")
        log_box = page.split_inspector.findChild(QPlainTextEdit, "transfersInspectorLogBox")
        assert retry_btn is not None and retry_btn.text() == "重试"
        assert open_dir_btn is not None and open_dir_btn.text() == "打开目录"
        assert log_box is not None and raw_403 in log_box.toPlainText()

        # Clicking "打开目录" opens the task's output folder
        open_dir_btn.click()
        assert opened_urls and Path(opened_urls[-1]).resolve() == root.resolve()

        # Paint every row across all 4 themes cleanly with zero contrast violations
        canvas = QImage(980, 92, QImage.Format_ARGB32_Premultiplied)
        for theme_key in STUDIO_THEMES:
            studio_theme.apply(theme_key, app=app)
            _flush(app, 4)
            for role_name, fg_hex, bg_hex in page.theme_contrast_pairs():
                ratio = PT._wcag_contrast_ratio(fg_hex, bg_hex)
                assert ratio >= 4.5, f"[{theme_key}] {role_name}: {fg_hex} on {bg_hex} = {ratio:.2f} < 4.5"
            for row in range(page.model.rowCount()):
                canvas.fill(QColor(studio_theme.token("bg")))
                idx = page.model.index(row, 0)
                opt = QStyleOptionViewItem()
                opt.rect = QRect(0, 0, 960, 84)
                opt.font = page.list_view.font()
                opt.state = QStyle.State_Enabled
                painter = QPainter(canvas)
                page.delegate.paint(painter, opt, idx)
                painter.end()
    finally:
        _close_win(app, w)


# ==============================================================================
# 4. Helper Deduplication, Zero #hex QSS, Tooltip <= 20 Chars, BulkQueue Guard
# ==============================================================================
def test_deduplicated_helpers_aliases_and_fallback_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    assert callable(PT._wcag_contrast_ratio)
    assert callable(PT._ensure_wcag_fg)
    assert callable(PT._is_qt_valid)
    assert callable(PT._relative_luminance)
    assert callable(PT._alpha_blend_color)

    assert PT._is_qt_valid(None) is False
    lbl = QLabel("probe")
    try:
        assert PT._is_qt_valid(lbl) is True
    finally:
        lbl.deleteLater()

    assert PT._wcag_contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0, rel=1e-3)
    fg = PT._ensure_wcag_fg("#303030", ("#101014",), 4.5)
    assert PT._wcag_contrast_ratio(fg, "#101014") >= 4.5

    # Verify delegation path when theme.ensure_wcag_contrast is available
    calls: list[tuple] = []

    def _fake_theme_ensure(fg_val, bgs, *, min_ratio=4.5):
        calls.append((fg_val, bgs, min_ratio))
        return "#ffffff"

    monkeypatch.setattr(PT, "_theme_ensure_wcag_contrast", _fake_theme_ensure)
    PT._WCAG_FG_CACHE.clear()
    out = PT._ensure_wcag_fg("#333333", ("#111111",), 4.5)
    assert out == "#ffffff"
    assert len(calls) == 1


def test_page_transfers_zero_hex_literals_tooltips_and_copy_privacy_guards() -> None:
    from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
    from tests.test_v091_copy_guard import HYPE, tooltip_violations

    pt_path = REPO_ROOT / "cozone" / "gui" / "studio" / "page_transfers.py"
    src = pt_path.read_text(encoding="utf-8")

    # Zero #hex color literals anywhere in page_transfers.py
    hex_hits = re.findall(r"#[0-9a-fA-F]{3,8}\b", src)
    assert hex_hits == [], f"Unexpected #hex color literals in page_transfers.py: {hex_hits}"

    tree = ast.parse(src, filename=str(pt_path))
    assert tooltip_violations("studio/page_transfers.py", tree) == []

    # Check zero forbidden disclosure or hype in all owned files
    for rel in (
        "cozone/gui/studio/page_transfers.py",
        "cozone/core/task_state.py",
        "cozone/core/bulk_queue.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert not FORBIDDEN_DISCLOSURE_RE.search(text), f"Forbidden disclosure in {rel}"
        if rel.startswith("cozone/gui/"):
            mod_tree = ast.parse(text, filename=rel)
            for node in ast.walk(mod_tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    assert not HYPE.search(node.value), f"Hype word in {rel}:{node.lineno}: {node.value!r}"


def test_bulk_queue_wal_close_and_monotonic_timing_contracts_intact(tmp_path: Path) -> None:
    assert BQ.CLOCK_TOLERANCE == pytest.approx(1e-6)
    db_dir = tmp_path / "bq_s22_guard"
    gc_was = gc.isenabled()
    gc.disable()
    try:
        t = [1000.0]
        with BQ.BulkQueue(db_dir / "q.sqlite3", clock=lambda: t[0], monotonic_clock=lambda: t[0]) as q:
            q.keep_connection()
            batch = q.import_text("https://x.com/demo/status/123456789\n")
            assert q.counts(batch["id"])["pending"] == 1
        assert q._read_conn is None
        assert len(q._connections) == 0
        shutil.rmtree(db_dir)
        assert not db_dir.exists()
    finally:
        if gc_was:
            gc.enable()
