"""Offline unit tests for M11 Open 24-bit Archival Hi-Res Sources & Universal Acoustic Reference Bench.

HEARING SAFETY: Every WAV test inspects bytes/headers/samples on disk ONLY.
Audio is NEVER played to real hardware.
"""
from __future__ import annotations

from array import array
import json
import math
import os
from pathlib import Path
import re
import struct
import sys
from urllib.parse import parse_qs, urlsplit
import wave

import pytest

from cozone.core import durable
from cozone.core import music_hires_open_sources as H
from cozone.core import music_providers as M
from cozone.core.audio_quality import inspect_audio_file
from cozone.core.media_transport import MediaCancelled, MetadataResponse


def _decode_stereo_24le(path: Path) -> tuple[int, list[int], list[int]]:
    """Read a 24-bit stereo WAV file from disk into signed left/right integer sample lists."""
    with wave.open(str(path), "rb") as wf:
        assert wf.getnchannels() == 2
        assert wf.getsampwidth() == 3
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    nsamples = len(raw) // 3
    padded = bytearray(nsamples * 4)
    padded[1::4] = raw[0::3]
    padded[2::4] = raw[1::3]
    padded[3::4] = raw[2::3]
    arr = array("i")
    arr.frombytes(padded)
    if sys.byteorder != "little":
        arr.byteswap()
    left = [v >> 8 for v in arr[0::2]]
    right = [v >> 8 for v in arr[1::2]]
    return sr, left, right


