"""S16 TDD regression suite: CNHiFi 24/7 lossless FLAC audiophile radio matrix & multi-encoding virtual CUE seek."""
from __future__ import annotations

import ast
import io
from pathlib import Path
import re
import struct
from types import SimpleNamespace
import zipfile

import pytest

from cozone.core import cnhifi_music_provider as CMP
from cozone.core import music_stream_bridge as MSB
from cozone.core import settings as S
from cozone.gui.studio import page_cnhifi as PC

REPO_ROOT = Path(__file__).resolve().parents[1]


def _srgb_channel(c: int) -> float:
    v = c / 255.0
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4


def _wcag_contrast(fg, bg) -> float:
    from PySide6.QtGui import QColor

    c1 = QColor(fg)
    c2 = QColor(bg)
    l1 = 0.2126 * _srgb_channel(c1.red()) + 0.7152 * _srgb_channel(c1.green()) + 0.0722 * _srgb_channel(c1.blue())
    l2 = 0.2126 * _srgb_channel(c2.red()) + 0.7152 * _srgb_channel(c2.green()) + 0.0722 * _srgb_channel(c2.blue())
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _build_flac_header_bytes(*, sample_rate: int = 44100, channels: int = 2, bits_per_sample: int = 16, total_samples: int = 44100 * 600) -> bytes:
    """Build a valid minimal FLAC binary header with an exact 34-byte STREAMINFO metadata block."""
    block_header = bytes([0x80, 0x00, 0x00, 34])  # is_last=1, type=0 (STREAMINFO), length=34
    sizes = struct.pack(">HH", 4096, 4096) + b"\x00\x00\x00\x00\x00\x00"  # 10 bytes
    packed = (
        ((sample_rate & 0xFFFFF) << 44)
        | (((channels - 1) & 0x7) << 41)
        | (((bits_per_sample - 1) & 0x1F) << 36)
        | (total_samples & 0xFFFFFFFFF)
    )
    md5_stub = b"\x11" * 16
    streaminfo = sizes + packed.to_bytes(8, "big") + md5_stub
    assert len(streaminfo) == 34
    return b"fLaC" + block_header + streaminfo + b"\x00" * 512


def _build_wav_header_bytes(*, sample_rate: int = 48000, channels: int = 2, bits_per_sample: int = 24, duration_s: int = 480) -> bytes:
    """Build a valid RIFF/WAVE header declaring exact PCM byte_rate and data chunk length."""
    block_align = channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align
    data_size = byte_rate * duration_s
    fmt_payload = struct.pack("<HHIIHH", 1, channels, sample_rate, byte_rate, block_align, bits_per_sample)
    riff_size = 4 + (8 + len(fmt_payload)) + (8 + 256)
    return (
        b"RIFF"
        + struct.pack("<I", riff_size)
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt_payload))
        + fmt_payload
        + b"data"
        + struct.pack("<I", data_size)
        + b"\x00" * 256
    )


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


# ---------------------------------------------------------------------------
# 1. BUILTIN_AUDIOPHILE_RADIOS 12+ Station Matrix & Automatic Failover
# ---------------------------------------------------------------------------

def test_builtin_audiophile_radios_matrix_and_provider_browse():
    radios = CMP.BUILTIN_AUDIOPHILE_RADIOS
    assert len(radios) >= 12
    assert PC.BUILTIN_AUDIOPHILE_RADIOS == radios

    ids = {r.station_id for r in radios}
    expected_ids = {
        "rp_main_flac",
        "rp_mellow_flac",
        "rp_rock_flac",
        "rp_global_flac",
        "somafm_groovesalad",
        "somafm_dronezone",
        "somafm_lush",
        "somafm_jazz",
        "somafm_folkfwd",
        "somafm_defcon",
        "radio_swiss_classic",
        "radio_swiss_jazz",
    }
    assert expected_ids.issubset(ids)

    flac_radios = [r for r in radios if r.lossless and r.codec.upper() == "FLAC"]
    assert len(flac_radios) >= 4
    assert all(r.encoding == "FLAC Lossless" for r in flac_radios[:4])
    assert len(CMP.list_audiophile_radios(lossless_only=True)) >= 4

    for st in radios:
        assert st.url.startswith("https://")
        assert len(st.fallback_urls) >= 2
        assert all(u.startswith("https://") for u in st.fallback_urls)
        assert len(st.tags) >= 2
        assert st["url"] == st.url
        assert st.get("encoding") == st.encoding
        assert "codec" in st

    # CnhifiMusicProvider.browse(category="radio") works offline with zero VIP login
    provider = CMP.CnhifiMusicProvider(account=SimpleNamespace(logged_in=False, cooldown_remaining=0))
    page = provider.browse(category="radio", limit=20)
    assert len(page.items) >= 12
    assert not page.warnings
    assert any("FLAC Lossless" in it.formats for it in page.items)

    # Automatic failover: first backup URL on same station, then same-genre peer station
    jazz_st = CMP.get_audiophile_radio("somafm_jazz")
    assert jazz_st is not None
    step1 = CMP.pick_backup_audiophile_radio(jazz_st, failed_urls=[jazz_st.url])
    assert step1 is not None
    assert step1[0].station_id == "somafm_jazz"
    assert step1[1] == jazz_st.fallback_urls[0]

    step2 = CMP.pick_backup_audiophile_radio(jazz_st, failed_urls=jazz_st.all_stream_urls)
    assert step2 is not None
    assert step2[0].station_id == "radio_swiss_jazz"
    assert step2[0].genre == "jazz"


