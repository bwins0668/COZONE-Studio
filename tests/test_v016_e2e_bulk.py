"""v0.16 end-to-end: the bulk queue, the main window, the scheduler and the safety part together (G1 + G2 + G3 + G4).

Every scenario runs an offscreen MainWindow -> the real Scheduler -> one fake worker process per task (``FAKE_WORKER``:
stdlib only, it writes a start record and answers as configured - a file, a hang, 需要登录, a soft block, a
gallery-dl style listing) -> the real BulkDispatcher / BulkQueue (SQLite in the test's %APPDATA%), the bulk manager
and mw_safety.  Only the outside world is fake: no worker touches the network, and the scheduler's clock is shifted
where minutes would pass (``World.offset``; the dispatcher's pacing reads the same clock).

* M1 3,000 links over 4 platforms pasted into the link box: the main list never holds more than a platform's resident
  cap, the 平台 chips count the rows shown, 批量管理's 平台 chips count what the queue holds, and an Instagram row that
  never finishes holds up none of the other platforms
* M2 暂停本平台 from the 平台 chip's menu: no new Instagram worker (bulk rows included) for 20 s of the scheduler's
  time, the chip says 「已暂停」, a link added meanwhile waits with 「已暂停本平台」; 继续本平台 goes on; the same from
  the platform menu of 批量管理
* M3 Ctrl+A + Delete over manual, subscription and bulk rows: the question with the counts; 取消 changes nothing; after
  「移除」 the manual rows reach the archive when the undo window ends, the bulk rows wait held in 批量管理 (not
  cancelled); 撤销 brings the rows that were not downloading back in their order; 「继续这些」 lets the bulk rows go on
* M4 a restart with a running batch, a batch the user paused and Instagram cooling down after a soft block: the new
  window holds the batch with the persistent 「继续批量下载（N 条待处理）」, 继续队列 lets it go on (the user's
  paused batch stays paused), the Instagram rows wait until the cooldown is over
* M5 600 Instagram links that all answer 需要登录 (Instagram's 20-40 s pacing on the fast clock): the breaker holds the
  platform after 5 with one notice (no 「N 个 Instagram 任务需要登录」 for the bulk rows besides); a login saved (a fake
  session file and the login window's own notification) lifts the hold through mw_safety._login_saved ->
  _bulk_login_saved
* M6 a logged-in Instagram profile fed a gallery-dl style stream: count mode (no share, the count never goes back),
  不完整 rows kept by 清除完成 and by the 30-day rule, 「补齐不完整（N）」 queues them again one after another with
  the Instagram rest between them
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtWidgets import QApplication

from cozone import __version__
from cozone.core import scheduler as S
from cozone.core import task_display as TD
from cozone.core.bulk_dispatch import resident_cap
from cozone.core.errors import SoftBlockError
from cozone.core.scheduler import CANCELED, DONE, QUEUED, RUNNING
from cozone.core.settings import Settings, cookies_dir, tasks_file
from cozone.core.worker import error_event_for
from cozone.gui import bulk_dialog as UI
from cozone.gui import login_dialog
from cozone.gui import main_window as mw
from cozone.gui import mw_bulk as MB
from cozone.gui import mw_tasks as MT
from cozone.gui import task_model as TM
from cozone.gui.main_window import MainWindow
from cozone.gui.task_archive import read_archive
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

FAKE_ENV = "OG_E2E_FAKE"
FAKE_WORKER = r'''
import json, os, sys, time
spec = json.loads(sys.stdin.buffer.read().decode("utf-8-sig") or "{}")
with open(os.environ["OG_E2E_FAKE"], encoding="utf-8") as fh:
    cfg = json.load(fh)
p, url = spec.get("platform", ""), spec.get("url", "")
c = dict(cfg.get("default") or {})
c.update(cfg.get(p) or {})
for part, extra in cfg.get("match") or []:
    if part in url:
        c.update(extra)
opts = spec.get("options") or {}
rec = {"t": time.time(), "id": spec.get("id"), "p": p, "url": url, "mode": c.get("mode", "ok"),
       "stop": opts.get("stop_on_existing"), "rescan": opts.get("rescan"), "cookies": bool(spec.get("cookies"))}
d = os.path.join(cfg["dir"], "starts")
os.makedirs(d, exist_ok=True)
tmp = os.path.join(d, "%d_%s.tmp" % (time.time_ns(), spec.get("id")))
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(rec, fh)
os.replace(tmp, tmp[:-4] + ".json")


def emit(**e):
    sys.stdout.write("@@OG " + json.dumps(e, ensure_ascii=False) + "\n")
    sys.stdout.flush()


mode = c.get("mode", "ok")
time.sleep(float(c.get("delay", 0.02)))
out = spec.get("out_dir") or cfg["dir"]
if mode == "hang":
    time.sleep(3600)
elif mode == "need_login":
    emit(t="error", msg="需要登录：Instagram 要求登录后才能查看（测试）", kind="need_login", need_login=True)
    emit(t="done", ok=0, skip=0, fail=0)
elif mode == "events":
    for ev in c.get("events") or []:
        emit(**ev)
elif mode == "listing":
    n, inflight, gap = int(c.get("n", 30)), int(c.get("inflight", 3)), float(c.get("gap", 0.02))
    folder = os.path.join(out, p, url.rstrip("/").rsplit("/", 1)[-1] or "x")
    os.makedirs(folder, exist_ok=True)

    def save(i):
        f = os.path.join(folder, "20260101_P%04d_1.jpg" % i)
        with open(f, "wb") as fh:
            fh.write(b"x")
        emit(t="file", status="ok", path=f)

    for i in range(n):
        emit(t="total", n=i + 1)          # (gallery-dl adds one to the total for every file it finds)
        if i >= inflight:
            save(i - inflight)
        time.sleep(gap)
    for i in range(max(0, n - inflight), n):
        save(i)
    emit(t="done", ok=0, skip=0, fail=0, incomplete=bool(c.get("incomplete")))
else:
    emit(t="file", status="ok", path="%s.bin" % spec.get("id"))
    emit(t="done", ok=1, skip=0, fail=0)
'''
LINK = {"instagram": "https://www.instagram.com/p/E2e{i:07d}/", "x": "https://x.com/e2e_bulk/status/7{i:017d}",
        "douyin": "https://www.douyin.com/video/7{i:018d}", "bilibili": "https://www.bilibili.com/video/BV1Eb{i:06d}"}
PLATS = ("instagram", "x", "douyin", "bilibili")
OPEN = {"gap_s": [0, 0], "daily_cap": 0}


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(pred, timeout: float = 30.0, step: float = 0.01) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(step)
    QApplication.processEvents()
    return bool(pred())


def links(platform: str, n: int, start: int = 0) -> list[str]:
    return [LINK[platform].format(i=i) for i in range(start, start + n)]


class World:
    """Offscreen MainWindows on one %APPDATA%; their schedulers start ``FAKE_WORKER`` (configured in ``cfg``)."""

    def __init__(self, og_tmp: Path, appdir: Path, monkeypatch):
        self.tmp, self.appdir, self.mp = og_tmp, appdir, monkeypatch
        self.out = og_tmp / "dl"
        self.out.mkdir(parents=True, exist_ok=True)
        self.cfg_path = og_tmp / "fake.json"
        self.cfg: dict = {"dir": str(og_tmp), "default": {"mode": "ok", "delay": 0.02}}
        self.write()
        monkeypatch.setenv(FAKE_ENV, str(self.cfg_path))
        exe = getattr(sys, "_base_executable", "") or sys.executable
        monkeypatch.setattr(S, "worker_command", lambda: ([exe, "-X", "utf8", "-S", "-c", FAKE_WORKER], None))
        monkeypatch.setattr(S, "net_reachable", lambda target: True)
        self.offset = 0.0
        self.windows: list[MainWindow] = []

    # ---------------------------------------------------------------- the fake workers and the clock
    def write(self) -> None:
        tmp = self.cfg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cfg, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.cfg_path)

    def configure(self, **platforms) -> None:
        """``platform=dict(mode=..., ...)`` (``default=`` for every other one, ``match=[(part, dict)]`` by link)."""
        self.cfg.update(platforms)
        self.write()

    def clock(self) -> float:
        return time.time() + self.offset

    def starts(self, platform: str | None = None, after: float = 0.0) -> list[dict]:
        d = self.tmp / "starts"
        out = []
        for f in sorted(d.glob("*.json")) if d.exists() else ():
            try:
                rec = json.loads(f.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if (platform is None or rec["p"] == platform) and rec["t"] > after:
                out.append(rec)
        return sorted(out, key=lambda r: r["t"])

    # ---------------------------------------------------------------- the window
    def settings(self, **kw) -> Settings:
        s = Settings.load()
        s.out_dir = str(self.out)
        s.restore_tasks = False
        s.check_updates = False
        s.auto_update_kernel = False
        s.auto_retry = 0
        s.min_free_gb = 0.0
        s.sleep = {p: 0.0 for p in s.sleep}
        s.sub_auto_hours = 0
        s.health_probe = False
        s.minimize_to_tray = False
        s.last_seen_version = __version__          # (not a first start after an upgrade: no settings save there)
        s.bulk_pacing = {"*": dict(OPEN), "instagram": dict(OPEN), "youtube": dict(OPEN)}
        for k, v in kw.items():
            setattr(s, k, v)
        return s

    def start(self, **kw) -> MainWindow:
        w = MainWindow(self.settings(**kw))
        for t in (w._health_timer, w._daily_timer, w._auto_timer):
            t.stop()
        self.mp.setattr(w, "_tray_message", lambda title, text, force=False: None)
        w.sched.clock = self.clock
        w.resize(1280, 800)
        self.windows.append(w)
        pump(lambda: True, 0.2)                    # (_startup_hooks)
        return w

    def stop(self, w: MainWindow) -> None:
        """The app's own exit (bulk dispatcher, scheduler, checkpoint, tasks.json, waits)."""
        if w in self.windows:
            self.windows.remove(w)
        QApplication.processEvents()
        w.hide()
        w._shutdown()
        for t in (w._save_timer, w._status_timer):
            t.stop()
        QApplication.processEvents()

    def close(self) -> None:
        for w in list(self.windows):
            try:
                self.stop(w)
            except Exception:  # noqa: BLE001 - the next window must still go
                pass


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    wd = World(og_tmp, fresh_appdata, monkeypatch)
    yield wd
    wd.close()


