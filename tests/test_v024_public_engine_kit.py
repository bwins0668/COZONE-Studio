"""Copyable public-engine end-to-end fixture: no real site, account or registry mutation."""
from __future__ import annotations

import base64
import copy
import io
import json
from pathlib import Path

import pytest

from examples.public_engine_kit.engine import HOST, KEY, MEDIA_HOST, emit_example_attempt, parse_demo_link
from cozone import engines
from cozone.core import platforms
from cozone.core.events import Emitter, parse_line
from cozone.core.library import Library
from cozone.core.models import TaskOptions, TaskSpec
from tests import site_server as SS

FIXTURES = Path(__file__).resolve().parents[1] / "examples/public_engine_kit/fixtures"
PUBLIC = json.loads((FIXTURES / "public_item.json").read_text("utf-8"))
PRIVATE = json.loads((FIXTURES / "private_item.json").read_text("utf-8"))
PNG = base64.b64decode((FIXTURES / "one_pixel.png.b64").read_text("ascii").strip(), validate=True)


@pytest.fixture
def site(monkeypatch, fresh_appdata):
    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, (HOST, MEDIA_HOST))
        server.add_json(HOST, "/api/public/posts/Post-1", copy.deepcopy(PUBLIC))
        server.add(MEDIA_HOST, "/assets/Post-1.png", PNG, content_type="image/png")
        yield server


def spec(out, **options):
    values = dict(file_workers=1, chunks=1, timeout=5, captions=True)
    values.update(options)
    return TaskSpec(url=f"https://{HOST}/posts/Post-1", platform=KEY, kind="single", out_dir=str(out),
                    options=TaskOptions(**values))


def attempt(server, task, control=None):
    capture = io.StringIO()
    emitter = Emitter(capture)
    if control is not None:
        emitter.control.put(control)
    with SS.local_only(server) as guard:
        result = emit_example_attempt(task, emitter)
    events = [parse_line(line) for line in capture.getvalue().splitlines() if line]
    assert all(isinstance(e, dict) for e in events)
    assert events[-1]["t"] == "done" and guard.attempts == []
    return result, emitter, events


@pytest.mark.parametrize("mode,expected_api,expected_ok", [
    ("save", 1, 1), ("probe", 1, 1), ("images-off", 0, 0), ("max-zero", 0, 0),
])
def test_public_single_post_end_to_end(site, og_tmp, mode, expected_api, expected_ok):
    out = og_tmp / "downloads"
    options = {"dry_run": True} if mode == "probe" else {"images": False} if mode == "images-off" else {"max_items": 0} if mode == "max-zero" else {}
    result, emitter, events = attempt(site, spec(out, **options))
    assert result == "ok" and (emitter.ok, emitter.fail) == (expected_ok, 0)
    assert site.count(HOST, "/api/public/posts/Post-1") == expected_api
    assert KEY not in engines.REGISTRY and not any(p.key == KEY for p in platforms.REGISTRY)
    assert parse_demo_link(f"https://{HOST}/posts/Post-1").ident == "Post-1", "case-sensitive identity is preserved"
    target = out / KEY / "demo_author/20260101_Post-1_1.png"
    if mode == "save":
        assert target.read_bytes() == PNG
        assert site.count(MEDIA_HOST, "/assets/Post-1.png", method="GET") == 1
        caption = target.with_name("20260101_Post-1.txt").read_text("utf-8")
        assert PUBLIC["title"] in caption and PUBLIC["text"] in caption and f"https://{HOST}/posts/Post-1" in caption
        lib = Library(og_tmp / "example-index.db", fts=False)
        try:
            added = lib.add_file(target, root=out, meta={"platform": KEY, "author": "demo_author", "work_id": "Post-1", "date": "20260101"})
            row = lib.row(added["item_id"])
            assert row["platform"] == KEY and row["work_id"] == "Post-1" and PUBLIC["text"] in row["caption"]
        finally:
            lib.close()
    else:
        assert not out.exists(), "probe and empty selection must create neither media nor captions"
        assert site.count(MEDIA_HOST) == 0
        if mode == "probe":
            assert [e for e in events if e["t"] == "file"][0]["dry_run"] is True


@pytest.mark.parametrize("status,expected_kind", [(401, "unsupported"), (403, "unsupported"),
    (404, "permanent"), (429, "rate_limited"), (503, "transient")])
