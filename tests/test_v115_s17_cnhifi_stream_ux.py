"""v1.1.5 S17 regression suite: CNHiFi WCAG dedup, album enqueue UX, lossless pills, bounded chunk LRU & hub fan-out cancel."""
from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
from pathlib import Path
import re
import socket
import struct
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest

from cozone.core import free_music_hub as FMH
from cozone.core import music_stream_bridge as MSB
from cozone.core import settings as S
from cozone.core.aggregation_models import CatalogItem
from cozone.core.hires_site_template import HiResAlbumDetail
from cozone.gui.studio import page_cnhifi as PC
from cozone.gui.studio import theme as THEME_MOD


def _build_flac_header(*, sample_rate: int = 96000, channels: int = 2, bits_per_sample: int = 24, total_samples: int = 96000 * 300) -> bytes:
    block_header = bytes([0x80, 0x00, 0x00, 34])
    sizes = struct.pack(">HH", 4096, 4096) + b"\x00\x00\x00\x00\x00\x00"
    packed = (
        ((sample_rate & 0xFFFFF) << 44)
        | (((channels - 1) & 0x7) << 41)
        | (((bits_per_sample - 1) & 0x1F) << 36)
        | (total_samples & 0xFFFFFFFFF)
    )
    return b"fLaC" + block_header + sizes + packed.to_bytes(8, "big") + (b"\x11" * 16) + (b"\x00" * 256)


def _build_wav_header(*, sample_rate: int = 48000, channels: int = 2, bits_per_sample: int = 24, duration_s: int = 240) -> bytes:
    block_align = channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align
    data_size = byte_rate * duration_s
    fmt_payload = struct.pack("<HHIIHH", 1, channels, sample_rate, byte_rate, block_align, bits_per_sample)
    riff_size = 4 + (8 + len(fmt_payload)) + (8 + 128)
    return (
        b"RIFF"
        + struct.pack("<I", riff_size)
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt_payload))
        + fmt_payload
        + b"data"
        + struct.pack("<I", data_size)
        + (b"\x00" * 128)
    )


def _build_dsf_header(*, sample_rate: int = 2822400, channels: int = 2, duration_s: int = 200) -> bytes:
    dsd_chunk = b"DSD " + struct.pack("<QQQ", 28, 1024, 0)
    sample_count = sample_rate * duration_s
    fmt_chunk = (
        b"fmt "
        + struct.pack("<QIIIIIIQII", 52, 1, 0, 2, channels, sample_rate, 1, sample_count, 4096, 0)
    )
    assert len(dsd_chunk) == 28
    assert len(fmt_chunk) == 52
    return dsd_chunk + fmt_chunk + (b"\x00" * 128)


def _build_dff_header(*, sample_rate: int = 2822400) -> bytes:
    fs_chunk = b"FS  " + struct.pack(">QI", 4, sample_rate)
    return b"FRM8" + struct.pack(">Q", 4 + len(fs_chunk)) + b"DSD " + fs_chunk + (b"\x00" * 64)


def _build_ape_header(*, sample_rate: int = 44100, channels: int = 2, bits_per_sample: int = 16, total_frames: int = 100, blocks_per_frame: int = 73728) -> bytes:
    # APE v3.99 descriptor (52 bytes) + 24-byte APE_HEADER
    desc = b"MAC " + struct.pack("<HHI", 3990, 0, 52) + struct.pack("<I", 24) + (b"\x00" * (52 - 16))
    hdr = struct.pack("<HHIIIHHI", 2000, 0, blocks_per_frame, 1024, total_frames, bits_per_sample, channels, sample_rate)
    return desc + hdr + (b"\x00" * 128)


def _make_zip(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def _make_page_and_host(tmp_path: Path, monkeypatch):
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path / "app")
    (tmp_path / "app").mkdir(parents=True, exist_ok=True)
    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(tmp_path / "dl"), proxy_for=lambda _k: "", cookie_spec=lambda _p: None),
        admit_text=lambda *_a, **_kw: None,
        toast_requested=SimpleNamespace(emit=lambda _m: None),
    )
    page = PC.CnHifiStandalonePage(host)
    return app, page, host


