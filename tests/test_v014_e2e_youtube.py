"""v0.14 end to end: YouTube through the app's own chain, offline.

An offscreen MainWindow (the input box and its preview, the task table, 订阅 / 已下载内容 / 设置 windows, the batch
notices) -> the real Scheduler (its loop thread, cooldowns, retries, the automatic kernel update) -> the ``--worker``
subprocesses it starts -> ``run_worker`` -> the YouTube engine (listings, ledgers, the pace between videos, the
change watch) -> MediaDownloader / ffmpeg -> the library (AsyncIndexer, 重建索引).  Only the outside world is fake:
YouTube's two extractors (tests/test_v014_e2e_youtube_sites.py, the worker child), googlevideo (tests/yt_local.py on
127.0.0.1), B站 (tests/test_v012_e2e_sites.py), the Recycle Bin (moving fake), the updater, the scheduler's clock
(real time + an offset) and the pace between videos (a faster clock: 'safe' 0.2-0.25 s instead of 10-20 s - 6 s where
the pace across tasks is looked at - and 'fast' 0.1 s instead of 3 s).  About 50 s serially.

* E1 a channel link (@Handle with capitals) and a playlist link pasted into the main window: the preview, the tasks,
  the files at youtube\\<channel>\\<date>_<og_id>_<title>.mp4 (ids with '_' and '-'; the playlist in its owner's
  folder), 目标 / platform filter / colours, the library under YouTube - also after 重建索引 - and 已下载内容
* E2 the channel subscribed from the main window, the playlist from the 订阅 window (@name shown); a video deleted in
  the library window; an automatic batch fetches only what is new: not the deleted video, not a retitled one; a
  members-only entry is recorded and never asked again, an upcoming one is fetched by the update after its
  premiere; the pace between videos holds across the batch's tasks
* E3 a rate limit in a subscription batch: the channel's listing is cut (what it saved stays, its depth on the
  marker), 「平台限流：列表被截断，1 小时内不再启动 YouTube 的新任务」, the next YouTube update waits while the B站
  one runs; after the hour a pasted video hit by the bot check says the hour and when it retries
* E4 坏了就停 across tasks: three pasted videos failing with 「YouTube 解析失败，疑似改版」 within 10 minutes make the
  scheduler start the automatic kernel update once (a fake updater)
* E5 设置 → YouTube (编码偏好, 视频之间等待) changed while tasks are queued reach the next task; the solver line names
  deno and ejs; the YouTube rows of 并发 / 网络 / 画质 (limit, proxy, quality cap) reach the worker and the engine
* E6 the platform check's dry run of the YouTube probe link, started from the GUI, writes nothing
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

import test_v012_e2e_folders as FW
import test_v012_e2e_sites as SITES
import test_v014_e2e_youtube_sites as CHILD
import yt_local as YT
from cozone.core import scheduler as S
from cozone.core.scheduler import DONE, FAILED, QUEUED
from cozone.engines import accounts, bili_opus, common
from cozone.engines import youtube_engine as YE
from cozone.gui import task_model as TMOD
from cozone.gui.app import ui_color
from tests import qt_helpers

UC = "UC" + "e2e_Tube-chan".ljust(22, "q")             # (24 characters, with '_' and '-')
CHAN = "端到端频道"
HANDLE = "@TestChan"
CH_URL = f"https://www.youtube.com/{HANDLE}"
LIST_ID = "PLe2e_list-0000000000000000000000"
LIST_URL = f"https://www.youtube.com/playlist?list={LIST_ID}"
LIST_TITLE = "端到端列表"
WATCH = "https://www.youtube.com/watch?v={id}"
DAY = 86400
T0 = 1_717_000_000                                     # 2024-05-29 16:26 UTC: the newest video's time
CUT_TEXT = "平台限流：列表被截断，1 小时内不再启动 YouTube 的新任务"
HOUR_TEXT = "平台限流：1 小时内不再启动 YouTube 的新任务"
PACE = [0.2, 0.25]                                     # s: 'safe' between a listing's videos (a fast clock)
BATCH_PACE = [6.0, 6.2]                                # ... where a test looks at the pace across tasks


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== the fake YouTube (test side)
class YtSite:
    """What the worker children build their fake YouTube from (``$OG_E2E_YT``, test_v014_e2e_youtube_sites): the
    videos (their blobs are on this process's fake googlevideo), listings, the pace; the children append what they
    extracted (``stamps``) and the specs they got (``specs``)."""

    def __init__(self, tmp: Path, gv: YT.GoogleVideo):
        self.path, self.gv = tmp / "yt_site.json", gv
        self.stamps_file, self.specs_file = tmp / "yt_stamps.txt", tmp / "yt_specs.txt"
        self.sleeps_file = tmp / "yt_sleeps.txt"
        self.data: dict = {"port": gv.port, "sizes": {}, "videos": {}, "warnings": {}, "listings": {},
                           "pace": list(PACE), "fast": 0.1, "stamps": str(self.stamps_file),
                           "specs": str(self.specs_file), "sleeps": str(self.sleeps_file)}
        self.save()

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.path)

    def video(self, vid: str, title: str, ts: int, *, channel: str = CHAN, uc: str = UC, codecs=("avc1",),
              heights=(720,), audio=("mp4a",), **info) -> None:
        lad = {"codecs": list(codecs), "heights": list(heights), "audio": list(audio)}
        YT.ladder(self.gv, vid, **lad)                  # (the blobs, made by FFmpeg once per process)
        self.data["sizes"].update(self.gv.sizes)
        self.data["videos"][vid] = {"ladder": lad, "info": {"title": title, "channel": channel, "channel_id": uc,
                                                            "timestamp": ts, **info}}
        self.save()

    def error(self, vid: str, text: str) -> None:
        self.data["videos"][vid] = {"error": text}
        self.save()

    def warn(self, vid: str, texts: list) -> None:
        self.data["warnings"][vid] = list(texts)
        self.save()

    def title(self, vid: str) -> str:
        return self.data["videos"][vid]["info"]["title"]

    @staticmethod
    def entry(vid: str, title: str, **kw) -> dict:
        e = YT.entry(vid, title, **kw)
        e.update(channel=CHAN, channel_id=UC)
        return e

    def channel(self, tabs: dict, *, pages: dict | None = None) -> None:
        """``tabs``: tab -> flat entries (newest first); ``pages``: tab -> extra pages after the first (a dict page
        raises: {"error": "bot"} ...)."""
        meta = {"channel": CHAN, "channel_id": UC, "uploader": CHAN, "uploader_id": HANDLE}
        refs = []
        for name, entries in tabs.items():
            key = f"/{HANDLE}/{name}"
            self.data["listings"][key] = {"pages": [entries] + list((pages or {}).get(name, ())),
                                          "title": f"{CHAN} - {name.title()}", "webpage_url": f"{CH_URL}/{name}",
                                          "meta": meta}
            refs.append([name, key])
        self.data["listings"][f"/{HANDLE}"] = {"tabs": refs}
        self.save()

    def playlist(self, entries: list, title: str = LIST_TITLE) -> None:
        self.data["listings"][f"/playlist?list={LIST_ID}"] = {
            "pages": [entries], "title": title, "webpage_url": LIST_URL,
            "meta": {"id": LIST_ID, "channel": CHAN, "channel_id": UC, "uploader": CHAN}}
        self.save()

    @staticmethod
    def _lines(path: Path) -> list[str]:
        """The lines every worker appended (one ``<path>.<pid>`` file each), in the order the workers started."""
        out = []
        for f in sorted(path.parent.glob(path.name + ".*"), key=lambda f: f.stat().st_ctime_ns):
            out += [ln for ln in f.read_text("utf-8").splitlines() if ln.strip()]
        return out

    def stamps(self) -> list[tuple[float, str]]:
        """(wall time, video id) of every video extraction, in time order."""
        return sorted((float(t), v) for t, v, _pid in (ln.split() for ln in self._lines(self.stamps_file)))

    def pid_of(self, vid: str) -> int:
        """The worker child that extracted ``vid`` (its last extraction)."""
        rows = sorted((float(t), v, int(pid)) for t, v, pid in (ln.split() for ln in self._lines(self.stamps_file)))
        return [pid for _t, v, pid in rows if v == vid][-1]

    def sleeps(self, pid: int) -> list[tuple[float, float]]:
        """(wall time, seconds) of every wait the engine of worker ``pid`` made (the pace between videos ...)."""
        return [(float(t), float(s)) for t, s, p in (ln.split() for ln in self._lines(self.sleeps_file))
                if int(p) == pid]

    def specs(self) -> list[dict]:
        return [json.loads(ln) for ln in self._lines(self.specs_file)]


class World(FW.World):
    """test_v012_e2e_folders' World (an offscreen MainWindow on its own %APPDATA% and download folder, the real
    scheduler starting real worker children) with the YouTube child and its fake YouTube / googlevideo."""

    def __init__(self, og_tmp: Path, appdir: Path, monkeypatch):
        super().__init__(og_tmp, appdir, monkeypatch)
        self.gv = YT.GoogleVideo()
        self.yt = YtSite(og_tmp, self.gv)
        monkeypatch.setenv(CHILD.YT_ENV, str(self.yt.path))
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv(bili_opus.ENV_SWITCH, "0")              # (B站 runs beside YouTube: its videos only)
        monkeypatch.setattr(S, "worker_command", lambda: (CHILD.worker_command(), None))
        self.clock = Clock()

    def settings(self, restore_tasks: bool = False):
        s = super().settings(restore_tasks)
        s.health_probe = False
        return s

    def start(self, restore_tasks: bool = False):
        w = super().start(restore_tasks)
        w.sched.clock = self.clock
        return w

    def stop(self) -> None:
        super().stop()
        self.gv.close()

    def folder(self, *parts: str) -> Path:
        return self.out.joinpath("youtube", CHAN, *parts)


class Clock:
    """The scheduler's clock: real time plus ``offset`` (a jump ends a cooldown at once)."""

    def __init__(self):
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    accounts._reset_for_tests()
    wd = World(og_tmp, fresh_appdata, monkeypatch)
    yield wd
    wd.stop()
    wd.no_network()
    accounts._reset_for_tests()


