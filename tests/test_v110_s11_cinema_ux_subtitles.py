"""COZONE Studio v1.1.0 S11 offline verification suite:
- Keyless open subtitle multi-source search (`rest.opensubtitles.org`, `sub.wyzie.ru`, `podnapisi.net`),
  strict public HTTPS anti-SSRF + redirect guard, `<= 5 MB` streaming anti-bomb decompression,
  UTF-8/UTF-16/GB18030/Big5 encoding detection, atomic disk cache, and `shift_subtitle_cues` (`+-500ms`).
- Poster wall two-wave flicker-free streaming merge (`N条线路` in-place badge update, 0 modelReset,
  0 scroll position bounce, 0 orphan top-level windows).
- Poster card & Continue Watching strip resume badge (`第03集 · 已看 64%`) + 1-click widescreen player resume,
  auto subtitle match/mount + `+-500ms` timeline nudge, and 4K Blu-ray query handoff.
- Sources manager speed sort, `高速(<1s) / 可用 / 超时冷却` filters, `maccms_xml` atomic pack import/export,
  and 4-theme WCAG >= 4.5:1 contrast audit + offscreen screenshot export.
"""
from __future__ import annotations

import errno
import gzip
import io
import json
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QLabel, QProgressBar, QPushButton, QStyleOptionViewItem

from cozone.core.cinema_models import CinemaItem, CinemaSource, PlayEpisode, PlayRoute
from cozone.core.cinema_sources import CINEMA_PACK_SCHEMA, CinemaSourceStore
from cozone.core.cinema_subtitles import (
    MAX_SUBTITLE_DECOMPRESSED_BYTES,
    SubtitleCue,
    SubtitleTrack,
    decode_subtitle_bytes,
    download_online_subtitle,
    load_subtitle_file,
    parse_subtitle_text,
    save_subtitle_cache_atomic,
    scan_local_subtitles,
    search_online_subtitles,
    shift_subtitle_cues,
    validate_public_subtitle_url,
)
from cozone.core.settings import Settings
from cozone.gui.studio import cinema_poster_wall, cinema_sources_dialog, page_cinema
from cozone.gui.studio.cinema_poster_wall import (
    _CARD_H,
    _CARD_W,
    _wcag_contrast_ratio,
    format_poster_route_badge,
    format_resume_badge,
    resolve_poster_wall_palette,
)
from cozone.gui.studio.cinema_sources_dialog import (
    CinemaSourcesPanel,
    parse_source_pack_preserving_xml,
    resolve_sources_panel_palette,
)
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.theme import STUDIO_THEMES, TOKENS, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 5) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _wait_until(app: QApplication, predicate, *, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.015)
    app.processEvents()
    return bool(predicate())


@pytest.fixture(autouse=True)
def _isolated_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cozone.core import settings as settings_mod
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for d in (app_root, appdata, localappdata, home, temp):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    for mod in (page_cinema, cinema_sources_dialog):
        if hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)
    for mod_name in ("cozone.gui.studio.cinema_player", "cozone.gui.studio.cinema_player_window"):
        loaded_mod = sys.modules.get(mod_name)
        if loaded_mod is not None and hasattr(loaded_mod, "app_dir"):
            monkeypatch.setattr(loaded_mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeHttpResponse:
    def __init__(
        self,
        status_code: int,
        body: bytes,
        *,
        url: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = int(status_code)
        self._body = bytes(body)
        self.url = url
        self.headers = dict(headers or {})
        self.closed = False

    def iter_content(self, chunk_size: int = 16384):
        step = max(1, int(chunk_size))
        for offset in range(0, len(self._body), step):
            yield self._body[offset : offset + step]

    def close(self) -> None:
        self.closed = True


class _FakeSubtitleSession:
    """Deterministic offline requests.Session double for open subtitle search & download tests."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[str] = []
        self.closed = False

    def get(self, url: str, **kwargs) -> _FakeHttpResponse:
        self.calls.append(url)
        return self._handler(url, **kwargs)

    def close(self) -> None:
        self.closed = True


class _FakeMp(QObject):
    """Offline QMediaPlayer double for standalone widescreen resume & subtitle overlay verification."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 2_400_000
        self.sources: list[str] = []
        self._state = QMediaPlayer.PlaybackState.StoppedState

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))

    def duration(self) -> int:
        return self.dur

    def play(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)

    def setSource(self, qurl) -> None:  # noqa: N802
        self.sources.append(qurl.toString())

    def setPlaybackRate(self, _rate: float) -> None:  # noqa: N802
        return None

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _make_card_item(
    idx: int,
    *,
    title: str | None = None,
    route_start: int = 1,
    route_count: int = 1,
    quality: str = "1080P",
    year: str = "2026",
    category: str = "科幻",
) -> CinemaItem:
    film_title = title or f"星海远征{idx:02d}"
    key = f"s11_film_{idx:02d}|{year}"
    routes = tuple(
        PlayRoute(
            name=f"节点{r} · m3u8",
            source_id=f"vod_{r}",
            source_name=f"节点{r}",
            episodes=tuple(
                PlayEpisode(f"第{ep_i:02d}集", f"https://cdn{r}.example.org/f{idx}/ep{ep_i}.m3u8", ep_i - 1)
                for ep_i in range(1, 7)
            ),
            quality="4K" if (r == route_start + route_count - 1 and quality == "4K") else quality,
        )
        for r in range(route_start, route_start + route_count)
    )
    return CinemaItem(
        key=key,
        title=film_title,
        source_id=f"vod_{route_start}",
        source_name=f"节点{route_start}",
        vod_id=str(1000 + idx),
        poster_url=f"https://img.example.org/posters/s11_{idx:02d}.png",
        year=year,
        area="中国大陆",
        category=category,
        remarks="更新至第06集",
        routes=routes,
    )


