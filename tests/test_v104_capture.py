"""B05: real Studio capture, local analysis and paused scheduler; no transport."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from cozone.core.settings import Settings
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def capture(app, tmp_path, monkeypatch):
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    settings = Settings()
    settings.out_dir = str(tmp_path)
    settings.check_updates = settings.auto_update_kernel = False
    settings.watch_clipboard = settings.minimize_to_tray = settings.restore_tasks = False
    win = StudioWindow(settings)
    try:
        if win.page_cinema is not None:
            win.page_cinema._init_load_timer.stop()
        win.host.set_paused(True)
        win.resize(1260, 830)
        win.show()
        win.switch_page("capture")
        app.processEvents()
        notices = []
        win.host.toast_requested.connect(notices.append)
        yield win, win.page_capture, notices
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        qt_helpers.flush_deferred_deletes()


def _shot(win, name):
    if directory := os.environ.get("V104_SHOTS"):
        assert win.grab().save(str(Path(directory) / f"B05-{name}.png"))


@pytest.mark.parametrize("text", ["", "  \n  ", "测试链接"])
def test_b05_no_url_inline_format_and_focus(capture, text):
    win, page, notices = capture
    page.link_edit.setPlainText(text)
    QTest.qWait(240)
    page.start_btn.setFocus()
    QTest.mouseClick(page.start_btn, Qt.LeftButton)
    QTest.qWait(280)
    if text.strip():
        _shot(win, "no-url" if notices else "baseline-no-url")
    assert win.stack.currentWidget() is page
    assert not win.sched.tasks
    assert page.link_edit.toPlainText() == text
    assert page.link_edit.hasFocus()
    assert page.recog_lbl.isVisible()
    assert "https://" in page.recog_lbl.text()
    assert "尝试" not in page.recog_lbl.text()
    assert notices and "链接" in notices[-1]


def test_b05_unknown_platform_handled_distinctly_from_no_url_and_known_platform(capture, monkeypatch):
    from types import SimpleNamespace
    from cozone.core import sites as _sites

    win, page, notices = capture
    unk_url = "https://unknown-archive-host.invalid/media/clip42"
    page.link_edit.setPlainText(unk_url)
    page._refresh_analysis()
    app_inst = qt_helpers.qapp
    assert "未知平台" in page.recog_badge.text()
    assert "未知平台网址" in page.recog_lbl.text()
    assert "未检测到有效链接" not in page.recog_lbl.text()
    assert page.scrape_web_btn.isVisible()
    _shot(win, "unknown-platform-inline")

    # Cached unsupported unknown site stays on CapturePage, preserves input, and reports failure
    monkeypatch.setattr(
        _sites,
        "match_cached",
        lambda u: SimpleNamespace(verdict="unsupported", reason="该未知站点不支持直连采集")
        if "unsupported.invalid" in u
        else None,
    )
    bad_unk = "https://unsupported.invalid/page?token=TopSecretAbc123"
    page.link_edit.setPlainText(bad_unk)
    page._refresh_analysis()
    page.submit_capture()
    assert win.stack.currentWidget() is page
    assert not win.sched.tasks
    assert page.link_edit.toPlainText() == bad_unk
    assert "TopSecretAbc123" not in notices[-1]
    assert "TopSecretAbc123" not in page.probe_detail_lbl.text()

    # Valid unknown platform URL enqueues as generic 'sites' task
    page.link_edit.setPlainText(unk_url)
    page._refresh_analysis()
    page.submit_capture()
    assert len(win.sched.tasks) == 1
    only_task = next(iter(win.sched.tasks.values()))
    assert only_task.spec.platform == "sites"
    assert only_task.spec.url == unk_url
    _ = app_inst


def test_b05_supported_codes_and_all_duplicates_no_jump_no_clear(capture):
    win, page, notices = capture
    two_shares = (
        "https://pan.baidu.com/s/1ShareAlpha001\n"
        "提取码: a1b2\n"
        "https://pan.quark.cn/s/ShareBravo002\n"
        "提取码: c3d4"
    )
    page.link_edit.setPlainText(two_shares)
    page._refresh_analysis()
    assert "2 个链接" in page.recog_badge.text()
    page.submit_capture()
    assert len(win.sched.tasks) == 2
    urls = {st.spec.url for st in win.sched.tasks.values()}
    assert any("1ShareAlpha001" in u and "pwd=a1b2" in u for u in urls)
    assert any("ShareBravo002" in u and "pwd=c3d4" in u for u in urls)
    assert win.stack.currentWidget() is win.page_transfers

    # Re-submitting all duplicates must NOT clear input and must NOT jump away from CapturePage
    win.switch_page("capture")
    notices.clear()
    page.link_edit.setPlainText(two_shares)
    page._refresh_analysis()
    page.submit_capture()
    assert win.stack.currentWidget() is page
    assert len(win.sched.tasks) == 2
    assert page.link_edit.toPlainText() == two_shares
    assert "全部重复" in page.recog_badge.text()
    assert "新增 0" in page.recog_lbl.text() and "重复 2" in page.recog_lbl.text()
    assert notices and "已在队列中" in notices[-1]


def test_b05_mixed_three_outcomes_preserves_failed_lines_redacts_and_retries_without_dup(capture):
    win, page, notices = capture
    # Pre-seed 1 task so it acts as the duplicate in the mixed submission
    dup_url = "https://www.bilibili.com/video/BV1GJ411x7h7"
    a0, d0, e0 = win.host.admit_text(dup_url)
    assert (a0, d0, e0) == (1, 0, [])
    initial_ids = set(win.sched.tasks.keys())

    mixed_text = (
        f"{dup_url}\n"
        "https://pan.baidu.com/s/1MixedAddedShare99\n"
        "提取码: z9y8\n"
        "ftp://admin:MyRawPass99@files.example.invalid/archive.zip?token=UltraSecretToken77&pwd=QuerySecret66\n"
        "残缺无效分享文本行\n"
        "提取码: keep8844"
    )
    win.switch_page("capture")
    notices.clear()
    page.link_edit.setPlainText(mixed_text)
    page._refresh_analysis()
    QTest.mouseClick(page.start_btn, Qt.LeftButton)
    QTest.qWait(260)
    _shot(win, "mixed-partial-receipt")

    # 1. Stays on CapturePage because failed lines need user attention
    assert win.stack.currentWidget() is page

    # 2. Scheduler state matches per-line receipt 100% (1 pre-existing + 1 newly added = 2 total)
    assert len(win.sched.tasks) == 2
    new_ids = set(win.sched.tasks.keys()) - initial_ids
    assert len(new_ids) == 1
    new_task = win.sched.tasks[next(iter(new_ids))]
    assert new_task.spec.platform == "baidu"
    assert "pwd=z9y8" in new_task.spec.url

    rep = page._last_submit_receipt
    assert (rep["added"], rep["duplicates"], rep["failed"]) == (1, 1, 2)
    statuses = [r["status"] for r in rep["line_receipts"]]
    assert statuses == ["duplicate", "added", "failed", "failed"]

    # 3. Inline receipt and toast explicitly report added, duplicate, and failed counts
    assert "新增 1" in page.recog_lbl.text()
    assert "重复 1" in page.recog_lbl.text()
    assert "失败 2" in page.recog_lbl.text()
    assert notices and ("新增 1" in notices[-1] and "重复 1" in notices[-1] and "失败 2" in notices[-1])

    # 4. Failed lines AND their paired extraction code are preserved in link_edit; added/dup lines removed
    preserved = page.link_edit.toPlainText()
    assert "1MixedAddedShare99" not in preserved
    assert "BV1GJ411x7h7" not in preserved
    assert "ftp://admin:MyRawPass99@files.example.invalid/archive.zip" in preserved
    assert "残缺无效分享文本行\n提取码: keep8844" in preserved

    # 5. Error messages, inline receipt details, and toasts strictly redact all secrets/codes
    public_surfaces = "\n".join(
        [*notices, page.recog_lbl.text(), page.probe_detail_lbl.text(), *rep["errors"]]
    )
    for secret in ("MyRawPass99", "UltraSecretToken77", "QuerySecret66", "keep8844"):
        assert secret not in public_surfaces, f"Leaked secret {secret!r} in error/receipt UI"

    # 6. Retrying immediately (and even re-submitting the entire original mixed batch) never re-enqueues duplicates
    QTest.mouseClick(page.start_btn, Qt.LeftButton)
    QTest.qWait(120)
    assert len(win.sched.tasks) == 2

    page.link_edit.setPlainText(mixed_text)
    QTest.mouseClick(page.start_btn, Qt.LeftButton)
    QTest.qWait(120)
    assert len(win.sched.tasks) == 2
    rep_retry = page._last_submit_receipt
    assert (rep_retry["added"], rep_retry["duplicates"], rep_retry["failed"]) == (0, 2, 2)
