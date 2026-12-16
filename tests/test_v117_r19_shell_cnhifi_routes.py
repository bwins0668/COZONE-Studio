"""v1.1.7 R19 regression tests: Shell CNHiFi multi-mirror routing & MiniPill/ResumeChip error/standby sync."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import settings as S
from cozone.core.global_resume_hub import GlobalResumeHub, ResumeEntry
from cozone.gui.studio import (
    accounts_overlay,
    page_control_center,
    page_live,
    window as studio_win_mod,
)
from cozone.gui.studio.mini_pill import MiniFloatingPill
from cozone.gui.studio.omnibar import OmniBar, is_cnhifi_url, is_music_url
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.widgets_palette import looks_like_url_or_share
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
from tests.test_v091_copy_guard import brand_violations, hype_violations, tooltip_violations

qt_helpers.silence_message_boxes(page_control_center, accounts_overlay, studio_win_mod)

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_MODEL_BRAND_RE = re.compile(r"HD\s*490|490\s*PRO|TA-?22|xDuoo", re.IGNORECASE)

_OFFICIAL_CNHIFI_URLS: tuple[str, ...] = (
    "https://www.cnhifi.com/show/?id=1001",
    "https://cnhifi.com/show/?id=1002",
    "https://hr.cnhifi.net/show/?id=2048",
    "https://hires.cnhifi.net/show/?id=1001",
    "https://cnhifi.net/show/?id=3005",
    "https://www.cnhifi.net/show/?id=3006",
    "https://cnhires.com/album/10001.html",
    "https://www.cnhires.com/album/10002.html",
    "www.cnhifi.com/show/?id=1009",
    "hr.cnhifi.net/show/?id=2099",
    "cnhifi.com/show/?id=1010",
    "cnhifi.net/show/?id=3010",
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    studio_theme.bootstrap(app, "obsidian")
    return app


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _make_studio_window(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> StudioWindow:
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(page_live.LiveHubPage, "load_source", lambda *_a, **_k: None)
    monkeypatch.setattr(page_live.LiveHubPage, "_start_source_load", lambda *_a, **_k: None)
    monkeypatch.setattr(page_live.LiveHubPage, "_start_probe", lambda *_a, **_k: None)

    out = tmp_path / "dl"
    out.mkdir(parents=True, exist_ok=True)
    tf = S.tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = S.Settings(out_dir=str(out))
    s.theme = "obsidian"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    win = StudioWindow(s)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)
    win.resize(1260, 820)
    win.show()
    _flush(app)
    return win


def _close_win(win: StudioWindow, app: QApplication) -> None:
    win.shutdown()
    win.close()
    win.deleteLater()
    _flush(app, 6)
    qt_helpers.flush_deferred_deletes()


# ---------------------------------------------------------------------------
# 1. Multi-Mirror CNHiFi URL Recognition Unit Contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", _OFFICIAL_CNHIFI_URLS)
def test_cnhifi_multi_mirror_url_detectors(url: str) -> None:
    assert is_cnhifi_url(url) is True, f"is_cnhifi_url failed for {url!r}"
    assert is_music_url(url) is True, f"is_music_url failed for {url!r}"
    assert looks_like_url_or_share(url) is True, f"looks_like_url_or_share failed for {url!r}"


@pytest.mark.parametrize(
    "non_cnhifi",
    (
        "",
        "cnhifi",
        "渡口 蔡琴",
        "https://evil-cnhifi.com/show/?id=1001",
        "https://spoof.cnhifi.com/show/?id=1001",
        "https://example.org/?ref=www.cnhifi.com",
        "https://pan.baidu.com/s/1demo123 提取码: abcd",
    ),
)
def test_cnhifi_url_detector_rejects_spoof_and_non_cnhifi(non_cnhifi: str) -> None:
    assert is_cnhifi_url(non_cnhifi) is False, f"Unexpected CNHiFi match for {non_cnhifi!r}"


# ---------------------------------------------------------------------------
# 2. OmniBar, CommandPalette & StudioWindow Multi-Mirror CNHiFi Routing
# ---------------------------------------------------------------------------


def test_omnibar_and_studio_window_route_all_cnhifi_mirrors_to_cnhifi_workspace(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        music_pg = win._ensure_music_page()
        cnhifi_calls: list[str] = []
        discover_calls: list[str] = []
        monkeypatch.setattr(music_pg.cnhifi_page, "search_keyword", cnhifi_calls.append)
        monkeypatch.setattr(music_pg, "_run_discover_search", discover_calls.append)
        admitted_calls: list[str] = []
        monkeypatch.setattr(
            win.host,
            "admit_text",
            lambda text, **kw: (admitted_calls.append(text), (0, 0, []))[1],
        )

        test_urls = (
            "https://www.cnhifi.com/show/?id=1001",
            "https://cnhifi.com/show/?id=1002",
            "https://hr.cnhifi.net/show/?id=2048",
            "https://hires.cnhifi.net/show/?id=1001",
            "https://cnhifi.net/show/?id=3005",
            "https://cnhires.com/album/10001.html",
            "www.cnhifi.com/show/?id=4001",
            "hr.cnhifi.net/show/?id=4002",
        )

        for url in test_urls:
            win.switch_workspace("grab", target_page="capture")
            _flush(qapp)

            win.omnibar.input.setText(url)
            win.omnibar._emit_analyse()
            _flush(qapp)

            assert win.popover.isVisible(), f"IntentPopover should show for {url}"
            assert not win.popover.open_music_btn.isHidden(), f"open_music_btn hidden for {url}"
            assert "CNHiFi" in win.popover.title_lbl.text()
            assert "unknown" not in win.popover.title_lbl.text().lower()

            win.omnibar._on_return()
            _flush(qapp)

            assert win._current_workspace == "music", f"Expected music workspace for {url}"
            assert win._current_page == "music_cnhifi", f"Expected music_cnhifi page for {url}"
            assert music_pg._current_section == "music_cnhifi"
            assert cnhifi_calls[-1] == url

        # Clicking the explicit open_music_btn in IntentPopover also routes into CNHiFi workspace
        win.switch_workspace("grab", target_page="capture")
        _flush(qapp)
        btn_url = "https://www.cnhifi.com/show/?id=5555"
        win.omnibar.input.setText(btn_url)
        win.omnibar._emit_analyse()
        _flush(qapp)
        win.popover.open_music_btn.click()
        _flush(qapp)
        assert win._current_workspace == "music"
        assert win._current_page == "music_cnhifi"
        assert cnhifi_calls[-1] == btn_url

        assert discover_calls == []
        assert admitted_calls == []

        # Netdisk share mentioning cnhifi must NOT be hijacked into CNHiFi routing
        before_cnt = len(cnhifi_calls)
        win.switch_workspace("grab", target_page="capture")
        _flush(qapp)
        win.omnibar.input.setText("https://pan.baidu.com/s/1demo999 cnhifi.flac 提取码: abcd")
        win.omnibar._emit_analyse()
        _flush(qapp)
        assert win.popover.open_music_btn.isHidden()
        assert len(cnhifi_calls) == before_cnt
    finally:
        _close_win(win, qapp)


def test_command_palette_routes_www_cnhifi_com_and_hr_cnhifi_net_to_cnhifi_workspace(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        music_pg = win._ensure_music_page()
        cnhifi_calls: list[str] = []
        discover_calls: list[str] = []
        monkeypatch.setattr(music_pg.cnhifi_page, "search_keyword", cnhifi_calls.append)
        monkeypatch.setattr(music_pg, "_run_discover_search", discover_calls.append)

        pal = win.cmd_palette
        for url in (
            "https://www.cnhifi.com/show/?id=8001",
            "https://hr.cnhifi.net/show/?id=8002",
            "https://cnhifi.com/show/?id=8003",
            "https://hires.cnhifi.net/show/?id=8004",
            "https://cnhifi.net/show/?id=8005",
            "https://cnhires.com/album/8006.html",
            "www.cnhifi.com/show/?id=8007",
            "hr.cnhifi.net/show/?id=8008",
        ):
            win.switch_workspace("grab", target_page="capture")
            _flush(qapp)

            pal._rebuild(url)
            assert pal._entries, f"Expected CommandPalette entries for {url}"
            assert pal._entries[0][0] == "在 CNHiFi 母带专区打开专辑", (
                f"Expected CNHiFi top entry for {url}, got {pal._entries[0][0]!r}"
            )

            assert pal.activate_selected() is True
            _flush(qapp)
            assert win._current_workspace == "music"
            assert win._current_page == "music_cnhifi"
            assert cnhifi_calls[-1] == url

        assert discover_calls == []
    finally:
        _close_win(win, qapp)


# ---------------------------------------------------------------------------
# 3. MiniPill & Top Resume Chip Playback Failure / Standby Sync
# ---------------------------------------------------------------------------


def test_minipill_playback_error_and_standby_sync_never_show_stale_or_raw_errors(
    qapp: QApplication,
) -> None:
    pill = MiniFloatingPill(None)
    try:
        pill.show()
        _flush(qapp)

        # 1) Active playback with Bit-Perfect badge
        pill.set_now_playing_hint("渡口 - 蔡琴", playing=True)
        pill.set_hifi_badge("Bit-Perfect 24bit/96k", bit_perfect=True)
        _flush(qapp)
        assert "♪" in pill.speed_lbl.text()
        assert pill.state_badge.text() == "播放中"
        assert pill.hifi_badge.isVisible()

        # 2) Raw PlaybackError passed as title immediately clears active playing & HiFi badge
        pill.set_now_playing_hint("PlaybackError: 所有免费线路均未能解析出可播放音频直链", playing=True)
        _flush(qapp)
        for text in (
            pill.speed_lbl.text(),
            pill.sub_lbl.text(),
            pill.state_badge.text(),
            pill.hifi_badge.text(),
        ):
            assert "PlaybackError" not in text
            assert "♪" not in text
            assert "播放中" not in text
        assert pill.speed_lbl.text() == "空闲"
        assert pill.state_badge.text() == "待命"
        assert pill.hifi_badge.isHidden()
        assert pill.hifi_badge_text == ""
        assert pill.hifi_bit_perfect is False

        # 3) Stale HiFi badge set while not playing is still cleared by stop / standby
        pill.set_hifi_badge("Bit-Perfect 24bit/192k", bit_perfect=True)
        _flush(qapp)
        assert pill.hifi_badge.isVisible()
        pill.set_now_playing_hint("", playing=False)
        _flush(qapp)
        assert pill.hifi_badge.isHidden()
        assert pill.hifi_badge_text == ""

        # 4) Raw PlaybackError in set_hifi_badge or set_resume_hint is rejected cleanly
        pill.set_hifi_badge("PlaybackError: decode failed", bit_perfect=True)
        _flush(qapp)
        assert pill.hifi_badge.isHidden()
        assert pill.hifi_badge_text == ""

        bad_entry = ResumeEntry(
            workspace="music",
            item_id="bad:1",
            title="PlaybackError: 暂无可用音源",
            subtitle="歌手",
            progress_label="队列 1/1",
            position_value=0.0,
            updated_at=200.0,
            payload={"playback_invalid": True},
        )
        assert pill.set_resume_hint(bad_entry) is False
        assert "PlaybackError" not in pill.sub_lbl.text()
        assert pill.speed_lbl.text() == "空闲"
        assert pill.state_badge.text() == "待命"

        # 5) set_music_standby(clear_music_resume=True) clears music resume hint but preserves non-music hint
        music_entry = ResumeEntry(
            workspace="music",
            item_id="song:1",
            title="大鱼",
            subtitle="周深",
            progress_label="队列 1/5",
            position_value=12.0,
            updated_at=300.0,
        )
        assert pill.set_resume_hint(music_entry) is True
        pill.set_now_playing_hint("大鱼", playing=True)
        pill.set_hifi_badge("FLAC 16bit/44.1k", bit_perfect=False)
        _flush(qapp)
        pill.set_music_standby(clear_music_resume=True)
        _flush(qapp)
        assert pill.speed_lbl.text() == "空闲"
        assert pill.state_badge.text() == "待命"
        assert "大鱼" not in pill.sub_lbl.text()
        assert pill.hifi_badge.isHidden()
    finally:
        pill.close()
        pill.deleteLater()
        _flush(qapp)


class _FakeMusicPage(QObject):
    music_state_changed = Signal()
    hifi_telemetry_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._playing = False
        self._summary: object = ("", "")
        self._queue: list[object] = []
        self._queue_index = -1
        self._hifi_telemetry: dict[str, object] = {}
        self.hifi_pill = SimpleNamespace(_signal_state={})

    def is_playing(self) -> bool:
        return bool(self._playing)

    def current_track_summary(self) -> object:
        return self._summary

    def _active_track(self) -> object | None:
        if 0 <= self._queue_index < len(self._queue):
            return self._queue[self._queue_index]
        return None


def test_studio_window_music_failure_and_stop_sync_minipill_and_top_resume_chip(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)
        win.omnibar.set_resume_hub(hub)
        cinema_entry = ResumeEntry(
            workspace="cinema",
            item_id="vod:interstellar",
            title="星际穿越",
            subtitle="科幻",
            progress_label="第1集 · 12:30",
            position_value=750.0,
            updated_at=100.0,
        )
        music_entry = ResumeEntry(
            workspace="music",
            item_id="wy:failed_1",
            title="渡口",
            subtitle="蔡琴",
            progress_label="播放中 · 队列 1/3",
            position_value=18.0,
            updated_at=200.0,
        )
        poison_music_entry = ResumeEntry(
            workspace="music",
            item_id="wy:err_raw",
            title="PlaybackError: 所有免费线路均未能解析出可播放音频直链",
            subtitle="失败曲目",
            progress_label="PlaybackError: timeout",
            position_value=0.0,
            updated_at=300.0,
        )
        hub.record(cinema_entry)
        hub.record(music_entry)
        hub.record(poison_music_entry)

        # Refresh filters out poison PlaybackError entry & strips stale "播放中" label from resume chips
        loaded = win.omnibar.refresh_resume_suggestions(limit=3, popup=False)
        assert [e.item_id for e in loaded] == ["wy:failed_1", "vod:interstellar"]
        assert "PlaybackError" not in win.omnibar.resume_btn.text()
        for chip in win.omnibar.resume_chip_buttons():
            assert "PlaybackError" not in chip.text()
            assert "播放中" not in chip.text()

        # Attach fake MusicPage + activate MiniPill outside music workspace
        fake_music = _FakeMusicPage()
        fake_music.music_state_changed.connect(win._refresh_mini_player)
        fake_music.hifi_telemetry_changed.connect(lambda *_a: win._refresh_mini_player())
        win.page_music = fake_music  # type: ignore[assignment]
        win.switch_workspace("grab", target_page="capture")
        pill = win.mini_pill
        pill.show()

        # 1) Playing state populates mini_player + MiniPill + Bit-Perfect HiFi badge
        tr = SimpleNamespace(track_id="wy:failed_1", playback_invalid=False, invalid_reason="")
        fake_music._queue = [tr]
        fake_music._queue_index = 0
        fake_music._playing = True
        fake_music._summary = ("渡口", "蔡琴")
        fake_music._hifi_telemetry = {"sample_rate": 96000, "bit_depth": 24, "bit_perfect": True}
        fake_music.hifi_pill._signal_state = {"sample_rate": 96000, "bit_depth": 24, "bit_perfect": True, "active": True}
        fake_music.music_state_changed.emit()
        _flush(qapp)

        assert win.mini_player._playing is True
        assert not win.mini_player.isHidden()
        assert "♪" in pill.speed_lbl.text()
        assert pill.state_badge.text() == "播放中"
        assert pill.hifi_badge.isVisible()
        assert "Bit-Perfect" in pill.hifi_badge.text()

        # 2) Stop playback -> MiniPill returns to calm standby & clears Bit-Perfect badge
        fake_music._playing = False
        fake_music.music_state_changed.emit()
        _flush(qapp)

        assert win.mini_player._playing is False
        assert pill.speed_lbl.text() == "空闲"
        assert pill.state_badge.text() == "待命"
        assert "♪" not in pill.speed_lbl.text()
        assert pill.hifi_badge.isHidden()
        assert pill.hifi_badge_text == ""
        assert bool(win.omnibar.resume_btn.property("playing")) is False

        # 3) Invalid / failed track with raw PlaybackError string -> clears mini_player, MiniPill & drops failed track from top resume chip
        tr.playback_invalid = True
        tr.invalid_reason = "播放解析失败：PlaybackError: 所有免费线路均未能解析出可播放音频直链"
        fake_music._playing = True  # Even if a stale playing flag lingered before stop settled!
        fake_music._summary = ("渡口", "PlaybackError: 所有免费线路均未能解析出可播放音频直链")
        fake_music.music_state_changed.emit()
        _flush(qapp)

        assert win.mini_player.isHidden()
        assert win.mini_player._playing is False
        assert win.mini_player._track_pct == 0.0
        assert pill.speed_lbl.text() == "空闲"
        assert pill.state_badge.text() == "待命"
        assert pill.hifi_badge.isHidden()
        assert "PlaybackError" not in pill.speed_lbl.text()
        assert "PlaybackError" not in pill.sub_lbl.text()
        assert "PlaybackError" not in win.omnibar.resume_btn.text()
        assert "渡口" not in win.omnibar.resume_btn.text()
        assert "星际穿越" in win.omnibar.resume_btn.text()

        # Subsequent refresh_resume_suggestions also stays clean (failed track suppressed in-memory)
        reloaded = win.omnibar.refresh_resume_suggestions(limit=3, popup=False)
        assert [e.item_id for e in reloaded] == ["vod:interstellar"]
    finally:
        _close_win(win, qapp)


# ---------------------------------------------------------------------------
# 4. Repo Guards (Zero #hex QSS, Tooltip <= 20, Zero Model Strings, Zero Disclosure)
# ---------------------------------------------------------------------------


def test_r19_static_repo_guards() -> None:
    writable_rel = (
        "studio/omnibar.py",
        "studio/widgets_palette.py",
        "studio/mini_pill.py",
        "studio/window.py",
    )
    for rel in writable_rel:
        path = REPO_ROOT / "cozone" / "gui" / rel
        src = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(src)

        assert _MODEL_BRAND_RE.findall(src) == [], f"Hardware model string found in {rel}"
        assert tooltip_violations(rel, tree) == [], f"Tooltip > 20 chars in {rel}"
        assert hype_violations(rel, tree) == [], f"Hype copy violation in {rel}"
        assert brand_violations(rel, tree) == [], f"Brand copy violation in {rel}"

        if rel != "studio/window.py":
            assert FORBIDDEN_DISCLOSURE_RE.findall(src) == [], f"Forbidden disclosure word in {rel}"

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr != "setStyleSheet":
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    hit = _HEX_COLOR_RE.search(sub.value)
                    assert hit is None, f"Hardcoded hex {hit.group(0)!r} in setStyleSheet at {rel}:{sub.lineno}"

    self_src = Path(__file__).read_text(encoding="utf-8")
    assert FORBIDDEN_DISCLOSURE_RE.findall(self_src) == []
