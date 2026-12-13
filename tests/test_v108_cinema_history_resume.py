"""Offline regression suite for Cinema history resume reliability across sources, cards, HLS keyframes & remux."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from cozone.core import live_ffmpeg_bridge
from cozone.core.cinema_models import CinemaItem, CinemaSource, PlayEpisode, PlayRoute
from cozone.core.cinema_store import CinemaStore, WatchHistoryEntry
from cozone.gui.studio import cinema_player as cp
from cozone.gui.studio.cinema_player import CinemaPlayerWidget
from cozone.gui.studio.page_cinema import CinemaHubPage


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeMP:
    def __init__(self, *, dur: int = 0) -> None:
        self.pos = 0
        self.dur = dur
        self.seeks: list[int] = []
        self._playing = True

    def position(self) -> int:
        return self.pos

    def duration(self) -> int:
        return self.dur

    def setPosition(self, ms: int) -> None:
        self.seeks.append(int(ms))

    def play(self) -> None:
        self._playing = True

    def pause(self) -> None:
        self._playing = False

    def stop(self) -> None:
        self._playing = False

    def setSource(self, _url) -> None:
        self.pos = 0

    def videoSink(self):
        return None


EP = PlayEpisode(name="正片", url="https://cdn.example.com/movie.m3u8", index=0)
ITEM = CinemaItem(key="movie-a", title="测试电影", source_id="s1", source_name="S1", vod_id="1")
ROUTE = PlayRoute(name="测试线路", source_id="s1", source_name="S1", episodes=(EP,), is_direct_stream=True)


def _make_player_rig(qapp, monkeypatch, tmp_path: Path, *, dur: int = 0):
    host = SimpleNamespace(s=SimpleNamespace(out_dir=str(tmp_path), proxy_for=lambda _k: ""))
    w = CinemaPlayerWidget(host, live_mode=False)
    w.set_prefs_dir(tmp_path)
    mp = _FakeMP(dur=dur)
    w._mp = mp
    clock = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(cp.time, "monotonic", lambda: clock.t)
    monkeypatch.setattr(w._proxy, "register_stream", lambda *a, **k: "http://127.0.0.1:1/x")
    monkeypatch.setattr(w, "_refresh_media_info", lambda: None)
    msgs: list[str] = []
    snaps: list[int] = []
    w.status_message.connect(msgs.append)
    w.progress_snapshot.connect(lambda *a: snaps.append(a[5]))

    def at(pos: int, dt: float = 0.1) -> None:
        clock.t += dt
        mp.pos = pos
        w._on_pos(pos)

    return SimpleNamespace(w=w, mp=mp, at=at, msgs=msgs, snaps=snaps, clock=clock)


def test_cinema_store_find_progress_bridges_curated_and_maccms_keys(tmp_path: Path) -> None:
    store = CinemaStore(tmp_path)
    try:
        # Curated Douban movie saved without year
        curated_item = CinemaItem(
            key="泥面人",
            title="泥面人",
            source_id="curated_movie_hot",
            source_name="豆瓣精选",
            vod_id="",
        )
        store.record_progress(
            curated_item,
            route_name="虎牙线路 · hym3u8",
            episode_index=0,
            episode_name="正片",
            episode_url="https://cdn.example.com/clay.m3u8",
            position_ms=754_000,
            duration_ms=6_500_000,
        )

        # MacCMS search card carries year=2026 -> key='泥面人|2026'
        hit = store.find_progress("泥面人|2026", title="泥面人", year="2026", source_id="vod_guangsu", vod_id="99")
        assert hit is not None
        assert hit.position_ms == 754_000

        # Opposite direction: MacCMS history with year matches curated item without year
        maccms_item = CinemaItem(
            key="星际穿越|2014",
            title="星际穿越",
            year="2014",
            source_id="vod_dytt",
            source_name="电影天堂",
            vod_id="42",
        )
        store.record_progress(
            maccms_item,
            route_name="电影天堂 · dyttm3u8",
            episode_index=0,
            episode_name="HD中字",
            episode_url="https://cdn.example.com/interstellar.m3u8",
            position_ms=1_800_000,
            duration_ms=9_900_000,
        )
        hit2 = store.find_progress("星际穿越", title="星际穿越", year="")
        assert hit2 is not None and hit2.position_ms == 1_800_000

        # Distinct remakes far apart in year must NOT falsely cross-match
        miss = store.find_progress("星际穿越|2026", title="星际穿越", year="2026")
        assert miss is None

        # Exact (source_id, vod_id) fallback works even if title formatting changed
        hit3 = store.find_progress("other-key", title="完全不同标题", source_id="vod_dytt", vod_id="42")
        assert hit3 is not None and hit3.position_ms == 1_800_000
    finally:
        store.close()


def test_history_card_body_click_resumes_and_preserves_missing_name_and_headers(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.core import settings

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_cinema.app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.cinema_player.app_dir", lambda: tmp_path)

    pg = CinemaHubPage(None)
    pg._init_load_timer.stop()
    try:
        pg._sources = [
            CinemaSource(
                id="vod_custom",
                name="极品线路",
                kind="maccms_json",
                endpoint="https://example.com/api.php",
                headers=(("Referer", "https://ref.example.com/"),),
            )
        ]
        played: list[tuple[CinemaItem, PlayRoute, PlayEpisode, int, dict | None]] = []
        monkeypatch.setattr(
            pg.player,
            "play_episode",
            lambda item, route, ep, *, resume_ms=0, headers=None, **kw: (
                played.append((item, route, ep, int(resume_ms), headers)) or True
            ),
        )
        monkeypatch.setattr(pg, "_hydrate_full_routes_async", lambda _item: None)
        monkeypatch.setattr(pg, "_cross_match_current", lambda **_kw: None)

        # Save a history entry whose episode_name is empty and episode_index is 3
        item = CinemaItem(key="测试剧集", title="测试剧集", source_id="curated_tv_hot", source_name="豆瓣精选")
        pg._store.record_progress(
            item,
            route_name="极品线路 · m3u8",
            episode_index=3,
            episode_name="",
            episode_url="https://cdn.example.com/ep4.m3u8",
            position_ms=912_000,
            duration_ms=2_700_000,
        )
        pg._refresh_continue_bar()

        # Find the continue card and click its poster thumbnail QLabel (not the title button!)
        card = pg._continue_bar.findChild(QLabel)
        assert card is not None
        cards = [
            pg._continue_cards_lay.itemAt(i).widget()
            for i in range(pg._continue_cards_lay.count())
            if pg._continue_cards_lay.itemAt(i).widget() is not None
        ]
        assert len(cards) == 1
        thumb = cards[0].findChild(QLabel)
        assert thumb is not None

        ev = QMouseEvent(
            QEvent.MouseButtonRelease,
            QPointF(4, 4),
            QPointF(4, 4),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        QApplication.sendEvent(thumb, ev)

        assert len(played) == 1
        _it, rt, ep, resume_ms, hdrs = played[0]
        assert resume_ms == 912_000
        assert ep.index == 3
        assert rt.source_id == "vod_custom"
        assert hdrs == {"Referer": "https://ref.example.com/"}

        # Cross-source opening from poster wall / search with different key format also resumes!
        played.clear()
        search_ep = PlayEpisode(name="第04集", url="https://cdn.example.com/ep4_b.m3u8", index=3)
        other_eps = tuple(
            PlayEpisode(name=f"第{i + 1:02d}集", url=f"https://cdn.example.com/ep{i + 1}.m3u8", index=i)
            for i in range(4)
        )
        search_item = CinemaItem(
            key="测试剧集|2026",
            title="测试剧集",
            year="2026",
            source_id="vod_custom",
            source_name="极品线路",
            routes=(PlayRoute(name="极品线路 · m3u8", source_id="vod_custom", source_name="极品线路", episodes=other_eps),),
        )
        pg.open_item(search_item, auto_play=True)
        assert len(played) == 1
        assert played[0][3] == 912_000
        assert played[0][2].index == 3
    finally:
        pg.shutdown()
        pg.deleteLater()


def test_auto_seek_survives_stale_high_pos_keyframe_alignment_and_zero_reset(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = _make_player_rig(qapp, monkeypatch, tmp_path)
    try:
        # 1. Stale queued high position from previous video when tries == 0 must NOT cancel resume!
        r.w.play_episode(ITEM, ROUTE, EP, resume_ms=600_000)
        r.w._on_dur(3_600_000)
        r.at(900_000, 0.05)  # stale queued pos from prior playback
        assert r.mp.seeks == [600_000]
        assert r.w._auto_seek_kind == "resume"

        # 2. HLS 8s-segment keyframe lands 7s before target (593_000) and advances -> settles cleanly!
        r.at(593_000, 0.5)
        assert r.mp.seeks == [600_000]  # must NOT re-seek back to 600_000
        r.at(593_400, 0.4)
        assert r.w._pending_seek_ms == 0
        assert r.w._auto_seek_kind == ""
        assert any("已自动续播至" in m for m in r.msgs)

        # 3. Dropped seek resetting position to 0 MUST still be retried (not ignored due to pos <= 0)!
        r.mp.seeks.clear()
        r.msgs.clear()
        r.w.play_episode(ITEM, ROUTE, EP, resume_ms=120_000)
        r.w._on_dur(600_000)
        r.at(40, 0.1)
        assert r.mp.seeks == [120_000]
        r.at(0, 2.6)  # backend reset to 0
        assert r.mp.seeks == [120_000, 120_000]

        # 4. seekableChanged(True) arms pending resume when durationChanged was missed
        r.mp.seeks.clear()
        r.mp.dur = 900_000
        r.w.play_episode(ITEM, ROUTE, EP, resume_ms=180_000)
        assert r.w._dur_ms == 0
        r.w._on_seekable_changed(True)
        assert r.w._dur_ms == 900_000
        assert r.w._auto_seek_kind == "resume"
        r.at(50, 0.1)
        assert r.mp.seeks == [180_000]

        # 5. Active resume seek gets >=18s stall grace so slow encrypted HLS CDNs aren't reset mid-seek
        retried: list[int] = []
        monkeypatch.setattr(r.w, "is_playing", lambda: True)
        monkeypatch.setattr(r.w, "play_episode", lambda *a, **k: retried.append(k["resume_ms"]))
        r.w._stall_since = r.clock.t
        r.clock.t += 13.0  # > normal 12s stall threshold, but < 18s active-resume grace
        r.w._check_mid_playback_stall()
        assert retried == []
        r.clock.t += 10.0  # total 23s > 18s grace -> retries with resume_ms preserved
        r.w._check_mid_playback_stall()
        assert retried == [180_000]
    finally:
        r.w._mp = None
        r.w.shutdown()
        r.w.deleteLater()


def test_remux_fallback_passes_ss_start_sec_to_ffmpeg(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_cmds: list[list[str]] = []

    class _DummyProc:
        stdout = None

        def poll(self):
            return 0

    def _fake_popen(cmd, **_kw):
        captured_cmds.append(list(cmd))
        return _DummyProc()

    monkeypatch.setattr(live_ffmpeg_bridge.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(live_ffmpeg_bridge, "_track_proc", lambda _p: None)
    sess = live_ffmpeg_bridge.LiveFFmpegRemuxSession(
        "http://127.0.0.1:9999/stream/test/playlist.m3u8",
        public_only=False,
        ffmpeg_exe="ffmpeg",
        start_sec=754.25,
    )
    sess.close()
    assert captured_cmds
    cmd = captured_cmds[0]
    ss_idx = cmd.index("-ss")
    i_idx = cmd.index("-i")
    assert ss_idx < i_idx
    assert cmd[ss_idx + 1] == "754.250"

    # Also verify CinemaPlayerWidget._on_error forwards start_sec to register_remux_stream
    r = _make_player_rig(qapp, monkeypatch, tmp_path)
    try:
        remux_calls: list[dict] = []
        monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "ffmpeg")
        monkeypatch.setattr(
            r.w._proxy,
            "register_remux_stream",
            lambda url, **kw: (remux_calls.append({"url": url, **kw}), "http://127.0.0.1:1/remux/tok/live.ts")[1],
        )
        r.w.play_episode(ITEM, ROUTE, EP, resume_ms=0)
        r.w._on_dur(3_600_000)
        r.at(420_000, 1.0)
        r.w._mid_retries = 1  # go straight to Tier 2 remux fallback
        r.w._on_error(object(), "codec error")
        assert len(remux_calls) == 1
        assert remux_calls[0]["start_sec"] == pytest.approx(420.0)
    finally:
        r.w._mp = None
        r.w.shutdown()
        r.w.deleteLater()