# ---------------------------------------------------------------------------
# 2. Multi-Encoding CUE (UTF-8-SIG / GB18030 / Big5 / Shift-JIS) & 75fps Seek
# ---------------------------------------------------------------------------

def test_cue_75fps_millisecond_precision_and_flac_wav_header_duration(tmp_path: Path):
    # Exact 75 frames/second conversion checks
    assert MSB.cue_timecode_to_ms("00:00:00") == 0
    assert MSB.cue_timecode_to_ms("00:00:15") == 200
    assert MSB.cue_timecode_to_ms("00:00:30") == 400
    assert MSB.cue_timecode_to_ms("00:00:45") == 600
    assert MSB.cue_timecode_to_ms("00:00:50") == 667
    assert MSB.cue_timecode_to_ms("04:36:30") == 276_400
    assert MSB.cue_timecode_to_ms(10, 5, 60) == 605_800

    for bad_tc in ("00:00:75", "01:60:00", "bad:time"):
        with pytest.raises(MSB.ArchiveParseError) as exc_info:
            MSB.cue_timecode_to_ms(bad_tc)
        assert exc_info.value.code == "malformed_cue"

    # Whole-track FLAC & WAV header duration probes (zero FFmpeg / zero splitting)
    flac_file = tmp_path / "master.flac"
    flac_file.write_bytes(_build_flac_header_bytes(sample_rate=96000, total_samples=96000 * 540))
    assert MSB.probe_audio_duration_ms(flac_file) == 540_000

    wav_file = tmp_path / "master.wav"
    wav_file.write_bytes(_build_wav_header_bytes(sample_rate=48000, channels=2, bits_per_sample=24, duration_s=420))
    assert MSB.probe_audio_duration_ms(wav_file) == 420_000


