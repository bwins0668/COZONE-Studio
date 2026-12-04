"""External unexecuted draft: real native/SDK transfer and process budget tests."""

from pathlib import Path
import subprocess
import sys
import time

import pytest

from cozone.core.bandwidth_budget import BandwidthPool, BudgetConfig, ENV_KEY
from cozone.core.events import Emitter
from cozone.core.models import TaskSpec
from cozone.engines.bandwidth_runtime import MediaBudget, worker_media_budget, sdk_media_budget
from tests import test_speed_limit as _speed

SMALL = _speed.SMALL


@pytest.fixture(autouse=True)
def loopback_proxy_policy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


@pytest.fixture(scope="module")
def server():
    # Delegate the existing real fixture; no copy of its implementation/oracle.
    yield from _speed.server.__wrapped__()


class Em(Emitter):
    def __init__(self):
        super().__init__()
        self.received = []

    def _send(self, event):
        self.received.append(event)


def test_large_debt_is_not_forgiven_and_local_cancel_has_priority():
    now = [0.0]

    class Control:
        def check(self):
            pass

    em = Em()
    em.control = Control()
    budget = MediaBudget(100, em, clock=lambda: now[0], sleeper=lambda n: now.__setitem__(0, now[0] + n))
    budget.throttle(2300)  # the former 5-second cap must never forgive debt
    assert now[0] >= 23
    assert any(e["t"] == "bandwidth_wait" and e["waiting"] for e in em.received)

    class Cancelled(Exception):
        pass

    em.control.check = lambda: (_ for _ in ()).throw(Cancelled())
    with pytest.raises(Cancelled):
        budget.throttle(10000)
    budget.close()
    assert em.received[-1]["waiting"] is False
    assert not any(e["t"] == "rate_limited" for e in em.received)


def test_actual_sdk_hooks_restore_even_when_engine_attribute_error_is_not_reclassified(monkeypatch, og_tmp):
    from gallery_dl.downloader.http import HttpDownloader
    from yt_dlp.downloader.http import HttpFD
    from yt_dlp.downloader.external import FFmpegFD
    from cozone.core.errors import UnsupportedError

    classes = (HttpDownloader, HttpFD)
    original = {cls: dict(vars(cls)) for cls in classes}
    lease = BandwidthPool(BudgetConfig(65536, 1)).reserve(object())
    monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
    spec = TaskSpec(url="https://example.org/x", platform="sites", kind="single", out_dir=str(og_tmp))
    error = AttributeError("engine-exact-error")
    with worker_media_budget(spec, Em()):
        with pytest.raises(AttributeError) as caught:
            with sdk_media_budget():
                with pytest.raises(UnsupportedError):
                    FFmpegFD(__import__("yt_dlp").YoutubeDL(dict(quiet=True)), {}).real_download(
                        str(og_tmp / "must-not-start"), {}
                    )
                raise error
        assert caught.value is error
    assert all(dict(vars(cls)) == original[cls] for cls in classes)


def test_actual_ytdlp_native_http_is_limited_not_only_its_option(monkeypatch, server, og_tmp):
    import yt_dlp

    lease = BandwidthPool(BudgetConfig(128 * 1024, 1)).reserve(object())
    monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
    path = og_tmp / "actual-ytdlp.bin"
    spec = TaskSpec(url=server.url("small"), platform="sites", kind="single", out_dir=str(og_tmp))
    start = time.monotonic()
    with worker_media_budget(spec, Em()), sdk_media_budget():
        with yt_dlp.YoutubeDL(
            dict(
                quiet=True,
                noprogress=True,
                format="best",
                check_formats=False,
                outtmpl=str(path),
                nocheckcertificate=True,
            )
        ) as ydl:
            ydl.process_info(dict(id="local", title="local", url=server.url("small"), ext="bin"))
    elapsed = time.monotonic() - start
    assert path.read_bytes() == SMALL
    assert 3.5 <= elapsed <= 14, elapsed


