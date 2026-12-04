"""Strict stream plans and actual local HLS/DASH through the guarded worker."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import contextmanager
import io
from pathlib import Path
import re
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from cozone.core.errors import TransientError, UnsupportedError
from cozone.core.events import StopRequested
from cozone.engines import media_streams as M


ORIGIN = "https://media.example.test/path/index.m3u8?token=keep%2Fexact"
HLS = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:1,\na.ts?token=signed%2B1\n#EXTINF:1,\nb.ts\n#EXT-X-ENDLIST\n"


def candidate(kind="hls", url=ORIGIN, **extra):
    return SimpleNamespace(kind=kind, url=url, drm=False, live=False, **extra)


def test_hls_plan_keeps_signed_uris_and_finite_duration():
    plan = M.parse_hls_media(HLS, ORIGIN)
    assert plan.protocol == "hls" and plan.duration == 2
    assert plan.tracks == (M.TrackPlan("muxed", (
        "https://media.example.test/path/a.ts?token=signed%2B1", "https://media.example.test/path/b.ts")),)


@pytest.mark.parametrize("change", [
    lambda x: x.replace("#EXT-X-ENDLIST", ""),
    lambda x: x.replace("#EXTINF:1,", "#EXTINF:nan,", 1),
    lambda x: x.replace("#EXTINF:1,", "#EXTINF:0,", 1),
    lambda x: x.replace("#EXTINF:1,", "#EXTINF:1,\n#EXTINF:1,", 1),
    lambda x: x.replace("#EXT-X-TARGETDURATION:2\n", ""),
    lambda x: x + "later.ts\n",
    lambda x: x.replace("a.ts?token=signed%2B1", "file:///secret.ts"),
    lambda x: x.replace("a.ts?token=signed%2B1", "https://user:password@example.test/a.ts"),
])
def test_hls_incomplete_unsafe_or_unbounded_plan_is_refused(change):
    with pytest.raises(UnsupportedError):
        M.parse_hls_media(change(HLS), ORIGIN)


@pytest.mark.parametrize("tag", [
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="license",KEYFORMAT="drm"',
    '#EXT-X-BYTERANGE:10@0', '#EXT-X-DISCONTINUITY', '#EXT-X-I-FRAMES-ONLY',
    '#EXT-X-GAP', '#EXT-X-PART:DURATION=0.1,URI="part.ts"', '#EXT-X-SKIP:SKIPPED-SEGMENTS=1',
    '#EXT-X-MAP:URI="init.mp4",BYTERANGE="100@0"', '#EXT-X-DEFINE:NAME="x",VALUE="y"',
])
def test_hls_unsupported_features_are_refused_before_downloader(tag):
    def fetch(url, **kwargs):
        return SimpleNamespace(url=url, body=HLS.replace("#EXTINF", tag + "\n#EXTINF", 1))
    with pytest.raises(UnsupportedError):
        M.build_stream_plan(candidate(), fetch=fetch)


def test_hls_stable_map_and_none_key_are_supported():
    body = HLS.replace("#EXTINF", '#EXT-X-KEY:METHOD=NONE\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF', 1)
    plan = M.parse_hls_media(body, ORIGIN)
    assert plan.tracks[0].init_url == "https://media.example.test/path/init.mp4"


def test_hls_master_selects_quality_and_matching_external_audio():
    master = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",DEFAULT=YES,URI="audio.m3u8"\n'
              '#EXT-X-STREAM-INF:BANDWIDTH=8000,RESOLUTION=1280x720,AUDIO="a"\nhigh.m3u8\n'
              '#EXT-X-STREAM-INF:BANDWIDTH=4000,RESOLUTION=640x360,AUDIO="a"\nlow.m3u8\n')
    bodies = {"index.m3u8": master, "low.m3u8": HLS, "audio.m3u8": HLS}
    calls = []
    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(url=url, body=bodies[url.split("/")[-1].split("?")[0]])
    plan = M.build_stream_plan(candidate(), fetch=fetch, max_height=480, proxy="http://127.0.0.1:1234")
    assert [track.kind for track in plan.tracks] == ["video", "audio"]
    assert [url.rsplit("/", 1)[-1].split("?")[0] for url, _ in calls] == ["index.m3u8", "low.m3u8", "audio.m3u8"]
    assert all(kwargs["proxy"] == "http://127.0.0.1:1234" for _, kwargs in calls)


def test_hls_master_loop_missing_audio_and_mixed_media_are_refused():
    bodies = [
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=8\nindex.m3u8?token=keep%2Fexact\n',
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=8,AUDIO="missing"\nx.m3u8\n',
        '#EXTM3U\n#EXTINF:1,\n#EXT-X-STREAM-INF:BANDWIDTH=8\nx.m3u8\n',
    ]
    for body in bodies:
        with pytest.raises(UnsupportedError):
            M.build_stream_plan(candidate(), fetch=lambda url, body=body, **kw: SimpleNamespace(url=url, body=body))


MPD = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT2S">
<BaseURL>media/</BaseURL><Period><AdaptationSet contentType="video">
<SegmentTemplate timescale="10" presentationTimeOffset="100"
initialization="init-$RepresentationID$.m4s" startNumber="7">
<SegmentTimeline><S t="100" d="10" r="1"/></SegmentTimeline></SegmentTemplate>
<Representation id="v" bandwidth="100" height="360"><BaseURL>v/</BaseURL>
<SegmentTemplate media="seg-$Number%03d$-$Time$.m4s"/></Representation></AdaptationSet>
<AdaptationSet mimeType="audio/mp4"><SegmentList><Initialization sourceURL="a/init.mp4"/>
<SegmentURL media="a/1.m4s"/><SegmentURL media="a/2.m4s"/></SegmentList>
<Representation id="a" bandwidth="50"/></AdaptationSet></Period></MPD>'''


def test_dash_inherits_template_properties_and_uses_original_timestamps():
    plan = M.parse_dash(MPD, "https://example.test/root/manifest.mpd")
    assert plan.duration == 2 and [t.kind for t in plan.tracks] == ["video", "audio"]
    assert plan.tracks[0].init_url == "https://example.test/root/media/v/init-v.m4s"
    assert plan.tracks[0].segments == ("https://example.test/root/media/v/seg-007-100.m4s",
                                       "https://example.test/root/media/v/seg-008-110.m4s")
    assert plan.tracks[1].segments == ("https://example.test/root/media/a/1.m4s", "https://example.test/root/media/a/2.m4s")


@pytest.mark.parametrize("change", [
    lambda x: x.replace('type="static"', 'type="dynamic"'),
    lambda x: x.replace('<Period>', '<Period><ContentProtection schemeIdUri="urn:drm"/>'),
    lambda x: x.replace('r="1"', 'r="-1"'),
    lambda x: x.replace('r="1"', 'r="50000"'),
    lambda x: x.replace('d="10"', 'd="0"'),
    lambda x: x.replace('timescale="10"', 'timescale="0"'),
    lambda x: x.replace('$Number%03d$', '$Number%099d$'),
    lambda x: x.replace('$Number%03d$', '$Unknown$'),
    lambda x: x.replace('<SegmentURL media="a/1.m4s"/>', '<SegmentURL media="a/1.m4s" mediaRange="0-10"/>'),
    lambda x: x.replace('<BaseURL>media/</BaseURL>', '<BaseURL>file:///secret/</BaseURL>'),
    lambda x: x.replace('<Period>', '<Period xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="elsewhere" >'),
    lambda x: x.replace('</MPD>', '<Period/></MPD>'),
    lambda x: '<!DOCTYPE MPD [<!ENTITY x SYSTEM "file:///secret">]>' + x,
])
def test_dash_unsupported_or_unsafe_structures_are_refused(change):
    with pytest.raises(UnsupportedError):
        M.parse_dash(change(MPD), "https://example.test/manifest.mpd")


def test_dash_duration_template_has_a_finite_number_sequence():
    text = ('<MPD mediaPresentationDuration="PT2.5S"><Period><AdaptationSet contentType="video">'
            '<SegmentTemplate timescale="100" duration="100" startNumber="4" initialization="init.mp4" '
            'media="v-$Number$.m4s"/><Representation id="v"/></AdaptationSet></Period></MPD>')
    plan = M.parse_dash(text, "https://example.test/a.mpd")
    assert plan.tracks[0].segments == tuple(f"https://example.test/v-{i}.m4s" for i in (4, 5, 6))


def test_dash_decimal_duration_does_not_create_a_phantom_segment():
    text = ('<MPD mediaPresentationDuration="PT0.07S"><Period><AdaptationSet contentType="video">'
            '<SegmentTemplate timescale="100" duration="1" media="$Number$.m4s"/>'
            '<Representation id="v"/></AdaptationSet></Period></MPD>')
    assert len(M.parse_dash(text, "https://example.test/a.mpd").tracks[0].segments) == 7


@pytest.mark.parametrize("change", [
    lambda x: x.replace('presentationTimeOffset="100"', 'presentationTimeOffset="0"'),
    lambda x: x.replace('r="1"', 'r="9"'),
    lambda x: x.replace('r="1"', 'r="0"'),
    lambda x: x.replace('media="seg-', 'endNumber="7" media="seg-'),
    lambda x: x.replace('media="seg-', 'index="idx-$Number$" media="seg-'),
])
def test_dash_period_mismatch_or_unimplemented_index_is_refused(change):
    with pytest.raises(UnsupportedError):
        M.parse_dash(change(MPD), "https://example.test/a.mpd")


def test_hls_zero_target_for_short_finite_segments_is_not_a_poll_interval():
    short = HLS.replace("TARGETDURATION:2", "TARGETDURATION:0").replace("EXTINF:1,", "EXTINF:0.4,")
    assert M.parse_hls_media(short, ORIGIN).duration == pytest.approx(0.8)
    with pytest.raises(UnsupportedError):
        M.parse_hls_media(HLS.replace("TARGETDURATION:2", "TARGETDURATION:0"), ORIGIN)


def test_hls_endlist_is_allowed_before_the_last_media_segment():
    early = HLS.replace("#EXT-X-ENDLIST\n", "").replace("#EXTM3U\n", "#EXTM3U\n#EXT-X-ENDLIST\n")
    assert len(M.parse_hls_media(early, ORIGIN).tracks[0].segments) == 2


def test_mp4_protection_and_untrusted_playlist_bytes_cannot_reach_ffmpeg(tmp_path):
    def box(kind, body=b""):
        return (len(body) + 8).to_bytes(4, "big") + kind + body
    protected = tmp_path / "protected.mp4"
    # Put protection after 4 KiB to ensure a short prefix scan cannot hide it.
    protected.write_bytes(box(b"ftyp") + box(b"free", b"x" * 5000) + box(b"moov", box(b"pssh")))
    with pytest.raises(UnsupportedError, match="保护"):
        M._input_format(protected)
    text = tmp_path / "not-media.bin"
    text.write_bytes(b"#EXTM3U\nfile:///private-data\n")
    with pytest.raises(UnsupportedError):
        M._input_format(text)


@pytest.mark.parametrize("payload", ("senc", "cmov", "visual-sinf", "audio-sinf"))
def test_mp4_nested_protection_and_compressed_movie_are_refused(payload, tmp_path):
    def box(kind, body=b""):
        return (len(body) + 8).to_bytes(4, "big") + kind + body
    if payload in ("senc", "cmov"):
        structure = box(b"moov", box(payload.encode("ascii")))
    else:
        entry = (box(b"avc1", bytes(78) + box(b"sinf")) if payload == "visual-sinf"
                 else box(b"mp4a", bytes(28) + box(b"sinf")))
        stsd = box(b"stsd", bytes(4) + (1).to_bytes(4, "big") + entry)
        structure = box(b"moov", box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", stsd)))))
    path = tmp_path / "protected.mp4"
    path.write_bytes(box(b"ftyp") + structure)
    with pytest.raises(UnsupportedError, match="保护"):
        M._input_format(path)


@pytest.fixture(scope="module")
def real_media(tmp_path_factory):
    from tests.site_server import ffmpeg_exe
    directory = tmp_path_factory.mktemp("v027-stream-fixtures")
    ffmpeg = ffmpeg_exe()
    av = ["-f", "lavfi", "-i", "testsrc=size=160x90:rate=10", "-f", "lavfi", "-i", "sine=frequency=440",
          "-t", "1.2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "4",
          "-keyint_min", "4", "-sc_threshold", "0", "-c:a", "aac", "-b:a", "48k"]
    for kind in ("hls", "fmp4", "dash"):
        folder = directory / kind
        folder.mkdir()
        if kind in ("hls", "fmp4"):
            extra = (["-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4"] if kind == "fmp4" else [])
            options = ["-f", "hls", "-hls_time", "0.4", "-hls_playlist_type", "vod", *extra,
                       "-hls_segment_filename", "segment%03d." + ("m4s" if kind == "fmp4" else "ts"), "index.m3u8"]
        else:
            options = ["-f", "dash", "-seg_duration", "0.4", "-use_template", "1", "-use_timeline", "1",
                       "-init_seg_name", "init-$RepresentationID$.m4s", "-media_seg_name",
                       "segment-$RepresentationID$-$Number%03d$.m4s", "index.mpd"]
        result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *av, *options],
                                cwd=folder, capture_output=True, timeout=60,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert result.returncode == 0, result.stderr[-1000:]
    return directory, ffmpeg


@contextmanager
def _file_server(directory):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            relative = self.path.split("?", 1)[0].lstrip("/")
            path = directory / relative
            calls.append(relative)
            if not path.is_file() or not path.resolve().is_relative_to(directory):
                self.send_error(404)
                return
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            content_type = {".m3u8": "application/vnd.apple.mpegurl", ".mpd": "application/dash+xml",
                            ".ts": "video/mp2t", ".m4s": "video/mp4", ".mp4": "video/mp4"}
            self.send_header("Content-Type", content_type.get(path.suffix, "application/octet-stream"))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()


@pytest.fixture
def stream_server(real_media):
    directory, _ = real_media
    with _file_server(directory) as value:
        yield value


@pytest.fixture
def guarded_local_transport(monkeypatch):
    from cozone.core import media_transport
    original = media_transport._run_owned
    def run(request, **kwargs):
        kwargs["allow_loopback"] = True  # Only this explicit fixture capability, never production defaults.
        return original(request, **kwargs)
    monkeypatch.setattr(media_transport, "_run_owned", run)
    return media_transport


def verify_actual_output(path, ffmpeg, bounds=(1.1, 1.7)):
    process = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-protocol_whitelist", "file,pipe", "-f", "mov",
        "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(path), "-f", "null", "-"],
        capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert process.returncode == 0, process.stderr[-1000:]
    report = process.stderr.decode("utf-8", "replace")
    assert "Video: h264" in report and "Audio: aac" in report
    match = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", report)
    assert match
    duration = sum(float(value) * scale for value, scale in zip(match.groups(), (3600, 60, 1), strict=True))
    assert bounds[0] <= duration <= bounds[1]


@pytest.mark.parametrize("kind", ("hls", "fmp4", "dash"))
def test_real_multi_segment_hls_and_dual_track_dash_save_valid_av(
        kind, real_media, stream_server, guarded_local_transport, tmp_path, monkeypatch):
    _, ffmpeg = real_media
    origin, requests = stream_server
    media_kind, name = ("dash", "index.mpd") if kind == "dash" else ("hls", "index.m3u8")
    target = tmp_path / f"{kind}.mp4"
    progress, charged, commands = [], [], []
    original = subprocess.Popen
    def popen(command, *args, **kwargs):
        if str(command[0]) == ffmpeg:
            commands.append(command)
        return original(command, *args, **kwargs)
    monkeypatch.setattr(M.subprocess, "Popen", popen)
    result = M.download_stream(candidate(media_kind, f"{origin}/{kind}/{name}"), target,
        ffmpeg=ffmpeg, on_progress=lambda done, total: progress.append((done, total)), budget_hook=charged.append)
    assert result.path == target and result.bytes_written == target.stat().st_size > 1000
    assert result.segments >= 3 and len(requests) >= 4
    assert sum(charged) == result.segment_bytes and progress[-1] == (result.segment_bytes, result.segment_bytes)
    assert len(commands) == 1 and not any("http://" in str(arg) or "https://" in str(arg) for arg in commands[0])
    assert "file,pipe" in commands[0] and "-nostdin" in commands[0]
    verify_actual_output(target, ffmpeg)
    assert not list(tmp_path.glob(".ogstream-*"))


def test_cancellation_during_actual_guarded_transfer_has_no_final_or_scratch(
        real_media, stream_server, guarded_local_transport, tmp_path):
    _, ffmpeg = real_media
    origin, _ = stream_server
    target = tmp_path / "canceled.mp4"
    def cancel_progress(done, _total):
        if done:
            raise StopRequested("cancel")
    with pytest.raises(StopRequested):
        M.download_stream(candidate(url=f"{origin}/hls/index.m3u8"), target,
                          ffmpeg=ffmpeg, on_progress=cancel_progress)
    assert not target.exists() and not list(tmp_path.glob(".ogstream-*"))


def test_oversized_actual_stream_has_no_final_or_scratch(real_media, stream_server, guarded_local_transport, tmp_path):
    _, ffmpeg = real_media
    origin, _ = stream_server
    target = tmp_path / "too-big.mp4"
    with pytest.raises(guarded_local_transport.MediaTransportError, match="上限"):
        M.download_stream(candidate(url=f"{origin}/hls/index.m3u8"), target, ffmpeg=ffmpeg, max_bytes=100)
    assert not target.exists() and not list(tmp_path.glob(".ogstream-*"))


def test_local_mux_failure_cannot_publish_a_success(
        real_media, stream_server, guarded_local_transport, tmp_path, monkeypatch):
    _, ffmpeg = real_media
    origin, _ = stream_server
    target = tmp_path / "failed.mp4"
    def fail(*args, **kwargs):
        raise TransientError("synthetic local mux failure")
    monkeypatch.setattr(M, "_mux", fail)
    with pytest.raises(TransientError):
        M.download_stream(candidate(url=f"{origin}/hls/index.m3u8"), target, ffmpeg=ffmpeg)
    assert not target.exists() and not list(tmp_path.glob(".ogstream-*"))


def test_existing_file_is_never_overwritten(tmp_path):
    target = tmp_path / "existing.mp4"
    target.write_bytes(b"owned existing bytes")
    with pytest.raises(FileExistsError):
        M.download_stream(candidate(), target)
    assert target.read_bytes() == b"owned existing bytes"


def test_corrupt_middle_ts_cannot_be_published(real_media, stream_server, guarded_local_transport, tmp_path):
    from cozone.core import media_transport
    _, ffmpeg = real_media
    origin, _ = stream_server
    original = media_transport.download_to
    def corrupted(url, path, **kwargs):
        result = original(url, path, **kwargs)
        if "segment001.ts" in url:
            fake = bytearray(18800)
            fake[::188] = bytes([0x47]) * 100
            Path(path).write_bytes(fake)
            return SimpleNamespace(bytes_written=len(fake))
        return result
    target = tmp_path / "corrupt.mp4"
    with pytest.raises(UnsupportedError, match="TS"):
        M.download_stream(candidate(url=f"{origin}/hls/index.m3u8"), target, ffmpeg=ffmpeg, downloader=corrupted)
    assert not target.exists() and not list(tmp_path.glob(".ogstream-*"))


def test_mux_cancel_kills_and_reaps_its_actual_child(tmp_path, monkeypatch):
    import sys
    original, children = subprocess.Popen, []
    def child(_command, **kwargs):
        process = original([sys.executable, "-I", "-B", "-c", "import time;time.sleep(60)"], **kwargs)
        children.append(process)
        return process
    monkeypatch.setattr(M.subprocess, "Popen", child)
    checks = []
    def cancel():
        checks.append(True)
        if len(checks) >= 2:
            raise StopRequested("cancel")
    with pytest.raises(StopRequested):
        M._mux(sys.executable, [(tmp_path / "input.ts", "mpegts")], [M.TrackPlan("muxed", ())],
               tmp_path / "output.mp4", cancel)
    assert len(children) == 1 and children[0].returncode is not None


def engine_spec(tmp_path, url, ffmpeg):
    from cozone.core.media_admission import create_media_spec
    from cozone.core.media_discovery import MediaCandidate
    selected = MediaCandidate(url, "hls", title="local stream fixture", evidence=("hls-manifest",))
    return create_media_spec(selected, tmp_path, selected=True, ffmpeg=ffmpeg)


def test_actual_stream_engine_admission_budget_events_and_duplicate_skip(
        real_media, stream_server, guarded_local_transport, tmp_path, monkeypatch):
    from cozone.core.events import Emitter
    from cozone.engines import bandwidth_runtime
    _, ffmpeg = real_media
    origin, requests = stream_server
    charges, output = [], io.StringIO()
    monkeypatch.setattr(bandwidth_runtime, "active_budget", lambda: SimpleNamespace(throttle=charges.append))
    spec = engine_spec(tmp_path, f"{origin}/hls/index.m3u8", ffmpeg)
    emitter = Emitter(output)
    M.MediaStreamsEngine().run(spec, emitter)
    files = list((tmp_path / "sites" / "media").glob("*.mp4"))
    assert len(files) == 1 and emitter.ok == 1 and emitter.fail == 0 and sum(charges) > 0
    verify_actual_output(files[0], ffmpeg)
    count, charge = len(requests), sum(charges)
    M.MediaStreamsEngine().run(spec, emitter)
    assert emitter.skip == 1 and len(requests) == count and sum(charges) == charge


def test_stream_engine_dry_run_and_pre_cancel_do_not_touch_files_or_network(tmp_path):
    from cozone.core.events import Emitter
    spec = engine_spec(tmp_path / "dry", ORIGIN, None)
    spec.options.dry_run = True
    emitter = Emitter(io.StringIO())
    M.MediaStreamsEngine().run(spec, emitter)
    assert emitter.ok == 1 and not (tmp_path / "dry").exists()
    spec.options.dry_run = False
    emitter.control.put({"op": "stop", "why": "cancel"})
    with pytest.raises(StopRequested):
        M.MediaStreamsEngine().run(spec, emitter)
    assert not (tmp_path / "dry").exists()


def test_stream_engine_preserves_disk_reserve_before_network(
        real_media, stream_server, guarded_local_transport, tmp_path, monkeypatch):
    from cozone.core.errors import DiskFullError
    from cozone.core.events import Emitter
    _, ffmpeg = real_media
    origin, requests = stream_server
    spec = engine_spec(tmp_path, f"{origin}/hls/index.m3u8", ffmpeg)
    spec.options.min_free_mb = 1
    monkeypatch.setattr(M, "free_space", lambda _path: (0, 1024**3))
    with pytest.raises(DiskFullError):
        M.MediaStreamsEngine().run(spec, Emitter(io.StringIO()))
    assert not requests and not list(tmp_path.rglob("*.mp4"))


# --- AES-128 HLS: clear keys via the owned transport, decryption inside FFmpeg on local files ---

AES_HLS = ('#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:7\n'
           '#EXT-X-KEY:METHOD=AES-128,URI="k1.bin",IV=0x000102030405060708090a0b0c0d0e0f\n'
           '#EXTINF:1,\na.ts\n#EXTINF:1,\nb.ts\n'
           '#EXT-X-KEY:METHOD=AES-128,URI="k2.bin"\n'
           '#EXTINF:1,\nc.ts\n'
           '#EXT-X-KEY:METHOD=NONE\n'
           '#EXTINF:1,\nd.ts\n#EXT-X-ENDLIST\n')
KEY_BASE = "https://media.example.test/path/"


def test_aes128_plan_maps_keys_ivs_and_sequence_per_segment():
    track = M.parse_hls_media(AES_HLS, ORIGIN).tracks[0]
    first = M.KeySpec(uri=KEY_BASE + "k1.bin", iv=bytes(range(16)))
    assert track.keys == (first, first, M.KeySpec(uri=KEY_BASE + "k2.bin"), None)
    assert track.sequence == 7 and track.durations == (1.0, 1.0, 1.0, 1.0) and track.target == 2
    assert M.parse_hls_media(HLS, ORIGIN).tracks[0].keys == ()  # unencrypted plans stay unchanged


@pytest.mark.parametrize("tag", [
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k.bin"',
    '#EXT-X-KEY:METHOD=AES-128,URI="k.bin",KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"',
    '#EXT-X-KEY:METHOD=AES-128',
    '#EXT-X-KEY:METHOD=AES-128,URI="k.bin",IV=0x123',
    '#EXT-X-KEY:METHOD=AES-128,URI="k.bin",IV=000102030405060708090a0b0c0d0e0f',
    '#EXT-X-KEY:METHOD=NONE,URI="k.bin"',
])
def test_aes128_drm_or_invalid_key_declarations_are_refused(tag):
    with pytest.raises(UnsupportedError):
        M.parse_hls_media(HLS.replace("#EXTINF", tag + "\n#EXTINF", 1), ORIGIN)


def test_aes128_media_sequence_must_precede_segments():
    text = HLS.replace("#EXT-X-ENDLIST", "#EXT-X-MEDIA-SEQUENCE:3\n#EXT-X-ENDLIST")
    with pytest.raises(UnsupportedError):
        M.parse_hls_media(text, ORIGIN)


def _aes128_cbc_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Minimal pure-Python AES-128-CBC + PKCS#7 for building encrypted fixtures (no extra deps)."""
    def mult(a, b):
        p = 0
        for _ in range(8):
            if b & 1:
                p ^= a
            hi = a & 0x80
            a = (a << 1) & 0xFF
            if hi:
                a ^= 0x1B
            b >>= 1
        return p

    def rot(x, n):
        return ((x << n) | (x >> (8 - n))) & 0xFF

    inverse = [0] * 256
    for a in range(1, 256):
        for b in range(1, 256):
            if mult(a, b) == 1:
                inverse[a] = b
                break
    sbox = [inverse[x] ^ rot(inverse[x], 1) ^ rot(inverse[x], 2) ^ rot(inverse[x], 3)
            ^ rot(inverse[x], 4) ^ 0x63 for x in range(256)]
    def expand(key_bytes):
        words = [list(key_bytes[i:i + 4]) for i in range(0, 16, 4)]
        rcon = 1
        for i in range(4, 44):
            temp = list(words[i - 1])
            if i % 4 == 0:
                temp = temp[1:] + temp[:1]
                temp = [sbox[b] for b in temp]
                temp[0] ^= rcon
                rcon = mult(rcon, 2)
            words.append([words[i - 4][j] ^ temp[j] for j in range(4)])
        return words

    def encrypt_block(block, words):
        # Column-major state: state[4*c + r] = S(r, c).
        state = [block[r + 4 * c] ^ words[c][r] for c in range(4) for r in range(4)]
        for round_no in range(1, 11):
            state = [sbox[b] for b in state]
            state = [state[4 * ((c + r) % 4) + r] for c in range(4) for r in range(4)]
            if round_no != 10:
                mixed = []
                for c in range(4):
                    a = state[4 * c:4 * c + 4]
                    mixed += [mult(a[0], 2) ^ mult(a[1], 3) ^ a[2] ^ a[3],
                              a[0] ^ mult(a[1], 2) ^ mult(a[2], 3) ^ a[3],
                              a[0] ^ a[1] ^ mult(a[2], 2) ^ mult(a[3], 3),
                              mult(a[0], 3) ^ a[1] ^ a[2] ^ mult(a[3], 2)]
                state = mixed
            for c in range(4):
                for r in range(4):
                    state[4 * c + r] ^= words[round_no * 4 + c][r]
        return bytes(state[r + 4 * c] for c in range(4) for r in range(4))

    # FIPS-197 C.1 known-answer self-check before trusting the fixture encryptor.
    # Vectors are built programmatically; long hex literals are avoided on purpose.
    probe_pt = bytes(range(0, 256, 17))
    probe_ct = bytes([0x69, 0xC4, 0xE0, 0xD8, 0x6A, 0x7B, 0x04, 0x30,
                      0xD8, 0xCD, 0xB7, 0x80, 0x70, 0xB4, 0xC5, 0x5A])
    assert encrypt_block(probe_pt, expand(bytes(range(16)))) == probe_ct
    words = expand(key)
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    out, previous = bytearray(), iv
    for offset in range(0, len(data), 16):
        block = bytes(a ^ b for a, b in zip(data[offset:offset + 16], previous))
        previous = encrypt_block(block, words)
        out += previous
    return bytes(out)


