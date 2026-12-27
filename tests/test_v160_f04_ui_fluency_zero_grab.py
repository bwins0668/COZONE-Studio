"""COZONE Studio v1.6.0 F04 regression suite:
Font-table enumeration cache, zero-grab UI transitions, OmniBar/MiniPill/Music dirty-signature guards,
Live logo 256-LRU pre-scaling, Command Palette debounce & row pooling, and Transfers search debounce + spark timer stop.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QBuffer, QCoreApplication, QEvent, QIODevice, QPoint, QRect, Qt, Signal, QObject
from PySide6.QtGui import QColor, QFont, QFontDatabase, QImage, QKeyEvent, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QStyleOptionViewItem, QWidget

from cozone.core import ebook_pdf_exporter as pdf_exp
from cozone.core import ebook_store as ebook_store_mod
from cozone.core import music_downloader as MD
from cozone.core import settings as S
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode, ExportOptions
from cozone.core.ebook_store import EbookStore
from cozone.core.free_music_hub import FreeMusicTrack
from cozone.core.global_resume_hub import ResumeEntry
from cozone.core.live_catalog import LiveChannel
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, QUEUED, RUNNING, TaskState
from cozone.gui.studio import motion as M
from cozone.gui.studio import theme as TH
from cozone.gui.studio.ebook_pdf_view import EbookPdfView, HAS_QTPDF
from cozone.gui.studio.ebook_reflow_view import EbookReflowView
from cozone.gui.studio.library_lightbox import LightboxOverlay
from cozone.gui.studio.live_list_view import LiveChannelDelegate, VirtualChannelListView, VirtualChannelRow
from cozone.gui.studio.mini_pill import MiniFloatingPill
from cozone.gui.studio.omnibar import IntentPopover, OmniBar
from cozone.gui.studio.page_music import MusicHubPage, _AggregateTrackRow
from cozone.gui.studio.page_transfers import TransfersPage
from cozone.gui.studio.theme import invalidate_font_cache, mono_font, studio_font, studio_theme
from cozone.gui.studio.widgets_palette import GlobalCommandPalette
from tests import qt_helpers
from tests.test_v091_copy_guard import tooltip_violations
from tools import privacy_gate

ROOT = Path(__file__).resolve().parents[1]
STUDIO_DIR = ROOT / "cozone" / "gui" / "studio"
_HEX6_RE = re.compile(r"#[0-9a-fA-F]{6}\b")

OWNED_STUDIO_FILES = (
    "theme.py",
    "motion.py",
    "omnibar.py",
    "mini_pill.py",
    "page_music.py",
    "live_list_view.py",
    "widgets_palette.py",
    "page_transfers.py",
    "library_lightbox.py",
    "ebook_pdf_view.py",
    "ebook_reflow_view.py",
)

ZERO_GRAB_FILES = (
    "motion.py",
    "library_lightbox.py",
    "ebook_pdf_view.py",
    "ebook_reflow_view.py",
)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, ticks: int = 5) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _wait_ms(app: QApplication, ms: int) -> None:
    deadline = time.monotonic() + (ms / 1000.0)
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    _flush(app, 3)


@pytest.fixture(autouse=True)
def _restore_theme_and_motion(qapp: QApplication):
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    prev_font = QFont(qapp.font())
    try:
        yield
    finally:
        M.set_force_motion_for_tests(False)
        qapp.setFont(prev_font)
        studio_theme.apply(
            prev_pref,
            app=qapp,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
            reduced_motion=prev_reduced,
            motion_feel=prev_feel,
        )
        _flush(qapp, 3)


def _make_png_bytes(r: int, g: int, b: int, size: tuple[int, int] = (48, 36)) -> bytes:
    img = QImage(size[0], size[1], QImage.Format.Format_ARGB32)
    img.fill(QColor(r, g, b))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


def _make_stub_omnibar_host(tmp_path: Path):
    sched = SimpleNamespace(paused=False, tasks={}, total_speed=lambda: 0.0)
    settings_obj = S.Settings(out_dir=str(tmp_path / "dl"))
    return SimpleNamespace(
        s=settings_obj,
        sched=sched,
        analyse_text=lambda _raw: {"count": 0, "platforms": [], "candidates": [], "needs_netdisk_code": False},
        unread_notice_count=lambda: 0,
    )


class _StubTransfersHost(QObject):
    tasks_updated = Signal()
    status_changed = Signal()
    bulk_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, tmp_path: Path) -> None:
        super().__init__()
        self.s = S.Settings(out_dir=str(tmp_path / "dl"))
        self.sched = SimpleNamespace(
            tasks={},
            order=[],
            paused=False,
            paused_platforms=lambda: {},
            total_speed=lambda: sum(
                float(getattr(t, "speed", 0.0) or 0.0) for t in self.sched.tasks.values() if t.status == RUNNING
            ),
            bulk_batches=lambda: [],
        )

    def mark_tasks_dirty(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Font Table Enumeration Cache & Independent Copy Isolation
# ---------------------------------------------------------------------------


def test_font_table_enumeration_cached_once_and_returns_independent_copies(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    invalidate_font_cache()
    calls: list[int] = []
    real_families = QFontDatabase.families

    def _counted_families(*args, **kwargs):
        calls.append(1)
        return real_families(*args, **kwargs)

    monkeypatch.setattr(TH.QFontDatabase, "families", staticmethod(_counted_families))
    try:
        fonts_ui = [studio_font(scale) for scale in (90, 100, 110, 120) for _ in range(15)]
        fonts_mono = [mono_font(pt, bold=b) for pt in (None, 8.5, 9.0, 10.5) for b in (False, True) for _ in range(15)]

        assert len(calls) == 1, f"Expected QFontDatabase.families() at most once, got {len(calls)}"

        # Caller mutation MUST NOT pollute cached QFont prototypes
        f1 = studio_font(100)
        orig_pt = f1.pointSizeF()
        orig_weight = f1.weight()
        f1.setPointSizeF(42.0)
        f1.setBold(True)
        f1.setItalic(True)
        f1.setFamily("NonExistentMutatedFamily")

        f2 = studio_font(100)
        assert f2 is not f1
        assert f2.pointSizeF() == pytest.approx(orig_pt)
        assert f2.weight() == orig_weight
        assert f2.italic() is False
        assert f2.family() != "NonExistentMutatedFamily"

        m1 = mono_font(9.5, bold=True)
        m1.setPointSizeF(33.0)
        m1.setBold(False)
        m1.setItalic(True)

        m2 = mono_font(9.5, bold=True)
        assert m2 is not m1
        assert m2.pointSizeF() == pytest.approx(9.5)
        assert m2.weight() == QFont.Weight.DemiBold
        assert m2.italic() is False
        assert len(calls) == 1
        assert fonts_ui and fonts_mono
    finally:
        invalidate_font_cache()


# ---------------------------------------------------------------------------
# 2. Zero QWidget.grab() Invocations (Static AST + Runtime Enforcement)
# ---------------------------------------------------------------------------


def test_zero_widget_grab_ast_in_motion_lightbox_and_ebook_views() -> None:
    for fname in ZERO_GRAB_FILES:
        path = STUDIO_DIR / fname
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=fname)
        grab_lines = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "grab"
        ]
        assert grab_lines == [], f"{fname} still calls .grab() at lines {grab_lines}"


def test_zero_widget_grab_runtime_motion_lightbox_and_ebook_views(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grab_hits: list[str] = []

    def _forbid_grab(self, *args, **kwargs):
        grab_hits.append(type(self).__name__)
        raise AssertionError(f"QWidget.grab() invoked on {type(self).__name__}")

    monkeypatch.setattr(QWidget, "grab", _forbid_grab)
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    # 2a. FadeSlideStack + WindowThemeVeil
    host = QWidget()
    host.resize(400, 300)
    stack = M.FadeSlideStack(host)
    stack.resize(360, 240)
    stack.addWidget(QLabel("Page A", stack))
    stack.addWidget(QLabel("Page B", stack))
    veil = M.WindowThemeVeil(host)
    switched: list[int] = []

    try:
        host.show()
        stack.show()
        _flush(qapp, 3)

        stack.setCurrentIndex(1)
        assert stack.currentIndex() == 1
        assert stack._last_used_surface_veil is True
        assert stack._last_had_new_pix is False
        assert stack._veil.isVisible() is True

        veil.capture_and_run(lambda: switched.append(1), duration=140)
        assert switched == [1]
        assert veil.isVisible() is True
        _flush(qapp, 2)
    finally:
        M.stop_animations_for(host)
        host.close()
        host.deleteLater()
        _flush(qapp, 3)

    # 2b. LightboxOverlay._animate_preview_switch & video fallback screenshot
    img1 = tmp_path / "shot1.png"
    img2 = tmp_path / "shot2.png"
    img1.write_bytes(_make_png_bytes(40, 120, 200, (120, 90)))
    img2.write_bytes(_make_png_bytes(200, 90, 40, (120, 90)))
    lb = LightboxOverlay()
    lb.resize(820, 560)
    lb.show()
    try:
        lb.show_row(
            {"id": 1, "platform": "pixiv", "author": "tester"},
            [{"path": str(img1)}, {"path": str(img2)}],
            has_prev=False,
            has_next=False,
        )
        _flush(qapp, 3)
        lb._next_file()
        _flush(qapp, 3)
        assert lb._file_idx == 1

        # Video widget render fallback uses CPU QImage + render(), never .grab()
        fake_vw = QWidget(lb._stage_stack)
        fake_vw.resize(320, 180)
        lb._video_widget = fake_vw
        lb._active_media_is_video = True
        lb._mp = None
        frame = lb._grab_current_frame_image()
        assert frame is not None and not frame.isNull()
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp, 3)

    # 2c. EbookReflowView page curl snapshot & turn
    store = EbookStore(base_dir=tmp_path / "eb_f04_db")
    body = "\n\n".join(f"第{i:03d}段：零抓取离屏渲染翻页流畅度回归测试正文段落。" for i in range(1, 90))
    doc = BookDocument(
        metadata=BookMetadata(title="零抓取测试书", authors=("林深",), book_id="f04_bk"),
        chapters=[ChapterNode(index=0, title="第一章 起点", content_text=body)],
    )
    rv = EbookReflowView()
    rv.resize(1200, 740)
    rv.show()
    try:
        rv.open_document(doc, book_id="f04_bk", store=store)
        rv.set_reading_mode("dual")
        rv.set_page_turn_style("curl")
        _flush(qapp, 4)
        before_pm, br, is_dual = rv._capture_stage_snapshot()
        assert not before_pm.isNull() and is_dual is True and br.width() > 100
        assert rv.next_page() is True
        _flush(qapp, 3)
        rv.set_reading_mode("single")
        _flush(qapp, 3)
        single_pm, sbr, s_dual = rv._capture_stage_snapshot()
        assert not single_pm.isNull() and s_dual is False and sbr.width() > 100
    finally:
        rv.close_book()
        rv.deleteLater()
        _flush(qapp, 3)

    # 2d. EbookPdfView page curl offscreen viewport render
    if HAS_QTPDF:
        pdf_path = pdf_exp.export_pdf(
            doc,
            tmp_path / "f04_curl.pdf",
            options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=False),
        )
        pv = EbookPdfView()
        pv.resize(1100, 720)
        pv.show()
        try:
            assert pv.open_pdf(pdf_path, book_id="f04_pdf", title="PDF零抓取", store=store) is True
            pv.set_view_mode("pdf_only")
            _flush(qapp, 6)
            assert pv.next_page() is True
            _flush(qapp, 3)
        finally:
            pv.close_pdf()
            pv.close()
            pv.deleteLater()
            _flush(qapp, 3)

    store.close()
    ebook_store_mod._close_all_ebook_stores()
    assert grab_hits == []


# ---------------------------------------------------------------------------
# 3. OmniBar, IntentPopover, MiniPill & Music Dirty-Signature Guards
# ---------------------------------------------------------------------------


def test_omnibar_and_hidden_popover_dirty_signature_short_circuit(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio_theme.apply("obsidian", app=qapp, accent="cobalt", density="comfortable", scale=100)
    host_win = QWidget()
    host_win.resize(1100, 680)
    bar = OmniBar(_make_stub_omnibar_host(tmp_path), host_win)
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False
    host_win.show()
    _flush(qapp, 3)

    try:
        qss_calls: list[str] = []
        orig_set_qss = QWidget.setStyleSheet

        def _spy_qss(self, qss: str) -> None:
            if bar.isAncestorOf(self) or self is bar or pop.isAncestorOf(self) or self is pop:
                qss_calls.append(self.objectName() or type(self).__name__)
            orig_set_qss(self, qss)

        monkeypatch.setattr(QWidget, "setStyleSheet", _spy_qss)

        # Warm first workspace switch
        bar.set_workspace_mode("cinema")
        qss_calls.clear()

        # Repeated workspace switches & redundant metric syncs MUST emit 0 setStyleSheet calls
        for ws in ("live", "music", "ebook", "grab", "cinema", "live", "cinema"):
            bar.set_workspace_mode(ws)
            bar._sync_metrics_layout()
        bar.sync_music_playback_state(playing=False, title="", invalid=False)
        bar.apply_theme()
        assert qss_calls == [], f"Expected 0 redundant OmniBar setStyleSheet calls, got {len(qss_calls)}: {qss_calls}"

        # Hidden IntentPopover skips chip hardening/rebuilds until shown
        harden_resume_calls: list[int] = []
        orig_harden_resume = pop._harden_resume_bar

        def _spy_harden_resume(*args, **kwargs):
            if pop.isVisible() or kwargs.get("force"):
                harden_resume_calls.append(1)
            return orig_harden_resume(*args, **kwargs)

        monkeypatch.setattr(pop, "_harden_resume_bar", _spy_harden_resume)
        entry = ResumeEntry(
            workspace="cinema",
            item_id="c1",
            title="星际穿越",
            subtitle="第1集",
            progress_label="12:30 / 45:00",
            position_value=750.0,
            updated_at=time.time(),
            payload={},
        )
        assert not pop.isVisible()
        pop.set_resume_entries([entry])
        pop.apply_theme()
        assert pop._resume_chips_dirty is True
        assert harden_resume_calls == []
        assert qss_calls == []

        # Showing popover flushes deferred chip sync cleanly
        assert pop.show_resume_suggestions(anchor=bar.resume_btn) is True
        assert pop.isVisible()
        assert pop._resume_chips_dirty is False
        assert len(harden_resume_calls) >= 1
    finally:
        pop.dismiss()
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 4)


def test_minipill_and_music_page_dirty_signature_guards(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio_theme.apply("obsidian", app=qapp, accent="cobalt", density="comfortable", scale=100)
    pill = MiniFloatingPill(None)
    pill.show()
    pill.update_metrics(speed_bps=2_400_000.0, running=1, queued=2, avg_pct=40.0, paused=False)
    _flush(qapp, 3)

    qss_hits: list[str] = []
    orig_set_qss = QWidget.setStyleSheet

    def _spy_pill_qss(self, qss: str) -> None:
        if pill.isAncestorOf(self) or self is pill:
            qss_hits.append(self.objectName() or type(self).__name__)
        orig_set_qss(self, qss)

    try:
        monkeypatch.setattr(QWidget, "setStyleSheet", _spy_pill_qss)
        for _ in range(10):
            pill.update_metrics(speed_bps=2_400_000.0, running=1, queued=2, avg_pct=40.0, paused=False)
            pill._sync_metrics_layout()
            pill.apply_theme()
        assert qss_hits == [], f"Expected 0 redundant MiniPill setStyleSheet calls, got {qss_hits}"

        # Theme switch invalidates signature and re-applies cleanly
        studio_theme.apply("alabaster", app=qapp, accent="cobalt", density="comfortable", scale=100)
        _flush(qapp, 2)
        assert len(qss_hits) > 0
    finally:
        monkeypatch.setattr(QWidget, "setStyleSheet", orig_set_qss)
        pill.close()
        pill.deleteLater()
        _flush(qapp, 3)

    # MusicHubPage._apply_theme dirty-sig + _AggregateTrackRow polish short-circuit
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    music_host = SimpleNamespace(s=S.Settings(out_dir=str(tmp_path / "music_dl")))
    page = MusicHubPage(music_host)
    try:
        music_qss_hits: list[int] = []
        orig_page_qss = page.setStyleSheet
        monkeypatch.setattr(page, "setStyleSheet", lambda s: (music_qss_hits.append(1), orig_page_qss(s))[1])
        page._apply_theme()
        page._apply_theme()
        assert music_qss_hits == []

        track = FreeMusicTrack(
            track_id="netease:12345",
            source="netease",
            rid="12345",
            title="夜曲",
            artist="测试歌手",
            album="专辑",
            duration_s=210,
            source_label="网易云",
            quality_hint="无损",
        )
        row = _AggregateTrackRow(0, track, default_quality="flac", parent=page)
        unpolish_hits: list[str] = []
        orig_state_style = row.state_lbl.style()
        orig_btn_style = row.dl_btn.style()
        monkeypatch.setattr(
            row.state_lbl,
            "style",
            lambda: SimpleNamespace(
                unpolish=lambda w: (unpolish_hits.append("state"), orig_state_style.unpolish(w))[1],
                polish=orig_state_style.polish,
            ),
        )
        monkeypatch.setattr(
            row.dl_btn,
            "style",
            lambda: SimpleNamespace(
                unpolish=lambda w: (unpolish_hits.append("btn"), orig_btn_style.unpolish(w))[1],
                polish=orig_btn_style.polish,
            ),
        )
        for pct in range(10, 95, 10):
            snap = MD.DownloadTaskSnapshot(
                task_id="t_1",
                track=track,
                requested_quality="flac",
                state="downloading",
                stage_text=f"下载中 {pct}%",
                downloaded_bytes=pct * 1000,
                total_bytes=100_000,
                speed_bps=120_000.0,
            )
            row.apply_snapshot(snap)
        # Tone transitioned ONCE (None -> accent/cancel); subsequent 8 progress ticks skipped unpolish/polish!
        assert unpolish_hits == ["state", "btn"]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(qapp, 3)


# ---------------------------------------------------------------------------
# 4. LiveChannelDelegate 256-Entry Pre-Scaled Logo LRU Cache
# ---------------------------------------------------------------------------


def test_live_channel_delegate_scaled_logo_lru_256_hit_and_eviction(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    delegate = LiveChannelDelegate()
    assert delegate.MAX_SCALED_LOGO_CACHE == 256

    logo_bytes = _make_png_bytes(32, 160, 220, (64, 48))
    ch = LiveChannel(
        key="ch-lru-1",
        name="测试卫视",
        provider="Public",
        country="中国",
        language="中文",
        category="综合",
        url="https://93.184.216.34/ch1.m3u8",
        source_type="hls",
    )
    row = VirtualChannelRow(
        channel=ch,
        status_key="verified",
        status_label="可用",
        resolution="1080P",
        is_favorite=False,
        is_active=False,
        tooltip="",
        logo_bytes=logo_bytes,
    )
    view = VirtualChannelListView()
    try:
        view.set_rows([row], preserve_scroll=False)
        metrics = delegate.compute_metrics(view.font())
        row_rect = QRect(0, 0, max(380, metrics.min_width), metrics.row_height)

        scale_calls: list[int] = []
        orig_scaled = QPixmap.scaled

        def _spy_scaled(self, *args, **kwargs):
            scale_calls.append(1)
            return orig_scaled(self, *args, **kwargs)

        monkeypatch.setattr(QPixmap, "scaled", _spy_scaled)

        # Paint the same row 25 times -> SmoothTransformation runs ONCE, remaining 24 frames hit LRU!
        img = QImage(row_rect.width(), row_rect.height(), QImage.Format.Format_ARGB32)
        for _ in range(25):
            img.fill(Qt.GlobalColor.black)
            opt = QStyleOptionViewItem()
            opt.rect = QRect(row_rect)
            opt.font = view.font()
            p = QPainter(img)
            delegate.paint(p, opt, view.channel_model.index(0, 0))
            p.end()

        assert len(scale_calls) == 1, f"Expected 1 scaled logo computation across 25 frames, got {len(scale_calls)}"
        assert len(delegate._scaled_logo_cache) == 1

        # Verify bounded 256-entry LRU eviction
        delegate._scaled_logo_cache.clear()
        pm = QPixmap(40, 30)
        pm.fill(QColor(80, 120, 200))
        for i in range(270):
            delegate._resolve_scaled_logo_pixmap(pm, 20 + (i % 90), 14 + (i // 90), 1.0)
        assert len(delegate._scaled_logo_cache) == 256
    finally:
        view.close()
        view.deleteLater()
        _flush(qapp, 3)


# ---------------------------------------------------------------------------
# 5. Command Palette 75ms Debounce & Pooled Row Widget Reuse
# ---------------------------------------------------------------------------


def test_command_palette_debounce_and_row_widget_pooling(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = QWidget()
    host.resize(700, 480)
    cmds = [
        ("影院", "Ctrl+Shift+1", lambda: None),
        ("直播", "Ctrl+Shift+2", lambda: None),
        ("音乐", "Ctrl+Shift+3", lambda: None),
        ("采集", "Ctrl+Shift+4", lambda: None),
        ("主题 · 深色", "Obsidian", lambda: None),
        ("主题 · 浅色", "Alabaster", lambda: None),
        ("控制中心", "Ctrl+7", lambda: None),
    ]
    pal = GlobalCommandPalette(host, cmds)
    try:
        assert 60 <= pal._search_debounce_timer.interval() <= 90
        assert pal._search_debounce_timer.isSingleShot() is True

        host.show()
        pal.popup()
        _flush(qapp, 3)
        assert len(pal._row_btns) == len(cmds)
        pooled_btn_0_id = id(pal._row_btns[0])
        pooled_btn_1_id = id(pal._row_btns[1])

        # Track _rebuild invocations during user typing
        rebuild_queries: list[str] = []
        orig_rebuild = pal._rebuild
        monkeypatch.setattr(pal, "_rebuild", lambda q: (rebuild_queries.append(q), orig_rebuild(q))[1])

        # Rapid user keystrokes debounce instead of rebuilding per keystroke
        QTest.keyClicks(pal._input, "zt")
        assert rebuild_queries == [], f"Expected debounced typing, got immediate rebuilds: {rebuild_queries}"
        assert pal._search_debounce_timer.isActive() is True

        _wait_ms(qapp, 120)
        assert rebuild_queries == ["zt"]
        assert pal._entries and all("主题" in lbl for lbl, _h, _fn in pal._entries)

        # Row widgets MUST be reused from the pool (same QPushButton instances!)
        assert id(pal._row_btns[0]) == pooled_btn_0_id
        assert id(pal._row_btns[1]) == pooled_btn_1_id
        assert len(pal._row_pool) == len(cmds)

        # Programmatic _refresh_results() works immediately without waiting for timer
        pal._refresh_results("直播")
        assert [lbl for lbl, _h, _fn in pal._entries] == ["直播"]
        assert id(pal._row_btns[0]) == pooled_btn_0_id
    finally:
        pal.dismiss()
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp, 4)


# ---------------------------------------------------------------------------
# 6. TransfersPage Search Debounce & _spark_timer Lifecycle
# ---------------------------------------------------------------------------


def test_transfers_search_debounce_and_spark_timer_stops_when_hidden_or_idle(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _StubTransfersHost(tmp_path)
    page = TransfersPage(host)
    page.resize(980, 620)
    try:
        assert 60 <= page._search_debounce_timer.interval() <= 90
        assert page._search_debounce_timer.isSingleShot() is True

        # Hidden at init with 0 tasks -> _spark_timer MUST NOT run
        assert page._spark_timer.isActive() is False

        # Show with 0 running tasks (idle + queued only) -> _spark_timer stays stopped!
        q_spec = TaskSpec(url="https://example.invalid/q1", platform="youtube", kind="single", out_dir=str(tmp_path / "dl"))
        q_task = TaskState(spec=q_spec, status=QUEUED, cur_name="queued_video.mp4")
        host.sched.tasks[q_task.id] = q_task
        page.show()
        _flush(qapp, 3)
        page.refresh()
        assert page._spark_timer.isActive() is False

        # Transition task to RUNNING while visible -> _spark_timer activates
        r_spec = TaskSpec(url="https://example.invalid/r1", platform="bilibili", kind="single", out_dir=str(tmp_path / "dl"))
        r_task = TaskState(spec=r_spec, status=RUNNING, cur_name="alpha_movie.mp4", speed=1_500_000.0)
        host.sched.tasks[r_task.id] = r_task
        page.refresh()
        assert page._spark_timer.isActive() is True

        # Hide page while task is still RUNNING -> _spark_timer MUST stop immediately!
        page.hide()
        _flush(qapp, 2)
        assert page._spark_timer.isActive() is False

        # Tasks update while hidden MUST NOT restart _spark_timer
        host.tasks_updated.emit()
        _flush(qapp, 2)
        assert page._spark_timer.isActive() is False

        # Show again while still RUNNING -> resumes
        page.show()
        _flush(qapp, 2)
        assert page._spark_timer.isActive() is True

        # RUNNING -> DONE (running_n == 0) -> _spark_timer MUST stop immediately!
        r_task.status = DONE
        page.refresh()
        assert page._spark_timer.isActive() is False
        page._sample_speed()
        assert page._spark_timer.isActive() is False

        # Search box debounce on user typing
        search_calls: list[str] = []
        orig_set_search = page.model.set_search
        monkeypatch.setattr(page.model, "set_search", lambda t: (search_calls.append(t), orig_set_search(t))[1])

        page.search_box.setFocus()
        QTest.keyClicks(page.search_box, "alpha")
        assert search_calls == [], f"Expected debounced Transfers search, got {search_calls}"
        assert page._search_debounce_timer.isActive() is True

        _wait_ms(qapp, 120)
        assert search_calls == ["alpha"]
        assert page.model.rowCount() == 1
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(qapp, 4)


# ---------------------------------------------------------------------------
# 7. Hygiene Gate: Zero #RRGGBB Outside theme.py, Tooltip <= 20, UTF-8 LF, Privacy Gate
# ---------------------------------------------------------------------------


def test_f04_owned_files_hygiene_hex_tooltip_lf_and_privacy_gate() -> None:
    needles = privacy_gate.words()
    for fname in OWNED_STUDIO_FILES:
        path = STUDIO_DIR / fname
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {fname}"
        assert b"\r\n" not in raw, f"CRLF in {fname}"
        text = raw.decode("utf-8")
        if fname != "theme.py":
            hits = _HEX6_RE.findall(text)
            assert hits == [], f"Hardcoded #RRGGBB hex literal in {fname}: {hits}"
        tree = ast.parse(text, filename=fname)
        assert tooltip_violations(f"studio/{fname}", tree) == []
        if needles:
            assert not privacy_gate.hit(fname.encode("utf-8") + b"\n" + raw, needles), f"privacy_gate hit in {fname}"

    self_path = Path(__file__).resolve()
    self_raw = self_path.read_bytes()
    assert not self_raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in self_raw
    if needles:
        assert not privacy_gate.hit(self_path.name.encode("utf-8") + b"\n" + self_raw, needles)
