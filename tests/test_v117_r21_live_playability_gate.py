"""Offline unit tests for tools/music_live_playability_audit.py (v1.1.7 R21 live playability gate)."""
from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from cozone.core.free_music_hub import FreeMusicTrack
from tools import music_live_playability_audit as audit


# ---------------------------------------------------------------------------
# Helpers & Offline Test Doubles
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _FakeStream:
    url: str
    actual_quality: str = "hires"
    badge_text: str = "Hi-Res · FLAC"
    codec: str = "flac"
    source: str = "wy"
    source_label: str = "网易云"
    fallback_used: bool = False
    headers: dict[str, str] = field(default_factory=dict)


class _FakeHub:
    def __init__(
        self,
        stream_fn,
        search_fn=None,
    ) -> None:
        self._stream_fn = stream_fn
        self._search_fn = search_fn
        self.search_queries: list[str] = []
        self.resolved_tracks: list[tuple[FreeMusicTrack, str]] = []
        self._lock = threading.Lock()

    def search_tracks(self, keyword: str, **kwargs: Any) -> list[FreeMusicTrack]:
        with self._lock:
            self.search_queries.append(keyword)
        if self._search_fn is not None:
            return self._search_fn(keyword, **kwargs)
        return []

    def resolve_stream(self, track: FreeMusicTrack, quality: str = "lossless", **kwargs: Any):
        with self._lock:
            self.resolved_tracks.append((track, quality))
        return self._stream_fn(track, quality)


def _sandbox_env(tmp_path: Path) -> dict[str, str]:
    app = tmp_path / "sandbox" / "appdata"
    loc = tmp_path / "sandbox" / "local"
    app.mkdir(parents=True, exist_ok=True)
    loc.mkdir(parents=True, exist_ok=True)
    return {
        "APPDATA": str(app),
        "LOCALAPPDATA": str(loc),
    }


# ---------------------------------------------------------------------------
# 1. Matrix Completeness & Cross-Genre Contract
# ---------------------------------------------------------------------------
def test_matrix_has_exact_25_cross_genre_songs_and_all_modes() -> None:
    assert len(audit.LIVE_PLAYABILITY_MATRIX) == 25
    indices = [s.index for s in audit.LIVE_PLAYABILITY_MATRIX]
    assert indices == list(range(1, 26))

    expected_pairs = [
        ("Ditto", "NewJeans"),
        ("大鱼", "周深"),
        ("红豆", "王菲"),
        ("晴天", "周杰伦"),
        ("Hotel California", "Eagles"),
        ("My Jinji", "落日飞车"),
        ("Weird Fishes/Arpeggi", "Radiohead"),
        ("Time", "Hans Zimmer"),
        ("杀死那个石家庄人", "万能青年旅店"),
        ("大风吹", "草东没有派对"),
        ("渡口", "蔡琴"),
        ("Symphony No. 5", "Gustav Mahler"),
        ("First Love", "宇多田ヒカル"),
        ("Plastic Love", "竹内まりや"),
        ("青花瓷", "周杰伦"),
        ("富士山下", "陈奕迅"),
        ("Take Five", "Dave Brubeck"),
        ("红莲华", "LiSA"),
        ("Bohemian Rhapsody", "Queen"),
        ("Instant Crush", "Daft Punk"),
        ("Blinding Lights", "The Weeknd"),
        ("成都", "赵雷"),
        ("七里香", "周杰伦"),
        ("Super Shy", "NewJeans"),
        ("夜曲", "周杰伦"),
    ]
    actual_pairs = [(s.title, s.artist) for s in audit.LIVE_PLAYABILITY_MATRIX]
    assert actual_pairs == expected_pairs

    modes = {s.mode for s in audit.LIVE_PLAYABILITY_MATRIX}
    assert modes == {"seed_id", "empty_rid", "search_query"}
    seed_songs = [s for s in audit.LIVE_PLAYABILITY_MATRIX if s.mode == "seed_id"]
    empty_songs = [s for s in audit.LIVE_PLAYABILITY_MATRIX if s.mode == "empty_rid"]
    assert all(s.seed_rid.startswith("seed_") for s in seed_songs)
    assert all(s.seed_rid == "" for s in empty_songs)