def test_cue_multi_encoding_utf8sig_gb18030_big5_shiftjis_and_virtual_ranges(tmp_path: Path):
    # Prepare a single-image 600s (10:00.000) FLAC file
    img_dir = tmp_path / "single_image_album"
    img_dir.mkdir()
    flac_path = img_dir / "disc.flac"
    flac_path.write_bytes(_build_flac_header_bytes(sample_rate=44100, total_samples=44100 * 600))

    cases = [
        (
            "utf-8-sig",
            b"\xef\xbb\xbf"
            + (
                'PERFORMER "蔡琴"\n'
                'TITLE "民歌蔡琴母带版"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "被遗忘的时光"\n'
                '    PERFORMER "蔡琴"\n'
                '    INDEX 01 00:00:00\n'
                '  TRACK 02 AUDIO\n'
                '    TITLE "渡口"\n'
                '    PERFORMER "蔡琴 & 鼓诗乐团"\n'
                '    INDEX 01 03:20:15\n'
                '  TRACK 03 AUDIO\n'
                '    TITLE "恰似你的温柔"\n'
                '    INDEX 01 06:45:45\n'
            ).encode("utf-8"),
            "被遗忘的时光",
            "渡口",
            "恰似你的温柔",
            "蔡琴 & 鼓诗乐团",
        ),
        (
            "gb18030",
            (
                'PERFORMER "张学友"\n'
                'TITLE "吻别华语发烧精选"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "吻别"\n'
                '    PERFORMER "张学友"\n'
                '    INDEX 01 00:00:00\n'
                '  TRACK 02 AUDIO\n'
                '    TITLE "情网"\n'
                '    PERFORMER "张学友"\n'
                '    INDEX 01 03:20:15\n'
                '  TRACK 03 AUDIO\n'
                '    TITLE "一路上有你"\n'
                '    INDEX 01 06:45:45\n'
            ).encode("gb18030"),
            "吻别",
            "情网",
            "一路上有你",
            "张学友",
        ),
        (
            "big5",
            (
                'PERFORMER "蔡琴"\n'
                'TITLE "臺灣發燒原盤典藏專輯"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "被遺忘的時光"\n'
                '    PERFORMER "蔡琴"\n'
                '    INDEX 01 00:00:00\n'
                '  TRACK 02 AUDIO\n'
                '    TITLE "讀你（經典發燒錄音）"\n'
                '    PERFORMER "蔡琴"\n'
                '    INDEX 01 03:20:15\n'
                '  TRACK 03 AUDIO\n'
                '    TITLE "恰似你的溫柔"\n'
                '    INDEX 01 06:45:45\n'
            ).encode("big5"),
            "被遺忘的時光",
            "讀你（經典發燒錄音）",
            "恰似你的溫柔",
            "蔡琴",
        ),
        (
            "shift_jis",
            (
                'PERFORMER "宇多田ヒカル"\n'
                'TITLE "ファーストラヴ・リマスター"\n'
                'FILE "disc.flac" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "オートマティック"\n'
                '    PERFORMER "宇多田ヒカル"\n'
                '    INDEX 01 00:00:00\n'
                '  TRACK 02 AUDIO\n'
                '    TITLE "ファースト・ラヴ"\n'
                '    PERFORMER "宇多田ヒカル"\n'
                '    INDEX 01 03:20:15\n'
                '  TRACK 03 AUDIO\n'
                '    TITLE "タイム・ウィル・テル"\n'
                '    INDEX 01 06:45:45\n'
            ).encode("cp932"),
            "オートマティック",
            "ファースト・ラヴ",
            "タイム・ウィル・テル",
            "宇多田ヒカル",
        ),
    ]

    for expected_enc, raw_bytes, t1, t2, t3, perf2 in cases:
        cue_file = img_dir / f"test_{expected_enc}.cue"
        cue_file.write_bytes(raw_bytes)
        parsed = MSB.parse_virtual_cue_tracks(raw_bytes, cue_path=cue_file)
        assert parsed["encoding"] == expected_enc
        tracks = parsed["tracks"]
        assert len(tracks) == 3
        assert [tr["title"] for tr in tracks] == [t1, t2, t3]
        assert tracks[1]["performer"] == perf2

        # Exact 75fps boundaries: 00:00:00 -> 0ms, 03:20:15 -> 200_200ms, 06:45:45 -> 405_600ms, end -> 600_000ms
        assert tracks[0]["start_ms"] == 0
        assert tracks[0]["end_ms"] == 200_200
        assert tracks[0]["duration_ms"] == 200_200
        assert tracks[1]["start_ms"] == 200_200
        assert tracks[1]["end_ms"] == 405_600
        assert tracks[1]["duration_ms"] == 205_400
        assert tracks[2]["start_ms"] == 405_600
        assert tracks[2]["end_ms"] == 600_000
        assert tracks[2]["duration_ms"] == 194_400

        # Direct virtual track audition resolves exact start_ms/end_ms without creating split files
        aud = MSB.resolve_cue_virtual_track_audition(cue_file, track_index=1)
        assert aud["mode"] == "cue_virtual_lossless"
        assert aud["start_ms"] == 200_200
        assert aud["end_ms"] == 405_600
        assert Path(aud["local_path"]).resolve() == flac_path.resolve()

    # Also test unextracted .zip with embedded Big5 CUE + FLAC header probe
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("disc.cue", cases[2][1])
        zf.writestr("disc.flac", flac_path.read_bytes())
    zip_path = tmp_path / "big5_single_image.zip"
    zip_path.write_bytes(zbuf.getvalue())
    zparsed = MSB.inspect_local_archive_or_cue(zip_path)
    assert zparsed["kind"] == "zip_cue"
    assert zparsed["encoding"] == "big5"
    assert zparsed["tracks"][2]["start_ms"] == 405_600
    assert zparsed["tracks"][2]["end_ms"] == 600_000


# ---------------------------------------------------------------------------
# 3. CnHifiStandalonePage: 24/7 Radio Zone, Failover & Virtual CUE Click-to-Seek
# ---------------------------------------------------------------------------

