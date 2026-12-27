"""v1.4.0 D17 offline verification suite:
1. Backported `cozone.core.music_lyrics` parsing, bilingual alignment, LRCLIB scoring,
   instrumental/similarity guards, format roundtrip, circuit breaker & strict SSRF validation.
2. Seamless `music_lyrics` integration into `music_downloader` `.lrc` fetching & FLAC/MP3
   embedding pipeline (pure Aggregate Music Downloader with zero audio playback engine).
3. Kuwo `*.sycdn.kuwo.cn` TLS certificate SAN mismatch safe handling & fallback guard in
   `qing_gateway` and `music_downloader` (never disabling global SSL verification!).
4. Expanded `HTTPAdapter(pool_connections=96, pool_maxsize=96)` verification in both
   `qing_gateway` and `music_downloader`.
"""
from __future__ import annotations

import ast
import base64
import json
from pathlib import Path
import re
import socket
import ssl
import struct
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from requests.adapters import HTTPAdapter

from cozone.core import music_artwork as MA
from cozone.core import music_downloader as MD
from cozone.core import music_lyrics as ML
from cozone.core import qing_gateway as QG
from cozone.core.free_music_hub import FreeMusicTrack, ResolvedStream
from cozone.core.media_transport import MetadataResponse
from cozone.core.music_library_store import LrcLine, load_lrc_for_track, parse_lrc_text
from cozone.core.qing_music_provider import is_qing_node_tripped, reset_qing_circuit_breakers
from tools.release_gate import FORBIDDEN_DISCLOSURE_RE

ROOT = Path(__file__).resolve().parents[1]
LEGACY_BRAND_RE = re.compile("omni" + "grab", re.IGNORECASE)
FORBIDDEN_PLAYBACK_IMPORTS = frozenset(
    {
        "cozone.core.music_playback",
        "music_playback",
        "PySide6.QtMultimedia",
        "QtMultimedia",
        "QMediaPlayer",
        "QAudioOutput",
        "vlc",
        "mpv",
        "miniaudio",
        "pygame",
        "sounddevice",
        "pyaudio",
    }
)