# ---------------------------------------------------------------------------
# 2. Sandbox Isolation Guard
# ---------------------------------------------------------------------------
def test_sandbox_guard_accepts_isolated_sandbox_paths(tmp_path: Path) -> None:
    env = _sandbox_env(tmp_path)
    checked = audit.assert_sandbox_env(env)
    assert Path(checked["APPDATA"]).resolve() == Path(env["APPDATA"]).resolve()
    assert Path(checked["LOCALAPPDATA"]).resolve() == Path(env["LOCALAPPDATA"]).resolve()


@pytest.mark.parametrize(
    "bad_appdata,bad_local",
    [
        ("", r"D:\cozone-build\verify-117\sandbox\R21\local"),
        (r"D:\cozone-build\verify-117\sandbox\R21\appdata", ""),
        (r"C:\Users\example\AppData\Roaming", r"D:\cozone-build\verify-117\sandbox\R21\local"),
        (r"C:\Users\example\AppData\Roaming\COZONE", r"D:\cozone-build\verify-117\sandbox\R21\local"),
        (r"C:\Users\example\AppData\Roaming\OmniGrab", r"D:\cozone-build\verify-117\sandbox\R21\local"),
        (r"D:\cozone-build\verify-117\sandbox\R21\appdata", r"C:\Users\example\AppData\Local\COZONE"),
        (r"D:\cozone-build\verify-117\sandbox\R21\appdata", r"C:\Users\example\AppData\Local\Temp"),
        (r"D:\cz93", r"D:\cozone-build\verify-117\sandbox\R21\local"),
        (r"D:\cz93\sandbox_fake", r"D:\cozone-build\verify-117\sandbox\R21\local"),
    ],
)
def test_sandbox_guard_refuses_real_user_appdata_and_prod_root(
    bad_appdata: str, bad_local: str
) -> None:
    with pytest.raises(audit.SandboxViolationError):
        audit.assert_sandbox_env({"APPDATA": bad_appdata, "LOCALAPPDATA": bad_local})