def _wait_until(pred, timeout_s: float = 4.0) -> bool:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if pred():
            return True
        time.sleep(0.015)
    return bool(pred())


# ---------------------------------------------------------------------------
# 1. WCAG Helper Deduplication (theme delegation + safe fallback + aliases)
# ---------------------------------------------------------------------------

def test_wcag_helpers_keep_aliases_fallback_and_delegate_to_theme(monkeypatch):
    from PySide6.QtGui import QColor

    assert callable(PC._srgb_luminance)
    assert callable(PC._wcag_contrast_ratio)
    assert callable(PC._ensure_wcag_fg)

    # Fallback path (when theme does not define canonical helpers yet)
    monkeypatch.delattr(THEME_MOD, "relative_luminance", raising=False)
    monkeypatch.delattr(THEME_MOD, "wcag_contrast_ratio", raising=False)
    monkeypatch.delattr(THEME_MOD, "ensure_wcag_contrast", raising=False)

    assert PC._srgb_luminance(QColor(0, 0, 0)) == pytest.approx(0.0, abs=1e-6)
    assert PC._srgb_luminance(QColor(255, 255, 255)) == pytest.approx(1.0, abs=1e-6)
    assert PC._wcag_contrast_ratio(QColor(255, 255, 255), QColor(0, 0, 0)) == pytest.approx(21.0, abs=0.05)

    adjusted = PC._ensure_wcag_fg(QColor(110, 110, 110), QColor(120, 120, 120), min_ratio=4.5)
    assert PC._wcag_contrast_ratio(adjusted, QColor(120, 120, 120)) >= 4.5

    # Delegated path (once s03-themekit exports canonical functions on theme.py)
    calls: list[str] = []

    def _fake_lum(c):
        calls.append("lum")
        qc = c if isinstance(c, QColor) else QColor(c)
        return 1.0 if qc.red() > 128 else 0.0

    def _fake_ratio(a, b):
        calls.append("ratio")
        la, lb = _fake_lum(a), _fake_lum(b)
        hi, lo = (la, lb) if la >= lb else (lb, la)
        return (hi + 0.05) / (lo + 0.05)

    def _fake_ensure(fg, bg, *, min_ratio=4.5, fallback_hex=None):
        _ = (fg, bg, min_ratio, fallback_hex)
        calls.append("ensure")
        return QColor(255, 255, 255)

    monkeypatch.setattr(THEME_MOD, "relative_luminance", _fake_lum, raising=False)
    monkeypatch.setattr(THEME_MOD, "wcag_contrast_ratio", _fake_ratio, raising=False)
    monkeypatch.setattr(THEME_MOD, "ensure_wcag_contrast", _fake_ensure, raising=False)

    assert PC._srgb_luminance(QColor(250, 250, 250)) == 1.0
    assert PC._wcag_contrast_ratio(QColor(250, 250, 250), QColor(10, 10, 10)) == pytest.approx(21.0, abs=0.05)
    res_col = PC._ensure_wcag_fg(QColor(20, 20, 20), QColor(10, 10, 10), min_ratio=4.5)
    assert res_col == QColor(255, 255, 255)
    assert {"lum", "ratio", "ensure"}.issubset(set(calls))


# ---------------------------------------------------------------------------
# 2. Lossless Header Probing, Spec Pills & 1-Click Whole-Album Enqueue UX
# ---------------------------------------------------------------------------

