"""v1.1.6 M09 unit test suite: CNHiFi Direct Master Bridge & extended DSD/WV/AIFF stream bridge."""
from __future__ import annotations

import io
from pathlib import Path
import socket
import struct
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest

from cozone.core import cnhifi_direct_bridge as CDB
from cozone.core import music_stream_bridge as MSB
from cozone.core.aggregation_models import CatalogItem, DownloadOption, SearchPage
from cozone.core.audio_quality import AudioQuality
from cozone.core.cnhifi_music_provider import CnhifiMusicProvider
from cozone.core.free_music_hub import FreeMusicTrack, ResolvedStream
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack


# ---------------------------------------------------------------------------
# Helpers: synthetic lossless binary headers & remote HTTP Range ZIP fixture
# ---------------------------------------------------------------------------


def _build_dsf_header(*, sample_rate: int = 2822400, channels: int = 2, duration_s: int = 180) -> bytes:
    dsd_chunk = b"DSD " + struct.pack("<QQQ", 28, 1024, 0)
    sample_count = sample_rate * duration_s
    fmt_chunk = b"fmt " + struct.pack("<QIIIIIIQII", 52, 1, 0, 2, channels, sample_rate, 1, sample_count, 4096, 0)
    return dsd_chunk + fmt_chunk + (b"\x00" * 128)


def _build_dff_header(*, sample_rate: int = 5644800) -> bytes:
    fs_chunk = b"FS  " + struct.pack(">QI", 4, sample_rate)
    return b"FRM8" + struct.pack(">Q", 4 + len(fs_chunk)) + b"DSD " + fs_chunk + (b"\x00" * 64)


def _build_aiff_header(*, sample_rate: int = 192000, channels: int = 2, bits_per_sample: int = 24, duration_s: int = 200) -> bytes:
    # Encode positive integer sample_rate as IEEE 754 80-bit extended big-endian
    val = int(sample_rate)
    bit_len = val.bit_length()
    exp = bit_len - 1
    exp_raw = 16383 + exp
    mantissa = val << (63 - exp)
    num_frames = sample_rate * duration_s
    comm_payload = struct.pack(">HIHHQ", channels, num_frames, bits_per_sample, exp_raw, mantissa)
    comm_chunk = b"COMM" + struct.pack(">I", len(comm_payload)) + comm_payload
    ssnd_chunk = b"SSND" + struct.pack(">III", 8, 0, 0) + (b"\x00" * 64)
    form_body = b"AIFF" + comm_chunk + ssnd_chunk
    return b"FORM" + struct.pack(">I", len(form_body)) + form_body


def _build_wavpack_header(
    *,
    sample_rate_idx: int = 13,  # 96000 Hz
    bytes_per_sample: int = 3,  # 24-bit
    mono: bool = False,
    dsd: bool = False,
    total_samples: int = 96000 * 150,
) -> bytes:
    flags = ((bytes_per_sample - 1) & 0x03) | ((1 if mono else 0) << 2) | ((sample_rate_idx & 0x0F) << 23)
    if dsd:
        flags |= 0x80000000
    # 32-byte WavPack block header
    hdr = struct.pack("<4sIHBBIIIII", b"wvpk", 64, 0x0410, 0, 0, total_samples, 0, 4096, flags, 0)
    assert len(hdr) == 32
    return hdr + (b"\x55" * 64)


def _build_tta_header(*, sample_rate: int = 96000, channels: int = 2, bits_per_sample: int = 24, duration_s: int = 120) -> bytes:
    data_len = sample_rate * duration_s
    return b"TTA1" + struct.pack("<HHHII", 1, channels, bits_per_sample, sample_rate, data_len) + (b"\x00" * 64)


def _build_tak_header() -> bytes:
    return b"tBaK" + (b"\x11" * 64)


def _make_zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def _make_range_getter(blob: bytes):
    calls: list[str] = []

    def _range_get(_url: str, range_header: str, _headers: dict[str, str]):
        calls.append(range_header)
        total = len(blob)
        assert range_header.startswith("bytes=")
        spec = range_header[6:]
        if spec.startswith("-"):
            n = int(spec[1:])
            start = max(0, total - n)
            end = total - 1
        else:
            s_p, e_p = spec.split("-", 1)
            start = int(s_p)
            end = min(int(e_p) if e_p else total - 1, total - 1)
        return blob[start : end + 1], {"content-range": f"bytes {start}-{end}/{total}"}

    return _range_get, calls


class _DummyCinemaProxy:
    def __init__(self, port: int = 49152) -> None:
        self.port = port
        self.calls: list[dict[str, object]] = []

    def register_audio_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        force_ffmpeg_wav: bool = False,
        proxy: str | None = None,
        ext: str = "",
    ) -> str:
        idx = len(self.calls) + 1
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers or {}),
                "force_ffmpeg_wav": bool(force_ffmpeg_wav),
                "proxy": proxy,
                "ext": ext,
            }
        )
        out_ext = "wav" if force_ffmpeg_wav else (ext or "flac")
        return f"http://127.0.0.1:{self.port}/audio/tok{idx}/track.{out_ext}"


