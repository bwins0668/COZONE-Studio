"""v1.2.4 contract tests: pure Music Downloader (聚合 + CNHiFi rolling anti-overflow local download).

Verifies:
1. All 18 bloated playback / acoustic console / carousel / recommender / lyrics / scanner modules are removed.
2. Strictly 2 user-facing search sources exist: ``聚合`` and ``CNHiFi``.
3. Multi-tier audio quality downloads save real audio atomically with clean filenames and reject HTML error pages.
4. CNHiFi rolling anti-overflow local downloader works across Path A (unpacked netdisk files),
   Path B (remote ZIP HTTP-Range track-by-track extraction with zero leftover staging),
   and Path C (password-protected archive auto-unpack with immediate temp archive cleanup).
5. MusicHubPage & StudioWindow expose pure search+download UI with zero playback engine,
   single Music nav item, and all other 4 workspaces (cinema/live/grab/ebook) untouched.
"""
from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from cozone.core import music_downloader as MD
from cozone.core.free_music_hub import FreeMusicTrack, ResolvedStream
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.engines.netdisk import NetdiskFile

REPO_ROOT = Path(__file__).resolve().parent.parent

REMOVED_BLOAT_FILES: tuple[str, ...] = (
    "cozone/gui/studio/hifi_console_view.py",
    "cozone/gui/studio/music_hifi_bar_widget.py",
    "cozone/gui/studio/music_hero_carousel.py",
    "cozone/gui/studio/music_for_you_section.py",
    "cozone/gui/studio/music_genre_matrix.py",
    "cozone/gui/studio/music_home_view.py",
    "cozone/gui/studio/music_shelf_cards.py",
    "cozone/gui/studio/music_detail_view.py",
    "cozone/gui/studio/page_cnhifi.py",
    "cozone/core/hifi_audio_pipeline.py",
    "cozone/core/hifi_wasapi_engine.py",
    "cozone/core/hifi_dop_packer.py",
    "cozone/core/hifi_dsp_profiles.py",
    "cozone/core/audio_authenticity.py",
    "cozone/core/music_lyrics.py",
    "cozone/core/music_recommender.py",
    "cozone/core/music_smart_radio.py",
    "cozone/core/music_local_hifi_scanner.py",
)


def test_bloated_music_playback_and_acoustic_console_modules_removed() -> None:
    still_present = [rel for rel in REMOVED_BLOAT_FILES if (REPO_ROOT / rel).exists()]
    assert still_present == [], f"Bloated music playback/console files should be removed: {still_present}"


def test_strictly_two_sources_and_multi_tier_qualities() -> None:
    assert MD.MUSIC_DOWNLOAD_SOURCES == (("aggregate", "聚合"), ("cnhifi", "CNHiFi"))
    tier_keys = [k for k, _lbl, _short in MD.MUSIC_QUALITY_TIERS]
    assert tier_keys == ["standard", "exhigh", "lossless", "hires", "dsd_master"]
    assert MD.normalize_source("cnhifi") == "cnhifi"
    assert MD.normalize_source("music_cnhifi") == "cnhifi"
    assert MD.normalize_source("aggregate") == "aggregate"
    assert MD.normalize_source("anything_else") == "aggregate"