# ====================================================================== helpers
pump = FW.pump
log_text = FW.log_text


def media(d: Path) -> list[str]:
    return [n for n in FW.media(d) if n.endswith((".mp4", ".webm", ".jpg", ".webp"))]


def name_of(vid: str, title: str, ts: int) -> str:
    return f"{common.day_str(ts)}_{common.og_id(vid)}_{title}.mp4"


def cell(w, st, col, role=Qt.DisplayRole):
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    row = w.model._index[st.id]
    return w.model.data(w.model.index(row, col), role)


def paste(world, text: str, timeout: float = 120.0) -> list:
    """``text`` pasted into the input box, then 开始下载 (the user's path) -> the new tasks, finished, indexed."""
    w = world.w
    before = set(w.sched.tasks)
    w.input.setPlainText(text)
    QApplication.processEvents()
    w.cb_img.setChecked(True)
    w.cb_vid.setChecked(True)
    w._add_tasks()
    tasks = [t for i, t in list(w.sched.tasks.items()) if i not in before]
    assert tasks, w.notices.current
    assert pump(lambda: all(not t.unfinished for t in tasks), timeout), [(t.spec.url, t.status, t.message)
                                                                          for t in tasks]
    world.settle_index()
    return tasks


def videos_of(world, ids_titles: list[tuple[str, str]], start: int = T0, step: int = DAY) -> list[tuple]:
    """Videos newest first: (id, title, timestamp) registered on the fake site."""
    out = []
    for i, (vid, title) in enumerate(ids_titles):
        ts = start - i * step
        world.yt.video(vid, title, ts)
        out.append((vid, title, ts))
    return out