# ---------------------------------------------------------------------------
# 1. parse_master_spec_from_title: DSD64/128/256/512, SACD, 24bit/192k, PCM
# ---------------------------------------------------------------------------


def test_parse_master_spec_dsd_and_sacd_variants():
    s64 = CDB.parse_master_spec_from_title("Miles Davis - Kind of Blue [SACD-DSD64] [DSF]")
    assert s64["is_dsd"] is True
    assert s64["is_sacd"] is True
    assert s64["dsd_rate_label"] == "DSD64"
    assert s64["sample_rate_hz"] == 2_822_400
    assert s64["bit_depth"] == 1
    assert s64["codec"] == "dsd"
    assert s64["tier"] == "dsd_master"
    assert "SACD" in str(s64["format_badge"]) and "DSD64" in str(s64["format_badge"])

    s128 = CDB.parse_master_spec_from_title("贝多芬第九交响曲 [DSD128 DSF 5.6MHz 母带]")
    assert s128["is_dsd"] is True
    assert s128["dsd_rate_label"] == "DSD128"
    assert s128["sample_rate_hz"] == 5_644_800
    assert s128["bit_depth"] == 1
    assert s128["format_badge"] == "DSD128"

    s256 = CDB.parse_master_spec_from_title("Yo-Yo Ma - Bach Cello Suites [DSD256 11.2MHz DFF]")
    assert s256["is_dsd"] is True
    assert s256["dsd_rate_label"] == "DSD256"
    assert s256["sample_rate_hz"] == 11_289_600
    assert s256["format_badge"] == "DSD256"

    s_mhz = CDB.parse_master_spec_from_title("林志美 1bit/2.8224MHz 发烧母带")
    assert s_mhz["is_dsd"] is True
    assert s_mhz["dsd_rate_label"] == "DSD64"
    assert s_mhz["sample_rate_hz"] == 2_822_400

    s_sacd_iso = CDB.parse_master_spec_from_title("王菲《天空》日本压片SACD原盘ISO")
    assert s_sacd_iso["is_sacd"] is True
    assert s_sacd_iso["is_dsd"] is True
    assert s_sacd_iso["dsd_rate_label"] == "DSD64"

    # SACD-sourced PCM FLAC rip stays PCM (not misclassified as native DSD)
    s_sacd_pcm = CDB.parse_master_spec_from_title("Norah Jones - Come Away With Me [SACD Rip FLAC 24bit/88.2kHz]")
    assert s_sacd_pcm["is_sacd"] is True
    assert s_sacd_pcm["is_dsd"] is False
    assert s_sacd_pcm["codec"] == "flac"
    assert s_sacd_pcm["bit_depth"] == 24
    assert s_sacd_pcm["sample_rate_hz"] == 88_200
    assert s_sacd_pcm["format_badge"] == "FLAC 24bit/88.2kHz"


def test_parse_master_spec_pcm_hires_and_lossless_chinese_english_titles():
    cases = [
        ("蔡琴《渡口》[FLAC 24bit/192kHz 母带]", "flac", 192000, 24, "FLAC 24bit/192kHz", True),
        ("周杰伦 - 叶惠美 [FLAC 24/96]", "flac", 96000, 24, "FLAC 24bit/96kHz", True),
        ("Hans Zimmer - Interstellar [WAV|48kHz/24bit]", "wav", 48000, 24, "WAV 24bit/48kHz", True),
        ("Daft Punk - RAM [WAV 24位/88.2kHz]", "wav", 88200, 24, "WAV 24bit/88.2kHz", True),
        ("张学友《吻别》[APE+CUE 整轨无损]", "ape", 0, 0, "APE", False),
        ("赵鹏《闪亮的日子》[WavPack 24bit/96kHz]", "wavpack", 96000, 24, "WV 24bit/96kHz", True),
        ("坂本龙一 Playing the Piano [AIFF 24bit/192kHz]", "aiff", 192000, 24, "AIFF 24bit/192kHz", True),
        ("Classic Demo [FLAC 16bit/44.1kHz]", "flac", 44100, 16, "FLAC 16bit/44.1kHz", False),
        ("Studio Transfer [DXD 352.8kHz]", "", 352800, 24, "DXD 24bit/352.8kHz", True),
        ("Master Recording [24bit/192kHz]", "", 192000, 24, "24bit/192kHz", True),
    ]
    for title, exp_codec, exp_sr, exp_bd, exp_badge, exp_hires in cases:
        spec = CDB.parse_master_spec_from_title(title)
        assert spec["codec"] == exp_codec, title
        assert spec["sample_rate_hz"] == exp_sr, title
        assert spec["bit_depth"] == exp_bd, title
        assert spec["format_badge"] == exp_badge, title
        assert spec["is_hires"] is exp_hires, title
        assert spec["is_lossless"] is True, title
        assert spec["is_dsd"] is False, title


def test_parse_master_spec_rejects_dates_and_24_7_false_positives():
    for plain in ("", "周杰伦 - 晴天", "Radio Paradise 24/7 Live (2024/05/12)", "Concert 1996-08-24"):
        spec = CDB.parse_master_spec_from_title(plain)
        assert spec["sample_rate_hz"] == 0, plain
        assert spec["bit_depth"] == 0, plain
        assert spec["is_dsd"] is False, plain
        assert spec["format_badge"] == "", plain