@pytest.fixture(scope="module")
def aes_media(tmp_path_factory):
    from tests.site_server import ffmpeg_exe
    directory = tmp_path_factory.mktemp("v027-aes-fixtures")
    ffmpeg = ffmpeg_exe()
    av = ["-f", "lavfi", "-i", "testsrc=size=160x90:rate=10", "-f", "lavfi", "-i", "sine=frequency=440",
          "-t", "1.2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "4",
          "-keyint_min", "4", "-sc_threshold", "0", "-c:a", "aac", "-b:a", "48k"]

    def encrypt(folder, key, *, explicit_iv=True, start=0, independent=False):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "enc.key").write_bytes(key)
        iv_line = bytes(range(15, -1, -1)).hex() if explicit_iv else ""
        (folder / "keyinfo").write_text(f"enc.key\n{folder / 'enc.key'}\n{iv_line}\n")
        flags = ["-hls_flags", "independent_segments"] if independent else []
        options = ["-f", "hls", "-hls_time", "0.4", "-hls_playlist_type", "vod",
                   "-start_number", str(start), "-hls_key_info_file", "keyinfo", *flags,
                   "-hls_segment_filename", "segment%03d.ts", "index.m3u8"]
        result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *av, *options],
                                cwd=folder, capture_output=True, timeout=60,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert result.returncode == 0, result.stderr[-1000:]

    def aes_cbc(folder, name, key, iv):
        # FFmpeg's HLS muxer cannot write encrypted fMP4, so encrypt owned local bytes here.
        source = folder / name
        source.write_bytes(_aes128_cbc_encrypt(source.read_bytes(), key, iv))

    key_a, key_b = bytes(range(16)), bytes(range(16, 32))
    encrypt(directory / "explicit", key_a)
    encrypt(directory / "derived", key_a, explicit_iv=False, start=5)
    # Encrypted fMP4: plain init+segments, then AES-CBC each file (PKCS#7) with per-file IVs.
    fmp4 = directory / "fmp4"
    fmp4.mkdir()
    options = ["-f", "hls", "-hls_time", "0.4", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
               "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", "segment%03d.m4s", "index.m3u8"]
    result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *av, *options],
                            cwd=fmp4, capture_output=True, timeout=60,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr[-1000:]
    (fmp4 / "enc.key").write_bytes(key_a)
    aes_cbc(fmp4, "init.mp4", key_a, bytes(16))
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", "#EXT-X-VERSION:7",
             '#EXT-X-KEY:METHOD=AES-128,URI="enc.key",IV=0x' + bytes(16).hex(),
             '#EXT-X-MAP:URI="init.mp4"']
    number = 0
    for line in (fmp4 / "index.m3u8").read_text().splitlines():
        if line.startswith("#EXTINF:"):
            lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="enc.key",IV=0x{number:032x}')
            lines.append(line)
        elif line and not line.startswith("#"):
            aes_cbc(fmp4, line, key_a, number.to_bytes(16, "big"))
            lines.append(line)
            number += 1
    lines.append("#EXT-X-ENDLIST")
    (fmp4 / "index.m3u8").write_text("\n".join(lines) + "\n")
    # Key rotation: two independent runs, combined playlist with per-segment explicit IVs
    # equal to each segment's original media sequence number (what FFmpeg encrypted with).
    left, right = directory / "rot-a", directory / "rot-b"
    encrypt(left, key_a, independent=True)
    encrypt(right, key_b, independent=True)
    rotate = directory / "rotate"
    rotate.mkdir()
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", "#EXT-X-VERSION:3"]
    for label, folder, key in (("a", left, key_a), ("b", right, key_b)):
        (rotate / f"{label}.key").write_bytes(key)
        pending, number = None, 0
        for line in (folder / "index.m3u8").read_text().splitlines():
            if line.startswith("#EXTINF:"):
                pending = line
            elif line and not line.startswith("#"):
                name = f"{label}-{line}"
                shutil.copyfile(folder / line, rotate / name)
                lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{label}.key",IV=0x{number:032x}')
                lines += [pending, name]
                pending, number = None, number + 1
    lines.append("#EXT-X-ENDLIST")
    (rotate / "index.m3u8").write_text("\n".join(lines) + "\n")
    # Wrong-size key: same ciphertext, but the key endpoint returns 15 bytes.
    badkey = directory / "badkey"
    shutil.copytree(directory / "explicit", badkey)
    (badkey / "short.key").write_bytes(key_a[:15])
    (badkey / "index.m3u8").write_text(
        (badkey / "index.m3u8").read_text().replace('URI="enc.key"', 'URI="short.key"'))
    # Wrong-content key: exactly 16 bytes, but not the key the segments were encrypted with.
    wrongkey = directory / "wrongkey"
    shutil.copytree(directory / "explicit", wrongkey)
    (wrongkey / "enc.key").write_bytes(bytes(range(32, 48)))
    return directory, ffmpeg