def _seed_synthetic_poster(page: CinemaHubPage, url: str, c1: str, c2: str, tag: str) -> None:
    img = QImage(336, 464, QImage.Format_ARGB32)
    grad = QLinearGradient(0, 0, 336, 464)
    grad.setColorAt(0.0, QColor(c1))
    grad.setColorAt(1.0, QColor(c2))
    p = QPainter(img)
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing, True)
    p.fillRect(img.rect(), grad)
    p.setPen(QColor(255, 255, 255, 44))
    p.drawEllipse(36, 48, 260, 260)
    f = QFont("Segoe UI", 18, QFont.Bold)
    p.setFont(f)
    p.setPen(QColor("#f8fafc"))
    p.drawText(img.rect().adjusted(20, 40, -20, -40), Qt.AlignCenter | Qt.TextWordWrap, tag)
    p.end()
    cropped = cinema_poster_wall._scale_crop_qimage(img, 168, 232)
    page._poster_cache.put_image(url, cropped, dpr=1.0)


# ==============================================================================
# 1. Keyless Open Subtitles: Multi-Source Fallback, Anti-SSRF, <=5MB Bomb, Shift
# ==============================================================================


def test_keyless_open_subtitles_multisource_fallback_and_ssrf_guard() -> None:
    # Strict public HTTPS URL guard blocks private/loopback/link-local/non-HTTPS/credentials/numeric IPs
    assert validate_public_subtitle_url("https://dl.opensubtitles.org/en/download/subad/12345.gz")
    bad_urls = [
        "",
        "http://dl.opensubtitles.org/sub.srt",
        "file:///C:/Windows/win.ini",
        "https://localhost/sub.srt",
        "https://sub.local/test.srt",
        "https://127.0.0.1/sub.srt",
        "https://10.0.0.5/sub.srt",
        "https://172.20.1.9/sub.srt",
        "https://192.168.1.100/sub.srt",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/sub.srt",
        "https://[::ffff:127.0.0.1]/sub.srt",
        "https://2130706433/sub.srt",
        "https://0x7f000001/sub.srt",
        "https://admin:secret@dl.opensubtitles.org/sub.srt",
    ]
    for bad in bad_urls:
        with pytest.raises(ValueError):
            validate_public_subtitle_url(bad, require_https=True)

    # Case A: OpenSubtitles returns 1 valid public item + 1 SSRF item -> SSRF stripped, valid kept
    os_payload = json.dumps(
        [
            {
                "SubFileName": "Evil.Local.srt",
                "LanguageName": "Chinese",
                "SubFormat": "srt",
                "SubDownloadLink": "http://127.0.0.1:8080/evil.srt",
            },
            {
                "SubFileName": "Inception.2010.BluRay.chs.srt",
                "LanguageName": "Chinese",
                "SubFormat": "srt",
                "SubDownloadLink": "http://dl.opensubtitles.org/en/download/file/998877.gz",
            },
        ]
    ).encode("utf-8")

    sess_a = _FakeSubtitleSession(
        lambda url, **_kw: _FakeHttpResponse(200, os_payload, url=url)
        if "rest.opensubtitles.org" in url
        else _FakeHttpResponse(404, b"", url=url)
    )
    hits_a = search_online_subtitles("盗梦空间", language="zh", session=sess_a)
    assert len(hits_a) == 1
    assert hits_a[0].source == "opensubtitles"
    assert hits_a[0].download_url == "https://dl.opensubtitles.org/en/download/file/998877.gz"
    assert sess_a.closed is False  # caller-supplied session must not be closed

    # Case B: OpenSubtitles rate-limited (429) -> seamlessly falls back to Wyzie Open Subs (`sub.wyzie.ru`)
    wyzie_payload = json.dumps(
        [
            {
                "release": "Dune.Part.Two.2024.2160p.WEB-DL.zh",
                "display": "简体中文",
                "format": "ass",
                "url": "https://sub.wyzie.ru/dl/dune2-zh.ass",
            },
            {
                "release": "SSRF.Private.Sub",
                "display": "简体中文",
                "format": "srt",
                "url": "https://192.168.0.8/private.srt",
            },
        ]
    ).encode("utf-8")

    def _fallback_handler(url: str, **_kw) -> _FakeHttpResponse:
        if "rest.opensubtitles.org" in url:
            return _FakeHttpResponse(429, b"Too Many Requests", url=url)
        if "sub.wyzie.ru" in url:
            return _FakeHttpResponse(200, wyzie_payload, url=url)
        return _FakeHttpResponse(404, b"", url=url)

    sess_b = _FakeSubtitleSession(_fallback_handler)
    hits_b = search_online_subtitles("沙丘2", language="zh-CN", session=sess_b)
    assert len(hits_b) == 1
    assert hits_b[0].source == "wyzie"
    assert hits_b[0].format == "ass"
    assert hits_b[0].download_url == "https://sub.wyzie.ru/dl/dune2-zh.ass"

    # Case C: Redirect to loopback / metadata IP during download is strictly blocked
    redirect_sess = _FakeSubtitleSession(
        lambda url, **_kw: _FakeHttpResponse(
            302,
            b"",
            url=url,
            headers={"Location": "https://127.0.0.1:9000/internal.srt"},
        )
    )
    with pytest.raises(ValueError, match="Blocked"):
        download_online_subtitle("https://sub.wyzie.ru/dl/redirect.srt", session=redirect_sess)