def extracted(world, since: int = 0) -> list[str]:
    return [v for _, v in world.yt.stamps()[since:]]


# ====================================================================== E1
def test_e1_a_pasted_channel_and_playlist_land_under_youtube_in_the_folders_table_and_library(world, monkeypatch):
    vids = videos_of(world, [(v, f"频道视频{i}") for i, v in enumerate(YT.ids(3, "e"))])
    shorts = videos_of(world, [(YT.ids(1, "s")[0], "短视频")], start=T0 - 10 * DAY)
    plist = videos_of(world, [(v, f"列表视频{i}") for i, v in enumerate(YT.ids(2, "p"))], start=T0 - 20 * DAY)
    world.yt.channel({"videos": [world.yt.entry(v, t) for v, t, _ in vids],
                      "shorts": [world.yt.entry(v, t, shorts=True) for v, t, _ in shorts]})
    world.yt.playlist([world.yt.entry(v, t) for v, t, _ in plist])
    w = world.start()
    other = paused_task(w, world)                          # (another platform's row for the filter)
    assert other.status == "paused"

    w.input.setPlainText(f"{CH_URL}\n{LIST_URL}")
    w._preview_links()                                   # v0.18: explicit refresh for simulated typed text (debounced)
    QApplication.processEvents()
    # (v0.17: two links are counted; each one's label is in the tooltip)
    assert w._preview_full == "识别到 2 个链接：YouTube 2", w._preview_full
    assert "YouTube·主页  " in w.preview.toolTip() and "YouTube·播放列表  " in w.preview.toolTip()
    tasks = paste(world, f"{CH_URL}\n{LIST_URL}")
    ch, pl = sorted(tasks, key=lambda t: t.spec.kind != "profile")
    assert (ch.spec.kind, pl.spec.kind) == ("profile", "collection")
    for t in tasks:
        assert t.status == DONE and t.fail == 0 and not t.incomplete, (t.message, log_text(t))
    assert (ch.ok, pl.ok) == (4, 2), (ch.ok, pl.ok)

    # the files: youtube\<channel>\<date>_<og_id>_<title>.mp4 - the playlist in its owner's folder
    want = sorted(name_of(v, t, ts) for v, t, ts in vids + shorts)
    assert media(world.folder()) == want, media(world.folder())
    assert media(world.folder(LIST_TITLE)) == sorted(name_of(v, t, ts) for v, t, ts in plist)
    assert any("~" in n for n in want) and any("-" in n.split("_")[1] for n in want), want
    for n in want:
        assert YT.probe_streams(world.folder() / n) == ["video:h264", "audio:aac"], n
    assert f"youtube:list:{LIST_ID}" in (world.folder(LIST_TITLE) / ".og_account").read_text("utf-8")
    assert UC in (world.folder() / ".og_account").read_text("utf-8")

    # the task table: 目标, the platform filter, the colour
    assert cell(w, ch, TMOD.COL_TARGET) == CHAN and cell(w, pl, TMOD.COL_TARGET) == LIST_TITLE
    assert cell(w, ch, 0) == "YouTube" and cell(w, ch, 0, Qt.ForegroundRole) == ui_color("youtube")
    labels = [w.filter_platform.itemText(i) for i in range(w.filter_platform.count())]
    w.filter_platform.setCurrentIndex(labels.index("YouTube"))
    QApplication.processEvents()
    shown = {w.proxy.task_at(r).id for r in range(w.proxy.rowCount())}
    assert shown == {ch.id, pl.id}, shown
    w.filter_platform.setCurrentIndex(0)

    # the library: every video under YouTube, also after 重建索引, and 已下载内容 shows them
    lib = w.library
    tokens = {common.og_id(v) for v, _, _ in vids + shorts + plist}

    def indexed() -> set:
        return {lib.row(i)["work_id"] for i in lib.item_ids("youtube")}

    assert indexed() == tokens and not lib.item_ids("bilibili")
    dlg = w._open_library()
    assert dlg is not None and dlg.wait_idle(10)
    assert {r["work_id"] for r in dlg.rows if r["platform"] == "youtube"} == tokens
    youtube_index = dlg.platform.findData("youtube")
    assert youtube_index >= 0
    assert dlg.platform.itemText(youtube_index) == f"YouTube（{len(tokens)}）"
    dlg.platform.setCurrentIndex(youtube_index)
    assert pump(lambda: dlg.wait_idle(1) and {r["platform"] for r in dlg.rows} == {"youtube"}
                and len(dlg.rows) == len(tokens), 20), [(r["platform"], r["work_id"]) for r in dlg.rows]
    dlg.platform.setCurrentIndex(0)
    dlg.rebuild()
    assert pump(lambda: dlg._scan is None, 60) and dlg.wait_idle(10)
    assert indexed() == tokens and {lib.row(i)["platform"] for i in lib.item_ids()} == {"youtube"}
    assert {r["work_id"] for r in dlg.rows if r["platform"] == "youtube"} == tokens
    assert world.gv.gets(), "the streams came from the fake googlevideo"
    assert sorted(extracted(world)) == sorted(v for v, _, _ in vids + shorts + plist), "one extraction per video"
    assert [s["url"] for s in world.yt.specs()] == [ch.spec.url, pl.spec.url], "two worker children"


