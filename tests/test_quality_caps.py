"""v0.8 quality / size caps: ``TaskOptions.max_height`` and ``TaskOptions.max_file_mb`` (offline).

* the shared helpers in ``engines.base`` (``quality_of`` / ``pick_quality`` / ``note_quality``)
* ``MediaDownloader``: the size cap against a local HTTP server - Content-Length, the chunked probe's
  Content-Range total, a size hint, a leftover .part, dry-run (HEAD probe) - never a .part left behind
* ``common.dash_job`` with manifest sizes
* ``YtdlRunner``: ``format_sort res:N`` on the recorded Bilibili format list (real yt-dlp format
  selection, no network), the size match filter, yt-dlp ``max_filesize`` aborts
* ``gdl_runner.quality_patches``: X variants / TikTok gears (recorded ``bitrateInfo``)

Engine-level replays (Weibo, Douyin, Instagram, Threads, X, Bilibili) are in test_engine_parsers.py.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common, gdl_runner
from cozone.engines.base import MB, MediaDownloader, note_quality, pick_quality, quality_of

FIX = Path(__file__).resolve().parent / "fixtures"


def load(platform: str, name: str):
    return json.loads((FIX / platform / f"{name}.json").read_text("utf-8"))["data"]


class Em:
    def __init__(self):
        self.logs: list[tuple[str, str]] = []
        self.files: list[tuple[str, str, str]] = []
        self.total = 0
        self.ok = self.skip = self.fail = 0

    def log(self, msg, level="info"):
        self.logs.append((level, str(msg)))

    def warn(self, msg):
        self.log(msg, "warn")

    def add_total(self, n=1):
        self.total += n

    def file(self, status, path, msg="", dry_run=False):
        self.files.append((status, str(path), msg))
        setattr(self, status, getattr(self, status) + 1)

    def bytes(self, *a, **k):
        pass

    def mark_incomplete(self, reason=""):
        pass

    def text(self) -> str:
        return "\n".join(m for _, m in self.logs)


def spec(out: Path, **opts) -> TaskSpec:
    o = dict(sleep=0, timeout=5, file_workers=1, chunks=1)
    o.update(opts)
    return TaskSpec(url="https://example.test/x", platform="x", kind="single", out_dir=str(out),
                    options=TaskOptions(**o))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)


# ---------------------------------------------------------------- local server
class Server:
    """``/f/<name>`` serves ``files[name]`` (Range aware, HEAD supported unless ``no_head``)."""

    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.requests: list[tuple[str, str, dict]] = []
        self.no_head = False
        srv = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _reply(self, head: bool):
                srv.requests.append((self.command, self.path, dict(self.headers)))
                data = srv.files.get(self.path.rsplit("/", 1)[-1])
                if data is None or (head and srv.no_head):
                    self.send_response(404 if data is None else 405)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start, end = 0, len(data) - 1
                rng = self.headers.get("Range")
                if rng:
                    a, _, b = rng.split("=", 1)[1].partition("-")
                    start = int(a)
                    end = min(int(b), end) if b else end
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                else:
                    self.send_response(200)
                body = data[start:end + 1]
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if not head:
                    self.wfile.write(body)

            def do_GET(self):
                self._reply(False)

            def do_HEAD(self):
                self._reply(True)

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass                                    # a client closing after the headers (size cap) is expected

        self.srv = Quiet(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.srv.server_address[1]}/f/{name}"

    def gets(self, name: str) -> list:
        return [r for r in self.requests if r[0] == "GET" and r[1].endswith(name)]

    def close(self):
        self.srv.shutdown()


BIG = b"B" * (MB + MB // 2)        # 1.5 MB: over a 1 MB cap
SMALL = b"s" * (MB // 2)           # 0.5 MB


@pytest.fixture
def srv():
    s = Server({"big.mp4": BIG, "small.mp4": SMALL, "a.m4a": b"a" * (MB // 2), "v.m4v": b"v" * (MB // 2 + 1000)})
    yield s
    s.close()


def leftovers(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.rglob("*") if p.suffix in (".part", ".json", ".m4v", ".m4a", ".temp"))


# ---------------------------------------------------------------- helpers
def test_quality_of_label_short_side_height():
    assert quality_of(720, 1280) == 720 == quality_of(1280, 720)          # portrait 720x1280 is "720p"
    assert quality_of(540, 888, 480) == 480                               # the platform's label wins
    assert quality_of(718, 1276, "480p") == 480 and quality_of(0, 1080) == 1080 and quality_of() == 0
    assert quality_of(720, 1280, "") == 720 and quality_of("x", None) == 0


def test_pick_quality_cap_rules():
    cands = [{"q": q} for q in (1080, 720, 480, 360)]
    assert pick_quality(cands, 0) == (cands[0], cands[0])
    assert pick_quality(cands, 720)[0]["q"] == 720                        # exact
    assert pick_quality(cands, 600)[0]["q"] == 480                        # nearest lower
    assert pick_quality(cands, 480)[0]["q"] == 480
    assert pick_quality(cands, 240)[0]["q"] == 360                        # below all -> the smallest, never nothing
    assert pick_quality(cands, 4000)[0]["q"] == 1080
    assert pick_quality([], 720) == (None, None)
    # ties broken by rank; unknown qualities only count when nothing is known
    tied = [{"q": 720, "r": 1}, {"q": 720, "r": 5}, {"q": 0, "r": 9}]
    assert pick_quality(tied, 720, rank=lambda c: c["r"])[0]["r"] == 5
    assert pick_quality([{"q": 0, "r": 1}, {"q": 0, "r": 2}], 480, rank=lambda c: c["r"])[0]["r"] == 2


def test_note_quality_once_per_task():
    em = Em()
    note_quality(em, 720, 720, 720)                     # unchanged choice: quiet
    note_quality(em, 0, 480, 1080)                      # no cap: quiet
    assert em.logs == []
    note_quality(em, 720, 720, 1080)
    note_quality(em, 720, 480, 1080)                    # later videos of the task stay quiet
    assert [m for _, m in em.logs] == ["画质上限 720p：选择 720p（原画 1080p）"]
    em2 = Em()
    note_quality(em2, 240, 360, 1080)
    assert em2.text() == "画质上限 240p：没有不高于 240p 的画质，选择最低的 360p（原画 1080p）"


def test_size_cap_helpers(og_tmp):
    s = spec(og_tmp, max_file_mb=2)
    assert base.size_cap(s) == 2 * MB and base.size_cap(s.options) == 2 * MB and base.size_cap(spec(og_tmp)) == 0
    assert base.cap_message(s) == "超过大小上限 2 MB"
    assert base.over_size_cap(2 * MB + 1, s) and not base.over_size_cap(2 * MB, s) and not base.over_size_cap(None, s)
    assert not base.over_size_cap(10 ** 12, spec(og_tmp))
    assert base.height_cap(spec(og_tmp, max_height=720)) == 720 and base.height_cap(spec(og_tmp, max_height=-5)) == 0


# ---------------------------------------------------------------- MediaDownloader size cap
@pytest.mark.parametrize("chunks", [1, 4])
def test_downloader_skips_file_over_cap_by_content_length(srv, og_tmp, chunks):
    em = Em()
    dl = MediaDownloader(spec(og_tmp, max_file_mb=1, chunks=chunks), em)
    dl.add(srv.url("big.mp4"), og_tmp / "big.mp4")
    dl.add(srv.url("small.mp4"), og_tmp / "small.mp4")
    dl.wait()
    st = {Path(p).name: (s, m) for s, p, m in em.files}
    assert st["big.mp4"] == ("skip", "超过大小上限 1 MB")
    assert st["small.mp4"][0] == "ok" and (og_tmp / "small.mp4").read_bytes() == SMALL
    assert not (og_tmp / "big.mp4").exists() and leftovers(og_tmp) == []
    # only the first response's headers were read for the big file: one request, no retries
    assert len(srv.gets("big.mp4")) == 1


def test_downloader_size_hint_skips_without_a_request(srv, og_tmp):
    em = Em()
    dl = MediaDownloader(spec(og_tmp, max_file_mb=1), em)
    assert dl.add(srv.url("small.mp4"), og_tmp / "hinted.mp4", size=5 * MB) is False
    dl.wait()
    assert em.files == [("skip", str(og_tmp / "hinted.mp4"), "超过大小上限 1 MB")] and srv.requests == []
    with pytest.raises(base.TooLarge, match="超过大小上限 1 MB"):
        dl.fetch(srv.url("small.mp4"), og_tmp / "x.mp4", size=2 * MB)
    assert srv.requests == [] and leftovers(og_tmp) == []


def test_downloader_without_cap_downloads_big_files(srv, og_tmp):
    em = Em()
    dl = MediaDownloader(spec(og_tmp), em)
    dl.add(srv.url("big.mp4"), og_tmp / "big.mp4", size=5 * MB)     # a hint never matters without a cap
    dl.wait()
    assert em.files[0][0] == "ok" and (og_tmp / "big.mp4").stat().st_size == len(BIG)


def test_leftover_part_of_a_file_now_over_the_cap_is_removed(srv, og_tmp):
    path = og_tmp / "big.mp4"
    part = path.with_name("big.mp4.part")
    part.write_bytes(BIG[:1000])
    part.with_name("big.mp4.part.json").write_text(json.dumps({"total": len(BIG), "host": "127.0.0.1"}), "utf-8")
    em = Em()
    dl = MediaDownloader(spec(og_tmp, max_file_mb=1), em)
    dl.add(srv.url("big.mp4"), path)
    dl.wait()
    assert em.files == [("skip", str(path), "超过大小上限 1 MB")]
    assert leftovers(og_tmp) == [] and srv.requests == []          # decided from the sidecar's total


@pytest.mark.parametrize("no_head", [False, True])
def test_dry_run_reports_the_same_decision(srv, og_tmp, no_head):
    srv.no_head = no_head                                           # HEAD refused -> Range 0-0 probe
    em = Em()
    s = spec(og_tmp / "dry", max_file_mb=1, dry_run=True)
    dl = MediaDownloader(s, em)
    dl.add(srv.url("big.mp4"), og_tmp / "dry" / "big.mp4")
    dl.add(srv.url("small.mp4"), og_tmp / "dry" / "small.mp4")
    dl.wait()
    st = {Path(p).name: (s_, m) for s_, p, m in em.files}
    assert st == {"big.mp4": ("skip", "超过大小上限 1 MB"), "small.mp4": ("ok", "dry-run")}
    assert not (og_tmp / "dry").exists()                            # nothing written, no folder
    # without a cap dry-run opens no connection at all
    n = len(srv.requests)
    dl = MediaDownloader(spec(og_tmp / "dry", dry_run=True), Em())
    dl.add(srv.url("big.mp4"), og_tmp / "dry" / "big.mp4")
    assert len(srv.requests) == n


def test_probe_size_unknown_is_none(srv, og_tmp):
    dl = MediaDownloader(spec(og_tmp, max_file_mb=1), Em())
    assert dl.probe_size(srv.url("missing.mp4")) is None
    assert dl.probe_size([srv.url("missing.mp4"), srv.url("big.mp4")]) == len(BIG)
    assert dl.probe_size("http://127.0.0.1:9/nothing") is None       # connection refused -> unknown


# ---------------------------------------------------------------- DASH pair
def test_dash_job_skips_pair_over_cap(srv, og_tmp, monkeypatch):
    s = spec(og_tmp, max_file_mb=1)
    # manifest sizes: 0.6 + 0.6 MB > 1 MB together -> skipped before any request, fallback not used
    em = Em()
    dl = MediaDownloader(s, em)
    common.dash_job(dl, None, srv.url("v.m4v"), srv.url("a.m4a"), srv.url("small.mp4"), og_tmp / "d.mp4",
                    sizes=(int(0.6 * MB), int(0.6 * MB)))
    assert em.files == [("skip", str(og_tmp / "d.mp4"), "超过大小上限 1 MB")] and srv.gets("small.mp4") == []
    # sizes unknown: probed (HEAD), the pair (0.5 MB + 1000 B + 0.5 MB) is over 1 MB as well
    em = Em()
    dl = MediaDownloader(s, em)
    common.dash_job(dl, "ffmpeg.exe", srv.url("v.m4v"), srv.url("a.m4a"), None, og_tmp / "e.mp4")
    assert em.files == [("skip", str(og_tmp / "e.mp4"), "超过大小上限 1 MB")]
    assert srv.gets("v.m4v") == [] and leftovers(og_tmp) == []
    # dry-run: same decision, nothing written
    em = Em()
    dl = MediaDownloader(spec(og_tmp / "dry", max_file_mb=1, dry_run=True), em)
    monkeypatch.setattr(base, "DRY_RUN", True)
    common.dash_job(dl, None, srv.url("v.m4v"), srv.url("a.m4a"), None, og_tmp / "dry" / "f.mp4",
                    sizes=(2 * MB, None))
    assert em.files == [("skip", str(og_tmp / "dry" / "f.mp4"), "超过大小上限 1 MB")]
    common.dash_job(dl, None, srv.url("small.mp4"), None, None, og_tmp / "dry" / "g.mp4")
    assert em.files[-1][:2] == ("ok", str(og_tmp / "dry" / "g.mp4"))


def test_dash_job_under_cap_downloads(srv, og_tmp):
    em = Em()
    dl = MediaDownloader(spec(og_tmp, max_file_mb=2), em)
    common.dash_job(dl, None, srv.url("small.mp4"), None, None, og_tmp / "ok.mp4", sizes=(len(SMALL), None))
    assert em.files[0][0] == "ok" and (og_tmp / "ok.mp4").read_bytes() == SMALL


# ---------------------------------------------------------------- yt-dlp (Bilibili formats)
def _bili_info() -> dict:
    d = load("bilibili", "ytdlp_formats")
    info = {k: v for k, v in d.items() if k != "formats"}
    info["formats"] = [dict(f) for f in d["formats"]]
    info["_type"] = "video"
    return info


def _runner(og_tmp, **opts):
    from cozone.engines.ytdl_runner import YtdlRunner

    em = Em()
    r = YtdlRunner(spec(og_tmp, **opts), em, str(og_tmp / "%(id)s.%(ext)s"),
                   extra_opts={"format": "bv*+ba/b", "format_sort": ["res", "vcodec:h264", "fps"]})
    return r, em


@pytest.mark.parametrize("cap, height", [(0, 1080), (720, 720), (480, 480), (600, 480), (240, 360)])
def test_ytdl_res_cap_on_recorded_bilibili_formats(og_tmp, cap, height):
    r, em = _runner(og_tmp, max_height=cap)
    with r:
        info = r.ydl.process_ie_result(_bili_info(), download=False)
        video = info["requested_formats"][0]
        assert video["height"] == height and video["vcodec"].startswith("avc1")    # H.264 preferred as before
        assert info["requested_formats"][1]["vcodec"] == "none"                   # + the best audio
        r.note_quality(info)
    if cap and height != 1080:
        assert f"画质上限 {cap}p：" in em.text() and "原画 1080p" in em.text()
    else:
        assert "画质上限" not in em.text()
    if cap:
        assert r.ydl.params["format_sort"][0] == f"res:{cap}"


def test_ytdl_size_cap_match_filter_and_aborts(og_tmp):
    r, em = _runner(og_tmp, max_file_mb=1)
    with r:
        info = r.ydl.process_ie_result(_bili_info(), download=False)
        assert r.ydl.params["max_filesize"] == MB
        assert r.capped_by_size(info) == ""                       # recorded formats carry no exact size
        for f in info["requested_formats"]:
            f["filesize"] = 600 * 1024
        assert r.capped_by_size(info) == "超过大小上限 1 MB"
        r._announce(info)
        assert r._match_filter(info) == "超过大小上限 1 MB"         # process_info: rejected + reported once
        assert r._match_filter(info, incomplete=True) is None
        r.report_capped(info, "again", "x")
        assert em.files == [("skip", str(og_tmp / "BV1wP4y1P72h.mp4"), "超过大小上限 1 MB")]
        assert (r.capped, r.ok, r.skip, r.fail) == (1, 0, 0, 0)
    # yt-dlp's own downloader aborting on Content-Length: a cap skip, not a failure
    r, em = _runner(og_tmp, max_file_mb=1)

    def fake_extract(url, download=True):
        r._announce({"id": "v1", "title": "t"})
        r.ydl.params["logger"].debug("\r[download] File is larger than max-filesize (2000000 bytes > 1048576 bytes). Aborting.")
    r.ydl.extract_info = fake_extract
    assert r.download("https://www.bilibili.com/video/BV1") is True
    assert em.files == [("skip", "t", "超过大小上限 1 MB")] and r.fail == 0 and r.capped == 1


def test_bilibili_fetch_video_size_cap(og_tmp, monkeypatch):
    from cozone.engines import bilibili_engine as BLE

    eng = BLE.BilibiliEngine()
    eng.spec, eng.em = spec(og_tmp, max_file_mb=1, max_height=720), Em()
    eng._dl = None
    r, _ = _runner(og_tmp, max_file_mb=1, max_height=720)
    r.em = eng.em
    with r:
        info = r.ydl.process_ie_result(_bili_info(), download=False)
        for f in info["requested_formats"]:
            f["filesize"] = 700 * 1024
        eng._fetch_video(r, info)                                  # known sizes: skipped, nothing fetched
        assert eng.em.files == [("skip", str(og_tmp / "BV1wP4y1P72h.mp4"), "超过大小上限 1 MB")]
        assert "画质上限 720p：选择 720p（原画 1080p）" in eng.em.text() and eng._dl is None
        # a stream's Content-Length over the cap (TooLarge from fetch) -> the same skip, no yt-dlp fallback
        r2, em2 = _runner(og_tmp / "b", max_file_mb=1)
        with r2:
            info2 = r2.ydl.process_ie_result(_bili_info(), download=False)
            eng.em = r2.em = em2

            def boom(yr, inf):
                raise base.TooLarge("超过大小上限 1 MB")
            monkeypatch.setattr(eng, "_fetch_video", boom)
            monkeypatch.setattr(r2, "download", lambda url: pytest.fail("no yt-dlp fallback for a capped file"))
            assert eng._grab_entry(r2, info2, "https://www.bilibili.com/video/BV1wP4y1P72h") is True
            assert em2.files == [("skip", str(og_tmp / "b" / "BV1wP4y1P72h.mp4"), "超过大小上限 1 MB")]


# ---------------------------------------------------------------- gallery-dl extractor patches
def _tiktok_video() -> dict:
    return next(m for m in load("tiktok", "gdl_messages") if m["type"] == "Url")["kwdict"]["video"]


@pytest.mark.parametrize("cap, gear", [(720, "normal_720_0"), (600, "adapt_540_1"), (360, "adapt_540_1")])
def test_tiktok_gear_choice_on_recorded_bitrate_info(cap, gear):
    ch = gdl_runner._tiktok_gear_choice(_tiktok_video(), cap)
    assert ch["info"]["GearName"] == gear and ch["best_q"] == 720
    assert ch["size"] == int(ch["info"]["PlayAddr"]["DataSize"])


def test_quality_patches_tiktok_and_restore(og_tmp):
    from gallery_dl.extractor import tiktok

    orig = tiktok.TiktokExtractor._extract_video_urls
    video = _tiktok_video()
    em, hints = Em(), {}
    with gdl_runner.quality_patches(spec(og_tmp, max_height=600), em, hints):
        urls = tiktok.TiktokExtractor._extract_video_urls(None, video)
    gear = next(b for b in video["bitrateInfo"] if b["GearName"] == "adapt_540_1")["PlayAddr"]
    assert urls == gear["UrlList"]                                  # only the chosen gear, no other fallback
    assert hints == {u: int(gear["DataSize"]) for u in urls}
    assert em.text() == "画质上限 600p：选择 576p（原画 720p）"
    assert tiktok.TiktokExtractor._extract_video_urls is orig
    # no cap -> nothing patched, gallery-dl's own order (best first, every gear)
    with gdl_runner.quality_patches(spec(og_tmp), Em(), {}):
        assert tiktok.TiktokExtractor._extract_video_urls is orig


VARIANTS = load("x", "video_variants")


def test_quality_patches_x_variants(og_tmp, monkeypatch):
    from gallery_dl.extractor import twitter

    seen = []
    monkeypatch.setattr(twitter.TwitterExtractor, "_extract_media",
                        lambda self, tweet, entities, files: seen.append(entities))
    media = VARIANTS["mediaDetails"]
    em = Em()
    with gdl_runner.quality_patches(spec(og_tmp, max_height=480), em, {}):
        twitter.TwitterExtractor._extract_media(None, {}, media, [])
    kept = seen[0][0]["video_info"]["variants"]
    assert [v["url"] for v in kept] == [v["url"] for v in media[0]["video_info"]["variants"] if "/480x" in v["url"]]
    assert seen[0][1] is media[1]                                   # photos untouched
    assert media[0]["video_info"]["variants"] != kept               # the recorded data itself is not modified
    assert em.text() == "画质上限 480p：选择 480p（原画 720p）"
    assert twitter.TwitterExtractor._extract_media.__name__ == "<lambda>"     # restored


def test_gdl_runner_sets_downloader_caps(og_tmp, monkeypatch):
    from gallery_dl import config

    got = {}

    class FakeJob:
        def __init__(self, url, parent=None):
            got["http"] = config.get(("downloader", "http"), "filesize-max")
            got["ytdl"] = config.get(("downloader", "ytdl"), "raw-options")
            self.status = 0

        def run(self):
            return 0
    monkeypatch.setattr("gallery_dl.job.DownloadJob", FakeJob)
    em = Em()
    em.ok = 1                                                       # "something was downloaded": no error raised
    gdl_runner.run_gallery_dl(spec(og_tmp, max_file_mb=3, max_height=720), em, "https://x.com/i/status/1")
    hooks = got["ytdl"].pop("postprocessor_hooks")         # v0.17: the 「视频合并中…」 hook is always there
    assert len(hooks) == 1 and callable(hooks[0])
    assert got == {"http": "3M", "ytdl": {"format_sort": ["res:720"]}}
