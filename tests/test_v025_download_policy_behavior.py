"""Behavioral red oracles: old production worker/scheduler, real owned children and loopback.

No future module imports. The extraction fixture supplies only its local media URL;
run_worker/MediaDownloader/Popen and Scheduler admission/outcome paths remain real.
"""

from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from tests import bandwidth_evidence as BE

ENV_KEY = "OG_OMNIGRAB_MEDIA_BUDGET_V1"
DATA = bytes(range(256)) * 256
ROOT = Path(__file__).resolve().parents[1]

MEDIA_CHILD = r"""
from pathlib import Path
import io,json,socket,sys,time
sys.path.insert(0,sys.argv[1])
from cozone.core import worker
from cozone.core.events import Emitter
from cozone.core.models import TaskSpec
from cozone import engines
from cozone.engines.base import MediaDownloader
out=Path(sys.argv[2]); gate=Path(sys.argv[4]); url=sys.argv[3]
def audit(event,args):
    if event=='socket.connect' and args[1][0]!='127.0.0.1': raise AssertionError('non-loopback connect')
    if event=='socket.getaddrinfo' and str(args[0]) not in ('127.0.0.1','localhost'): raise AssertionError('non-loopback DNS')
    if event=='subprocess.Popen': raise AssertionError('unexpected nested process')
sys.addaudithook(audit)
class LocalEngine:
    def run(self,spec,em):
        (out/'ready').write_text('ready')
        end=time.monotonic()+15
        while not gate.exists():
            if time.monotonic()>end: raise TimeoutError('own parent barrier')
            time.sleep(.01)
        first,second=MediaDownloader(spec,em),MediaDownloader(spec,em)
        try:
            first.add(url,out/'a.bin');second.add(url,out/'b.bin')
        finally:
            try: first.wait()
            finally: second.wait()
engines.get_engine=lambda platform:LocalEngine()
spec=TaskSpec.from_json(sys.stdin.buffer.readline().decode('utf-8'))
stream=io.StringIO();em=worker.run_worker(spec,Emitter(stream))
print(json.dumps(dict(ok=em.ok,fail=em.fail,events=stream.getvalue())),flush=True)
assert em.ok==2 and em.fail==0
"""

PROTOCOL_CHILD = r"""
from pathlib import Path
import json,sys,time
sys.path.insert(0,sys.argv[1])
from cozone.core.events import PREFIX
own=Path(sys.argv[2]);spec=json.loads(sys.stdin.buffer.readline());ident=spec['id']
(own/(ident+'.ready')).write_text('ready')
end=time.monotonic()+20;said=False
while not (own/(ident+'.end')).exists():
    if time.monotonic()>end: raise TimeoutError('own protocol child deadline')
    if not said and (own/(ident+'.rate')).exists():
        print(PREFIX+json.dumps(dict(t='rate_limited',wait=300,msg='owned local rate fixture')),flush=True)
        said=True
    time.sleep(.02)
print(PREFIX+json.dumps(dict(t='done',ok=0,skip=0,fail=0,incomplete=False)),flush=True)
"""


def until(pred, timeout=8):
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "owned process transition was not observed"
        time.sleep(0.02)


@pytest.fixture
def local_media():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            assert self.path == "/payload"
            self.send_response(200)
            self.send_header("Content-Length", str(len(DATA)))
            self.end_headers()
            self.wfile.write(DATA)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, name="owned-small-media", daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/payload"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def child_env(own):
    env = dict(os.environ, NO_PROXY="127.0.0.1,localhost", PYTHONUTF8="1", OG_TEST_HOME=str(own))
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        env[name] = str(own)
    env["HOMEDRIVE"], env["HOMEPATH"] = own.drive, str(own)[len(own.drive) :]
    return env


def close_process(proc):
    BE.process_finished(proc, f"media-{proc.pid}")