def test_cli_main_exits_2_and_writes_nothing_on_sandbox_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out_file = tmp_path / "should_not_exist.json"
    monkeypatch.setenv("APPDATA", r"C:\Users\example\AppData\Roaming\COZONE")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "sandbox" / "local"))

    rc = audit.main(["--out", str(out_file)])
    assert rc == 2
    assert not out_file.exists()
    assert "SANDBOX_VIOLATION" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 3. Audio & Image Magic Byte Verification
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "payload,expected_codec",
    [
        (b"fLaC\x00\x00\x00\x22" + b"\x00" * 56, "flac"),
        (b"ID3\x03\x00\x00\x00\x00\x00\x21" + b"\x00" * 54, "mp3"),
        (b"OggS\x00\x02\x00\x00" + b"\x00" * 56, "ogg"),
        (b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00" + b"\x00" * 48, "m4a"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 48, "wav"),
        (b"RF64\xff\xff\xff\xffWAVEds64" + b"\x00" * 48, "wav"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81" + b"\x00" * 56, "webm"),
        (b"\xff\xfb\x90\x00" + b"\x00" * 60, "mp3"),
        (b"\xff\xf3\x60\x00" + b"\x00" * 60, "mp3"),
        (b"\x00\x00\x00\x00\xff\xfb\x90\x00" + b"\x00" * 56, "mp3"),
        (b"\xff\xf1\x50\x80\x02\x1f\xfc" + b"\x00" * 57, "aac"),
        (b"DSD \x1c\x00\x00\x00" + b"\x00" * 56, "dsf"),
        (b"FRM8\x00\x00\x00\x10DSD " + b"\x00" * 52, "dff"),
        (b"FORM\x00\x00\x00\x10AIFF" + b"\x00" * 52, "aiff"),
    ],
)
def test_detect_audio_magic_accepts_all_valid_containers(payload: bytes, expected_codec: str) -> None:
    ok, codec = audit.detect_audio_magic(payload)
    assert ok is True
    assert codec == expected_codec


@pytest.mark.parametrize(
    "bad_payload",
    [
        b"",
        b"abc",
        b"<!DOCTYPE html><html>404 Not Found</html>",
        b"<html><body>Forbidden</body></html>",
        b'{"code": 403, "msg": "denied"}',
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 56,
        b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 52,
        b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 48,
        b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00" + b"\x00" * 48,
        b"#EXTM3U\n#EXT-X-VERSION:3\n",
        b"\xff\xff\xff\xff" + b"\x00" * 60,  # invalid bitrate_idx 0xF & sample_rate 0x3
    ],
)
def test_detect_audio_magic_rejects_non_audio_payloads(bad_payload: bytes) -> None:
    ok, codec = audit.detect_audio_magic(bad_payload)
    assert ok is False
    assert codec == ""


def test_detect_image_magic() -> None:
    assert audit.detect_image_magic(b"\xff\xd8\xff\xe0" + b"\x00" * 32) == (True, "jpeg")
    assert audit.detect_image_magic(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32) == (True, "png")
    assert audit.detect_image_magic(b"RIFF\x20\x00\x00\x00WEBPVP8 " + b"\x00" * 32) == (True, "webp")
    assert audit.detect_image_magic(b"GIF89a" + b"\x00" * 32) == (True, "gif")
    assert audit.detect_image_magic(b"<html>nope</html>") == (False, "")


# ---------------------------------------------------------------------------
# 4. Trial-Clip URL & Undersized Audio Detection
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "trial_url",
    [
        "https://ws.stream.qqmusic.qq.com/RS02003aB1c2.mp3?guid=123",
        "http://aqqmusic.tc.qq.com/RS0200998877.m4a",
        "https://cdn.example.com/audio?fname=RS02003aB1c2.mp3",
        "https://m701.music.126.net/404.mp3",
        "https://audio-ssl.itunes.apple.com/itunes-assets/preview.m4a",
        "https://cdns-preview-a.dzcdn.net/stream/c-1234.mp3",
        "https://p.scdn.co/mp3-preview/abcdef123456",
    ],
)
def test_is_trial_clip_url_catches_rs02_and_previews(trial_url: str) -> None:
    is_trial, reason = audit.is_trial_clip_url(trial_url)
    assert is_trial is True
    assert reason != ""


@pytest.mark.parametrize(
    "valid_url",
    [
        "https://m701.music.126.net/20261216/abc/full_hires.flac",
        "https://kw-lw.kuwo.cn/resource/n2/12/34/5678.flac",
        "http://127.0.0.1:54321/stream/abcdef123456",
        "https://rr1---sn-abc.googlevideo.com/videoplayback?mime=audio%2Fwebm",
    ],
)
def test_is_trial_clip_url_allows_full_stream_urls(valid_url: str) -> None:
    is_trial, reason = audit.is_trial_clip_url(valid_url)
    assert is_trial is False
    assert reason == ""


