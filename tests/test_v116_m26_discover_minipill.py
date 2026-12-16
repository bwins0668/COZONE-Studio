"""v1.1.6 M26 tests: DiscoverHub Music HiFi Master badges, CNHiFi direct lane, Radar chip & MiniPill HiFi badge."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QPoint, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDragLeaveEvent, QFont, QFontMetrics, QImage
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cozone.core import settings as _settings
from cozone.core.aggregation_models import CatalogItem, ProviderInfo, SearchPage
from cozone.core.cnhifi_direct_bridge import CnHifiDirectMasterBridge, CnHifiMasterEntry
from cozone.gui.studio.discover_admission import wcag_contrast_ratio
from cozone.gui.studio.mini_pill import MiniFloatingPill, MiniPill
from cozone.gui.studio.page_discover import (
    DiscoverHubPage,
    MusicQualityBadge,
    classify_music_quality_badge,
    rank_music_catalog_items,
)
from cozone.gui.studio.theme import STUDIO_THEMES, resolved_tokens, studio_theme
from cozone.gui.studio.widgets import StudioCard
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
from tests.test_v091_copy_guard import brand_violations, hype_violations, tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def app() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.bootstrap(inst, "obsidian")
    return inst


def _flush(app_inst: QApplication, ticks: int = 5) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app_inst.processEvents()


def _wait_until(app_inst: QApplication, predicate, *, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app_inst.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app_inst.processEvents()
    return bool(predicate())


@pytest.fixture(autouse=True)
def _restore_theme_and_font(app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_font = QFont(app.font())
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)
    try:
        yield
    finally:
        app.setFont(prev_font)
        studio_theme.apply(
            prev_pref,
            app=app,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
        )
        _flush(app)


def _make_stub_host():
    toasts: list[str] = []

    class _StubHost:
        def __init__(self):
            self.toasts = toasts
            self.toast_requested = SimpleNamespace(emit=toasts.append)
            self.tasks_updated = SimpleNamespace(emit=lambda: None)
            self._tasks_dirty = False
            self.s = SimpleNamespace(
                captions=False,
                out_dir="",
                proxy_for=lambda _k: None,
                cookie_spec=lambda _p: "",
                cookie_choice=lambda _p: SimpleNamespace(mode="none"),
                reserve_gb=lambda: 1.0,
            )
            self.sched = SimpleNamespace(admit=lambda *_a, **_kw: SimpleNamespace(created=True, task_id="t_1"))

        def proxy_manager(self):
            return SimpleNamespace(acquire=lambda: None)

        def admit_text(self, text, **kwargs):
            return 1, 0, []

    return _StubHost()


class _FakeMusicController(QWidget):
    """Lightweight deterministic AggregationController substitute for MusicWorkspace GUI tests."""

    search_finished = Signal(int, object)
    detail_finished = Signal(int, str, object)
    failed = Signal(int, str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.generation: int = 0
        self.state: str = "idle"
        self.proxy = None
        self.registry = None
        self.provider_infos = (
            ProviderInfo(id="cnhifi_music", name="CNHiFi 母带", kind="music"),
            ProviderInfo(id="qing_tx", name="QQ音乐", kind="music"),
            ProviderInfo(id="qing_wy", name="网易云音乐", kind="music"),
            ProviderInfo(id="netease_music", name="网易公开源", kind="music"),
        )
        self.last_query: str = ""
        self.cancel_count: int = 0

    def search(self, query: str, *, provider_ids=()):
        self.generation += 1
        self.state = "running"
        self.last_query = query

    def emit_pages(self, items: list[CatalogItem]) -> None:
        self.state = "finished"
        grouped: dict[str, list[CatalogItem]] = {}
        for it in items:
            grouped.setdefault(it.provider_id, []).append(it)
        pages = tuple(SearchPage(provider_id=pid, items=tuple(grp)) for pid, grp in grouped.items())
        self.search_finished.emit(self.generation, pages)

    def detail(self, _item):
        self.generation += 1

    def cancel(self):
        self.cancel_count += 1
        self.generation += 1
        self.state = "idle"

    def close(self):
        self.state = "idle"


class _MockCnHifiBridge:
    """Thread-safe injectable mock matching CnHifiDirectMasterBridge contract."""

    def __init__(
        self,
        entries: list[CnHifiMasterEntry] | None = None,
        *,
        configured: bool = True,
        delay_s: float = 0.0,
        gate: threading.Event | None = None,
    ):
        self._entries = list(entries or [])
        self._configured = bool(configured)
        self._delay_s = float(delay_s)
        self._gate = gate
        self.calls: list[str] = []
        self.cancelled_calls: int = 0

    def is_configured(self) -> bool:
        return self._configured

    def search_master_entries(self, query: str, *, limit: int = 12, stop=None, timeout_s=None):
        self.calls.append(query)
        if self._gate is not None:
            deadline = time.monotonic() + (float(timeout_s) if timeout_s else 1.5)
            while not self._gate.is_set() and time.monotonic() < deadline:
                if stop is not None and stop.is_set():
                    self.cancelled_calls += 1
                    return []
                time.sleep(0.01)
        elif self._delay_s > 0:
            end = time.monotonic() + self._delay_s
            while time.monotonic() < end:
                if stop is not None and stop.is_set():
                    self.cancelled_calls += 1
                    return []
                time.sleep(0.01)
        if stop is not None and stop.is_set():
            self.cancelled_calls += 1
            return []
        return list(self._entries[:limit])


def _sample_music_catalog() -> list[CatalogItem]:
    return [
        CatalogItem(
            provider_id="netease_music",
            item_id="mp3_1",
            kind="music",
            title="渡口",
            creators=("蔡琴",),
            album="民歌蔡琴",
            duration=248,
            formats=("MP3 320k",),
        ),
        CatalogItem(
            provider_id="qing_wy",
            item_id="flac_1",
            kind="music",
            title="渡口 (无损版)",
            creators=("蔡琴",),
            album="民歌蔡琴",
            duration=248,
            formats=("FLAC",),
        ),
        CatalogItem(
            provider_id="qing_tx",
            item_id="hires_1",
            kind="music",
            title="渡口 (24bit/96kHz)",
            creators=("蔡琴",),
            album="民歌蔡琴 Hi-Res",
            duration=248,
            formats=("FLAC 24bit/96kHz",),
            description="Hi-Res 高解析",
        ),
        CatalogItem(
            provider_id="cnhifi_music",
            item_id="master_1",
            kind="music",
            title="渡口 · 蔡琴发烧金曲母带典藏",
            creators=("蔡琴",),
            album="民歌蔡琴 (24bit/192kHz Master)",
            duration=248,
            formats=("FLAC 24bit/192kHz",),
            description="FLAC 24bit/192kHz",
            evidence=("cnhifi:spec:FLAC 24bit/192kHz",),
        ),
        CatalogItem(
            provider_id="cnhifi_music",
            item_id="dsd_1",
            kind="music",
            title="渡口 (SACD-DSD64 原盘)",
            creators=("蔡琴",),
            album="民歌蔡琴 SACD",
            duration=248,
            formats=("SACD DSD64",),
            description="SACD DSD64",
            evidence=("cnhifi:spec:SACD DSD64",),
        ),
    ]


def _sample_cnhifi_entries() -> list[CnHifiMasterEntry]:
    return [
        CnHifiMasterEntry(
            entry_id="1001",
            title="渡口 · 蔡琴发烧金曲母带典藏",
            artist="蔡琴",
            album="民歌蔡琴 (24bit/192kHz Master)",
            format_badge="FLAC 24bit/192kHz",
            sample_rate_hz=192000,
            bit_depth=24,
            is_dsd=False,
            dsd_rate_label="",
            cover_url="",
            source_url="https://hires.cnhifi.net/show/?id=1001",
            file_size_text="1.86 GB",
        ),
        CnHifiMasterEntry(
            entry_id="1008",
            title="渡口 · SACD DSD128 母带复刻",
            artist="蔡琴",
            album="民歌蔡琴 DSD128",
            format_badge="SACD DSD128",
            sample_rate_hz=5644800,
            bit_depth=1,
            is_dsd=True,
            dsd_rate_label="DSD128",
            cover_url="",
            source_url="https://hires.cnhifi.net/show/?id=1008",
            file_size_text="3.40 GB",
        ),
    ]


def _attach_real_music_workspace(page: DiscoverHubPage):
    from cozone.gui.music_workspace import MusicWorkspace

    ctrl = _FakeMusicController(page)
    idx = 2  # "music" in _TAB_ORDER
    container = page.stack.widget(idx)
    lay = container.layout()
    while lay.count():
        it = lay.takeAt(0)
        old = it.widget()
        if old is not None:
            old.hide()
            old.deleteLater()
    mw = MusicWorkspace(
        container,
        controller=ctrl,
        confirm_downloads=lambda _sel: True,
        connection_presets=(),
        embedded_in_discover=True,
    )
    lay.addWidget(mw, 1)
    page._built["music"] = True
    page._widgets["music"] = mw
    page._collection_ctrls["music"] = ctrl
    page._controllers.append(ctrl)
    mw.results_updated.connect(lambda _n, wk=mw: page._on_music_workspace_results_updated(wk))
    page._bind_collection_controller_signals("music", mw, ctrl)
    return mw, ctrl


def _extract_qss_color(qss: str, prop: str) -> QColor | None:
    pat = re.compile(rf"(?<![-\w]){re.escape(prop)}\s*:\s*([^;}}]+)")
    matches = pat.findall(qss or "")
    for raw in reversed(matches):
        val = raw.strip()
        if val.startswith("#"):
            c = QColor(val)
            if c.isValid():
                return c
    return None


def _image_has_visible_content(img: QImage) -> bool:
    if img.isNull() or img.width() < 200 or img.height() < 80:
        return False
    samples: set[tuple[int, int, int]] = set()
    step_x = max(1, img.width() // 24)
    step_y = max(1, img.height() // 16)
    for y in range(0, img.height(), step_y):
        for x in range(0, img.width(), step_x):
            c = QColor(img.pixel(x, y))
            samples.add((c.red(), c.green(), c.blue()))
    return len(samples) >= 4


# ---------------------------------------------------------------------------
# 1. Quality Badge Classification & Ranking
# ---------------------------------------------------------------------------


def test_classify_music_quality_badge_tiers_and_false_positive_guard() -> None:
    items = _sample_music_catalog()
    by_id = {it.item_id: classify_music_quality_badge(it) for it in items}

    assert by_id["mp3_1"] is None
    assert by_id["flac_1"] == MusicQualityBadge(tier="flac", label="FLAC", detail="FLAC", rank=1, verified_master=False)
    assert by_id["hires_1"] is not None and by_id["hires_1"].tier == "hires" and by_id["hires_1"].label == "Hi-Res"
    assert by_id["master_1"] is not None and by_id["master_1"].tier == "master" and by_id["master_1"].label == "Master"
    assert by_id["master_1"].verified_master is True
    assert by_id["dsd_1"] is not None and by_id["dsd_1"].tier == "dsd" and by_id["dsd_1"].label == "DSD64"
    assert by_id["dsd_1"].verified_master is True

    # Direct CnHifiMasterEntry classification
    entry_badge = classify_music_quality_badge(_sample_cnhifi_entries()[1])
    assert entry_badge is not None and entry_badge.tier == "dsd" and entry_badge.label == "DSD128"

    # Guard against 24/7 or dates false-matching Hi-Res
    lofi = CatalogItem(
        provider_id="netease_music",
        item_id="lofi_247",
        kind="music",
        title="24/7 Study Beats (2025-04-01)",
        creators=("LoFi",),
        formats=("MP3",),
    )
    assert classify_music_quality_badge(lofi) is None


def test_rank_music_catalog_items_prioritizes_dsd_master_hires_flac_and_dedups() -> None:
    items = _sample_music_catalog()
    dup_master = CatalogItem(
        provider_id="cnhifi_music",
        item_id="master_1",
        kind="music",
        title="渡口 · 蔡琴发烧金曲母带典藏",
        creators=("蔡琴",),
        album="民歌蔡琴",
        formats=(),
    )
    unrelated_dsd = CatalogItem(
        provider_id="cnhifi_music",
        item_id="dsd_unrelated",
        kind="music",
        title="完全无关交响曲 [DSD256]",
        creators=("Other",),
        formats=("DSD256",),
    )

    ranked = rank_music_catalog_items([*items, dup_master, unrelated_dsd], keyword="渡口")
    ids = [it.item_id for it in ranked]
    assert ids == ["dsd_1", "master_1", "hires_1", "flac_1", "mp3_1", "dsd_unrelated"]
    # Dedup retains richer formats metadata
    master_kept = next(it for it in ranked if it.item_id == "master_1")
    assert "FLAC 24bit/192kHz" in master_kept.formats


# ---------------------------------------------------------------------------
# 2. DiscoverHubPage Music Tab Badges, CNHiFi Non-Blocking Lane & Radar Chip
# ---------------------------------------------------------------------------


def test_discover_music_tab_surfaces_quality_badges_and_hifi_summary(app: QApplication) -> None:
    host = _make_stub_host()
    page = DiscoverHubPage(host, cnhifi_bridge=_MockCnHifiBridge(configured=False))
    mw, ctrl = _attach_real_music_workspace(page)
    try:
        page.resize(960, 640)
        page.show()
        _flush(app)

        # Hidden on non-music tabs
        page.ensure_tab("magnet")
        _flush(app)
        assert page.music_hifi_bar.isHidden()

        # Visible on music tab
        page.ensure_tab("music")
        _flush(app)
        assert not page.music_hifi_bar.isHidden()
        assert page.music_hifi_lead_lbl.text() == "HiFi 无损优先"

        # Execute search and deliver unsorted mixed-quality results
        page.search_keyword("渡口", tab="music")
        ctrl.emit_pages(_sample_music_catalog())
        _flush(app, 8)

        assert page.tab_state("music") == "ok"
        assert page.tab_count("music") == 5

        # Ranked order in table: DSD64 -> Master -> Hi-Res -> FLAC -> MP3
        badges = page.music_result_badges()
        assert [lbl for _t, lbl in badges] == ["DSD64", "Master", "Hi-Res", "FLAC"]

        # Verify visual badge cellWidgets in Col 4 for lossless rows and plain cell for MP3
        for row, expected_lbl in enumerate(("DSD64", "Master", "Hi-Res", "FLAC")):
            cw = mw.results_table.cellWidget(row, 4)
            assert cw is not None, f"Row {row} missing quality badge cellWidget"
            b_lbl = cw.findChild(QLabel, "discoverMusicQualityBadge")
            assert b_lbl is not None and b_lbl.text() == expected_lbl
        assert mw.results_table.cellWidget(4, 4) is None
        assert mw.results_table.item(4, 4).text() != ""

        summary = page.music_hifi_summary()
        assert summary["dsd"] == 1
        assert summary["master"] == 1
        assert summary["hires"] == 1
        assert summary["flac"] == 1
        assert summary["total"] == 5
        assert "已识别 4 项" in page.music_hifi_lead_lbl.text()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_discover_music_cnhifi_direct_bridge_non_blocking_merge(app: QApplication) -> None:
    gate = threading.Event()
    mock_bridge = _MockCnHifiBridge(_sample_cnhifi_entries(), configured=True, gate=gate)
    host = _make_stub_host()
    page = DiscoverHubPage(host, cnhifi_bridge=mock_bridge)
    mw, ctrl = _attach_real_music_workspace(page)
    try:
        page.resize(960, 640)
        page.show()
        page.ensure_tab("music")
        _flush(app)

        # Start search: main results complete BEFORE CNHiFi gate opens -> must NEVER block!
        page.search_keyword("渡口", tab="music")
        base_items = [
            CatalogItem(
                provider_id="netease_music",
                item_id="mp3_base",
                kind="music",
                title="渡口",
                creators=("蔡琴",),
                album="民歌蔡琴",
                duration=248,
                formats=("MP3 320k",),
            ),
            CatalogItem(
                provider_id="qing_wy",
                item_id="flac_base",
                kind="music",
                title="渡口 (FLAC)",
                creators=("蔡琴",),
                album="民歌蔡琴",
                duration=248,
                formats=("FLAC",),
            ),
        ]
        ctrl.emit_pages(base_items)
        _flush(app, 6)

        # Main results already shown immediately without waiting on CNHiFi!
        assert page.tab_state("music") == "ok"
        assert mw.results_table.rowCount() == 2
        assert page.music_cnhifi_status_lbl.text() == "CNHiFi 检索中…"

        # Now release CNHiFi direct master lane -> merges asynchronously & ranks masters at top!
        gate.set()
        assert _wait_until(app, lambda: mw.results_table.rowCount() == 4, timeout_s=2.0)

        assert mock_bridge.calls == ["渡口"]
        badges = page.music_result_badges()
        assert [lbl for _t, lbl in badges] == ["DSD128", "Master", "FLAC"]
        assert page.tab_count("music") == 4
        assert page.music_cnhifi_status_lbl.text() == "CNHiFi 母带 +2"
        assert page.music_hifi_summary()["cnhifi_masters"] == 2
    finally:
        gate.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_discover_music_cnhifi_stale_generation_cancelled_and_dropped(app: QApplication) -> None:
    gate1 = threading.Event()
    bridge1 = _MockCnHifiBridge(_sample_cnhifi_entries(), configured=True, gate=gate1)
    host = _make_stub_host()
    page = DiscoverHubPage(host, cnhifi_bridge=bridge1)
    mw, ctrl = _attach_real_music_workspace(page)
    try:
        page.ensure_tab("music")
        page.search_keyword("旧歌A", tab="music")
        gen1 = page.active_generation("music")
        _wait_until(app, lambda: len(bridge1.calls) >= 1, timeout_s=1.0)

        # Supersede with Search 2 using unconfigured bridge
        page.set_cnhifi_bridge(_MockCnHifiBridge(configured=False))
        page.search_keyword("新歌B", tab="music")
        gen2 = page.active_generation("music")
        assert gen2 > gen1

        # Deliver Search 2 main result
        ctrl.emit_pages(
            [
                CatalogItem(
                    provider_id="qing_wy",
                    item_id="new_flac",
                    kind="music",
                    title="新歌B",
                    creators=("歌手B",),
                    formats=("FLAC",),
                )
            ]
        )
        _flush(app, 6)
        assert mw.results_table.rowCount() == 1

        # Release Search 1's blocked CNHiFi thread & inject direct stale callback -> MUST be dropped!
        gate1.set()
        page._on_cnhifi_lane_ready(gen1, "旧歌A", tuple(_sample_cnhifi_entries()))
        _flush(app, 6)
        assert mw.results_table.rowCount() == 1
        assert [lbl for _t, lbl in page.music_result_badges()] == ["FLAC"]
    finally:
        gate1.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_discover_music_cnhifi_real_bridge_with_mock_provider(app: QApplication) -> None:
    """Exercise the real CnHifiDirectMasterBridge class backed by a mock provider."""
    class _FakeProvider:
        def search(self, query: str, limit: int = 12, **_kw):
            return SimpleNamespace(
                items=[
                    CatalogItem(
                        provider_id="cnhifi_music",
                        item_id="9001",
                        kind="music",
                        title=f"{query} [DSD64 SACD]",
                        creators=("Miles Davis",),
                        album="Kind of Blue",
                        formats=("SACD DSD64",),
                    )
                ]
            )

    real_bridge = CnHifiDirectMasterBridge(
        provider=_FakeProvider(),
        search_timeout_s=1.0,
        include_offline_showcase=False,
    )
    host = _make_stub_host()
    page = DiscoverHubPage(host, cnhifi_bridge=real_bridge)
    mw, ctrl = _attach_real_music_workspace(page)
    try:
        page.ensure_tab("music")
        page.search_keyword("Kind of Blue", tab="music")
        ctrl.emit_pages([])  # Empty primary search -> CNHiFi direct master still surfaces!
        assert _wait_until(app, lambda: mw.results_table.rowCount() == 1, timeout_s=2.0)
        assert page.tab_state("music") == "ok"
        assert page.tab_count("music") == 1
        assert page.music_result_badges() == [("Kind of Blue [DSD64 SACD]", "DSD64")]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_discover_music_radar_chip_signal_and_visibility(app: QApplication) -> None:
    host = _make_stub_host()
    page = DiscoverHubPage(host, cnhifi_bridge=_MockCnHifiBridge(configured=False))
    mw, ctrl = _attach_real_music_workspace(page)
    radar_hits: list[bool] = []
    page.open_music_radar_requested.connect(lambda: radar_hits.append(True))
    try:
        page.resize(940, 620)
        page.show()
        _flush(app)

        for non_music in ("magnet", "netdisk", "ebooks"):
            page._built[non_music] = True
            page._widgets[non_music] = QWidget(page)
            page.ensure_tab(non_music)
            _flush(app)
            assert page.music_hifi_bar.isHidden()

        # Music tab idle state -> chip visible & clickable
        page.ensure_tab("music")
        _flush(app)
        assert not page.music_hifi_bar.isHidden()
        assert page.music_radar_btn.isVisible()
        assert page.music_radar_btn.text() == "私人 HiFi 雷达"
        assert page.music_radar_btn.accessibleName().strip() != ""
        assert bool(page.music_radar_btn.focusPolicy() & Qt.TabFocus)
        assert len(re.sub(r"\s+", "", page.music_radar_btn.toolTip())) <= 20

        page.music_radar_btn.click()
        assert radar_hits == [True]

        # Still visible after search results load (when state_strip hides)
        page.search_keyword("渡口", tab="music")
        ctrl.emit_pages(_sample_music_catalog())
        _flush(app, 6)
        assert page.state_strip.isHidden()
        assert page.music_radar_btn.isVisible()
        page.music_radar_btn.click()
        assert radar_hits == [True, True]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_discover_music_four_themes_wcag_contrast_and_zero_clipping(
    app: QApplication, theme_name: str
) -> None:
    studio_theme.apply(theme_name, app=app)
    _flush(app)

    host = _make_stub_host()
    page = DiscoverHubPage(host, cnhifi_bridge=_MockCnHifiBridge(configured=False))
    mw, ctrl = _attach_real_music_workspace(page)
    try:
        page.resize(940, 620)
        page.show()
        page.ensure_tab("music")
        page.search_keyword("渡口", tab="music")
        ctrl.emit_pages(_sample_music_catalog())
        _flush(app, 6)

        for pair_name, (fg, bg) in page.theme_contrast_pairs().items():
            ratio = wcag_contrast_ratio(fg, bg)
            assert ratio >= 4.5, f"[{theme_name}] DiscoverHubPage.{pair_name}: {fg} on {bg} = {ratio:.2f} < 4.5"

        bar_rect = QRect(0, 0, page.music_hifi_bar.width(), page.music_hifi_bar.height())
        visible_children = [
            w
            for w in (
                page.music_hifi_lead_lbl,
                *page._music_tier_chips.values(),
                page.music_radar_btn,
            )
            if w.isVisible()
        ]
        for w in visible_children:
            tl = w.mapTo(page.music_hifi_bar, QPoint(0, 0))
            wr = QRect(tl.x(), tl.y(), w.width(), w.height())
            assert bar_rect.contains(wr), f"[{theme_name}] {w.objectName()} clipped in music_hifi_bar: {wr} vs {bar_rect}"
            fm = QFontMetrics(w.font())
            req_h = max(fm.height(), fm.boundingRect(w.text()).height())
            assert w.contentsRect().height() >= req_h, f"[{theme_name}] {w.objectName()} vertical clip"
        for i in range(len(visible_children) - 1):
            a = visible_children[i].geometry()
            b = visible_children[i + 1].geometry()
            assert a.right() < b.left(), f"[{theme_name}] music_hifi_bar overlap: {a} vs {b}"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 3. MiniPill.set_hifi_badge Functionality, 4-Theme Contrast & 150%/200% DPI
# ---------------------------------------------------------------------------


def test_minipill_set_hifi_badge_bit_perfect_lossless_and_clear(app: QApplication) -> None:
    assert MiniPill is MiniFloatingPill
    pill = MiniPill(None)
    try:
        pill.show()
        _flush(app)
        assert pill.hifi_badge.isHidden()
        assert pill.hifi_badge_text == ""
        assert pill.hifi_bit_perfect is False

        # Bit-Perfect 96k/24b
        pill.set_now_playing_hint("渡口 - 蔡琴", playing=True)
        pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
        pill.set_hifi_badge("Bit-Perfect 96k/24b", bit_perfect=True)
        _flush(app)

        assert pill.hifi_badge.isVisible()
        assert pill.hifi_badge.text() == "Bit-Perfect 96k/24b"
        assert pill.hifi_badge_text == "Bit-Perfect 96k/24b"
        assert pill.hifi_bit_perfect is True
        assert pill.hifi_badge.property("bitPerfect") is True
        assert pill.hifi_badge.toolTip() == "HiFi 独占直通"
        assert len(re.sub(r"\s+", "", pill.hifi_badge.toolTip())) <= 20

        # Non-bit-perfect lossless
        pill.set_hifi_badge("FLAC 48k/24b", bit_perfect=False)
        _flush(app)
        assert pill.hifi_badge.isVisible()
        assert pill.hifi_badge.text() == "FLAC 48k/24b"
        assert pill.hifi_bit_perfect is False
        assert pill.hifi_badge.property("bitPerfect") is False
        assert pill.hifi_badge.toolTip() == "HiFi 无损音频输出"

        # Explicit clear
        pill.set_hifi_badge("")
        _flush(app)
        assert pill.hifi_badge.isHidden()
        assert pill.hifi_badge_text == ""

        # Playback stop automatically clears active HiFi badge
        pill.set_hifi_badge("Bit-Perfect 192k/24b", bit_perfect=True)
        _flush(app)
        assert pill.hifi_badge.isVisible()
        pill.set_now_playing_hint("", playing=False)
        _flush(app)
        assert pill.hifi_badge.isHidden()
        assert pill.hifi_badge_text == ""
    finally:
        pill.close()
        pill.deleteLater()
        _flush(app)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_minipill_hifi_badge_wcag_contrast_all_4_themes(
    app: QApplication, theme_name: str
) -> None:
    studio_theme.apply(theme_name, app=app)
    _flush(app)

    pill = MiniFloatingPill(None)
    try:
        pill.set_now_playing_hint("渡口 - 蔡琴", playing=True)
        pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
        pill.show()

        for text, bp in (
            ("Bit-Perfect 96k/24b", True),
            ("FLAC 48k/24b", False),
            ("DSD64 DoP", False),
        ):
            pill.set_hifi_badge(text, bit_perfect=bp)
            _flush(app)
            fg = _extract_qss_color(pill.hifi_badge.styleSheet(), "color")
            bg = _extract_qss_color(pill.hifi_badge.styleSheet(), "background")
            assert fg is not None and bg is not None, f"[{theme_name}] missing QSS colors on hifi_badge"
            ratio = wcag_contrast_ratio(fg, bg)
            assert ratio >= 4.5, f"[{theme_name}] hifi_badge({text!r}) contrast {ratio:.2f} < 4.5"
            checks = pill.verify_layout_fit()
            assert all(checks.values()), f"[{theme_name}] layout fit failed for {text!r}: {checks}"
    finally:
        pill.close()
        pill.deleteLater()
        _flush(app)


@pytest.mark.parametrize("theme_name", ("obsidian", "alabaster", "paper"))
@pytest.mark.parametrize("dpi_scale", (1.5, 2.0))
def test_minipill_hifi_badge_hidpi_150_and_200_zero_cjk_clipping(
    app: QApplication, theme_name: str, dpi_scale: float
) -> None:
    studio_theme.apply(theme_name, app=app)
    scaled_font = QFont(app.font())
    scaled_font.setPointSizeF(round(9.5 * dpi_scale, 2))
    app.setFont(scaled_font)
    _flush(app)

    pill = MiniFloatingPill(None)
    try:
        pill.set_now_playing_hint("渡口 · 蔡琴无损母带", playing=True)
        pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
        pill.show()

        for badge_txt, bp in (
            ("Bit-Perfect 96k/24b", True),
            ("无损母带 192k/24b", True),
            ("FLAC 48k/24b", False),
        ):
            pill.set_hifi_badge(badge_txt, bit_perfect=bp)
            _flush(app)

            checks = pill.verify_layout_fit()
            assert checks.get("hifi_badge_no_v_clip") is True, (
                f"[{theme_name}@{int(dpi_scale * 100)}%] hifi_badge vertical clip for {badge_txt!r}: {checks}"
            )
            assert checks.get("hifi_badge_no_h_clip") is True, (
                f"[{theme_name}@{int(dpi_scale * 100)}%] hifi_badge horizontal clip for {badge_txt!r}: {checks}"
            )
            assert all(checks.values()), (
                f"[{theme_name}@{int(dpi_scale * 100)}%] MiniPill layout fit failed for {badge_txt!r}: {checks}"
            )

            fm = QFontMetrics(pill.hifi_badge.font())
            req_h = max(fm.height(), fm.boundingRect(badge_txt).height())
            assert pill.hifi_badge.contentsRect().height() >= req_h
            assert pill.hifi_badge.height() >= req_h + 4
    finally:
        pill.close()
        pill.deleteLater()
        _flush(app)


def test_minipill_drag_hover_hides_and_restores_hifi_badge(app: QApplication) -> None:
    pill = MiniFloatingPill(None)
    try:
        pill.set_now_playing_hint("夜曲 - 周杰伦", playing=True)
        pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
        pill.set_hifi_badge("Bit-Perfect 96k/24b", bit_perfect=True)
        pill.show()
        _flush(app)
        assert pill.hifi_badge.isVisible()

        md = QMimeData()
        md.setText("https://example.org/demo.flac")
        try:
            enter_ev = QDragEnterEvent(QPointF(20.0, 20.0), Qt.CopyAction, md, Qt.LeftButton, Qt.NoModifier)
        except TypeError:
            enter_ev = QDragEnterEvent(QPoint(20, 20), Qt.CopyAction, md, Qt.LeftButton, Qt.NoModifier)
        pill.dragEnterEvent(enter_ev)
        _flush(app)
        assert enter_ev.isAccepted()
        assert pill.hifi_badge.isHidden()

        pill.dragLeaveEvent(QDragLeaveEvent())
        _flush(app)
        assert pill.hifi_badge.isVisible()
        assert pill.hifi_badge.text() == "Bit-Perfect 96k/24b"
    finally:
        pill.close()
        pill.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Static Repository & Copy Guards (Zero #hex QSS, Zero Ctrl+F, <= 20 Tip)
# ---------------------------------------------------------------------------


def test_static_zero_hex_in_setstylesheet_and_zero_ctrl_f() -> None:
    targets = (
        REPO_ROOT / "cozone/gui/studio/page_discover.py",
        REPO_ROOT / "cozone/gui/studio/mini_pill.py",
    )
    for path in targets:
        src = path.read_text(encoding="utf-8-sig")
        assert not FORBIDDEN_DISCLOSURE_RE.search(src), f"Forbidden disclosure in {path.name}"
        if path.name == "page_discover.py":
            assert '"Ctrl+F"' not in src, 'Literal "Ctrl+F" forbidden in page_discover.py'

        tree = ast.parse(src)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr != "setStyleSheet":
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    hit = _HEX_COLOR_RE.search(sub.value)
                    assert hit is None, (
                        f"Hardcoded hex color {hit.group(0)!r} in setStyleSheet at {path.name}:{sub.lineno}"
                    )


def test_static_and_runtime_tooltips_at_most_20_chars_and_zero_hype_copy(app: QApplication) -> None:
    for rel in ("studio/page_discover.py", "studio/mini_pill.py"):
        path = REPO_ROOT / "cozone/gui" / rel
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        assert tooltip_violations(rel, tree) == [], f"Tooltip >20 chars in {rel}"
        assert hype_violations(rel, tree) == [], f"Banned hype word in {rel}"
        assert brand_violations(rel, tree) == [], f"Disallowed brand word in {rel}"

    host = _make_stub_host()
    page = DiscoverHubPage(host, cnhifi_bridge=_MockCnHifiBridge(configured=False))
    mw, ctrl = _attach_real_music_workspace(page)
    pill = MiniFloatingPill(None)
    try:
        page.ensure_tab("music")
        page.search_keyword("渡口", tab="music")
        ctrl.emit_pages(_sample_music_catalog())
        pill.set_hifi_badge("Bit-Perfect 96k/24b", bit_perfect=True)
        _flush(app, 6)

        for w in (page.music_radar_btn, pill.hifi_badge, pill.pause_btn, pill.restore_btn, pill._close_btn):
            compact = re.sub(r"\s+", "", w.toolTip())
            assert len(compact) <= 20, f"Runtime tooltip >20 chars on {w.objectName()}: {w.toolTip()!r}"
        for row in range(mw.results_table.rowCount()):
            cell = mw.results_table.item(row, 4)
            if cell is not None and cell.toolTip():
                compact = re.sub(r"\s+", "", cell.toolTip())
                assert len(compact) <= 20, f"Row {row} badge tooltip >20 chars: {cell.toolTip()!r}"
    finally:
        pill.close()
        pill.deleteLater()
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 5. Visual Verification Screenshots
# ---------------------------------------------------------------------------


def _build_minipill_showcase(app: QApplication) -> QWidget:
    from PySide6.QtGui import QPixmap

    base_font = QFont(app.font())
    rows_spec = (
        ("obsidian", 1.0, "渡口 · 蔡琴", "Bit-Perfect 96k/24b", True, "Obsidian · 100% DPI · Bit-Perfect"),
        ("alabaster", 1.0, "夜曲 · 周杰伦", "FLAC 48k/24b", False, "Alabaster · 100% DPI · FLAC Lossless"),
        ("paper", 1.5, "Kind of Blue · Miles", "无损母带 192k/24b", True, "Warm Paper · 150% DPI · CJK Zero-Clip"),
        ("obsidian", 2.0, "渡口 · SACD", "Bit-Perfect 96k/24b", True, "Obsidian · 200% DPI · Zero-Clip"),
    )

    captured: list[tuple[str, dict[str, str], QPixmap]] = []
    for theme_name, scale, track, badge, bp, caption in rows_spec:
        studio_theme.apply(theme_name, app=app)
        toks = resolved_tokens(theme_name, studio_theme.accent_key)
        f = QFont(base_font)
        f.setPointSizeF(round(9.5 * scale, 2))
        app.setFont(f)
        _flush(app, 3)

        p = MiniFloatingPill(None)
        try:
            p.set_now_playing_hint(track, playing=True)
            p.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
            p.set_hifi_badge(badge, bit_perfect=bp)
            p.show()
            _flush(app, 4)
            checks = p.verify_layout_fit()
            assert all(checks.values()), f"Showcase pill clip for {caption}: {checks}"
            captured.append((caption, toks, p.grab()))
        finally:
            p.close()
            p.deleteLater()
            _flush(app, 3)

    app.setFont(base_font)
    studio_theme.apply("obsidian", app=app)
    _flush(app, 3)

    root = QFrame()
    bg_hex = studio_theme.token("bg")
    txt_hex = studio_theme.token("text")
    root.setStyleSheet(f"QFrame {{ background: {bg_hex}; border: none; }}")

    outer = QVBoxLayout(root)
    outer.setContentsMargins(20, 16, 20, 16)
    outer.setSpacing(12)

    hdr = QLabel("M26 MiniPill HiFi Telemetry Badge · Themes & 150%/200% HiDPI Zero-Clip", root)
    hf = QFont(base_font)
    hf.setPointSizeF(11.5)
    hf.setWeight(QFont.Weight.DemiBold)
    hdr.setFont(hf)
    hdr.setStyleSheet(f"color: {txt_hex}; background: transparent;")
    outer.addWidget(hdr)

    for caption, toks, pix in captured:
        band = QFrame(root)
        band.setStyleSheet(
            f"QFrame {{ background: {toks['surface']}; border: 1px solid {toks['border']}; border-radius: 10px; }}"
        )
        bl = QHBoxLayout(band)
        bl.setContentsMargins(14, 10, 14, 10)
        bl.setSpacing(16)

        cap_lbl = QLabel(caption, band)
        cap_f = QFont(base_font)
        cap_f.setPointSizeF(9.5)
        cap_f.setWeight(QFont.Weight.DemiBold)
        cap_lbl.setFont(cap_f)
        cap_lbl.setStyleSheet(f"color: {toks['text']}; background: transparent; border: none;")
        cap_lbl.setFixedWidth(250)
        bl.addWidget(cap_lbl, 0, Qt.AlignVCenter)

        img_lbl = QLabel(band)
        img_lbl.setStyleSheet("background: transparent; border: none;")
        img_lbl.setPixmap(pix)
        img_lbl.setFixedSize(pix.size())
        bl.addWidget(img_lbl, 0, Qt.AlignVCenter)
        bl.addStretch(1)
        outer.addWidget(band)

    root.adjustSize()
    root.setFixedSize(max(1060, root.sizeHint().width() + 20), max(520, root.sizeHint().height() + 12))
    return root


def test_render_m26_discover_and_minipill_screenshots(
    app: QApplication,
    tmp_path: Path,
) -> None:
    export_dirs: list[Path] = [tmp_path]
    extra_dirs = os.environ.get("COZONE_M26_SCREEN_DIRS", "").strip()
    if extra_dirs:
        for raw_dir in extra_dirs.split(os.pathsep):
            clean = raw_dir.strip()
            if clean:
                d = Path(clean)
                d.mkdir(parents=True, exist_ok=True)
                export_dirs.append(d)

    # 1. DiscoverHub Music Tab in Obsidian & Alabaster with DSD / Master / Hi-Res / FLAC badges + Radar chip
    for theme_name in ("obsidian", "alabaster"):
        studio_theme.apply(theme_name, app=app)
        host = _make_stub_host()
        mock_bridge = _MockCnHifiBridge(_sample_cnhifi_entries(), configured=True)
        page = DiscoverHubPage(host, cnhifi_bridge=mock_bridge)
        mw, ctrl = _attach_real_music_workspace(page)
        try:
            page.resize(1040, 660)
            page.show()
            page.ensure_tab("music")
            page.search_keyword("渡口", tab="music")
            ctrl.emit_pages(_sample_music_catalog()[:3])
            assert _wait_until(app, lambda: mw.results_table.rowCount() == 5, timeout_s=2.0)
            _flush(app, 6)

            pm = page.grab()
            assert _image_has_visible_content(pm.toImage()), f"Blank DiscoverHub screenshot for {theme_name}"
            fname = f"M26_discover_music_{theme_name}.png"
            for out_dir in export_dirs:
                dest = out_dir / fname
                assert pm.save(str(dest), "PNG"), f"Failed to save {dest}"
                assert dest.is_file() and dest.stat().st_size > 4096
        finally:
            page.shutdown()
            page.close()
            page.deleteLater()
            _flush(app)

    # 2. MiniPill HiFi Badge across themes & 150%/200% DPI
    showcase = _build_minipill_showcase(app)
    try:
        showcase.show()
        _flush(app, 6)
        pm = showcase.grab()
        assert _image_has_visible_content(pm.toImage()), "Blank MiniPill showcase screenshot"
        fname = "M26_minipill_hifi_themes_dpi.png"
        for out_dir in export_dirs:
            dest = out_dir / fname
            assert pm.save(str(dest), "PNG"), f"Failed to save {dest}"
            assert dest.is_file() and dest.stat().st_size > 4096
    finally:
        showcase.close()
        showcase.deleteLater()
        _flush(app)
