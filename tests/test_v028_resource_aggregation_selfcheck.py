"""Owned source execution of the new collection cases, never a frozen claim."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

import pytest

from cozone.core import resource_aggregation_selfcheck as helper
from tests.test_v026_resource_selfcheck import sandbox

ROOT = Path(__file__).resolve().parents[1]
BASE = Path(tempfile.gettempdir()) / "og"
SOURCE = """
import json,sys
from cozone.core.resource_selfcheck_worker import _request
_,root=_request(sys.stdin.buffer.read(8193))
from cozone.core.resource_aggregation_selfcheck import run_music_case,run_ebook_case,SCHEMA
implementations={'music_collection':run_music_case,'ebook_collection':run_ebook_case}
expected,actual,observations=implementations[sys.argv[1]](root)
print(json.dumps(dict(schema=SCHEMA,case=sys.argv[1],variant='source',status='passed',
                     expected=expected,actual=actual,observations=observations),ensure_ascii=True))
"""


@pytest.mark.parametrize("implementation", [helper.run_music_case, helper.run_ebook_case])
def test_collection_helper_denies_unowned_scope_before_side_effects(og_tmp, monkeypatch, implementation):
    from cozone.core.media_transport import MediaTransportError

    def forbidden(*_args, **_kwargs):
        pytest.fail("unowned collection selfcheck launched a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with pytest.raises(MediaTransportError):
        implementation(og_tmp)
    assert not tuple(og_tmp.iterdir())


@pytest.mark.parametrize("case", ["music_collection", "ebook_collection"])
def test_collection_source_case_uses_real_owned_transport_and_preserves_evidence(case):
    from cozone.core.resource_browser import _OwnedJob
    from cozone.core.resource_parse import _resume

    root, env = sandbox(BASE)
    ambient = BASE / ("og-v028-ffmpeg-ambient-" + uuid.uuid4().hex)
    ambient.mkdir()
    fake_executable = ambient / "must-not-execute.exe"
    fake_executable.write_bytes(b"OmniGrab owned invalid executable sentinel; never run this file.\n")
    report_sentinel = ambient / "must-not-write.log"
    report_value = "file=" + report_sentinel.as_posix().replace(":", r"\:") + ":level=32"
    ambient_keys = ("FFREPORT", "IMAGEIO_FFMPEG_EXE")
    parent_environment = {key: os.environ.get(key) for key in ambient_keys}
    env.update(FFREPORT=report_value, IMAGEIO_FFMPEG_EXE=str(fake_executable))
    # Validate the same fresh marker and all six profile paths as the production
    # resource CLI. The parent owner alone registers new dispatch cases there.
    payload = json.dumps({"case": "favorites", "sandbox": str(root)}).encode("utf-8")
    command = [sys.executable, "-s", "-B", "-X", "utf8", "-c", SOURCE, case]
    job, process = _OwnedJob(), None
    try:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW | 0x4,
        )
        job.assign(process)
        _resume(process)
        try:
            stdout, stderr = process.communicate(payload, timeout=80)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            raise
        (root / "stdout.json").write_bytes(stdout)
        (root / "stderr.log").write_bytes(stderr)
        assert process.returncode == 0, stdout.decode("utf-8", "replace") + stderr.decode("utf-8", "replace")
        assert not report_sentinel.exists()
        assert {key: os.environ.get(key) for key in ambient_keys} == parent_environment
        (root / "ffmpeg-ambient-guard.json").write_text(
            json.dumps(
                {
                    "outside_owned_directory": str(ambient),
                    "override_executable": str(fake_executable),
                    "ffreport_value": report_value,
                    "report_sentinel": str(report_sentinel),
                    "report_exists": report_sentinel.exists(),
                    "parent_environment_unchanged": True,
                    "override_executable_bytes": fake_executable.stat().st_size,
                },
                indent=2,
            ),
            "utf-8",
        )
        reply = json.loads(stdout)
        assert reply["schema"] == helper.SCHEMA and reply["variant"] == "source"
        assert reply["case"] == case and reply["status"] == "passed"
        assert reply["expected"] == reply["actual"]
        observations = reply["observations"]
        assert observations["runtime"]["frozen"] is False
        assert observations["fixture_only_origins"] == [observations["origin"]]
        assert len(observations["files"]) == (1 if case == "music_collection" else 2)
        assert len(observations["rejections"]) == 2
        assert all(Path(row["output"]["path"]).is_file() for row in observations["files"])
        assert all(not row["output_files"] for row in observations["rejections"])
        assert all(
            row["task_spec"]["options"]["media"]["selected"] is True
            for row in observations["files"] + observations["rejections"]
        )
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