def test_audit_single_song_flags_rs02_and_undersized_481kb_vip_preview() -> None:
    spec = audit.LIVE_PLAYABILITY_MATRIX[3]  # 晴天 - 周杰伦

    # Case A: Direct QQ RS02 18s trial URL
    hub_rs02 = _FakeHub(
        lambda tr, q: _FakeStream(
            url="https://ws.stream.qqmusic.qq.com/RS0200123456.mp3?guid=1",
            source="qq",
            codec="mp3",
        )
    )
    prober_called = False

    def _should_not_probe(*args, **kwargs):
        nonlocal prober_called
        prober_called = True
        return {}

    row_rs02 = audit.audit_single_song(
        spec,
        hub=hub_rs02,
        track_cls=FreeMusicTrack,
        cover_resolver=lambda t, a: "https://covers.example.com/ok.jpg",
        stream_prober=_should_not_probe,
        cover_fetcher=lambda u, **kw: {
            "ok": True,
            "status": 200,
            "url_host": "covers.example.com",
            "bytes": 16384,
            "format": "jpeg",
            "error": "",
        },
    )
    assert prober_called is False
    assert row_rs02["playable"] is False
    assert row_rs02["trial_clip_detected"] is True
    assert "rs02" in row_rs02["trial_clip_reason"].lower()
    assert row_rs02["cover_ok"] is True

    # Case B: Silent 481KB 30s NetEase VIP preview (valid ID3 magic, undersized total_bytes)
    hub_481k = _FakeHub(
        lambda tr, q: _FakeStream(
            url="https://m701.music.126.net/vip_preview.mp3",
            source="wy",
            codec="mp3",
        )
    )
    row_481k = audit.audit_single_song(
        spec,
        hub=hub_481k,
        track_cls=FreeMusicTrack,
        cover_resolver=lambda t, a: "https://covers.example.com/ok.jpg",
        stream_prober=lambda u, **kw: {
            "ok": False,
            "status": 206,
            "final_url": u,
            "url_host": "m701.music.126.net",
            "total_bytes": 481_234,
            "fixed_length": True,
            "audio_magic_ok": True,
            "magic_codec": "mp3",
            "head_bytes_len": 64,
            "error": "undersized_audio:481234<1200000",
        },
        cover_fetcher=lambda u, **kw: {
            "ok": True,
            "status": 200,
            "url_host": "covers.example.com",
            "bytes": 16384,
            "format": "jpeg",
            "error": "",
        },
    )
    assert row_481k["playable"] is False
    assert row_481k["trial_clip_detected"] is True
    assert row_481k["total_bytes"] == 481_234


