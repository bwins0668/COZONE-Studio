"""Owned parser child contracts, using offline text and this test's exact handles (T)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from cozone.core import resource_parse as P
from cozone.core.resource_models import ResourceHit, ResourceSource, SearchPage
from cozone.core.resource_rules import load_builtin_catalog
from cozone.core.resource_transport import ResourceCancelled, ResourceFetchError

VALIDATION_PHASE = "timing"
HASH = "0123456789abcdef0123456789abcdef01234567"


def source(name="1024BT"):
    return next(item for item in load_builtin_catalog().sources if item.name == name)


@pytest.fixture
def processes(monkeypatch):
    created = []
    original = P.subprocess.Popen

    def launch(*args, **kwargs):
        assert kwargs.get("creationflags", 0) & 0x4  # CREATE_SUSPENDED, not exported by subprocess
        process = original(*args, **kwargs)
        created.append(process)
        return process

    monkeypatch.setattr(P.subprocess, "Popen", launch)
    yield created
    for process in created:
        assert process.poll() is not None, "the exact owned child must be reaped"
        assert process.stdin.closed and process.stdout.closed
        assert process._handle.closed, "the original Windows Popen handle must be closed"


@pytest.fixture(autouse=True)
def jobs(monkeypatch):
    owned = []
    original = P._OwnedJob

    class RecordingJob(original):
        def __init__(self):
            super().__init__()
            owned.append(self)

    monkeypatch.setattr(P, "_OwnedJob", RecordingJob)
    yield owned
    for job in owned:
        assert job.drained, "every Job must reach observed ActiveProcesses == 0"
        assert job.handle is None, "every original Job handle must close"


def command_for(monkeypatch, tmp_path, code):
    script = tmp_path / "owned_parser_fixture.py"
    script.write_text(code, "utf-8")
    monkeypatch.setattr(P, "_worker_command", lambda: [sys.executable, "-I", "-B", str(script)])


def blocking_parser(monkeypatch, tmp_path):
    marker = tmp_path / "parser_entered"
    # Patch only the trusted function inside this particular owned fixture process.
    # Its deliberate infinite wait ignores all cooperative parser checks.
    code = (
        "import sys,time\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(P.__file__).resolve().parents[2])!r})\n"
        "from cozone.core import resource_parsers as parser\n"
        f"def blocked(*args, **kwargs):\n Path({str(marker)!r}).write_text('entered')\n time.sleep(60)\n"
        "parser.parse_page=blocked\n"
        "from cozone.core.resource_parse_worker import worker_main\n"
        "raise SystemExit(worker_main())\n"
    )
    command_for(monkeypatch, tmp_path, code)
    return marker


def test_real_page_and_detail_round_trip_preserve_distinct_dto_metadata(processes):
    src = source()
    body = (f'<h2><a href="/detail/1">Release one</a></h2><p>1 GiB 2026-02-13</p>'
            f'<a href="magnet:?xt=urn:btih:{HASH}">磁力链接</a><a href="?page=2">下一页</a>')
    page = P.parse_page(src, body, url="https://example.test/search")
    assert isinstance(page, SearchPage) and not page.error and page.has_more
    assert len(page.hits) == 1 and isinstance(page.hits[0], ResourceHit)
    hit = page.hits[0]
    assert hit.title == "Release one" and hit.info_hash == HASH
    assert hit.detail_url == "https://example.test/detail/1"
    assert hit.size_bytes == 1024**3 and hit.date_text == "2026-02-13"
    other_hash = "abcdef0123456789abcdef0123456789abcdef01"
    detail = P.parse_detail(src, f'<h1>Release</h1><a href="magnet:?xt=urn:btih:{HASH}">One</a>'
                            f'<a href="magnet:?xt=urn:btih:{other_hash}">Two</a>',
                            "https://example.test/detail/1")
    assert isinstance(detail, tuple) and [item.info_hash for item in detail] == [HASH, other_hash]
    assert all(item.detail_url == "https://example.test/detail/1" for item in detail)
    assert all(item.size_bytes is None and item.date_text == "" for item in detail)
    assert len(processes) == 2


def test_real_api_page_round_trip_preserves_pagination_and_warnings(processes):
    document = {"code": 200, "data": {"total": 22, "list": [
        {"torrentName": "测试视频", "torrentSize": 2048, "hashInfo": HASH,
         "createTime": "2026-01-02", "id": "x&y"},
        {"torrentName": "No hash", "hashInfo": "invalid"},
    ]}}
    page = P.parse_page(source("CLKD"), json.dumps(document), url="https://example.test/")
    assert page.total == 22 and page.has_more and not page.error and page.warnings
    assert len(page.hits) == 2 and page.hits[0].info_hash == HASH
    assert page.hits[0].size_bytes == 2048 and page.hits[0].date_text == "2026-01-02"
    assert page.hits[0].detail_url.endswith("id=x%26y")
    assert not page.hits[1].downloadable


@pytest.mark.parametrize("kwargs", [
    {"text": b"html"}, {"text": "x" * (4 * 1024 * 1024 + 1)},
    {"text": "汉" * (2 * 1024 * 1024)},  # encoded bytes, not only Python character count
    {"page": True}, {"page": 0}, {"page": 1.5}, {"url": "https://example.test/\x00"},
    {"source": ResourceSource("", "bad", "https://example.test/")},
])
def test_invalid_input_is_rejected_before_any_process(monkeypatch, kwargs):
    monkeypatch.setattr(P.subprocess, "Popen", lambda *a, **kw: pytest.fail("invalid input must not spawn"))
    arguments = {"source": source(), "text": "<h1>offline</h1>", **kwargs}
    with pytest.raises(ResourceFetchError):
        P.parse_page(**arguments)


def test_cancelled_expired_and_nonfinite_budget_never_spawn(monkeypatch):
    monkeypatch.setattr(P.subprocess, "Popen", lambda *a, **kw: pytest.fail("cancelled/expired must not spawn"))
    event = threading.Event()
    event.set()
    with pytest.raises(ResourceCancelled):
        P.parse_page(source(), "", stop=event)
    for deadline in (time.monotonic() - 1, float("nan"), float("inf"), True):
        with pytest.raises(ResourceFetchError):
            P.parse_detail(source(), "", deadline=deadline)


def test_frozen_command_uses_early_worker_switch(monkeypatch):
    command = P._worker_command()
    assert command[0] == sys.executable and command[-2:] == ["-m", "cozone.core.resource_parse_worker"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert P._worker_command() == [sys.executable, "--resource-parse"]


def test_deadline_kills_parser_ignoring_cooperative_checks_and_reaps(processes, monkeypatch, tmp_path):
    marker = blocking_parser(monkeypatch, tmp_path)
    start = time.monotonic()
    with pytest.raises(ResourceFetchError, match="时限"):
        P.parse_page(source(), "<h1>offline</h1>", deadline=start + 1.5)
    assert marker.exists(), "the owned process actually entered the blocking parser"
    assert time.monotonic() - start < 4
    assert len(processes) == 1 and processes[0].poll() is not None


def test_cancel_kills_actual_parser_and_only_then_returns_capacity(processes, monkeypatch, tmp_path):
    marker = blocking_parser(monkeypatch, tmp_path)
    start = time.monotonic()
    with pytest.raises(ResourceCancelled):
        P.parse_page(source(), "<h1>offline</h1>", stop=marker.exists, deadline=start + 4)
    assert marker.exists() and time.monotonic() - start < 4
    assert processes and processes[0].poll() is not None and processes[0]._handle.closed
    permits = []
    try:
        for _ in range(P.MAX_WORKERS):
            assert P._SLOTS.acquire(blocking=False), "capacity must return after actual physical reap"
            permits.append(True)
        assert not P._SLOTS.acquire(blocking=False)
    finally:
        for _ in permits:
            P._SLOTS.release()


def test_child_not_reading_large_stdin_cannot_hold_deadline(processes, monkeypatch, tmp_path):
    marker = tmp_path / "nonreader_entered"
    command_for(monkeypatch, tmp_path,
                f"import time\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('entered')\ntime.sleep(60)\n")
    start = time.monotonic()
    with pytest.raises(ResourceFetchError, match="时限"):
        P.parse_page(source(), "x" * (512 * 1024), deadline=start + 1.5)
    assert marker.exists() and time.monotonic() - start < 4
    assert processes and processes[0].poll() is not None


def test_reply_overflow_is_stopped_and_owned_child_reaped(processes, monkeypatch, tmp_path):
    command_for(monkeypatch, tmp_path,
                "import sys,time\nsys.stdin.buffer.read()\n"
                f"sys.stdout.buffer.write(b'x' * ({P.MAX_REPLY} + 1))\nsys.stdout.buffer.flush()\ntime.sleep(60)\n")
    start = time.monotonic()
    with pytest.raises(ResourceFetchError):
        P.parse_page(source(), "offline", deadline=start + 4)
    assert time.monotonic() - start < 4
    assert processes and processes[0].poll() is not None


def valid_page_wire():
    return {"ok": True, "operation": "page", "value": {
        "source_id": source().id, "hits": [ResourceHit(source().id, "offline").to_dict()],
        "page": 1, "has_more": False, "total": None, "error": "", "warnings": [],
    }}


@pytest.mark.parametrize("mutation", [
    "not-object", "not-bool-ok", "operation", "missing-page-fields", "boolean-page",
    "foreign-source", "unknown-hit-field", "negative-size", "too-many-aliases",
    "boolean-total", "warnings-type",
])
def test_invalid_worker_dto_never_enters_controller_results(processes, monkeypatch, tmp_path, mutation):
    wire = valid_page_wire()
    if mutation == "not-object":
        wire = []
    elif mutation == "not-bool-ok":
        wire["ok"] = 1
    elif mutation == "operation":
        wire["operation"] = "detail"
    elif mutation == "missing-page-fields":
        wire["value"] = {}
    elif mutation == "boolean-page":
        wire["value"]["page"] = True
    elif mutation == "foreign-source":
        wire["value"]["hits"][0]["source_id"] = "unconfigured"
    elif mutation == "unknown-hit-field":
        wire["value"]["hits"][0]["injected"] = "unexpected"
    elif mutation == "negative-size":
        wire["value"]["hits"][0]["size_bytes"] = -1
    elif mutation == "too-many-aliases":
        wire["value"]["hits"][0]["origin_keys"] = ["a"] * 257
    elif mutation == "boolean-total":
        wire["value"]["total"] = True
    elif mutation == "warnings-type":
        wire["value"]["warnings"] = "not an array"
    command_for(monkeypatch, tmp_path,
                "import sys\nsys.stdin.buffer.read()\n"
                f"sys.stdout.write({json.dumps(wire, ensure_ascii=True)!r})\nsys.stdout.flush()\n")
    with pytest.raises(ResourceFetchError):
        P.parse_page(source(), "offline", deadline=time.monotonic() + 4)
    assert len(processes) == 1 and processes[0].poll() is not None


@pytest.mark.parametrize("document", [b"[]", b"{}", b"not-json", b'{"operation":"page"}'])
def test_worker_rejects_invalid_stdin_without_importing_settings(document):
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "cozone.core.resource_parse_worker"],
                            input=document, capture_output=True, timeout=10,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode in (0, 1)
    response = json.loads(result.stdout)
    assert response["ok"] is False and response["kind"] == "ResourceFetchError"
    assert isinstance(response["error"], str) and len(response["error"]) <= 300


def test_worker_import_is_pure_without_gui_settings_or_requests():
    code = ("import json,sys; import cozone.core.resource_parse_worker; "
            "print(json.dumps([n for n in sys.modules if n.startswith("
            "('PySide6', 'requests', 'cozone.core.settings', 'cozone.gui'))]))")
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code],
                            capture_output=True, text=True, timeout=10,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == []
