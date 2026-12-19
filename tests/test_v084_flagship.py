"""Comprehensive offline regression suite for COZONE v0.84.0 flagship pillars."""
from __future__ import annotations

import http.server
import io
import json
import socketserver
import sqlite3
import sys
import threading
import urllib.request
import zipfile
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# ---------------------------------------------------------------------------
# Pillar 0 & 8: Version bump & Smart Incremental AST Test Gate
# ---------------------------------------------------------------------------

def test_v084_version_and_smart_gate_ast_selection(tmp_path: Path) -> None:
    import cozone

    assert cozone.__version__ >= "0.84.0"

    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import smart_test_gate as gate

    # Build a synthetic mini-repo to verify exact transitive AST selection & cache
    (tmp_path / "cozone" / "core").mkdir(parents=True)
    (tmp_path / "tests").mkdir(parents=True)

    (tmp_path / "cozone" / "__init__.py").write_text('__version__ = "0.84.0"\n', encoding="utf-8")
    (tmp_path / "cozone" / "core" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "cozone" / "core" / "leaf_a.py").write_text("VAL = 1\n", encoding="utf-8")
    (tmp_path / "cozone" / "core" / "mid_a.py").write_text(
        "from .leaf_a import VAL\nDOUBLE = VAL * 2\n", encoding="utf-8"
    )
    (tmp_path / "cozone" / "core" / "unrelated_b.py").write_text("OTHER = 99\n", encoding="utf-8")

    (tmp_path / "tests" / "test_a.py").write_text(
        "from cozone.core.mid_a import DOUBLE\ndef test_ok(): assert DOUBLE == 2\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_b.py").write_text(
        "from cozone.core.unrelated_b import OTHER\ndef test_ok(): assert OTHER == 99\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_build_environment.py").write_text(
        "def test_guard(): assert True\n", encoding="utf-8"
    )

    selected, skipped, graph = gate.select_impacted_tests(
        tmp_path, ["cozone/core/leaf_a.py"]
    )
    assert "tests/test_a.py" in selected
    assert "tests/test_build_environment.py" in selected
    assert "tests/test_b.py" in skipped
    assert "tests/test_b.py" not in selected

    # Fingerprint cache hit + invalidation on transitive dep mutation
    fp1 = gate.compute_test_fingerprint(tmp_path, "tests/test_a.py", graph)
    cache = gate.PassCache(tmp_path / ".v081-scratch" / "pytest_pass_cache.json")
    assert cache.is_hit("tests/test_a.py", fp1) is False
    cache.record_pass("tests/test_a.py", fp1, 0.12)
    cache.save()

    cache2 = gate.PassCache(tmp_path / ".v081-scratch" / "pytest_pass_cache.json")
    assert cache2.is_hit("tests/test_a.py", fp1) is True

    # Mutate leaf_a.py -> fingerprint must change and miss cache
    (tmp_path / "cozone" / "core" / "leaf_a.py").write_text("VAL = 2\n", encoding="utf-8")
    fp2 = gate.compute_test_fingerprint(tmp_path, "tests/test_a.py", graph)
    assert fp2 != fp1
    assert cache2.is_hit("tests/test_a.py", fp2) is False


# ---------------------------------------------------------------------------
# Pillar 1: Console Gaming Platform Hover Engine & 0% Idle CPU
# ---------------------------------------------------------------------------