def test_subtitle_5mb_bomb_encodings_atomic_cache_and_shift_500ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample_srt = (
        "1\n00:00:01,000 --> 00:00:03,000\n第一句台词\n\n"
        "2\n00:00:04,500 --> 00:00:07,000\n第二句台词\n"
    )
    # 1. Encoding auto-detection across UTF-8 BOM, UTF-16 LE, UTF-16 BE, GB18030, and Big5
    for enc_name, raw_bytes in (
        ("utf-8-sig", sample_srt.encode("utf-8-sig")),
        ("utf-16-le-bom", b"\xff\xfe" + sample_srt.encode("utf-16-le")),
        ("utf-16-be-bom", b"\xfe\xff" + sample_srt.encode("utf-16-be")),
        ("gb18030", sample_srt.encode("gb18030")),
    ):
        decoded = decode_subtitle_bytes(raw_bytes)
        parsed = parse_subtitle_text(decoded, fmt="srt")
        assert len(parsed) == 2, f"Failed decoding {enc_name}"
        assert parsed[0].text == "第一句台词"

    big5_srt = "1\n00:00:01,000 --> 00:00:03,000\n繁體字幕測試\n"
    assert parse_subtitle_text(decode_subtitle_bytes(big5_srt.encode("big5")), fmt="srt")[0].text == "繁體字幕測試"

    # 2. +-500ms shift_subtitle_cues & boundary clamping
    base_cues = [
        SubtitleCue(start_ms=300, end_ms=1200, text="Opening"),
        SubtitleCue(start_ms=2000, end_ms=4000, text="Main Dialogue"),
    ]
    plus_500 = shift_subtitle_cues(base_cues, 500)
    assert [(c.start_ms, c.end_ms) for c in plus_500] == [(800, 1700), (2500, 4500)]

    minus_500 = shift_subtitle_cues(base_cues, -500)
    assert [(c.start_ms, c.end_ms) for c in minus_500] == [(0, 700), (1500, 3500)]

    minus_1500 = shift_subtitle_cues(base_cues, -1500)
    assert [(c.start_ms, c.end_ms, c.text) for c in minus_1500] == [(500, 2500, "Main Dialogue")]

    track_shifted = SubtitleTrack(base_cues, source_name="demo.srt").shifted(500)
    assert track_shifted.cue_at(700) == ""
    assert track_shifted.cue_at(900) == "Opening"

    # 3. Streaming <= 5 MB anti-bomb decompression guard for both .gz and .zip
    assert MAX_SUBTITLE_DECOMPRESSED_BYTES == 5 * 1024 * 1024
    oversized_plain = b"1\n00:00:01,000 --> 00:00:02,000\n" + (b"A" * (5 * 1024 * 1024 + 64 * 1024))
    gz_bomb = gzip.compress(oversized_plain, compresslevel=9)
    assert len(gz_bomb) < 32 * 1024  # tiny compressed bomb (< 32 KB -> > 5 MB)

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.srt", oversized_plain)
    zip_bomb = zip_buf.getvalue()
    assert len(zip_bomb) < 32 * 1024

    bomb_sess = _FakeSubtitleSession(
        lambda url, **_kw: _FakeHttpResponse(200, gz_bomb if url.endswith(".gz") else zip_bomb, url=url)
    )
    with pytest.raises(ValueError, match="5 MB"):
        download_online_subtitle("https://dl.opensubtitles.org/en/download/sub/bomb.gz", session=bomb_sess)
    with pytest.raises(ValueError, match="5 MB"):
        download_online_subtitle("https://sub.wyzie.ru/dl/bomb.zip", session=bomb_sess)

    # 4. Valid GB18030 .gz download -> atomic UTF-8 cache persistence -> offline warm cache hit
    cache_dir = tmp_path / "sub_cache"
    valid_gz = gzip.compress(sample_srt.encode("gb18030"))
    dl_url = "https://dl.opensubtitles.org/en/download/file/valid_gbk.gz"
    ok_sess = _FakeSubtitleSession(lambda url, **_kw: _FakeHttpResponse(200, valid_gz, url=url))

    track = download_online_subtitle(dl_url, fmt="srt", source_name="Inception.chs.srt", session=ok_sess, cache_dir=cache_dir)
    assert len(track) == 2
    assert track.cue_at(1500) == "第一句台词"
    assert len(ok_sess.calls) == 1
    cached_files = list(cache_dir.glob("sub_*.srt"))
    assert len(cached_files) == 1
    assert list(cache_dir.glob("*.tmp")) == []

    # Warm cache hit must require 0 network calls
    offline_sess = _FakeSubtitleSession(lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("network must not run")))
    warm_track = download_online_subtitle(dl_url, source_name="Inception.chs.srt", session=offline_sess, cache_dir=cache_dir)
    assert len(warm_track) == 2
    assert warm_track.cue_at(5000) == "第二句台词"
    assert offline_sess.calls == []

    # ENOSPC during save_subtitle_cache_atomic preserves existing file & leaves 0 .tmp files
    orig_bytes = cached_files[0].read_bytes()
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "disk full")))
    with pytest.raises(OSError):
        save_subtitle_cache_atomic(cache_dir, dl_url, "1\n00:00:01,000 --> 00:00:02,000\noverwrite\n")
    monkeypatch.undo()
    assert cached_files[0].read_bytes() == orig_bytes
    assert list(cache_dir.glob("*.tmp")) == []

    # 5. Local sidecar subtitle scanner prioritizes Chinese sidecar matching video stem
    media_dir = tmp_path / "movies"
    (media_dir / "Subs").mkdir(parents=True)
    video_fp = media_dir / "Interstellar.2014.2160p.mp4"
    video_fp.write_bytes(b"\x00" * 32)
    en_sub = media_dir / "Interstellar.2014.2160p.eng.vtt"
    zh_sub = media_dir / "Subs" / "Interstellar.2014.2160p.zh-CN.srt"
    other_sub = media_dir / "Unrelated.Movie.srt"
    en_sub.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nHello\n", encoding="utf-8")
    zh_sub.write_text(sample_srt, encoding="utf-8")
    other_sub.write_text(sample_srt, encoding="utf-8")

    found_local = scan_local_subtitles(video_fp)
    assert found_local[0] == zh_sub
    assert en_sub in found_local
    assert other_sub not in found_local
    assert len(load_subtitle_file(found_local[0])) == 2


