"""COZONE Studio v1.1.5 S16: Music slimming, queue quick actions, 3.5s lyric scroll grace & >=12px margins."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QWheelEvent
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import durable as D
from cozone.core import settings as S
from cozone.core.audio_quality import AudioQuality
from cozone.core.free_music_hub import FreeMusicTrack
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.core.music_library_store import LrcLine
from cozone.core.settings import Settings
from cozone.gui.studio import music_detail_view as MDV
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _rel_luminance(col: QColor) -> float:
    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    c_fg = fg if isinstance(fg, QColor) else QColor(str(fg))
    c_bg = bg if isinstance(bg, QColor) else QColor(str(bg))
    if c_fg.alpha() < 255:
        a = c_fg.alphaF()
        c_fg = QColor.fromRgbF(
            c_fg.redF() * a + c_bg.redF() * (1.0 - a),
            c_fg.greenF() * a + c_bg.greenF() * (1.0 - a),
            c_fg.blueF() * a + c_bg.blueF() * (1.0 - a),
        )
    l1, l2 = sorted([_rel_luminance(c_fg), _rel_luminance(c_bg)], reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


class _FakeMediaPlayer:
    def __init__(self, duration_ms: int = 240_000) -> None:
        self._duration_ms = duration_ms
        self._pos_ms = 0
        self.seeks: list[int] = []
        self.stopped: int = 0
        self.playing: bool = False

    def duration(self) -> int:
        return self._duration_ms

    def position(self) -> int:
        return self._pos_ms

    def setPosition(self, pos_ms: int) -> None:  # noqa: N802
        self._pos_ms = int(pos_ms)
        self.seeks.append(int(pos_ms))

    def setSource(self, _qurl) -> None:  # noqa: N802
        pass

    def play(self) -> None:
        self.playing = True

    def pause(self) -> None:
        self.playing = False

    def stop(self) -> None:
        self.playing = False
        self.stopped += 1


def _make_isolated_music_page(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    admit_fn=None,
):
    studio_theme.apply("obsidian", app=app)
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    toasts: list[str] = []
    submissions: list[bool] = []

    def _default_admit(text: str, **_kw):
        lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
        return (len(lines), 0, [])

    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda *_a: ""),
        admit_text=admit_fn or _default_admit,
        toast_requested=SimpleNamespace(emit=lambda msg: toasts.append(str(msg))),
        open_accounts=lambda *_a, **_kw: None,
    )
    page = PM.MusicHubPage(host)
    page._prefetch_track_covers = lambda *_a, **_kw: None
    page._prefetch_covers = lambda *_a, **_kw: None
    fake_player = _FakeMediaPlayer(240_000)
    page._player = fake_player
    page._ensure_player = lambda: True

    def _fake_start_media_source(qurl, *, resume_ms: int = 0, autoplay: bool = True, source_key: str = "") -> None:
        url_s = qurl.toString() if hasattr(qurl, "toString") else str(qurl)
        fake_player._pos_ms = max(0, int(resume_ms or 0))
        fake_player.playing = bool(autoplay)
        page._active_media_source_key = source_key or url_s
        page._user_paused_or_stopped = not bool(autoplay)
        page._stopped_naturally = False
        page._set_playing_ui(bool(autoplay))

    page._start_media_source = _fake_start_media_source
    page.submitted.connect(lambda: submissions.append(True))
    page.resize(1200, 760)
    page.show()
    app.processEvents()
    return page, fake_player, toasts, submissions


def _rect_in(widget: QWidget, ancestor: QWidget) -> QRect:
    tl = widget.mapTo(ancestor, widget.rect().topLeft())
    return QRect(tl, widget.size())


def test_s16_durable_aliases_and_atomic_write_delegation(tmp_path: Path) -> None:
    """Module-level _file_identity & _unlink_if_owned aliases stay preserved and delegate to durable."""
    assert callable(PM._file_identity)
    assert callable(PM._unlink_if_owned)
    expected_fi = getattr(D, "file_identity", None) or getattr(D, "_file_identity", None)
    expected_ul = getattr(D, "unlink_if_owned", None) or getattr(D, "_unlink_if_owned", None)
    assert PM._file_identity is expected_fi
    assert PM._unlink_if_owned is expected_ul

    f1 = tmp_path / "owned.tmp"
    f2 = tmp_path / "foreign.tmp"
    f1.write_bytes(b"owned-data")
    f2.write_bytes(b"foreign-data")

    id1 = PM._file_identity(f1)
    id2 = PM._file_identity(f2)
    assert id1 is not None and id2 is not None and id1 != id2
    assert PM._file_identity(tmp_path / "missing.tmp") is None

    # Wrong expected identity must NOT unlink foreign file
    PM._unlink_if_owned(f2, id1)
    assert f2.is_file()

    # Matching identity unlinks owned file cleanly
    PM._unlink_if_owned(f1, id1)
    assert not f1.exists()

    # Atomic text write via durable preserves target atomically and rejects audio extensions
    lrc_out = tmp_path / "song.lrc"
    PM._atomic_write_text_owned(lrc_out, "[00:01.00]Hello\n", forbid_audio_overwrite=True)
    assert lrc_out.read_text(encoding="utf-8") == "[00:01.00]Hello\n"

    audio_f = tmp_path / "master.flac"
    audio_f.write_bytes(b"FLAC_KEEP")
    with pytest.raises(ValueError, match="音频"):
        PM._atomic_write_text_owned(audio_f, "[00:01.00]Bad\n", forbid_audio_overwrite=True)
    assert audio_f.read_bytes() == b"FLAC_KEEP"


def test_s16_queue_locate_current_track_scrolls_and_selects(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicking '定位当前' selects and scrolls directly to the currently playing track."""
    page, _fp, toasts, _subs = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        page.set_section("music_player")
        app.processEvents()

        # Empty queue: locate button disabled and explicit call returns False with clear toast
        assert page.queue_locate_btn.text() == "定位当前"
        assert not page.queue_locate_btn.isEnabled()
        toasts.clear()
        assert page.locate_current_queue_track() is False
        assert toasts and "没有正在播放" in toasts[-1]

        # Build 40-track queue so queue_list has a real vertical scroll range
        tracks = [
            PM._MusicQueueTrack(
                track_id=f"podcast:{i}",
                title=f"队列曲目 {i + 1:02d}",
                artist=f"歌手 {i + 1:02d}",
                source="podcast",
                url=f"https://example.org/track_{i}.mp3",
                duration_s=210,
            )
            for i in range(40)
        ]
        page._queue = tracks
        page._queue_index = 31
        page._rebuild_queue_list()
        page._update_now_playing_metadata(tracks[31])
        app.processEvents()

        sb = page.queue_list.verticalScrollBar()
        assert sb.maximum() > 0, "Expected scrollable queue list with 40 items"
        assert page.queue_locate_btn.isEnabled()

        # User scrolls away to the very top and selects row 0
        page.queue_list.setCurrentRow(0)
        sb.setValue(0)
        app.processEvents()
        assert page.queue_list.currentRow() == 0
        assert not page.queue_list.viewport().rect().intersects(
            page.queue_list.visualItemRect(page.queue_list.item(31))
        )

        # Clicking '定位当前' jumps straight back to row 31 and brings it into view
        page.queue_locate_btn.click()
        app.processEvents()
        assert page.queue_list.currentRow() == 31
        assert page.queue_list.item(31).isSelected()
        assert page.queue_list.viewport().rect().intersects(
            page.queue_list.visualItemRect(page.queue_list.item(31))
        )
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_s16_queue_remove_invalid_items_preserves_valid_playback_and_handles_broken_active(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'移除无效项' prunes missing/failed/empty items cleanly while preserving active valid playback."""
    page, fake_player, toasts, _subs = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        page.set_section("music_player")
        existing_local = tmp_path / "valid_local.flac"
        existing_local.write_bytes(b"fLaC_VALID_AUDIO")
        missing_local = tmp_path / "deleted_local.flac"

        tr_missing = PM._MusicQueueTrack(
            track_id="local:missing",
            title="已删除的本地文件",
            artist="本地",
            source="local",
            local_path=str(missing_local),
        )
        tr_online = PM._MusicQueueTrack(
            track_id="qq:101",
            title="在线有效曲",
            artist="歌手甲",
            source="qq",
            free_track=FreeMusicTrack("qq:101", "qq", "101", "在线有效曲", "歌手甲"),
        )
        tr_failed = PM._MusicQueueTrack(
            track_id="qq:bad",
            title="解析失败曲",
            artist="歌手乙",
            source="qq",
            free_track=FreeMusicTrack("qq:bad", "qq", "bad", "解析失败曲", "歌手乙"),
            playback_invalid=True,
            invalid_reason="无可用音源",
        )
        tr_active_valid = PM._MusicQueueTrack(
            track_id="podcast:live",
            title="正在播放的有效节目",
            artist="主播",
            source="podcast",
            url="https://example.org/live.mp3",
            duration_s=300,
        )
        tr_orphan = PM._MusicQueueTrack(
            track_id="orphan:empty",
            title="无源空项",
            artist="未知",
            source="podcast",
            url="",
        )
        tr_valid_local = PM._MusicQueueTrack(
            track_id="local:ok",
            title="存在的本地无损",
            artist="本地",
            source="local",
            local_path=str(existing_local),
        )

        # Case A: Valid active track stays playing while 3 broken items are pruned around it
        page._queue = [tr_missing, tr_online, tr_failed, tr_active_valid, tr_orphan, tr_valid_local]
        page._queue_index = 3
        page._rebuild_queue_list()
        page._update_now_playing_metadata(tr_active_valid)
        page._set_playing_ui(True)
        app.processEvents()

        assert page.queue_prune_btn.text() == "移除无效项"
        assert page.queue_prune_btn.isEnabled()
        assert "[已失效]" in page.queue_list.item(0).text()
        assert "[已失效]" in page.queue_list.item(2).text()
        assert "[已失效]" in page.queue_list.item(4).text()
        assert "[已失效]" not in page.queue_list.item(3).text()

        # Verify invalid item foreground contrast >= 4.5:1 across all 4 themes
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            app.processEvents()
            fg_err = page.queue_list.item(0).foreground().color()
            assert _contrast_ratio(fg_err, studio_theme.token("card")) >= 4.5
        studio_theme.apply("obsidian", app=app)
        app.processEvents()

        toasts.clear()
        page.queue_prune_btn.click()
        app.processEvents()

        assert [tr.track_id for tr in page._queue] == ["qq:101", "podcast:live", "local:ok"]
        assert page._queue_index == 1
        assert page.queue_list.count() == 3
        assert page.queue_list.currentRow() == 1
        assert page.is_playing() is True
        assert fake_player.stopped == 0
        assert page.current_track_summary()[0] == "正在播放的有效节目"
        assert toasts and "3" in toasts[-1]

        # Second click when all tracks are valid -> removes 0 cleanly
        toasts.clear()
        assert page.remove_invalid_queue_items() == 0
        assert toasts and "暂无无效" in toasts[-1]

        # Case B: Active track encounters terminal playback error -> marked invalid -> pruned cleanly
        page._on_player_error(1, "404 Not Found")
        assert page._queue[1].playback_invalid is True
        assert "[已失效]" in page.queue_list.item(1).text()

        toasts.clear()
        removed_b = page.remove_invalid_queue_items()
        assert removed_b == 1
        assert [tr.track_id for tr in page._queue] == ["qq:101", "local:ok"]
        assert page._queue_index == 1
        assert page.is_playing() is False
        assert fake_player.stopped >= 1

        # Case C: All remaining tracks become invalid -> queue clears cleanly
        existing_local.unlink()
        page._queue[0].playback_invalid = True
        toasts.clear()
        removed_c = page.remove_invalid_queue_items()
        assert removed_c == 2
        assert page._queue == []
        assert page._queue_index == -1
        assert page.queue_list.count() == 0
        assert toasts and "清空" in toasts[-1]
    finally:
        studio_theme.apply("obsidian", app=app)
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_s16_lyric_manual_scroll_3_5s_grace_hold_prevents_yank_and_resyncs(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wheel-scrolling synced lyrics holds auto-scroll for 3.5s, then resumes syncing smoothly."""
    page, fake_player, _toasts, _subs = _make_isolated_music_page(app, tmp_path, monkeypatch)
    clock = {"now": 1000.0}
    monkeypatch.setattr(PM.time, "monotonic", lambda: clock["now"])

    try:
        assert PM._LYRIC_MANUAL_SCROLL_GRACE_S == pytest.approx(3.5)
        page.set_section("music_player")
        lines = [
            LrcLine(time_ms=i * 2000, text=f"第 {i + 1:02d} 行歌词内容 — 浏览测试")
            for i in range(45)
        ]
        tr = PM._MusicQueueTrack(
            track_id="podcast:lrc",
            title="长歌词测试曲",
            artist="歌手",
            source="podcast",
            url="https://example.org/long.mp3",
            duration_s=120,
            lrc_lines=lines,
            lyrics_resolved=True,
        )
        page._queue = [tr]
        page._queue_index = 0
        page._update_now_playing_metadata(tr)
        page._set_playing_ui(True)
        fake_player._duration_ms = 120_000
        page._on_position_changed(2_100)
        app.processEvents()

        sb = page.lrc_list.verticalScrollBar()
        assert sb.maximum() > 0, "Expected scrollable lyric list with 45 lines"
        assert page._active_lrc_idx == 1
        assert page.is_lyric_manual_scroll_active() is False

        # Send a real Qt wheel event onto lrc_list viewport and move scrollbar down to inspect later lyrics
        vp = page.lrc_list.viewport()
        wheel_ev = QWheelEvent(
            QPointF(vp.rect().center()),
            QPointF(vp.mapToGlobal(vp.rect().center())),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(vp, wheel_ev)
        browsed_scroll = max(sb.minimum() + 1, int(sb.maximum() * 0.85))
        sb.setValue(browsed_scroll)
        app.processEvents()

        assert page.is_lyric_manual_scroll_active() is True
        held_val = sb.value()
        assert held_val >= browsed_scroll - 1

        # Simulate 16 consecutive 200ms lyric sync ticks (3.2s total < 3.5s grace):
        # scrollbar MUST NOT be yanked back even while active lyric index advances!
        for step in range(1, 17):
            clock["now"] = 1000.0 + step * 0.2
            page._on_position_changed(2_100 + step * 400)
            app.processEvents()
            assert page.is_lyric_manual_scroll_active() is True
            assert sb.value() == held_val, f"Lyric scroll yanked at +{step * 0.2:.1f}s!"

        # Active index and bottom-bar live readout still tracked the song cleanly during hold
        assert page._active_lrc_idx >= 4
        assert f"第 {page._active_lrc_idx + 1:02d} 行歌词" in page.bar_lyric_lbl.text()

        # Advance past 3.5s grace (t = +3.6s) -> next 200ms sync tick smoothly re-centers active lyric!
        clock["now"] = 1003.6
        assert page.is_lyric_manual_scroll_active() is False
        page._on_position_changed(8_700)
        app.processEvents()

        live_idx = page._active_lrc_idx
        assert page.lrc_list.currentRow() == live_idx
        assert vp.rect().intersects(page.lrc_list.visualItemRect(page.lrc_list.item(live_idx)))
        assert sb.value() < held_val

        # Re-arm manual scroll, then explicitly click/seek to row 20 -> clears grace immediately!
        clock["now"] = 1010.0
        QApplication.sendEvent(vp, wheel_ev)
        assert page.is_lyric_manual_scroll_active() is True
        page.seek_to_lyric_row(20)
        app.processEvents()
        assert page.is_lyric_manual_scroll_active() is False
        assert fake_player.seeks[-1] == 20 * 2000
        assert page.lrc_list.currentRow() == 20
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_s16_horizontal_margins_at_least_12px_and_narrow_queue_zero_overlap(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Music views keep >=12px horizontal margins across sizes and zero overlap at 940x620."""
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    studio_theme.apply("obsidian", app=app)

    app_root = tmp_path / "margin_appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "margin_dl"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    settings = Settings()
    settings.out_dir = str(out_dir)
    settings.theme = "obsidian"
    settings.check_updates = False
    settings.auto_update_kernel = False
    settings.watch_clipboard = False
    settings.minimize_to_tray = False
    settings.restore_tasks = False

    win = StudioWindow(settings)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)
    dv = MDV.AlbumDetailView()
    try:
        win.switch_workspace("music", target_page="music_player")
        page = win.page_music
        assert page is not None
        page._prefetch_track_covers = lambda *_a, **_kw: None
        page._prefetch_covers = lambda *_a, **_kw: None

        for sz_w, sz_h in ((1280, 820), (940, 620)):
            win.resize(sz_w, sz_h)
            win.show()
            app.processEvents()
            m_root = page._root_layout.contentsMargins()
            assert m_root.left() >= 12 and m_root.right() >= 12, f"Root margins < 12px at {sz_w}x{sz_h}: {m_root}"
            m_bar = page.bottom_bar.body_layout().contentsMargins()
            assert m_bar.left() >= 12 and m_bar.right() >= 12, f"Bottom bar margins < 12px at {sz_w}x{sz_h}: {m_bar}"

            # Queue header controls stay inside q_card without overlap
            q_card = page._queue_card
            c_rect = q_card.rect()
            ctrls = [page.queue_locate_btn, page.queue_prune_btn, page.queue_clear_btn, page.queue_list]
            rects = []
            for w in ctrls:
                r = _rect_in(w, q_card)
                assert r.left() >= c_rect.left() - 2 and r.right() <= c_rect.right() + 2
                assert r.top() >= c_rect.top() - 2 and r.bottom() <= c_rect.bottom() + 2
                rects.append(r)
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    inter = rects[i].intersected(rects[j])
                    assert inter.isEmpty() or inter.width() <= 2 or inter.height() <= 2

        # AlbumDetailView horizontal margins >= 12px at both 940x620 and 680x540
        detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="11516",
            source_url="https://www.cnhires.com/album/11516.html",
            title="测试无损专辑",
            artist="测试歌手",
            release_info="2024",
            spec_badge="FLAC 24bit/96kHz",
            quality=AudioQuality(codec="FLAC", bit_depth=24, sample_rate=96000, bitrate=3000000),
            tracks=(HiResTrack(index=1, title="曲目一", duration_sec=200, spec="FLAC 24bit/96kHz"),),
            mirrors=(HiResNetdiskMirror(platform="quark", platform_label="夸克网盘", url="https://pan.quark.cn/s/s16test", access_code="abcd"),),
        )
        dv.set_detail(detail)
        for sz_w, sz_h in ((940, 620), (680, 540)):
            dv.resize(sz_w, sz_h)
            dv.show()
            app.processEvents()
            dm = dv.layout().contentsMargins()
            assert dm.left() >= 12 and dm.right() >= 12, f"AlbumDetailView margins < 12px at {sz_w}x{sz_h}: {dm}"
    finally:
        studio_theme.apply("obsidian", app=app)
        dv.shutdown()
        dv.close()
        dv.deleteLater()
        win.shutdown()
        win.close()
        win.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_s16_zero_hex_qss_and_tooltip_length_contract() -> None:
    """Zero hardcoded #hex literals and every setToolTip <= 20 non-whitespace chars in owned GUI modules."""
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for rel in ("cozone/gui/studio/page_music.py", "cozone/gui/studio/music_detail_view.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        hex_hits = [
            f"{rel}:{idx}: {line.strip()}"
            for idx, line in enumerate(src.splitlines(), 1)
            if hex_re.search(line) and not line.lstrip().startswith("#")
        ]
        assert not hex_hits, f"Hardcoded #hex literals found:\n" + "\n".join(hex_hits)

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
                assert len(compact) <= 20, f"{rel}:{node.lineno} tooltip exceeds 20 chars: {node.args[-1].value!r}"


def test_s16_b09_b10_b11_core_contracts_preserved(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify B09 generation cancel, B10 playlist idempotency, and B11 0-added receipt stay intact."""
    page, _fp, toasts, submissions = _make_isolated_music_page(
        app,
        tmp_path,
        monkeypatch,
        admit_fn=lambda *_a, **_kw: (0, 2, []),
    )
    try:
        # B09: generation cancel bumps both resolve and lyrics sequences
        seq_r0, seq_l0 = page._resolve_seq, page._lyrics_seq
        page._invalidate_active_playback_requests()
        assert page._resolve_seq > seq_r0 and page._lyrics_seq > seq_l0

        # B10: idempotent add_current_track_to_playlist keeps 1 record on repeated calls
        tr = PM._MusicQueueTrack(
            track_id="qq:901",
            title="幂等测试曲",
            artist="歌手",
            source="qq",
            free_track=FreeMusicTrack("qq:901", "qq", "901", "幂等测试曲", "歌手"),
        )
        page._queue = [tr]
        page._queue_index = 0
        page._update_now_playing_metadata(tr)
        assert page.add_current_track_to_playlist() is True
        assert page.add_current_track_to_playlist() is True
        assert len(page._library_store.list_favorites()) == 1

        # B11: 0-added scheduler receipt must NOT emit submitted
        toasts.clear()
        submissions.clear()
        rc = page._admit_audio_urls(["https://example.org/a.flac", "https://example.org/b.flac"], label="测试")
        assert rc.added == 0 and rc.duplicates == 2
        assert submissions == []
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()
