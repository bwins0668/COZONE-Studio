"""v0.66 diagnostics robustness: a huge program log enters the bundle truncated from its tail, a failed build
leaves no temporary file behind, and two concurrent builds claim distinct zip names without sharing a temp file.

The bundle's structure / file names do not change: only the bytes of logs/app.log* (and the other program logs)
are capped at PROGRAM_LOG_CAP, tail first, with a 「…truncated…」 line.
"""
from __future__ import annotations

import threading
import zipfile
from pathlib import Path

import pytest

from cozone.core import diagnostics as D


def _manifest(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        return z.read("MANIFEST.txt").decode("utf-8")


def test_a_huge_program_log_is_kept_truncated_from_its_tail(fresh_appdata: Path):
    app = fresh_appdata
    logs = app / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    cap = D.PROGRAM_LOG_CAP
    (logs / "app.log").write_bytes(b"HEAD-MARK\n" + b"x" * (cap + 256 * 1024) + b"\nTAIL-MARK\n")
    (logs / "scheduler.log").write_text("small log\n", "utf-8")     # below the cap: untouched

    path = D.build_bundle(app / "diag", app_dir=app, settings_dict={})
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        info = z.getinfo("logs/app.log")
        body = z.read("logs/app.log").decode("utf-8")
        small = z.read("logs/scheduler.log").decode("utf-8")

    assert {"logs/app.log", "logs/scheduler.log"} <= set(names)
    assert "…truncated…" in body and "TAIL-MARK" in body, body[-500:]
    assert "HEAD-MARK" not in body, "the head of an over-cap log is dropped, only its tail is kept"
    assert info.file_size <= cap + 2048, (info.file_size, cap)
    assert path.stat().st_size < 256 * 1024, "the bundle itself stays small"
    assert small == "small log\n", "a log within the cap goes in whole, as before"
    assert "logs/app.log" in _manifest(path)


def test_a_failed_build_leaves_no_temporary_file_and_no_empty_bundle(fresh_appdata: Path, monkeypatch):
    app = fresh_appdata
    dest = app / "diag"

    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(D, "tasks_summary", boom)
    with pytest.raises(RuntimeError, match="boom"):
        D.build_bundle(dest, app_dir=app, settings_dict={})

    leftovers = sorted(p.name for p in dest.iterdir()) if dest.is_dir() else []
    assert leftovers == [], leftovers


def test_a_build_failing_at_the_final_replace_cleans_temp_and_reserved_name(fresh_appdata: Path, monkeypatch):
    """The claim (an empty file with the final name) is made after the zip is complete: a failure between it and
    the os.replace call must not leave the temp file or that empty 「bundle」 behind."""
    app = fresh_appdata
    dest = app / "diag"

    def boom(*_args, **_kwargs):
        raise OSError("disk gone")

    with monkeypatch.context() as m:
        m.setattr(D.os, "replace", boom)
        with pytest.raises(OSError, match="disk gone"):
            D.build_bundle(dest, app_dir=app, settings_dict={})

    leftovers = sorted(p.name for p in dest.iterdir()) if dest.is_dir() else []
    assert leftovers == [], leftovers


def test_two_concurrent_builds_both_succeed_without_sharing_files(fresh_appdata: Path, monkeypatch):
    app = fresh_appdata
    logs = app / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "app.log").write_text("boot\n" * 500, "utf-8")
    dest = app / "diagnostics"
    now = 1_800_000_000.0                           # same second: without the atomic claim both would use one name
    monkeypatch.setattr(D, "collect_info", lambda: {"version": "test"})   # (no Qt screen probe from a worker thread)

    barrier = threading.Barrier(2)
    results: list[Path] = []
    errors: list[BaseException] = []

    def build() -> None:
        try:
            barrier.wait(10)
            results.append(D.build_bundle(dest, app_dir=app, settings_dict={}, now=now))
        except BaseException as exc:  # noqa: BLE001 - re-raised as a failure below
            errors.append(exc)

    threads = [threading.Thread(target=build, name=f"bundle-{i}") for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == [], errors
    assert len(results) == 2 and all(Path(p).is_file() for p in results), results
    assert results[0] != results[1], "concurrent builds must claim distinct names, not overwrite each other"
    assert not list(dest.glob("*.tmp")), "no temporary file may be left behind"
    assert len(list(dest.glob("COZONE-诊断-*.zip"))) == 2
    for p in results:
        with zipfile.ZipFile(p) as z:
            assert {"MANIFEST.txt", "info.json"} <= set(z.namelist()), p.name