def test_audio_header_probing_and_lossless_spec_pill_formatting(tmp_path: Path):
    flac_p = tmp_path / "m.flac"
    flac_p.write_bytes(_build_flac_header(sample_rate=192000, bits_per_sample=24))
    fi = MSB.probe_audio_header_info(flac_p)
    assert fi["codec"] == "flac" and fi["bit_depth"] == 24 and fi["sample_rate"] == 192000
    assert PC.format_lossless_spec_pill(codec=str(fi["codec"]), bit_depth=int(fi["bit_depth"]), sample_rate=int(fi["sample_rate"])) == "FLAC / 24bit · 192kHz"

    wav_p = tmp_path / "m.wav"
    wav_p.write_bytes(_build_wav_header(sample_rate=48000, bits_per_sample=24))
    wi = MSB.probe_audio_header_info(wav_p)
    assert wi["codec"] == "wav" and wi["bit_depth"] == 24 and wi["sample_rate"] == 48000
    assert PC.format_lossless_spec_pill(codec=str(wi["codec"]), bit_depth=int(wi["bit_depth"]), sample_rate=int(wi["sample_rate"])) == "WAV / 24bit · 48kHz"

    dsf_p = tmp_path / "m.dsf"
    dsf_p.write_bytes(_build_dsf_header(sample_rate=2822400))
    di = MSB.probe_audio_header_info(dsf_p)
    assert di["codec"] == "dsd" and di["sample_rate"] == 2822400 and di["bit_depth"] == 1
    assert PC.format_lossless_spec_pill(codec=str(di["codec"]), bit_depth=int(di["bit_depth"]), sample_rate=int(di["sample_rate"])) == "DSD64 / 2.8MHz"

    dff_p = tmp_path / "m.dff"
    dff_p.write_bytes(_build_dff_header(sample_rate=5644800))
    dfi = MSB.probe_audio_header_info(dff_p)
    assert dfi["codec"] == "dsd" and dfi["sample_rate"] == 5644800
    assert PC.format_lossless_spec_pill(codec=str(dfi["codec"]), sample_rate=int(dfi["sample_rate"])) == "DSD128 / 5.6MHz"

    ape_p = tmp_path / "m.ape"
    ape_p.write_bytes(_build_ape_header(sample_rate=44100, bits_per_sample=16))
    ai = MSB.probe_audio_header_info(ape_p)
    assert ai["codec"] == "ape" and ai["bit_depth"] == 16 and ai["sample_rate"] == 44100
    assert PC.format_lossless_spec_pill(codec=str(ai["codec"]), bit_depth=int(ai["bit_depth"]), sample_rate=int(ai["sample_rate"])) == "APE / 16bit · 44.1kHz"

    # Compact fallbacks when bit depth / rate are omitted
    assert PC.format_lossless_spec_pill(codec="flac", bit_depth=24) == "FLAC / 24bit"
    assert PC.format_lossless_spec_pill(codec="dsf") == "DSD"
    assert PC.format_lossless_spec_pill(codec="ape") == "APE"
    assert PC.format_lossless_spec_pill(codec="wav") == "WAV"


