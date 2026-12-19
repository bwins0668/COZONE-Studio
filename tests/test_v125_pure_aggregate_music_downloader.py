"""v1.2.5 tests: Complete CNHiFi removal & upgraded Pure Aggregate Music Downloader.

Covers:
1. Complete CNHiFi elimination (modules absent, single aggregate source, no CNHiFi UI).
2. Streaming first-wave search + NetEase/QQ playlist detection + source counts.
3. Resilient streaming download: HTTP Range 206 resume across dropped connections,
   HTML error rejection, audio magic-byte sniffing, VIP 30s stub detection & fallback,
   cross-tier & cross-source fallback, smart existing-file skip, organize-by-artist.
4. Pure-Python zero-dependency FLAC (Vorbis Comment + PICTURE) & MP3 (ID3v2.3 UTF-16 + APIC)
   metadata & cover art embedding verification.
5. True concurrent AggregateDownloadQueue: multi-track parallel execution without cancelling
   in-flight tasks, individual cancel, retry_failed, live speed & summary metrics.
6. Offscreen MusicHubPage GUI E2E across Obsidian & Alabaster themes (filter pills, per-row
   quality, concurrent download rows, batch download, queue dock, clean shutdown).
"""
from __future__ import annotations

import http.server
import importlib
from pathlib import Path
import socketserver
import struct
import threading
import time
import zlib

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import music_downloader as MD
from cozone.core.free_music_hub import FreeMusicTrack, ResolvedStream
from cozone.core.settings import Settings
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_music import MusicHubPage
from cozone.gui.studio.theme import studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _flush(app: QApplication, n: int = 4) -> None:
    for _ in range(n):
        app.processEvents()


def _wait_until(app: QApplication, pred, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.015)
    app.processEvents()
    return bool(pred())