def rows_of(w) -> Counter:
    return Counter(st.spec.platform for st in w.model.rows)


def chip_menu(monkeypatch, bar, key: str, module, pick: str) -> list[str]:
    """Right-click the chip ``key`` of a FacetBar; the menu (``module.QMenu``) clicks the entry ``pick``."""
    shown: list = []

    class Menu(module.QMenu):
        def exec(self, *a, **k):
            texts = [a.text() for a in self.actions() if not a.isSeparator()]
            shown.append(texts)
            hit = next((a for a in self.actions() if a.text() == pick), None)
            assert hit is not None and hit.isEnabled(), (pick, texts)
            hit.trigger()

    monkeypatch.setattr(module, "QMenu", Menu)
    chip = bar.chips[key]
    at = QPoint(4, 4)
    QApplication.sendEvent(chip, QContextMenuEvent(QContextMenuEvent.Mouse, at, chip.mapToGlobal(at)))
    QApplication.processEvents()
    assert shown, f"no menu for the chip {key}"
    return shown[-1]


def paste(w, text: str, *, expected_bulk: int | None = None) -> None:
    """Explicit Start; canonical large fixtures wait for their actual receipt and batch, not just empty input."""
    if expected_bulk is None:
        w.input.setPlainText(text)
        w._add_tasks()
        return
    receipts = []
    received = receipts.append
    controller = w._input_controller_obj()
    controller.receipt_ready.connect(received)
    before = {b['id'] for b in w._bulk_store.list_batches()}
    try:
        w.input.setPlainText(text)
        intent_id = w._add_tasks()
        deadline = time.monotonic() + 60
        assert pump(lambda: any(r.intent_id == intent_id and r.state == 'complete' for r in receipts)
                    and w._bulk_dialog._import_worker is None, max(0, deadline - time.monotonic()))
        receipt = next(r for r in reversed(receipts) if r.intent_id == intent_id and r.state == 'complete')
        assert (receipt.counts['accepted'], receipt.counts['duplicates'], receipt.counts['rejected'],
                receipt.counts['invalid_records']) == (expected_bulk, 0, 0, 0)
        new = [b for b in w._bulk_store.list_batches() if b['id'] not in before]
        assert len(new) == 1 and receipt.batch_ids == (new[0]['id'],), (receipt, new)
        assert new[0]['accepted'] == expected_bulk
        assert pump(lambda: getattr(w, '_bulk_approval_worker', None) is None
                    and w._bulk_store.batch_status(new[0]['id']) == 'ready',
                    max(0, deadline - time.monotonic())), new
        assert w.input.toPlainText() == ''
    finally:
        controller.receipt_ready.disconnect(received)