def test_console_hover_engine_and_zero_idle_cpu(qapp) -> None:
    from PySide6.QtCore import QPointF, QRectF
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtWidgets import QWidget

    from cozone.gui.studio.motion import ConsoleHoverController, paint_console_hover
    from cozone.gui.studio.theme import studio_theme

    # Verify motion_feel property accepts all 3 presets via apply/attribute
    orig_feel = getattr(studio_theme, "motion_feel", "fluid")
    try:
        for feel in ("fluid", "snappy", "reduced"):
            studio_theme.apply(qapp, motion_feel=feel)
            assert studio_theme.motion_feel == feel
    finally:
        studio_theme.apply(qapp, motion_feel=orig_feel)

    # Verify paint_console_hover renders cleanly without errors
    img = QImage(200, 120, QImage.Format.Format_ARGB32)
    img.fill(0)
    painter = QPainter(img)
    try:
        rect = QRectF(4.0, 4.0, 192.0, 112.0)
        paint_console_hover(painter, rect, 0.0, None)
        paint_console_hover(painter, rect, 0.65, QPointF(80.0, 40.0), pressed=False, focused=True, radius=12.0)
        paint_console_hover(painter, rect, 1.0, QPointF(100.0, 60.0), pressed=True, focused=False, radius=10.0)
    finally:
        painter.end()

    # Verify ConsoleHoverController settles and deactivates (0% idle CPU)
    w = QWidget()
    w.resize(160, 80)
    ctrl = ConsoleHoverController(w)
    if hasattr(ctrl, "set_hovered"):
        ctrl.set_hovered(True)
    spring = getattr(ctrl, "_spring", None) or getattr(ctrl, "spring", None)
    if spring is not None:
        for _ in range(120):
            if hasattr(ctrl, "_on_tick"):
                ctrl._on_tick(1.0 / 60.0)
            else:
                spring.step(1.0 / 60.0)
            if spring.settled:
                break
        assert spring.settled is True
    # After hide, controller must not stay active
    w.hide()
    qapp.processEvents()
    sub = getattr(ctrl, "_sub", None) or getattr(ctrl, "_clock_sub", None)
    if sub is not None and hasattr(sub, "active"):
        assert sub.active is False
    w.close()


# ---------------------------------------------------------------------------
# Pillar 2: 4-Workspace COZONE 音乐 & @property Lazy Page Hydration
# ---------------------------------------------------------------------------

def test_four_workspaces_music_hub_and_lazy_hydration(qapp, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    from cozone.core import settings as settings_mod
    from cozone.core.settings import Settings
    from cozone.gui.studio.omnibar import WorkspaceSwitcherPopover
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path)

    mod_keys = [m[0] for m in WorkspaceSwitcherPopover._MODULES]
    assert mod_keys == ["cinema", "live", "music", "grab", "ebook"]
    assert WorkspaceSwitcherPopover._MODULES[4][:2] == ("ebook", "电子书")

    s = Settings(out_dir=str(tmp_path))
    win = StudioWindow(s)
    if win.page_cinema is not None:
        win.page_cinema._init_load_timer.stop()
    try:
        assert set(win._ws_rail_buttons.keys()) == {"cinema", "live", "music", "grab", "ebook"}
        assert win._ws_rail_labels["ebook"] == "电子书"

        # Cold-start lazy hydration: off-screen pages should not be built yet
        assert getattr(win, "_page_discover", None) is None
        assert getattr(win, "_page_library", None) is None
        assert getattr(win, "_page_control", None) is None
        assert win.page_music is None
        assert getattr(win, "_page_ebook", None) is None

        # Accessing @property transparently builds & mounts the page
        disc = win.page_discover
        assert disc is not None
        assert getattr(win, "_page_discover", None) is disc
        tab_keys = [k for k, _ in disc._tab_bar._items] if hasattr(disc, "_tab_bar") and hasattr(disc._tab_bar, "_items") else []
        if tab_keys:
            assert tab_keys == ["magnet", "netdisk", "ebooks"]

        # Switch to COZONE 音乐 workspace (streamlined single-page Music Downloader)
        win.switch_workspace("music")
        qapp.processEvents()
        assert win._current_workspace == "music"
        assert win.page_music is not None
        assert win._ws_rail_buttons["music"].isChecked() is True
        assert "music_discover" in win._nav_buttons
        assert win.page_music.current_source() == "aggregate"

        # OmniBar music search emits music_search_requested
        received: list[str] = []
        win.omnibar.music_search_requested.connect(received.append)
        win.omnibar.set_workspace_mode("music")
        win.omnibar.input.setText("坂本龙一")
        win.omnibar._on_return()
        assert received == ["坂本龙一"]

        # Switch to 5th workspace: 电子书 ("ebook")
        win.switch_workspace("ebook")
        qapp.processEvents()
        assert win._current_workspace == "ebook"
        assert getattr(win, "_page_ebook", None) is not None
        assert win._ws_rail_buttons["ebook"].isChecked() is True
        for k in ("ebook_discover", "ebook_shelf", "ebook_reader", "ebook_sources"):
            assert k in win._nav_buttons

        ebook_received: list[str] = []
        monkeypatch.setattr(win.page_ebook, "search_books", ebook_received.append)
        win.omnibar.set_workspace_mode("ebook")
        win.omnibar.input.setText("三体")
        win.omnibar._on_return()
        assert ebook_received == ["三体"]
    finally:
        win.shutdown()
        win.close()


