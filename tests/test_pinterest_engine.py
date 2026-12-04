"""Real gallery-dl Pinterest resources on loopback: pin, boards, sections, created feed and errors."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import site_server as SS
from cozone.core import platforms
from cozone.core.errors import PermanentError, RateLimitedError, TransientError
from cozone.engines.pinterest_engine import PinterestEngine
from test_contracts_v018_engines import make_em, spec_of

HOST, CDN = "www.pinterest.com", "cdn.example.test"
PIN = json.loads((Path(__file__).parent / "fixtures/pinterest/pin.json").read_text("utf-8"))
pytestmark = pytest.mark.skipif(not platforms.builtin("pinterest"), reason="Pinterest 已通过平台开关关闭")


def response(data, bookmark="-end-"):
    return {"resource_response": {"data": data}, "resource": {"options": {"bookmarks": [bookmark]}}}


@pytest.fixture
def site(monkeypatch):
    from gallery_dl.extractor.common import Extractor

    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, [HOST, CDN])
        monkeypatch.setattr(Extractor, "sleep", lambda *a, **kw: None)
        monkeypatch.setattr(Extractor, "wait", lambda *a, **kw: None)
        server.add(CDN, "/pin.jpg", b"\xff\xd8" + b"J" * 300)
        server.add_json(HOST, "/resource/PinResource/get/", response(PIN))
        server.add_json(HOST, "/resource/BoardResource/get/", response(PIN["board"]))
        yield server


def run(site, out, path="/pin/123/", **opts):
    em, rec = make_em()
    spec = spec_of(f"https://{HOST}{path}", out, "pinterest", **opts)
    spec.ffmpeg = SS.ffmpeg_exe()
    with SS.local_only(site):
        PinterestEngine().run(spec, em)
    return em, rec


def test_real_pin_has_publisher_date_and_caption(site, og_tmp):
    em, _ = run(site, og_tmp)
    folder = og_tmp / "pinterest/alice"
    assert (folder / "20260103_123_1.jpg").read_bytes().startswith(b"\xff\xd8") and em.ok == 1
    caption = (folder / "20260103_123.txt").read_text("utf-8")
    assert all(s in caption for s in ("离线 Pin", "手写的 Pinterest", "https://source.example.test/item", "画板"))


def test_board_pagination_and_section_names(site, og_tmp):
    first, second = copy.deepcopy(PIN), copy.deepcopy(PIN)
    second["id"] = "124"
    def feed(hit):
        options = json.loads(hit.query["data"])["options"]
        body = response([second] if options.get("bookmarks") else [first],
                        "-end-" if options.get("bookmarks") else "next")
        return 200, {"Content-Type": "application/json"}, json.dumps(body)
    site.add(HOST, "/resource/BoardFeedResource/get/", feed)
    em, _ = run(site, og_tmp, "/alice/board/", stop_on_existing=0)
    assert em.ok == 2 and site.count(HOST, "/resource/BoardFeedResource/get/") == 2
    assert (og_tmp / "pinterest/alice/画板/20260103_124_1.jpg").is_file()
    section = {"id": "20", "title": "分区", "board": PIN["board"]}
    site.add_json(HOST, "/resource/BoardSectionResource/get/", response(section))
    site.add_json(HOST, "/resource/BoardSectionPinsResource/get/", response([PIN]))
    em, _ = run(site, og_tmp, "/alice/board/section/")
    assert em.ok == 1 and (og_tmp / "pinterest/alice/画板/分区/20260103_123_1.jpg").is_file()


def test_user_boards_and_created_feed(site, og_tmp):
    site.add_json(HOST, "/resource/BoardsResource/get/", response([PIN["board"]]))
    site.add_json(HOST, "/resource/BoardFeedResource/get/", response([PIN]))
    em, _ = run(site, og_tmp, "/alice/")
    assert em.ok == 1 and (og_tmp / "pinterest/alice/画板/20260103_123_1.jpg").is_file()
    site.add_json(HOST, "/resource/UserActivityPinsResource/get/", response([PIN]))
    em, _ = run(site, og_tmp, "/alice/_created/")
    assert em.ok == 1 and (og_tmp / "pinterest/alice/20260103_123_1.jpg").is_file()


def test_pin_dry_run_and_date_filter_write_nothing(site, og_tmp):
    em, rec = run(site, og_tmp / "dry", dry_run=True)
    assert em.ok == 1 and rec.files("ok")[0]["dry_run"] and not (og_tmp / "dry").exists()
    site.add_json(HOST, "/resource/BoardFeedResource/get/", response([PIN]))
    em, _ = run(site, og_tmp / "dated", "/alice/board/", date_to="20260102")
    assert em.ok == 0 and not list((og_tmp / "dated").rglob("*.jpg"))


def test_video_pin_runs_real_gallery_dl_ytdl_hls_path(site, og_tmp):
    pin = copy.deepcopy(PIN)
    playlist = SS.add_hls(site, CDN)
    pin["videos"] = {"video_list": {"V_HLSV4": {"url": playlist, "width": 160, "height": 90}}}
    site.add_json(HOST, "/resource/PinResource/get/", response(pin))
    em, _ = run(site, og_tmp)
    assert em.ok == 1 and (og_tmp / "pinterest/alice/20260103_123_1.mp4").stat().st_size > 1000


def test_incremental_stop_in_one_board_does_not_skip_the_next_board(site, og_tmp):
    old = og_tmp / "pinterest/alice/画板/20260103_123_1.jpg"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"J" * 300)
    board = {**PIN["board"], "id": "11", "name": "新画板", "url": "/alice/newboard/"}
    pin = {**PIN, "id": "124"}
    site.add_json(HOST, "/resource/BoardsResource/get/", response([PIN["board"], board]))
    def metadata(hit):
        selected = board if json.loads(hit.query["data"])["options"]["slug"] == "newboard" else PIN["board"]
        return 200, {"Content-Type": "application/json"}, json.dumps(response(selected))
    def feed(hit):
        selected = pin if json.loads(hit.query["data"])["options"]["board_id"] == "11" else PIN
        return 200, {"Content-Type": "application/json"}, json.dumps(response([selected]))
    site.add(HOST, "/resource/BoardResource/get/", metadata)
    site.add(HOST, "/resource/BoardFeedResource/get/", feed)
    em, _ = run(site, og_tmp, "/alice/", stop_on_existing=1)
    assert em.ok == 1 and em.skip == 1 and (og_tmp / "pinterest/alice/新画板/20260103_124_1.jpg").is_file()


@pytest.mark.parametrize("status,cls", [(404, PermanentError), (429, RateLimitedError), (500, TransientError)])
def test_real_pin_resource_errors_are_classified(site, og_tmp, status, cls):
    site.add_json(HOST, "/resource/PinResource/get/", {}, status=status)
    with pytest.raises(cls):
        run(site, og_tmp)