# ==============================================================================
# 2. Poster Wall Two-Wave Flicker-Free Merge, Scroll Stability & 0 Orphan Windows
# ==============================================================================


def test_poster_wall_two_wave_streaming_merge_scroll_stability_and_zero_orphans(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline_top = {id(w) for w in qapp.topLevelWidgets()}
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    page.grid_delegate._request_poster = lambda _u: None
    page.hero_banner._request_poster = lambda _u: None
    try:
        page.resize(1100, 620)
        page.show()
        _flush_qt(qapp)

        reset_spy: list[int] = []
        changed_rows: list[tuple[int, int]] = []
        page.grid_model.modelReset.connect(lambda: reset_spy.append(1))

        # Seed 12 skeletons, then stream Wave 1 (24 cards, each with 1 route)
        page._show_skeletons(12)
        reset_spy.clear()
        page.grid_model.dataChanged.connect(lambda tl, br, *_a: changed_rows.append((tl.row(), br.row())))

        wave1 = [_make_card_item(i, route_start=1, route_count=1, quality="1080P") for i in range(1, 25)]
        ins1, upd1 = page.apply_streaming_wave(wave1, final_wave=False)
        _flush_qt(qapp)

        assert ins1 == 24 and upd1 == 0
        assert reset_spy == [], "Wave 1 must fill skeletons + insert rows without beginResetModel()"
        assert page.grid_model.rowCount() == 24
        card0_w1 = page.grid_model.item_at(0)
        assert card0_w1 is not None
        assert len(card0_w1.routes) == 1
        assert format_poster_route_badge(card0_w1) == "1080P · 1条线路"

        # Scroll down mid-page and confirm scrollbar has real range
        sb = page._discover_scroll.verticalScrollBar()
        assert sb.maximum() > 260
        sb.setValue(240)
        _flush_qt(qapp)
        assert sb.value() == 240

        # Wave 2: 5 more routes (including 4K) arrive for cards 1..6 + 6 brand-new cards 25..30
        changed_rows.clear()
        wave2 = [
            _make_card_item(i, route_start=2, route_count=5, quality="4K") for i in range(1, 7)
        ] + [
            _make_card_item(i, route_start=1, route_count=2, quality="1080P") for i in range(25, 31)
        ]
        ins2, upd2 = page.apply_streaming_wave(wave2, final_wave=True)
        _flush_qt(qapp)

        assert ins2 == 6
        assert upd2 == 6
        assert reset_spy == [], "Wave 2 route merge must NEVER reset the model or tear down displayed cards"
        assert page.grid_model.rowCount() == 30
        assert sb.value() == 240, f"Scrollbar jumped from 240 to {sb.value()} during Wave 2 merge"

        card0_w2 = page.grid_model.item_at(0)
        assert card0_w2 is not None
        assert card0_w2.key == card0_w1.key
        assert len(card0_w2.routes) == 6
        assert format_poster_route_badge(card0_w2) == "4K · 6条线路"
        assert any(r0 <= 0 <= r1 for r0, r1 in changed_rows)
        assert "6 条线路" in page.hero_banner.eyebrow_lbl.text()

        # Stress dynamic layout rebuilds (Continue bar, vertical tabs, episode pills) -> 0 orphan top-level windows
        page._store.record_progress(
            card0_w2,
            route_name=card0_w2.routes[0].name,
            episode_index=2,
            episode_name="第03集",
            episode_url=card0_w2.routes[0].episodes[2].url,
            position_ms=900_000,
            duration_ms=1_500_000,
        )
        for _ in range(3):
            page._refresh_continue_bar()
            page._render_vertical_tabs()
            page._render_episode_buttons(card0_w2.routes[0], active_idx=2)
        _flush_qt(qapp)

        allowed_top = baseline_top | {id(page), id(page._player_win)}
        for child_attr in ("_osd", "_subtitle_overlay", "_scrub_bubble_popup"):
            child_obj = getattr(page.player, child_attr, None)
            if child_obj is not None:
                allowed_top.add(id(child_obj))

        orphan_tops = [
            w
            for w in qapp.topLevelWidgets()
            if id(w) not in allowed_top and w.parentWidget() is None and w.objectName() != "cinemaScrubBubblePopup"
        ]
        assert orphan_tops == [], f"Detected orphan top-level widgets: {orphan_tops}"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 3. Resume Badge (`第03集 · 已看 64%`), Widescreen Resume, Auto-Subtitles, 4K & PNGs
# ==============================================================================


def test_resume_badge_widescreen_click_auto_subtitle_sync_4k_and_screenshots(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert format_resume_badge("第03集", 1_536_000, 2_400_000) == ("第03集 · 已看 64%", 64)

    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    page.grid_delegate._request_poster = lambda _u: None
    page.hero_banner._request_poster = lambda _u: None
    mp = _FakeMp(parent=page.player)
    page.player._mp = mp
    monkeypatch.setattr(
        page.player._proxy,
        "register_stream",
        lambda *_a, **_kw: "http://127.0.0.1:49995/stream/s11/index.m3u8",
    )
    monkeypatch.setattr(page.player, "_refresh_media_info", lambda: None)
    monkeypatch.setattr(page_cinema, "verify_stream_url", lambda *_a, **_kw: True)

    try:
        studio_theme.apply("obsidian", app=qapp)
        page.resize(1240, 820)
        page.show()
        _flush_qt(qapp)

        # Build rich cards with multi-route badges & synthetic poster covers
        featured = _make_card_item(1, title="繁花", route_start=1, route_count=6, quality="4K", year="2024", category="剧集")
        cards = [
            featured,
            _make_card_item(2, title="沙丘2", route_start=1, route_count=5, quality="4K", year="2024", category="科幻"),
            _make_card_item(3, title="星际穿越", route_start=1, route_count=6, quality="4K", year="2014", category="科幻"),
            _make_card_item(4, title="奥本海默", route_start=1, route_count=4, quality="1080P", year="2023", category="剧情"),
            _make_card_item(5, title="三体", route_start=1, route_count=6, quality="4K", year="2023", category="科幻"),
            _make_card_item(6, title="漫长的季节", route_start=1, route_count=5, quality="1080P", year="2023", category="悬疑"),
        ]
        palette_pairs = [
            ("#1e293b", "#0f172a"),
            ("#312e81", "#090d16"),
            ("#14532d", "#052e16"),
            ("#7c2d12", "#1c1917"),
            ("#1e3a8a", "#0f172a"),
            ("#3f3f46", "#18181b"),
        ]
        for it, (c1, c2) in zip(cards, palette_pairs):
            _seed_synthetic_poster(page, it.poster_url, c1, c2, it.title)

        # Record 64% watch progress on Episode 3 of 繁花
        page._store.record_progress(
            featured,
            route_name=featured.routes[0].name,
            episode_index=2,
            episode_name="第03集",
            episode_url=featured.routes[0].episodes[2].url,
            position_ms=1_536_000,
            duration_ms=2_400_000,
        )
        page._refresh_continue_bar()
        page.apply_streaming_wave(cards, final_wave=True)
        _flush_qt(qapp)

        # Verify Continue Watching strip visibly displays "第03集 · 已看 64%" and 64% QProgressBar
        assert page._continue_bar.isVisible() is True
        prog_labels = [
            lbl.text()
            for lbl in page._continue_bar.findChildren(QLabel)
            if lbl.objectName() == "cinemaContinueProgressLbl"
        ]
        assert prog_labels == ["第03集 · 已看 64%"]
        bars = page._continue_bar.findChildren(QProgressBar)
        assert len(bars) == 1 and bars[0].value() == 64

        # Verify Poster Delegate resolves & paints "第03集 · 已看 64%" on the card
        assert page.grid_delegate._resolve_progress(featured) == ("第03集 · 已看 64%", 64)

        # Export Obsidian & Alabaster screenshots of the Cinema Poster Wall + Continue Watching strip
        screen_dir = Path(os.environ.get("COZONE_S11_SCREEN_DIR") or (tmp_path / "screens"))
        screen_dir.mkdir(parents=True, exist_ok=True)

        for th_name, out_name in (
            ("obsidian", "S11_cinema_obsidian.png"),
            ("alabaster", "S11_cinema_alabaster.png"),
        ):
            studio_theme.apply(th_name, app=qapp)
            page.grid_view.viewport().update()
            page.hero_banner.update()
            _flush_qt(qapp)
            pix = page.grab()
            assert not pix.isNull() and pix.width() >= 1000 and pix.height() >= 700
            out_fp = screen_dir / out_name
            assert pix.save(str(out_fp), "PNG") is True
            assert out_fp.is_file() and out_fp.stat().st_size > 10_000

        studio_theme.apply("obsidian", app=qapp)
        _flush_qt(qapp)

        # Clicking the watched poster card opens standalone widescreen CinemaPlayerWindow directly at 第03集 (64%)
        page._on_grid_clicked(page.grid_model.index(0, 0))
        assert _wait_until(qapp, lambda: page._player_win.isVisible() and len(mp.sources) >= 1)
        assert page._player_win.isVisible() is True
        assert page._cur_ep_idx == 2
        assert page._current_episode_obj() is not None
        assert page._current_episode_obj().name == "第03集"
        assert page.player._pending_seek_ms == 1_536_000

        # Auto keyless subtitle search & mount + +-500ms sync nudge via fake offline session
        srt_payload = gzip.compress(
            (
                "1\n00:00:01,000 --> 00:00:04,000\n宝总好久不见\n\n"
                "2\n00:25:35,000 --> 00:25:40,000\n黄河路见真章\n"
            ).encode("utf-8")
        )
        sub_json = json.dumps(
            [
                {
                    "SubFileName": "Blossoms.Shanghai.S01E03.chs.srt",
                    "LanguageName": "简体中文",
                    "SubFormat": "srt",
                    "SubDownloadLink": "https://dl.opensubtitles.org/en/download/file/blossoms_e03.gz",
                }
            ]
        ).encode("utf-8")
        fake_sub_sess = _FakeSubtitleSession(
            lambda url, **_kw: _FakeHttpResponse(
                200,
                sub_json if "rest.opensubtitles.org" in url else srt_payload,
                url=url,
            )
        )
        page._subtitle_session = fake_sub_sess
        assert page.auto_mount_subtitles_for_current(allow_in_tests=True) is True
        assert _wait_until(qapp, lambda: page.player._sub_track is not None and len(page.player._sub_track) == 2)
        assert page.player._sub_track.cue_at(1_536_000) == "黄河路见真章"

        # +-500ms subtitle offset sync controls
        assert page.nudge_subtitle_offset(500) == 500
        assert page.sub_offset_lbl.text() == "+0.5s"
        assert page.nudge_subtitle_offset(-1000) == -500
        assert page.sub_offset_lbl.text() == "-0.5s"
        assert page.nudge_subtitle_offset(500) == 0
        assert page.sub_offset_lbl.text() == "0.0s"

        # 4K Blu-ray linkage strips noisy tags before emitting search_4k_requested
        emitted_4k: list[str] = []
        page.search_4k_requested.connect(emitted_4k.append)
        noisy_item = _make_card_item(99, title="《星际穿越》未删减版 (2014)")
        page._emit_search_4k_for_item(noisy_item)
        page.search_4k_btn.click()
        assert emitted_4k == ["星际穿越", "繁花"]
    finally:
        studio_theme.apply(prev_theme, app=qapp)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. Sources Dialog: Speed Sort, Status Filters, maccms_xml Packs & 4-Theme WCAG
# ==============================================================================


def test_sources_dialog_speed_sort_filters_maccms_xml_pack_and_4theme_wcag(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_theme = studio_theme.preference or studio_theme.name
    seed_sources = [
        CinemaSource("s_slow", "慢速影视线", "maccms_json", "https://slow.example.org/api.php/provide/vod/", enabled=True),
        CinemaSource("s_timeout", "超时节点", "maccms_json", "https://dead.example.org/api.php/provide/vod/", enabled=True),
        CinemaSource("s_fast_xml", "量子XML快线", "maccms_xml", "https://xmlfast.example.org/api.php/provide/vod/at/xml/", enabled=True),
        CinemaSource("s_cached", "历史缓存线", "maccms_json", "https://cached.example.org/api.php/provide/vod/", enabled=True),
        CinemaSource("s_fast_json", "光速JSON线", "maccms_json", "https://fast.example.org/api.php/provide/vod/", enabled=True),
        CinemaSource("s_cooldown", "熔断冷却线", "maccms_json", "https://cool.example.org/api.php/provide/vod/", enabled=True),
    ]
    store = CinemaSourceStore(tmp_path / "app")
    store.save(seed_sources)
    (tmp_path / "app" / "cinema_health.json").write_text(
        json.dumps(
            {
                "s_cached": {"ewma_ms": 540.0, "ok_cnt": 4, "fail_cnt": 0, "updated_at": time.time()},
            }
        ),
        encoding="utf-8",
    )

    latencies = {
        "s_fast_xml": (True, 210, "XML 正常"),
        "s_fast_json": (True, 680, "JSON 正常"),
        "s_slow": (True, 1520, "可用偏慢"),
        "s_timeout": (False, 8000, "连接超时"),
    }
    monkeypatch.setattr(
        cinema_sources_dialog,
        "probe_cinema_source",
        lambda src, **_kw: latencies[src.id],
    )

    panel = CinemaSourcesPanel(None)
    try:
        panel.resize(960, 560)
        panel.show()
        _flush_qt(qapp)

        # Verify maccms_xml persisted & loaded cleanly
        by_id_init = {s.id: s for s in panel.current_sources()}
        assert by_id_init["s_fast_xml"].kind == "maccms_xml"

        # Probe 4 sources, leave s_cached as cached (540ms), mark s_cooldown in circuit-breaker cooldown
        for sid in ("s_slow", "s_timeout", "s_fast_xml", "s_fast_json"):
            panel._probe_one(sid)
        assert _wait_until(qapp, lambda: len(panel._probe_records) == 4)
        panel.mark_source_cooldown("s_cooldown", True)

        # 1. Speed sort: measured fastest (210ms -> 680ms -> 1520ms) -> cached (540ms) -> timeout/cooldown
        sorted_srcs = panel.sort_by_speed()
        sorted_ids = [s.id for s in sorted_srcs]
        assert sorted_ids[:4] == ["s_fast_xml", "s_fast_json", "s_slow", "s_cached"]
        assert set(sorted_ids[4:]) == {"s_timeout", "s_cooldown"}

        # 2. Filter pills: 高速(<1s) / 可用 / 超时冷却 / 全部状态
        panel.set_health_filter("fast")
        fast_names = [panel.table.item(r, 1).text() for r in range(panel.table.rowCount())]
        assert fast_names == ["量子XML快线", "光速JSON线", "历史缓存线"]

        panel.set_health_filter("available")
        avail_names = [panel.table.item(r, 1).text() for r in range(panel.table.rowCount())]
        assert avail_names == ["量子XML快线", "光速JSON线", "慢速影视线", "历史缓存线"]

        panel.set_health_filter("cooldown")
        cd_names = {panel.table.item(r, 1).text() for r in range(panel.table.rowCount())}
        assert cd_names == {"超时节点", "熔断冷却线"}

        panel.set_health_filter("all")
        assert panel.table.rowCount() == 6

        # 3. Import & atomic export of source packs containing maccms_xml (and rejecting SSRF entries)
        pack_in = json.dumps(
            {
                "schema": CINEMA_PACK_SCHEMA,
                "sources": [
                    {
                        "id": "vod_ffzy_xml",
                        "name": "非凡XML专线",
                        "kind": "maccms_xml",
                        "endpoint": "https://cj.ffzyapi.com/api.php/provide/vod/at/xml/?ac=list",
                        "enabled": True,
                    },
                    {
                        "id": "ssrf_bad",
                        "name": "内网非法源",
                        "kind": "maccms_xml",
                        "endpoint": "http://127.0.0.1:8888/api.xml",
                        "enabled": True,
                    },
                ],
            },
            ensure_ascii=False,
        )
        parsed_pack, pack_errs = parse_source_pack_preserving_xml(pack_in)
        assert len(parsed_pack) == 1 and parsed_pack[0].kind == "maccms_xml"
        assert len(pack_errs) == 1

        added_cnt = panel.import_pack_text(pack_in)
        assert added_cnt == 1
        assert any(s.id == "vod_ffzy_xml" and s.kind == "maccms_xml" for s in panel.current_sources())

        export_fp = tmp_path / "exported_s11_pack.json"
        panel.export_pack_to_path(export_fp)
        exported_doc = json.loads(export_fp.read_text(encoding="utf-8"))
        assert exported_doc["schema"] == CINEMA_PACK_SCHEMA
        xml_exported = [s for s in exported_doc["sources"] if s["kind"] == "maccms_xml"]
        assert {s["id"] for s in xml_exported} == {"s_fast_xml", "vod_ffzy_xml"}
        assert list(tmp_path.glob("*.tmp")) == []

        # ENOSPC during atomic pack export preserves previous valid file untouched
        before_text = export_fp.read_text(encoding="utf-8")
        monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "no space")))
        with pytest.raises(OSError):
            panel.export_pack_to_path(export_fp)
        monkeypatch.undo()
        assert export_fp.read_text(encoding="utf-8") == before_text
        assert list(tmp_path.glob("*.tmp")) == []

        # 4. Four-theme WCAG >= 4.5:1 contrast audit across Poster Wall & Sources Panel + tooltip <= 20 audit
        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            _flush_qt(qapp)

            s_pal = resolve_sources_panel_palette(th_name)
            for bg_key in ("bg", "surface", "card", "hover"):
                bg_col = s_pal[bg_key]
                for fg_key in ("text_fg", "muted_fg", "ok_fg", "warn_fg", "err_fg"):
                    ratio = _wcag_contrast_ratio(s_pal[fg_key], bg_col)
                    assert ratio >= 4.5, f"{th_name}: {fg_key} on {bg_key} contrast {ratio:.2f} < 4.5"

            # Verify live table items carry WCAG >= 4.5:1 foreground against theme surface/bg
            th_bg = QColor(TOKENS[th_name]["bg"])
            th_surface = QColor(TOKENS[th_name]["surface"])
            for r in range(panel.table.rowCount()):
                for c in (1, 2, 3, 4):
                    it_cell = panel.table.item(r, c)
                    assert it_cell is not None
                    fg_c = it_cell.foreground().color()
                    assert _wcag_contrast_ratio(fg_c, th_bg) >= 4.5
                    assert _wcag_contrast_ratio(fg_c, th_surface) >= 4.5
                    assert len(re.sub(r"\s+", "", it_cell.toolTip() or "")) <= 20

            pw_pal = resolve_poster_wall_palette(th_name)
            for poster_bg in (QColor("#000000"), QColor("#ffffff"), th_bg, th_surface):
                assert _wcag_contrast_ratio(pw_pal["badge_fg"], pw_pal["badge_bg"] if pw_pal["badge_bg"].alpha() == 255 else cinema_poster_wall._alpha_composite(pw_pal["badge_bg"], poster_bg)) >= 4.5
                assert _wcag_contrast_ratio(pw_pal["resume_fg"], cinema_poster_wall._alpha_composite(pw_pal["resume_bg"], poster_bg)) >= 4.5
                assert _wcag_contrast_ratio(pw_pal["progress_fill"], cinema_poster_wall._alpha_composite(pw_pal["progress_track_bg"], poster_bg)) >= 4.5

        for btn in panel.findChildren(QPushButton):
            assert len(re.sub(r"\s+", "", btn.toolTip() or "")) <= 20
    finally:
        studio_theme.apply(prev_theme, app=qapp)
        panel.shutdown()
        panel.close()
        panel.deleteLater()
        _flush_qt(qapp)


def test_s11_pure_utf8_lf_and_whitelist_encoding_guard() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "cozone" / "core" / "cinema_subtitles.py",
        repo_root / "cozone" / "gui" / "studio" / "cinema_poster_wall.py",
        repo_root / "cozone" / "gui" / "studio" / "page_cinema.py",
        repo_root / "cozone" / "gui" / "studio" / "cinema_sources_dialog.py",
        repo_root / "tests" / "test_v110_s11_cinema_ux_subtitles.py",
    ]
    for fp in targets:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fp}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {fp}"
        raw.decode("utf-8")