# ====================================================================== E2
@pytest.fixture()
def fake_bin(og_tmp, monkeypatch):
    """The recycle bin: files are moved into ``og_tmp/bin`` (tests/test_trash.py); returns what was moved."""
    from cozone.core import trash

    bin_dir = og_tmp / "bin"
    bin_dir.mkdir()
    moved: list[str] = []

    def recycle(paths):
        for p in paths:
            os.replace(p, bin_dir / f"{len(moved)}_{os.path.basename(p)}")
            moved.append(p)
        return 0
    monkeypatch.setattr(trash, "_shell_recycle", recycle)
    monkeypatch.setattr(trash, "recycle_guard", lambda path, size=None, _cache=None: None)
    return moved


def test_e2_subscriptions_fetch_only_what_is_new_and_keep_the_pace_across_the_batch(world, fake_bin, monkeypatch):
    v = videos_of(world, [(x, f"频道视频{i}") for i, x in enumerate(YT.ids(4, "c"))], start=T0 - 5 * DAY)
    p = videos_of(world, [(x, f"列表视频{i}") for i, x in enumerate(YT.ids(2, "l"))], start=T0 - 30 * DAY)
    world.yt.channel({"videos": [world.yt.entry(x, t) for x, t, _ in v]})
    world.yt.playlist([world.yt.entry(x, t) for x, t, _ in p])
    w = world.start()
    ch, pl = sorted(paste(world, f"{CH_URL}\n{LIST_URL}"), key=lambda t: t.spec.kind != "profile")
    assert ch.status == pl.status == DONE and (ch.ok, pl.ok) == (4, 2), (ch.message, pl.message)

    # the channel subscribed from the main window (右键「加入订阅」), the playlist from the 订阅 window
    assert w._subscribe_judgement(ch) == (ch.spec.url, "") and w._subscribe_tasks([ch]) == 1
    w._open_subscriptions()
    dlg = w._subs_dlg
    assert dlg.add_links(LIST_URL) == (1, 0, 0), dlg.last_rejected
    dlg.refresh()
    names = {dlg.table.item(r, 10).text(): dlg.table.item(r, 2).text() for r in range(dlg.table.rowCount())}
    assert names == {CH_URL: HANDLE, LIST_URL: LIST_ID}, names            # (@name as the link spells it)
    sub_ch, sub_pl = w.subs.find(CH_URL), w.subs.find(LIST_URL)
    assert sub_ch.ident == "@testchan" and sub_pl.ident == LIST_ID
    dlg.close()

    # one video deleted in the library window (to the bin): recorded as deleted in its folder
    lib_dlg = w._open_library()
    assert lib_dlg.wait_idle(10)
    gone = v[2]
    rows = [r for r in lib_dlg.rows if r["work_id"] == common.og_id(gone[0])]
    assert len(rows) == 1, [r["work_id"] for r in lib_dlg.rows]
    monkeypatch.setattr(lib_dlg, "_confirm", lambda title, text: True)
    assert lib_dlg.delete_selected(rows) and lib_dlg.wait_op(20) and lib_dlg.wait_idle(10)
    assert [os.path.basename(x) for x in fake_bin] == [name_of(*gone)]
    lib_dlg.close()

    # the site changes: a new video on top, a premiere that has not started, a members-only video, v[0] retitled;
    # the playlist gets a new video at its end
    new, up, mem = YT.ids(3, "n")
    world.yt.video(new, "新视频", T0)
    world.yt.video(up, "首映", T0 - DAY // 2)
    world.yt.error(mem, "Join this channel to get access to members-only content like this video, and other "
                        "exclusive perks.")
    world.yt.data["videos"][v[0][0]]["info"]["title"] = "改了标题"
    p_new = YT.ids(1, "m")[0]
    world.yt.video(p_new, "列表新视频", T0 - 40 * DAY)
    entries = [world.yt.entry(new, "新视频"), world.yt.entry(up, "首映", live_status="is_upcoming"),
               world.yt.entry(mem, "会员视频", availability="subscriber_only"), world.yt.entry(v[0][0], "改了标题")]
    world.yt.channel({"videos": entries + [world.yt.entry(x, t) for x, t, _ in v[1:]]})
    world.yt.playlist([world.yt.entry(x, t) for x, t, _ in p] + [world.yt.entry(p_new, "列表新视频")])
    world.yt.data["pace"] = list(BATCH_PACE)
    world.yt.save()
    n0 = len(world.yt.stamps())

    tc, tp = world.update([sub_ch, sub_pl], auto=True)
    assert tc.status == tp.status == DONE and not tc.incomplete and not tp.incomplete, (tc.message, tp.message)
    assert (tc.ok, tp.ok) == (1, 1) and tc.fail == tp.fail == 0, (tc.message, tp.message, log_text(tc))
    assert extracted(world, n0) == [new, p_new], "only the new videos were asked for"
    assert name_of(new, "新视频", T0) in media(world.folder())
    assert name_of(*gone) not in media(world.folder()), "the deleted video did not come back"
    assert not [n for n in media(world.folder()) if "改了标题" in n], "the retitled video was not fetched again"
    assert name_of(p_new, "列表新视频", T0 - 40 * DAY) in media(world.folder(LIST_TITLE)), "the playlist's end"
    # (v0.14 review youtube-8: a members-only record carries its day - asked again after 7 days)
    assert (world.folder() / ".og_ytskip.txt").read_text("utf-8") == f"{mem} members {time.strftime('%Y%m%d')}\n"
    text = log_text(tc)
    assert f"{YE.LATER_TEXTS['upcoming']}：首映" in text and "跳过：匿名无法下载（会员专享）：会员视频" in text, text
    # the pace holds across the batch: the playlist's video comes a pace after the channel's (and when its worker
    # waited for that, its task said why - what the worker really waited, not a guess from the timing)
    (t_new, _), (t_pnew, _) = world.yt.stamps()[n0:]
    assert t_pnew - t_new >= BATCH_PACE[0] - 0.05, (t_new, t_pnew)
    waited = [s for t, s in world.yt.sleeps(world.yt.pid_of(p_new)) if t <= t_pnew]
    said = [m for _, _, m in tp.logs if m.startswith("YouTube 防限流：距上一个 YouTube 视频的请求不到")]
    if waited and waited[0] >= 0.5:
        assert said and said[0].endswith(f"等待 {waited[0]:.0f} 秒后开始"), (said, waited)
    else:
        assert not said, (said, waited)
    # the names: the channel's and the playlist's folders now; the batch's two videos are 「新」 in the library
    assert (w.subs.find(CH_URL).name, w.subs.find(LIST_URL).name) == (CHAN, f"{CHAN} / {LIST_TITLE}")
    assert pump(lambda: w.library.count_new() == 2, 10), w.library.count_new()

    # the next update: the premiere is over (fetched now), the members-only video is not asked again
    world.yt.data["listings"][f"/{HANDLE}/videos"]["pages"][0][1]["live_status"] = None
    world.yt.save()
    n1 = len(world.yt.stamps())
    (tc2,) = world.update([sub_ch], auto=True)
    assert tc2.status == DONE and tc2.ok == 1, (tc2.message, log_text(tc2))
    assert extracted(world, n1) == [up]
    assert (world.folder() / ".og_ytskip.txt").read_text("utf-8") == f"{mem} members {time.strftime('%Y%m%d')}\n"


def paused_task(w, world):
    """A paused B站 task in the table (never started)."""
    from cozone.core.models import TaskSpec
    from cozone.core.task_state import PAUSED, TaskState

    st = TaskState(spec=TaskSpec(url="https://space.bilibili.com/3001", platform="bilibili", kind="profile",
                                 out_dir=str(world.out)))
    st.status = PAUSED
    return w.sched.restore(st)


def new_tasks(w, before: set) -> list:
    return [t for i, t in list(w.sched.tasks.items()) if i not in before]


# ====================================================================== E3
class Lines:
    """Every task line the scheduler reports (``on_change``, from any thread): (task id, status, message)."""

    def __init__(self, sched):
        self.seen: list[tuple[str, str, str]] = []
        self._lock = threading.Lock()
        real = sched.on_change

        def spy(st):
            with self._lock:
                self.seen.append((st.id, st.status, st.message))
            real(st)

        sched.on_change = spy

    def of(self, st) -> list[str]:
        with self._lock:
            return [m for i, _s, m in self.seen if i == st.id]


def test_e3_a_rate_limit_in_a_batch_cools_youtube_down_an_hour_while_bilibili_runs(world):
    a = videos_of(world, [(x, f"视频{i}") for i, x in enumerate(YT.ids(2, "r"))])
    world.yt.channel({"videos": [world.yt.entry(x, t) for x, t, _ in a]}, pages={"videos": [{"error": "bot"}]})
    p = videos_of(world, [(YT.ids(1, "q")[0], "列表视频")], start=T0 - 9 * DAY)
    world.yt.playlist([world.yt.entry(x, t) for x, t, _ in p])
    mid, up = "4001", "B站UP主"
    world.site.bili_up(mid, up, SITES.videos("e3", 1))
    w = world.start()
    lines = Lines(w.sched)
    sub_ch, _ = w.subs.add(CH_URL)
    sub_pl, _ = w.subs.add(LIST_URL)
    sub_b, _ = w.subs.add(f"https://space.bilibili.com/{mid}")

    # the batch: the channel's second page meets the bot check
    before = set(w.sched.tasks)
    assert w.update_subscriptions([sub_ch, sub_pl], auto=True) == (2, 0)
    tc, tp = new_tasks(w, before)
    assert pump(lambda: tc.status == DONE and tp.status == QUEUED and tp.message.startswith("平台限流，等待 "), 90), \
        (tc.status, tc.message, tp.status, tp.message)
    assert tc.incomplete and tc.ok == 2 and tc.fail == 0, (tc.message, log_text(tc))
    assert media(world.folder()) == sorted(name_of(*x) for x in a), "what it saved stays"
    assert CUT_TEXT in [m for _, _, m in tc.logs] and CUT_TEXT in lines.of(tc), lines.of(tc)
    assert not [m for m in lines.of(tc) + [m for _, _, m in tc.logs] if "下载进程等待" in m or "限流等待至" in m]
    mk = common.IncompleteMarker(world.folder()).read()
    assert mk["kind"] == common.INTERRUPTED, mk
    assert mk["reason"].startswith("rate_limited: YouTube 列表获取中断（视频 约第 2 个"), mk
    now = w.sched.clock()
    assert w.sched.cooldown_until["youtube"] == pytest.approx(now + 3600, abs=60)
    wait = int(tp.message.split("等待 ", 1)[1].split(" 秒")[0])
    assert 3500 <= wait <= 3600, tp.message

    # B站 goes on meanwhile; the YouTube update keeps waiting
    (tb,) = world.update([sub_b], auto=True)
    assert tb.status == DONE and tb.ok == 1, (tb.message, log_text(tb))
    assert tp.status == QUEUED and tp.message.startswith("平台限流，等待 "), tp.message
    assert extracted(world) == [x for x, _, _ in a], "nothing of YouTube was asked for during the hour"

    # an hour later the queued update runs
    world.clock.offset += 3601
    assert pump(lambda: tp.status == DONE, 60), (tp.status, tp.message)
    assert tp.ok == 1 and media(world.folder(LIST_TITLE)) == [name_of(*p[0])]

    # a pasted video hit by the bot check: the task line says the hour, and when it retries
    w.s.auto_retry = 2
    bot = "botcheck0E3"
    world.yt.error(bot, CHILD.BOT)
    before = set(w.sched.tasks)
    w.input.setPlainText(WATCH.format(id=bot))
    w._add_tasks()
    (ts,) = new_tasks(w, before)
    assert pump(lambda: ts.retries == 1 and ts.status == QUEUED and ts.proc is None, 60), (ts.status, ts.message)
    want = "平台限流，1 小时后自动重试（1/2）：YouTube 限流（要求验证不是机器人）：1 小时内不再启动 YouTube 的新任务"
    assert ts.message == want and cell(w, ts, TMOD.COL_INFO) == want, ts.message
    texts = [m for _, _, m in ts.logs]
    assert HOUR_TEXT in texts and not [m for m in texts if "下载进程等待" in m or "120 秒" in m], texts
    assert ts.not_before == pytest.approx(w.sched.clock() + 3600, abs=60)
    assert w.sched.cooldown_until["youtube"] == pytest.approx(w.sched.clock() + 3600, abs=60)


# ====================================================================== E4
N_FAIL = ("n challenge solving failed: Some formats may be missing. Ensure you have a supported JavaScript runtime and "
          "challenge solver script distribution installed.")


def test_e4_three_changed_videos_start_the_automatic_kernel_update_once(world):
    from cozone.core.task_state import PLATFORM_FAIL_NOTE, error_class

    vids = YT.ids(3, "u")
    for i, v in enumerate(vids):
        world.yt.video(v, f"坏视频{i}", T0 - i * DAY)
        world.yt.warn(v, [N_FAIL])
    w = world.start()
    w.s.check_updates = True
    calls: list = []
    w.sched.last_update_time = lambda: 0.0
    w.sched.apply_updates = lambda: calls.append(1) or {"yt_dlp": {"status": "updated", "version": "2026.11.1"},
                                                        "error": None}
    before = set(w.sched.tasks)
    w.input.setPlainText("\n".join(WATCH.format(id=v) for v in vids))
    w._add_tasks()
    tasks = new_tasks(w, before)
    assert len(tasks) == 3
    assert pump(lambda: calls and all(t.status == FAILED and t.auto_updated and t.proc is None for t in tasks), 120), \
        [(t.status, t.auto_updated, t.message) for t in tasks]
    assert calls == [1], "the kernel update started once"
    for t in tasks:
        first = [m for _, lv, m in t.logs if lv == "error"][0]
        assert first.splitlines()[0] == YE.CHANGED, t.logs
        assert PLATFORM_FAIL_NOTE in t.message
    assert not list(world.out.rglob("*.mp4")), "nothing of a lower quality was saved"
    assert len({error_class(t.message.split("；")[0]) for t in tasks}) == 1, "one error class"
    assert sorted(extracted(world)) == sorted(vids * 2), "each tried again once after the update"
    assert pump(lambda: "YouTube 的多个任务连续失败" in FW.history(w), 10), FW.history(w)


# ====================================================================== E5
class ForwardProxy:
    """A plain-HTTP forward proxy on 127.0.0.1 (requests' ``GET http://127.0.0.1:…`` form): YouTube's 自定义代理;
    ``hosts`` = what it forwarded to (only this machine)."""

    def __init__(self):
        import http.client
        import urllib.parse
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.hosts: list[str] = []
        me = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                if u.hostname not in ("127.0.0.1", "localhost"):
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                me.hosts.append(f"{u.hostname}:{u.port}")
                c = http.client.HTTPConnection(u.hostname, u.port, timeout=30)
                hdr = {k: v for k, v in self.headers.items()
                       if k.lower() not in ("proxy-connection", "connection", "host", "keep-alive")}
                c.request("GET", u.path + (f"?{u.query}" if u.query else ""), headers=hdr)
                r = c.getresponse()
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() not in ("connection", "transfer-encoding", "keep-alive"):
                        self.send_header(k, v)
                self.end_headers()
                try:
                    while True:
                        chunk = r.read(256 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                except OSError:
                    pass
                c.close()

        class Srv(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        self.httpd = Srv(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_e5_youtube_settings_changed_while_queued_reach_the_next_task_and_the_engine(world, monkeypatch):
    from cozone.gui import settings_dialog as SD

    hi = dict(codecs=("avc1", "vp9"), heights=(1080, 720), audio=("mp4a", "opus"))
    v = [(x, f"高清{i}", T0 - i * DAY) for i, x in enumerate(YT.ids(2, "h"))]
    p = [(x, f"列表高清{i}", T0 - (10 + i) * DAY) for i, x in enumerate(YT.ids(2, "k"))]
    for x, t, ts in v + p:
        world.yt.video(x, t, ts, **hi)
    world.yt.channel({"videos": [world.yt.entry(x, t) for x, t, _ in v]})
    world.yt.playlist([world.yt.entry(x, t) for x, t, _ in p])
    world.yt.data["pace"] = [1.5, 1.6]              # ('safe' would put 1.5 s between two videos of a task)
    world.yt.save()
    proxy = ForwardProxy()
    w = world.start()
    try:
        w._set_paused(True)
        before = set(w.sched.tasks)
        w.input.setPlainText(f"{CH_URL}\n{LIST_URL}")
        w._add_tasks()
        tasks = new_tasks(w, before)
        assert len(tasks) == 2 and all(t.status == QUEUED for t in tasks)
        seen = {}

        def exec_(dlg):
            seen["tab"] = dlg.tabs.tabText(dlg.tabs.currentIndex())
            seen["solver"] = dlg.yt_solver.text()
            dlg.yt_codec.setCurrentIndex(dlg.yt_codec.findData("best"))
            dlg.yt_pace.setCurrentIndex(dlg.yt_pace.findData("fast"))
            dlg._lim["youtube"].setValue(2)
            pol, url = dlg._pxw["youtube"]
            pol.setCurrentIndex(pol.findData("custom"))
            url.setText(proxy.url)
            dlg._qcap["youtube"].setCurrentIndex(dlg._qcap["youtube"].findData(720))
            dlg._save()
            return dlg.result()

        monkeypatch.setattr(SD.SettingsDialog, "exec", exec_)
        w._open_settings_tab("youtube")
        assert seen["tab"] == "YouTube" and seen["solver"] == "YouTube 解题器：deno 2.9.8 · ejs 0.8.0 正常", seen
        assert (w.s.yt_codec, w.s.yt_pace, w.s.limits["youtube"], w.s.quality_cap["youtube"]) == (
            "best", "fast", 2, 720)
        w._set_paused(False)
        assert pump(lambda: all(t.status == DONE for t in tasks), 120), [(t.status, t.message) for t in tasks]
        ch, pl = sorted(tasks, key=lambda t: t.spec.kind != "profile")
        assert pl.started < ch.ended and ch.started < pl.ended, "limits['youtube'] 2: both at once"
        # what reached the worker children ...
        specs = world.yt.specs()
        assert len(specs) == 2
        for s in specs:
            o = s["options"]
            assert (o["yt"], o["max_height"], s["proxy"]) == ({"codec": "best", "pace": "fast"}, 720, proxy.url), s
        # ... and the engine: 画质优先 under the 720 cap, the streams through YouTube's own proxy, the fast pace
        for t in tasks:
            assert "画质：画质优先" in log_text(t), log_text(t)
        itags = {g[6] for g in world.gv.gets()}
        assert itags and itags <= {"136", "247", "140", "251"}, itags
        assert proxy.hosts and set(proxy.hosts) == {f"127.0.0.1:{world.gv.port}"}, proxy.hosts
        # ('fast' = 0.1 s here, 'safe' would be 1.5-1.6 s; v0.14 review known (b): a wait of half a second or more is
        # an info line, a shorter one is never said)
        sleeps = [float(s) for _t, s, _p in (ln.split() for ln in world.yt._lines(world.yt.sleeps_file))]
        assert sleeps and max(sleeps) < 0.5, sleeps
        for t in tasks:
            assert "防限流" not in log_text(t), log_text(t)
    finally:
        proxy.close()


# ====================================================================== E6
def test_e6_the_platform_check_dry_run_of_youtube_writes_nothing(world):
    from cozone.core import health as H
    from cozone.core.probe_urls import PROBE_SINGLE

    vid = PROBE_SINGLE["youtube"].rsplit("=", 1)[1]
    world.yt.video(vid, "Me at the zoo", 1114300000, duration=19)
    w = world.start()
    before = sorted(str(x.relative_to(world.out)) for x in world.out.rglob("*"))
    assert w._start_health_probe(["youtube"])
    assert pump(lambda: not w._health_running() and "youtube" in w.health.latest(), 120), w.health.latest()
    res = w.health.latest()["youtube"]
    assert res.ok and res.kind is None, res
    assert sorted(str(x.relative_to(world.out)) for x in world.out.rglob("*")) == before, "the download folder"
    probe = H.probe_dir()
    assert not [x for x in probe.rglob("*") if x.is_file()], list(probe.rglob("*"))
    assert extracted(world) == [vid] and world.gv.gets() == [], "resolved, nothing fetched"
    (spec,) = world.yt.specs()
    assert spec["options"]["dry_run"] is True and spec["url"] == PROBE_SINGLE["youtube"]