# ---------------------------------------------------------------------------
# 5. Real Loopback HTTP Range & Cover Image Probes (100% Offline)
# ---------------------------------------------------------------------------
def test_http_range_and_cover_probes_against_local_server() -> None:
    captured_headers: dict[str, dict[str, str]] = {}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            captured_headers[self.path] = {k.lower(): v for k, v in self.headers.items()}
            if self.path == "/flac_206":
                body = b"fLaC\x00\x00\x00\x22" + b"\x11" * 56
                self.send_response(206)
                self.send_header("Content-Range", "bytes 0-63/31457280")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Type", "audio/flac")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/mp3_200":
                body = b"ID3\x03\x00\x00\x00\x00\x00\x10" + b"\x22" * 128
                self.send_response(200)
                self.send_header("Content-Length", "4500000")
                self.send_header("Content-Type", "audio/mpeg")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
            elif self.path == "/ogg_chunked":
                body = b"OggS\x00\x02" + b"\x33" * 58
                self.send_response(200)
                self.send_header("Content-Type", "audio/ogg")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/preview_481k":
                body = b"ID3\x03\x00\x00\x00\x00\x00\x10" + b"\x44" * 54
                self.send_response(206)
                self.send_header("Content-Range", "bytes 0-63/481200")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/redirect_rs02":
                self.send_response(302)
                self.send_header("Location", "https://ws.stream.qqmusic.qq.com/RS0200123456.mp3")
                self.end_headers()
            elif self.path == "/html_fake":
                body = b"<html><body>Error 403</body></html>"
                self.send_response(200)
                self.send_header("Content-Length", "2500000")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
            elif self.path == "/cover_ok.jpg":
                body = b"\xff\xd8\xff\xe0" + b"\xab" * 5000
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/cover_tiny.jpg":
                body = b"\xff\xd8\xff\xe0" + b"\xab" * 4092  # exactly 4096 bytes -> must fail > 4096
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/cover_html":
                body = b"<html>" + b"x" * 6000 + b"</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 206 FLAC with custom Referer forwarded
        r_flac = audit.probe_audio_stream_range(
            f"{base}/flac_206", headers={"Referer": "https://www.bilibili.com/"}
        )
        assert r_flac["ok"] is True
        assert r_flac["status"] == 206
        assert r_flac["total_bytes"] == 31_457_280
        assert r_flac["fixed_length"] is True
        assert r_flac["audio_magic_ok"] is True
        assert r_flac["magic_codec"] == "flac"
        assert captured_headers["/flac_206"]["range"] == "bytes=0-63"
        assert captured_headers["/flac_206"]["referer"] == "https://www.bilibili.com/"

        # 200 OK fixed-length MP3
        r_mp3 = audit.probe_audio_stream_range(f"{base}/mp3_200")
        assert r_mp3["ok"] is True
        assert r_mp3["status"] == 200
        assert r_mp3["total_bytes"] == 4_500_000
        assert r_mp3["magic_codec"] == "mp3"

        # 200 OK chunked (unknown total length -> fixed_length=False, still passes on valid magic)
        r_ogg = audit.probe_audio_stream_range(f"{base}/ogg_chunked")
        assert r_ogg["ok"] is True
        assert r_ogg["fixed_length"] is False
        assert r_ogg["total_bytes"] is None
        assert r_ogg["magic_codec"] == "ogg"

        # 481KB preview -> audio_magic_ok=True but ok=False
        r_prev = audit.probe_audio_stream_range(f"{base}/preview_481k")
        assert r_prev["ok"] is False
        assert r_prev["audio_magic_ok"] is True
        assert r_prev["total_bytes"] == 481_200

        # 302 redirect to QQ RS02 -> intercepted BEFORE touching external host
        r_redir = audit.probe_audio_stream_range(f"{base}/redirect_rs02")
        assert r_redir["ok"] is False
        assert "RS0200123456" in r_redir["final_url"]
        assert "redirect_trial_clip" in r_redir["error"]

        # Verify audit_single_song marks the redirected RS02 as trial_clip_detected=True
        spec = audit.LIVE_PLAYABILITY_MATRIX[0]
        row_redir = audit.audit_single_song(
            spec,
            hub=_FakeHub(lambda tr, q: _FakeStream(url=f"{base}/redirect_rs02", source="qq", codec="mp3")),
            track_cls=FreeMusicTrack,
            cover_resolver=lambda t, a: f"{base}/cover_ok.jpg",
        )
        assert row_redir["playable"] is False
        assert row_redir["trial_clip_detected"] is True
        assert row_redir["cover_ok"] is True
        assert row_redir["cover_bytes"] == 5004

        # HTML body fails magic even when Content-Length >= 1.2MB
        r_html = audit.probe_audio_stream_range(f"{base}/html_fake")
        assert r_html["ok"] is False
        assert r_html["audio_magic_ok"] is False

        # Cover image checks: > 4096 passes, == 4096 fails, HTML fails
        c_ok = audit.probe_cover_image(f"{base}/cover_ok.jpg")
        assert c_ok["ok"] is True
        assert c_ok["format"] == "jpeg"
        assert c_ok["bytes"] == 5004

        c_tiny = audit.probe_cover_image(f"{base}/cover_tiny.jpg")
        assert c_tiny["ok"] is False
        assert "cover_too_small" in c_tiny["error"]

        c_html = audit.probe_cover_image(f"{base}/cover_html")
        assert c_html["ok"] is False
        assert c_html["error"] == "invalid_cover_image_magic"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 6. Full 25-Song Report Schema, Search Selection & CLI Exit Code Gates