# ---------------------------------------------------------------------------
# 2. music_stream_bridge: extended extensions, MIME types, headers & archive Range
# ---------------------------------------------------------------------------


def test_music_stream_bridge_extended_lossless_exts_and_mime_mapping():
    expected_lossless = {"dsf", "dff", "wv", "tta", "tak", "aiff", "aif", "flac", "wav", "ape", "alac"}
    assert expected_lossless.issubset(MSB.LOSSLESS_AUDIO_EXTS)
    assert expected_lossless.issubset(MSB.ALL_AUDIO_EXTS)
    assert "m4a" in MSB.ALL_AUDIO_EXTS
    assert {"dsf", "dff", "ape", "wv", "tta", "tak"}.issubset(MSB.FFMPEG_WAV_TRANSCODE_EXTS)

    mime_cases = {
        ".dsf": "audio/x-dsf",
        "01. Track.DSF": "audio/x-dsf",
        ".dff": "audio/x-dff",
        "02. Track.dff": "audio/x-dff",
        ".wv": "audio/wavpack",
        "album/03. Song.WV": "audio/wavpack",
        ".aiff": "audio/aiff",
        ".aif": "audio/aiff",
        "master.aif": "audio/aiff",
        ".tta": "audio/x-tta",
        ".tak": "audio/x-tak",
        ".flac": "audio/flac",
        ".wav": "audio/wav",
        ".ape": "audio/x-ape",
        ".m4a": "audio/mp4",
    }
    for name, expected_mime in mime_cases.items():
        assert MSB.mime_type_for_audio_ext(name) == expected_mime, name

    assert MSB.is_lossless_audio_ext(".wv") is True
    assert MSB.is_lossless_audio_ext(".tta") is True
    assert MSB.is_lossless_audio_ext(".tak") is True
    assert MSB.is_lossless_audio_ext(".dsf") is True
    assert MSB.is_lossless_audio_ext(".mp3") is False
    assert MSB.is_supported_audio_ext(".m4a") is True

    # All newly recognized lossless formats outrank lossy formats
    for ext in ("dsf", "dff", "wv", "tta", "tak", "aiff", "aif"):
        assert MSB._audio_quality_rank(ext) > MSB._audio_quality_rank("m4a")


def test_music_stream_bridge_header_probes_for_dsf_dff_wv_aiff_tta_tak(tmp_path: Path):
    aiff_p = tmp_path / "m.aiff"
    aiff_p.write_bytes(_build_aiff_header(sample_rate=192000, channels=2, bits_per_sample=24, duration_s=200))
    ai = MSB.probe_audio_header_info(aiff_p)
    assert ai["codec"] == "aiff" and ai["sample_rate"] == 192000 and ai["bit_depth"] == 24 and ai["duration_ms"] == 200_000

    wv_p = tmp_path / "m.wv"
    wv_p.write_bytes(_build_wavpack_header(sample_rate_idx=13, bytes_per_sample=3, total_samples=96000 * 150))
    wi = MSB.probe_audio_header_info(wv_p)
    assert wi["codec"] == "wavpack" and wi["sample_rate"] == 96000 and wi["bit_depth"] == 24 and wi["duration_ms"] == 150_000

    wv_dsd_p = tmp_path / "dsd.wv"
    wv_dsd_p.write_bytes(_build_wavpack_header(dsd=True, total_samples=0))
    wdi = MSB.probe_audio_header_info(wv_dsd_p)
    assert wdi["codec"] == "dsd" and wdi["bit_depth"] == 1

    tta_p = tmp_path / "m.tta"
    tta_p.write_bytes(_build_tta_header(sample_rate=96000, channels=2, bits_per_sample=24, duration_s=120))
    ti = MSB.probe_audio_header_info(tta_p)
    assert ti["codec"] == "tta" and ti["sample_rate"] == 96000 and ti["bit_depth"] == 24 and ti["duration_ms"] == 120_000

    tak_p = tmp_path / "m.tak"
    tak_p.write_bytes(_build_tak_header())
    tki = MSB.probe_audio_header_info(tak_p)
    assert tki["codec"] == "tak"