def test_cnhifi_play_entire_album_enqueue_for_cue_and_zip_albums(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(MSB, "default_hires_cache_dir", lambda: tmp_path / "hires_cache")
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    played: list[dict] = []
    enqueued: list[dict] = []
    page.play_stream_requested.connect(played.append)
    page.enqueue_album_requested.connect(enqueued.append)
    try:
        # 1) Parsed local CUE + 24bit/96kHz FLAC image
        cue_dir = tmp_path / "flac24_cue"
        cue_dir.mkdir()
        flac_p = cue_dir / "master.flac"
        flac_p.write_bytes(_build_flac_header(sample_rate=96000, bits_per_sample=24, total_samples=96000 * 480))
        cue_p = cue_dir / "master.cue"
        cue_p.write_text(
            'PERFORMER "蔡琴"\n'
            'TITLE "渡口 24bit 母带"\n'
            'FILE "master.flac" WAVE\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "渡口"\n'
            '    INDEX 01 00:00:00\n'
            '  TRACK 02 AUDIO\n'
            '    TITLE "被遗忘的时光"\n'
            '    INDEX 01 03:00:00\n'
            '  TRACK 03 AUDIO\n'
            '    TITLE "恰似你的温柔"\n'
            '    INDEX 01 06:00:00\n',
            encoding="utf-8",
        )
        detail = page.open_local_cue(cue_p)
        app.processEvents()
        assert detail.spec_badge == "FLAC / 24bit · 96kHz"
        assert page.album_spec_pill.text() == "FLAC / 24bit · 96kHz"
        assert page.play_album_btn.text() == "播放整张专辑"
        assert page.play_album_btn.isEnabled()

        # Click "播放整张专辑" -> enqueues all 3 tracks & emits play_stream_requested from track 0
        page.play_album_btn.click()
        app.processEvents()
        assert len(enqueued) == 1
        assert enqueued[-1]["track_count"] == 3
        assert enqueued[-1]["enqueue_album"] is True
        assert enqueued[-1]["spec_badge"] == "FLAC / 24bit · 96kHz"
        assert len(played) == 1
        assert played[-1]["enqueue_album"] is True
        assert played[-1]["track_index"] == 0
        assert len(played[-1]["cue_tracks"]) == 3
        assert len(played[-1]["album_tracks"]) == 3
        assert played[-1]["spec_badge"] == "FLAC / 24bit · 96kHz"

        # 2) Parsed ZIP album with DSD (.dsf) & APE (.ape) headers via inspect_album_archive_or_cue_async
        dsd_zip = tmp_path / "sacd_album.zip"
        dsd_zip.write_bytes(
            _make_zip(
                [
                    ("01. So What.dsf", _build_dsf_header(sample_rate=2822400)),
                    ("02. Blue in Green.dsf", _build_dsf_header(sample_rate=2822400)),
                ]
            )
        )
        stub_album = HiResAlbumDetail(site_id="cnhires", item_id="zip-dsd-1", title="Kind of Blue", artist="Miles Davis")
        page.open_album(stub_album)
        page.inspect_album_archive_or_cue_async(dsd_zip, detail=stub_album)
        assert _wait_until(lambda: len(page.detail_view.current_detail().tracks) == 2, timeout_s=4.0)
        assert page.album_spec_pill.text() == "DSD64 / 2.8MHz"
        assert page.detail_view.current_detail().spec_badge == "DSD64 / 2.8MHz"

        # 3) Parsed ZIP album with WAV 24bit/48kHz tracks -> 1-click "播放整张专辑" extracts & plays track 0 + full album_tracks
        wav_zip = tmp_path / "wav_album.zip"
        wav_zip.write_bytes(
            _make_zip(
                [
                    ("01. First Movement.wav", _build_wav_header(sample_rate=48000, bits_per_sample=24)),
                    ("02. Second Movement.wav", _build_wav_header(sample_rate=48000, bits_per_sample=24)),
                ]
            )
        )
        played.clear()
        enqueued.clear()
        wav_detail = page.open_local_cue(wav_zip)
        app.processEvents()
        assert wav_detail.spec_badge == "WAV / 24bit · 48kHz"
        assert page.album_spec_pill.text() == "WAV / 24bit · 48kHz"

        page.play_album_btn.click()
        assert _wait_until(lambda: len(played) == 1, timeout_s=4.0)
        assert len(enqueued) == 1
        assert played[-1]["enqueue_album"] is True
        assert played[-1]["track_index"] == 0
        assert len(played[-1]["album_tracks"]) == 2
        assert Path(played[-1]["raw_local_path"]).is_file()

        # 4) APE album pill formatting via open_local_cue on APE ZIP
        ape_zip = tmp_path / "ape_album.zip"
        ape_zip.write_bytes(_make_zip([("01. Classic.ape", _build_ape_header(sample_rate=44100, bits_per_sample=16))]))
        ape_detail = page.open_local_cue(ape_zip)
        app.processEvents()
        assert ape_detail.spec_badge == "APE / 16bit · 44.1kHz"
        assert page.album_spec_pill.text() == "APE / 16bit · 44.1kHz"
    finally:
        page.shutdown()


@pytest.mark.parametrize("theme_name", ["obsidian", "midnight", "alabaster", "paper"])
def test_cnhifi_album_action_bar_and_spec_pills_wcag_4themes(tmp_path: Path, monkeypatch, theme_name: str):
    from PySide6.QtGui import QColor
    from cozone.gui.studio.theme import studio_theme

    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    prev_theme = studio_theme.name
    try:
        studio_theme.apply(theme_name, app=app)
        page.open_album(page._showcase[0])
        page.resize(940, 620)
        page.show()
        app.processEvents()

        # All lossless spec pill families MUST pass WCAG >= 4.5:1 across all 4 themes
        for spec_label in (
            "FLAC / 24bit · 192kHz",
            "FLAC / 24bit",
            "DSD64 / 2.8MHz",
            "DSD",
            "APE / 16bit · 44.1kHz",
            "APE",
            "WAV / 24bit · 48kHz",
            "WAV",
        ):
            fg, bg, _bd = PC._themed_spec_badge_colors(spec_label)
            bg_opaque = QColor(bg.red(), bg.green(), bg.blue())
            assert PC._wcag_contrast_ratio(fg, bg_opaque) >= 4.5, f"{theme_name} {spec_label} failed WCAG"

        # Action bar summary text vs card bg >= 4.5:1
        bar_bg = QColor(studio_theme.token("card"))
        sum_fg = PC._ensure_wcag_fg(QColor(studio_theme.token("muted")), bar_bg, min_ratio=4.5)
        assert PC._wcag_contrast_ratio(sum_fg, bar_bg) >= 4.5

        # Play entire album button & spec pill stay unclipped at 940px width
        for w in (page.album_spec_pill, page.play_album_btn):
            tl = w.mapTo(page, w.rect().topLeft())
            assert tl.x() >= 0
            assert tl.x() + w.width() <= 940 + 2
    finally:
        page.shutdown()
        studio_theme.apply(prev_theme, app=app)


# ---------------------------------------------------------------------------
# 3. Bounded In-Memory Chunk Buffer LRU Cap in music_stream_bridge.py
# ---------------------------------------------------------------------------

def test_bounded_chunk_buffer_strict_lru_cap_oversize_and_concurrency():
    buf = MSB.BoundedChunkBuffer(max_bytes=128 * 1024, max_entry_bytes=48 * 1024)

    # Insert 120 x 32 KB chunks (~3.8 MB total) -> total_bytes MUST NEVER exceed 128 KB!
    for i in range(120):
        payload = bytes([i % 251]) * (32 * 1024)
        ok = buf.put(f"chunk:{i}", payload, {"idx": str(i)})
        assert ok is True
        assert buf.total_bytes <= buf.max_bytes
        # Pin chunk:0 early by touching it once before eviction window passes? Check fresh LRU below.

    st = buf.stats()
    assert st["total_bytes"] == 128 * 1024
    assert st["entry_count"] == 4
    assert st["evictions"] == 116
    assert buf.get("chunk:0") is None
    assert buf.get("chunk:119") is not None

    # LRU promotion: access chunk:116 (oldest survivor), insert new chunk -> chunk:117 evicted, chunk:116 kept!
    assert buf.get("chunk:116") is not None
    assert buf.put("chunk:120", b"\xaa" * (32 * 1024)) is True
    assert buf.get("chunk:116") is not None
    assert buf.get("chunk:117") is None
    assert buf.total_bytes <= buf.max_bytes

    # Oversize chunk (> max_entry_bytes) rejected cleanly without exceeding cap
    assert buf.put("huge", b"\xff" * (64 * 1024)) is False
    assert buf.total_bytes <= buf.max_bytes
    assert buf.stats()["oversize_rejects"] >= 1

    # Dynamic resize immediately evicts LRU entries down to new cap
    evicted = buf.resize(64 * 1024)
    assert evicted >= 2
    assert buf.total_bytes <= 64 * 1024

    # Concurrent multi-threaded hammering maintains strict invariant
    errors: list[BaseException] = []

    def _hammer(tid: int):
        try:
            for step in range(80):
                k = f"t{tid}:{step}"
                buf.put(k, bytes([(tid + step) % 256]) * (8 * 1024))
                buf.get(f"t{tid}:{max(0, step - 1)}")
                assert buf.total_bytes <= buf.max_bytes
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_hammer, args=(i,)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)
    assert not errors
    assert buf.total_bytes <= buf.max_bytes