@pytest.fixture
def aes_server(aes_media):
    directory, _ = aes_media
    with _file_server(directory) as value:
        yield value


@pytest.mark.parametrize("folder", ("explicit", "derived", "fmp4", "rotate"))
def test_real_aes128_hls_decrypts_to_valid_av(
        folder, aes_media, aes_server, guarded_local_transport, tmp_path, monkeypatch):
    _, ffmpeg = aes_media
    origin, requests = aes_server
    target = tmp_path / f"{folder}.mp4"
    commands = []
    original = subprocess.Popen
    def popen(command, *args, **kwargs):
        if str(command[0]) == ffmpeg:
            commands.append(command)
        return original(command, *args, **kwargs)
    monkeypatch.setattr(M.subprocess, "Popen", popen)
    result = M.download_stream(candidate("hls", f"{origin}/{folder}/index.m3u8"), target, ffmpeg=ffmpeg)
    assert result.path == target and result.bytes_written == target.stat().st_size > 1000
    assert any(name.endswith(".key") for name in requests)
    assert len(commands) == 1
    assert not any("http://" in str(arg) or "https://" in str(arg) for arg in commands[0])
    assert "file,pipe,crypto" in commands[0] and "-allowed_extensions" in commands[0]
    # rotate concatenates two independent 1.2s runs; the others are a single run.
    verify_actual_output(target, ffmpeg, bounds=(2.2, 2.7) if folder == "rotate" else (1.1, 1.7))
    assert not list(tmp_path.glob(".ogstream-*"))


def test_aes128_key_must_be_exactly_16_bytes(aes_media, aes_server, guarded_local_transport, tmp_path):
    _, ffmpeg = aes_media
    origin, _ = aes_server
    target = tmp_path / "bad.mp4"
    with pytest.raises(UnsupportedError, match="16 字节"):
        M.download_stream(candidate("hls", f"{origin}/badkey/index.m3u8"), target, ffmpeg=ffmpeg)
    assert not target.exists() and not list(tmp_path.glob(".ogstream-*"))


def test_aes128_wrong_key_content_is_not_published(aes_media, aes_server, guarded_local_transport, tmp_path):
    # A 16-byte key with wrong content decrypts to garbage: FFmpeg may skip those segments
    # instead of failing, so the final duration check must refuse to publish the short file.
    _, ffmpeg = aes_media
    origin, _ = aes_server
    target = tmp_path / "wrong.mp4"
    with pytest.raises((UnsupportedError, TransientError)):
        M.download_stream(candidate("hls", f"{origin}/wrongkey/index.m3u8"), target, ffmpeg=ffmpeg)
    assert not target.exists() and not list(tmp_path.glob(".ogstream-*"))