def test_two_real_workers_and_four_real_downloads_obey_the_total_media_cap(og_tmp, local_media):
    procs = []
    homes = []
    gate = og_tmp / "go"
    try:
        for index in range(2):
            own = og_tmp / f"profile-{index}"
            own.mkdir()
            homes.append(own)
            env = child_env(own)
            env[ENV_KEY] = json.dumps(dict(version=1, epoch=1, token=f"{index + 1:032x}", share_bps=32 * 1024))
            spec = TaskSpec("https://www.bilibili.com/video/BV1Q541167Qg", "bilibili", "single", str(own))
            spec.options.file_workers = spec.options.chunks = 1
            spec.options.timeout = 5
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-X",
                    "utf8",
                    "-c",
                    MEDIA_CHILD,
                    str(ROOT),
                    str(own),
                    local_media,
                    str(gate),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            procs.append(proc)
            BE.process_started(proc, f"media-{proc.pid}")
            proc.stdin.write(spec.to_json().encode("utf-8") + b"\n")
            proc.stdin.flush()
        until(lambda: all((own / "ready").exists() for own in homes), 15)
        start = time.monotonic()
        gate.touch()
        for index, proc in enumerate(procs):
            stdout, stderr = proc.communicate(timeout=18)
            (og_tmp / f"worker-{index}.stdout").write_bytes(stdout)
            (og_tmp / f"worker-{index}.stderr").write_bytes(stderr)
            BE.emit(
                f"media-{proc.pid}-exchange",
                dict(
                    stdout=stdout.decode("utf-8", "replace"),
                    stderr=stderr.decode("utf-8", "replace"),
                    exit_code=proc.returncode,
                ),
            )
            assert proc.returncode == 0, (stdout, stderr)
        elapsed = time.monotonic() - start
        BE.payloads("four-files", [own / name for own in homes for name in ("a.bin", "b.bin")], seconds=elapsed)
        assert all(
            hashlib.sha256((own / name).read_bytes()).digest() == hashlib.sha256(DATA).digest()
            for own in homes
            for name in ("a.bin", "b.bin")
        )
        # 256KiB /64KiB/s =4s; permit <=1s accumulated idle credit per fixed wallet.
        assert 2.5 <= elapsed <= 18, f"actual four-file total completed in {elapsed:.4f}s at cap64KiB/s"
    finally:
        for proc in procs:
            close_process(proc)


@pytest.fixture
def policy_scheduler(og_tmp, fresh_appdata, monkeypatch):
    own = og_tmp / "protocol"
    own.mkdir()
    child = own / "worker.py"
    child.write_text(PROTOCOL_CHILD, encoding="utf-8")
    monkeypatch.setattr(
        S,
        "worker_command",
        lambda: ([sys.executable, "-I", "-B", "-X", "utf8", str(child), str(ROOT), str(own)], str(ROOT)),
    )
    config = dict(global_download_kb=0, fair_platform_start=False, yield_long_waits=False)
    made = []
    original_spawn = S.spawn_worker

    def tracked_spawn(*args, **kwargs):
        proc = original_spawn(*args, **kwargs)
        made.append(proc)
        BE.process_started(proc, f"policy-{proc.pid}")
        return proc

    monkeypatch.setattr(S, "spawn_worker", tracked_spawn)
    sched = S.Scheduler(lambda: (1, {"bt": 0, "bilibili": 1, "youtube": 1, "x": 1}), lambda state: None)
    sched.get_download_policy = lambda: dict(config)
    monkeypatch.setattr(sched, "_local_gates", lambda now: (set(), [], []))
    try:
        yield sched, config, own
    finally:
        for task in tuple(sched.tasks.values()):
            (own / (task.id + ".end")).touch()
        sched.shutdown()
        for threads in tuple(sched._task_threads.values()):
            for thread in tuple(threads):
                thread.join(8)
                assert not thread.is_alive()
        for proc in made:
            BE.process_finished(proc, f"policy-{proc.pid}")


def add(sched, platform, ident, out):
    urls = {
        "bilibili": f"https://www.bilibili.com/video/BV1Q5411{ident:04d}",
        "youtube": f"https://www.youtube.com/watch?v=abcde{ident:06d}",
        "x": f"https://x.com/user/status/{100000000 + ident}",
    }
    return sched.add(TaskSpec(urls[platform], platform, "single", str(out)))


def test_opt_in_platform_rotation_changes_real_next_worker_admission(policy_scheduler):
    sched, config, own = policy_scheduler
    config["fair_platform_start"] = True
    first = add(sched, "bilibili", 1, own)
    same = add(sched, "bilibili", 2, own)
    other = add(sched, "youtube", 3, own)
    sched._tick()
    until(lambda: (own / (first.id + ".ready")).exists())
    (own / (first.id + ".end")).touch()
    until(lambda: first.status != S.RUNNING)
    sched._tick()
    until(lambda: same.status == S.RUNNING or other.status == S.RUNNING)
    assert other.status == S.RUNNING and same.status == S.QUEUED, (same.status, other.status)
    until(lambda: (own / (other.id + ".ready")).exists())


def test_opt_in_ordinary_platform_long_wait_releases_real_process_slot_and_preserves_cooldown(policy_scheduler):
    sched, config, own = policy_scheduler
    config["yield_long_waits"] = True
    first = add(sched, "x", 1, own)
    other = add(sched, "youtube", 2, own)
    sched._tick()
    until(lambda: (own / (first.id + ".ready")).exists())
    proc = first.proc
    assert proc is not None
    before = sched.clock()
    (own / (first.id + ".rate")).touch()
    until(lambda: first.status == S.QUEUED)
    assert proc.poll() is not None
    assert first.not_before >= before + 299 and sched.cooldown_until["x"] >= before + 299
    sched._tick()
    until(lambda: (own / (other.id + ".ready")).exists())
    assert other.status == S.RUNNING and first.status == S.QUEUED
    assert sched.pause(first.id) and first.status == S.PAUSED
