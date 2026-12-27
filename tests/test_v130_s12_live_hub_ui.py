"""v1.3.0 S12 regression suite:
- LiveHubPage & live_list_view zero silent except Exception: pass (AST + shiboken6.isValid guards)
- Pre-indexed case-folded + acronym/pinyin-initial <16ms search across all 37,702 global channels
- Star-favorite pinning & compact "最近常看" (up to 12 channels) quick-access strip with atomic persistence
- Zero scroll-jump during health refresh, 100% pure-native playback (zero WebEngine shell)
- Dual-theme (obsidian & alabaster) WCAG >= 4.5:1 contrast, 0 hardcoded #hex, <=20-char tooltips,
  and zero text clipping at 150% & 200% DPI at 1260x830
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QPushButton, QWidget

from cozone.core import live_health
from cozone.core.famelack_catalog import get_famelack_channels
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import (
    LiveHealthStatus,
    LiveHealthStore,
    load_live_prefs,
    save_live_prefs,
)
from cozone.core.live_probe import LiveProbeResult
from cozone.gui.studio.live_list_view import (
    ChannelSearchIndex,
    LiveChannelDelegate,
    contrast_ratio,
    extract_search_initials,
    hanzi_pinyin_initial,
)
from cozone.gui.studio.page_live import (
    MAX_RECENT_CHANNELS,
    LiveHubPage,
    get_global_famelack_search_index,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.qt_helpers import qapp as _shared_qapp

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _fmt_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")


class _Host:
    def __init__(self, out_dir: str = "") -> None:
        self.s = SimpleNamespace(proxy_for=lambda _name: "", out_dir=out_dir)

    def analyse_text(self, text: str) -> dict:
        return {"count": 0, "text": text}


class _SignalStub:
    def __init__(self) -> None:
        self._slots: list = []

    def connect(self, slot) -> None:
        self._slots.append(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class _MockLivePlayer(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.playback_generation_changed = _SignalStub()
        self.live_playback_started = _SignalStub()
        self.live_playback_failed = _SignalStub()
        self.live_media_info_changed = _SignalStub()
        self.fullscreen_toggled = _SignalStub()
        self.previous_channel_requested = _SignalStub()
        self.next_channel_requested = _SignalStub()
        self.channel_list_requested = _SignalStub()
        self.fullscreen_drawer_requested = _SignalStub()
        self.status_message = _SignalStub()
        self.live_line_selected = _SignalStub()
        self.played_titles: list[str] = []
        self.played_urls: list[str] = []
        self.playing = False
        self.generation = 0

    def set_live_mode(self, active: bool) -> None:
        self.live_mode = bool(active)

    def set_live_channel(self, title: str) -> None:
        self.live_title = title

    def set_live_lines(self, lines: list[tuple[str, str]], active_key: str = "") -> None:
        self.live_lines = list(lines)
        self.active_line_key = active_key

    def play_episode(self, item, route, episode, *, headers=None) -> bool:
        _ = (route, headers)
        self.played_titles.append(str(item.title))
        self.played_urls.append(str(episode.url))
        self.playing = True
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)
        return True

    def is_playing(self) -> bool:
        return bool(self.playing)

    def pause_if_playing(self) -> None:
        self.playing = False

    def stop_playback(self, *, keep_fullscreen: bool = False) -> None:
        _ = keep_fullscreen
        self.playing = False
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)

    def shutdown(self) -> None:
        self.stop_playback()


def _install_mock_player(page: LiveHubPage) -> _MockLivePlayer:
    player = _MockLivePlayer()
    page._player = player
    page.stage.addWidget(player)
    page._connect_player()
    return player


def _make_channel(
    key: str,
    *,
    name: str,
    country: str = "中国大陆",
    category: str = "新闻资讯",
    url: str = "",
    backup_urls: tuple[str, ...] = (),
) -> LiveChannel:
    ch = LiveChannel(
        key=key,
        name=name,
        provider="精选公开源",
        country=country,
        language="中文",
        category=category,
        url=url or f"https://93.184.216.34/{key}.m3u8",
        source_type="hls",
    )
    if backup_urls:
        object.__setattr__(ch, "backup_urls", tuple(backup_urls))
    return ch


# ---------------------------------------------------------------------------
# 1. Static AST Gate: Zero silent except Exception: pass, shiboken6 guards,
#    0 hardcoded hex, <=20-char tooltips, pure-native (0 WebEngine), 11 QTimers
# ---------------------------------------------------------------------------


def test_s12_static_zero_silent_excepts_shiboken_guards_zero_hex_and_pure_native() -> None:
    hex_pat = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
    webengine_pat = re.compile(r"QWebEngine|QtWebEngine|_ensure_browser|open_official")
    targets = (
        "cozone/gui/studio/page_live.py",
        "cozone/gui/studio/live_list_view.py",
    )
    for rel in targets:
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} must not contain UTF-8 BOM"
        assert b"\r\n" not in raw, f"{rel} must use pure LF line endings"
        src = raw.decode("utf-8")
        assert "shiboken6.isValid" in src, f"{rel} must use explicit shiboken6.isValid guards"
        assert not hex_pat.findall(src), f"{rel} contains hardcoded #hex colors: {hex_pat.findall(src)}"
        assert not webengine_pat.search(src), f"{rel} must preserve 100% pure-native playback (zero WebEngine)"

        tree = ast.parse(src)
        broad_handlers = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                tname = ast.unparse(node.type) if node.type is not None else "bare"
                if tname in {"bare", "Exception", "BaseException"}:
                    broad_handlers.append((node.lineno, tname))
        assert broad_handlers == [], f"{rel} still contains broad/silent except handlers: {broad_handlers}"

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                compact = re.sub(r"\s+", "", node.args[0].value)
                assert len(compact) <= 20, f"{rel}:{node.lineno} tooltip > 20 chars: {node.args[0].value!r}"

    # Preserve exact 11-QTimer hygiene contract in page_live.py
    page_tree = ast.parse((REPO_ROOT / "cozone/gui/studio/page_live.py").read_text(encoding="utf-8"))
    qtimer_ctors = [
        node.lineno
        for node in ast.walk(page_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "QTimer"
    ]
    assert len(qtimer_ctors) == 11, f"Expected 11 QTimer instantiations in page_live.py, got {len(qtimer_ctors)}"
    assert MAX_RECENT_CHANNELS == 12


# ---------------------------------------------------------------------------
# 2. Pre-Indexed Case-Folded + Acronym/Pinyin-Initial <16ms Search on 37,702 Channels
# ---------------------------------------------------------------------------


def test_s12_pinyin_and_acronym_initials_cover_simplified_traditional_and_latin() -> None:
    assert hanzi_pinyin_initial("北") == "b"
    assert hanzi_pinyin_initial("衛") == "w"
    assert hanzi_pinyin_initial("視") == "s"
    assert hanzi_pinyin_initial("聞") == "w"
    assert hanzi_pinyin_initial("翡") == "f"

    assert extract_search_initials("北京卫视") == ("bjws", "bjws")
    assert extract_search_initials("安徽卫视") == ("ahws", "ahws")
    assert extract_search_initials("翡翠台") == ("fct", "fct")
    assert extract_search_initials("CTITV News 中天新聞")[1] == "ztxw"
    assert extract_search_initials("BBC World News")[0] == "bwn"
    assert extract_search_initials("NHK World")[0] == "nw"
    assert extract_search_initials("ChannelNewsAsia")[0] == "cna"


def test_s12_37702_global_channel_search_under_16ms_and_accurate(qapp: QApplication, tmp_path: Path) -> None:
    all_37k = (
        get_famelack_channels("tv", "all")
        + get_famelack_channels("radio", "all")
        + get_famelack_channels("webcams", "all")
    )
    assert len(all_37k) == 37_702

    # 1) Standalone pre-indexed ChannelSearchIndex across all 37,702 channels (<16ms cold query)
    gidx = get_global_famelack_search_index()
    assert isinstance(gidx, ChannelSearchIndex)
    assert len(gidx) == 37_702

    cold_queries = {
        "cctv": lambda hits: any("CCTV" in c.name.upper() for c in hits),
        "bjws": lambda hits: any("北京卫视" in c.name for c in hits),
        "ahws": lambda hits: any("安徽卫视" in c.name for c in hits),
        "ztxw": lambda hits: any("中天" in c.name for c in hits),
        "cctv4": lambda hits: any("CCTV-4" in c.name.upper() for c in hits),
        "bbc": lambda hits: len(hits) >= 20,
        "nhk": lambda hits: len(hits) >= 1,
        "tokyo": lambda hits: len(hits) >= 5,
        "太空": lambda hits: len(hits) >= 10,
        "jazz": lambda hits: len(hits) >= 100,
        "news": lambda hits: len(hits) >= 500,
        "xyz_no_match_999": lambda hits: len(hits) == 0,
    }
    for query, check_fn in cold_queries.items():
        gidx._last_kw = ""  # force cold lookup without prefix cache
        t0 = time.perf_counter()
        matched = gidx.search(query)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 16.0, f"Index search for {query!r} took {elapsed_ms:.2f}ms (>=16ms)"
        assert check_fn(matched), f"Index search mismatch for {query!r}: count={len(matched)}"

    # 2) End-to-end LiveHubPage UI search_edit filtering across all 37,702 channels (<16ms per query)
    store = LiveHealthStore(tmp_path / "health-37k.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-37k.json")
    page.resize(1260, 830)
    page.show()
    try:
        page._catalog_mode = "tv"
        page.set_channels(all_37k)
        _flush(qapp)
        assert page.channel_list.count() == 37_702

        for query in ("cctv", "bjws", "ahws", "ztxw", "bbc", "tokyo", "太空", "jazz", "news", "xyz_no_match_999"):
            if page._search_index is not None:
                page._search_index._last_kw = ""
            t0 = time.perf_counter()
            page.search_edit.setText(query)
            page._apply_filters()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 16.0, f"LiveHubPage UI filter for {query!r} took {elapsed_ms:.2f}ms (>=16ms)"
            if query == "xyz_no_match_999":
                assert page.channel_list.count() == 0
            else:
                assert page.channel_list.count() >= 1

        # Verify pinyin query actually surfaced 北京卫视 in the visible model
        page.search_edit.setText("bjws")
        page._apply_filters()
        names = [page._visible_channels[i].name for i in range(page.channel_list.count())]
        assert any("北京卫视" in n for n in names), f"Expected 北京卫视 for 'bjws', got {names}"
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 3. Star-Favorite Pinning & Compact "最近常看" (<=12) Quick-Access Strip + Atomic Persistence
# ---------------------------------------------------------------------------


def test_s12_favorite_pinning_and_recent_12_quick_access_strip_atomic_persistence(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    health_fp = tmp_path / "health-s12.json"
    prefs_fp = tmp_path / "prefs-s12.json"
    store = LiveHealthStore(health_fp)

    channels = tuple(
        _make_channel(f"ch-{i:02d}", name=f"频道 {i:02d}", country="中国大陆" if i % 2 == 0 else "日本")
        for i in range(1, 16)
    )
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=prefs_fp)
    page.resize(1260, 830)
    page.show()
    player = _install_mock_player(page)
    try:
        page.set_channels(channels)
        _flush(qapp)

        # Recent strip hidden when 0 recently watched channels
        assert page.recent_strip_wrap.isVisible() is False
        assert page.recent_strip_channel_keys() == ()
        assert page.favorite_filter_pill.isVisible() is True
        assert page.favorite_filter_pill.text() == "收藏置顶"

        # Star-favorite pinning at top of list immediately floats starred channel to row 0
        assert page.channel_list.item(0).data(Qt.UserRole) == "ch-01"
        page._toggle_row_favorite(channels[9])  # ch-10
        _flush(qapp)
        assert page.is_favorite_channel("ch-10") is True
        assert page.pinned_favorite_keys() == ("ch-10",)
        assert page.channel_list.item(0).data(Qt.UserRole) == "ch-10"
        row0 = page.channel_list.channel_model.row_at(0)
        assert row0 is not None and row0.is_favorite is True

        # Favorite quick-filter pill toggles pinned-only view and syncs with availability_combo
        page.favorite_filter_pill.setChecked(True)
        _flush(qapp)
        assert page.availability_combo.currentData() == "favorite"
        assert page.channel_list.count() == 1
        assert page.channel_list.item(0).data(Qt.UserRole) == "ch-10"
        page.favorite_filter_pill.setChecked(False)
        _flush(qapp)
        assert page.availability_combo.currentData() == "all"
        assert page.channel_list.count() == 15

        # Play 15 distinct channels -> MRU capped at 12 (ch-15 down to ch-04)
        for ch in channels:
            page.play_channel(ch)
        _flush(qapp)

        expected_12 = tuple(f"ch-{i:02d}" for i in range(15, 3, -1))
        assert len(page.recent_channel_ids()) == 12
        assert page.recent_channel_ids() == expected_12
        assert page.recent_strip_wrap.isVisible() is True
        assert page.recent_strip_channel_keys() == expected_12
        assert len(page._recent_strip_buttons) == 12

        # Starred channel chip displays star marker
        ch10_btn = next(b for b in page._recent_strip_buttons if b.property("recentChannelKey") == "ch-10")
        assert ch10_btn.text().startswith("★ ")

        # Atomic persistence: disk JSON contains both recent_channel_ids (<=12) & recent_channels, 0 .tmp files
        assert list(tmp_path.glob("*.tmp")) == []
        disk_prefs = load_live_prefs(prefs_fp)
        assert disk_prefs["recent_channel_ids"] == list(expected_12)
        assert len(disk_prefs["recent_channels"]) == 12
        before_prefs_raw = prefs_fp.read_text(encoding="utf-8")

        # Simulated os.replace failure preserves previous valid prefs file with 0 .tmp leaks
        monkeypatch.setattr(live_health.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
        assert save_live_prefs({"recent_channel_ids": ["corrupt"]}, prefs_fp) is False
        assert prefs_fp.read_text(encoding="utf-8") == before_prefs_raw
        assert list(tmp_path.glob("*.tmp")) == []
    finally:
        page.shutdown()
        page.close()

    # Cold restart: new LiveHubPage hydrates both pinned favorites AND 12-item recent strip
    store2 = LiveHealthStore(health_fp)
    page2 = LiveHubPage(_Host(), health_store=store2, auto_probe=False, prefs_path=prefs_fp)
    page2.resize(1260, 830)
    page2.show()
    player2 = _install_mock_player(page2)
    try:
        _flush(qapp)
        assert page2.pinned_favorite_keys() == ("ch-10",)
        assert page2.recent_channel_ids() == expected_12
        assert page2.recent_strip_wrap.isVisible() is True
        assert page2.recent_strip_channel_keys() == expected_12

        # Clicking a recent chip plays directly from persisted snapshot even before loading a catalog
        target_btn = next(b for b in page2._recent_strip_buttons if b.property("recentChannelKey") == "ch-10")
        target_btn.click()
        _flush(qapp)
        assert player2.played_titles[-1] == "频道 10"
        assert page2.recent_channel_ids()[0] == "ch-10"
    finally:
        page2.shutdown()
        page2.close()


# ---------------------------------------------------------------------------
# 4. Zero Scroll-Jump During Health Refresh & Mid-List Star Toggle
# ---------------------------------------------------------------------------


def test_s12_zero_scroll_jump_during_health_refresh_and_mid_list_star(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-scroll.json")
    channels = tuple(_make_channel(f"sc-{i:03d}", name=f"测试频道 {i:03d}") for i in range(120))
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-scroll.json")
    page.resize(1260, 830)
    page.show()
    try:
        page.set_channels(channels)
        _flush(qapp)

        vbar = page.channel_list.verticalScrollBar()
        target_px = min(vbar.maximum(), 1800)
        vbar.setValue(target_px)
        _flush(qapp)

        def _top_key() -> str:
            idx = page.channel_list.indexAt(QPoint(4, 4))
            return page.channel_list.channel_model.key_at(idx.row()) if idx.isValid() else ""

        anchor_key = _top_key()
        assert anchor_key and anchor_key != "sc-000"

        now = time.time()
        for round_i in range(4):
            ch = channels[10 + round_i]
            with page._probe_pending_lock:
                page._probe_pending.append(
                    LiveProbeResult(
                        key=ch.key,
                        status=LiveHealthStatus.VERIFIED,
                        checked_at=now + round_i,
                        latency_ms=65 + round_i * 20,
                        resolution="1920x1080",
                    )
                )
            page._flush_probe_results()
            page._flush_epg_refresh()
            _flush(qapp)
            assert vbar.value() == target_px, f"Scroll jumped on probe round {round_i}: {vbar.value()} != {target_px}"
            assert _top_key() == anchor_key

        # Mid-list star toggle preserves scroll position & anchor row
        page._toggle_row_favorite(channels[60])
        _flush(qapp)
        assert store.is_favorite(channels[60].key) is True
        assert vbar.value() == target_px
        assert _top_key() == anchor_key
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 5. Dual-Theme WCAG >= 4.5:1 Contrast + 150%/200% DPI Zero-Clipping + 1260x830 Grab
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", ("obsidian", "alabaster"))
def test_s12_dual_theme_wcag_contrast_and_150_200_dpi_zero_clipping(
    qapp: QApplication, tmp_path: Path, theme_name: str
) -> None:
    orig_theme = studio_theme.name
    orig_font = QFont(qapp.font())
    orig_qss = qapp.styleSheet()

    now = time.time()
    epg_svc = LiveEpgService(cache_path=tmp_path / f"epg-{theme_name}.json", logo_dir=tmp_path / f"logos-{theme_name}")
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="cctv1"><display-name>CCTV-1 综合</display-name></channel>'
        '<channel id="nhk"><display-name>NHK World</display-name></channel>'
        f'<programme start="{_fmt_utc(now - 900)}" stop="{_fmt_utc(now + 900)}" channel="cctv1">'
        "<title>晚间新闻联播</title></programme>"
        f'<programme start="{_fmt_utc(now + 900)}" stop="{_fmt_utc(now + 2700)}" channel="cctv1">'
        "<title>焦点访谈</title></programme>"
        f'<programme start="{_fmt_utc(now - 600)}" stop="{_fmt_utc(now + 1200)}" channel="nhk">'
        "<title>NHK Newsline</title></programme>"
        "</tv>"
    ).encode("utf-8")
    epg_svc.ingest_xmltv_bytes(xml_bytes, feed_key="s12", now_ts=now)

    store = LiveHealthStore(tmp_path / f"health-{theme_name}.json")
    channels = (
        _make_channel(
            "cctv1",
            name="CCTV-1 综合",
            country="中国大陆",
            category="综合频道",
            backup_urls=("https://93.184.216.34/cctv1-b2.m3u8", "https://93.184.216.34/cctv1-b3.m3u8"),
        ),
        _make_channel("nhk", name="NHK World", country="日本", category="新闻资讯"),
        _make_channel("tvbs", name="TVBS 新闻台", country="台湾", category="新闻资讯"),
        _make_channel("bbc", name="BBC News", country="英国", category="新闻资讯"),
        _make_channel("bjws", name="北京卫视", country="中国大陆", category="综合频道"),
        _make_channel("ahws", name="安徽卫视", country="中国大陆", category="综合频道"),
    )
    store.record_probe("cctv1", status=LiveHealthStatus.VERIFIED, latency_ms=58, resolution="3840x2160", codec="h265", bitrate=12_400_000, tested_at=now)
    store.record_probe("nhk", status=LiveHealthStatus.VERIFIED, latency_ms=132, resolution="1920x1080", codec="h264", bitrate=5_200_000, tested_at=now)
    store.record_probe("tvbs", status=LiveHealthStatus.REACHABLE, latency_ms=460, resolution="1920x1080", tested_at=now)
    store.toggle_favorite("cctv1")
    store.toggle_favorite("nhk")

    page = None
    try:
        studio_theme.apply(theme_name, app=qapp)
        _flush(qapp)

        # Verify WCAG >= 4.5:1 on delegate palette including new pinned star badge
        delegate = LiveChannelDelegate()
        pal = delegate.resolved_palette()
        assert contrast_ratio(pal["badge_fav_fg"], pal["badge_fav_bg"]) >= 4.5
        for bg_key in ("row_bg", "hover_bg", "selected_bg", "active_bg"):
            assert contrast_ratio(pal["title_fg"], pal[bg_key]) >= 4.5
            assert contrast_ratio(pal["epg_fg"], pal[bg_key]) >= 4.5
            assert contrast_ratio(pal["epg_progress_fill"], pal[bg_key]) >= 4.5

        page = LiveHubPage(
            _Host(),
            health_store=store,
            epg_service=epg_svc,
            auto_probe=False,
            prefs_path=tmp_path / f"prefs-{theme_name}.json",
        )
        page.resize(1260, 830)
        page.show()
        page.set_channels(channels, "已加载 6 个精选频道")
        for ch in reversed(channels):
            page._record_recent_channel(ch)
        page._focused_channel = channels[0]
        page._update_stage_panel()
        _flush(qapp, ticks=5)

        # Verify 1260x830 offscreen render produces non-blank multi-color PNG
        shot_path = tmp_path / f"C12_live_{theme_name}_1260x830.png"
        pix = page.grab()
        img = pix.toImage()
        assert img.width() == 1260 and img.height() == 830
        sampled = {
            img.pixelColor(x, y).name()
            for x in range(20, img.width(), 50)
            for y in range(20, img.height(), 50)
        }
        assert len(sampled) >= 8, f"{theme_name} render appears uniform/blank"
        assert pix.save(str(shot_path), "PNG") and shot_path.stat().st_size > 10_000

        # Audit 150% and 200% DPI for ZERO text clipping across all visible controls
        for scale in (1.5, 2.0):
            studio_theme.apply(theme_name, app=qapp)
            qss_scaled = re.sub(
                r"font-size:\s*([0-9.]+)pt",
                lambda m: f"font-size: {float(m.group(1)) * scale:.1f}pt",
                qapp.styleSheet(),
            )
            qapp.setStyleSheet(qss_scaled)
            f_scaled = QFont(qapp.font())
            f_scaled.setPointSizeF(round(9.5 * scale, 2))
            qapp.setFont(f_scaled)
            page.setFont(f_scaled)
            page._refresh_theme_icons()
            page.channel_list.setFont(f_scaled)
            page.channel_list.apply_theme()
            page.resize(1260, 830)
            _flush(qapp, ticks=5)

            clips: list[str] = []
            for cls in (QLabel, QPushButton, QCheckBox):
                for w in page.findChildren(cls):
                    if not w.isVisible():
                        continue
                    txt = w.text().strip()
                    if not txt:
                        continue
                    fm = QFontMetrics(w.font())
                    th = fm.height()
                    tw = fm.horizontalAdvance(txt)
                    sh = w.sizeHint()
                    is_wrap = bool(getattr(w, "wordWrap", lambda: False)())
                    h_clip = w.height() < th or (isinstance(w, QPushButton) and w.height() < sh.height() - 1)
                    w_clip = (not is_wrap) and (
                        w.width() < tw or (isinstance(w, QPushButton) and w.width() < sh.width() - 2)
                    )
                    if h_clip or w_clip:
                        clips.append(
                            f"{cls.__name__}({txt!r}): {w.width()}x{w.height()} < hint {sh.width()}x{sh.height()} / text {tw}x{th}"
                        )
            assert clips == [], f"{theme_name} {int(scale * 100)}% DPI clipping: {clips}"
    finally:
        if page is not None:
            page.shutdown()
            page.close()
        qapp.setFont(orig_font)
        qapp.setStyleSheet(orig_qss)
        studio_theme.apply(orig_theme, app=qapp)
        epg_svc.shutdown()
