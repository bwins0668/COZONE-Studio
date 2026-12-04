"""v0.14 / v1.0 end to end, BT on COZONE Studio: the gates around a torrent - StudioWindow + StudioHost, the real
Scheduler and real ``--worker`` children (this module's :func:`child_main` in front of ``cozone --worker``: it fakes
the free space and the X site, refuses Python sockets off this machine and then runs the real worker) against seeders
on 127.0.0.1.

* T5 保留空间: the drive of the BT folder has less free space (faked for the window's scheduler and the workers alike)
  than 保留空间 + what the torrent still has to write + 1 GB: the engine refuses before any session with
  「这个文件需要 X GB（这个种子还要写 …，另留 1 GB 余量）」, the task waits at the disk gate (「等待磁盘空间：…」, the
  Studio local notice) and goes on by itself once the space is back.
* T6 two torrents and web tasks at once: limits['bt'] = 2 (a third torrent waits) and max_tasks = 1 holds only the web
  tasks (an X task runs beside both torrents, a second one waits); three torrents whose workers die end FAILED with
  「BT 下载进程意外退出」, never count toward 「平台多次失败」 and never start the automatic update.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import bt_local as BL
import native_deps
import test_v012_e2e_sites as SITES
from cozone.core import scheduler as S
from cozone.core import task_state
from cozone.core import torrent_meta as TM
from cozone.core.scheduler import FAILED, QUEUED, RUNNING
from cozone.core.task_state import GB

CHILD_ENV = "OG_E2E_BT_CHILD"  # set in the worker child: it needs none of the window's harness
if os.environ.get(CHILD_ENV) == "1":
    BtWorld = object
else:
    from test_v014_e2e_bt import BtWorld, bt_tasks, drop_files, logs, pump, wait_done
    from tests import qt_helpers

pytestmark = [native_deps.requires_libtorrent, pytest.mark.bt_open]
MB = BL.MB
ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
FREE_ENV = "OG_E2E_FREE"  # a JSON file {"free": bytes, "total": bytes}: the drive's numbers
_REAL_FREE = task_state.free_space


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== the worker child
def fake_free_space(path):
    """``task_state.free_space`` with the numbers of ``$OG_E2E_FREE`` (the real ones when it names none)."""
    f = os.environ.get(FREE_ENV, "")
    try:
        d = json.loads(Path(f).read_text("utf-8")) if f else None
    except (OSError, ValueError):
        d = None
    if not isinstance(d, dict):
        return _REAL_FREE(path)
    return int(d["free"]), int(d["total"])


def child_main() -> int:
    """A ``--worker``: Python sockets off this machine refused (logged), the free space and the X site faked, then
    ``cozone --worker`` itself with the TaskSpec it reads from fd 0 (a torrent's stdin stays open for control
    lines: only the spec's line is read here, the rest stays for the worker's control reader)."""
    SITES._guard_sockets(os.environ.get(SITES.NETLOG_ENV, ""))
    from cozone.core import worker_proc
    from cozone.engines import bt_storage

    head = worker_proc.read_spec()
    if os.environ.get(FREE_ENV):
        task_state.free_space = fake_free_space
        bt_storage.free_space = fake_free_space
    try:
        spec = json.loads(head)
    except ValueError:
        spec = {}
    if spec.get("platform") == "x":
        from cozone.engines import x_engine as XE

        site = json.loads(Path(os.environ[SITES.SITE_ENV]).read_text("utf-8"))
        SITES._x(site, XE, str(spec.get("url") or ""))
    worker_proc.read_spec = lambda fd=0, chunk=0: head  # (the worker's own reader: the line read above)
    sys.argv = [sys.argv[0], "--worker"]
    from cozone.__main__ import main

    return int(main() or 0)


def worker_command() -> list[str]:
    code = (
        "import os, sys; os.environ[{flag!r}] = '1'; sys.path[:0] = [{root!r}, {tests!r}]; "
        "import test_v014_e2e_bt_gate as G; raise SystemExit(G.child_main())"
    ).format(flag=CHILD_ENV, root=str(ROOT), tests=str(TESTS))
    return [sys.executable, "-X", "utf8", "-c", code]


class GateWorld(BtWorld):
    """BtWorld whose workers are :func:`child_main`; ``free(n)`` sets the free space everyone sees."""

    def __init__(self, og_tmp, appdir, monkeypatch):
        super().__init__(og_tmp, appdir, monkeypatch)
        self.free_file = self.tmp / "free.json"
        self.site = SITES.Site(self.tmp / "site.json")
        self.netlog = self.tmp / "net.txt"
        monkeypatch.setenv(SITES.SITE_ENV, str(self.site.path))
        monkeypatch.setenv(SITES.NETLOG_ENV, str(self.netlog))
        monkeypatch.setattr(S, "worker_command", lambda: (worker_command(), None))

    def free(self, n: int, total: int = 100 * GB) -> None:
        tmp = self.free_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"free": int(n), "total": int(total)}), "utf-8")
        os.replace(tmp, self.free_file)
        self.mp.setenv(FREE_ENV, str(self.free_file))
        self.mp.setattr(S, "free_space", fake_free_space)

    def close(self) -> None:
        try:
            super().close()
        finally:
            assert SITES.refused(self.netlog) == [], "a worker child tried to reach the network"


@pytest.fixture()
def gworld(app, fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    wd = GateWorld(og_tmp, fresh_appdata, monkeypatch)
    yield wd
    wd.close()


# ====================================================================== T5
def test_t5_the_reserve_check_waits_at_the_disk_gate_until_the_space_is_back(gworld):
    wd = gworld
    data, src = wd.swarm.torrent({"t5/a.bin": 4 * MB}, "t5", up_kb=4096)
    info = TM.read_torrent(data)
    wd.free(int(1.5 * GB))
    w = wd.start(min_free_gb=1.0)
    w.sched._probes.ttl = 0.2  # (the gate's look at the drive: at once, not every 30 s)
    tfile = wd.tmp / "t5.torrent"
    tfile.write_bytes(data)
    drop_files(w, [tfile])
    (st,) = bt_tasks(w)
    assert st.spec.options.min_free_mb == 1024 and TM.torrent_path(info.ident).is_file()
    refusal = "这个文件需要 1 GB（这个种子还要写 4 MB，另留 1 GB 余量）"
    assert pump(lambda: refusal in logs(st), 60), logs(st)[-1500:]
    wait_text = "等待磁盘空间：剩余 1.5 GB，下一个文件放不下，空出到 2.1 GB 以上后继续（保留 1 GB）"
    assert pump(
        lambda: st.status == QUEUED and st.local_wait == "disk" and st.message == wait_text,
        30,
    ), (st.status, st.local_wait, st.message)
    notice = (
        "下载目录所在的磁盘剩余 1.5 GB，下一个文件放不下（保留 1 GB）：任务已回到队列，"
        "腾出空间（剩余 2.1 GB 以上）后自动继续；也可以点「仍然继续」"
    )
    assert pump(lambda: notice in wd.notice_texts(), 10), wd.notice_texts()
    assert not list(Path(w.s.bt_root()).rglob("*.bin")), "nothing was written"
    assert st.status == QUEUED and st.retries == 0, "a wait, no retry used"
    wd.free(50 * GB)
    wait_done(st, 60)
    assert BL.digest(Path(w.s.bt_root()) / "t5" / "a.bin") == BL.digest(src / "t5" / "a.bin")
    assert pump(lambda: any("disk 已恢复正常" in t for t in wd.notice_texts()), 10), wd.notice_texts()


# ====================================================================== T6
def test_t6_two_torrents_beside_the_web_tasks_and_their_failures_stay_local(gworld):
    wd = gworld
    hold = wd.tmp / "x-release"
    wd.site.x_user("nasa", "NASA", [])
    wd.site.x_user("esa", "ESA", [])
    wd.site.data["hold"] = {"x.com/nasa": str(hold), "x.com/esa": str(hold)}
    wd.site.save()
    torrents = [wd.swarm.torrent({f"t6{i}/a.bin": 8 * MB}, f"t6{i}", up_kb=512, seed=10 + i)[0] for i in range(3)]
    w = wd.start(max_tasks=1, bt_limit=2)
    w.s.limits["x"] = 2
    w.s.save()
    updates: list = []
    w.sched.check_updates = lambda: True
    w.sched.last_update_time = lambda: 0.0
    w.sched.apply_updates = lambda: updates.append(1) or {}
    added = wd.add("\n".join(["https://x.com/nasa", "https://x.com/esa"] + [wd.swarm.magnet(d) for d in torrents]))
    bts = [t for t in added if t.spec.platform == "bt"]
    xs = [t for t in added if t.spec.platform == "x"]
    assert len(bts) == 3 and len(xs) == 2

    def running(ts):
        return [t for t in ts if t.status == RUNNING]

    assert pump(
        lambda: len(running(bts)) == 2 and len(running(xs)) == 1 and sum(t.xfer_done > 0 for t in running(bts)) == 2,
        60,
    ), [(t.spec.platform, t.status, t.message) for t in added]
    assert [t.status for t in bts].count(QUEUED) == 1, "同时下载的种子数 2: the third waits"
    assert [t.status for t in xs].count(QUEUED) == 1, "同时运行的任务数 1 holds the web tasks only"
    # the torrents' workers die: each attempt is lost, FAILED (no retry), never a platform failure
    for _ in range(3):
        st = next(t for t in bts if t.status == RUNNING)
        assert pump(lambda st=st: st.proc is not None, 20)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(st.proc.pid)], capture_output=True)
        assert pump(lambda st=st: st.status == FAILED, 20), (st.status, st.message)
        if any(t.status == QUEUED for t in bts):
            assert pump(lambda: any(t.status == RUNNING and t.proc is not None for t in bts), 30)
    for st in bts:
        assert st.status == FAILED and "BT 下载进程意外退出" in st.message, (st.status, st.message)
        assert "BT 下载失败不算平台改版：不计入「平台多次失败」，不触发内核更新" in logs(st)
        assert "平台多次失败" not in st.message
    assert not w.sched._failures.get("bt") and "bt" not in w.sched._notified and not updates
    assert not any("平台多次失败" in t for t in wd.notice_texts())
    hold.write_text("go", "utf-8")
    assert pump(lambda: all(not t.unfinished for t in xs), 60), [(t.status, t.message) for t in xs]
    assert not [t for t in bt_tasks(w) if t.status == RUNNING]