CHILD = r"""
from pathlib import Path
import json,sys,time
sys.path.insert(0,sys.argv[1])
from cozone.core.events import Emitter
from cozone.core.models import TaskSpec,TaskOptions
from cozone.engines.base import MediaDownloader
from cozone.engines.bandwidth_runtime import worker_media_budget
out=Path(sys.argv[2]); gate=Path(sys.argv[4]); (out/'ready').write_text('ready')
end=time.monotonic()+12
while not gate.exists():
    if time.monotonic()>end: raise TimeoutError('parent barrier')
    time.sleep(.01)
spec=TaskSpec(url=sys.argv[3],platform='sites',kind='single',out_dir=str(out),
              options=TaskOptions(file_workers=1,chunks=1,timeout=5))
started=time.monotonic()
with worker_media_budget(spec,Emitter()) as budget:
    first,second=MediaDownloader(spec,Emitter()),MediaDownloader(spec,Emitter())
    assert first.limiter is second.limiter is budget
    assert first.min_speed==second.min_speed==0
    first.add(sys.argv[3],out/'a.bin'); second.add(sys.argv[3],out/'b.bin')
    try: first.wait()
    finally: second.wait()
print(json.dumps({'finished':True,'seconds':time.monotonic()-started}),flush=True)
"""


def test_two_real_children_and_multiple_downloaders_obey_one_total_cap(server, og_tmp):
    repo = Path(__file__).resolve().parents[1]
    pool = BandwidthPool(BudgetConfig(512 * 1024, 2))
    procs = []
    roots = []
    gate = og_tmp / "go"
    try:
        for index in range(2):
            own = og_tmp / f"child-{index}"
            own.mkdir()
            roots.append(own)
            env = pool.reserve(index).worker_env()
            for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
                env[name] = str(own)
            env["OG_TEST_HOME"] = str(own)
            env["HOMEDRIVE"], env["HOMEPATH"] = own.drive, str(own)[len(own.drive) :]
            env["NO_PROXY"] = "127.0.0.1,localhost"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-X",
                    "utf8",
                    "-c",
                    CHILD,
                    str(repo),
                    str(own),
                    server.url("small"),
                    str(gate),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            procs.append(proc)
        end = time.monotonic() + 12
        while not all((own / "ready").exists() for own in roots):
            assert time.monotonic() < end, [p.poll() for p in procs]
            time.sleep(0.01)
        started = time.monotonic()
        gate.write_text("start")
        for index, proc in enumerate(procs):
            stdout, stderr = proc.communicate(timeout=18)
            (og_tmp / f"child-{index}.stdout").write_bytes(stdout)
            (og_tmp / f"child-{index}.stderr").write_bytes(stderr)
            assert proc.returncode == 0, (stdout, stderr)
        elapsed = time.monotonic() - started
        # Four 512KiB files, two simultaneous original processes, fixed total512KiB/s.
        assert 3.5 <= elapsed <= 18, elapsed
        assert all((own / name).read_bytes() == SMALL for own in roots for name in ("a.bin", "b.bin"))
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
            handle = getattr(proc, "_handle", None)
            if handle is not None:
                handle.Close()


def test_real_gallery_dl_own_http_cannot_bypass_total_wallet(monkeypatch, og_tmp):
    from tests.test_gdl_media import LocalCDN, install_fake_extractor, x_messages, spec_for, make_em
    from cozone.engines import gdl_runner as GDL
    from cozone.engines import x_engine as XE

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    body = b"V" * 70000
    cdn = LocalCDN({"v.mp4": body})
    try:
        messages = x_messages(cdn, name="v.mp4")
        # The original recorded item is a JPG. Keep this new producer's URL and metadata consistent.
        for message in messages:
            if message[0] == "url":
                message[2].update(extension="mp4", type="video")
        install_fake_extractor(monkeypatch, messages, "https://x.com", "https://x.com/i/status/")
        spec = spec_for("x", "https://x.com/i/status/1", og_tmp, captions=False)
        lease = BandwidthPool(BudgetConfig(16 * 1024, 1)).reserve(spec)
        monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
        em, _ = make_em()
        start = time.monotonic()
        with worker_media_budget(spec, em), sdk_media_budget():
            status = GDL.run_gallery_dl(
                spec, em, spec.url, directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME, native_download=False
            )
        elapsed = time.monotonic() - start
        assert status == 0 and em.ok == 1 and em.fail == 0
        assert any(path.read_bytes() == body for path in og_tmp.rglob("*.mp4"))
        assert 3.8 <= elapsed <= 15, elapsed
    finally:
        cdn.close()