def import_batch(w, text: str, *, expected: int):
    """Receive a canonical fixture paused, then click Continue through the production approval/dispatcher path."""
    dlg = w._open_bulk()
    before = {b["id"] for b in w._bulk_store.list_batches()}
    receipts = []
    received = receipts.append
    dlg.receipt_ready.connect(received)
    try:
        assert dlg.wait_idle(10)
        deadline = time.monotonic() + 60
        assert dlg.import_text(text)  # .19 default False: receiving does not request Start
        assert pump(lambda: dlg._import_worker is None and bool(receipts),
                    max(0, deadline - time.monotonic()))
        new = [b for b in w._bulk_store.list_batches() if b["id"] not in before]
        assert len(new) == 1, new
        batch, = new
        bid = batch['id']
        assert len(receipts) == 1 and receipts[0]['receipt_id'] == bid
        receipt = receipts[0]
        assert (receipt['state'], receipt['detail_state'], receipt['batch_state']) == ('complete', 'complete', 'paused')
        assert receipt['start_requested'] is False
        assert (receipt['accepted'], receipt['duplicates'], receipt['rejected'], receipt['invalid_records']) == (expected, 0, 0, 0)
        assert (batch['status'], batch['accepted'], batch['pending'], batch['claimed']) == ('paused', expected, expected, 0)
        assert not w._bulk_dispatcher.task_ids_for_batches((bid,))
        dlg.select_batch(bid)
        assert dlg.wait_idle(max(0, deadline - time.monotonic())) and dlg.resume_btn.isEnabled()
        dlg.resume_btn.click()
        assert pump(lambda: getattr(w, '_bulk_approval_worker', None) is None
                    and w._bulk_store.batch_status(bid) == 'ready',
                    max(0, deadline - time.monotonic())), w._bulk_store.get_batch(bid)
        return bid
    finally:
        dlg.receipt_ready.disconnect(received)


def fast(world, pred, step: float = 0.2, idle=None):
    """``pred`` while the scheduler's clock runs fast (``step`` s per look, about 20x): pacing gaps pass quickly.
    ``idle`` (a callable, see ``running``): the clock stands still while it says True - a pacing gap never ends during
    a worker's run, which takes a moment of real time only."""
    def look() -> bool:
        if idle is None or not idle():
            world.offset += step
        return pred()
    return look