def test_default_range_get_uses_bounded_lru_and_probe_cap_blocks_ram_spike(tmp_path: Path):
    payload = b"PK\x03\x04" + (b"\x42" * (16 * 1024))
    oversized_probe_body = b"PK\x03\x04" + (b"\x99" * (700 * 1024))  # > MAX_PROBE_BUFFER_BYTES (512 KiB)
    hits: dict[str, int] = {"ok": 0, "huge": 0}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/huge_probe":
                hits["huge"] += 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-{len(oversized_probe_body) - 1}/{len(oversized_probe_body)}")
                self.send_header("Content-Length", str(len(oversized_probe_body)))
                self.end_headers()
                try:
                    self.wfile.write(oversized_probe_body)
                except OSError:
                    pass
                return
            hits["ok"] += 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        local_buf = MSB.BoundedChunkBuffer(max_bytes=32 * 1024, max_entry_bytes=32 * 1024)
        url1 = f"http://127.0.0.1:{port}/chunk1"
        data1, _h1 = MSB._default_range_get(url1, "bytes=0-16387", {}, chunk_buffer=local_buf)
        data2, _h2 = MSB._default_range_get(url1, "bytes=0-16387", {}, chunk_buffer=local_buf)
        assert data1 == payload and data2 == payload
        assert hits["ok"] == 1  # Second read served cleanly from bounded RAM LRU!
        assert local_buf.total_bytes <= local_buf.max_bytes

        # Misbehaving 206 probe returning > 512 KiB MUST be aborted by MAX_PROBE_BUFFER_BYTES cap
        out_p = tmp_path / "probe_fail.bin"
        with pytest.raises(ValueError, match="分片体积异常"):
            MSB._download_range_parallel(
                [f"http://127.0.0.1:{port}/huge_probe"],
                start=0,
                end=0,
                out_path=out_p,
                max_total_bytes=64 * 1024 * 1024,
            )
        assert not out_p.exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_read_zip_member_bytes_enforces_max_bytes_cap(tmp_path: Path):
    zp = tmp_path / "big_cue.zip"
    zp.write_bytes(_make_zip([("big.cue", b"A" * 20000)]))
    with zipfile.ZipFile(zp, "r") as zf:
        info = zf.getinfo("big.cue")
        with pytest.raises(MSB.ArchiveParseError) as exc_info:
            MSB._read_zip_member_bytes(zf, info, (), max_bytes=4096)
        assert exc_info.value.code == "corrupt_archive"