# ---------------------------------------------------------------------------
def test_full_25_song_audit_schema_and_search_matching(tmp_path: Path) -> None:
    env = _sandbox_env(tmp_path)

    spec_by_query = {
        f"{s.title} {s.artist}".strip(): s for s in audit.LIVE_PLAYABILITY_MATRIX
    }

    def _search_fn(query: str, **kwargs: Any) -> list[FreeMusicTrack]:
        spec = spec_by_query[query]
        return [
            FreeMusicTrack(
                track_id="bad_spam",
                source="wy",
                rid="spam_1",
                title=f"{spec.title} (伴奏版)",
                artist="翻唱歌手",
            ),
            FreeMusicTrack(
                track_id="bad_preview",
                source="itunes",
                rid="https://audio-ssl.itunes.apple.com/preview.m4a",
                title=spec.title,
                artist=spec.artist,
            ),
            FreeMusicTrack(
                track_id="good_studio",
                source="wy",
                rid="186016",
                title=spec.title,
                artist=spec.artist,
            ),
        ]

    hub = _FakeHub(
        stream_fn=lambda tr, q: _FakeStream(
            url=f"https://m701.music.126.net/tracks/{tr.track_id}.flac",
            source="wy",
            codec="flac",
        ),
        search_fn=_search_fn,
    )

    report = audit.run_live_playability_audit(
        env=env,
        max_workers=5,
        hub_factory=lambda: hub,
        track_cls=FreeMusicTrack,
        cover_resolver=lambda t, a: f"https://is1-ssl.mzstatic.com/image/{abs(hash((t, a)))}.jpg",
        stream_prober=lambda u, **kw: {
            "ok": True,
            "status": 206,
            "final_url": u,
            "url_host": "m701.music.126.net",
            "total_bytes": 28_500_000,
            "fixed_length": True,
            "audio_magic_ok": True,
            "magic_codec": "flac",
            "head_bytes_len": 64,
            "error": "",
        },
        cover_fetcher=lambda u, **kw: {
            "ok": True,
            "status": 200,
            "url_host": "is1-ssl.mzstatic.com",
            "bytes": 42_000,
            "format": "jpeg",
            "error": "",
        },
    )

    assert report["schema"] == audit.SCHEMA_VERSION
    assert "audited_at" in report
    assert set(report["sandbox"].keys()) == {"APPDATA", "LOCALAPPDATA"}
    assert report["config"]["quality"] == "hires"
    assert report["config"]["max_workers"] == 5

    summary = report["summary"]
    assert summary["total_tracks"] == 25
    assert summary["playable_tracks"] == 25
    assert summary["failed_tracks"] == 0
    assert summary["play_rate"] == 1.0
    assert summary["trial_clips"] == 0
    assert summary["cover_ok_tracks"] == 25
    assert summary["cover_rate"] == 1.0
    assert summary["gate_passed"] is True
    assert summary["gate_failures"] == []

    tracks = report["tracks"]
    assert len(tracks) == 25
    assert [t["index"] for t in tracks] == list(range(1, 26))

    required_track_keys = {
        "url_host",
        "source",
        "codec",
        "total_bytes",
        "latency_s",
        "trial_clip_detected",
        "cover_ok",
        "error",
    }
    for row in tracks:
        assert required_track_keys.issubset(row.keys())
        assert row["playable"] is True
        assert row["url_host"] == "m701.music.126.net"
        assert row["source"] == "wy"
        assert row["codec"] == "flac"
        assert row["total_bytes"] == 28_500_000
        assert row["trial_clip_detected"] is False
        assert row["cover_ok"] is True
        assert row["error"] == ""

    # Confirm search_query tracks actually ran search_tracks and picked the clean wy match
    search_rows = [row for row in tracks if row["mode"] == "search_query"]
    assert len(search_rows) >= 5
    assert all(row["search_matched"] is True and row["input_rid"] == "186016" for row in search_rows)
    assert all(q == "hires" for _, q in hub.resolved_tracks)