def test_music_stream_bridge_remote_zip_range_filters_and_slices_dsf_dff_wv_aiff(tmp_path: Path):
    dsf_bytes = _build_dsf_header(sample_rate=2822400)
    dff_bytes = _build_dff_header(sample_rate=5644800)
    wv_bytes = _build_wavpack_header(sample_rate_idx=13, bytes_per_sample=3)
    tta_bytes = _build_tta_header(sample_rate=96000)
    tak_bytes = _build_tak_header()
    aiff_bytes = _build_aiff_header(sample_rate=96000)

    blob = _make_zip_bytes(
        [
            ("cover.jpg", b"\xff\xd8\xff" + b"\x00" * 64),
            ("01. So What.dsf", dsf_bytes),
            ("02. Blue in Green.dff", dff_bytes),
            ("03. All Blues.wv", wv_bytes),
            ("04. Flamenco Sketches.tta", tta_bytes),
            ("05. Freddie.tak", tak_bytes),
            ("06. Bonus.aiff", aiff_bytes),
            ("readme.txt", b"notes"),
        ]
    )
    range_get, calls = _make_range_getter(blob)
    entries = MSB.inspect_remote_zip_tracks("https://cdn.example/master.zip", http_range_get=range_get, file_size=len(blob))
    assert calls

    audio_by_ext = {str(e["ext"]): e for e in entries if e["is_audio"]}
    assert set(audio_by_ext.keys()) == {"dsf", "dff", "wv", "tta", "tak", "aiff"}
    assert all(e["is_lossless"] is True for e in audio_by_ext.values())
    assert audio_by_ext["dsf"]["mime"] == "audio/x-dsf"
    assert audio_by_ext["dff"]["mime"] == "audio/x-dff"
    assert audio_by_ext["wv"]["mime"] == "audio/wavpack"
    assert audio_by_ext["aiff"]["mime"] == "audio/aiff"

    # Non-audio files are NOT marked as audio
    non_audio = {str(e["basename"]): e for e in entries if not e["is_audio"]}
    assert {"cover.jpg", "readme.txt"} == set(non_audio.keys())

    # Slice and unpack the .wv track (index 2) via Range into atomic staging cache
    proxy = _DummyCinemaProxy()
    staging = tmp_path / "staging"
    res = MSB.unpack_single_zip_track_via_range(
        "https://cdn.example/master.zip",
        entries,
        track_index=2,
        filename="master.zip",
        staging_dir=staging,
        cinema_proxy=proxy,
        http_range_get=range_get,
    )
    assert res["mode"] == "cached_lossless"
    assert res["track"]["ext"] == "wv"
    assert res["mime"] == "audio/wavpack"
    assert res["force_ffmpeg_wav"] is True
    assert str(res["stream_url"]).startswith("http://127.0.0.1:49152/audio/")
    assert Path(str(res["local_path"])).read_bytes() == wv_bytes
    assert not list(staging.rglob("*.tmp"))
    assert not list(staging.rglob("*.slice.zip"))


def test_music_stream_bridge_local_zip_and_cue_with_wv_and_aiff(tmp_path: Path):
    # Local ZIP containing .wv and .aiff tracks
    zp = tmp_path / "master_pack.zip"
    zp.write_bytes(
        _make_zip_bytes(
            [
                ("01. Intro.wv", _build_wavpack_header(sample_rate_idx=13, bytes_per_sample=3)),
                ("02. Finale.aiff", _build_aiff_header(sample_rate=192000)),
            ]
        )
    )
    inspected = MSB.inspect_local_archive_or_cue(zp)
    assert inspected["kind"] == "zip_audio"
    assert inspected["codec"] == "wavpack"
    assert inspected["sample_rate"] == 96000
    assert inspected["bit_depth"] == 24
    assert [t["ext"] for t in inspected["tracks"]] == ["wv", "aiff"]

    # Local CUE referencing a .wv image must NOT crash AudioQuality WavPack hybrid guard
    cue_dir = tmp_path / "wv_cue_disc"
    cue_dir.mkdir()
    (cue_dir / "disc.wv").write_bytes(_build_wavpack_header(sample_rate_idx=13, bytes_per_sample=3, total_samples=96000 * 300))
    cue_p = cue_dir / "disc.cue"
    cue_p.write_text(
        'PERFORMER "赵鹏"\n'
        'TITLE "低音炮母带"\n'
        'FILE "disc.wv" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "船歌"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "月亮代表我的心"\n'
        '    INDEX 01 02:30:00\n',
        encoding="utf-8",
    )
    proxy = _DummyCinemaProxy()
    aud = MSB.resolve_cue_virtual_track_audition(cue_p, track_index=1, cinema_proxy=proxy)
    assert aud["mode"] == "cue_virtual_lossless"
    assert aud["mime"] == "audio/wavpack"
    assert aud["codec"] == "wavpack"
    assert aud["force_ffmpeg_wav"] is True
    assert aud["start_ms"] == 150_000
    assert aud["quality"].verified is False


def test_music_stream_bridge_direct_stream_resolves_dsf_wv_aiff_with_proxy(monkeypatch):
    detail = HiResAlbumDetail(
        site_id="cnhires",
        item_id="d1",
        title="Master Album",
        artist="Artist",
        mirrors=(
            HiResNetdiskMirror(
                platform="pan123",
                platform_label="123云盘",
                url="https://www.123pan.com/s/demo-master",
                access_code="1234",
            ),
        ),
    )
    monkeypatch.setattr(MSB, "_resolve_cdn_link", lambda *a, **kw: ("https://cdn.example/file.bin", {"Referer": "https://pan"}))

    for fname, exp_mime, exp_wav in (
        ("01. Master.dsf", "audio/x-dsf", True),
        ("01. Master.wv", "audio/wavpack", True),
        ("01. Master.aiff", "audio/aiff", False),
    ):
        proxy = _DummyCinemaProxy()
        fake_file = SimpleNamespace(name=fname, size=50_000_000, fid="f1", is_dir=False)
        res = MSB.resolve_direct_hires_stream(
            detail,
            cinema_proxy=proxy,
            list_files_fn=lambda *a, **kw: SimpleNamespace(files=[fake_file]),
        )
        assert res["mode"] == "direct_lossless"
        assert res["mime"] == exp_mime
        assert res["force_ffmpeg_wav"] is exp_wav
        assert proxy.calls[-1]["force_ffmpeg_wav"] is exp_wav
        assert str(res["stream_url"]).startswith("http://127.0.0.1:49152/audio/")