def running(w, platform: str):
    """For ``fast(idle=...)``: whether a task of ``platform`` runs now."""
    return lambda: any(t.status == RUNNING and t.spec.platform == platform for t in list(w.sched.tasks.values()))


def settle(w, seconds: float = 0.6) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.01)


# ====================================================================== M1
def test_m1_a_mixed_batch_keeps_every_platform_within_its_cap_and_a_stuck_one_holds_up_nobody(world):
    world.configure(instagram={"mode": "hang"})
    w = world.start()
    n = 750
    paste(w, "\n".join(u for row in zip(*(links(p, n) for p in PLATS), strict=True) for u in row), expected_bulk=3000)
    assert w.input.toPlainText() == "", "3,000 lines take the bulk path"
    store = w._bulk_store
    assert pump(lambda: any(b.get("accepted") == 3000 and b["status"] == "ready" for b in store.list_batches()), 60)
    b = next(x["id"] for x in store.list_batches() if x.get("accepted") == 3000)
    # (the plan's rule, worked out here and not by the dispatcher's own function: max(4, 2 x the concurrency))
    caps = {p: max(4, 2 * int(w.s.limits.get(p, 2))) for p in PLATS}
    assert caps == {p: resident_cap(w.s.limits.get(p, 2)) for p in PLATS}, caps
    peak: Counter = Counter()
    goal = 40

    def sample(*_a) -> None:
        for p, k in rows_of(w).items():
            peak[p] = max(peak[p], k)

    w.model.rowsInserted.connect(sample)           # (every row that comes into the main list is counted at once)

    def going() -> bool:
        sample()
        c = store.platform_counts(b)
        return all(c.get(p, {}).get("done", 0) >= goal for p in PLATS[1:])

    t0 = time.monotonic()
    assert pump(going, 150), store.platform_counts(b)
    took = time.monotonic() - t0
    assert all(peak[p] <= caps[p] for p in PLATS), (dict(peak), caps)
    assert peak["instagram"] >= 1 and len(world.starts("instagram")) == 1, "one Instagram row runs and never ends"
    print(f"@@E2E M1 {3 * goal} rows of 3 platforms in {took:.1f}s, peak {dict(peak)}, caps {caps}")
    # quiet: 暂停队列 - the running rows end (the stuck Instagram one stays), the resident rows wait queued
    w._set_paused(True)

    def quiet() -> bool:
        return not any(t.status == RUNNING and t.spec.platform != "instagram" for t in list(w.sched.tasks.values()))
    assert pump(quiet, 30)
    # (a paced platform admits its next row once its gap since the last start passed and none of its rows waits: on a
    # quick machine the paused queue may hold none of them yet when the last running row ends - one comes within the
    # gap and the claim retry, and then waits queued)
    assert pump(lambda: all(rows_of(w)[p] > 0 for p in PLATS), 15), dict(rows_of(w))
    settle(w, 1.0)
    w._recount_chips()
    chips = {f.key: f.count for f in w.platform_facets.facets()}
    shown = rows_of(w)
    assert chips == {p: shown[p] for p in chips} and set(chips) == set(shown), (chips, dict(shown))
    assert all(0 < shown[p] <= caps[p] for p in PLATS), dict(shown)
    tip = w.platform_facets.facet("instagram").tooltip
    assert tip.startswith(f"Instagram：{shown['instagram']} 个任务"), tip
    # 批量管理: its 平台 chips count the whole batch as the queue holds it
    dlg = w._open_bulk()
    dlg.select_batch(b)
    assert dlg.wait_idle(15)
    settle(w, 0.3)
    assert dlg.wait_idle(15)
    per = store.platform_counts(b)
    want = {p: sum(v for s, v in c.items() if s != "held") for p, c in per.items()}
    got = {f.key: f.count for f in dlg.platform_model.facets()}
    assert got == want and sum(want.values()) == 3000, (got, want)
    assert dlg.platform_model.total() == 3000
    assert per["instagram"].get("claimed", 0) == shown["instagram"], (per["instagram"], dict(shown))


