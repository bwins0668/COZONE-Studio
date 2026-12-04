"""Real local manifests and segments exercise controlled yt-dlp native subclasses."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading

import pytest

from cozone.core.bandwidth_budget import BandwidthPool, BudgetConfig, ENV_KEY
from cozone.core.events import Emitter
from cozone.core.models import TaskSpec
from cozone.engines.bandwidth_runtime import worker_media_budget, sdk_media_budget
from tests import bandwidth_evidence as BE

FIRST = b"first-owned-segment\n" * 256
SECOND = b"second-owned-segment\n" * 256
HLS = b"""#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:1
#EXT-X-MEDIA-SEQUENCE:0
#EXTINF:1.0,
one.ts
#EXTINF:1.0,
two.ts
#EXT-X-ENDLIST
"""
MPD = b"""<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT2S" minBufferTime="PT1S">
<Period duration="PT2S"><AdaptationSet mimeType="video/mp4" codecs="avc1.4d401e" segmentAlignment="true">
<Representation id="local" bandwidth="100000" width="16" height="16">
<SegmentList timescale="1" duration="1"><SegmentURL media="one.m4s"/><SegmentURL media="two.m4s"/></SegmentList>
</Representation></AdaptationSet></Period></MPD>
"""


@pytest.fixture
def manifests(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    hits = []
    bodies = {
        "/local.m3u8": HLS,
        "/local.mpd": MPD,
        "/one.ts": FIRST,
        "/two.ts": SECOND,
        "/one.m4s": FIRST,
        "/two.m4s": SECOND,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def response(self, send_body):
            hits.append((self.command, self.path))
            body = bodies.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Length", str(len(body or b"")))
            self.send_header(
                "Content-Type",
                "application/dash+xml"
                if self.path.endswith(".mpd")
                else "application/vnd.apple.mpegurl"
                if self.path.endswith(".m3u8")
                else "video/mp2t",
            )
            self.end_headers()
            if send_body and body:
                self.wfile.write(body)

        def do_GET(self):
            self.response(True)

        def do_HEAD(self):
            self.response(False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, name="owned-native-manifests", daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


@pytest.mark.parametrize("kind,segment_ext", [("m3u8", "ts"), ("mpd", "m4s")])
def test_real_two_segment_native_manifest_is_controlled_and_downloads_all_bytes(
    kind, segment_ext, manifests, monkeypatch, og_tmp
):
    import yt_dlp

    base, hits = manifests
    spec = TaskSpec(base + "/local." + kind, "sites", "single", str(og_tmp))
    lease = BandwidthPool(BudgetConfig(256 * 1024, 1)).reserve(spec)
    monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
    output = og_tmp / ("actual." + ("ts" if kind == "m3u8" else "mp4"))
    with worker_media_budget(spec, Emitter()), sdk_media_budget():
        with yt_dlp.YoutubeDL(
            dict(
                quiet=True,
                noprogress=True,
                format="bestvideo/best",
                fixup="never",
                check_formats=False,
                outtmpl=str(output),
                concurrent_fragment_downloads=2,
                skip_unavailable_fragments=False,
                retries=0,
                fragment_retries=0,
            )
        ) as ydl:
            info = ydl.extract_info(spec.url, download=True)
    BE.emit(
        "native-" + kind,
        dict(hits=hits, downloader=info.get("protocol"), bytes=output.stat().st_size if output.exists() else None),
    )
    assert info["protocol"] in ("m3u8_native", "http_dash_segments")
    assert ("GET", "/local." + kind) in hits
    assert all(("GET", "/" + name + "." + segment_ext) in hits for name in ("one", "two"))
    assert output.read_bytes() == FIRST + SECOND
    assert not list(og_tmp.glob("*.part")) and not list(og_tmp.glob("*.ytdl"))


def test_same_name_http_subclass_with_uncontrolled_implementation_is_refused(monkeypatch, og_tmp):
    import yt_dlp
    from yt_dlp.downloader.http import HttpFD
    from cozone.core.errors import UnsupportedError

    class Impostor(HttpFD):
        def real_download(self, filename, info_dict):
            Path(filename).write_bytes(b"must-not-run")
            return True

    Impostor.__name__ = "HttpFD"
    spec = TaskSpec("https://example.invalid/never-connect", "sites", "single", str(og_tmp))
    lease = BandwidthPool(BudgetConfig(1024, 1)).reserve(spec)
    monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
    output = og_tmp / "not-started.bin"
    with worker_media_budget(spec, Emitter()), sdk_media_budget(), yt_dlp.YoutubeDL(dict(quiet=True)) as ydl:
        with pytest.raises(UnsupportedError):
            Impostor(ydl, {}).download(str(output), dict(url=spec.url))
    assert not output.exists()