def test_http_refusals_are_structured_and_never_trigger_a_second_access_method(site, og_tmp, status, expected_kind):
    site.add_json(HOST, "/api/public/posts/Post-1", {}, status=status)
    out = og_tmp / "refused"
    result, emitter, events = attempt(site, spec(out))
    error = next(e for e in events if e["t"] == "error")
    assert result == error["kind"] == expected_kind
    assert error["need_login"] is False and error["need_verify"] is False
    assert site.count(HOST) == 1 and site.count(MEDIA_HOST) == 0
    assert emitter.ok == 0 and not out.exists()


@pytest.mark.parametrize("case", ["private", "foreign-media", "identity-mismatch"])
def test_metadata_refusals_leave_no_download_tree(site, og_tmp, case):
    data = copy.deepcopy(PRIVATE if case == "private" else PUBLIC)
    if case == "foreign-media":
        data["media"][0]["url"] = "https://not-approved.example/assets/Post-1.png"
    if case == "identity-mismatch":
        data["id"] = "Other-Post"
    site.add_json(HOST, "/api/public/posts/Post-1", data)
    out = og_tmp / "refused"
    result, emitter, events = attempt(site, spec(out))
    expected = "transient" if case == "identity-mismatch" else "unsupported"
    assert result == next(e for e in events if e["t"] == "error")["kind"] == expected
    assert site.count(HOST) == 1 and site.count(MEDIA_HOST) == 0 and emitter.ok == 0
    assert not out.exists()


@pytest.mark.parametrize("url", ["http://gallery.example/posts/Post-1", "https://gallery.example/private/Post-1",
    "https://gallery.example.evil.example/posts/Post-1", "https://user:fake@gallery.example/posts/Post-1"])
def test_link_refusal_happens_before_any_request(site, og_tmp, url):
    task = spec(og_tmp / "refused")
    task.url = url
    result, _emitter, events = attempt(site, task)
    assert result == next(e for e in events if e["t"] == "error")["kind"] == "unsupported"
    assert site.hits == [] and not Path(task.out_dir).exists()


def test_existing_file_uses_real_skip_and_cancellation_starts_no_request(site, og_tmp):
    out = og_tmp / "downloads"
    assert attempt(site, spec(out))[0] == "ok"
    media_hits = site.count(MEDIA_HOST)
    result, emitter, _events = attempt(site, spec(out))
    assert result == "ok" and emitter.skip == 1 and emitter.ok == 0
    assert site.count(MEDIA_HOST) == media_hits
    before = len(site.hits)
    result, emitter, events = attempt(site, spec(og_tmp / "cancelled"), {"op": "stop", "why": "cancel"})
    assert result == "stopped" and events[-1]["stopped"] is True and emitter.ok == 0
    assert not any(e["t"] == "error" for e in events) and len(site.hits) == before


def test_public_example_never_opens_a_supplied_cookie_file(site, og_tmp, monkeypatch):
    from cozone.engines import base
    canary = og_tmp / "not-an-account.txt"
    canary.write_text("synthetic fixture sentinel, not a browser cookie export", "utf-8")
    original = canary.read_bytes()

    def forbidden(*args, **kwargs):
        raise AssertionError("the public template must not read any configured credentials")

    monkeypatch.setattr(base, "load_cookiejar", forbidden)
    task = spec(og_tmp / "downloads")
    task.cookies = {"file": str(canary)}
    assert attempt(site, task)[0] == "ok" and canary.read_bytes() == original


def test_first_media_429_stops_before_requesting_second_media(site, og_tmp):
    data = copy.deepcopy(PUBLIC)
    second_path = "/assets/Post-2.png"
    data["media"].append({"kind": "image", "url": f"https://{MEDIA_HOST}{second_path}"})
    site.add_json(HOST, "/api/public/posts/Post-1", data)
    site.add(MEDIA_HOST, "/assets/Post-1.png", b"fixture rate limit", status=429,
             headers={"Retry-After": "600"})
    site.add(MEDIA_HOST, second_path, PNG, content_type="image/png")
    out = og_tmp / "media-rate-refused"
    # One real downloader worker makes visiting the second media an observable
    # continuation after the first refusal, rather than an already-running peer.
    result, emitter, events = attempt(site, spec(out, file_workers=1, chunks=1))
    errors = [event for event in events if event["t"] == "error"]
    assert site.count(HOST, "/api/public/posts/Post-1") == 1
    assert site.count(MEDIA_HOST, "/assets/Post-1.png", method="GET") == 1
    assert (result, [error["kind"] for error in errors],
            site.count(MEDIA_HOST, second_path)) == ("rate_limited", ["rate_limited"], 0)
    assert errors[0]["need_login"] is False and errors[0]["need_verify"] is False
    assert emitter.ok == 0 and events[-1]["ok"] == 0
    assert not any(out.rglob("*.png")) and not any(out.rglob("*.txt"))