# ---------------------------------------------------------------------------
# 3. CnHifiMasterEntry & CnHifiDirectMasterBridge search / showcase / cache
# ---------------------------------------------------------------------------


def test_cnhifi_master_entry_dataclass_and_conversions():
    entry = CDB.CnHifiMasterEntry(
        entry_id="2048",
        title="Kind of Blue [SACD-DSD64]",
        artist="Miles Davis",
        album="Kind of Blue",
        format_badge="SACD DSD64",
        sample_rate_hz=2_822_400,
        bit_depth=1,
        is_dsd=True,
        dsd_rate_label="DSD64",
        cover_url="https://cdn.example/kob.jpg",
        source_url="https://hires.cnhifi.net/show/?id=2048",
        file_size_text="2.45 GB",
    )
    d = entry.to_dict()
    assert d["entry_id"] == "2048" and d["is_dsd"] is True and d["file_size_text"] == "2.45 GB"

    track = entry.to_free_music_track()
    assert isinstance(track, FreeMusicTrack)
    assert track.track_id == "cnhifi:2048"
    assert track.source == "cnhifi"
    assert track.rid == "2048"
    assert track.quality_hint == "SACD DSD64"

    item = entry.to_catalog_item()
    assert isinstance(item, CatalogItem)
    assert item.provider_id == "cnhifi_music"
    assert item.item_id == "2048"


def test_bridge_search_master_tracks_mock_provider_and_ttl_cache():
    calls = {"search": 0}

    class _MockProvider:
        def search(self, query: str, *, limit: int = 12, cancel=None, timeout: float = 2.0):
            _ = (limit, cancel, timeout)
            calls["search"] += 1
            items = (
                CatalogItem(
                    provider_id="cnhifi_music",
                    item_id="5001",
                    kind="music",
                    title=f"{query} · 渡口母带 [FLAC 24bit/192kHz]",
                    creators=("蔡琴",),
                    source_url="https://hires.cnhifi.net/show/?id=5001",
                    description="FLAC|192kHz/24bit · 1.85 GB",
                    formats=("FLAC|192kHz/24bit",),
                ),
                CatalogItem(
                    provider_id="cnhifi_music",
                    item_id="5002",
                    kind="music",
                    title=f"{query} · 交响试音 [DSD128 DSF]",
                    creators=("柏林爱乐",),
                    source_url="https://hires.cnhifi.net/show/?id=5002",
                    description="DSD128 · 4.6 GB",
                    formats=("DSD128",),
                ),
            )
            return SearchPage("cnhifi_music", items)

    bridge = CDB.CnHifiDirectMasterBridge(provider=_MockProvider(), cache_ttl_s=60.0)
    tracks1 = bridge.search_master_tracks("蔡琴", limit=10)
    assert len(tracks1) == 2
    assert all(isinstance(t, FreeMusicTrack) for t in tracks1)
    assert tracks1[0].source == "cnhifi"
    assert tracks1[0].quality_hint == "FLAC 24bit/192kHz"
    assert tracks1[1].quality_hint == "DSD128"
    assert calls["search"] == 1

    # Inspect cached rich master entry metadata
    e2 = bridge.get_cached_entry("5002")
    assert e2 is not None and e2.is_dsd is True and e2.dsd_rate_label == "DSD128" and e2.sample_rate_hz == 5_644_800
    assert e2.file_size_text == "4.6 GB"

    # Second search hits bounded RAM cache (zero extra provider calls)
    tracks2 = bridge.search_master_tracks("  蔡琴 ", limit=10)
    assert tracks2 == tracks1
    assert calls["search"] == 1
    assert bridge.stats()["search_hits"] == 1

    bridge.clear_cache()
    _ = bridge.search_master_tracks("蔡琴", limit=10)
    assert calls["search"] == 2


def test_bridge_search_bounded_timeout_does_not_block():
    cancel_seen = threading.Event()

    class _HungProvider:
        def search(self, query: str, *, cancel=None, **_kw):
            _ = query
            for _ in range(250):
                if callable(cancel) and cancel():
                    cancel_seen.set()
                    return SearchPage("cnhifi_music", ())
                time.sleep(0.02)
            return SearchPage("cnhifi_music", ())

    bridge = CDB.CnHifiDirectMasterBridge(provider=_HungProvider(), search_timeout_s=0.15)
    t0 = time.perf_counter()
    res = bridge.search_master_tracks("贝多芬")
    elapsed = time.perf_counter() - t0
    assert res == []
    assert elapsed < 0.50, f"Bounded search took too long: {elapsed:.3f}s"
    assert cancel_seen.wait(timeout=0.5), "Hung provider must receive cooperative cancel signal"