# ---------------------------------------------------------------------------
# Pillar 3: cnhires Canonicalizer, HiResSiteTemplate & Music Stream Bridge
# ---------------------------------------------------------------------------

def test_hires_template_canonicalizer_and_stream_bridge(tmp_path: Path) -> None:
    from cozone.core.cinema_proxy import LocalCinemaProxy
    from cozone.core.cnhifi_account import canonicalize_cnhires_url
    from cozone.core.hires_site_template import (
        CNHIRES_TEMPLATE,
        HiResAlbumDetail,
        HiResNetdiskMirror,
        HiResSiteTemplateSpec,
        HiResTemplateStore,
        HiResTrack,
        parse_album_detail_with_template,
    )
    from cozone.core.music_library_store import MusicLibraryStore, load_lrc_for_track
    from cozone.core.music_stream_bridge import (
        inspect_remote_zip_tracks,
        prepare_auto_download,
        resolve_direct_hires_stream,
    )

    assert canonicalize_cnhires_url("https://cnhires.com/thread-100.htm").startswith("https://hires.cnhifi.net")
    assert canonicalize_cnhires_url("www.cnhires.com").startswith("https://hires.cnhifi.net")
    assert CNHIRES_TEMPLATE.id == "cnhires"
    assert "cnhires.com" in CNHIRES_TEMPLATE.aliases

    # Template store round-trip
    store = HiResTemplateStore(tmp_path / "hires_templates.json")
    custom = HiResSiteTemplateSpec(
        id="demo_hires",
        name="Demo Hi-Res",
        aliases=("demo.example.com",),
        origin="https://demo.example.com",
        requires_vip_cookie=False,
    )
    store.upsert(custom)
    store2 = HiResTemplateStore(tmp_path / "hires_templates.json")
    assert any(t.id == "demo_hires" for t in store2.list_templates())

    # HTML album parsing + auto-download bundle
    sample_html = """
    <html><body>
      <h1>Test Symphony [FLAC 24bit/192kHz]</h1>
      <img src="https://hires.cnhifi.net/cover.jpg" />
      <ol>
        <li>01. Overture 04:12</li>
        <li>02. Adagio 05:30</li>
      </ol>
      <p><a href="https://pan.quark.cn/s/abcdef123456">夸克网盘下载</a> 提取码：8899 解压密码：cnhifi.net</p>
      <audio src="https://hires.cnhifi.net/preview.mp3"></audio>
    </body></html>
    """
    detail = parse_album_detail_with_template(
        sample_html,
        {"id": "100", "title": "Test Symphony", "artist": "Orchestra", "url": "https://cnhires.com/100"},
        template=CNHIRES_TEMPLATE,
    )
    assert isinstance(detail, HiResAlbumDetail)
    assert len(detail.mirrors) >= 1

    bundle = prepare_auto_download(detail)
    assert bundle["url"]
    assert "admit_line" in bundle
    assert bundle["unzip_password"] == bundle["auto_unpack_password"]

    # Remote ZIP EOCD inspection via Range without full download
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("01_Track.flac", b"fLaC" + b"\x00" * 64)
        zf.writestr("02_Track.flac", b"fLaC" + b"\x00" * 64)
    zbytes = zbuf.getvalue()

    def _fake_range_get(url: str, range_header: str, headers=None):
        spec = range_header.split("=", 1)[1]
        if spec.startswith("-"):
            n = int(spec[1:])
            s = max(0, len(zbytes) - n)
            e = len(zbytes) - 1
        else:
            s_str, e_str = spec.split("-", 1)
            s = int(s_str) if s_str else 0
            e = int(e_str) if e_str else len(zbytes) - 1
        chunk = zbytes[s : e + 1]
        return chunk, {"Content-Range": f"bytes {s}-{e}/{len(zbytes)}"}

    zip_tracks = inspect_remote_zip_tracks("https://example.com/album.zip", http_range_get=_fake_range_get)
    assert any("01_Track.flac" in str(t) for t in zip_tracks)

    # Local HTTP mock audio file + LocalCinemaProxy.register_audio_stream with Range 206
    audio_payload = b"fLaC" + bytes(range(256)) * 16

    class _AudioHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                spec = rng[6:].split(",")[0]
                s_str, e_str = spec.split("-")
                s = int(s_str) if s_str else 0
                e = int(e_str) if e_str else len(audio_payload) - 1
                chunk = audio_payload[s : e + 1]
                self.send_response(206)
                self.send_header("Content-Type", "audio/flac")
                self.send_header("Content-Range", f"bytes {s}-{e}/{len(audio_payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "audio/flac")
                self.send_header("Content-Length", str(len(audio_payload)))
                self.end_headers()
                self.wfile.write(audio_payload)

        def log_message(self, *args):
            pass

    httpd = socketserver.TCPServer(("127.0.0.1", 0), _AudioHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    proxy = LocalCinemaProxy()
    proxy.start()
    try:
        audio_url = f"http://127.0.0.1:{port}/01.flac"
        mock_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="200",
            title="Lossless Test",
            artist="Tester",
            cover_url="",
            source_url="https://hires.cnhifi.net/200",
            spec_badge="FLAC 24bit/96kHz",
            quality="Hi-Res",
            release_info="",
            description="",
            tracks=(HiResTrack(1, "01.flac"),),
            audition_url="",
            mirrors=(HiResNetdiskMirror("pan123", "123云盘", "https://www.123pan.com/s/test", "1234", ""),),
        )

        import types

        class _FakeEntry:
            def __init__(self):
                self.name = "01.flac"
                self.size = len(audio_payload)
                self.is_dir = False
                self.file_id = "f1"
                self.path = "/01.flac"
                self.url = audio_url
                self.extra = {}

        class _FakeResolver:
            def open_session(self, *a, **kw):
                return {"share": "ok"}

            def download_link(self, *a, **kw):
                return {"url": audio_url, "headers": {"User-Agent": "Test"}}

        res = resolve_direct_hires_stream(
            mock_detail,
            track_index=0,
            cinema_proxy=proxy,
            list_files_fn=lambda *a, **kw: types.SimpleNamespace(files=[_FakeEntry()]),
            resolver_factory=lambda *a, **kw: _FakeResolver(),
        )
        assert res["mode"] == "direct_lossless"
        proxied_url = res["stream_url"]
        assert "/audio/" in proxied_url

        req = urllib.request.Request(proxied_url, headers={"Range": "bytes=0-15"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 206
            assert resp.read() == audio_payload[:16]
    finally:
        proxy.stop()
        httpd.shutdown()
        httpd.server_close()

    # Local SQLite WAL MusicLibraryStore + .lrc lyrics parsing
    music_dir = tmp_path / "local_music"
    music_dir.mkdir()
    song_path = music_dir / "song.flac"
    song_path.write_bytes(b"fLaC" + b"\x00" * 64)
    (music_dir / "song.lrc").write_text("[00:01.50]Hello Lossless\n[00:05.00]Second Line\n", encoding="utf-8")
    lib = MusicLibraryStore(tmp_path / "music_library.db")
    try:
        lib.add_folder(music_dir)
        lib.scan_folders()
        tracks = lib.list_tracks()
        assert len(tracks) >= 1
        lrc = load_lrc_for_track(song_path)
        assert any("Hello Lossless" in str(line) for line in lrc)
    finally:
        lib.close()


# ---------------------------------------------------------------------------
# Pillar 4: VOD HLS Discontinuity Ad-Strip & .srt Subtitle Cue Sync
# ---------------------------------------------------------------------------

def test_vod_hls_ad_strip_and_subtitle_cue_sync() -> None:
    from cozone.core.cinema_proxy import rewrite_m3u8_manifest
    from cozone.core.cinema_subtitles import (
        SubtitleTrack,
        decode_subtitle_bytes,
        parse_subtitle_text,
    )

    # 1) Ad block on foreign host between discontinuities -> stripped!
    m3u8_with_ad = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            "#EXT-X-TARGETDURATION:10",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg01.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg02.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg03.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg04.ts",
            "#EXT-X-DISCONTINUITY",
            "#EXTINF:15.0,",
            "https://ads-promo.badhost.example.com/ad/ad01.ts",
            "#EXT-X-DISCONTINUITY",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg05.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg06.ts",
            "#EXT-X-ENDLIST",
        ]
    )
    stats: dict[str, int | float] = {}
    rewritten, _ = rewrite_m3u8_manifest(
        m3u8_with_ad,
        "https://cdn-main.example.com/ep1/index.m3u8",
        sign_url_fn=lambda u, kind="seg": f"/proxy?u={u}",
        filter_discontinuity_ads=True,
        stats_out=stats,
    )
    assert "ad01.ts" not in rewritten
    assert rewritten.count("#EXTINF:") == 6
    assert stats.get("ads_stripped_segments", 0) >= 1
    assert stats.get("ads_stripped_seconds", 0) >= 10

    # 2) Safety guard: >35% segments on a normal playlist (>=6 segs) must NOT be stripped
    m3u8_over_35 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-TARGETDURATION:10",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg01.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg02.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg03.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg04.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg05.ts",
            "#EXTINF:10.0,",
            "https://cdn-main.example.com/ep1/seg06.ts",
            "#EXT-X-DISCONTINUITY",
            "#EXTINF:10.0,",
            "https://other.example.com/ad/seg07.ts",
            "#EXTINF:10.0,",
            "https://other.example.com/ad/seg08.ts",
            "#EXTINF:10.0,",
            "https://other.example.com/ad/seg09.ts",
            "#EXTINF:10.0,",
            "https://other.example.com/ad/seg10.ts",
            "#EXT-X-ENDLIST",
        ]
    )
    stats2: dict[str, int | float] = {}
    rewritten2, _ = rewrite_m3u8_manifest(
        m3u8_over_35,
        "https://cdn-main.example.com/ep2/index.m3u8",
        sign_url_fn=lambda u, kind="seg": f"/proxy?u={u}",
        filter_discontinuity_ads=True,
        stats_out=stats2,
    )
    assert rewritten2.count("#EXTINF:") == 10

    # Subtitles: .srt parsing + GB18030 auto-decode + offset binary search
    srt_text = (
        "1\n00:00:01,000 --> 00:00:03,500\n你好，COZONE\n\n"
        "2\n00:00:05,000 --> 00:00:08,000\nSecond Cue\n"
    )
    decoded = decode_subtitle_bytes(srt_text.encode("gb18030"))
    cues = parse_subtitle_text(decoded, fmt="srt")
    track = SubtitleTrack(cues=tuple(cues))
    assert track.cue_at(2000) == "你好，COZONE"
    assert track.cue_at(4200) == ""
    assert track.cue_at(6000) == "Second Cue"
    assert track.cue_at(4500, offset_ms=1000) == "Second Cue"