def test_page_cnhifi_radio_zone_instant_play_failover_and_virtual_cue_seek(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    emitted: list[dict] = []
    page.play_stream_requested.connect(emitted.append)
    try:
        # 1) Switch to "24/7 无损电台" category pill
        assert ("radio", "24/7 无损电台") in PC.CNHIFI_CATEGORIES
        assert "radio" in page._cat_buttons
        page._cat_buttons["radio"].click()
        app.processEvents()

        assert page._active_category == "radio"
        assert not page.radio_quick_bar.isHidden()
        assert page.album_model.rowCount() >= 12

        # Toggle FLAC-only filter -> 4 Radio Paradise FLAC Lossless channels, then toggle off -> 12+
        page.radio_flac_only_btn.click()
        app.processEvents()
        assert page.album_model.rowCount() >= 4
        assert all(page.album_model.item_at(i).lossless for i in range(page.album_model.rowCount()))
        page.radio_flac_only_btn.click()
        app.processEvents()
        assert page.album_model.rowCount() >= 12

        # 2) Click first radio card -> instant zero-wait play_stream_requested emission
        idx0 = page.album_model.index(0, 0)
        page._on_grid_clicked(idx0)
        app.processEvents()
        assert len(emitted) == 1
        p0 = emitted[-1]
        assert p0["is_live_radio"] is True
        assert p0["station_id"] == "rp_main_flac"
        assert p0["url"] == "https://stream.radioparadise.com/flacm"
        assert p0["codec"] == "FLAC"
        assert p0["spec_badge"] == "FLAC Lossless"
        assert p0["failover_kind"] == "direct"
        assert page.radio_failover_btn.isEnabled()

        # Simulate stream drop -> reconnects to backup mirror URL first, then switches to peer station
        p1 = page.handle_radio_stream_error()
        assert p1 is not None
        assert p1["station_id"] == "rp_main_flac"
        assert p1["failover_kind"] == "backup_url"
        assert p1["url"] == "https://stream.radioparadise.com/flac"

        page.handle_radio_stream_error()  # exhaust 2nd fallback url (aac-320)
        p3 = page.handle_radio_stream_error()  # now switches to peer audiophile station!
        assert p3 is not None
        assert p3["failover_kind"] == "peer_station"
        assert p3["station_id"] != "rp_main_flac"

        # 3) Open local Big5 CUE + whole-track WAV in CnHifiStandalonePage -> click Track 2 -> direct start_ms seek
        cue_dir = tmp_path / "wav_cue_album"
        cue_dir.mkdir()
        wav_p = cue_dir / "concert.wav"
        wav_p.write_bytes(_build_wav_header_bytes(duration_s=360))
        cue_p = cue_dir / "concert.cue"
        cue_p.write_bytes(
            (
                'PERFORMER "蔡琴"\n'
                'TITLE "現場發燒原盤"\n'
                'FILE "concert.wav" WAVE\n'
                '  TRACK 01 AUDIO\n'
                '    TITLE "序曲"\n'
                '    INDEX 01 00:00:00\n'
                '  TRACK 02 AUDIO\n'
                '    TITLE "月光小夜曲"\n'
                '    PERFORMER "蔡琴"\n'
                '    INDEX 01 02:10:30\n'
            ).encode("big5")
        )
        detail = page.open_local_cue(cue_p)
        app.processEvents()
        assert page._stack.currentIndex() == 1
        assert len(detail.tracks) == 2
        assert detail.tracks[0].duration_sec == 130
        assert detail.tracks[1].duration_sec == 230
        assert len(page.detail_view._track_rows) == 2

        emitted.clear()
        # Click track 2 row button directly in detail_view
        page.detail_view._track_rows[1].clicked.emit(1)
        app.processEvents()
        assert len(emitted) == 1
        cue_play = emitted[-1]
        assert cue_play["title"] == "月光小夜曲"
        assert cue_play["start_ms"] == 130_400
        assert cue_play["cue_start_ms"] == 130_400
        assert cue_play["end_ms"] == 360_000
        assert cue_play["cue_end_ms"] == 360_000
        assert Path(cue_play["raw_local_path"]).resolve() == wav_p.resolve()
        assert len(cue_play["cue_tracks"]) == 2
        # Verify zero extra split audio files were created in cue_dir
        assert [p.name for p in sorted(cue_dir.iterdir())] == ["concert.cue", "concert.wav"]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        app.processEvents()


# ---------------------------------------------------------------------------
# 4. 4-Theme WCAG >= 4.5:1, 940x620 Narrow Audit, Screenshots & Hygiene Gates
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("theme_name", ["obsidian", "midnight", "alabaster", "paper"])
def test_s16_4theme_wcag_940x620_radio_render_and_clean_teardown(tmp_path: Path, monkeypatch, theme_name: str):
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtWidgets import QApplication
    from cozone.gui.studio.theme import studio_theme

    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    prev_theme = studio_theme.name
    baseline_top_levels = {id(w) for w in QApplication.topLevelWidgets() if w.isVisible()}
    try:
        studio_theme.apply(theme_name, app=app)
        page.resize(940, 620)
        page.show()
        page.select_category("radio")
        page.play_audiophile_radio("rp_main_flac")
        app.processEvents()

        # WCAG >= 4.5:1 checks on all new radio spec badges, LIVE/ON AIR badges, and radio quick bar
        for badge_txt in ("FLAC Lossless", "256k Audiophile", "128k AAC Audiophile", "128k Audiophile"):
            fg, bg, _bd = PC._themed_spec_badge_colors(badge_txt)
            assert _wcag_contrast(fg, bg) >= 4.5, f"{theme_name} {badge_txt} contrast < 4.5"

        for active_state in (False, True):
            lfg, lbg, _lbd = PC._themed_live_badge_colors(active=active_state)
            assert _wcag_contrast(lfg, lbg) >= 4.5, f"{theme_name} live badge(active={active_state}) contrast < 4.5"

        r_bg = QColor(studio_theme.token("card"))
        r_fg = PC._ensure_wcag_fg(QColor(studio_theme.token("text")), r_bg, min_ratio=4.5)
        r_muted = PC._ensure_wcag_fg(QColor(studio_theme.token("muted")), r_bg, min_ratio=4.5)
        assert _wcag_contrast(r_fg, r_bg) >= 4.5
        assert _wcag_contrast(r_muted, r_bg) >= 4.5

        # 940x620 horizontal bounds check on header & radio quick-bar controls
        for widget in (
            page.search_input,
            page.search_btn,
            page.login_btn,
            page.netdisk_btn,
            page.quality_segment,
            page.radio_flac_only_btn,
            page.radio_failover_btn,
        ):
            tl = widget.mapTo(page, widget.rect().topLeft())
            assert tl.x() >= 0
            assert tl.x() + widget.width() <= 942, f"{widget} overflowed 940px in {theme_name}"

        img = QImage(940, 620, QImage.Format_ARGB32)
        img.fill(QColor(studio_theme.token("bg")))
        page.render(img)

        screens_dir = Path(r"D:\cozone-build\verify-110\screens")
        if theme_name in ("obsidian", "paper") and screens_dir.parent.exists():
            screens_dir.mkdir(parents=True, exist_ok=True)
            out_png = screens_dir / f"S16_cnhifi_{theme_name}.png"
            assert img.save(str(out_png), "PNG")
            assert out_png.is_file() and out_png.stat().st_size > 4096

        # Leave page -> hideEvent + shutdown must reclaim all workers and leave 0 orphan popups
        page.hide()
        app.processEvents()
        assert not page._workers
        assert not page._cover_workers

        after_top_levels = [
            w for w in QApplication.topLevelWidgets() if w.isVisible() and id(w) not in baseline_top_levels and w is not page
        ]
        assert not after_top_levels, f"Orphan visible top-level popups remained: {after_top_levels}"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        studio_theme.apply(prev_theme, app=app)
        app.processEvents()


def test_s16_touched_files_tooltips_and_pure_utf8_lf_hygiene():
    from tools import privacy_gate

    touched = [
        REPO_ROOT / "cozone" / "gui" / "studio" / "page_cnhifi.py",
        REPO_ROOT / "cozone" / "core" / "cnhifi_music_provider.py",
        REPO_ROOT / "cozone" / "core" / "music_stream_bridge.py",
        Path(__file__).resolve(),
    ]
    needles = privacy_gate.words()
    for fp in touched:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF line endings found in {fp.name}"
        raw.decode("utf-8")
        if needles:
            assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {fp.name}"

    # Verify every literal setToolTip(...) in page_cnhifi.py has <= 20 non-whitespace characters
    tree = ast.parse((REPO_ROOT / "cozone" / "gui" / "studio" / "page_cnhifi.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                visible = re.sub(r"\s+", "", node.args[0].value)
                assert len(visible) <= 20, f"setToolTip > 20 chars at line {node.lineno}: {node.args[0].value!r}"
