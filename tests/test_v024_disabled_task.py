"""A saved disabled-platform task must retain its original identity before any resolution."""
import json
import subprocess
import sys

import pytest


CHILD = r"""
import io
import json
import socket
import sys
from pathlib import Path
from unittest.mock import patch

from cozone.core import platforms, worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskSpec

key, url = sys.argv[1:3]
root = Path.cwd() / "output"
root.mkdir()
saved = TaskSpec(url, key, "single", str(root), id="old-id", cookies={"file": "synthetic-missing.txt"})
original = saved.to_json()
restored = TaskSpec.from_json(original)
calls = []
def deny(*args, **kwargs):
    calls.append("attempt")
    raise RuntimeError("external work was attempted")

stream = io.StringIO()
with patch.object(socket, "getaddrinfo", deny), patch.object(socket.socket, "connect", deny), \
        patch.object(worker, "resolve_short", deny), patch("cozone.engines.get_engine", deny), \
        patch("cozone.core.sites.match", deny):
    worker.run_worker(restored, Emitter(stream))
events = [parse_line(line) for line in stream.getvalue().splitlines()]
print(json.dumps({"active": platforms.is_known(key), "intact": restored.to_json() == original,
                  "events": events, "calls": calls, "files": [p.name for p in root.rglob("*")],
                  "unknown": worker.UNKNOWN_LINK}))
"""


@pytest.mark.parametrize("key,url", [
    ("twitch", "https://www.twitch.tv/videos/123456789"),
    ("tumblr", "https://sample.tumblr.com/post/123456789"),
    ("niconico", "https://www.nicovideo.jp/watch/sm123456"),
    ("pinterest", "https://www.pinterest.com/pin/123456789/"),
    ("bluesky", "https://bsky.app/profile/sample.example/post/xyz"),
    ("twitch", "https://www.youtube.com/watch?v=jNQXAC9IVRw"),
    ("twitch", "https://v.douyin.com/fake/"),
    ("retired-unknown", "https://never-recognized.example/unknown"),
])
def test_restored_task_of_disabled_platform_only_offers_explicit_local_recheck(og_tmp, child_env, key, url):
    root = og_tmp / "case"
    root.mkdir()
    env = child_env(og_tmp / "profile", OG_V018_OFF="all", OG_V017_NO_BLUESKY="1")
    child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", CHILD, key, url],
                           cwd=root, env=env, capture_output=True, timeout=50)
    assert child.returncode == 0, child.stderr.decode("utf-8", "replace")
    report = json.loads(child.stdout.decode("utf-8"))
    assert not report["active"]
    errors = [entry for entry in report["events"] if entry["t"] == "error"]
    assert len(errors) == 1 and errors[0]["kind"] == "permanent" and not errors[0]["need_login"]
    if key == "retired-unknown":
        assert errors[0]["msg"] == report["unknown"]
    else:
        assert "未启用" in errors[0]["msg"] and "重新识别" in errors[0]["msg"]
    assert report["intact"] and not report["calls"] and not report["files"]
    assert report["events"][-1]["t"] == "done"