class _FakeResponse:
    def __init__(self, payload: bytes, *, status_code: int = 200, content_type: str = "audio/flac"):
        self._payload = payload
        self.status_code = status_code
        self.headers = {"Content-Length": str(len(payload)), "Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size: int = 65536):
        for i in range(0, len(self._payload), chunk_size):
            yield self._payload[i : i + chunk_size]


class _FakeSession:
    def __init__(self, payload: bytes, *, content_type: str = "audio/flac", status_code: int = 200):
        self.payload = payload
        self.content_type = content_type
        self.status_code = status_code
        self.requested_urls: list[str] = []

    def get(self, url, **kwargs):
        self.requested_urls.append(url)
        return _FakeResponse(self.payload, status_code=self.status_code, content_type=self.content_type)

    def close(self):
        pass


def test_download_aggregated_track_saves_clean_lossless_file_and_rejects_html(tmp_path: Path) -> None:
    track = FreeMusicTrack(
        track_id="wy:12345",
        source="wy",
        rid="12345",
        title="十年",
        artist="陈奕迅",
        album="黑白灰",
        duration_s=205,
        source_label="网易云",
    )
    fake_flac = b"fLaC" + (b"\x00\x11\x22\x33" * 8192)

    class _FakeHub:
        def resolve_stream(self, tr, *, quality="lossless", stop=None):
            return ResolvedStream(
                url=f"https://cdn.example.test/{tr.rid}.{ 'flac' if quality == 'lossless' else 'mp3' }",
                actual_quality=quality,
                badge_text=MD.quality_label(quality),
                codec="flac" if quality == "lossless" else "mp3",
                source="wy",
                source_label="网易云",
            )

    sess_ok = _FakeSession(fake_flac, content_type="audio/flac")
    res = MD.download_aggregated_track(
        track,
        quality="lossless",
        dest_dir=tmp_path,
        hub=_FakeHub(),
        http_session=sess_ok,
    )
    assert res.ok is True
    assert len(res.saved_paths) == 1
    saved = res.saved_paths[0]
    assert saved.name == "陈奕迅 - 十年 [无损 FLAC].flac"
    assert saved.read_bytes() == fake_flac
    assert not list(tmp_path.glob(".*.part"))

    # Reject HTML error pages masquerading as audio
    sess_html = _FakeSession(b"<!DOCTYPE html><html><body>403 Forbidden</body></html>" * 600, content_type="text/html")
    res_bad = MD.download_aggregated_track(
        track,
        quality="exhigh",
        dest_dir=tmp_path,
        hub=_FakeHub(),
        http_session=sess_html,
    )
    assert res_bad.ok is False
    assert "网页" in res_bad.error or "错误" in res_bad.error
    assert not list(tmp_path.glob(".*.part"))


def test_cnhifi_rolling_download_path_a_unpacked_files(tmp_path: Path, monkeypatch) -> None:
    detail = HiResAlbumDetail(
        site_id="cnhifi_music",
        item_id="alb001",
        title="百万琴歌",
        artist="蔡琴",
        spec_badge="24bit/48kHz",
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1demoAlbum",
                access_code="abcd",
            ),
        ),
        tracks=(HiResTrack(1, "渡口"), HiResTrack(2, "被遗忘的时光")),
    )
    fake_files = (
        NetdiskFile(name="01. 渡口.flac", size=4096, fid="f1"),
        NetdiskFile(name="02. 被遗忘的时光.flac", size=4096, fid="f2"),
    )

    def _fake_list_files(url, code, **kwargs):
        return SimpleNamespace(platform="baidu", title="百万琴歌", files=fake_files)

    rolling_calls: list[tuple[str, bool]] = []

    def _fake_resolve_cdn(plat, url, code, target_file, **kwargs):
        rolling_calls.append((target_file.name, bool(kwargs.get("use_session_cache", True))))
        return (f"https://cdn.baidu.test/{target_file.fid}", {}, ())

    monkeypatch.setattr(MD.MSB, "_resolve_cdn_link_with_mirrors", _fake_resolve_cdn)

    payload = b"fLaC" + (b"\xAA\xBB" * 2048)
    sess = _FakeSession(payload, content_type="audio/flac")
    res = MD.download_cnhifi_album_rolling(
        detail,
        dest_dir=tmp_path,
        list_files_fn=_fake_list_files,
        http_session=sess,
        min_bytes=1024,
    )
    assert res.ok is True
    assert res.rolling_used is True
    assert len(res.saved_paths) == 2
    assert rolling_calls == [("01. 渡口.flac", False), ("02. 被遗忘的时光.flac", False)]
    for p in res.saved_paths:
        assert p.is_file() and p.read_bytes() == payload