def test_bridge_search_and_showcase_cooperative_cancellation():
    cancel_seen = threading.Event()
    calls = {"count": 0}

    class _SlowProvider:
        def search(self, query: str, *, cancel=None, **_kw):
            _ = query
            calls["count"] += 1
            for _ in range(250):
                if callable(cancel) and cancel():
                    cancel_seen.set()
                    return SearchPage("cnhifi_music", ())
                time.sleep(0.02)
            return SearchPage("cnhifi_music", ())

        def browse(self, *, cancel=None, **_kw):
            return self.search("browse", cancel=cancel)

    bridge = CDB.CnHifiDirectMasterBridge(provider=_SlowProvider(), search_timeout_s=2.0)

    # Pre-cancelled stop skips provider completely
    pre_stop = threading.Event()
    pre_stop.set()
    assert bridge.search_master_tracks("蔡琴", stop=pre_stop) == []
    assert bridge.featured_master_showcase(stop=pre_stop) == []
    assert calls["count"] == 0

    # Mid-flight cancellation aborts promptly
    mid_stop = threading.Event()
    timer = threading.Timer(0.05, mid_stop.set)
    timer.start()
    try:
        t0 = time.perf_counter()
        out = bridge.search_master_tracks("王菲", stop=mid_stop)
        elapsed = time.perf_counter() - t0
    finally:
        timer.cancel()
    assert out == []
    assert elapsed < 0.35, f"Mid-flight cancel took {elapsed:.3f}s"
    assert cancel_seen.wait(timeout=0.5)