@pytest.fixture(autouse=True)
def _strict_offline_and_clean_state(monkeypatch: pytest.MonkeyPatch):
    """Forbid all real network/DNS socket calls and isolate caches/breakers per test."""

    def _forbid(*args, **kwargs):
        raise AssertionError(f"D17 offline test attempted real socket/DNS I/O: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    ML.clear_lyrics_cache()
    MA.clear_cover_cache()
    reset_qing_circuit_breakers()
    QG.reset_gateway_circuit_breaker()
    yield
    ML.clear_lyrics_cache()
    MA.clear_cover_cache()
    reset_qing_circuit_breakers()
    QG.reset_gateway_circuit_breaker()


def _make_flac_bytes(*, duration_s: float = 240.0, sample_rate: int = 44100, audio_payload_len: int = 48 * 1024) -> bytes:
    total_samples = max(0, int(round(duration_s * sample_rate)))
    packed_meta = (
        ((sample_rate & 0xFFFFF) << 44)
        | ((1 & 0x07) << 41)
        | ((15 & 0x1F) << 36)
        | (total_samples & 0xFFFFFFFFF)
    )
    streaminfo = (
        struct.pack(">HH", 4096, 4096)
        + b"\x00\x00\x10"
        + b"\x00\x10\x00"
        + packed_meta.to_bytes(8, "big")
        + (b"\xcd" * 16)
    )
    hdr = bytes((0x80, 0x00, 0x00, len(streaminfo)))
    return b"fLaC" + hdr + streaminfo + (b"\xff\xf8\x69\x02" * max(1, audio_payload_len // 4))


def _make_mp3_with_xing(*, duration_s: float = 210.0, bitrate_kbps: int = 320, sample_rate: int = 44100) -> bytes:
    b2 = (14 << 4) | 0  # 320 kbps, 44100 Hz
    hdr = bytes((0xFF, 0xFB, b2, 0x00))
    flen = 144 * bitrate_kbps * 1000 // sample_rate
    total_frames = max(1, int(round(duration_s * sample_rate / 1152.0)))
    xing = b"Xing" + struct.pack(">II", 0x0001, total_frames)
    frame0 = (hdr + (b"\x00" * 32) + xing).ljust(flen, b"\x00")
    data_frame = hdr + (b"\x22" * (flen - 4))
    return frame0 + (data_frame * 48)


class _FakeStreamResponse:
    """Minimal requests.Response double supporting context-manager streaming."""

    def __init__(self, body: bytes, *, status_code: int = 200, content_type: str = "audio/flac", headers: dict | None = None):
        self._body = body
        self.status_code = status_code
        self.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
        if headers:
            self.headers.update(headers)
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False

    def iter_content(self, chunk_size: int = 32768):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]

    def close(self) -> None:
        self.closed = True


def _kuwo_san_ssl_error(url: str = "https://er.sycdn.kuwo.cn/resource/a.flac") -> requests.exceptions.SSLError:
    host = urlsplit(url).hostname or "er.sycdn.kuwo.cn"
    inner = ssl.SSLCertVerificationError(
        1,
        f"[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname mismatch, "
        f"certificate is not valid for '{host}' (expected '*.kuwo.cn')",
    )
    err = requests.exceptions.SSLError(inner)
    err.request = SimpleNamespace(url=url)
    return err


# ============================================================================
# 1. Backport Hygiene: Pure Python/Locked Deps, Zero Playback, Zero Disclosure,
#    Zero Global SSL Disabling
# ============================================================================


def test_backported_modules_have_zero_disclosure_zero_playback_and_never_disable_ssl() -> None:
    files = (
        ROOT / "cozone" / "core" / "music_lyrics.py",
        ROOT / "cozone" / "core" / "music_downloader.py",
        ROOT / "cozone" / "core" / "qing_gateway.py",
    )
    for path in files:
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"{path.name} must use LF line endings"
        text = raw.decode("utf-8")
        assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"Forbidden disclosure term found in {path.name}"
        assert LEGACY_BRAND_RE.findall(text) == [], f"Legacy brand token found in {path.name}"
        assert "verify=False" not in text.replace(" ", ""), f"{path.name} must never disable SSL verification"
        assert "CERT_NONE" not in text, f"{path.name} must never use ssl.CERT_NONE"

        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in FORBIDDEN_PLAYBACK_IMPORTS, f"Forbidden playback import in {path.name}: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod not in FORBIDDEN_PLAYBACK_IMPORTS, f"Forbidden playback import in {path.name}: {mod}"
                for alias in node.names:
                    assert alias.name not in FORBIDDEN_PLAYBACK_IMPORTS, f"Forbidden playback symbol in {path.name}: {alias.name}"

    expected_exports = {
        "active_lrc_index",
        "clear_lyrics_cache",
        "fetch_lyrics_for_track",
        "format_lrc_lines",
        "is_instrumental_track",
        "merge_bilingual_lrc",
        "plain_lyrics_to_lrc_lines",
        "score_lrclib_candidate",
        "select_best_lrclib_lyrics",
    }
    assert expected_exports <= set(ML.__all__)


# ============================================================================
# 2. music_lyrics Parsing, Bilingual Merge, Formatting, Guards & SSRF Safety
# ============================================================================


def test_music_lyrics_parsing_bilingual_merge_format_roundtrip_and_active_index() -> None:
    orig_lrc = (
        "[ti:Test Song]\n"
        "[00:99.00]invalid seconds skipped\n"
        "[00:05.125]<00:05.20>Hello &amp; <00:05.50>World\n"
        "[00:10.50][00:20.00]Repeated Chorus\n"
    )
    trans_lrc = (
        "[00:05.200]你好世界\n"
        "[00:10.50]重复副歌\n"
        "[00:20.00]//\n"
    )

    # String mode returns structured bilingual dicts
    merged_dicts = ML.merge_bilingual_lrc(orig_lrc, trans_lrc, tolerance_ms=350)
    assert len(merged_dicts) == 3
    assert merged_dicts[0] == {"time_ms": 5125, "text": "Hello & World", "translation": "你好世界"}
    assert merged_dicts[1] == {"time_ms": 10500, "text": "Repeated Chorus", "translation": "重复副歌"}
    assert merged_dicts[2] == {"time_ms": 20000, "text": "Repeated Chorus", "translation": ""}

    # Format to canonical synced .lrc preserving ms precision & bilingual timestamps
    serialized = ML.format_lrc_lines(merged_dicts)
    assert "[00:05.125]Hello & World" in serialized
    assert "[00:05.125]你好世界" in serialized
    assert "[00:10.50]Repeated Chorus" in serialized
    assert "[00:10.50]重复副歌" in serialized

    # Roundtrips cleanly through both music_library_store.parse_lrc_text & music_lyrics coalescer
    parsed_store = parse_lrc_text(serialized)
    assert len(parsed_store) == 5
    assert parsed_store[0] == LrcLine(time_ms=5125, text="Hello & World")
    assert parsed_store[1] == LrcLine(time_ms=5125, text="你好世界")

    coalesced = ML._parse_and_clean_synced_lrc(serialized)
    assert len(coalesced) == 3
    assert coalesced[0] == LrcLine(time_ms=5125, text="Hello & World\n你好世界")
    assert ML.format_lrc_lines(coalesced) == serialized

    # active_lrc_index clamps negative/NaN to 0 and returns -1 before first lyric
    assert ML.active_lrc_index([], 1000) == -1
    assert ML.active_lrc_index(coalesced, -500) == -1
    assert ML.active_lrc_index(coalesced, float("nan")) == -1
    assert ML.active_lrc_index(coalesced, 5124) == -1
    assert ML.active_lrc_index(coalesced, 5125) == 0
    assert ML.active_lrc_index(coalesced, 15000) == 1
    assert ML.active_lrc_index(coalesced, 25000) == 2

    # Base64 encoded LRC decoding
    b64_lrc = base64.b64encode("[00:01.00]Base64 Line".encode("utf-8")).decode("ascii")
    assert ML._parse_precise_lrc_lines(b64_lrc) == [LrcLine(time_ms=1000, text="Base64 Line")]


def test_music_lyrics_instrumental_guard_and_lrclib_duration_scoring() -> None:
    assert ML.is_instrumental_track("Symphony No. 9 in D Minor, Op. 125", "Beethoven") is True
    assert ML.is_instrumental_track("Nocturne Op. 9 No. 2", "Chopin") is True
    assert ML.is_instrumental_track("晴天 (纯音乐伴奏)", "周杰伦") is True
    assert ML.is_instrumental_track("1kHz Sine Sweep Acoustic Reference", "Test Lab") is True
    assert ML.is_instrumental_track("晴天", "周杰伦", "叶惠美") is False

    # Similarity guard blocks wrong artist / instrumental hits while accepting edition suffixes
    assert ML._is_lyrics_candidate_match("Hotel California (2013 Remaster)", "Eagles", "Hotel California", "Eagles") is True
    assert ML._is_lyrics_candidate_match("晴天", "周杰伦", "晴天", "无关歌手") is False
    assert ML._is_lyrics_candidate_match("晴天", "周杰伦", "晴天 (Instrumental)", "周杰伦") is False

    # LRCLIB selection prefers syncedLyrics within <=5s duration tolerance over wrong-duration or plain
    rows = [
        {
            "trackName": "Stay With Me",
            "artistName": "Miki Matsubara",
            "duration": 290,
            "syncedLyrics": "[00:05.00]Wrong extended remix",
        },
        {
            "trackName": "Stay With Me",
            "artistName": "Miki Matsubara",
            "duration": 312,
            "syncedLyrics": "[00:12.00]Mayonaka no doa wo tataki",
        },
        {
            "trackName": "Stay With Me",
            "artistName": "Miki Matsubara",
            "duration": 313,
            "plainLyrics": "Plain fallback line",
        },
        {
            "trackName": "Stay With Me",
            "artistName": "Miki Matsubara",
            "duration": 312,
            "instrumental": True,
            "syncedLyrics": "[00:01.00]Should be ignored",
        },
    ]
    lines, is_synced = ML.select_best_lrclib_lyrics(
        rows, title="Stay With Me", artist="Miki Matsubara", duration_s=312
    )
    assert is_synced is True
    assert lines == [LrcLine(time_ms=12000, text="Mayonaka no doa wo tataki")]

    # Graceful fallback to plainLyrics when no syncedLyrics exist
    plain_only = [{"trackName": "Acoustic Song", "artistName": "Singer", "duration": 180, "plainLyrics": "Line 1\nLine 2"}]
    p_lines, p_synced = ML.select_best_lrclib_lyrics(plain_only, title="Acoustic Song", artist="Singer", duration_s=180)
    assert p_synced is False
    assert [ln.text for ln in p_lines] == ["Line 1", "Line 2"]
    assert p_lines[1].time_ms > p_lines[0].time_ms


def test_music_lyrics_strict_ssrf_blocks_private_loopback_and_non_http_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport_called: list[str] = []

    def _spy_fetch(url: str, **_kw):
        transport_called.append(url)
        return MetadataResponse(url, b"[00:01.00]should never fetch", "text/plain")

    monkeypatch.setattr(ML, "fetch_metadata", _spy_fetch)
    deadline = time.monotonic() + 5.0

    for bad_url in (
        "http://127.0.0.1/api/lyric",
        "http://localhost:8080/lyric",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.5/lrc",
        "http://[::1]/lrc",
        "file:///C:/Windows/win.ini",
        "ftp://lrclib.net/a.lrc",
    ):
        assert ML._fetch_lrc_plain_safe(bad_url, referer="", deadline=deadline) == ""
        assert ML._fetch_lrc_plain_safe(bad_url, referer="", deadline=deadline, proxy="http://127.0.0.1:7890") == ""

    assert transport_called == [], f"SSRF guard let non-public URL reach transport: {transport_called}"


def test_music_lyrics_fetch_bilingual_cache_lrclib_meting_and_circuit_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _mock_fetch_metadata(url: str, **_kw):
        calls.append(url)
        parsed = urlsplit(url)
        if parsed.hostname == "music.163.com" and parsed.path == "/api/song/lyric":
            body = {
                "lrc": {"lyric": "[00:02.00]Hello darkness my old friend\n[00:06.00]I've come to talk with you again\n"},
                "tlyric": {"lyric": "[00:02.05]你好黑夜我的老朋友\n[00:06.00]我又来与你倾诉\n"},
            }
            return MetadataResponse(url, json.dumps(body).encode("utf-8"), "application/json", status=200)
        if parsed.hostname == "lrclib.net" and parsed.path == "/api/search":
            qs = parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            if "Kuwo" in q:
                return MetadataResponse(url, b"[]", "application/json", status=200)
            rows = [
                {
                    "trackName": "Overseas Song",
                    "artistName": "Indie Band",
                    "duration": 200,
                    "syncedLyrics": "[00:04.00]Fast overseas LRCLIB hit\n",
                }
            ]
            return MetadataResponse(url, json.dumps(rows).encode("utf-8"), "application/json", status=200)
        if parsed.hostname == "api.qijieya.cn":
            return MetadataResponse(url, b"[00:03.00]Kuwo Meting Synced Lyric\n[00:08.00]Second Line\n", "text/plain", status=200)
        if parsed.hostname == "c.y.qq.com":
            return MetadataResponse(url, b"", "application/json", status=429)
        return MetadataResponse(url, b"", "text/plain", status=404)

    monkeypatch.setattr(ML, "fetch_metadata", _mock_fetch_metadata)
    monkeypatch.setattr(ML, "_fetch_json_pinned", lambda *_a, **_kw: None)

    # 1. NetEase bilingual fetch merges lrc + tlyric and caches hits
    wy_lines = ML.fetch_lyrics_for_track("The Sound of Silence", "Simon & Garfunkel", source="wy", rid="186016", duration_s=185)
    assert len(wy_lines) == 2
    assert wy_lines[0] == LrcLine(time_ms=2000, text="Hello darkness my old friend\n你好黑夜我的老朋友")
    count_after_first = len(calls)
    wy_cached = ML.fetch_lyrics_for_track("The Sound of Silence", "Simon & Garfunkel", source="wy", rid="186016", duration_s=185)
    assert wy_cached == wy_lines
    assert len(calls) == count_after_first, "Expected LRU cache hit with zero extra network calls"

    # 2. Kuwo rid uses Meting fallback cleanly
    kw_lines = ML.fetch_lyrics_for_track("Kuwo Track", "Kuwo Singer", source="kw", rid="987654", duration_s=210)
    assert [ln.text for ln in kw_lines] == ["Kuwo Meting Synced Lyric", "Second Line"]

    # 3. Overseas LRCLIB search hit without rid
    ov_lines = ML.fetch_lyrics_for_track("Overseas Song", "Indie Band", duration_s=200)
    assert ov_lines == [LrcLine(time_ms=4000, text="Fast overseas LRCLIB hit")]

    # 4. Pure instrumental track skips ALL network calls
    before_inst = len(calls)
    assert ML.fetch_lyrics_for_track("Piano Concerto No. 2, Op. 18", "Rachmaninoff", source="wy", rid="999999") == []
    assert len(calls) == before_inst

    # 5. HTTP 429 trips per-host circuit breaker so subsequent call skips c.y.qq.com
    assert ML._fetch_qq_lrc("0039MnYb0qxYhV", time.monotonic() + 2.0) == []
    assert is_qing_node_tripped("c.y.qq.com") is True
    before_tripped = len(calls)
    assert ML._fetch_qq_lrc("0039MnYb0qxYhV", time.monotonic() + 2.0) == []
    assert len(calls) == before_tripped


# ============================================================================
# 3. Downloader Lyrics Integration (FLAC & MP3 Embedding + Atomic .lrc Sidecar)
# ============================================================================


def test_downloader_wires_music_lyrics_into_flac_and_mp3_embedding_and_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flac_bytes = _make_flac_bytes(duration_s=248.0, audio_payload_len=64 * 1024)
    mp3_bytes = _make_mp3_with_xing(duration_s=210.0)
    bilingual_lines = [
        LrcLine(time_ms=12340, text="Hello world\n你好世界"),
        LrcLine(time_ms=18500, text="Second line\n第二行"),
    ]
    lyrics_calls: list[tuple[str, str, str]] = []

    def _fake_fetch_lyrics(title, artist="", *, source="", rid="", **_kw):
        lyrics_calls.append((source, rid, title))
        if source == "kw":
            return bilingual_lines
        return []  # Force fallback to music_artwork.fetch_track_lrc for wy

    monkeypatch.setattr(ML, "fetch_lyrics_for_track", _fake_fetch_lyrics)
    monkeypatch.setattr(
        MA,
        "fetch_track_lrc",
        lambda *, source="", rid="", **_kw: "[00:05.00]Artwork Fallback Lyric" if source == "wy" else "",
    )

    class _MockSession:
        def get(self, url: str, **_kw):
            if url.endswith(".flac"):
                return _FakeStreamResponse(flac_bytes, content_type="audio/flac")
            return _FakeStreamResponse(mp3_bytes, content_type="audio/mpeg")

    class _MockHub:
        def resolve_stream(self, tr: FreeMusicTrack, *, quality: str = "lossless", **_kw):
            if tr.source == "kw":
                return ResolvedStream(
                    url="https://car-lv.kuwo.cn/track.flac",
                    actual_quality="lossless",
                    badge_text="FLAC",
                    codec="flac",
                    source="kw",
                    source_label="酷我",
                )
            return ResolvedStream(
                url="https://m801.music.126.net/track.mp3",
                actual_quality="exhigh",
                badge_text="320k",
                codec="mp3",
                source="wy",
                source_label="网易云",
            )

    # 3a. Kuwo FLAC track uses music_lyrics bilingual LRC -> embeds Vorbis LYRICS + writes .lrc sidecar
    kw_track = FreeMusicTrack("kw:5511", "kw", "5511", "渡口", "蔡琴", "民歌蔡琴", duration_s=248, source_label="酷我")
    res_flac = MD.download_aggregated_track(
        kw_track,
        dest_dir=tmp_path,
        quality="lossless",
        hub=_MockHub(),
        http_session=_MockSession(),
        fetch_cover=False,
        embed_metadata=True,
        embed_lyrics=True,
        lrc_sidecar=True,
        fetch_lyrics=True,
    )
    assert res_flac.ok is True, res_flac.error
    assert res_flac.tagged is True
    assert res_flac.lyrics_embedded is True
    assert res_flac.lrc_path is not None and res_flac.lrc_path.is_file()
    flac_tags = MD.read_embedded_tags(res_flac.saved_paths[0])
    assert "[00:12.34]Hello world" in str(flac_tags["lyrics"])
    assert "[00:12.34]你好世界" in str(flac_tags["lyrics"])
    sidecar_lines = load_lrc_for_track(res_flac.saved_paths[0])
    assert len(sidecar_lines) == 4
    assert sidecar_lines[0] == LrcLine(time_ms=12340, text="Hello world")
    assert sidecar_lines[1] == LrcLine(time_ms=12340, text="你好世界")

    # 3b. NetEase MP3 falls back cleanly to music_artwork.fetch_track_lrc when music_lyrics returns []
    wy_track = FreeMusicTrack("wy:186016", "wy", "186016", "晴天", "周杰伦", "叶惠美", duration_s=210, source_label="网易云")
    res_mp3 = MD.download_aggregated_track(
        wy_track,
        dest_dir=tmp_path,
        quality="exhigh",
        hub=_MockHub(),
        http_session=_MockSession(),
        fetch_cover=False,
        embed_metadata=True,
        embed_lyrics=True,
        lrc_sidecar=True,
        fetch_lyrics=True,
    )
    assert res_mp3.ok is True, res_mp3.error
    assert res_mp3.lyrics_embedded is True
    mp3_tags = MD.read_embedded_tags(res_mp3.saved_paths[0])
    assert mp3_tags["lyrics"] == "[00:05.00]Artwork Fallback Lyric"
    assert ("kw", "5511", "渡口") in lyrics_calls
    assert ("wy", "186016", "晴天") in lyrics_calls

    # 3c. Pure instrumental track skips both music_lyrics and music_artwork fallback
    inst_track = FreeMusicTrack("wy:777", "wy", "777", "Symphony No. 5", "Beethoven", duration_s=420)
    assert MD.fetch_lyrics_lrc(inst_track) == ""


# ============================================================================
# 4. Kuwo *.sycdn.kuwo.cn TLS Certificate SAN Mismatch Guard & Fallback
# ============================================================================


def test_kuwo_sycdn_host_and_san_error_classifiers_strict_boundaries() -> None:
    # Positive *.sycdn.kuwo.cn matches
    for target in (
        "er.sycdn.kuwo.cn",
        "lx.sycdn.kuwo.cn",
        "a.b.sycdn.kuwo.cn",
        "sycdn.kuwo.cn",
        "https://er.sycdn.kuwo.cn/resource/a.mp3",
        "https://LX.SYCDN.KUWO.CN:443/resource/b.flac?sig=1",
    ):
        assert QG.is_kuwo_sycdn_host(target) is True

    # Negative: single-label *.kuwo.cn, lookalikes, and unrelated CDNs MUST return False
    for safe in (
        "car-lv.kuwo.cn",
        "img1.kuwo.cn",
        "www.kuwo.cn",
        "evil-sycdn.kuwo.cn",
        "sycdn.kuwo.cn.attacker.test",
        "m801.music.126.net",
        "127.0.0.1",
        "",
    ):
        assert QG.is_kuwo_sycdn_host(safe) is False
        assert QG.kuwo_sycdn_http_fallback_url(f"https://{safe}/a.mp3") == ""

    # HTTP fallback URL strictly converts https://*.sycdn.kuwo.cn (default port only, no userinfo)
    assert QG.kuwo_sycdn_http_fallback_url("https://er.sycdn.kuwo.cn/r/song.flac?k=1") == "http://er.sycdn.kuwo.cn/r/song.flac?k=1"
    assert QG.kuwo_sycdn_http_fallback_url("https://er.sycdn.kuwo.cn:443/r/song.flac") == "http://er.sycdn.kuwo.cn/r/song.flac"
    assert QG.kuwo_sycdn_http_fallback_url("https://er.sycdn.kuwo.cn:8443/r/song.flac") == ""
    assert QG.kuwo_sycdn_http_fallback_url("https://user:pass@er.sycdn.kuwo.cn/r/song.flac") == ""
    assert QG.kuwo_sycdn_http_fallback_url("http://er.sycdn.kuwo.cn/r/song.flac") == ""
    assert MD.resolve_kuwo_san_fallback_url("https://er.sycdn.kuwo.cn/r/song.flac") == "http://er.sycdn.kuwo.cn/r/song.flac"
    assert MD.resolve_kuwo_san_fallback_url("https://m801.music.126.net/r/song.flac") == ""

    # Error classification: SAN mismatch True, expired/revoked/generic EOF False
    san_exc = _kuwo_san_ssl_error("https://er.sycdn.kuwo.cn/a.flac")
    assert QG.is_tls_san_mismatch_error(san_exc) is True
    assert QG.is_kuwo_sycdn_san_error("https://er.sycdn.kuwo.cn/a.flac", san_exc) is True
    assert QG.is_kuwo_sycdn_san_error("https://m801.music.126.net/a.flac", san_exc) is False

    expired_exc = requests.exceptions.SSLError(ssl.SSLCertVerificationError(10, "certificate has expired"))
    assert QG.is_tls_san_mismatch_error(expired_exc) is False
    eof_exc = requests.exceptions.SSLError("EOF occurred in violation of protocol")
    assert QG.is_tls_san_mismatch_error(eof_exc) is False


def test_qing_gateway_normalizes_kuwo_sycdn_and_fails_over_on_ssl_error_without_disabling_verify() -> None:
    # 4a. normalize_gateway_metadata guards https://*.sycdn.kuwo.cn to safe http:// fallback
    sycdn_norm = QG.normalize_gateway_metadata(
        {"url": "https://er.sycdn.kuwo.cn/audio/123.flac?sig=ok", "type": "flac", "size": 30_000_000},
        "lossless",
    )
    assert sycdn_norm["url"] == "http://er.sycdn.kuwo.cn/audio/123.flac?sig=ok"
    assert sycdn_norm["tls_san_mismatch_host"] is True
    assert sycdn_norm["san_fallback_applied"] is True
    assert sycdn_norm["original_https_url"] == "https://er.sycdn.kuwo.cn/audio/123.flac?sig=ok"
    assert sycdn_norm["san_fallback_url"] == "http://er.sycdn.kuwo.cn/audio/123.flac?sig=ok"

    # Single-label *.kuwo.cn & NetEase remain untouched HTTPS
    car_norm = QG.normalize_gateway_metadata({"url": "https://car-lv.kuwo.cn/audio/123.flac"}, "lossless")
    assert car_norm["url"] == "https://car-lv.kuwo.cn/audio/123.flac"
    assert car_norm["tls_san_mismatch_host"] is False

    # 4b. Production session path (_post_via_session): SSLError on primary node trips soft breaker
    # and fails over to verified backup node while keeping TLS verification strictly enabled!
    gw = QG.QingGateway()
    assert gw._session.verify is not False and bool(gw._session.verify) is True

    posted_urls: list[str] = []

    class _FakeGwSession:
        verify = True

        def post(self, url: str, **_kw):
            posted_urls.append(url)
            host = urlsplit(url).hostname or ""
            if host == "qt.haitangw.net":
                raise _kuwo_san_ssl_error(url)
            if url.endswith("/gateway/ticket"):
                payload = json.dumps({"ticket": "tk-ssl-failover", "expiresAt": int((time.time() + 3600) * 1000)}).encode()
                return _FakeStreamResponse(payload, status_code=200, content_type="application/json")
            payload = json.dumps(
                {"code": 0, "data": {"url": "https://er.sycdn.kuwo.cn/audio/999.flac", "type": "flac"}}
            ).encode()
            return _FakeStreamResponse(payload, status_code=200, content_type="application/json")

        def close(self) -> None:
            return None

    gw._session = _FakeGwSession()  # type: ignore[assignment]
    res = gw.resolve("kw", "999", "lossless")
    assert res["url"] == "http://er.sycdn.kuwo.cn/audio/999.flac"
    assert res["san_fallback_applied"] is True
    assert gw.node_state(QG.BASES[0]) == "open"
    assert gw.node_state(QG.BASES[1]) == "closed"
    assert any("musicserver.haitangw.cc" in u for u in posted_urls)
    assert gw._session.verify is True


def test_downloader_kuwo_san_guard_prefers_verified_mirror_first_and_falls_back_to_http_when_kuwo_only(
    tmp_path: Path,
) -> None:
    full_flac = _make_flac_bytes(duration_s=240.0, audio_payload_len=64 * 1024)

    # Case A: Mirror available -> *.sycdn.kuwo.cn SSLError caught immediately (0 retries!) and
    # verified HTTPS mirror (wy) wins without even falling back to plain HTTP!
    requested_a: list[str] = []

    class _MirrorSession:
        verify = True

        def get(self, url: str, **_kw):
            requested_a.append(url)
            if url.startswith("https://er.sycdn.kuwo.cn/"):
                raise _kuwo_san_ssl_error(url)
            if url == "https://m801.music.126.net/verified_mirror.flac":
                return _FakeStreamResponse(full_flac, content_type="audio/flac")
            raise AssertionError(f"Unexpected URL in mirror-first test: {url}")

    mirror = FreeMusicTrack("wy:mirror1", "wy", "mirror1", "渡口", "蔡琴", "民歌蔡琴", duration_s=240, source_label="网易云")
    kw_primary = FreeMusicTrack(
        "kw:san1",
        "kw",
        "san1",
        "渡口",
        "蔡琴",
        "民歌蔡琴",
        duration_s=240,
        source_label="酷我",
        candidate_tracks=(mirror,),
    )

    class _MirrorHub:
        def resolve_stream(self, tr: FreeMusicTrack, *, quality: str = "lossless", **_kw):
            if tr.source == "kw":
                return ResolvedStream(
                    url="https://er.sycdn.kuwo.cn/broken_san.flac",
                    actual_quality="lossless",
                    badge_text="FLAC",
                    codec="flac",
                    source="kw",
                    source_label="酷我",
                )
            return ResolvedStream(
                url="https://m801.music.126.net/verified_mirror.flac",
                actual_quality="lossless",
                badge_text="FLAC",
                codec="flac",
                source="wy",
                source_label="网易云",
            )

        def search_tracks(self, *_a, **_kw):
            return []

    sess_a = _MirrorSession()
    t0 = time.perf_counter()
    res_a = MD.download_aggregated_track(
        kw_primary,
        dest_dir=tmp_path / "case_a",
        quality="lossless",
        hub=_MirrorHub(),
        http_session=sess_a,
        fetch_cover=False,
        embed_metadata=False,
    )
    elapsed_a = time.perf_counter() - t0
    assert res_a.ok is True, res_a.error
    assert elapsed_a < 0.5, f"SAN mismatch must not hang or sleep-retry (took {elapsed_a:.2f}s)"
    assert requested_a == [
        "https://er.sycdn.kuwo.cn/broken_san.flac",
        "https://m801.music.126.net/verified_mirror.flac",
    ]
    assert sess_a.verify is True

    # Case B: Kuwo-only track (no working mirror) -> cleanly falls back to http://er.sycdn.kuwo.cn/...
    # with full FLAC STREAMINFO integrity check and verify=True untouched!
    requested_b: list[str] = []

    class _KuwoHttpFallbackSession:
        verify = True

        def get(self, url: str, **_kw):
            requested_b.append(url)
            if url == "https://er.sycdn.kuwo.cn/only_kuwo.flac":
                raise _kuwo_san_ssl_error(url)
            if url == "http://er.sycdn.kuwo.cn/only_kuwo.flac":
                return _FakeStreamResponse(full_flac, content_type="audio/flac")
            raise AssertionError(f"Unexpected URL in kuwo-only fallback test: {url}")

    kw_only = FreeMusicTrack("kw:san2", "kw", "san2", "唯一酷我曲", "歌手", "专辑", duration_s=240, source_label="酷我")

    class _KuwoOnlyHub:
        def resolve_stream(self, _tr: FreeMusicTrack, *, quality: str = "lossless", **_kw):
            return ResolvedStream(
                url="https://er.sycdn.kuwo.cn/only_kuwo.flac",
                actual_quality="lossless",
                badge_text="FLAC",
                codec="flac",
                source="kw",
                source_label="酷我",
            )

        def search_tracks(self, *_a, **_kw):
            return []

    sess_b = _KuwoHttpFallbackSession()
    res_b = MD.download_aggregated_track(
        kw_only,
        dest_dir=tmp_path / "case_b",
        quality="lossless",
        hub=_KuwoOnlyHub(),
        http_session=sess_b,
        fetch_cover=False,
        embed_metadata=False,
    )
    assert res_b.ok is True, res_b.error
    assert requested_b == [
        "https://er.sycdn.kuwo.cn/only_kuwo.flac",
        "http://er.sycdn.kuwo.cn/only_kuwo.flac",
    ]
    assert res_b.duration_s == pytest.approx(240.0, abs=0.05)
    assert sess_b.verify is True

    # Case C: Standalone _stream_url_to_file on *.sycdn.kuwo.cn falls back directly;
    # non-Kuwo host hitting SSLError MUST fail closed (NEVER downgrade to HTTP!)
    requested_c: list[str] = []

    class _DirectAndNonKuwoSession:
        verify = True

        def get(self, url: str, **_kw):
            requested_c.append(url)
            if url == "https://lx.sycdn.kuwo.cn/direct.flac":
                raise _kuwo_san_ssl_error(url)
            if url == "http://lx.sycdn.kuwo.cn/direct.flac":
                return _FakeStreamResponse(full_flac, content_type="audio/flac")
            if url == "https://m801.music.126.net/mitm.flac":
                raise _kuwo_san_ssl_error(url)
            raise AssertionError(f"Forbidden downgrade or unexpected URL: {url}")

    sess_c = _DirectAndNonKuwoSession()
    dest_ok = tmp_path / "case_c" / "direct.flac"
    written, _ct, _mh = MD._stream_url_to_file(
        "https://lx.sycdn.kuwo.cn/direct.flac",
        dest_ok,
        http_session=sess_c,
    )
    assert written == len(full_flac)
    assert dest_ok.is_file()

    dest_bad = tmp_path / "case_c" / "mitm.flac"
    with pytest.raises(RuntimeError, match="TLS 证书校验失败"):
        MD._stream_url_to_file("https://m801.music.126.net/mitm.flac", dest_bad, http_session=sess_c)
    assert not dest_bad.exists()
    assert "http://m801.music.126.net/mitm.flac" not in requested_c
    assert sess_c.verify is True


# ============================================================================
# 5. HTTPAdapter Pool Size == 96 in qing_gateway & music_downloader
# ============================================================================


def test_http_adapter_pool_96_in_qing_gateway_and_music_downloader() -> None:
    # 5a. qing_gateway constants, factory, and QingGateway._session
    assert QG.GATEWAY_POOL_CONNECTIONS == 96
    assert QG.GATEWAY_POOL_MAXSIZE == 96

    gw = QG.QingGateway()
    try:
        for scheme in ("https://", "http://"):
            adapter = gw._session.adapters[scheme]
            assert isinstance(adapter, HTTPAdapter)
            assert adapter._pool_connections == 96
            assert adapter._pool_maxsize == 96
        assert gw._session.verify is not False and bool(gw._session.verify) is True
    finally:
        gw.close()

    proxied_gw_sess = QG.build_gateway_session("http://127.0.0.1:7890")
    try:
        assert proxied_gw_sess.trust_env is False
        assert proxied_gw_sess.proxies == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
        assert proxied_gw_sess.adapters["https://"]._pool_connections == 96
        assert proxied_gw_sess.adapters["https://"]._pool_maxsize == 96
        assert proxied_gw_sess.verify is not False and bool(proxied_gw_sess.verify) is True
    finally:
        proxied_gw_sess.close()

    # 5b. music_downloader constants, factory, and AggregateDownloadQueue pooled session
    assert MD.DOWNLOAD_POOL_CONNECTIONS == 96
    assert MD.DOWNLOAD_POOL_MAXSIZE == 96

    dl_sess = MD.create_download_session()
    try:
        assert dl_sess.trust_env is False
        assert dl_sess.verify is True
        for scheme in ("https://", "http://"):
            adapter = dl_sess.adapters[scheme]
            assert isinstance(adapter, HTTPAdapter)
            assert adapter._pool_connections == 96
            assert adapter._pool_maxsize == 96
    finally:
        dl_sess.close()

    q = MD.AggregateDownloadQueue(max_workers=2)
    try:
        q_sess = q._get_http_session(None)
        assert q_sess is q._get_http_session(None)
        assert q_sess.adapters["https://"]._pool_connections == 96
        assert q_sess.adapters["https://"]._pool_maxsize == 96
        assert q_sess.adapters["http://"]._pool_connections == 96
        assert q_sess.adapters["http://"]._pool_maxsize == 96
        assert q_sess.verify is True
    finally:
        q.shutdown()
