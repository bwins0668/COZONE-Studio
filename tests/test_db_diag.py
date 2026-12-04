"""core/db_diag: redaction, structure-only shapes, landing in app.log (offline)."""
from __future__ import annotations

import json
import logging
import subprocess
import sys

import pytest

from cozone.core import db_diag, logsetup


@pytest.fixture(autouse=True)
def _clean():
    yield
    db_diag.shutdown()


@pytest.mark.parametrize("text,leak", [
    ('{"password": "hunter two!"}', "hunter"),
    ("token=abc123def", "abc123def"),
    ("api_token: abc123def", "abc123def"),
    ("username=user_test", "user_test"),
    ("{'authorization': 'rawtokenvalue'}", "rawtokenvalue"),
    ("mail me at some.one@example.org", "some.one"),
    ("jwt eyJhbGciOiJI.eyJzdWIiOjF9.c2lnbmF0dXJl end", "eyJ"),
    ("GET https://cdn.example.com/v/secret-path.m3u8?sign=zzz", "secret-path"),
    ("GET https://cdn.example.com/v/a.m3u8?foo=querypart", "querypart"),
    ("https://user:pw9@cdn.example.com/a", "pw9"),
    ("magnet:?xt=urn:btih:deadbeef", "deadbeef"),
    ("Max retries exceeded with url: /api/v1/x?q=keyword (Caused by X)", "keyword"),
])
def test_scrub_masks(text, leak):
    assert leak not in db_diag.scrub(text)


def test_scrub_keeps_host_and_plain_text():
    assert "https://cdn.example.com" in db_diag.scrub("GET https://cdn.example.com/v/a?b=c")
    assert db_diag.scrub("状态 unauth · 条目 48") == "状态 unauth · 条目 48"


def test_registered_secret_is_masked_until_forgotten():
    db_diag.register_secret("plain-live-value")
    assert "plain-live" not in db_diag.scrub("x plain-live-value y")
    db_diag.forget_secrets()
    assert "plain-live" in db_diag.scrub("x plain-live-value y")


def test_log_step_line(caplog):
    with caplog.at_level(logging.INFO, logger="cozone.db"):
        db_diag.log_step("detail", "reviews", True, "a\r\nb")
        db_diag.log_step("play", "source", False, "x" * 2000)
    first, second = caplog.records
    assert first.levelno == logging.INFO and first.getMessage() == "[detail] reviews ok | a b"
    assert second.levelno == logging.WARNING and len(second.getMessage()) == 400


def test_log_step_never_raises():
    class Bad:
        def __str__(self):
            raise ValueError

    db_diag.log_step(Bad(), "x", False, Bad())
    db_diag.register_secret(Bad())


def test_lands_in_app_log(tmp_path):
    logsetup.teardown_logging()
    try:
        path = logsetup.setup_logging(folder=tmp_path)
        db_diag.log_step("catalog", "done", True, "48 items token=abcdef999")
        text = path.read_text(encoding="utf-8")
    finally:
        logsetup.teardown_logging()
    assert "[catalog] done ok | 48 items" in text and "abcdef999" not in text


def test_describe_shape_has_structure_but_no_values():
    payload = {"movie": {"id": "OXyPOz", "title": "片名", "score": 4.5,
                         "preview_images": [{"large_url": "https://h.example/p/q.jpg?s=1"}],
                         "play_sources": {"1": True, "a8f3c9d2e1b04567aa99": "v"}}}
    shape = db_diag.describe_shape(payload)
    text = json.dumps(shape, ensure_ascii=False)
    for leak in ("OXyPOz", "片名", "4.5", "/p/q", "a8f3c9"):
        assert leak not in text
    movie = shape["movie"]
    assert movie["score"] == "float" and movie["title"] == "str"
    assert movie["play_sources"] == {"1": "bool", "<key>": "str"}


def test_describe_shape_depth_and_odd_input():
    assert db_diag.describe_shape([{"u": "https://h.example/p?s=1"}]) == {"list[1]": {"u": "url:h.example"}}
    assert db_diag.describe_shape({"a": {"b": 1}}, 1) == {"a": "dict[1]"}
    assert db_diag.describe_shape(None) == "NoneType"
    assert db_diag.describe_shape([], "x") == "?"


def test_shutdown_idempotent():
    db_diag.register_secret("abcdefgh")
    db_diag.shutdown()
    db_diag.shutdown()
    assert "abcdefgh" in db_diag.scrub("abcdefgh")


def test_no_gui_import():
    code = "import sys, cozone.core.db_diag; sys.exit(any(m.startswith('PySide6') for m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], timeout=60).returncode == 0
