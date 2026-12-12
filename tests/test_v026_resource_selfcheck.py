"""Finite internal diagnostics: deny unisolated requests and run real source cases.

These are source regression tests. Only the separate frozen launcher may claim
that full/lite EXEs executed these cases.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

import pytest

from cozone.core import resource_selfcheck_worker as worker

ROOT = Path(__file__).resolve().parents[1]


def sandbox(parent):
    root = parent / ("og-v027-selfcheck-" + uuid.uuid4().hex)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".cozone-resource-selfcheck").write_text(worker.MARKER, encoding="utf-8")
    env = dict(os.environ)
    for key in list(env):
        upper = key.upper()
        if (upper.startswith(("PYTHON", "QTWEBENGINE", "CHROME", "CHROMIUM"))
                or upper in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "QT_PLUGIN_PATH",
                             "QML2_IMPORT_PATH"}):
            env.pop(key)
    for key in worker.PROFILE_KEYS:
        path = root / key
        path.mkdir()
        env[key] = str(path)
    env.update(QT_QPA_PLATFORM="offscreen", OG_VISITOR="0", OG_XHS_BROWSER="0", PYTHONDONTWRITEBYTECODE="1")
    return root, env


def test_v0281_selfcheck_retains_resource_media_cases_and_requires_media_assets():
    original = ("catalog_and_licenses", "owned_native_core", "parse_worker_cli", "parse_parent_supervision",
                "resource_ui", "subtitle_none_all_languages", "favorites", "bt_removed", "browser_capability")
    assert worker.CASES == original + ("media_discovery", "media_browser", "motion", "media_transfer",
                                       "music_collection", "ebook_collection", "connection_session_download",
                                       "collection_direct_download")
    assert worker.SCHEMA == "cozone.v0281.resource-selfcheck.v1"
    assert set(worker._IMPLEMENTATIONS) == set(worker.CASES)
    assert len(worker.RESOURCE_FILES) == len(set(worker.RESOURCE_FILES)) == 11
    assert {"cozone/resources/media_observer.js", "cozone/resources/platform-capabilities.json"} <= set(
        worker.RESOURCE_FILES)


@pytest.mark.parametrize("raw", [b"", b"{}", b"[]", b"null", b'{"case":"favorites","case":"favorites","sandbox":"x"}',
    b'{"case":"favorites","sandbox":"x","code":"pass"}', b'{"case":"eval","sandbox":"x"}',
    b'{"case":true,"sandbox":"x"}', b'{"case":"favorites","sandbox":false}',
    b'{"case":"favorites","sandbox":NaN}', b"x" * (worker.MAX_REQUEST + 1)])
def test_internal_selfcheck_rejects_untyped_or_executable_requests(raw):
    with pytest.raises((ValueError, OSError)):
        worker._request(raw)


def test_internal_selfcheck_requires_all_six_exact_owned_profile_paths(og_tmp, monkeypatch):
    root, env = sandbox(og_tmp)
    for key in worker.PROFILE_KEYS:
        monkeypatch.setenv(key, env[key])
    raw = json.dumps({"case": "favorites", "sandbox": str(root)}).encode()
    assert worker._request(raw) == ("favorites", root)
    monkeypatch.setenv("APPDATA", str(root))
    with pytest.raises(ValueError, match="APPDATA"):
        worker._request(raw)


def test_internal_selfcheck_replaces_bt_admission_with_retirement_evidence(og_tmp, monkeypatch):
    root, env = sandbox(og_tmp)
    for key in worker.PROFILE_KEYS:
        monkeypatch.setenv(key, env[key])
    assert "bt_removed" in worker.CASES and "bt_admission" not in worker.CASES
    request = {"case": "bt_removed", "sandbox": str(root)}
    assert worker._request(json.dumps(request).encode()) == ("bt_removed", root)
    with pytest.raises(ValueError, match="unknown selfcheck case"):
        worker._request(json.dumps({**request, "case": "bt_admission"}).encode())


@pytest.mark.parametrize("change", ["marker_missing", "marker_changed", "marker_oversized", "unowned_name",
                                    "relative_path"])
def test_internal_selfcheck_denies_missing_or_ambiguous_ownership(og_tmp, monkeypatch, change):
    root, env = sandbox(og_tmp)
    for key in worker.PROFILE_KEYS:
        monkeypatch.setenv(key, env[key])
    marker = root / ".cozone-resource-selfcheck"
    if change == "marker_missing":
        marker.unlink()
    elif change == "marker_changed":
        marker.write_text("other-application", encoding="utf-8")
    elif change == "marker_oversized":
        marker.write_bytes(b"x" * 81)
    elif change == "unowned_name":
        moved = root.with_name("not-an-owned-selfcheck")
        root.rename(moved)
        root = moved
    text = root.name if change == "relative_path" else str(root)
    with pytest.raises((ValueError, OSError)):
        worker._request(json.dumps({"case": "favorites", "sandbox": text}).encode())


def test_internal_selfcheck_invalid_request_fails_before_variant_or_product_import(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"case":"run-code","sandbox":"x"}')))
    monkeypatch.setattr(worker, "_variant", lambda: pytest.fail("invalid request reached bundle/product resolution"))
    assert worker.worker_main() == 2
    reply = json.loads(capsys.readouterr().out)
    assert reply["schema"] == worker.SCHEMA and reply["status"] == "failed"
    assert set(reply) == {"schema", "case", "status", "error"}


@pytest.mark.parametrize("buffered", [False, True])
def test_internal_selfcheck_accepts_restored_binary_stdin(og_tmp, monkeypatch, capsys, buffered):
    root, env = sandbox(og_tmp)
    for key in worker.PROFILE_KEYS:
        monkeypatch.setenv(key, env[key])
    payload = json.dumps({"case": "favorites", "sandbox": str(root)}).encode("utf-8")
    binary = io.BytesIO(payload)
    stream = io.BufferedReader(binary) if buffered else binary
    monkeypatch.setattr(sys, "stdin", stream)
    try:
        assert worker.worker_main() == 0
        reply = json.loads(capsys.readouterr().out)
    finally:
        stream.close()
    assert reply["schema"] == worker.SCHEMA and reply["case"] == "favorites" and reply["status"] == "passed"
    assert reply["actual"] == {"saved": 1, "reopened_matches": True, "removed": 1, "empty_after_remove": True}


@pytest.mark.parametrize("entry", ["existing_root_file", "existing_profile_file"])
def test_internal_selfcheck_requires_fresh_one_shot_sandbox(og_tmp, monkeypatch, entry):
    root, env = sandbox(og_tmp)
    for key in worker.PROFILE_KEYS:
        monkeypatch.setenv(key, env[key])
    target = root / "resource-ui.sqlite3" if entry == "existing_root_file" else root / "APPDATA" / "settings.json"
    target.write_bytes(b"do not adopt existing data")
    with pytest.raises(ValueError, match="fresh"):
        worker._request(json.dumps({"case": "resource_ui", "sandbox": str(root)}).encode())
    assert target.read_bytes() == b"do not adopt existing data"


def test_internal_selfcheck_exclusive_database_refuses_hard_link(og_tmp):
    foreign = og_tmp / "foreign-owned-fixture.sqlite3"
    foreign.write_bytes(b"existing resource database fixture")
    root, _env = sandbox(og_tmp)
    linked = root / "favorites.sqlite3"
    os.link(foreign, linked)
    with pytest.raises(FileExistsError):
        worker._owned_database(root, "favorites.sqlite3")
    assert foreign.read_bytes() == b"existing resource database fixture"


@pytest.mark.parametrize("case", worker.CASES)
def test_internal_selfcheck_source_case_uses_finite_owned_process(og_tmp, case):
    from cozone.core.resource_browser import _OwnedJob
    from cozone.core.resource_parse import _resume
    # Chromium's cache has deep paths. Keep the owned profile under the named
    # short fixture root instead of nesting it in pytest's session profile.
    root, env = sandbox(Path(tempfile.gettempdir()) / "og")
    raw = json.dumps({"case": case, "sandbox": str(root)}).encode("utf-8")
    command = [sys.executable, "-s", "-B", "-X", "utf8", "-m", "cozone.core.resource_selfcheck_worker"]
    job = _OwnedJob()
    process = None
    try:
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
        job.assign(process)
        _resume(process)
        try:
            stdout, stderr = process.communicate(raw, timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()  # only the original Popen spawned above
            process.wait(timeout=5)
            raise
        (root / "stdout.json").write_bytes(stdout)
        (root / "stderr.log").write_bytes(stderr)
        if case == "collection_direct_download":
            from cozone import __version__
            from cozone.core.resource_direct_selfcheck import SUPPORTED_PRODUCT_VERSIONS
            if __version__ not in SUPPORTED_PRODUCT_VERSIONS:
                # An unreviewed producer must refuse before any public sample
                # transfer; a successful receipt here would bypass its gate.
                reply = json.loads(stdout)
                assert process.returncode == 2 and reply["status"] == "failed"
                assert reply["error"].startswith("DirectDownloadPreparationPending:")
                assert "no case was executed" in reply["error"]
                return
        assert process.returncode == 0, stdout.decode("utf-8", "replace") + stderr.decode("utf-8", "replace")
        reply = json.loads(stdout)
        assert reply["schema"] == worker.SCHEMA and reply["variant"] == "source"
        assert reply["case"] == case and reply["status"] == "passed"
        assert reply["actual"] == reply["expected"] and reply["observations"]
    finally:
        try:
            job.drain()
            assert job.active() == 0
        finally:
            try:
                job.close()
            finally:
                if process is not None:
                    try:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=5)
                    finally:
                        try:
                            for stream in (process.stdin, process.stdout, process.stderr):
                                if stream is not None:
                                    stream.close()
                        finally:
                            process._handle.Close()