def test_evaluate_gate_enforces_play_rate_zero_trial_clips_and_cover_rate() -> None:
    def _row(playable: bool = True, trial: bool = False, cover: bool = True) -> dict[str, Any]:
        return {
            "playable": playable,
            "trial_clip_detected": trial,
            "cover_ok": cover,
            "latency_s": 0.5,
        }

    # 24/25 playable (0.96 >= 0.95), 0 trial clips, 23/25 covers (0.92 >= 0.92) -> PASS
    rows_pass = [_row() for _ in range(23)] + [_row(cover=False), _row(playable=False, cover=False)]
    res_pass = audit.evaluate_gate(rows_pass, min_play_rate=0.95, min_cover_rate=0.92)
    assert res_pass["play_rate"] == 0.96
    assert res_pass["cover_rate"] == 0.92
    assert res_pass["trial_clips"] == 0
    assert res_pass["gate_passed"] is True

    # Even 1 trial clip fails gate despite 24/25 playable
    rows_trial = [_row() for _ in range(24)] + [_row(playable=False, trial=True, cover=True)]
    res_trial = audit.evaluate_gate(rows_trial, min_play_rate=0.95, min_cover_rate=0.92)
    assert res_trial["trial_clips"] == 1
    assert res_trial["gate_passed"] is False
    assert any("trial_clips" in f for f in res_trial["gate_failures"])

    # 23/25 playable (0.92 < 0.95) -> FAIL
    rows_low_play = [_row() for _ in range(23)] + [_row(playable=False), _row(playable=False)]
    res_low_play = audit.evaluate_gate(rows_low_play, min_play_rate=0.95, min_cover_rate=0.92)
    assert res_low_play["gate_passed"] is False
    assert any("play_rate" in f for f in res_low_play["gate_failures"])

    # 22/25 covers (0.88 < 0.92) -> FAIL
    rows_low_cover = [_row() for _ in range(22)] + [_row(cover=False) for _ in range(3)]
    res_low_cover = audit.evaluate_gate(rows_low_cover, min_play_rate=0.95, min_cover_rate=0.92)
    assert res_low_cover["gate_passed"] is False
    assert any("cover_rate" in f for f in res_low_cover["gate_failures"])


def test_cli_main_writes_report_and_returns_expected_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _sandbox_env(tmp_path)
    monkeypatch.setenv("APPDATA", env["APPDATA"])
    monkeypatch.setenv("LOCALAPPDATA", env["LOCALAPPDATA"])

    def _mock_audit_pass(**kwargs: Any) -> dict[str, Any]:
        audit.assert_sandbox_env()
        return {
            "schema": 1,
            "audited_at": "2026-12-16T00:00:00+00:00",
            "sandbox": env,
            "config": {"quality": kwargs["quality"]},
            "summary": {
                "total_tracks": 25,
                "playable_tracks": 25,
                "failed_tracks": 0,
                "play_rate": 1.0,
                "trial_clips": 0,
                "cover_ok_tracks": 25,
                "cover_rate": 1.0,
                "elapsed_s": 1.2,
                "gate_passed": True,
                "gate_failures": [],
            },
            "tracks": [],
        }

    out_pass = tmp_path / "reports" / "pass.json"
    monkeypatch.setattr(audit, "run_live_playability_audit", _mock_audit_pass)
    rc_pass = audit.main(
        ["--out", str(out_pass), "--min-play-rate", "0.95", "--min-cover-rate", "0.92"]
    )
    assert rc_pass == 0
    assert out_pass.is_file()
    parsed = json.loads(out_pass.read_text(encoding="utf-8"))
    assert parsed["summary"]["gate_passed"] is True
    stdout_obj = json.loads(capsys.readouterr().out.strip())
    assert stdout_obj["play_rate"] == 1.0

    def _mock_audit_fail(**kwargs: Any) -> dict[str, Any]:
        audit.assert_sandbox_env()
        return {
            "schema": 1,
            "audited_at": "2026-12-16T00:00:00+00:00",
            "sandbox": env,
            "config": {"quality": kwargs["quality"]},
            "summary": {
                "total_tracks": 25,
                "playable_tracks": 24,
                "failed_tracks": 1,
                "play_rate": 0.96,
                "trial_clips": 1,
                "cover_ok_tracks": 25,
                "cover_rate": 1.0,
                "elapsed_s": 1.5,
                "gate_passed": False,
                "gate_failures": ["trial_clips 1 != 0"],
            },
            "tracks": [],
        }

    out_fail = tmp_path / "reports" / "fail.json"
    monkeypatch.setattr(audit, "run_live_playability_audit", _mock_audit_fail)
    rc_fail = audit.main(["--out", str(out_fail)])
    assert rc_fail == 1
    assert out_fail.is_file()
    parsed_fail = json.loads(out_fail.read_text(encoding="utf-8"))
    assert parsed_fail["summary"]["trial_clips"] == 1
