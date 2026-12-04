"""v0.14 G2: the real BT engine in real ``python -m cozone --worker`` children (and behind the real Scheduler) against
seeders on 127.0.0.1 in this process:

* the event flow of a real worker: at most one ``transfer`` a second (a new state at once), the ``file`` events only
  after the move ('moving' ... 'finished'), ``done`` last, exit code 0, no 「Fatal Python error」;
* a stop line: the resume point saved and ``done`` with ``stopped`` well inside the 8 s grace, exit 0; the next worker
  goes on fetching at most one piece again, without a full check;
* taskkill: the next worker fetches again at most about the last 30 s of data (the resume data saved every 30 s);
* the real Scheduler: a torrent ends DONE 「完成：N 个文件，X（上传 Y）」 in its final folder; 暂停 stops it through the
  protocol (no kill) and 继续 finishes it."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import bt_local as BL
import native_deps
from cozone.core import scheduler as S
from cozone.core import torrent_meta as TM
from cozone.core.events import parse_line
from cozone.engines import bt_session

pytestmark = [native_deps.requires_libtorrent, pytest.mark.bt_open]
ROOT = Path(__file__).resolve().parent.parent
MB = BL.MB


@pytest.fixture(autouse=True)
def audit(fresh_appdata):
    first = len(bt_session.opened)
    yield
    for s in bt_session.opened[first:]:
        BL.assert_loopback(s)


class Worker:
    """A real ``--worker`` of a BT spec: its stdin stays open for control lines (as the scheduler's), its events are
    read with their arrival times."""

    def __init__(self, spec, env: dict):
        self.p = subprocess.Popen([sys.executable, "-X", "utf8", "-m", "cozone", "--worker"], cwd=str(ROOT), env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.lines: list = []
        threading.Thread(target=self._read, daemon=True).start()
        self.p.stdin.write(spec.to_json().encode("utf-8") + b"\n")
        self.p.stdin.flush()

    def _read(self) -> None:
        for raw in self.p.stdout:
            self.lines.append((time.monotonic(), raw.decode("utf-8", "replace")))

    def events(self) -> list:
        return [(t, parse_line(ln)) for t, ln in list(self.lines) if ln.strip()]

    def of(self, kind: str) -> list:
        return [e for _, e in self.events() if e.get("t") == kind]

    def text(self) -> str:
        return "".join(ln for _, ln in list(self.lines))

    def until(self, pred, timeout: float) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if pred(self):
                return True
            time.sleep(0.05)
        return pred(self)

    def send(self, msg: dict) -> None:
        self.p.stdin.write(json.dumps(msg).encode() + b"\n")
        self.p.stdin.flush()

    def wait(self, timeout: float) -> int:
        try:
            return self.p.wait(timeout=timeout)
        finally:
            if self.p.poll() is None:
                self.p.kill()
            try:
                self.p.stdin.close()
            except OSError:
                pass

    def done_at(self) -> float:
        return next(t for t, e in self.events() if e.get("t") == "done")


def _downloaded(w: Worker) -> int:
    return max([int(e.get("done") or 0) for e in w.of("transfer")] or [0])


def _got(w: Worker) -> int:
    return max([int(e.get("got") or 0) for e in w.of("transfer")] or [0])


def test_the_real_worker_event_flow(og_tmp, child_env):
    src = BL.payload(og_tmp / "src", {"show/a.mkv": 6 * MB, "show/b.zip": 3 * MB, "show/c/d.mkv": 2 * MB})
    data = BL.make_torrent(src, "show", "hybrid", piece=256 * 1024)
    seeder = BL.Seeder(data, src, up_kb=3 * 1024)
    root = og_tmp / "dl" / "bt"
    try:
        w = Worker(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]), child_env(og_tmp / "appdata"))
        rc = w.wait(120)
    finally:
        seeder.close()
    out = w.text()
    assert rc == 0 and "Fatal Python error" not in out, out[-3000:]
    evs = [(t, e) for t, e in w.events() if e.get("t") in ("transfer", "file", "done", "error")]
    assert not [e for _, e in evs if e["t"] == "error"], out[-3000:]
    kinds = [e["state"] if e["t"] == "transfer" else e["t"] for _, e in evs]
    assert kinds[-1] == "done" and kinds[-2] == "finished" and kinds.count("file") == 3, kinds
    moving = kinds.index("moving")
    assert set(kinds[moving + 1:-2]) == {"file"} and "file" not in kinds[:moving], "files only after the move"
    xf = [(t, e) for t, e in evs if e["t"] == "transfer"]
    # (lines read from a pipe may bunch up under load: count them over the span instead of timing each gap)
    same = sum(1 for (_, a), (_, b) in zip(xf, xf[1:], strict=False) if a["state"] == b["state"])
    assert same <= (xf[-1][0] - xf[0][0]) / 1.0 + 3, "at most one transfer event a second (a new state at once)"
    assert {"metadata", "downloading"} <= {e["state"] for _, e in xf}
    assert [e for _, e in evs if e["t"] == "done"] == [{"t": "done", "ok": 3, "skip": 0, "fail": 0,
                                                        "incomplete": False}]
    for _, e in evs:
        if e["t"] == "file":
            rel = Path(e["path"]).relative_to(root)
            assert BL.digest(Path(e["path"])) == BL.digest(src / rel)


def test_a_stop_line_then_the_next_worker_fetches_at_most_one_piece_again(og_tmp, child_env, fresh_appdata):
    src = BL.payload(og_tmp / "src", {"big/a.bin": 24 * MB, "big/b.bin": 8 * MB})
    data = BL.make_torrent(src, "big", "v1", piece=1 * MB)
    info = TM.read_torrent(data)
    seeder = BL.Seeder(data, src, up_kb=5 * 1024)
    root = og_tmp / "dl" / "bt"
    spec = BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer])
    env = child_env(fresh_appdata.parent)
    try:
        w = Worker(spec, env)
        assert w.until(lambda x: _downloaded(x) >= 10 * MB, 60), w.text()[-2000:]
        asked = time.monotonic()
        w.send({"op": "stop", "why": "pause"})
        rc = w.wait(30)
        assert rc == 0 and "Fatal Python error" not in w.text()
        assert w.done_at() - asked < 4.0, "well inside the 8 s grace"
        assert w.of("done")[-1].get("stopped") is True and not w.of("error") and not w.of("file")
        saved = TM.load_state(info.ident)["done"]
        w2 = Worker(spec, env)
        rc2 = w2.wait(120)
    finally:
        seeder.close()
    assert rc2 == 0 and not w2.of("error") and len(w2.of("file")) == 2, w2.text()[-2000:]
    again = _got(w2) - (info.total - saved)
    assert again <= info.piece_length, f"{again} bytes fetched again"
    assert "对不上" not in w2.text(), "no full check"


def test_taskkill_then_the_next_worker_fetches_at_most_the_last_30_seconds(og_tmp, child_env, fresh_appdata):
    rate = 1024                                                       # KB/s
    src = BL.payload(og_tmp / "src", {"big/a.bin": 44 * MB})
    data = BL.make_torrent(src, "big", "v1", piece=512 * 1024)
    info = TM.read_torrent(data)
    seeder = BL.Seeder(data, src, up_kb=rate)
    root = og_tmp / "dl" / "bt"
    spec = BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer])
    env = child_env(fresh_appdata.parent)
    try:
        w = Worker(spec, env)
        assert w.until(lambda x: any(e.get("state") == "downloading" for e in x.of("transfer")), 60)
        t_down = time.monotonic()
        assert w.until(lambda x: time.monotonic() - t_down >= 34, 60)
        at_kill = _downloaded(w)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(w.p.pid)], capture_output=True)
        w.wait(30)
        assert not w.of("done"), "killed: no done"
        saved = TM.load_state(info.ident).get("done", 0)
        assert saved > 0 and TM.resume_path(info.ident).is_file(), "the 30 s resume data was there"
        w2 = Worker(spec, env)
        rc2 = w2.wait(180)
    finally:
        seeder.close()
    assert rc2 == 0 and not w2.of("error") and len(w2.of("file")) == 1, w2.text()[-2000:]
    lost = at_kill - (info.total - _got(w2))
    assert lost <= 30 * rate * 1024 + 2 * info.piece_length, f"{lost / MB:.1f} MB fetched again"
    assert BL.digest(root / "big" / "a.bin") == BL.digest(src / "big" / "a.bin")


def test_the_real_scheduler_pauses_resumes_and_finishes_a_torrent(og_tmp, fresh_appdata, monkeypatch):
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    src = BL.payload(og_tmp / "src", {"show/a.mkv": 12 * MB, "show/b.mkv": 4 * MB, "show/c.txt": 1000})
    data = BL.make_torrent(src, "show", "v1", piece=512 * 1024)
    seeder = BL.Seeder(data, src, up_kb=4 * 1024)
    root = og_tmp / "dl" / "bt"
    s = S.Scheduler(lambda: (6, {"bt": 2}), lambda st: None, auto_retry=lambda: 0)
    try:
        st = s.add(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))

        def until(pred, timeout):
            t0 = time.monotonic()
            while time.monotonic() - t0 < timeout:
                if pred():
                    return True
                time.sleep(0.05)
            return pred()

        assert until(lambda: st.status == S.RUNNING and st.xfer_done >= 4 * MB, 60), st.message
        assert s.pause(st.id) and st.message == S.STOP_NOTES["pause"]
        assert until(lambda: st.status == S.PAUSED, 30), (st.status, st.message)
        logs = "\n".join(m for _, _, m in list(st.logs))
        assert "强制结束" not in logs and "已按要求停止（暂停）" in logs, logs[-1500:]
        assert 0 < st.xfer["done"] < st.xfer["total"]
        assert s.resume(st.id)
        assert until(lambda: st.status == S.DONE, 120), (st.status, st.message)
    finally:
        s.shutdown()
        seeder.close()
    assert re.fullmatch(r"完成：3 个文件，16 MB（上传 \d+ (MB|KB)）", st.message), st.message
    assert st.folder == str(root / "show") and st.ok == 3 and st.progress() == 1.0
    assert sorted(p.name for p in (root / "show").iterdir()) == ["a.mkv", "b.mkv", "c.txt"]
    assert not (root / TM.INCOMPLETE_DIR).exists() and os.path.isfile(root / "show" / "c.txt")