# ====================================================================== M2
def test_m2_pausing_instagram_from_the_chip_menu_starts_no_instagram_worker(world, monkeypatch):
    world.configure(instagram={"mode": "ok", "delay": 0.2})
    pacing = {"*": dict(OPEN), "instagram": {"gap_s": [1, 1], "daily_cap": 0}, "youtube": dict(OPEN)}
    w = world.start(bulk_pacing=pacing)
    b = import_batch(w, "\n".join(links("instagram", 40) + links("x", 40)), expected=80)

    def ticking(pred):
        return fast(world, pred, 0.5)              # (the 1 s pacing gaps pass quickly)

    assert pump(ticking(lambda: len(world.starts("instagram")) >= 2), 60)

    def twenty_seconds_paused(since: float) -> list:
        """20 s of the scheduler's time (2 s of real time) with Instagram paused: its starts meanwhile."""
        x_before = len(world.starts("x"))
        for _ in range(40):
            world.offset += 0.5
            settle(w, 0.05)
        assert len(world.starts("x")) > x_before or not store_pending(w, b, "x"), "X goes on meanwhile"
        return world.starts("instagram", after=since)

    # ---- 暂停本平台 from the main window's 平台 chip
    w._recount_chips()
    entries = chip_menu(monkeypatch, w.platform_chips, "instagram", MT, "暂停本平台（Instagram）")
    assert entries[0] == "暂停本平台（Instagram）", entries
    since = time.time() + 0.5                      # (a worker the pause caught while it was starting)
    assert w.sched.platform_block("instagram") == "paused"
    paste(w, "https://www.instagram.com/p/ManualM2a/")
    manual = next(t for t in w.sched.tasks.values() if t.spec.url.endswith("/ManualM2a/"))
    assert twenty_seconds_paused(since) == []
    assert manual.status == QUEUED
    w._update_status()
    assert w.model.data(w.model.index(w.model._index[manual.id], TM.COL_INFO)) == "已暂停本平台"
    assert w.platform_facets.facet("instagram").badge == "已暂停"
    assert not [t for t in w.sched.tasks.values() if t.spec.platform == "instagram" and w._bulk_owns(t.id)], \
        "the paused platform's bulk rows wait in the bulk queue"
    # ---- 继续本平台 from the same menu: the waiting link starts first, then the bulk rows again
    entries = chip_menu(monkeypatch, w.platform_chips, "instagram", MT, "继续本平台（Instagram）")
    assert entries[0] == "继续本平台（Instagram）", entries
    again = time.time()
    assert pump(ticking(lambda: manual.status == DONE and len(world.starts("instagram", after=again)) >= 3), 60)
    assert world.starts("instagram", after=again)[0]["id"] == manual.id, "the pasted link goes before the bulk rows"
    # ---- the same from 批量管理's 平台 menu
    dlg = w._open_bulk()
    dlg.select_batch(b)
    assert dlg.wait_idle(15)
    entries = chip_menu(monkeypatch, dlg.platform_bar, "instagram", UI, "暂停 Instagram")
    assert entries[0] == "暂停 Instagram", entries
    since = time.time() + 0.5
    assert w.sched.platform_block("instagram") == "paused"
    assert pump(lambda: w.platform_facets.facet("instagram") is not None
                and w.platform_facets.facet("instagram").badge == "已暂停", 5)
    assert twenty_seconds_paused(since) == []
    dlg.refresh()
    assert dlg.wait_idle(15) and dlg.platform_model.facet("instagram").badge == UI.BLOCK_BADGES["paused"][0]
    entries = chip_menu(monkeypatch, dlg.platform_bar, "instagram", UI, "继续 Instagram")
    again = time.time()
    assert w.sched.platform_block("instagram") != "paused"
    assert pump(ticking(lambda: len(world.starts("instagram", after=again)) >= 2), 60)


def store_pending(w, batch_id: str, platform: str) -> int:
    return int(w._bulk_store.platform_counts(batch_id).get(platform, {}).get("pending", 0))