# ---------------------------------------------------------------------------
# 4. Multi-Cluster Search Fan-Out Early Cancellation in free_music_hub.py
# ---------------------------------------------------------------------------

def test_free_music_hub_preserves_all_providers_and_cancels_fanout_early(tmp_path: Path, monkeypatch):
    def _forbid_network(*args, **kwargs):
        raise AssertionError(f"Offline test attempted network call: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)

    # All built-in music provider mappings & endpoints remain 100% intact
    assert set(FMH._PROVIDER_TO_SOURCE.keys()) >= {
        "qing_tx",
        "qing_wy",
        "qing_kw",
        "qing_kg",
        "deezer_music",
        "itunes_music",
        "live_music_archive",
    }
    assert len(FMH._METING_ENDPOINTS) >= 3
    assert len(FMH.featured_podcasts()) >= 10
    assert len(FMH.featured_live_music_archive()) >= 3

    # Case A: Early exit once quorum + cap are satisfied cooperatively cancels hung clusters!
    cancel_observed = threading.Event()
    straggler_ticks = {"count": 0}

    class _FastRichProvider:
        def __init__(self, pid: str, prefix: str, delay_s: float):
            self.info = SimpleNamespace(id=pid)
            self._prefix = prefix
            self._delay_s = delay_s

        def search(self, query: str, *, limit: int = 10, cancel=None, **_kw):
            _ = (query, limit, cancel)
            time.sleep(self._delay_s)
            items = tuple(
                CatalogItem(
                    self.info.id,
                    f"{self._prefix}{i:04d}",
                    "music",
                    f"晴天 {self._prefix} {i}",
                    creators=("周杰伦",),
                    album="叶惠美",
                    duration=269,
                    artwork_url=f"https://example.invalid/{self._prefix}{i}.jpg",
                )
                for i in range(4)
            )
            return SimpleNamespace(items=items)

    class _CooperativeHungProvider:
        def __init__(self, pid: str):
            self.info = SimpleNamespace(id=pid)

        def search(self, query: str, *, cancel=None, **_kw):
            _ = query
            for _ in range(150):
                if callable(cancel) and cancel():
                    cancel_observed.set()
                    return SimpleNamespace(items=())
                straggler_ticks["count"] += 1
                time.sleep(0.02)
            return SimpleNamespace(items=())

    class _RegistryA:
        def providers(self):
            return [
                _FastRichProvider("qing_tx", "tx", 0.03),
                _FastRichProvider("qing_wy", "wy", 0.04),
                _CooperativeHungProvider("qing_kw"),
                _CooperativeHungProvider("qing_kg"),
                _CooperativeHungProvider("live_music_archive"),
            ]

    hub_a = FMH.FreeMusicHub(registry=_RegistryA(), cache_path=tmp_path / "c1.json", hydrate_covers=False)
    t0 = time.perf_counter()
    res = hub_a.search_tracks("周杰伦 晴天", limit=6, federated_timeout_s=5.5, first_wave_grace_s=0.45)
    elapsed_a = time.perf_counter() - t0
    assert len(res) == 6
    assert elapsed_a < 0.35, f"Expected immediate early exit (<0.35s) once quorum+cap met, took {elapsed_a:.3f}s"
    assert cancel_observed.wait(timeout=0.5), "Hung straggler lanes must receive cooperative cancel signal!"

    # Case B: External stop() aborts all-hung multi-cluster fan-out in < 0.25s!
    ext_stop = threading.Event()
    hung_cancelled = threading.Event()

    class _AllHungProvider:
        def __init__(self, pid: str):
            self.info = SimpleNamespace(id=pid)

        def search(self, query: str, *, cancel=None, **_kw):
            _ = query
            for _ in range(150):
                if callable(cancel) and cancel():
                    hung_cancelled.set()
                    return SimpleNamespace(items=())
                time.sleep(0.02)
            return SimpleNamespace(items=())

    class _RegistryB:
        def providers(self):
            return [_AllHungProvider(pid) for pid in ("qing_tx", "qing_wy", "qing_kw", "qing_kg")]

    hub_b = FMH.FreeMusicHub(registry=_RegistryB(), cache_path=tmp_path / "c2.json", hydrate_covers=False)
    timer = threading.Timer(0.06, ext_stop.set)
    timer.start()
    try:
        t1 = time.perf_counter()
        out_b = hub_b.search_tracks("周杰伦", limit=10, stop=ext_stop.is_set, federated_timeout_s=5.5)
        elapsed_b = time.perf_counter() - t1
    finally:
        timer.cancel()

    assert out_b == []
    assert elapsed_b < 0.30, f"External stop() must abort hung fan-out promptly (<0.30s), took {elapsed_b:.3f}s"
    assert hung_cancelled.wait(timeout=0.5)

    # Case C: _load_multi_seed_tracks also aborts promptly on external stop()
    seed_stop = threading.Event()
    seed_timer = threading.Timer(0.05, seed_stop.set)
    seed_timer.start()
    try:
        t2 = time.perf_counter()
        seed_out = hub_b._load_multi_seed_tracks(("蔡琴 渡口", "周杰伦 晴天", "王菲 天空", "陈奕迅 十年"), stop=seed_stop.is_set)
        elapsed_c = time.perf_counter() - t2
    finally:
        seed_timer.cancel()
    assert seed_out == []
    assert elapsed_c < 0.30, f"_load_multi_seed_tracks must abort promptly on stop (<0.30s), took {elapsed_c:.3f}s"


# ---------------------------------------------------------------------------
# 5. Static Hygiene: Zero #hex QSS & setToolTip <= 20 Non-Whitespace Chars
# ---------------------------------------------------------------------------

def test_page_cnhifi_zero_hex_and_compact_tooltips():
    src = Path(PC.__file__).resolve().read_text(encoding="utf-8-sig")
    tree = ast.parse(src)

    hex_re = re.compile(r"#[0-9a-fA-F]{6}\b")
    hex_hits = [
        f"line {node.lineno}: {node.value!r}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and hex_re.search(node.value)
    ]
    assert not hex_hits, f"Hardcoded hex colors found in page_cnhifi.py: {hex_hits}"

    tip_hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip" and node.args:
            arg = node.args[-1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                n_chars = len(re.sub(r"\s+", "", arg.value))
                if n_chars > 20:
                    tip_hits.append(f"line {node.lineno}: {arg.value!r} ({n_chars} chars)")
    assert not tip_hits, f"Tooltips exceeding 20 non-whitespace chars: {tip_hits}"
