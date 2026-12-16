"""COZONE v1.1.7 R17: MusicHubPage Playback State Machine, Zero 1:19/0:18 Leaks, Auto-Failover,
Live HD Cover Hydration, 24-Genre Playlists, CNHiFi Fallback & Clean UI Reliability Suite.

All tests run strictly offline under isolated temporary directories and Qt offscreen mode.
HEARING SAFETY: Never emits audible audio to real hardware devices.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QBuffer, QIODevice, QUrl
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import QApplication

from cozone.core import music_artwork as MA
from cozone.core import music_lossless_router as MLR
from cozone.core import music_playlists as MP
from cozone.core import settings as S
from cozone.core.free_music_hub import FreeMusicTrack, FreePlaylistCard, ResolvedStream
from cozone.core.hifi_audio_pipeline import HiFiPlaybackController
from cozone.core.music_genre_taxonomy import GENRE_BY_ID
from cozone.core.music_playback import PlaybackError
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _pump_until(app: QApplication, pred, *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return
        time.sleep(0.01)
    app.processEvents()
    if not pred():
        raise TimeoutError("Timed out waiting for Qt async condition")


def _make_png_bytes(w: int = 80, h: int = 80, color: str = "#336699") -> bytes:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


def _make_pixmap(w: int = 80, h: int = 80, color: str = "#336699") -> QPixmap:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    return QPixmap.fromImage(img)


class _FakeMediaPlayer:
    def __init__(self, *, stale_pos_ms: int = 79_000, stale_dur_ms: int = 18_000) -> None:
        self._pos = stale_pos_ms
        self._dur = stale_dur_ms
        self.stop_calls = 0
        self.pause_calls = 0
        self.play_calls = 0
        self.sources: list[str] = []

    def position(self) -> int:
        return self._pos

    def duration(self) -> int:
        return self._dur

    def setSource(self, url: QUrl) -> None:
        self.sources.append(url.toString())

    def setPosition(self, pos_ms: int) -> None:
        self._pos = int(pos_ms)

    def play(self) -> None:
        self.play_calls += 1

    def pause(self) -> None:
        self.pause_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1


class _FakeHiFiController:
    def __init__(self) -> None:
        self.stop_calls = 0
        self.is_playing = True
        self.played_sources: list[Any] = []

    def configure(self, _cfg: Any) -> None:
        pass

    def play_source(self, src: Any) -> bool:
        self.played_sources.append(src)
        self.is_playing = True
        return True

    def pause(self) -> None:
        self.is_playing = False

    def resume(self) -> None:
        self.is_playing = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.is_playing = False

    def shutdown(self) -> None:
        self.is_playing = False


def _make_page(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    intercept_playback: bool = True,
):
    studio_theme.apply("obsidian", app=app)
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    toasts: list[str] = []
    started_urls: list[str] = []

    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda *_a: ""),
        admit_text=lambda text, **_kw: (len([ln for ln in str(text or "").splitlines() if ln.strip()]), 0, []),
        toast_requested=SimpleNamespace(emit=lambda msg: toasts.append(str(msg))),
        open_accounts=lambda *_a, **_kw: None,
    )
    page = PM.MusicHubPage(host)
    page._prefetch_track_covers = lambda *_a, **_kw: None
    page._prefetch_covers = lambda *_a, **_kw: None
    page._fetch_online_lyrics_if_needed = lambda *_a, **_kw: None

    if intercept_playback:
        orig_start = page._start_media_source

        def _silent_start(qurl, *, resume_ms: int = 0, autoplay: bool = True, source_key: str = "", force_hifi: bool = False):
            url_s = qurl.toString() if hasattr(qurl, "toString") else str(qurl)
            started_urls.append(url_s)
            page._awaiting_media_load = False
            page._active_media_source_key = source_key or url_s
            page._user_paused_or_stopped = not bool(autoplay)
            page._stopped_naturally = False
            page._set_playing_ui(bool(autoplay))
            page._sync_hifi_pill_from_state()

        page._orig_start_media_source = orig_start
        page._start_media_source = _silent_start

    page.resize(1260, 830)
    page.show()
    app.processEvents()
    return page, toasts, started_urls


def _cleanup_page(page: PM.MusicHubPage) -> None:
    if not getattr(page, "_shut", False):
        page.shutdown()
    page.close()
    page.deleteLater()
    qt_helpers.flush_deferred_deletes()


# ============================================================================
# 1. Zero 1:19 / 0:18 Stale Progress / Duration / Bit-Perfect Pill Leak
# ============================================================================


def test_r17_01_track_switch_resets_stale_1_19_0_18_progress_duration_and_hifi_pill(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    gate = threading.Event()
    try:
        fake_player = _FakeMediaPlayer(stale_pos_ms=79_000, stale_dur_ms=18_000)
        fake_hifi = _FakeHiFiController()
        page._player = fake_player
        page._hifi_controller = fake_hifi
        page._hifi_active = True
        page._playing_flag = True

        # Simulate stale 1:19 / 0:18 + active Bit-Perfect badge from prior track
        page.pos_lbl.setText("1:19")
        page.pos_slider.setValue(820)
        page.dur_lbl.setText("0:18")
        page.stage_pos_lbl.setText("1:19")
        page.stage_pos_slider.setValue(820)
        page.stage_dur_lbl.setText("0:18")
        page.hifi_pill.set_signal_state("wasapi_exclusive", True, sample_rate=44100, bit_depth=16)
        assert "Bit-Perfect" in page.hifi_pill.text()

        standby_calls: list[tuple[str, bool]] = []
        monkeypatch.setattr(
            page.hifi_pill,
            "set_standby_state",
            lambda text="HiFi 待机", *, error=False: (
                standby_calls.append((text, bool(error))),
                page.hifi_pill.setText(text),
            ),
            raising=False,
        )

        tr0 = PM._MusicQueueTrack(
            track_id="qq:old_trial",
            title="旧试听曲",
            artist="歌手甲",
            source="qq",
            duration_s=18,
            url="https://example.invalid/old.mp3",
        )
        tr1 = PM._MusicQueueTrack(
            track_id="wy:new_full",
            title="大鱼",
            artist="周深",
            source="wy",
            duration_s=245,
            free_track=FreeMusicTrack("wy:new_full", "wy", "1001", "大鱼", "周深", duration_s=245),
        )
        tr2 = PM._MusicQueueTrack(
            track_id="wy:no_dur",
            title="未知时长新曲",
            artist="测试",
            source="wy",
            duration_s=0,
            free_track=FreeMusicTrack("wy:no_dur", "wy", "1002", "未知时长新曲", "测试", duration_s=0),
        )
        page._queue = [tr0, tr1, tr2]
        page._queue_index = 0

        def _blocking_resolve(tr, _q, *, stop=None):
            gate.wait(timeout=2.0)
            return ResolvedStream("https://example.invalid/new_full.flac", "lossless", "无损 FLAC", "FLAC", "wy", "网易云")

        monkeypatch.setattr(page._hub, "resolve_stream", _blocking_resolve)

        # Switch to track 1 while stream resolution is in flight
        page._play_queue_index(1)
        app.processEvents()

        # Immediately stopped both backends & reset progress/duration/pill — ZERO 1:19 / 0:18 leak!
        assert fake_player.stop_calls >= 1
        assert fake_hifi.stop_calls >= 1
        assert page._hifi_active is False
        assert page._playing_flag is False
        assert page.pos_lbl.text() == "0:00"
        assert page.stage_pos_lbl.text() == "0:00"
        assert page.pos_slider.value() == 0
        assert page.stage_pos_slider.value() == 0
        assert page.dur_lbl.text() == "4:05"
        assert page.stage_dur_lbl.text() == "4:05"
        assert "Bit-Perfect" not in page.hifi_pill.text()
        assert standby_calls and standby_calls[-1] == ("音源解析中…", False)

        # Late ticks from old stopped backend must be ignored during async load!
        page._on_position_changed(79_000)
        page._on_duration_changed(18_000)
        assert page.pos_lbl.text() == "0:00"
        assert page.dur_lbl.text() == "4:05"

        # Switching to a track with duration_s == 0 must show 0:00 (never stale 0:18!)
        page._play_queue_index(2)
        app.processEvents()
        assert page.pos_lbl.text() == "0:00"
        assert page.dur_lbl.text() == "0:00"
        assert page.stage_dur_lbl.text() == "0:00"
    finally:
        gate.set()
        _cleanup_page(page)


# ============================================================================
# 2. Clean Human-Readable Error Messages (Zero PlaybackError: Prefix) + Retry Once
# ============================================================================


def test_r17_02_clean_error_stripping_retry_once_and_standby_error_pill(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert PM._clean_playback_error("PlaybackError: 所有无损节点均超时") == "所有无损节点均超时"
    assert PM._clean_playback_error("RuntimeError: PlaybackError: 连接失败") == "连接失败"
    assert PM._clean_playback_error("OSError: 权限不足") == "权限不足"
    assert PM._clean_playback_error("") == "暂无可用音源"

    page, toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        standby_calls: list[tuple[str, bool]] = []
        monkeypatch.setattr(
            page.hifi_pill,
            "set_standby_state",
            lambda text="HiFi 待机", *, error=False: (
                standby_calls.append((text, bool(error))),
                page.hifi_pill.setText(text),
            ),
            raising=False,
        )

        tr = PM._MusicQueueTrack(
            track_id="wy:broken_single",
            title="单曲解析失败测试",
            artist="测试歌手",
            source="wy",
            duration_s=210,
            free_track=FreeMusicTrack("wy:broken_single", "wy", "9001", "单曲解析失败测试", "测试歌手", duration_s=210),
        )
        page._queue = [tr]

        resolve_tiers: list[str] = []

        def _always_fail(_tr, quality, *, stop=None, force_refresh=False):
            resolve_tiers.append(quality)
            raise PlaybackError("版权受限或暂无可用无损音源")

        monkeypatch.setattr(page._hub, "resolve_stream", _always_fail)
        page._play_queue_index(0)
        _pump_until(app, lambda: tr.playback_invalid and len(resolve_tiers) == 2, timeout_s=4.0)

        # Must retry once automatically with backup tier ("exhigh")
        assert resolve_tiers[0] == page._preferred_quality
        assert resolve_tiers[1] == "exhigh"
        assert tr.retried_once is True

        # UI copy & toasts MUST NEVER expose "PlaybackError:" or "RuntimeError:"
        assert "PlaybackError" not in page.bar_sub_lbl.text()
        assert "PlaybackError" not in page.stage_telemetry_lbl.text()
        assert all("PlaybackError" not in t and "RuntimeError" not in t for t in toasts)
        assert "版权受限或暂无可用无损音源" in page.bar_sub_lbl.text()
        assert ("HiFi 待机", True) in standby_calls
        assert "Bit-Perfect" not in page.hifi_pill.text()
    finally:
        _cleanup_page(page)


# ============================================================================
# 3. Automatic Multi-Track Queue/Radio Failover Bounded to 3 Skips & Recovery Reset
# ============================================================================


def test_r17_03_auto_failover_bounded_to_three_skips_and_resets_when_track_plays(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, toasts, started_urls = _make_page(app, tmp_path, monkeypatch)
    try:
        unplayable_marked: list[str] = []
        monkeypatch.setattr(
            page._smart_radio,
            "mark_track_unplayable",
            lambda tid: unplayable_marked.append(str(tid)),
            raising=False,
        )

        # Case A: 5 consecutive unplayable tracks -> auto-skip bounded strictly to 3 skips (tracks 0->1->2->3, stop at 3)
        tracks_a = [
            PM._MusicQueueTrack(
                track_id=f"wy:fail_{i}",
                title=f"失效曲目{i}",
                artist="测试",
                source="wy",
                duration_s=180,
                free_track=FreeMusicTrack(f"wy:fail_{i}", "wy", f"f{i}", f"失效曲目{i}", "测试", duration_s=180),
            )
            for i in range(5)
        ]
        page._queue = tracks_a
        page._rebuild_queue_list()
        monkeypatch.setattr(
            page._hub,
            "resolve_stream",
            lambda _tr, _q, *, stop=None: (_ for _ in ()).throw(PlaybackError("暂无可用音源")),
        )

        page._play_queue_index(0)
        _pump_until(
            app,
            lambda: page._consecutive_auto_skips == 3 and page._queue[3].playback_invalid,
            timeout_s=5.0,
        )
        # Wait briefly to prove track 4 is NOT skipped to (strict bound of 3 skips)
        t_end = time.monotonic() + 0.55
        while time.monotonic() < t_end:
            app.processEvents()
            time.sleep(0.02)

        assert page._consecutive_auto_skips == 3
        assert page._queue_index == 3
        assert page._queue[4].playback_invalid is False
        assert unplayable_marked[:4] == ["wy:fail_0", "wy:fail_1", "wy:fail_2", "wy:fail_3"]
        assert any("已自动切换下一首" in t for t in toasts)
        assert all("PlaybackError" not in t for t in toasts)

        # Case B: Track 0 fails, Track 1 succeeds -> auto-failover recovers & resets skip counter when playing
        toasts.clear()
        started_urls.clear()
        tr_bad = PM._MusicQueueTrack(
            track_id="wy:bad_0",
            title="缺失音源曲",
            artist="歌手A",
            source="wy",
            duration_s=200,
            free_track=FreeMusicTrack("wy:bad_0", "wy", "b0", "缺失音源曲", "歌手A", duration_s=200),
        )
        tr_ok = PM._MusicQueueTrack(
            track_id="wy:good_1",
            title="大鱼",
            artist="周深",
            source="wy",
            duration_s=240,
            free_track=FreeMusicTrack("wy:good_1", "wy", "g1", "大鱼", "周深", duration_s=240),
        )
        page._queue = [tr_bad, tr_ok]
        page._rebuild_queue_list()

        def _fail_then_ok(ftr, _q, *, stop=None):
            if ftr.rid == "b0":
                raise PlaybackError("上游暂时不可用")
            return ResolvedStream("https://example.invalid/dayu.flac", "lossless", "无损 FLAC", "FLAC", "wy", "网易云")

        monkeypatch.setattr(page._hub, "resolve_stream", _fail_then_ok)
        page._play_queue_index(0)
        _pump_until(app, lambda: bool(started_urls) and page._queue_index == 1, timeout_s=4.0)

        assert started_urls[-1] == "https://example.invalid/dayu.flac"
        assert page._consecutive_auto_skips == 1
        assert any("《缺失音源曲》暂无可用音源，已自动切换下一首" in t for t in toasts)

        # Confirmed clean playback (>1.5s) resets consecutive auto-skip counter back to 0
        page._on_position_changed(2_000)
        assert page._consecutive_auto_skips == 0

        # Case C: Mid-track QMediaPlayer.errorOccurred retries once and fails over cleanly to next track
        toasts.clear()
        started_urls.clear()
        tr_mid0 = PM._MusicQueueTrack(
            track_id="wy:mid_err_0",
            title="中途中断曲",
            artist="歌手C",
            source="wy",
            duration_s=190,
            url="https://example.invalid/broken_mid.mp3",
            free_track=FreeMusicTrack("wy:mid_err_0", "wy", "m0", "中途中断曲", "歌手C", duration_s=190),
        )
        tr_mid1 = PM._MusicQueueTrack(
            track_id="wy:mid_ok_1",
            title="晴天",
            artist="周杰伦",
            source="wy",
            duration_s=269,
            free_track=FreeMusicTrack("wy:mid_ok_1", "wy", "m1", "晴天", "周杰伦", duration_s=269),
        )
        page._queue = [tr_mid0, tr_mid1]
        page._rebuild_queue_list()
        page._queue_index = 0
        page._playing_flag = True
        page._user_paused_or_stopped = False

        def _mid_resolve(ftr, _q, *, stop=None):
            if ftr.rid == "m0":
                raise PlaybackError("CDN 连接重置")
            return ResolvedStream("https://example.invalid/qingtian.flac", "lossless", "无损 FLAC", "FLAC", "wy", "网易云")

        monkeypatch.setattr(page._hub, "resolve_stream", _mid_resolve)
        page._on_player_error(1, "RuntimeError: Stream disconnected")
        _pump_until(app, lambda: bool(started_urls) and page._queue_index == 1, timeout_s=4.0)
        assert tr_mid0.retried_once is True
        assert tr_mid0.playback_invalid is True
        assert started_urls[-1] == "https://example.invalid/qingtian.flac"
        assert all("RuntimeError" not in t and "PlaybackError" not in t for t in toasts)
    finally:
        _cleanup_page(page)


# ============================================================================
# 4. Resolved Stream HTTP Headers Forwarded Cleanly to HiFi Engine
# ============================================================================


def test_r17_04_resolved_stream_headers_forwarded_to_hifi_engine(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _toasts, _urls = _make_page(app, tmp_path, monkeypatch, intercept_playback=False)
    try:
        captured_sources: list[Any] = []

        class _FakeSink:
            device_label = "Silent Header Test DAC"

            def open(self, **_kw):
                return True

            def write_pcm_frames(self, _d):
                return 0

            def set_volume(self, _v):
                pass

            def pause(self):
                pass

            def resume(self):
                pass

            def flush(self):
                pass

            def stop(self):
                pass

            def close(self):
                pass

        ctrl = HiFiPlaybackController(page, sink_factory=lambda *_a, **_kw: _FakeSink())
        monkeypatch.setattr(ctrl, "play_source", lambda src: (captured_sources.append(src), True)[1])
        page._hifi_controller = ctrl

        @dataclass(frozen=True)
        class _ResolvedWithHeaders(ResolvedStream):
            headers: dict[str, str] | None = None

        hdrs = {"Referer": "https://www.bilibili.com/", "User-Agent": "COZONE-Test/1.0"}
        tr = PM._MusicQueueTrack(
            track_id="bili:hdr1",
            title="晴天",
            artist="周杰伦",
            source="wy",
            duration_s=269,
            free_track=FreeMusicTrack("bili:hdr1", "wy", "h1", "晴天", "周杰伦", duration_s=269),
        )
        page._queue = [tr]
        page._rebuild_queue_list()
        monkeypatch.setattr(
            page._hub,
            "resolve_stream",
            lambda _ft, _q, *, stop=None: _ResolvedWithHeaders(
                url="https://upos-sz-mirror.bilivideo.com/test.m4s",
                actual_quality="hires",
                badge_text="Hi-Res FLAC",
                codec="FLAC",
                source="bili",
                source_label="B站无损",
                headers=hdrs,
            ),
        )

        page._play_queue_index(0)
        _pump_until(app, lambda: len(captured_sources) == 1, timeout_s=4.0)
        assert captured_sources[0].http_headers == hdrs
    finally:
        _cleanup_page(page)


# ============================================================================
# 5. Zero Automatic Netdisk Probing Hook + Seamless CNHiFi Online Fallback
# ============================================================================


def test_r17_05_no_auto_netdisk_hook_and_cnhifi_online_lossless_fallback(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    MLR.unregister_extra_lossless_resolver("cnhifi_direct_master")
    page, toasts, started_urls = _make_page(app, tmp_path, monkeypatch)
    try:
        # 1. MusicHubPage MUST NOT register cnhifi_direct_master as an automatic hub resolver
        assert "cnhifi_direct_master" not in MLR.list_extra_lossless_resolvers()

        monkeypatch.setattr(
            page._hub,
            "resolve_stream",
            lambda tr, _q, *, stop=None: ResolvedStream(
                f"https://example.invalid/online/{tr.title}.flac",
                "lossless",
                "无损 FLAC",
                "FLAC",
                "wy",
                "网易云",
            ),
        )

        # 2. CNHiFi page requesting online lossless fallback via play_stream_requested (online_fallback=True)
        #    and deduplicating back-to-back play_track_fallback / play_tracks_requested handoffs
        page.cnhifi_page.play_stream_requested.emit(
            {
                "online_fallback": True,
                "title": "渡口",
                "artist": "蔡琴",
                "album": "民歌蔡琴",
                "duration_s": 215,
            }
        )
        toasts_after_first = len(toasts)
        page.play_cnhifi_online_fallback({"title": "渡口", "artist": "蔡琴", "album": "民歌蔡琴"})
        assert len(toasts) == toasts_after_first
        _pump_until(app, lambda: any("渡口" in u for u in started_urls), timeout_s=4.0)
        assert any("在线无损" in t for t in toasts)

        # 3. Lazy CNHiFi queue track hitting Baidu Netdisk rate limit falls back automatically to online lossless
        started_urls.clear()
        cnhifi_tr = PM._MusicQueueTrack(
            track_id="cnhifi:9901:0",
            title="红豆",
            artist="王菲",
            album="唱游",
            source="cnhifi",
            cnhifi_ref={"item_id": "9901", "track_index": 0, "title": "红豆"},
        )
        page._queue = [cnhifi_tr]
        page._rebuild_queue_list()
        monkeypatch.setattr(
            page.cnhifi_page,
            "resolve_lazy_track",
            lambda *_a, **_kw: (None, {"stream_url": "", "local_path": "", "reason": "频繁直连网盘受限"}),
        )
        page._play_queue_index(0)
        _pump_until(app, lambda: any("红豆" in u for u in started_urls), timeout_s=4.0)
        assert any("红豆" in u for u in started_urls)
    finally:
        _cleanup_page(page)


# ============================================================================
# 6. Zero HD 490 PRO / TA-22 / xDuoo Copy & Repo Guards
# ============================================================================


def test_r17_06_zero_hardware_model_copy_and_repo_guards(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = (REPO_ROOT / "cozone/gui/studio/page_music.py").read_text(encoding="utf-8")
    for forbidden in ("HD 490", "490 PRO", "TA-22", "xDuoo", "Ctrl+F"):
        assert forbidden.lower() not in src.lower(), f"Forbidden token {forbidden!r} found in page_music.py"

    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    hex_hits = [
        f"L{idx}: {ln.strip()}"
        for idx, ln in enumerate(src.splitlines(), 1)
        if hex_re.search(ln) and not ln.lstrip().startswith("#")
    ]
    assert not hex_hits, f"Hardcoded #hex colors found: {hex_hits}"

    tree = ast.parse(src)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setToolTip"
            and node.args
            and isinstance(node.args[-1], ast.Constant)
            and isinstance(node.args[-1].value, str)
        ):
            compact = re.sub(r"\s+", "", node.args[-1].value)
            assert len(compact) <= 20, f"L{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"

    page, toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        assert page._hifi_telemetry["headphone_label"] == "开放式高解析监听"
        bench_banner = next(b for b in page._build_hero_banners() if b.banner_id == "hero_hd490_bench")
        assert bench_banner.title == "24bit 高解析声场参考校验"
        assert bench_banner.subtitle == "24bit/96kHz 与 192kHz 左右相位、极低频与黑背景参考音轨"
        assert bench_banner.payload == {"action": "hd490_bench"}

        page._on_open_audiophile_bench(autoplay=False)
        app.processEvents()
        assert any("已加载 24bit 声学参考校验音轨" in t and "无损 WAV" in t for t in toasts)
        assert all("HD 490" not in t and "TA-22" not in t for t in toasts)
        assert all("HD 490" not in tr.artist and "TA-22" not in tr.artist for tr in page._queue)
    finally:
        _cleanup_page(page)


# ============================================================================
# 7. Hero Text-Free & Mosaic Covers + For You Async HD Cover Hydration + Live Chart Ingestion
# ============================================================================


def test_r17_07_hero_no_duplicate_text_for_you_async_covers_and_chart_ingestion(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        # 1. _refresh_hero_banner_pixmaps MUST NEVER call generate_editorial_chart_cover!
        monkeypatch.setattr(
            PM,
            "generate_editorial_chart_cover",
            lambda *_a, **_kw: pytest.fail("Hero carousel must not draw duplicate-text editorial cover"),
        )
        page._refresh_hero_banner_pixmaps()
        for b in page._hero_carousel._banners:
            pm = page._hero_carousel._pixmaps.get(b.banner_id)
            assert pm is not None and not pm.isNull() and pm.width() >= 180

        # 2. Async HD cover hydration for 猜你喜欢 tracks via resolve_track_cover_fast + fetch_cover_bytes
        pushed_covers: dict[str, QPixmap] = {}
        orig_set_pm = getattr(page._for_you_section, "set_track_cover_pixmap", None) or page._for_you_section.set_track_pixmap

        def _spy_set_cover(tid: str, pm: QPixmap) -> None:
            pushed_covers[tid] = pm
            orig_set_pm(tid, pm)

        monkeypatch.setattr(page._for_you_section, "set_track_cover_pixmap", _spy_set_cover, raising=False)
        png_bytes = _make_png_bytes(120, 120, "#4477aa")
        monkeypatch.setattr(
            MA,
            "resolve_track_cover_fast",
            lambda title, artist="", album="", **_kw: f"https://img.example.invalid/{title}.png",
            raising=False,
        )
        monkeypatch.setattr(MA, "fetch_cover_bytes", lambda _u, **_kw: png_bytes)

        page._refresh_for_you_section()
        _pump_until(app, lambda: len(pushed_covers) >= 3, timeout_s=5.0)
        assert all(not pm.isNull() for pm in pushed_covers.values())
        assert any(page._cover_cache.has_mem(u) for u in page._for_you_hydrated_cover_urls.values())

        # 3. Live toplist/chart load ingests candidates into self._recommender
        ingested_batches: list[list[FreeMusicTrack]] = []
        monkeypatch.setattr(
            page._recommender,
            "ingest_live_chart_candidates",
            lambda tracks: (ingested_batches.append(list(tracks)), len(tracks))[1],
            raising=False,
        )
        live_tracks = [
            FreeMusicTrack("wy:chart1", "wy", "c1", "晴天", "周杰伦", cover_url="https://img.example.invalid/qt.png"),
            FreeMusicTrack("wy:chart2", "wy", "c2", "大鱼", "周深", cover_url="https://img.example.invalid/dy.png"),
        ]
        monkeypatch.setattr(page._hub, "load_card_tracks", lambda _card, **_kw: list(live_tracks))
        card = FreePlaylistCard("live_hot", "wy", "热歌榜", "实时榜单", "hot")
        page._open_playlist_card(card, autoplay_first=False)
        _pump_until(app, lambda: len(ingested_batches) >= 1, timeout_s=4.0)
        assert [t.title for t in ingested_batches[0]] == ["晴天", "大鱼"]
    finally:
        _cleanup_page(page)


# ============================================================================
# 8. Decluttered 2nd-Row Category Bar + 24-Genre Rich Playlists + Multi-Mirror CNHiFi URLs
# ============================================================================


def test_r17_08_declutter_cat_bar_24genre_playlists_and_cnhifi_mirror_routing(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        # 1. 2nd-row legacy category bar is hidden on Dynamic Home while widget attrs remain intact
        assert hasattr(page, "_cat_bar_container")
        assert len(page._cat_buttons) >= 4
        assert page._cat_bar_container.isVisible() is False
        assert all(not btn.isVisible() for btn in page._cat_buttons.values())

        # Switching to flat/source mode reveals category bar if needed; returning to 'all' hides it again
        page._select_source("qq")
        app.processEvents()
        assert page._cat_bar_container.isVisible() is True
        page._select_source("all")
        app.processEvents()
        assert page._cat_bar_container.isVisible() is False

        # 2. Every one of the 24 genres shows >= 4 rich playlists (and uses get_playlists_for_genre when present)
        assert len(GENRE_BY_ID) == 24
        for gid in GENRE_BY_ID:
            page._on_genre_matrix_selected(gid)
            app.processEvents()
            assert page.album_model.rowCount() >= 4, f"Genre {gid!r} showed < 4 playlists"

        # Verify r14-playlists get_playlists_for_genre contract integration
        mock_kpop = [
            {
                "id": f"kpop_pl_{i}",
                "source": "wy",
                "title": f"K-Pop 精选歌单 {i}",
                "subtitle": "首尔流行无损精选",
                "search_query": f"NewJeans {i}",
                "tags": ["K-Pop"],
            }
            for i in range(5)
        ]
        monkeypatch.setattr(MP, "get_playlists_for_genre", lambda gid: mock_kpop if gid == "kpop" else [], raising=False)
        page._on_genre_matrix_selected("kpop")
        app.processEvents()
        assert page.album_model.rowCount() >= 5
        assert page.album_model.item_at(0).title == "K-Pop 精选歌单 0"

        # 3. Multi-mirror CNHiFi URL recognition (cnhifi.com, www.cnhifi.com, hr.cnhifi.net, hires.cnhifi.net)
        routed_queries: list[str] = []
        monkeypatch.setattr(page.cnhifi_page, "search_keyword", lambda q: routed_queries.append(str(q)))
        mirror_urls = [
            "https://cnhifi.com/show/?id=101",
            "https://www.cnhifi.com/show/?id=202",
            "https://hr.cnhifi.net/show/?id=303",
            "https://hires.cnhifi.net/show/?id=404",
        ]
        for idx, u in enumerate(mirror_urls):
            page.set_section("music_discover")
            if idx % 2 == 0:
                page.search_keyword(u)
            else:
                page._run_discover_search(u)
            app.processEvents()
            assert page._current_section == "music_cnhifi"
        assert routed_queries == mirror_urls
    finally:
        _cleanup_page(page)