# ====================================================================== M3
def test_m3_delete_asks_with_counts_undo_restores_and_bulk_rows_wait_held(world, monkeypatch):
    # (the first pasted link downloads forever, so the others wait behind it: X runs one task at a time here)
    world.configure(match=[["/status/71000", {"mode": "hang"}], ["e2e_bulk", {"mode": "hang"}]])
    w = world.start(limits=dict(Settings().limits, x=1))
    manual = [f"https://x.com/e2e_manual/status/7100{i}" for i in range(3)]
    paste(w, "\n".join(manual))
    sub, _created = w.subs.add("https://x.com/e2e_sub")
    w.update_subscriptions([sub], auto=True)
    b = import_batch(w, "\n".join(links("x", 6, 500)), expected=6)
    cap = resident_cap(1)

    def ready() -> bool:
        return len(w._bulk_dispatcher.task_ids) == cap and any(t.status == RUNNING for t in w.sched.tasks.values())
    assert pump(ready, 60), [(t.spec.url, t.status) for t in w.sched.tasks.values()]
    settle(w, 0.5)
    tasks = list(w.sched.tasks.values())
    running = [t for t in tasks if t.status == RUNNING]
    assert [t.spec.url for t in running] == [manual[0]], [(t.spec.url, t.status) for t in tasks]
    bulk = [t for t in tasks if w._bulk_owns(t.id)]
    mine = [t for t in tasks if not w._bulk_owns(t.id)]
    assert len(bulk) == cap and len(mine) == 4 and len([t for t in mine if t.id in w._auto_ids]) == 1
    before = {t.id: t.status for t in tasks}
    order = [st.id for st in w.model.rows]
    counts = w._bulk_store.counts(b)
    asked: list = []
    answer = [False]
    monkeypatch.setattr(w, "_confirm", lambda title, text, ok, danger=False: asked.append((title, text, ok, danger))
                        or answer[0])

    def ctrl_a_delete() -> None:
        w.table.setFocus()
        w.table.selectAll()
        w.table_actions[MT.KEY_REMOVE].trigger()

    # ---- Ctrl+A, Delete; 取消
    ctrl_a_delete()
    n = len(tasks)
    title, text, ok, danger = asked[-1]
    assert (title, ok, danger) == ("从列表移除", f"移除 {n} 个", True)
    assert text.splitlines()[:4] == [f"从列表移除这 {n} 个任务吗？已下载的文件保留。",
                                     "· 1 个正在下载：会被停止，不能撤销", "· 3 个在排队：不再下载",
                                     f"· {cap} 个是批量导入的：回到批量管理里暂停，不写进归档"], text
    settle(w, 0.5)
    assert {t.id: t.status for t in w.sched.tasks.values()} == before and [st.id for st in w.model.rows] == order
    assert w._bulk_store.counts(b) == counts
    # ---- 移除 (the queue paused: nothing starts in the freed slot while we look)
    w._set_paused(True)
    answer[0] = True
    ctrl_a_delete()
    assert w.notices.current == (f"已从列表移除 {n} 个任务（文件保留）；{cap} 个批量导入的任务回到批量管理里暂停；"
                                 "1 个正在下载的已停止"), w.notices.current
    assert w.notices.action_labels == ["撤销"] and w.model.rowCount() == 0
    held_ids = {t.id for t in bulk}
    assert pump(lambda: {r["task_id"] for r in w._bulk_store.page_items(b, status="held")} == held_ids, 10)
    assert pump(lambda: not set(before) & set(w.sched.tasks), 10), "every selected row left the scheduler"
    assert w._bulk_store.counts(b)["canceled"] == 0, "bulk rows wait, they are not cancelled"
    assert not {d["spec"]["id"] for d in read_archive()} & {t.id for t in mine}, "archived when the window ends"
    # ---- 撤销 within the 10 s: the rows that were not downloading, in their order
    assert w.notices.trigger_action(0)
    back = [t for t in mine if t.id in w.sched.tasks]
    ids = {t.id for t in back}
    assert ids == {t.id for t in mine} - {running[0].id}
    assert [st.id for st in w.model.rows if st.id in ids] == [i for i in order if i in ids]
    # (the batch's two rows that never were in the list may come now: the removed ones stay out)
    assert not held_ids & {st.id for st in w.model.rows} and all(w._bulk_owns(st.id) for st in w.model.rows
                                                                   if st.id not in ids)
    assert all(w.sched.tasks[t.id].status == QUEUED for t in back)
    assert w.notices.current == "已撤销：3 个任务回到列表"
    archived = {d["spec"]["id"]: d for d in read_archive()}
    assert archived[running[0].id]["status"] == CANCELED, "the stopped download stays removed, in the archive"
    assert {r["task_id"] for r in w._bulk_store.page_items(b, status="held")} == held_ids, "undo leaves them held"
    # ---- removed again: the archive gets them once the (shortened) undo window is over
    monkeypatch.setattr(MT, "UNDO_MS", 800)
    assert w._delete_tasks([w.sched.tasks[t.id] for t in back]) == 3
    assert pump(lambda: {t.id for t in back} <= {d["spec"]["id"] for d in read_archive()}, 10)
    assert not tasks_file().with_name(MT.REMOVED_FILE).exists()
    # ---- 批量管理: the held rows say why; 「继续这些」 lets them go on
    world.configure(match=[])
    w._set_paused(False)
    dlg = w._open_bulk()
    dlg.select_batch(b)
    dlg.status_filter.setCurrentIndex(dlg.status_filter.findData("held"))
    assert dlg.wait_idle(15) and dlg.item_table.rowCount() == cap
    assert {dlg.item_table.item(r, 2).text() for r in range(cap)} == {UI.STATE_LABELS["held"]}
    assert dlg.item_table.item(0, 3).text() == "已从主列表移除，点「继续这些」重新排队"
    assert dlg.release_btn.isEnabled()
    dlg.release_btn.click()
    assert pump(lambda: w._bulk_store.platform_counts(b).get("x", {}).get("done", 0) == 6, 60), \
        w._bulk_store.platform_counts(b)