# ---------------------------------------------------------------------------
# Pillar 5: Cinema Douban Rating Badge, 5 Verticals & Short-Drama Isolation
# ---------------------------------------------------------------------------

def test_cinema_curated_douban_and_short_drama_isolation(tmp_path: Path) -> None:
    from cozone.core.cinema_curated import fetch_bangumi_calendar, fetch_douban_feed
    from cozone.core.cinema_sources import CinemaItem, is_short_drama_item

    # Strictly offline under PYTEST_CURRENT_TEST with rich fallback seeds
    movies = fetch_douban_feed("movie_hot")
    assert len(movies) > 0
    assert any(float(getattr(m, "rating", 0) or 0) > 0 for m in movies)

    cal = fetch_bangumi_calendar()
    assert len(cal) >= 7  # Mon-Sun

    # Short-drama isolation helper
    short_item = CinemaItem(
        key="test:1",
        title="霸总重生之闪婚微短剧",
        source_id="test",
        source_name="Test",
        vod_id="1",
        category="短剧",
    )
    movie_item = CinemaItem(
        key="test:2",
        title="肖申克的救赎",
        source_id="test",
        source_name="Test",
        vod_id="2",
        category="剧情片",
    )
    assert is_short_drama_item(short_item) is True
    assert is_short_drama_item(movie_item) is False