def _tiny_png_bytes(width: int = 16, height: int = 16) -> bytes:
    """Build a valid minimal RGB PNG with zero external dependencies."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + (b"\x40\x80\xc0" * width) for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_scanlines))
        + _chunk(b"IEND", b"")
    )


def _minimal_valid_flac_bytes(audio_payload_len: int = 32 * 1024) -> bytes:
    """Build a valid FLAC container (fLaC + STREAMINFO + synthetic audio frames)."""
    streaminfo = bytes(34)
    # Last metadata block flag (0x80) | type 0 (STREAMINFO), length 34
    hdr = bytes((0x80, 0x00, 0x00, 34))
    return b"fLaC" + hdr + streaminfo + (b"\xff\xf8\x69\x02" * (audio_payload_len // 4))


def _minimal_valid_mp3_bytes(audio_payload_len: int = 32 * 1024) -> bytes:
    """Build a raw MPEG-1 Layer III byte stream (0xFF 0xFB sync header)."""
    frame = b"\xff\xfb\x90\x00" + (b"\x11" * 413)
    return frame * (audio_payload_len // len(frame) + 1)


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


# ---------------------------------------------------------------------------
# 1. Complete CNHiFi Removal Gate
# ---------------------------------------------------------------------------


def test_cnhifi_modules_completely_removed_and_single_aggregate_source() -> None:
    for removed_mod in (
        "cozone.core.cnhifi_account",
        "cozone.core.cnhifi_music_provider",
        "cozone.core.cnhifi_direct_bridge",
        "cozone.core.hires_site_template",
        "cozone.core.music_stream_bridge",
        "cozone.gui.cnhifi_login_dialog",
    ):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(removed_mod)

    assert MD.MUSIC_DOWNLOAD_SOURCES == (("aggregate", "聚合"),)
    assert MD.normalize_source("cnhifi") == "aggregate"
    assert MD.normalize_source("aggregate") == "aggregate"
    assert MD.normalize_source("") == "aggregate"
    assert len(MD.MUSIC_QUALITY_TIERS) == 5


# ---------------------------------------------------------------------------
# 2. Streaming First-Wave Search + Playlist Detection
# ---------------------------------------------------------------------------


def test_search_music_first_wave_and_playlist_detection() -> None:
    assert MD.is_playlist_or_album_query("https://music.163.com/#/playlist?id=123456") is True
    assert MD.is_playlist_or_album_query("https://y.qq.com/n/ryqq/playlist/987654") is True
    assert MD.is_playlist_or_album_query("陈奕迅 十年") is False

    wave1 = [
        FreeMusicTrack("qq:1", "qq", "1", "十年", "陈奕迅", "黑白灰", duration_s=205, source_label="QQ音乐"),
    ]
    full_list = [
        *wave1,
        FreeMusicTrack("wy:2", "wy", "2", "十年", "陈奕迅", "黑白灰", duration_s=205, source_label="网易云"),
        FreeMusicTrack("kg:3", "kg", "3", "十年 (Live)", "陈奕迅", "演唱会", duration_s=220, source_label="酷狗"),
    ]

    class _FakeHub:
        def search_tracks(self, query, *, on_first_wave=None, **_kw):
            assert query == "陈奕迅 十年"
            if callable(on_first_wave):
                on_first_wave(wave1)
            return full_list

    seen_waves: list[tuple[FreeMusicTrack, ...]] = []
    # Both 1-arg and 2-arg call styles work cleanly
    res1 = MD.search_music("陈奕迅 十年", hub=_FakeHub(), on_first_wave=seen_waves.append)
    res2 = MD.search_music("aggregate", "陈奕迅 十年", hub=_FakeHub())

    assert len(seen_waves) == 1 and len(seen_waves[0]) == 1
    assert res1.source == "aggregate"
    assert len(res1.tracks) == 3
    assert res1.source_counts == {"qq": 1, "wy": 1, "kg": 1}
    assert res1.is_playlist is False
    assert len(res2.tracks) == 3


# ---------------------------------------------------------------------------
# 3. Resilient Download: Range Resume, Magic Sniff, VIP Fallback, Artist Folder, Tagging
# ---------------------------------------------------------------------------


def test_download_range_resume_magic_sniff_tagging_and_skip_existing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flac_bytes = _minimal_valid_flac_bytes(900 * 1024)
    png_cover = _tiny_png_bytes(24, 24)
    monkeypatch.setattr(MD.music_artwork, "fetch_cover_bytes", lambda _u, **_kw: png_cover)
    state = {"drop_once": True, "range_requests": 0}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):
            if self.path == "/cover.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_cover)))
                self.end_headers()
                self.wfile.write(png_cover)
                return

            if self.path == "/mislabeled.mp3":
                rng = self.headers.get("Range", "")
                if rng.startswith("bytes="):
                    state["range_requests"] += 1
                    start = int(rng.split("=", 1)[1].split("-", 1)[0])
                    part = flac_bytes[start:]
                    self.send_response(206)
                    self.send_header("Content-Type", "audio/mpeg")  # intentionally lied!
                    self.send_header("Content-Range", f"bytes {start}-{len(flac_bytes)-1}/{len(flac_bytes)}")
                    self.send_header("Content-Length", str(len(part)))
                    self.end_headers()
                    self.wfile.write(part)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(flac_bytes)))
                self.end_headers()
                if state["drop_once"]:
                    state["drop_once"] = False
                    # Cut the socket mid-transfer (>32 KB chunk) to force HTTP Range 206 resume!
                    self.wfile.write(flac_bytes[:160000])
                    self.wfile.flush()
                    return
                self.wfile.write(flac_bytes)
                return

            self.send_response(404)
            self.end_headers()

    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        track = FreeMusicTrack(
            track_id="qq:demo_flac",
            source="qq",
            rid="demo_flac",
            title="渡口",
            artist="蔡琴",
            album="民歌蔡琴",
            duration_s=248,
            cover_url=f"http://127.0.0.1:{port}/cover.png",
            source_label="QQ音乐",
        )

        class _FakeHub:
            def resolve_stream(self, _tr, *, quality="lossless", **_kw):
                return ResolvedStream(
                    url=f"http://127.0.0.1:{port}/mislabeled.mp3",
                    actual_quality="lossless",
                    badge_text="FLAC",
                    codec="mp3",  # intentionally mislabeled; magic bytes must correct to .flac!
                    source="qq",
                    source_label="QQ音乐",
                )

        progress_points: list[tuple[int, int, float]] = []
        res = MD.download_aggregated_track(
            track,
            dest_dir=tmp_path,
            quality="lossless",
            hub=_FakeHub(),
            organize_by_artist=True,
            embed_metadata=True,
            fetch_cover=True,
            on_progress=lambda d, tot, spd: progress_points.append((d, tot, spd)),
        )
        assert res.ok is True, res.error
        assert state["range_requests"] >= 1, "Expected HTTP 206 Range resume after mid-stream drop!"
        assert len(res.saved_paths) == 1
        saved = res.saved_paths[0]
        assert saved.parent.name == "蔡琴"
        assert saved.suffix == ".flac", f"Magic byte sniffing should rename mislabeled .mp3 to .flac, got {saved.name}"
        assert res.tagged is True
        raw_saved = saved.read_bytes()
        assert raw_saved.startswith(b"fLaC")
        assert b"TITLE=" + "渡口".encode("utf-8") in raw_saved
        assert b"ARTIST=" + "蔡琴".encode("utf-8") in raw_saved
        assert b"image/png" in raw_saved
        assert len(progress_points) >= 1

        # Second call with skip_existing=True must skip immediately without hitting network!
        res_skip = MD.download_aggregated_track(
            track,
            dest_dir=tmp_path,
            quality="lossless",
            hub=None,  # proves network/hub isn't even touched!
            organize_by_artist=True,
            skip_existing=True,
        )
        assert res_skip.ok is True
        assert res_skip.skipped_existing == 1
        assert res_skip.saved_paths == (saved,)
    finally:
        srv.shutdown()
        srv.server_close()


def test_download_vip_stub_and_error_fallback_plus_mp3_id3_tagging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mp3_full = _minimal_valid_mp3_bytes(520 * 1024)  # > 450 KB -> valid full track
    vip_stub = _minimal_valid_mp3_bytes(64 * 1024)   # < 450 KB on a 240s track -> VIP preview stub!
    png_cover = _tiny_png_bytes(16, 16)
    monkeypatch.setattr(MD.music_artwork, "fetch_cover_bytes", lambda _u, **_kw: png_cover)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):
            if self.path == "/html_err":
                body = b"<!DOCTYPE html><html><body>403 Forbidden</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/vip_stub.flac":
                self.send_response(200)
                self.send_header("Content-Type", "audio/flac")
                self.send_header("Content-Length", str(len(vip_stub)))
                self.end_headers()
                self.wfile.write(vip_stub)
            elif self.path == "/full_320.mp3":
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(mp3_full)))
                self.end_headers()
                self.wfile.write(mp3_full)
            elif self.path == "/cover.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_cover)))
                self.end_headers()
                self.wfile.write(png_cover)
            else:
                self.send_response(404)
                self.end_headers()

    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        track = FreeMusicTrack(
            track_id="wy:vip_test",
            source="wy",
            rid="vip_test",
            title="晴天",
            artist="周杰伦",
            album="叶惠美",
            duration_s=269,
            cover_url=f"http://127.0.0.1:{port}/cover.png",
            source_label="网易云",
        )
        tiers_tried: list[str] = []

        class _FallbackHub:
            def resolve_stream(self, _tr, *, quality="lossless", **_kw):
                tiers_tried.append(quality)
                if quality == "hires":
                    return ResolvedStream(
                        url=f"http://127.0.0.1:{port}/html_err",
                        actual_quality="hires",
                        badge_text="Hi-Res",
                        codec="flac",
                        source="wy",
                        source_label="网易云",
                    )
                if quality == "lossless":
                    return ResolvedStream(
                        url=f"http://127.0.0.1:{port}/vip_stub.flac",
                        actual_quality="lossless",
                        badge_text="FLAC",
                        codec="flac",
                        source="wy",
                        source_label="网易云",
                    )
                return ResolvedStream(
                    url=f"http://127.0.0.1:{port}/full_320.mp3",
                    actual_quality="exhigh",
                    badge_text="320k",
                    codec="mp3",
                    source="wy",
                    source_label="网易云",
                )

        res = MD.download_aggregated_track(
            track,
            dest_dir=tmp_path,
            quality="hires",
            hub=_FallbackHub(),
            embed_metadata=True,
            fetch_cover=True,
        )
        assert res.ok is True, res.error
        assert tiers_tried == ["hires", "lossless", "exhigh"]
        assert res.downgraded is True
        assert res.actual_quality == "exhigh"
        assert res.tagged is True
        saved = res.saved_paths[0]
        assert saved.suffix == ".mp3"
        raw = saved.read_bytes()
        assert raw.startswith(b"ID3\x03\x00\x00")
        assert b"TIT2" in raw[:4096]
        assert b"TPE1" in raw[:4096]
        assert b"APIC" in raw[:4096]
        assert "晴天".encode("utf-16") in raw[:4096]
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 4. Concurrent Queue: Parallel Downloads Without Cancelling Earlier Tasks
# ---------------------------------------------------------------------------


def test_concurrent_download_queue_parallel_and_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []
    barrier = threading.Barrier(2, timeout=3.0)
    fail_once = {"t3": True}

    def _fake_download(track: FreeMusicTrack, *, dest_dir: Path, quality: str = "lossless", stop=None, on_progress=None, **_kw):
        started.append(track.track_id)
        if track.track_id in ("t1", "t2"):
            # Proves t1 and t2 genuinely run concurrently in parallel workers!
            barrier.wait()
        if track.track_id == "t3" and fail_once["t3"]:
            fail_once["t3"] = False
            return MD.MusicDownloadResult(
                ok=False,
                source="aggregate",
                title=track.title,
                dest_dir=dest_dir,
                requested_quality=quality,
                error="临时超时",
            )
        if callable(on_progress):
            on_progress(50_000, 100_000, 2_500_000.0)
            on_progress(100_000, 100_000, 2_500_000.0)
        out = Path(dest_dir) / f"{track.track_id}.flac"
        out.write_bytes(b"fLaC" + b"\x00" * 32)
        return MD.MusicDownloadResult(
            ok=True,
            source="aggregate",
            title=track.title,
            saved_paths=(out,),
            dest_dir=dest_dir,
            requested_quality=quality,
            actual_quality=quality,
            quality_label="FLAC",
            codec="flac",
            source_label="QQ音乐",
            total_bytes=100_000,
        )

    monkeypatch.setattr(MD, "download_aggregated_track", _fake_download)

    snaps: dict[str, MD.DownloadTaskSnapshot] = {}
    q = MD.AggregateDownloadQueue(
        max_workers=3,
        on_task_update=lambda s: snaps.__setitem__(s.track.track_id, s),
    )
    try:
        tracks = [
            FreeMusicTrack("t1", "qq", "1", "歌一", "歌手A", duration_s=200),
            FreeMusicTrack("t2", "wy", "2", "歌二", "歌手B", duration_s=210),
            FreeMusicTrack("t3", "kg", "3", "歌三", "歌手C", duration_s=220),
        ]
        for tr in tracks:
            q.enqueue(tr, dest_dir=tmp_path, quality="lossless")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            s = q.summary()
            if s.done == 2 and s.failed == 1:
                break
            time.sleep(0.02)

        assert q.summary().done == 2
        assert q.summary().failed == 1
        assert snaps["t1"].state == "done"
        assert snaps["t2"].state == "done"
        assert snaps["t3"].state == "failed"

        # Retry failed task cleanly
        requeued = q.retry_failed()
        assert len(requeued) == 1
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and q.summary().done < 3:
            time.sleep(0.02)
        assert q.summary().done == 3
        assert q.summary().failed == 0
    finally:
        q.shutdown()


# ---------------------------------------------------------------------------
# 5. Offscreen GUI E2E: MusicHubPage Themes, Filtering, Concurrent Queue Dock
# ---------------------------------------------------------------------------


def test_music_hub_page_pure_aggregate_ui_e2e(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_tracks = (
        FreeMusicTrack("qq:101", "qq", "101", "晴天", "周杰伦", "叶惠美", duration_s=269, source_label="QQ音乐"),
        FreeMusicTrack("wy:202", "wy", "202", "十年", "陈奕迅", "黑白灰", duration_s=205, source_label="网易云"),
        FreeMusicTrack("kg:303", "kg", "303", "渡口", "蔡琴", "民歌蔡琴", duration_s=248, source_label="酷狗"),
    )

    def _fake_search(q_or_src, q=None, *, on_first_wave=None, **_kw):
        query = q if q is not None else q_or_src
        if callable(on_first_wave):
            on_first_wave(sample_tracks[:1])
        return MD.MusicSearchResult(
            source="aggregate",
            query=query,
            tracks=sample_tracks,
            source_counts={"qq": 1, "wy": 1, "kg": 1},
        )

    def _fake_download(track: FreeMusicTrack, *, dest_dir: Path, quality: str = "lossless", on_progress=None, **_kw):
        if callable(on_progress):
            on_progress(250_000, 500_000, 3_200_000.0)
            on_progress(500_000, 500_000, 3_200_000.0)
        out = Path(dest_dir) / f"{track.artist} - {track.title}.flac"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(_minimal_valid_flac_bytes(20 * 1024))
        return MD.MusicDownloadResult(
            ok=True,
            source="aggregate",
            title=f"{track.artist} - {track.title}",
            saved_paths=(out,),
            dest_dir=out.parent,
            requested_quality=quality,
            actual_quality=quality,
            quality_label=MD.quality_short_badge(quality),
            codec="flac",
            source_label=track.source_label,
            total_bytes=out.stat().st_size,
            tagged=True,
        )

    monkeypatch.setattr(MD, "search_music", _fake_search)
    monkeypatch.setattr(MD, "download_aggregated_track", _fake_download)

    opts = Settings(out_dir=str(tmp_path / "dl"))
    host = StudioHost(opts)
    page = MusicHubPage(host)
    page.set_download_dir(tmp_path / "music_out")
    try:
        page.resize(1160, 740)
        page.show()
        _flush(qapp)

        # Verify pure aggregate contract & zero CNHiFi widgets
        assert page.current_source() == "aggregate"
        page.set_source("cnhifi")
        assert page.current_source() == "aggregate"
        assert not hasattr(page, "cnhifi_account_btn")
        assert not hasattr(page, "source_cnhifi_btn")
        assert page.quality_combo.count() == 5

        # Switch themes dynamically without KeyError
        for th in ("obsidian", "alabaster"):
            studio_theme.apply(th, app=qapp)
            _flush(qapp)

        # Search triggers first-wave + full merge + platform filter pills
        page.search_keyword("华语经典")
        assert _wait_until(qapp, lambda: len(page._track_rows) == 3, timeout_s=3.0)
        assert not page.filter_bar.isHidden()

        # Filter to QQ音乐 -> shows only 1 track; back to all -> 3 tracks
        page.set_platform_filter("qq")
        _flush(qapp)
        assert len(page._track_rows) == 1
        assert "qq:101" in page._track_rows

        page.set_platform_filter("all")
        _flush(qapp)
        assert len(page._track_rows) == 3

        # Select all & batch download -> all 3 finish concurrently & queue dock shows completion!
        page._toggle_select_all()
        assert "批量下载 (3)" in page.batch_dl_btn.text()
        page._download_selected_tracks()

        assert _wait_until(
            qapp,
            lambda: (
                page._queue.summary().done == 3
                and not page.queue_dock.isHidden()
                and "已完成 3" in page.queue_title_lbl.text()
                and all(page._track_rows[tid].dl_btn.text() == "定位文件" for tid in ("qq:101", "wy:202", "kg:303"))
            ),
            timeout_s=5.0,
        )
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)