class _RouterHttp:
    """Offline mock transport keyed by URL substring or ordered queue."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def __call__(self, url: str, timeout: float = 15.0):
        self.calls.append(url)
        for key, value in self.routes.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(f"Unexpected mock URL: {url}")


# ==============================================================================
# Part 1: Open 24-bit Archival Hi-Res Discovery (Internet Archive)
# ==============================================================================


def test_provider_construction_is_inert_and_exposes_catalog_hooks(monkeypatch):
    monkeypatch.setattr(H, "fetch_document", lambda *_a, **_k: pytest.fail("network called on init"))
    monkeypatch.setattr(M, "fetch_document", lambda *_a, **_k: pytest.fail("network called on init"))

    direct = H.OpenHiResArchiveProvider()
    via_hook = M.open_hires_archive_provider()
    via_factory = M.create_music_provider("open_hires_archive")

    assert direct.info.id == "open_hires_archive"
    assert direct.info.kind == "music"
    assert via_hook.info == direct.info
    assert isinstance(via_factory, H.OpenHiResArchiveProvider)
    assert M.OpenHiResArchiveProvider is H.OpenHiResArchiveProvider
    assert M.get_music_provider_class("open_hires_archive") is H.OpenHiResArchiveProvider

    catalog = M.music_provider_catalog()
    assert "open_hires_archive" in catalog
    assert "archive_music" in catalog
    assert "live_music_archive" in catalog
    assert "commons_music" in catalog


def test_soundboard_24bit_flac_query_and_track_extraction():
    search_resp = {
        "response": {
            "numFound": 1,
            "docs": [
                {
                    "identifier": "gd1977-05-08.sbd.24bit",
                    "title": "Grateful Dead Live at Barton Hall (24/48 SBD)",
                    "creator": "Grateful Dead",
                    "collection": ["GratefulDead", "etree"],
                    "year": 1977,
                    "format": ["24bit Flac", "VBR MP3"],
                    "licenseurl": "https://creativecommons.org/licenses/by-nc-sa/4.0/",
                }
            ],
        }
    }
    meta_resp = {
        "d1": "evil-internal.local",
        "dir": "/private/secret",
        "metadata": {
            "identifier": "gd1977-05-08.sbd.24bit",
            "title": "Grateful Dead Live at Barton Hall",
            "creator": "Grateful Dead",
            "collection": ["etree"],
            "lineage": "Master SBD Reel > 24-bit/48kHz FLAC",
        },
        "files": [
            {
                "name": "gd77-05-08d1t01.flac",
                "source": "original",
                "format": "24bit Flac",
                "title": "New Minglewood Blues",
                "length": "294.5",
                "size": "52428800",
            },
            {
                "name": "gd77-05-08d1t01.mp3",
                "source": "derivative",
                "format": "VBR MP3",
                "title": "New Minglewood Blues",
                "length": "294.5",
                "size": "6200000",
            },
            {
                "name": "gd77-05-08d1t02_24b96k.flac",
                "source": "original",
                "format": "24bit Flac",
                "title": "Loser",
                "length": "07:15",
                "size": "134217728",
            },
        ],
    }
    router = _RouterHttp(
        {
            "advancedsearch.php": json.dumps(search_resp).encode("utf-8"),
            "/metadata/gd1977-05-08.sbd.24bit": json.dumps(meta_resp),
        }
    )
    provider = H.OpenHiResArchiveProvider(http_get=router)
    tracks = provider.search_soundboard_concerts('Grateful "Dead" \\Live')

    # Verify Lucene query targets etree + 24bit Flac + soundboard and escapes quotes/backslashes
    search_params = parse_qs(urlsplit(router.calls[0]).query)
    q = search_params["q"][0]
    assert "collection:(etree)" in q
    assert 'format:"24bit Flac"' in q
    assert "soundboard" in q.lower()
    assert 'Grateful \\"Dead\\" \\\\Live' in q

    # Only the 2 .flac tracks should be returned (.mp3 strictly excluded), 24/96 sorted ahead of 24/48
    assert len(tracks) == 2
    assert all(isinstance(t, H.OpenHiResTrack) for t in tracks)
    assert all(t.container == "FLAC" and t.verified_header is False for t in tracks)

    t96, t48 = tracks[0], tracks[1]
    assert t96.title == "Loser"
    assert t96.bit_depth == 24 and t96.sample_rate == 96000
    assert t96.duration_s == 435.0
    assert t96.is_hires_hint is True
    assert t96.spec_badge == "24bit / 96kHz FLAC"
    assert t96.download_url == "https://archive.org/download/gd1977-05-08.sbd.24bit/gd77-05-08d1t02_24b96k.flac"

    assert t48.title == "New Minglewood Blues"
    assert t48.bit_depth == 24 and t48.sample_rate == 48000
    assert t48.spec_badge == "24bit / 48kHz FLAC"
    assert t48.collection == "etree"
    assert "evil-internal" not in t48.download_url


def test_classical_jazz_georgeblood_and_audio_music_24bit_96khz_queries():
    search_resp = {
        "response": {
            "numFound": 2,
            "docs": [
                {
                    "identifier": "78_beethoven-symphony-5_gbia0012345",
                    "title": "Beethoven Symphony No. 5 (24-bit/96kHz Transfer)",
                    "creator": ["Berlin Philharmonic", "Wilhelm Furtwangler"],
                    "collection": ["georgeblood", "78rpm"],
                    "year": "1937",
                },
                {
                    "identifier": "jazz-quartet-hi-res-2024",
                    "title": "Midnight Acoustic Quartet",
                    "creator": "Blue Note Archival Ensemble",
                    "collection": ["audio_music"],
                    "year": 2024,
                },
            ],
        }
    }
    meta_gb = {
        "metadata": {
            "identifier": "78_beethoven-symphony-5_gbia0012345",
            "collection": ["georgeblood"],
            "transferer": "George Blood Audio 96kHz 24-bit",
        },
        "files": [
            {
                "name": "01_beethoven_24bit_96kHz.flac",
                "source": "original",
                "format": "24bit Flac",
                "title": "Allegro con brio",
                "sample_rate": "96000",
                "bits_per_sample": "24",
                "channels": "2",
                "length": "438.2",
                "size": "148000000",
            },
            {
                "name": "01_beethoven_96_24.wav",
                "source": "original",
                "format": "WAVE",
                "title": "Allegro con brio (Master WAV)",
                "sample_rate": 96000,
                "bits_per_sample": 24,
                "length": "438.2",
            },
            {"name": "01_beethoven.ogg", "source": "derivative", "format": "Ogg Vorbis"},
        ],
    }
    meta_am = {
        "metadata": {
            "identifier": "jazz-quartet-hi-res-2024",
            "collection": ["audio_music"],
        },
        "files": [
            {
                "name": "disc 1/01 Midnight Walk 24-96.wav",
                "source": "original",
                "format": "WAVE",
                "title": "Midnight Walk",
                "length": "05:40",
            },
            {
                "name": "disc 1/02 Standard CD 16bit 44.1kHz.flac",
                "source": "derivative",
                "format": "16bit Flac",
                "title": "Standard CD Bonus",
                "length": "04:10",
            },
        ],
    }
    router = _RouterHttp(
        {
            "advancedsearch.php": search_resp,
            "/metadata/78_beethoven-symphony-5_gbia0012345": meta_gb,
            "/metadata/jazz-quartet-hi-res-2024": meta_am,
        }
    )
    provider = H.OpenHiResArchiveProvider(http_get=router)
    tracks = provider.search_classical_jazz_archives("Beethoven", hires_only=True)

    q = parse_qs(urlsplit(router.calls[0]).query)["q"][0]
    assert "collection:(georgeblood)" in q
    assert "collection:(audio_music)" in q
    assert 'format:"24bit Flac"' in q and "format:WAVE" in q

    # hires_only=True keeps the three 24bit/96kHz FLAC & WAV files and filters out 16/44.1 & .ogg
    assert len(tracks) == 3
    assert {t.container for t in tracks} == {"FLAC", "WAV"}
    assert all(t.bit_depth == 24 and t.sample_rate == 96000 and t.is_hires_hint for t in tracks)
    wav_track = next(t for t in tracks if t.identifier == "jazz-quartet-hi-res-2024")
    assert wav_track.download_url == (
        "https://archive.org/download/jazz-quartet-hi-res-2024/disc%201/01%20Midnight%20Walk%2024-96.wav"
    )
    assert wav_track.collection == "audio_music"
    assert wav_track.spec_badge == "24bit / 96kHz WAV"


def test_strict_flac_wav_filtering_blocks_non_audio_traversal_and_restricted():
    meta_resp = {
        "metadata": {"identifier": "mixed-archive-01", "collection": ["audio_music"]},
        "files": [
            {"name": "valid_master_24_96.flac", "format": "24bit Flac", "source": "original"},
            {"name": "valid_pcm_48kHz.wav", "format": "WAVE", "source": "original"},
            {"name": "lossy.mp3", "format": "VBR MP3", "source": "derivative"},
            {"name": "lossy.ogg", "format": "Ogg Vorbis", "source": "derivative"},
            {"name": "apple.m4a", "format": "Apple Lossless Audio", "source": "original"},
            {"name": "short.shn", "format": "Shorten", "source": "original"},
            {"name": "cover.jpg", "format": "JPEG", "source": "original"},
            {"name": "spoofed.flac", "format": "JPEG", "source": "original"},
            {"name": "../escape.flac", "format": "24bit Flac", "source": "original"},
            {"name": "%2e%2e/encoded.wav", "format": "WAVE", "source": "original"},
            {"name": "sub\\winpath.flac", "format": "24bit Flac", "source": "original"},
            {"name": "private_track.flac", "format": "24bit Flac", "source": "original", "private": "true"},
            {"name": "drm_track.flac", "format": "24bit Flac", "source": "original", "encrypted": True},
            {"name": "preview_track.wav", "format": "WAVE", "source": "original", "preview_only": "1"},
            {"name": "dup.flac", "format": "24bit Flac", "source": "original"},
            {"name": "dup.flac", "format": "24bit Flac", "source": "original", "private": True},
        ],
    }
    provider = H.OpenHiResArchiveProvider(http_get=lambda _url: meta_resp)
    tracks = provider.fetch_item_tracks("mixed-archive-01")
    assert [t.filename for t in tracks] == ["valid_master_24_96.flac", "valid_pcm_48kHz.wav"]
    assert tracks[0].bit_depth == 24 and tracks[0].sample_rate == 96000
    assert tracks[1].bit_depth is None and tracks[1].sample_rate == 48000


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/advancedsearch.php",
        "https://127.0.0.1/metadata/test",
        "https://localhost/metadata/test",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/metadata/test",
        "https://192.168.1.10/metadata/test",
        "https://[::1]/metadata/test",
        "http://archive.org/advancedsearch.php",
        "file:///etc/passwd",
        "https://user:secret@archive.org/metadata/test",
        "https://archive.org:8443/metadata/test",
        "https://evil.example.org/metadata/test",
    ],
)
def test_ssrf_validation_rejects_unsafe_urls_before_network(bad_url):
    with pytest.raises(H.OpenHiResSSRFError):
        H.validate_open_hires_url(bad_url, resolve_dns=False, allowed_hosts=frozenset({"archive.org"}))

    called = []

    def spy_http(url: str):
        called.append(url)
        return {}

    provider = H.OpenHiResArchiveProvider(http_get=spy_http, base_url=bad_url.rsplit("/", 1)[0])
    # SSRF errors must ALWAYS propagate even in resilient search_tracks(raise_on_error=False).
    with pytest.raises(H.OpenHiResSSRFError):
        provider.search_tracks("Bach", raise_on_error=False)
    assert called == []


def test_ssrf_rejects_off_host_or_private_redirect_response():
    redirect_resp = MetadataResponse(
        "https://127.0.0.1/advancedsearch.php",
        b'{"response":{"docs":[]}}',
        "application/json",
        status=200,
    )
    provider = H.OpenHiResArchiveProvider(http_get=lambda _url: redirect_resp)
    with pytest.raises(H.OpenHiResSSRFError):
        provider.search_tracks("Bach", raise_on_error=False)


def test_malformed_json_resilience_skips_corrupt_item_and_preserves_valid_items():
    search_resp = {
        "response": {
            "numFound": 2,
            "docs": [
                {"identifier": "corrupt-item-01", "title": "Corrupt Show"},
                {"identifier": "good-item-02", "title": "Good 24/96 Classical"},
                "not-a-dict-doc",
                {"identifier": "../bad-id", "title": "Traversal ID"},
            ],
        }
    }
    good_meta = {
        "metadata": {"identifier": "good-item-02", "collection": ["georgeblood"]},
        "files": [
            {"name": "sonata_24bit_96kHz.flac", "format": "24bit Flac", "source": "original", "title": "Sonata No. 1"}
        ],
    }
    router = _RouterHttp(
        {
            "advancedsearch.php": json.dumps(search_resp).encode("utf-8"),
            "/metadata/corrupt-item-01": b"{broken json not closed",
            "/metadata/good-item-02": json.dumps(good_meta).encode("utf-8"),
        }
    )
    provider = H.OpenHiResArchiveProvider(http_get=router)
    tracks = provider.search_tracks("Sonata", max_items=4)
    assert len(tracks) == 1
    assert tracks[0].identifier == "good-item-02"
    assert tracks[0].title == "Sonata No. 1"
    assert tracks[0].bit_depth == 24 and tracks[0].sample_rate == 96000


@pytest.mark.parametrize(
    "bad_payload",
    [
        b"{not valid json",
        b"<html><body>503 Service Unavailable</body></html>",
        b"[1, 2, 3]",
        b'{"dup": 1, "dup": 2}',
        b'{"response": NaN}',
        b"\xff\xfe\xfd",
        {"response": "not-a-dict"},
        {"response": {"docs": "not-a-list"}},
        MetadataResponse("https://archive.org/advancedsearch.php", b"{}", "text/html", status=200),
        MetadataResponse("https://archive.org/advancedsearch.php", b"{}", "application/json", status=503),
        MetadataResponse(
            "https://archive.org/advancedsearch.php", b"{}", "application/json", status=200, body_truncated=True
        ),
    ],
)
def test_malformed_search_payloads_handled_safely_in_resilient_and_strict_modes(bad_payload):
    provider = H.OpenHiResArchiveProvider(http_get=lambda _url: bad_payload)
    assert provider.search_tracks("Bach", raise_on_error=False) == []
    assert provider.last_warnings
    with pytest.raises(H.OpenHiResSourceError):
        provider.search_tracks("Bach", raise_on_error=True)


def test_parse_hires_audio_hints_formats_and_non_override_rules():
    # Explicit numeric metadata takes priority
    assert H.parse_hires_audio_hints("Flac", "song.flac", file_meta={"bits_per_sample": "24", "sample_rate": "96000", "channels": "2"}) == (
        24,
        96000,
        2,
    )
    # Compact & reversed filename forms
    assert H.parse_hires_audio_hints("", "01_bach_24bit96kHz.flac") == (24, 96000, None)
    assert H.parse_hires_audio_hints("WAVE", "02_jazz_96/24.wav") == (24, 96000, None)
    assert H.parse_hires_audio_hints("24bit Flac", "gd77_24-48.flac") == (24, 48000, None)
    # 16-bit file format is NOT overwritten by 24-bit item description
    assert H.parse_hires_audio_hints("16bit Flac", "cd_copy.flac", item_meta={"lineage": "24-bit/96kHz master"}) == (
        16,
        96000,
        None,
    )
    # Date strings do not falsely match bit depth / sample rate
    assert H.parse_hires_audio_hints("Flac", "concert_1996-05-24.flac") == (None, None, None)


def test_catalog_search_and_detail_compatibility_via_music_providers():
    search_resp = {
        "response": {
            "numFound": 1,
            "docs": [
                {
                    "identifier": "gb-mozart-24-96",
                    "title": "Mozart Requiem (24bit/96kHz)",
                    "creator": "Vienna Philharmonic",
                    "year": 1956,
                    "format": ["24bit Flac"],
                }
            ],
        }
    }
    meta_resp = {
        "metadata": {"identifier": "gb-mozart-24-96", "collection": ["georgeblood"]},
        "files": [
            {
                "name": "01_introitus_24_96.flac",
                "format": "24bit Flac",
                "source": "original",
                "size": "98765432",
            },
            {"name": "01_introitus.mp3", "format": "VBR MP3", "source": "derivative"},
        ],
    }
    router = _RouterHttp({"advancedsearch.php": search_resp, "/metadata/gb-mozart-24-96": meta_resp})
    provider = M.create_music_provider("open_hires_archive", http_get=router)

    page = provider.search("Mozart")
    assert page.provider_id == "open_hires_archive"
    assert len(page.items) == 1
    item = page.items[0]
    assert item.item_id == "gb-mozart-24-96"

    options = provider.detail(item)
    assert len(options) == 1
    opt = options[0]
    assert opt.format == "FLAC"
    assert opt.availability == "public"
    assert opt.quality.bit_depth == 24 and opt.quality.sample_rate == 96000
    assert opt.quality.lossless is True and opt.quality.verified is False


def test_cancelled_open_hires_search_stops_before_network():
    called = []
    provider = H.OpenHiResArchiveProvider(http_get=lambda url: called.append(url) or {})
    with pytest.raises(MediaCancelled):
        provider.search_tracks("Bach", cancel=lambda: True)
    assert called == []


# ==============================================================================
# Part 2: Universal Offline 24-bit PCM Acoustic Reference Bench
# ==============================================================================


EXPECTED_TITLES = [
    "左右声道相位与居中结像校准（24bit / 96kHz）",
    "192kHz 原生高采样时钟直通校验（24bit / 192kHz）",
    "20Hz–200Hz 开放式声场极低频对数扫频（24bit / 96kHz）",
    "高动态极微弱细节与黑背景底噪解析（24bit / 96kHz）",
]

_FORBIDDEN_MODEL_RE = re.compile(
    r"HD\s*490|490\s*PRO|HD490|Sennheiser|TA-22|xDuoo|ES9038",
    re.IGNORECASE,
)


def test_reference_bench_zero_model_branding_and_clean_aliases(tmp_path: Path):
    assert H.ACOUSTIC_REFERENCE_SPECS is H.HD490_REFERENCE_SPECS
    assert H.ensure_acoustic_reference_bench_tracks is H.ensure_hd490_reference_bench_tracks
    assert len(H.ACOUSTIC_REFERENCE_SPECS) == 4

    for spec in H.ACOUSTIC_REFERENCE_SPECS:
        for text in (spec.track_id, spec.filename, spec.title, spec.subtitle, spec.purpose):
            assert not _FORBIDDEN_MODEL_RE.search(text), f"Hardcoded hardware model copy in spec: {text!r}"

    tracks = H.ensure_acoustic_reference_bench_tracks(tmp_path)
    assert [t.title for t in tracks] == EXPECTED_TITLES
    for track in tracks:
        for text in (track.track_id, track.filename, track.title, track.subtitle, track.purpose):
            assert not _FORBIDDEN_MODEL_RE.search(text), f"Hardcoded hardware model copy in track: {text!r}"


def test_ensure_hd490_reference_bench_generates_all_4_valid_24bit_wavs(tmp_path: Path):
    tracks = H.ensure_hd490_reference_bench_tracks(tmp_path)
    assert len(tracks) == 4
    assert [t.title for t in tracks] == EXPECTED_TITLES
    assert [t.sample_rate for t in tracks] == [96000, 192000, 96000, 96000]
    assert all(t.bit_depth == 24 and t.channels == 2 for t in tracks)

    # Zero leftover temp files in cache_dir
    tmp_leftovers = [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    assert tmp_leftovers == []

    for track in tracks:
        assert track.path.is_file()
        assert track.size_bytes == track.path.stat().st_size
        assert len(track.sha256) == 64

        # 1) Direct RIFF/WAVE binary header check
        raw = track.path.read_bytes()
        assert raw[0:4] == b"RIFF" and raw[8:12] == b"WAVE"
        riff_len = struct.unpack("<I", raw[4:8])[0]
        assert riff_len + 8 == len(raw)

        # 2) Python stdlib wave check
        with wave.open(str(track.path), "rb") as wf:
            assert wf.getnchannels() == 2
            assert wf.getsampwidth() == 3
            assert wf.getframerate() == track.sample_rate
            assert wf.getframerate() in (96000, 192000)
            assert wf.getcomptype() == "NONE"

        # 3) COZONE audio_quality header inspector check
        aq = inspect_audio_file(track.path)
        assert aq.verified is True
        assert aq.lossless is True
        assert aq.codec == "pcm_s24le"
        assert aq.container == "wav"
        assert aq.bit_depth == 24
        assert aq.sample_rate == track.sample_rate
        assert aq.channels == 2

        # 4) Full-sample peak & hearing safety verification (peak <= -14 dBFS, calibrated near -18 dBFS)
        ver = H.verify_wav_24bit_file(track.path)
        assert ver.is_valid_riff is True
        assert ver.audio_format == 1
        assert ver.bits_per_sample == 24
        assert ver.sample_rate in (96000, 192000)
        assert ver.hearing_safe is True
        assert ver.peak_dbfs <= -14.0
        assert -18.5 <= ver.peak_dbfs <= -17.5


def test_reference_track_1_lr_channel_isolation_and_in_phase_center(tmp_path: Path):
    tracks = H.ensure_hd490_reference_bench_tracks(tmp_path)
    sr, left, right = _decode_stereo_24le(tracks[0].path)
    assert sr == 96000

    # Left-only window (0.15s - 0.55s): Left active, Right exact digital zero
    l_slice = slice(int(sr * 0.15), int(sr * 0.55))
    assert max(abs(x) for x in left[l_slice]) > 500_000
    assert max(abs(x) for x in right[l_slice]) == 0

    # Right-only window (1.00s - 1.40s): Left exact digital zero, Right active
    r_slice = slice(int(sr * 1.00), int(sr * 1.40))
    assert max(abs(x) for x in left[r_slice]) == 0
    assert max(abs(x) for x in right[r_slice]) > 500_000

    # Center in-phase imaging window (1.85s - 2.35s): Left == Right identically and active
    c_slice = slice(int(sr * 1.85), int(sr * 2.35))
    assert left[c_slice] == right[c_slice]
    assert max(abs(x) for x in left[c_slice]) > 500_000


def test_reference_track_2_192khz_native_clock_tone_periodicity(tmp_path: Path):
    tracks = H.ensure_hd490_reference_bench_tracks(tmp_path)
    sr, left, right = _decode_stereo_24le(tracks[1].path)
    assert sr == 192000
    assert left == right

    # Steady-state 1000 Hz segment at 192000 Hz has an exact 192-sample period
    start = int(sr * 0.20)
    period = 192
    assert left[start : start + period] == left[start + period : start + 2 * period]
    # Verify non-trivial -18 dBFS amplitude (~1,056,061)
    seg_peak = max(abs(x) for x in left[start : start + period])
    seg_dbfs = 20.0 * math.log10(seg_peak / float(H.PCM24_FULL_SCALE))
    assert -18.2 <= seg_dbfs <= -17.8


def test_reference_track_3_subbass_sweep_rises_from_20hz_to_200hz(tmp_path: Path):
    tracks = H.ensure_hd490_reference_bench_tracks(tmp_path)
    sr, left, right = _decode_stereo_24le(tracks[2].path)
    assert sr == 96000
    assert left == right

    def _estimate_freq(seg: list[int]) -> float:
        crossings = sum(1 for a, b in zip(seg, seg[1:]) if (a <= 0 < b))
        return crossings / (len(seg) / float(sr))

    early_hz = _estimate_freq(left[int(sr * 0.15) : int(sr * 0.55)])
    late_hz = _estimate_freq(left[int(sr * 2.00) : int(sr * 2.35)])
    assert 18.0 <= early_hz <= 45.0
    assert 120.0 <= late_hz <= 210.0
    assert late_hz > early_hz * 3.0


def test_reference_track_4_black_background_silence_and_dynamic_pulses(tmp_path: Path):
    tracks = H.ensure_hd490_reference_bench_tracks(tmp_path)
    sr, left, right = _decode_stereo_24le(tracks[3].path)
    assert sr == 96000
    assert left == right

    def _seg_peak_dbfs(t0: float, t1: float) -> float:
        seg = left[int(sr * t0) : int(sr * t1)]
        pk = max(abs(x) for x in seg)
        return -math.inf if pk == 0 else 20.0 * math.log10(pk / float(H.PCM24_FULL_SCALE))

    # Digital zero black-background regions
    assert _seg_peak_dbfs(0.05, 0.55) == -math.inf
    assert _seg_peak_dbfs(0.95, 1.35) == -math.inf
    assert _seg_peak_dbfs(1.80, 2.35) == -math.inf

    # -60 dBFS micro-dynamic pulse (0.60s - 0.90s)
    m60 = _seg_peak_dbfs(0.65, 0.85)
    assert -60.5 <= m60 <= -59.5

    # -18 dBFS reference transient pulse (1.40s - 1.70s)
    m18 = _seg_peak_dbfs(1.45, 1.65)
    assert -18.5 <= m18 <= -17.5


def test_reference_bench_cache_is_idempotent_and_self_heals_corrupted_file(tmp_path: Path, monkeypatch):
    first = H.ensure_hd490_reference_bench_tracks(tmp_path)
    first_stats = {t.track_id: (t.path.stat().st_mtime_ns, t.path.stat().st_ino, t.sha256) for t in first}

    # Spy on durable.atomic_export_bytes to prove second call does zero writes
    writes: list[Path] = []
    real_export = durable.atomic_export_bytes

    def spy_export(path, data, **kwargs):
        writes.append(Path(path))
        return real_export(path, data, **kwargs)

    monkeypatch.setattr(durable, "atomic_export_bytes", spy_export)

    second = H.ensure_hd490_reference_bench_tracks(tmp_path)
    assert writes == []
    assert [t.sha256 for t in second] == [t.sha256 for t in first]
    for t in second:
        st = t.path.stat()
        assert (st.st_mtime_ns, st.st_ino, t.sha256) == first_stats[t.track_id]

    # Corrupt one cached WAV file -> next call atomically rebuilds ONLY that file
    corrupted = first[1].path
    corrupted.write_bytes(b"RIFF\x00\x00\x00\x00BROKEN")
    healed = H.ensure_hd490_reference_bench_tracks(tmp_path)
    assert writes == [corrupted]
    assert healed[1].sha256 == first[1].sha256
    assert H.verify_wav_24bit_file(corrupted).bits_per_sample == 24
    assert H.verify_wav_24bit_file(corrupted).sample_rate == 192000


def test_reference_bench_uses_durable_atomic_write_and_force_rebuild(tmp_path: Path, monkeypatch):
    writes: list[Path] = []
    real_export = durable.atomic_export_bytes

    def spy_export(path, data, **kwargs):
        writes.append(Path(path))
        return real_export(path, data, **kwargs)

    monkeypatch.setattr(durable, "atomic_export_bytes", spy_export)

    first = H.ensure_hd490_reference_bench_tracks(tmp_path)
    assert len(writes) == 4
    rebuilt = H.ensure_hd490_reference_bench_tracks(tmp_path, force_rebuild=True)
    assert len(writes) == 8
    assert [t.sha256 for t in rebuilt] == [t.sha256 for t in first]
    assert all(isinstance(t.to_dict()["path"], str) for t in rebuilt)