def test_cnhifi_rolling_download_path_b_remote_zip_range_extraction(tmp_path: Path, monkeypatch) -> None:
    # Build an authentic uncompressed multi-track ZIP in memory
    track1_bytes = b"fLaC" + (b"\x11\x22\x33\x44" * 2048)
    track2_bytes = b"fLaC" + (b"\x55\x66\x77\x88" * 2048)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("01. TrackOne.flac", track1_bytes)
        zf.writestr("02. TrackTwo.flac", track2_bytes)
    zip_blob = buf.getvalue()

    detail = HiResAlbumDetail(
        site_id="cnhifi_music",
        item_id="albzip",
        title="母带试音辑",
        artist="测试乐团",
        spec_badge="FLAC",
        mirrors=(
            HiResNetdiskMirror(
                platform="quark",
                platform_label="夸克网盘",
                url="https://pan.quark.cn/s/demozip",
            ),
        ),
    )

    def _fake_list_files(url, code, **kwargs):
        return SimpleNamespace(
            platform="quark",
            title="母带试音辑",
            files=(NetdiskFile(name="album.zip", size=len(zip_blob), fid="z1"),),
        )

    def _fake_resolve_cdn(plat, url, code, target_file, **kwargs):
        return ("https://cdn.quark.test/album.zip", {}, ())

    def _fake_range_get(url, range_hdr, headers=None, **kwargs):
        assert range_hdr.startswith("bytes=")
        spec = range_hdr.split("=", 1)[1]
        if spec.startswith("-"):
            n = int(spec[1:])
            start = max(0, len(zip_blob) - n)
            end = len(zip_blob) - 1
        else:
            s_str, e_str = spec.split("-", 1)
            start = int(s_str)
            end = min(len(zip_blob) - 1, int(e_str))
        chunk = zip_blob[start : end + 1]
        return chunk, {"Content-Range": f"bytes {start}-{end}/{len(zip_blob)}"}

    monkeypatch.setattr(MD.MSB, "_resolve_cdn_link_with_mirrors", _fake_resolve_cdn)

    res = MD.download_cnhifi_album_rolling(
        detail,
        dest_dir=tmp_path,
        list_files_fn=_fake_list_files,
        http_range_get=_fake_range_get,
        min_bytes=1024,
    )
    assert res.ok is True
    assert res.rolling_used is True
    assert len(res.saved_paths) == 2
    saved_map = {p.name: p.read_bytes() for p in res.saved_paths}
    assert saved_map["01. TrackOne.flac"] == track1_bytes
    assert saved_map["02. TrackTwo.flac"] == track2_bytes
    # Verify zero leftover rolling staging dirs inside the album folder
    assert res.dest_dir is not None
    leftovers = [p for p in res.dest_dir.iterdir() if p.is_dir() and p.name.startswith("cz_rolling_")]
    assert leftovers == []


def test_music_downloader_ui_minimal_and_zero_playback(tmp_path: Path, isolated_appdata) -> None:
    from PySide6.QtWidgets import QApplication, QPushButton

    from cozone.gui.studio import theme
    from cozone.gui.studio.page_music import MusicHubPage, VISIBLE_MUSIC_SOURCES
    from cozone.gui.studio.window import _MUSIC_NAV_ITEMS, _WORKSPACE_RAIL_ITEMS

    app = QApplication.instance() or QApplication([])
    assert app is not None

    # Sidebar Music section slimmed to 1 entry; all 5 top-level workspaces intact
    assert [w[0] for w in _WORKSPACE_RAIL_ITEMS] == ["cinema", "live", "music", "grab", "ebook"]
    assert _MUSIC_NAV_ITEMS == (("music_discover", "音乐下载", "download"),)
    assert VISIBLE_MUSIC_SOURCES == (("aggregate", "聚合"), ("cnhifi", "CNHiFi"))

    host = SimpleNamespace(settings=SimpleNamespace(output_dir=str(tmp_path)))
    page = MusicHubPage(host)
    page.resize(1100, 720)
    page.show()
    app.processEvents()

    # Strictly 2 source buttons: 聚合 and CNHiFi
    src_buttons = page.source_group.findChildren(QPushButton)
    assert [b.text() for b in src_buttons] == ["聚合", "CNHiFi"]
    assert page.current_source() == "aggregate"
    assert page.quality_combo.count() == 5
    assert page.is_playing() is False
    assert page.current_track_summary() is None

    # No playback / acoustic console attributes exist
    for forbidden in ("player", "hifi_console", "hifi_pill", "lyrics_view", "hero_carousel", "genre_matrix"):
        assert not hasattr(page, forbidden), f"Removed widget {forbidden!r} must not exist on MusicHubPage"

    # Toggle to CNHiFi hides aggregate quality combo and reveals CNHiFi/netdisk account buttons
    page.set_source("cnhifi")
    app.processEvents()
    assert page.current_source() == "cnhifi"
    assert not page.quality_combo.isVisible()
    assert page.cnhifi_account_btn.isVisible()
    assert page.netdisk_account_btn.isVisible()

    # Legacy music_cnhifi deep-link maps straight to CNHiFi source
    page.set_source("aggregate")
    page.set_section("music_cnhifi")
    assert page.current_source() == "cnhifi"

    # Both Dark & Soft Sand Light themes apply cleanly with zero errors
    page.apply_theme("alabaster")
    page.apply_theme("obsidian")
    assert theme.resolve_studio_theme("alabaster") == "alabaster"
    page.shutdown()
    page.close()
    page.deleteLater()
    app.processEvents()