# ====================================================================== M4
def test_m4_a_restart_holds_the_batch_with_a_notice_and_instagram_waits_out_its_cooldown(world):
    soft = [{"t": "reason", "code": "soft_block", "section": "帖子"},
            {"t": "error", **error_event_for(SoftBlockError("Instagram 把请求跳回了首页"))},
            {"t": "done", "ok": 0, "skip": 0, "fail": 0}]
    world.configure(instagram={"mode": "events", "events": soft}, x={"mode": "hang"})
    w1 = world.start(restore_tasks=True, limits=dict(Settings().limits, x=1))
    a = import_batch(w1, "\n".join(links("x", 6, 900) + links("instagram", 4, 900)), expected=10)
    paused = import_batch(w1, "\n".join(links("x", 3, 950)), expected=3)
    dlg = w1._open_bulk()                          # 批量管理: 暂停这批 (the user's own pause)
    dlg.select_batch(paused)
    assert dlg.wait_idle(15) and dlg.pause_btn.isEnabled()
    dlg.pause_btn.click()
    assert pump(lambda: w1._bulk_store.batch_status(paused) == "paused", 10)
    paste(w1, "https://x.com/e2e_restart/status/7300000001")
    assert pump(lambda: w1.sched.platform_block("instagram") == "cooldown", 60)
    rec = w1.sched.soft_blocks()["instagram"]
    until = w1.sched.cooldown_until["instagram"]
    assert rec["n"] == 1 and round(until - rec["at"]) == S.soft_block_wait(1)
    assert pump(lambda: any(t.status == RUNNING and t.spec.platform == "x" for t in w1.sched.tasks.values()), 30)
    assert pump(lambda: not [t for t in w1.sched.tasks.values() if t.spec.platform == "instagram"], 10), \
        "the cooling platform's bulk rows wait in the bulk queue"
    world.stop(w1)                                 # (the app's own exit)
    # ---- the next start on the same %APPDATA%
    world.configure(x={"mode": "ok"}, instagram={"mode": "ok"})
    w2 = world.start(restore_tasks=True, limits=dict(Settings().limits, x=1))
    store = w2._bulk_store
    pending = store.counts(a)["pending"]
    assert pending == 9 and store.batch_status(a) == "paused" and store.batch_status(paused) == "paused"
    assert pump(lambda: "上次没下完的批量任务已暂停" in w2.notices.sticky, 10), w2.notices.current
    assert w2.notices.sticky == f"上次没下完的批量任务已暂停：还有 {pending:,} 条待处理。"
    assert w2.notices.action_labels == [f"继续批量下载（{pending:,} 条待处理）", "批量管理"]
    assert w2.sched.paused and w2.pause_act.text() == "继续队列", "the restored manual link waits for 继续队列"
    assert w2.sched.platform_block("instagram") == "cooldown", "the cooldown came back with scheduler_state.json"
    t_resume = time.time()
    w2.pause_act.trigger()                         # 继续队列
    assert not w2.sched.paused and "上次没下完的批量任务已暂停" not in w2.notices.sticky
    assert MB.HELD_KEY not in w2.notices.held_keys
    assert pump(lambda: store.batch_status(a) == "ready", 10)
    assert store.batch_status(paused) == "paused", "the batch the user paused stays paused"
    assert pump(lambda: store.platform_counts(a).get("x", {}).get("done", 0) == 6, 60), store.platform_counts(a)
    assert world.starts("instagram", after=t_resume) == [] and store_pending(w2, a, "instagram") == 3
    assert not [t for t in w2.sched.tasks.values() if t.spec.platform == "instagram"]
    # ---- the cooldown is over (the scheduler's clock): the Instagram rows go on
    world.offset += until - time.time() + 5
    w2._bulk_wake()
    assert pump(lambda: store.platform_counts(a).get("instagram", {}).get("done", 0) >= 1, 60), \
        store.platform_counts(a)
    assert store.batch_status(paused) == "paused" and store.counts(paused)["pending"] == 3


# ====================================================================== M5
def test_m5_the_breaker_holds_instagram_after_five_and_a_saved_login_lifts_it(world):
    world.configure(instagram={"mode": "need_login"})
    paced = {"*": dict(OPEN), "instagram": {"gap_s": [20, 40], "daily_cap": 300}, "youtube": dict(OPEN)}
    w = world.start(bulk_pacing=paced)             # (Instagram's safety default, on the fast scheduler clock)
    paste(w, "\n".join(links("instagram", 600, 2000) + links("x", 10, 2000)), expected_bulk=610)
    store = w._bulk_store
    assert pump(lambda: any(b.get("accepted") == 610 for b in store.list_batches()), 60)
    b = next(x["id"] for x in store.list_batches() if x.get("accepted") == 610)
    key = MB.breaker_key(b, "instagram")
    ig_runs = running(w, "instagram")
    assert pump(fast(world, lambda: key in {getattr(e, "key", "") for e in w.notices.history}, idle=ig_runs), 90)
    assert pump(fast(world, lambda: store.platform_counts(b).get("instagram", {}).get("claimed", 0) == 0,
                     idle=ig_runs), 30)
    for _ in range(50):                            # (10 s more of the scheduler's time: nothing else starts)
        world.offset += 0.2
        settle(w, 0.02)
    ig = store.platform_counts(b)["instagram"]
    assert (ig.get("failed"), ig.get("pending"), ig.get("held"), len(world.starts("instagram"))) == \
        (5, 595, 595, 5), (ig, len(world.starts("instagram")))
    assert w.notices.sticky == "Instagram 需要登录：这批（粘贴链接）的后续链接已暂停", w.notices.current
    assert w.notices.action_labels == ["登录 Instagram", "跳过 Instagram", "仍然继续"]
    assert w.notices.count_of(key) == 1, "one notice"
    assert w.notices.count_of("login:instagram") == 0, "no 「N 个 Instagram 任务需要登录」 for the bulk rows besides"
    assert pump(lambda: store.platform_counts(b).get("x", {}).get("done", 0) == 10, 30), "X goes on"
    # ---- a login saved (a fake session file; the login window's own notification to the main window)
    world.configure(instagram={"mode": "ok"})
    (cookies_dir() / "instagram.txt").write_text(
        "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tE2E-FAKE\n", "utf-8")
    t_login = time.time()
    login_dialog.login_saved(w, "instagram")
    assert key not in w.notices.held_keys and "需要登录：这批" not in w.notices.sticky
    assert pump(fast(world, lambda: store.platform_counts(b).get("instagram", {}).get("done", 0) >= 3,
                     idle=ig_runs), 90), \
        store.platform_counts(b)
    later = world.starts("instagram", after=t_login)
    assert later and all(r["cookies"] for r in later), "the rows go on with the new login"
    assert not store.platform_holds(b).get(b) and w.notices.count_of(key) == 1