def test_bridge_featured_master_showcase_live_and_offline_fallback(monkeypatch):
    def _forbid_network(*args, **kwargs):
        raise AssertionError(f"Offline showcase attempted network I/O: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)

    # 1) Offline / unauthenticated default provider -> instant curated showcase (zero network)
    unauth_provider = CnhifiMusicProvider(account=SimpleNamespace(logged_in=False, cooldown_remaining=0))
    offline_bridge = CDB.CnHifiDirectMasterBridge(provider=unauth_provider)
    assert offline_bridge.is_configured() is True  # custom provider instance passed
    showcase = offline_bridge.featured_master_showcase(limit=12)
    assert len(showcase) == 12
    assert all(isinstance(e, CDB.CnHifiMasterEntry) for e in showcase)
    assert any(e.dsd_rate_label == "DSD64" for e in showcase)
    assert any(e.dsd_rate_label == "DSD128" for e in showcase)
    assert any(e.dsd_rate_label == "DSD256" for e in showcase)
    assert any(e.sample_rate_hz == 192000 and e.bit_depth == 24 for e in showcase)

    dsd_only = offline_bridge.featured_master_showcase(limit=12, category="dsd")
    assert dsd_only and all(e.is_dsd for e in dsd_only)

    pcm24_only = offline_bridge.featured_master_showcase(limit=12, category="hires24")
    assert pcm24_only and all((not e.is_dsd) and e.bit_depth >= 24 for e in pcm24_only)

    # 2) Live mock provider browse() overrides fallback and caches entries
    class _LiveBrowseProvider:
        def __init__(self):
            self.browse_calls = 0

        def browse(self, *, category: str = "latest", limit: int = 12, **_kw):
            _ = (category, limit)
            self.browse_calls += 1
            return SearchPage(
                "cnhifi_music",
                (
                    CatalogItem(
                        provider_id="cnhifi_music",
                        item_id="9001",
                        kind="music",
                        title="Live SACD Master [DSD256 DSF]",
                        creators=("Symphony",),
                        source_url="https://hires.cnhifi.net/show/?id=9001",
                        formats=("DSD256",),
                    ),
                ),
            )

    live_prov = _LiveBrowseProvider()
    live_bridge = CDB.CnHifiDirectMasterBridge(provider=live_prov)
    live_items = live_bridge.featured_master_showcase(limit=6)
    assert len(live_items) == 1
    assert live_items[0].entry_id == "9001"
    assert live_items[0].dsd_rate_label == "DSD256"
    assert live_items[0].sample_rate_hz == 11_289_600
    assert live_bridge.featured_master_showcase(limit=6) == live_items
    assert live_prov.browse_calls == 1


# ---------------------------------------------------------------------------
# 4. CnHifiDirectMasterBridge.resolve_master_stream end-to-end & resilience
# ---------------------------------------------------------------------------


def test_bridge_resolve_master_stream_netdisk_zip_dsf_via_range_and_proxy(tmp_path: Path, monkeypatch):
    dsf_payload = _build_dsf_header(sample_rate=2_822_400)
    zbytes = _make_zip_bytes([("01. So What.dsf", dsf_payload)])
    range_get, _calls = _make_range_getter(zbytes)
    proxy = _DummyCinemaProxy(port=51234)

    class _MockProvider:
        def detail(self, item: CatalogItem, **_kw):
            return (
                DownloadOption(
                    provider_id="cnhifi_music",
                    item_id=item.item_id,
                    option_id="netdisk-pan123-1",
                    title="123云盘 · DSD64",
                    url="https://www.123pan.com/s/demo-dsf",
                    format="netdisk",
                    mime="application/x-cozone-netdisk",
                    quality=AudioQuality(codec="dsd", container="dsd", lossless=True, label="DSD64", verified=False),
                    availability="public",
                    source_url=item.source_url,
                    is_original=True,
                    evidence=("cnhifi:netdisk", "netdisk_platform:pan123", "netdisk_pwd:8888", "cnhifi:spec:DSD64"),
                ),
            )

    monkeypatch.setattr(
        MSB,
        "_resolve_cdn_link_with_mirrors",
        lambda *a, **kw: ("https://cdn.example/kind_of_blue.zip", {}, ()),
    )
    fake_arch = SimpleNamespace(name="kind_of_blue.zip", size=len(zbytes), fid="zip1", is_dir=False)
    bridge = CDB.CnHifiDirectMasterBridge(
        provider=_MockProvider(),
        cinema_proxy=proxy,
        staging_dir=tmp_path / "hires_cache",
        list_files_fn=lambda *a, **kw: SimpleNamespace(files=[fake_arch]),
        http_range_get=range_get,
    )
    entry = CDB.BUILTIN_MASTER_SHOWCASE[1]  # Kind of Blue SACD DSD64
    resolved = bridge.resolve_master_stream(entry)
    assert resolved is not None
    assert isinstance(resolved, ResolvedStream)
    assert isinstance(resolved, CDB.CnHifiResolvedStream)
    assert resolved.url.startswith("http://127.0.0.1:51234/audio/")
    assert resolved.actual_quality == "dsd_master"
    assert resolved.codec == "dsd"
    assert resolved.mime == "audio/x-dsf"
    assert resolved.is_dsd is True
    assert resolved.dsd_rate_label == "DSD64"
    assert resolved.sample_rate_hz == 2_822_400
    assert resolved.bit_depth == 1
    assert resolved.force_ffmpeg_wav is True
    assert resolved.source == "cnhifi"
    assert Path(resolved.local_path).read_bytes() == dsf_payload


def test_bridge_resolve_master_stream_direct_public_lossless_option():
    proxy = _DummyCinemaProxy(port=52000)

    class _DirectProvider:
        def detail(self, item: CatalogItem, **_kw):
            return (
                DownloadOption(
                    provider_id="cnhifi_music",
                    item_id=item.item_id,
                    option_id="direct-wv-0",
                    title="渡口 [WV 24bit/96kHz]",
                    url="https://cdn.example/masters/ferry.wv",
                    format="wv",
                    mime="audio/wavpack",
                    quality=AudioQuality(codec="wavpack", container="wv", sample_rate=96000, bit_depth=24, lossless=True, verified=False),
                    availability="public",
                    source_url=item.source_url,
                    is_original=True,
                ),
            )

    bridge = CDB.CnHifiDirectMasterBridge(provider=_DirectProvider(), cinema_proxy=proxy)
    track = FreeMusicTrack(
        track_id="cnhifi:777",
        source="cnhifi",
        rid="777",
        title="渡口 [WV 24bit/96kHz]",
        artist="蔡琴",
        quality_hint="WV 24bit/96kHz",
    )
    res = bridge.resolve_master_stream(track)
    assert res is not None
    assert isinstance(res, ResolvedStream)
    assert res.url.startswith("http://127.0.0.1:52000/audio/")
    assert res.codec == "wavpack"
    assert res.mime == "audio/wavpack"
    assert res.actual_quality == "hires"
    assert res.sample_rate_hz == 96000
    assert res.bit_depth == 24
    assert res.force_ffmpeg_wav is True


def test_bridge_resolve_master_stream_cross_source_hedged_resolver_hook():
    class _CrossSourceProvider:
        def search(self, query: str, **_kw):
            if "渡口" in query:
                return SearchPage(
                    "cnhifi_music",
                    (
                        CatalogItem(
                            provider_id="cnhifi_music",
                            item_id="8080",
                            kind="music",
                            title="渡口 [FLAC 24bit/192kHz]",
                            creators=("蔡琴",),
                            source_url="https://hires.cnhifi.net/show/?id=8080",
                            formats=("FLAC 24bit/192kHz",),
                        ),
                    ),
                )
            return SearchPage("cnhifi_music", ())

        def detail(self, item: CatalogItem, **_kw):
            return HiResAlbumDetail(
                site_id="cnhires",
                item_id=item.item_id,
                title=item.title,
                artist="蔡琴",
                spec_badge="FLAC 24bit/192kHz",
                tracks=(HiResTrack(index=1, title="渡口"),),
                mirrors=(HiResNetdiskMirror("quark", "夸克网盘", "https://pan.quark.cn/s/demo", "abcd"),),
            )

    def _fake_stream_resolver(detail: HiResAlbumDetail, **_kw):
        return {
            "mode": "direct_lossless",
            "stream_url": "http://127.0.0.1:55555/audio/abc/track.flac",
            "mime": "audio/flac",
            "headers": {},
            "track": {"index": 1, "title": "渡口", "name": "01. 渡口.flac", "ext": "flac", "size": 90_000_000},
            "quality": AudioQuality(codec="flac", container="flac", sample_rate=192000, bit_depth=24, lossless=True, verified=False),
            "platform": "quark",
            "force_ffmpeg_wav": False,
        }

    bridge = CDB.CnHifiDirectMasterBridge(
        provider=_CrossSourceProvider(),
        stream_resolver=_fake_stream_resolver,
        auto_probe_on_hub_play=True,
    )
    hedged_cb = bridge.as_lossless_resolver()

    # Cross-source QQ track matches CNHiFi 24bit/192kHz master cleanly
    qq_track = FreeMusicTrack(
        track_id="qq:001",
        source="qq",
        rid="001",
        title="渡口",
        artist="蔡琴",
    )
    resolved = hedged_cb(qq_track, "dsd_master")
    assert resolved is not None
    assert isinstance(resolved, ResolvedStream)
    assert resolved.url == "http://127.0.0.1:55555/audio/abc/track.flac"
    assert resolved.actual_quality == "hires"
    assert resolved.sample_rate_hz == 192000
    assert resolved.bit_depth == 24
    assert resolved.source == "cnhifi"

    # Unrelated track returns None fast without false match
    unrelated = FreeMusicTrack(track_id="qq:999", source="qq", rid="999", title="完全不相关的歌", artist="未知")
    assert hedged_cb(unrelated, "hires") is None


def test_bridge_resolve_master_stream_offline_unconfigured_returns_none_fast(monkeypatch):
    def _forbid_network(*args, **kwargs):
        raise AssertionError(f"Offline bridge attempted network call: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)

    # Default bridge with logged-out account
    import cozone.core.cnhifi_music_provider as CMP

    monkeypatch.setattr(CMP, "active_account", lambda: SimpleNamespace(logged_in=False, cooldown_remaining=0))
    bridge = CDB.CnHifiDirectMasterBridge()
    assert bridge.is_configured() is False

    t0 = time.perf_counter()
    assert bridge.search_master_tracks("蔡琴") == []
    assert bridge.resolve_master_stream(CDB.BUILTIN_MASTER_SHOWCASE[0]) is None
    assert bridge.resolve_master_stream(FreeMusicTrack("qq:1", "qq", "1", "渡口", "蔡琴")) is None
    assert bridge.resolve_master_stream(FreeMusicTrack("cnhifi:1001", "cnhifi", "1001", "渡口", "蔡琴")) is None
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.10, f"Offline unconfigured bridge blocked for {elapsed:.3f}s"


def test_bridge_resolve_master_stream_needs_auth_preview_guard_timeout_and_cancel():
    # 1) needs_auth & preview-only return None when allow_audition_fallback=False
    class _AuthAndPreviewProvider:
        def detail(self, item: CatalogItem, **_kw):
            if item.item_id == "auth":
                return (
                    DownloadOption(
                        provider_id="cnhifi_music",
                        item_id="auth",
                        option_id="needs-auth",
                        title="Locked",
                        availability="needs_auth",
                    ),
                )
            return (
                DownloadOption(
                    provider_id="cnhifi_music",
                    item_id=item.item_id,
                    option_id="audition-0",
                    title="Preview",
                    url="https://cdn.example/preview.mp3",
                    format="mp3",
                    mime="audio/mpeg",
                    availability="preview",
                ),
            )

    b_strict = CDB.CnHifiDirectMasterBridge(provider=_AuthAndPreviewProvider(), allow_audition_fallback=False)
    assert b_strict.resolve_master_stream({"entry_id": "auth", "title": "Locked"}) is None
    assert b_strict.resolve_master_stream({"entry_id": "prev", "title": "Preview Album"}) is None

    # With allow_audition_fallback=True, audition_fallback is permitted and tagged fallback_used=True
    b_preview = CDB.CnHifiDirectMasterBridge(provider=_AuthAndPreviewProvider(), allow_audition_fallback=True)
    prev_res = b_preview.resolve_master_stream({"entry_id": "prev", "title": "Preview Album"})
    assert prev_res is not None
    assert prev_res.url == "https://cdn.example/preview.mp3"
    assert prev_res.fallback_used is True
    assert prev_res.actual_quality == "standard"

    # 2) Hung detail() aborts cleanly within resolve_timeout_s & on stop Event
    class _HungDetailProvider:
        def detail(self, item: CatalogItem, *, cancel=None, **_kw):
            _ = item
            for _ in range(250):
                if callable(cancel) and cancel():
                    return ()
                time.sleep(0.02)
            return ()

    b_hung = CDB.CnHifiDirectMasterBridge(provider=_HungDetailProvider(), resolve_timeout_s=0.15)
    t0 = time.perf_counter()
    assert b_hung.resolve_master_stream({"entry_id": "h1", "title": "Hung"}) is None
    assert (time.perf_counter() - t0) < 0.45

    stop_ev = threading.Event()
    tmr = threading.Timer(0.05, stop_ev.set)
    tmr.start()
    try:
        t1 = time.perf_counter()
        assert b_hung.resolve_master_stream({"entry_id": "h2", "title": "CancelMe"}, stop=stop_ev, timeout_s=2.0) is None
        assert (time.perf_counter() - t1) < 0.35
    finally:
        tmr.cancel()