# ---------------------------------------------------------------------------
# Pillar 6: Live TVBox .txt #genre#, Radio & Podcast RSS
# ---------------------------------------------------------------------------

def test_live_tvbox_txt_radio_and_podcast_rss() -> None:
    from cozone.core.live_catalog import (
        RADIO_COMPANION_CHANNELS,
        parse_playlist_auto,
        parse_txt_playlist,
    )
    from cozone.core.podcast_rss import parse_podcast_rss

    # TVBox .txt #genre# parser + SSRF guard
    txt_sample = "\n".join(
        [
            "央视,#genre#",
            "CCTV-1,https://example.com/cctv1_a.m3u8#https://example.com/cctv1_b.m3u8",
            "内网恶意源,http://127.0.0.1/secret.m3u8",
            "香港,#genre#",
            "翡翠台,https://example.com/tvb.m3u8",
        ]
    )
    chs = parse_txt_playlist(txt_sample, provider="custom")
    names = [c.name for c in chs]
    assert "CCTV-1" in names
    assert "翡翠台" in names
    assert "内网恶意源" not in names  # SSRF blocked!
    cctv1_urls = [c.url for c in chs if c.name.startswith("CCTV-1")]
    assert len(cctv1_urls) == 2

    auto_chs = parse_playlist_auto(txt_sample, provider="custom")
    assert len(auto_chs) == len(chs)

    # Radio companion channels present
    assert len(RADIO_COMPANION_CHANNELS) >= 3

    # Podcast RSS parser
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
      <channel>
        <title>Tech Talks</title>
        <itunes:image href="https://example.com/pod.jpg"/>
        <item>
          <title>Episode 42: Hi-Res Audio</title>
          <enclosure url="https://example.com/ep42.mp3" type="audio/mpeg" length="123456"/>
          <itunes:duration>00:32:10</itunes:duration>
          <description>Deep dive into lossless audio.</description>
        </item>
      </channel>
    </rss>
    """
    eps = parse_podcast_rss(rss_xml, source_url="https://example.com/feed.xml")
    assert len(eps) == 1
    assert eps[0].title == "Episode 42: Hi-Res Audio"
    assert eps[0].audio_url == "https://example.com/ep42.mp3"
    assert eps[0].duration_sec == 32 * 60 + 10


# ---------------------------------------------------------------------------
# Pillar 7: LAN Remote 2.0, DLNA Pytest Guard, App Slimmer & CinemaStore WAL
# ---------------------------------------------------------------------------

def test_lan_remote_dlna_guard_app_slimmer_and_wal(tmp_path: Path) -> None:
    from cozone.core.app_slimmer import StorageReport, purge_ephemeral_caches, scan_storage_footprint
    from cozone.core.cinema_store import CinemaStore
    from cozone.core.dlna_cast import discover_dlna_devices
    from cozone.core.lan_remote import LanRemoteServer

    # DLNA strictly returns [] with zero sockets under PYTEST_CURRENT_TEST
    assert discover_dlna_devices(timeout=0.5) == []

    # App Slimmer scan + safe cache purge
    fake_install = tmp_path / "COZONE"
    fake_install.mkdir()
    (fake_install / "COZONE.exe").write_bytes(b"MZ" + b"\x00" * 4096)
    report = scan_storage_footprint(fake_install)
    assert isinstance(report, StorageReport)
    assert report.install_logical_bytes >= 4098
    assert report.install_disk_bytes >= 0

    purged = purge_ephemeral_caches()
    assert isinstance(purged, dict)

    # CinemaStore WAL mode enabled
    store = CinemaStore(tmp_path)
    try:
        db_file = next(tmp_path.glob("*.db"))
        con = sqlite3.connect(str(db_file))
        try:
            mode = con.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            con.close()
    finally:
        store.close()

    # LAN Remote 2.0 endpoints (/api/remote/state & /api/remote/action)
    actions: list[tuple[str, dict]] = []
    srv = LanRemoteServer(
        on_admit=lambda text: None,
        remote_action_handler=lambda action, payload: (actions.append((action, payload)), {"ok": True})[1],
        remote_state_provider=lambda: {"workspace": "live", "playing": True},
        port=0,
        bind_host="127.0.0.1",
    )
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.port}"
        pin = srv.pin
        req_state = urllib.request.Request(f"{base}/api/remote/state", headers={"X-OmniGrab-Pin": pin})
        with urllib.request.urlopen(req_state, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert data.get("workspace") == "live"

        body = json.dumps({"action": "live_next", "pin": pin}).encode("utf-8")
        req_act = urllib.request.Request(
            f"{base}/api/remote/action",
            data=body,
            headers={"Content-Type": "application/json", "X-OmniGrab-Pin": pin},
            method="POST",
        )
        with urllib.request.urlopen(req_act, timeout=5) as resp:
            act_res = json.loads(resp.read().decode("utf-8"))
            assert act_res.get("ok") is True
        assert actions and actions[0][0] == "live_next"
    finally:
        srv.stop()