# ====================================================================== M6
def test_m6_count_mode_never_fakes_a_share_and_incomplete_rows_are_kept_and_completed_in_order(world, monkeypatch):
    world.configure(instagram={"mode": "listing", "n": 40, "gap": 0.03, "incomplete": True})
    (cookies_dir() / "instagram.txt").write_text(
        "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tE2E-FAKE\n", "utf-8")
    pacing = {"mode": "on", "rest_s": [30, 30], "session_h": 3, "session_rest_min": 20, "after_block_h": 24}
    w = world.start(ig_pacing=pacing)
    profiles = ["https://www.instagram.com/e2e.lens/", "https://www.instagram.com/e2e.wave/"]
    paste(w, "\n".join(profiles + ["https://x.com/e2e_plain/status/7400000001"]))
    tasks = {t.spec.url: t for t in w.sched.tasks.values()}
    first, second = tasks[profiles[0]], tasks[profiles[1]]
    plain = tasks["https://x.com/e2e_plain/status/7400000001"]
    seen: list = []

    def watch(st) -> bool:
        if st.status == RUNNING:
            row = w.model._index.get(st.id)
            if row is not None:
                files = w.model.data(w.model.index(row, TM.COL_FILES))
                seen.append((TD.progress_mode(st), TD.progress_value(st), TD.progress_text(st), files))
        return st.status == DONE

    assert pump(lambda: watch(first), 60), first.status
    assert first.spec.cookies, "a logged-in profile"
    modes = {m for m, _v, _t, _f in seen}
    assert seen and modes <= {"count", "busy"} and "count" in modes, modes
    assert all(v is None for _m, v, _t, _f in seen), "no share while the list is read"
    counts = [int(re.sub(r"\D", "", f)) for m, _v, _t, f in seen if m == "count" and f]
    assert counts and counts == sorted(counts), "the count never goes back"
    assert all("%" not in t for _m, _v, t, _f in seen)
    assert TD.label(first) == "不完整" and TD.progress_value(first) == 1.0
    # the rest after a listing (Instagram 节奏): the second profile waits 「休息至 …」, then runs
    assert pump(lambda: w.sched.platform_block("instagram") == "rest", 10)
    w._update_status()
    assert w.model.waits.get(second.id, "").startswith("休息至"), w.model.waits
    world.offset += 31
    assert pump(lambda: second.status == DONE and plain.status == DONE, 60), (second.status, plain.status)
    assert TD.label(second) == "不完整"
    # 清除完成 keeps the 不完整 rows (the default answer); the 30-day rule keeps them too
    chose: list = []
    monkeypatch.setattr(w, "_choose", lambda title, text, buttons, default: chose.append((text, buttons, default))
                        or default)
    assert w._clear_finished() == 1
    assert chose[-1][2] == "keep" and "有 2 个需要处理" in chose[-1][0]
    assert set(w.sched.tasks) == {first.id, second.id}
    assert plain.id in {d["spec"]["id"] for d in read_archive()}
    keep, gone = w._archive_split(w.sched.snapshot(), now=time.time() + 31 * 86400)
    assert {d["spec"]["id"] for d in keep} == {first.id, second.id} and not gone
    # 「补齐不完整（2）」: a full scan each, one after another with the rest between them
    w._fill_retry_menu()
    entry = next(a for a in w.retry_menu.actions() if a.text().startswith("补齐不完整"))
    assert entry.text() == "补齐不完整（2）" and entry.isEnabled()
    monkeypatch.setattr(w, "_confirm", lambda *a, **k: True)
    world.offset += 31                             # (the last rest is over)
    t_again = time.time()
    entry.trigger()
    assert all(w.sched.tasks[t.id].interrupted for t in (first, second))     # (v0.17: a full scan, options kept)
    assert pump(lambda: len(world.starts("instagram", after=t_again)) >= 1, 30)
    assert pump(lambda: w.sched.tasks[first.id].status == DONE, 60)
    assert pump(lambda: w.sched.platform_block("instagram") == "rest", 10)
    settle(w, 0.5)
    assert [r["id"] for r in world.starts("instagram", after=t_again)] == [first.id], "the second waits for the rest"
    world.offset += 31
    assert pump(lambda: w.sched.tasks[second.id].status == DONE, 60)
    again = world.starts("instagram", after=t_again)
    assert [r["id"] for r in again] == [first.id, second.id] and all(r["stop"] == 0 for r in again), again
