"""v0.14 end to end, U1-U3: real v0.13.0 data -> v0.14 -> back to v0.13.0 -> v0.14 again, offline, on one %APPDATA% and
one download directory - one user's story, run once per module (``flow``, about a minute) and checked by the tests
below (U3 has two: the forward run itself, and what v0.14's 重建索引 makes of what v0.13 indexed in the BT folder).

v0.13.0's own code (the release commit 64574b0 from git, tests/test_v014_e2e_upgrade_v013.py: its MainWindow
offscreen, its scheduler, its updater and its workers in a child process) and v0.14 (this process: an offscreen
MainWindow (test_v012_e2e_folders.World) -> the real Scheduler -> the real ``--worker`` children ->
``run_worker`` -> the engines -> markers / ledgers / the library) take turns.  Only the outside world is fake: B站 /
微博 / X (tests/test_v012_e2e_sites.py), YouTube's two extractors and a googlevideo on 127.0.0.1 (tests/yt_local.py),
BitTorrent seeders and a tracker on 127.0.0.1 (tests/bt_local.py: the real libtorrent engine, OG_BT_LOOPBACK), a PyPI
on 127.0.0.1 for both updaters, the Recycle Bin and the clock of one file.

* U1 v0.13 makes the data (settings with its own limits / proxy rows / 画质上限 / download dir, subscriptions of
  B站 / X / 微博 / 抖音 (paused), ★ / 标签 / 新, a cut listing marker, works deleted to the Recycle Bin, the daily
  userdata snapshot, a queued, a paused and a failed task, and a yt-dlp overlay its own updater installed from the
  fake PyPI); v0.14 starts on it: no load_errors note, every task / subscription / library entry as v0.13 left it,
  the first automatic batch downloads nothing twice, the new settings at their defaults, the YouTube rows of 并发 /
  网络 / 画质 sane, the overlay without its yt-dlp-ejs offered as an update with its note.
* U2 v0.14 adds what only it knows (a YouTube channel and a playlist subscription with .og_done.txt / .og_ytskip.txt,
  a pasted video, a YouTube task still queued, torrents - finished, paused with two of three files, interrupted by
  退出 in a custom BT folder, queued - with bt\\torrents / state / resume, the BT / YouTube settings, a yt-dlp update
  with its yt-dlp-ejs); v0.13 runs on it: start, the task list, the 订阅 window, links pasted, 继续队列, an update
  batch, 重建索引, 已下载内容, 已删除的作品, 维护 / 清理 and its updater - no crash, the old platforms' data intact, and
  what v0.13 does with each v0.14 thing pinned (``V013_*`` texts; the docs' 「回退到 v0.13 时」).
* U3 v0.14 again: nothing downloaded twice, the torrents resume from their pinned root with their file selection
  (refresh_bt_spec's rule: the state file), the YouTube ledgers still hold, what v0.13 wrote meanwhile taken over.

Skipped when git, the v0.13.0 commit, libtorrent or deno + yt-dlp-ejs is not available here.
"""
from __future__ import annotations

import hashlib
import importlib.metadata as md
import importlib.util
import json
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog

import bt_local as BL
import native_deps
import test_v012_e2e_sites as SITES
import test_v014_e2e_upgrade_v013 as D
import yt_local as YT
from cozone.core import scheduler as S
from cozone.core import settings as SET
from cozone.core import torrent_meta as TM
from cozone.core import updater as U
from cozone.core.scheduler import DONE, FAILED, PAUSED, QUEUED, RUNNING
from cozone.core.settings import Settings, app_dir, subscriptions_file, tasks_file
from cozone.engines import accounts
from cozone.engines import yt_listing as YL
from cozone.engines.base import DELETED_FILE
from cozone.engines.common import INCOMPLETE_FILE, IncompleteMarker, og_id
from cozone.gui import bt_notice
from cozone.gui import main_window as mw
from cozone.gui import mw_input
from cozone.gui import settings_dialog as SD
from test_v012_e2e_folders import World, lib_state, log_text, pump
from tests import qt_helpers
from tests.tools.studio70_legacy_platforms import ROWS as LATER_PLATFORMS

qt_helpers.silence_message_boxes(mw, mw_input, SD)
pytestmark = [native_deps.requires_libtorrent, native_deps.requires_deno_ejs]

MB = 1024 * 1024
# ---- the old platforms
MID_A, UP_A = "61400001", "升级测试UP"              # B站: v0.13's listing of A is cut once (yt-dlp crashes)
MID_B, UP_B = "61400002", "只要视频的UP"            # B站: 「仅视频」 + 720p chosen in v0.13
XH, UID, WB = "upg_fan", "6140000001", "升级微博"
A_URL, B_URL = f"https://space.bilibili.com/{MID_A}", f"https://space.bilibili.com/{MID_B}"
X_URL, WB_URL = f"https://x.com/{XH}", f"https://weibo.com/u/{UID}"
DY_URL = "https://www.douyin.com/user/MS4wLjABAAAAupgrade014"     # (paused: no 抖音 site here)
X_LIKES = f"https://x.com/{XH}/likes"                             # v0.13 refuses the 「喜欢」 tab: its failed task
LIKES_REFUSED = "暂不支持下载 X / Twitter 的「喜欢」列表，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
FULL_SCAN = "上次扫描未完整（被限流或接口中断），本次忽略「只补新内容」做一次完整扫描"
V013_LIMITS = {"bilibili": 2, "x": 1, "weibo": 2}
V013_PROXY = {"weibo": "direct", "instagram": "custom"}
V013_PROXY_URL = "http://127.0.0.1:7890"
# ---- YouTube
YT_CH = "https://www.youtube.com/@og_upgrade"
CH_KEY = "/@og_upgrade"
CH_NAME = "测试频道"                                 # (yt_local's channel: the folder name)
PL_ID = "PLog_upg-0000000000000000000000"
YT_PL = f"https://www.youtube.com/playlist?list={PL_ID}"
PL_TITLE = "升级用的列表"
VIDS, SHORTS, LIVES = YT.ids(3, "v"), YT.ids(1, "s"), YT.ids(1, "l")
MEMBER = YT.ids(1, "m")[0]                          # members-only: recorded in .og_ytskip.txt, never asked again
PL_VIDS = YT.ids(2, "p")
ONE, YT_LATE, YT_NEW = YT.ids(1, "o")[0], YT.ids(1, "q")[0], YT.ids(1, "n")[0]
WATCH = YT.WATCH
# ---- yt-dlp overlays
V013_YTDLP, V013_PIN = "2026.11.2", "0.9.1"        # installed by v0.13 (no yt-dlp-ejs beside it)
V014_YTDLP, EJS = "2026.11.3", "0.8.0"             # installed by v0.14 with its pair
LEGACY_NOTE = f"补装配套的 yt-dlp-ejs（当前的 yt-dlp 需要 {V013_PIN}）"
# ---- what v0.13 says about the v0.14 things (the docs' 「回退到 v0.13 时」)
V013_UNKNOWN = "无法识别的链接，目前支持 Instagram / X / Threads / 微博 / B站 / 抖音 / TikTok / 小红书"
V013_NOT_PLATFORM = "以下链接不属于支持的平台："


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== the outside world
class PyPI:
    """A PyPI on 127.0.0.1 for both updaters: ``/pypi/<project>/json`` (the latest release),
    ``/pypi/<project>/<v>/json`` and the files under ``/files/``."""

    def __init__(self):
        self.routes: dict[str, bytes] = {}
        self.hits: list[str] = []
        me = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                path = self.path.split("?")[0]
                me.hits.append(path)
                body = me.routes.get(path)
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                self.wfile.write(body or b"")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True, name="fake-pypi").start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def source(self) -> dict:
        return {"name": "pypi.org", "json": self.base + "/pypi/{pkg}/json", "files": self.base + "/files/"}

    def offer(self, project: str, version: str, wheel: dict | None, latest: bool = True) -> None:
        entry = []
        if wheel is not None:
            self.routes["/files/" + wheel["filename"]] = wheel["data"]
            entry = [{"filename": wheel["filename"], "packagetype": "bdist_wheel", "yanked": False,
                      "url": self.base + "/files/" + wheel["filename"], "digests": {"sha256": wheel["sha256"]},
                      "size": len(wheel["data"])}]
        doc = json.dumps({"info": {"version": version}, "urls": entry}).encode("utf-8")
        self.routes[f"/pypi/{project}/{version}/json"] = doc
        if latest:
            self.routes[f"/pypi/{project}/json"] = doc

    def stop(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


def _wheel(name: str, files: dict) -> dict:
    """A wheel in memory: ``files`` {archive name: bytes}."""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for n, data in files.items():
            z.writestr(n, data)
    data = buf.getvalue()
    return {"filename": name, "data": data, "sha256": hashlib.sha256(data).hexdigest()}


def _package_files(pkg: str) -> dict:
    src = Path(importlib.util.find_spec(pkg).submodule_search_locations[0])
    return {f"{pkg}/{f.relative_to(src).as_posix()}": f.read_bytes() for f in sorted(src.rglob("*"))
            if f.is_file() and "__pycache__" not in f.parts}


def ytdlp_wheel(version: str, ejs_pin: str) -> dict:
    """A yt-dlp wheel of the installed yt-dlp's code as release ``version``, its METADATA pinning yt-dlp-ejs
    ``ejs_pin`` (as a newer upstream release would)."""
    files = _package_files("yt_dlp")
    vfile = files["yt_dlp/version.py"].decode("utf-8")
    files["yt_dlp/version.py"] = re.sub(r"(?m)^__version__ = .*$", f"__version__ = {version!r}", vfile).encode()
    meta = md.distribution("yt-dlp").read_text("METADATA")
    meta = re.sub(r"(?m)^Version: .*$", f"Version: {version}", meta, count=1)
    meta = re.sub(r"(Requires-Dist: yt-dlp-ejs==)[^;\s]+", r"\g<1>" + ejs_pin, meta)
    files[f"yt_dlp-{version}.dist-info/METADATA"] = meta.encode("utf-8")
    files[f"yt_dlp-{version}.dist-info/RECORD"] = b""
    return _wheel(f"yt_dlp-{version}-py3-none-any.whl", files)


def ejs_wheel(version: str) -> dict:
    files = _package_files("yt_dlp_ejs")
    files[f"yt_dlp_ejs-{version}.dist-info/METADATA"] = md.distribution("yt-dlp-ejs").read_text("METADATA").encode()
    files[f"yt_dlp_ejs-{version}.dist-info/RECORD"] = b""
    return _wheel(f"yt_dlp_ejs-{version}-py3-none-any.whl", files)


class YouTube:
    """The fake YouTube of the v0.14 worker children (``D._youtube``): info dicts whose streams a googlevideo on
    127.0.0.1 serves, the channel's three tabs and a playlist; ``save()`` writes the description they read."""

    def __init__(self, path: Path, log: Path):
        self.path, self.log = path, log
        self.gv = YT.GoogleVideo()
        self.videos: dict = {}
        self.tabs = {"videos": list(VIDS), "streams": list(LIVES), "shorts": list(SHORTS)}
        self.playlist = list(PL_VIDS)
        for i, vid in enumerate(VIDS + LIVES + SHORTS + PL_VIDS + [ONE, YT_LATE, YT_NEW]):
            self.video(vid, 1717000000 - i * 86400)
        self.members = [MEMBER]                             # listed in the videos tab, never extracted

    def video(self, vid: str, ts: int) -> None:
        fm = YT.ladder(self.gv, vid, heights=(360,), codecs=("avc1",), audio=("mp4a",))
        self.videos[vid] = YT.video_info(vid, fm, timestamp=ts, title=f"视频{vid[:3]}")

    def save(self) -> None:
        def tab(name: str) -> dict:
            ids = self.tabs[name]
            ents = [YT.entry(v, f"视频{v[:3]}", shorts=name == "shorts") for v in ids]
            if name == "videos":
                ents += [YT.entry(m, "会员视频", availability="subscriber_only") for m in self.members]
            return {"pages": [ents], "title": f"{CH_NAME} - {name.title()}", "webpage_url": f"{YT_CH}/{name}"}
        listings = {f"{CH_KEY}/{n}": tab(n) for n in self.tabs}
        listings[CH_KEY] = {"tabs": [[n, tab(n)] for n in ("videos", "streams", "shorts")]}
        listings[f"/playlist?list={PL_ID}"] = {"pages": [[YT.entry(v, f"视频{v[:3]}") for v in self.playlist]],
                                              "title": PL_TITLE, "meta": {"id": PL_ID}}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"videos": self.videos, "listings": listings}, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.path)

    def requests(self) -> list:
        """[(what, item, link)] of every extraction / listing page the workers asked for so far."""
        try:
            return [tuple(json.loads(ln)) for ln in self.log.read_text("utf-8").splitlines() if ln.strip()]
        except OSError:
            return []

    def close(self) -> None:
        self.gv.close()


class Swarm:
    """Seeders on 127.0.0.1 (one session per torrent, the production factory) announced on one tracker."""

    def __init__(self, base: Path):
        self.base = base
        self.tracker = BL.MiniTracker()
        self.t: dict[str, dict] = {}

    def add(self, key: str, top: str, files: dict, up_kb: int = 0) -> dict:
        src = self.base / key
        BL.payload(src, files, seed=len(self.t) + 7)
        data = BL.make_torrent(src, top, "v1", piece=256 * 1024, trackers=[self.tracker.url])
        info = TM.read_torrent(data)
        t = {"data": data, "info": info, "src": src, "top": top, "ident": info.ident,
             "magnet": BL.magnet_of(data, trackers=[self.tracker.url]), "seeder": BL.Seeder(data, src, up_kb=up_kb)}
        self.t[key] = t
        return t

    def rate(self, key: str, up_kb: int) -> None:
        self.t[key]["seeder"].session.ses.apply_settings({"upload_rate_limit": int(up_kb) * 1024})

    def close(self) -> None:
        for t in self.t.values():
            t["seeder"].close()
        self.tracker.close()


# ====================================================================== helpers
def snapshot_bytes(paths) -> dict:
    return {str(p): Path(p).read_bytes() for p in paths if Path(p).is_file()}


def tree(folder: Path, dots: bool = True) -> dict:
    """{relative path: sha256[:16]} of every file below ``folder`` (``dots`` False: not the bookkeeping files)."""
    if not folder.is_dir():
        return {}
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()[:16]
            for p in sorted(folder.rglob("*")) if p.is_file() and (dots or not p.name.startswith("."))}


def works(out: Path) -> dict:
    """The media and caption files of the old platforms' author folders (``tree`` without the bookkeeping)."""
    return {f"{d.parent.name}/{d.name}": tree(d, dots=False) for top in ("bilibili", "x", "weibo")
            for d in sorted((out / top).iterdir()) if d.is_dir()}


def saved_subs() -> dict:
    return {d["url"]: d for d in json.loads(subscriptions_file().read_text("utf-8"))}


def saved_tasks() -> list:
    return json.loads(tasks_file().read_text("utf-8"))


def runs(res: dict, op: str) -> list[dict]:
    return [r for r in res["runs"] if r["op"] == op]


def by_url(tasks) -> dict:
    return {t["url"] if isinstance(t, dict) else t.spec.url: t for t in tasks}


def posts_of(state: dict) -> dict:
    """A v0.13 state dump -> work id -> (folder name, ★, 标签, 新, 下载时间), like ``lib_state``."""
    return {p["work_id"]: (Path(p["folder"]).name, p["favorite"], tuple(p["tags"]), p["is_new"], p["added_at"])
            for p in state["posts"]}


def task_of(w, url: str):
    found = [t for t in w.sched.tasks.values() if t.spec.url == url]
    assert found, (url, [t.spec.url for t in w.sched.tasks.values()])
    return found[-1]


def edit_settings(w, mp, tab: str, edit) -> None:
    """设置 on one page: ``edit(dialog)``, then OK (the window's own ``_open_settings_tab``)."""
    def exec_(dlg):
        edit(dlg)
        dlg._save()
        return dlg.result()
    mp.setattr(SD.SettingsDialog, "exec", exec_)
    try:
        w._open_settings_tab(tab)
    finally:
        mp.setattr(SD.SettingsDialog, "exec", _no_exec)


def _no_exec(dlg):
    raise AssertionError("设置 opened without a test's edit")


def configure_loopback_bt(window, **values) -> None:
    """Configure the retained native settings model; the legacy BT page is retired.

    The real scheduler, refresh boundary, worker and transfer remain unchanged.
    """
    for name, value in dict(bt_dht=False, bt_lsd=False, bt_upnp=False, **values).items():
        setattr(window.s, name, value)
    window.s.save()
    window._refresh_queued_specs()


def quit_window(wd: World):
    """退出 (the tray menu's, forced like ``--quit``): the BT workers save their resume point first, then the app's
    exit (``_shutdown``).  Returns the window."""
    w, wd.w = wd.w, None
    for name in ("_subs_dlg", "_lib_dlg"):
        dlg = getattr(w, name, None)
        if dlg is not None:
            dlg.close()
    QApplication.processEvents()
    w.quit_app(force=True)
    for t in (w._save_timer, w._status_timer):
        t.stop()
    if w.library is not None:
        w.library.close()
    return w


def wait_status(st, statuses, timeout: float = 90.0) -> bool:
    return pump(lambda: st.status in statuses, timeout)


def max_got(st, until, timeout: float = 120.0) -> int:
    """Pump until ``until()``; the most payload the task's current attempt reported (``xfer_got``)."""
    most = [0]

    def done() -> bool:
        most[0] = max(most[0], int(st.xfer_got or 0))
        return until()
    assert pump(done, timeout), (st.status, st.message, st.xfer_state, st.xfer_done)
    return max(most[0], int(st.xfer_got or 0))


# ====================================================================== the flow
class Flow:
    """One user's %APPDATA% and download directory through every phase (run once, in order, on first use)."""

    ORDER = ("v013_make", "u1", "v014_only", "v013_back", "u3")

    def __init__(self, root: Path, mp: pytest.MonkeyPatch, v013: Path):
        self.root, self.mp, self.v013 = root, mp, v013
        appdata = root / "appdata"
        appdata.mkdir()
        mp.setenv("APPDATA", str(appdata))
        # Old v0.13 children below write %APPDATA%\OmniGrab: keep the current code on that
        # same sandbox profile for the roundtrip (the real profile split + one-shot
        # migration are covered by test_legacy_data_migration.py).
        from cozone.core import legacy_names
        mp.setattr(legacy_names, "profile_directory", legacy_names.legacy_profile_directory)
        mp.setenv("OG_E2E_LEGACY_PROFILE", "1")
        assert Path(SET.app_dir()).resolve().is_relative_to(appdata.resolve()), SET.app_dir()
        self.appdata = appdata
        self.wd = World(root, Path(SET.app_dir()), mp)
        original_settings = self.wd.settings

        def scoped_settings(restore_tasks=False):
            loaded = Settings.load()
            result = original_settings(restore_tasks)
            # The historical fixture removes pacing only for platforms it owns.
            # Preserve later platforms' loaded defaults for the strict projection.
            for key in LATER_PLATFORMS:
                if key in loaded.sleep:
                    result.sleep[key] = loaded.sleep[key]
            return result

        mp.setattr(self.wd, "settings", scoped_settings)
        mp.setattr(S, "worker_command", lambda: (D.worker_command(SITES.ROOT), None))
        self.pypi = PyPI()
        mp.setattr(U, "SOURCES", [self.pypi.source()])
        for name, value in (("_bundled_cache", {}), ("_latest_cache", {}), ("_preferred_source", None),
                            ("_proxies", lambda: None), ("TIMEOUT", 10)):
            mp.setattr(U, name, value)
        mp.setenv("NO_PROXY", "127.0.0.1,localhost")
        mp.setattr(bt_notice.BtNoticeDialog, "exec", lambda dlg: setattr(dlg, "choice", bt_notice.GO) or 1)
        mp.setattr(SD.SettingsDialog, "exec", _no_exec)
        from cozone.core import autostart

        mp.setattr(autostart, "set_enabled", lambda on: True)
        self.yt = YouTube(root / "youtube.json", root / "yt_requests.log")
        self.yt.save()
        mp.setenv(D.YT_ENV, str(self.yt.path))
        mp.setenv(D.YT_LOG_ENV, str(self.yt.log))
        self.swarm: Swarm | None = None
        self.custom_bt = root / "我的种子"
        self.done: list[str] = []
        self.failed: BaseException | None = None
        self.o: dict = {}                                  # what each phase saw

    @property
    def out(self) -> Path:
        return self.wd.out

    def ensure(self, phase: str) -> None:
        from cozone.core.bt_policy import override_bt_enabled

        override_bt_enabled(True)  # This historical flow exercises actual loopback native transfers.
        for name in self.ORDER[:self.ORDER.index(phase) + 1]:
            if name in self.done:
                continue
            if self.failed is not None:
                raise RuntimeError(f"an earlier phase failed: {self.failed!r}") from self.failed
            try:
                getattr(self, "phase_" + name)()
            except BaseException as e:
                self.failed = e
                if self.wd.w is not None:
                    self.wd.stop()
                raise
            self.done.append(name)

    def close(self) -> None:
        if self.wd.w is not None:
            self.wd.stop()
        U._install_finder({})
        self.yt.close()
        self.pypi.stop()
        if self.swarm is not None:
            self.swarm.close()

    # ---------------------------------------------------------------- v0.13 runs
    def run_v013(self, steps: list, tag: str, settings: dict | None = None) -> dict:
        env = dict(os.environ, APPDATA=str(self.appdata), OG_TEST_HOME=str(self.appdata))   # (make_child_env's)
        res = D.run_v013(self.v013, env, self.wd.site, self.wd.netlog, {"settings": settings, "steps": steps},
                         self.root / tag)
        assert not res["error"], res["error"]
        assert res["version"] == "0.13.0" and res["registry"] == []
        self.wd.site.data = json.loads(self.wd.site.path.read_text("utf-8"))
        return res

    def _scope_legacy_task_producer(self, window):
        # This Flow's current-side app stands for v014, before the optional v0.21 history existed.
        # Keep the original reader and all old assertions; capture the actual current snapshot before
        # projecting only the strictly validated extension out of this historical producer's data.
        from tests.tools.v021_legacy_task_producer import install_legacy_task_snapshot

        self._v021_producer_epoch = getattr(self, '_v021_producer_epoch', 0) + 1
        base = Path(os.environ.get('OG_V020_E2E_EVIDENCE_DIR', str(self.root))) / 'v014-task-producer'
        base.mkdir(parents=True, exist_ok=True)
        install_legacy_task_snapshot(window.sched, base / f'{self._v021_producer_epoch:03d}')

    def start(self, restore_tasks: bool = True):
        accounts._reset_for_tests()
        self.wd._pushed = 0
        w = self.wd.start(restore_tasks=restore_tasks)
        self._scope_legacy_task_producer(w)
        return w

    # ---------------------------------------------------------------- U1: v0.13 makes the data
    def phase_v013_make(self) -> None:
        site, o = self.wd.site, {}
        o["vids_a"] = site.bili_up(MID_A, UP_A, SITES.videos("a14", 4))["videos"]
        o["vids_b"] = site.bili_up(MID_B, UP_B, SITES.videos("b14", 2))["videos"]
        o["tweets"] = site.x_user(XH, "升级X", SITES.tweets(3))["tweets"]
        o["weibo"] = site.weibo_user(UID, WB, SITES.weibo_posts(2))["posts"]
        o["newer_a"] = SITES.videos("a14", 2, start=4)        # yt-dlp breaks at the older one of these in v0.13
        later = json.loads(json.dumps(site.data))
        later["bilibili"]["ups"][MID_A]["videos"] = o["newer_a"] + later["bilibili"]["ups"][MID_A]["videos"]
        later["bilibili"]["crash"] = {o["newer_a"][1]["bvid"]: "yt-dlp 内部错误（v0.13）"}
        o["star"], o["seen"] = o["vids_a"][0]["bvid"], o["vids_a"][1]["bvid"]
        o["tagged"], o["gone_tweet"] = o["tweets"][0]["id"], o["tweets"][-1]["id"]
        o["gone_video"] = o["vids_a"][-1]["bvid"]
        o["single"] = f"https://www.bilibili.com/video/{o['vids_b'][0]['bvid']}"
        # the fake PyPI: gallery-dl as it is, a newer yt-dlp (its pin is not the bundled yt-dlp-ejs)
        self.pypi.offer("gallery-dl", md.version("gallery-dl"), _wheel(
            f"gallery_dl-{md.version('gallery-dl')}-py3-none-any.whl", {"gallery_dl/__init__.py": b""}))
        self.pypi.offer("yt-dlp", V013_YTDLP, ytdlp_wheel(V013_YTDLP, V013_PIN))
        settings = {"out_dir": str(self.out), "restore_tasks": True, "check_updates": False, "auto_retry": 0,
                    "captions": True, "stop_on_existing": 3, "sub_auto_hours": 0, "tray_notify": True,
                    "min_free_gb": 0.0, "limits": dict(Settings().limits, **V013_LIMITS),
                    "proxy_policy": dict(Settings().proxy_policy, **V013_PROXY),
                    "proxy_custom": dict(Settings().proxy_custom, instagram=V013_PROXY_URL),
                    "quality_cap": dict(Settings().quality_cap, bilibili=1080, x=720), "max_file_mb": 900}
        settings = {k: (dict(v) if isinstance(v, dict) else v) for k, v in settings.items()}
        for k in ("limits", "proxy_policy", "proxy_custom", "quality_cap"):    # (v0.13 has 8 platforms)
            settings[k].pop("youtube", None)
            settings[k].pop("bt", None)
            for platform in LATER_PLATFORMS:
                settings[k].pop(platform, None)
        o["settings"] = settings
        steps = [{"op": "add", "url": u} for u in (A_URL, B_URL, X_URL, WB_URL, DY_URL)]
        steps += [{"op": "sub_pause", "urls": [DY_URL]},
                  {"op": "override", "urls": [B_URL], "images": False, "videos": True, "max_height": 720},
                  {"op": "update", "all": True},
                  {"op": "site", "data": later},
                  {"op": "update", "urls": [A_URL]},
                  {"op": "star", "work_ids": [o["star"]]},
                  {"op": "tag", "work_ids": [o["tagged"]], "tag": "旧版标签"},
                  {"op": "seen", "work_ids": [o["seen"]]},
                  {"op": "delete", "work_ids": [o["gone_video"], o["gone_tweet"]]},
                  {"op": "daily"},
                  {"op": "updater", "pypi": self.pypi.base, "check": True, "apply": True},
                  {"op": "paste", "urls": [X_LIKES]},                        # refused: FAILED
                  {"op": "queue", "paused": True},
                  {"op": "paste", "urls": [o["single"], X_URL], "settle": False},
                  {"op": "pause", "urls": [X_URL], "settle": False},
                  {"op": "tasks_view"},
                  {"op": "state"}]
        o["res"] = self.run_v013(steps, "v013_make", settings)
        o["state"] = o["res"]["states"][-1]
        self.o["v013"] = o

    # ---------------------------------------------------------------- U1: v0.14 takes over
    def phase_u1(self) -> None:
        out, o13 = self.out, self.o["v013"]
        u: dict = {}
        site = self.wd.site
        site.data["bilibili"]["crash"] = {}
        site.save()
        up_a = out / "bilibili" / UP_A
        u["keep"] = snapshot_bytes([up_a / DELETED_FILE, out / "x" / XH / DELETED_FILE, subscriptions_file(),
                                    *(app_dir() / "userdata").glob("*.json"), U.extractors_dir() / "current.json",
                                    U.extractors_dir() / "last_check.json"])
        u["marker_a"] = IncompleteMarker(up_a).read()
        u["files_before"] = works(out)
        loaded = Settings.load()
        u["load_errors"] = list(loaded.load_errors)
        u["settings"] = loaded
        w = self.start()
        u["notices_at_start"] = list(w.notices.history_lines())
        u["lib_before"] = lib_state(w.library)
        import dataclasses

        u["subs"] = [dict(dataclasses.asdict(s), key=s.key) for s in w.subs.items]
        u["restored"] = {t.spec.url: (t.status, t.message, t.priority) for t in w.sched.tasks.values()
                         if t.unfinished or t.status == FAILED}
        u["paused_at_start"] = bool(w.sched.paused)
        u["subs_json_at_start"] = subscriptions_file().read_bytes()
        # 继续队列, then 继续 on the paused one: the v0.13 tasks run in v0.14
        w._set_paused(False)
        single = task_of(w, o13["single"])
        x_task = task_of(w, X_URL)
        assert w.sched.resume(x_task.id)
        self.wd.wait([single, x_task], 90)
        u["single"], u["x_task"] = (single.status, single.ok, single.skip, single.message), \
            (x_task.status, x_task.ok, x_task.message)
        # the first automatic batch
        u["batch"] = by_url(self.wd.update(list(w.subs.items), timeout=180))
        u["lib_after"] = lib_state(w.library)
        u["files_after"] = works(out)
        u["deleted_after"] = snapshot_bytes([up_a / DELETED_FILE, out / "x" / XH / DELETED_FILE])
        # 设置: the YouTube rows of 并发 / 网络 / 画质 as the dialog shows them (on settings.json as it is: the test's
        # window runs with 请求间隔 0)
        sd = SD.SettingsDialog(Settings.load(), w)
        try:
            u["yt_rows"] = {"plat": [sd.plat.item(i, 0).text() for i in range(sd.plat.rowCount())],
                            "limit": sd._lim["youtube"].value(), "sleep": sd._slp["youtube"].value(),
                            "proxy": (sd._pxw["youtube"][0].currentData(), sd._pxw["youtube"][0].currentText(),
                                      sd._pxw["youtube"][1].text()),
                            "quality": (sd._qcap["youtube"].currentData(), sd._qcap["youtube"].currentText()),
                            "px_rows": [sd.px.item(i, 0).text() for i in range(sd.px.rowCount())],
                            "q_rows": [sd.quality_table.item(i, 0).text() for i in range(sd.quality_table.rowCount())],
                            "old": {p: (sd._lim[p].value(), sd._pxw[p][0].currentData(), sd._qcap[p].currentData())
                                    for p in ("bilibili", "x", "weibo", "instagram")}}
        finally:
            sd.deleteLater()
        # the update check of the start (the 24 h cache v0.13 left: no request) and what the window does with it
        got: list = []
        hits = len(self.pypi.hits)
        th = U.start_background_check(got.append)
        th.join(60)
        u["update_info"] = got[0] if got else None
        u["active"] = U.active_versions()
        u["pypi_new_hits"] = self.pypi.hits[hits:]
        if got:
            w._on_update_info(got[0])
            QApplication.processEvents()
        u["status_after_update"] = w.statusBar().currentMessage()
        u["notices_after_update"] = list(w.notices.history_lines())
        dlg = w._open_library()                                 # 已下载内容 → 整理 → 已删除的作品
        assert dlg is not None and dlg.wait_idle(20)
        dd = dlg.open_deleted()
        try:
            u["deleted_window"] = sorted((Path(r["folder"]).name, tuple(r["names"])) for r in dd.records)
        finally:
            dd.close()
        u["accounts"] = {up: accounts.folder_keys(out / "bilibili" / up) for up in (UP_A, UP_B)}
        u["x_marker"] = IncompleteMarker(out / "x" / XH).read()
        from cozone.core import userdata

        u["newest"] = userdata.newest()
        self.wd.stop()
        u["keep_after"] = snapshot_bytes(u["keep"])
        u["tasks_json"] = saved_tasks()
        self.o["u1"] = u

    # ---------------------------------------------------------------- U2: v0.14-only state
    def phase_v014_only(self) -> None:
        mp = self.mp
        v: dict = {}
        # a yt-dlp update with its pair (the latest release pins the bundled yt-dlp-ejs again)
        self.pypi.offer("yt-dlp", V014_YTDLP, ytdlp_wheel(V014_YTDLP, EJS))
        self.pypi.offer("yt-dlp-ejs", EJS, ejs_wheel(EJS), latest=False)
        info = U.check()
        v["check"] = info
        v["apply"] = U.apply_updates(None, info)
        U._install_finder({})                                  # (this test process keeps its bundled yt-dlp)
        v["record"] = U._read_record()
        # the torrents
        self.swarm = sw = Swarm(self.root / "seed")
        t1 = sw.add("t1", "完成的种子", {"完成的种子/正片.mp4": 1 * MB, "完成的种子/封面.jpg": 64 * 1024,
                                    "完成的种子/附件/sample.part": 32 * 1024})
        t2 = sw.add("t2", "选了文件的种子", {f"选了文件的种子/第{i}集.mkv": 4 * MB for i in (1, 2, 3)}, up_kb=1024)
        t3 = sw.add("t3", "换了目录的种子.bin", {"换了目录的种子.bin": 8 * MB}, up_kb=1024)
        t4 = sw.add("t4", "没开始的种子.bin", {"没开始的种子.bin": 1 * MB})
        w = self.start()
        # The legacy BT page was retired; seed its retained model through the
        # fixture, while YouTube still uses its real settings page.
        configure_loopback_bt(w, bt_up_kb=512)
        def bt_yt(dlg):
            dlg.yt_codec.setCurrentIndex(dlg.yt_codec.findData("best"))
            dlg.yt_pace.setCurrentIndex(dlg.yt_pace.findData("fast"))
        edit_settings(w, mp, "youtube", bt_yt)
        assert (w.s.bt_dht, w.s.bt_up_kb, w.s.yt_codec, w.s.yt_pace) == (False, 512, "best", "fast")
        # YouTube: a channel and a playlist subscribed, a pasted video
        ch, created = w.subs.add(YT_CH)
        pl, created2 = w.subs.add(YT_PL)
        assert created and created2, (ch, pl)
        v["yt_batch"] = by_url(self.wd.update([ch, pl], timeout=180))
        w.input.setPlainText(WATCH.format(id=ONE))
        w._add_tasks()
        one = task_of(w, WATCH.format(id=ONE))
        self.wd.wait([one], 90)
        v["yt_one"] = (one.status, one.ok, one.message)
        v["yt_star"] = og_id(VIDS[0])
        lib = w.library
        star_ids = [i for i in lib.item_ids() if lib.row(i)["work_id"] == v["yt_star"]]
        assert star_ids, sorted(lib.row(i)["work_id"] for i in lib.item_ids())
        lib.set_favorite(star_ids)
        # T1: a magnet that finishes in <下载目录>\bt
        w.input.setPlainText(t1["magnet"])
        w._add_tasks()
        st1 = w.sched.tasks[list(w.sched.tasks)[-1]]
        assert st1.spec.platform == "bt", st1.spec
        v["t1_url"] = st1.spec.url
        assert wait_status(st1, (DONE, FAILED), 90), (st1.status, st1.message)
        v["t1"] = (st1.status, st1.message, st1.folder)
        # T2: a .torrent opened (更多 → 打开种子文件…), two of its three files, paused halfway
        tfile = self.root / "选了文件的种子.torrent"
        tfile.write_bytes(t2["data"])
        mp.setattr(QFileDialog, "getOpenFileNames", staticmethod(lambda *a, **k: ([str(tfile)], "")))
        assert w._open_torrent_files() == 1
        # The old modal picker hook was retired. Supply the same explicit
        # selection at the prepared-spec boundary before the real admission.
        admit = w.sched.admit
        def selected_admit(spec, **kwargs):
            assert spec.platform == "bt" and TM.magnet_ident(spec.url) == t2["ident"]
            spec.options.bt["files"] = [0, 2]
            return admit(spec, **kwargs)
        with pytest.MonkeyPatch.context() as selection:
            selection.setattr(w.sched, "admit", selected_admit)
            w._add_tasks()
        st2 = [t for t in w.sched.tasks.values() if t.spec.platform == "bt" and t.spec.url != v["t1_url"]][-1]
        v["t2_url"] = st2.spec.url
        assert pump(lambda: st2.status == RUNNING and st2.xfer_done >= 2 * MB, 90), (st2.status, st2.message)
        assert w.sched.pause(st2.id)
        assert wait_status(st2, (PAUSED,), 30), (st2.status, st2.message)
        v["t2"] = (st2.status, st2.message, dict(st2.xfer), dict(st2.spec.options.bt or {}))
        # 设置: a BT folder of its own from now on
        configure_loopback_bt(w, bt_dir=str(self.custom_bt))
        assert w.s.bt_root() == str(self.custom_bt)
        # T3: a magnet downloading into the new folder when the user quits; T4 and a YouTube video still queued
        w.input.setPlainText(t3["magnet"])
        w._add_tasks()
        st3 = w.sched.tasks[list(w.sched.tasks)[-1]]
        v["t3_url"] = st3.spec.url
        assert pump(lambda: st3.status == RUNNING and st3.xfer_done >= 2 * MB, 90), (st3.status, st3.message)
        w._set_paused(True)
        w.input.setPlainText(t4["magnet"] + "\n" + WATCH.format(id=YT_LATE))
        w._add_tasks()
        st4 = [t for t in w.sched.tasks.values() if t.spec.platform == "bt"][-1]
        v["t4_url"] = st4.spec.url
        late = task_of(w, WATCH.format(id=YT_LATE))
        v["queued"] = (st4.status, late.status)
        v["lib"] = lib_state(w.library)
        v["t3_before_exit"] = (st3.status, st3.xfer_done)
        t0 = time.monotonic()
        v["exit_saved"] = bool(getattr(quit_window(self.wd), "_exit_saved", False))
        v["exit_seconds"] = time.monotonic() - t0
        v["t3"] = (st3.status, st3.message, dict(st3.xfer))
        v["tasks_json"] = saved_tasks()
        v["settings_json"] = json.loads((app_dir() / "settings.json").read_text("utf-8"))
        v["subs_json"] = saved_subs()
        v["idents"] = {k: t["ident"] for k, t in sw.t.items()}
        v["states"] = {k: TM.load_state(t["ident"]) for k, t in sw.t.items()}
        ch_dir = self.out / "youtube" / CH_NAME
        v["ledgers"] = {n: (ch_dir / n).read_text("utf-8") for n in (YL.DONE_FILE, YL.SKIP_FILE)}
        v["pl_ledger"] = (ch_dir / PL_TITLE / YL.DONE_FILE).is_file()
        self.o["v014"] = v

    # ---------------------------------------------------------------- U2: v0.13 on it
    def phase_v013_back(self) -> None:
        out, v = self.out, self.o["v014"]
        b: dict = {}
        sw = self.swarm
        # a part file inside the finished torrent, untouched for more than 7 days (清理's age)
        part = out / "bt" / "完成的种子" / "附件" / "sample.part"
        old = time.time() - 8 * 86400
        os.utime(part, (old, old))
        b["part"] = str(part)
        b["keep"] = snapshot_bytes([*(app_dir() / "bt").rglob("*")])
        b["bt_tree"] = tree(out / "bt")
        b["custom_tree"] = tree(self.custom_bt)
        b["yt_tree"] = tree(out / "youtube")
        b["ext_before"] = sorted(p.name for p in U.extractors_dir().iterdir())
        b["lib_before"] = v["lib"]
        # meanwhile on the sites: A posts two videos (yt-dlp breaks at the older), X a tweet; YouTube a video
        site = self.wd.site
        b["new_a"] = SITES.videos("a14", 2, start=6)
        ups = site.data["bilibili"]["ups"]
        ups[MID_A]["videos"] = b["new_a"] + ups[MID_A]["videos"]
        site.data["bilibili"]["crash"] = {b["new_a"][1]["bvid"]: "yt-dlp 内部错误（回退到 v0.13）"}
        (b["new_tweet"],) = SITES.tweets(1, start=3)
        site.data["x"]["users"][XH]["tweets"] = [b["new_tweet"]] + site.data["x"]["users"][XH]["tweets"]
        site.save()
        self.yt.tabs["videos"] = [YT_NEW] + self.yt.tabs["videos"]
        self.yt.save()
        b["yt_requests"] = len(self.yt.requests())
        new_magnet = BL.magnet_of(sw.t["t4"]["data"], name=False)
        steps = [{"op": "state"}, {"op": "tasks_view"},
                 {"op": "settings", "keys": ["out_dir", "limits", "sleep", "proxy_policy", "proxy_custom",
                                             "quality_cap", "max_file_mb", "restore_tasks"]},
                 {"op": "updater"},
                 {"op": "subs_window"},
                 {"op": "paste", "urls": [WATCH.format(id=YT_NEW), YT_CH, new_magnet], "settle": False},
                 {"op": "queue", "paused": False},
                 {"op": "wait", "urls": [v["t3_url"], v["t4_url"], WATCH.format(id=YT_LATE)]},
                 {"op": "update", "all": True},
                 {"op": "rebuild"}, {"op": "library"}, {"op": "deleted"}, {"op": "maintenance"}, {"op": "cleanup"},
                 {"op": "updater", "prune": True},
                 {"op": "tasks_view"}, {"op": "state"}]
        b["res"] = self.run_v013(steps, "v013_back")
        b["tasks_json"] = saved_tasks()
        b["settings_json"] = json.loads((app_dir() / "settings.json").read_text("utf-8"))
        b["subs_json"] = saved_subs()
        b["keep_after"] = snapshot_bytes(b["keep"])
        b["bt_tree_after"] = tree(out / "bt")
        b["custom_tree_after"] = tree(self.custom_bt)
        b["yt_tree_after"] = tree(out / "youtube")
        b["ext_after"] = sorted(p.name for p in U.extractors_dir().iterdir())
        b["yt_requests_after"] = len(self.yt.requests())
        b["marker_a"] = IncompleteMarker(out / "bilibili" / UP_A).read()
        b["archive"] = [json.loads(ln) for ln in (app_dir() / "tasks_archive.jsonl").read_text("utf-8").splitlines()
                        if ln.strip()]
        self.o["v013_back"] = b

    # ---------------------------------------------------------------- U3: v0.14 again
    def phase_u3(self) -> None:
        out, v = self.out, self.o["v014"]
        sw = self.swarm
        f: dict = {}
        site = self.wd.site
        site.data["bilibili"]["crash"] = {}
        site.save()
        loaded = Settings.load()
        f["load_errors"] = list(loaded.load_errors)
        f["settings"] = loaded
        n_yt = len(self.yt.requests())
        w = self.start()
        f["lib_at_start"] = lib_state(w.library)
        f["platforms_at_start"] = list(w.library.platforms())
        f["restored"] = {t.spec.url: (t.status, t.message) for t in w.sched.tasks.values()}
        f["specs"] = {t.spec.url: (t.spec.out_dir, dict(t.spec.options.bt or {})) for t in w.sched.tasks.values()
                      if t.spec.platform == "bt"}
        f["paused_at_start"] = bool(w.sched.paused)
        configure_loopback_bt(w)  # The rollback lost the BT settings: set the loopback policy again.
        for k in ("t2", "t3", "t4"):
            sw.rate(k, 0)
        st2, st3, st4 = task_of(w, v["t2_url"]), task_of(w, v["t3_url"]), task_of(w, v["t4_url"])
        assert w.sched.resume(st2.id), (st2.status, st2.message)
        f["t2_got"] = max_got(st2, lambda: st2.status in (DONE, FAILED))
        f["t2"] = (st2.status, st2.message, st2.folder, st2.spec.out_dir, dict(st2.spec.options.bt or {}))
        w.sched.retry(st3.id)
        f["t3_got"] = max_got(st3, lambda: st3.status in (DONE, FAILED))
        f["t3"] = (st3.status, st3.message, st3.folder, st3.spec.out_dir)
        w.sched.retry(st4.id)
        assert wait_status(st4, (DONE, FAILED), 90), (st4.status, st4.message)
        f["t4"] = (st4.status, st4.message, st4.folder, st4.spec.out_dir)
        late = task_of(w, WATCH.format(id=YT_LATE))
        w.sched.retry(late.id)
        self.wd.wait([late], 90)
        f["yt_late"] = (late.status, late.ok, late.message)
        n_batch = len(self.yt.requests())
        f["works_before"] = works(out)
        f["yt_before"] = tree(out / "youtube", dots=False)
        f["batch"] = by_url(self.wd.update(list(w.subs.items), timeout=240))
        f["works_after"] = works(out)
        f["yt_after"] = tree(out / "youtube", dots=False)
        f["yt_batch_requests"] = self.yt.requests()[n_batch:]
        f["yt_requests_since_start"] = self.yt.requests()[n_yt:]
        f["lib_after"] = lib_state(w.library)
        f["platforms_after"] = list(w.library.platforms())
        # 已下载内容 → 重建索引 in v0.14 (v0.13's 重建索引 indexed <下载目录>\bt)
        dlg = w._open_library()
        assert dlg is not None and dlg.wait_idle(20)
        f["lib_combo_before"] = [dlg.platform.itemText(i) for i in range(dlg.platform.count())]
        f["lib_combo_data_before"] = [(dlg.platform.itemData(i), dlg.platform.itemText(i))
                                      for i in range(dlg.platform.count())]
        f["bt_work_ids_before"] = sorted(w.library.row(i)["work_id"] for i in w.library.item_ids("bt"))
        dlg.rebuild()
        assert pump(lambda: dlg._scan is None, 120)
        dlg.wait_idle(20)
        self.wd.settle_index()
        f["rebuild_hint"] = dlg.hint.text()
        f["lib_combo_after"] = [dlg.platform.itemText(i) for i in range(dlg.platform.count())]
        f["lib_combo_data_after"] = [(dlg.platform.itemData(i), dlg.platform.itemText(i))
                                     for i in range(dlg.platform.count())]
        f["platforms_rebuilt"] = list(w.library.platforms())
        f["bt_rows"] = sorted(w.library.row(i)["work_id"] for i in w.library.item_ids("bt"))
        f["lib_rebuilt"] = lib_state(w.library)
        got: list = []
        th = U.start_background_check(got.append)
        th.join(60)
        f["update_info"] = got[0] if got else None
        f["active"] = U.active_versions()
        self.wd.stop()
        self.o["u3"] = f


@pytest.fixture(scope="module")
def flow(app):
    base = Path(tempfile.gettempdir()) / "og-upgrade"
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="pytest_", dir=base))
    src = D.v013_source(root / "v013")
    if src is None:
        shutil.rmtree(root, ignore_errors=True)
        pytest.skip(f"v0.13.0 (git commit {D.V013_COMMIT[:7]}) is not available here")
    mp = pytest.MonkeyPatch()
    accounts._reset_for_tests()
    f = Flow(root, mp, src)
    try:
        yield f
    finally:
        if os.environ.get("OG_UPG_DUMP"):
            Path(os.environ["OG_UPG_DUMP"]).write_text(json.dumps(f.o, ensure_ascii=False, indent=1, default=str),
                                                       "utf-8")
        try:
            f.close()
        finally:
            mp.undo()
            accounts._reset_for_tests()
            assert SITES.refused(f.wd.netlog) == [], "a worker child tried to reach the network"
            shutil.rmtree(root, ignore_errors=True)


# ====================================================================== U1
def test_u1_upgrade_from_real_v013_data(flow):
    flow.ensure("u1")
    o13, u, out = flow.o["v013"], flow.o["u1"], flow.out
    res = o13["res"]
    # ---- what v0.13 left (its own formats)
    first = by_url(runs(res, "update")[0]["tasks"])
    assert set(first) == {A_URL, B_URL, X_URL, WB_URL}, "(the paused 抖音 subscription does not run)"
    assert [(first[x]["status"], first[x]["ok"]) for x in (A_URL, B_URL, X_URL, WB_URL)] == \
        [(DONE, 4), (DONE, 2), (DONE, 3), (DONE, 2)], first
    (cut,) = runs(res, "update")[1]["tasks"]
    assert (cut["status"], cut["ok"]) == (DONE, 1) and "yt-dlp 内部错误" in cut["message"], cut
    assert u["marker_a"].get("kind") == "interrupted", u["marker_a"]
    (upd,) = runs(res, "updater")
    assert upd["apply"]["yt_dlp"]["status"] == "updated", upd["apply"]
    assert upd["record"]["yt_dlp"]["dir"] == f"yt_dlp-{V013_YTDLP}" and "ejs" not in upd["record"]["yt_dlp"]
    assert upd["check"]["yt_dlp"]["update_available"] and not upd["check"]["error"], upd["check"]
    pasted = by_url(runs(res, "paste")[0]["tasks"])
    assert pasted[X_LIKES]["status"] == FAILED and LIKES_REFUSED in pasted[X_LIKES]["message"], pasted
    v13_tasks = by_url(o13["state"]["tasks"])
    assert (v13_tasks[o13["single"]]["status"], v13_tasks[X_URL]["status"]) == (QUEUED, PAUSED)
    assert (out / "bilibili" / UP_A / DELETED_FILE).is_file() and (out / "x" / XH / DELETED_FILE).is_file()
    assert list((app_dir() / "userdata").glob("userdata-*.json")), "v0.13's daily snapshot"
    # ---- v0.14 reads v0.13's settings.json without a note; its own values, the new keys at their defaults
    s = u["settings"]
    assert u["load_errors"] == [], u["load_errors"]
    assert not any("设置文件有误" in x for x in u["notices_at_start"]), u["notices_at_start"]
    assert s.out_dir == str(out) and {k: s.limits[k] for k in V013_LIMITS} == V013_LIMITS
    assert {k: s.proxy_policy[k] for k in V013_PROXY} == V013_PROXY and s.proxy_custom["instagram"] == V013_PROXY_URL
    assert (s.quality_cap["bilibili"], s.quality_cap["x"], s.max_file_mb) == (1080, 720, 900)
    assert (s.limits["youtube"], s.limits["bt"], s.sleep["youtube"]) == (1, 2, 1.0)
    assert (s.proxy_policy["youtube"], s.proxy_custom["youtube"], s.quality_cap.get("youtube", 0)) == ("global", "", 0)
    defaults = Settings()
    for k in [f.name for f in Settings.__dataclass_fields__.values() if f.name.startswith(("bt_", "yt_"))]:
        assert getattr(s, k) == getattr(defaults, k), k
    assert s.bt_root() == str(out / "bt") and "youtube" in s.cookies
    # ---- the 设置 rows of YouTube
    yt = u["yt_rows"]
    from cozone.core import platforms as PF        # (v0.17: the rows of the platforms added since follow YouTube's)

    new = [PF.label(k) for k in PF.ADDED]
    assert yt["plat"][8:] == yt["px_rows"][8:] == yt["q_rows"][8:] == ["YouTube"] + new
    assert len(yt["plat"]) == 9 + len(new)
    assert (yt["limit"], yt["sleep"], yt["proxy"], yt["quality"]) == (1, 1.0, ("global", "跟随全局", ""), (0, "原画"))
    assert yt["old"]["bilibili"] == (2, "global", 1080) and yt["old"]["weibo"] == (2, "direct", 0)
    assert yt["old"]["x"] == (1, "global", 720) and yt["old"]["instagram"][1] == "custom"
    # ---- every task, subscription and library entry as v0.13 left them
    v13_subs = {d["url"]: d for d in o13["state"]["subs"]}
    now_subs = {d["url"]: d for d in u["subs"]}
    assert list(now_subs) == [A_URL, B_URL, X_URL, WB_URL, DY_URL] == list(v13_subs)
    for url, d in v13_subs.items():
        assert {k: now_subs[url].get(k) for k in d} == d, url
    assert u["subs_json_at_start"] == u["keep"][str(subscriptions_file())], "subscriptions.json untouched at start"
    assert u["lib_before"] == posts_of(o13["state"])
    restored = u["restored"]
    assert restored[o13["single"]][0] == QUEUED and restored[X_URL][:2] == (PAUSED, v13_tasks[X_URL]["message"])
    assert restored[X_LIKES][:2] == (FAILED, v13_tasks[X_LIKES]["message"]) and u["paused_at_start"]
    # ... and they run in v0.14: nothing downloaded again
    assert u["single"][:3] == (DONE, 0, 1), u["single"]
    assert u["x_task"][:2] == (DONE, 0), u["x_task"]
    # ---- the first automatic batch downloads nothing twice
    batch = u["batch"]
    assert set(batch) == {A_URL, B_URL, X_URL, WB_URL}, "(the paused 抖音 subscription stays out)"
    assert all(t.status == DONE for t in batch.values()), [(t.spec.url, t.message) for t in batch.values()]
    ta = batch[A_URL]
    assert FULL_SCAN in log_text(ta) and ta.ok == 1, (ta.message, log_text(ta))       # (the video v0.13 missed)
    assert (batch[B_URL].ok, batch[X_URL].ok, batch[WB_URL].ok) == (0, 0, 0)
    missed = o13["newer_a"][1]["bvid"]
    fb, fa, key_a = u["files_before"], u["files_after"], f"bilibili/{UP_A}"
    assert {k: v for k, v in fa.items() if k != key_a} == {k: v for k, v in fb.items() if k != key_a}
    new_a = set(fa[key_a]) - set(fb[key_a])
    assert len(new_a) == 1 and missed in next(iter(new_a)) and not set(fb[key_a]) - set(fa[key_a]), new_a
    assert not any(o13["gone_video"] in n for n in fa[key_a]), "deleted in v0.13: not downloaded again"
    assert not (out / "bilibili" / UP_A / INCOMPLETE_FILE).exists()
    assert u["deleted_after"] == {k: b for k, b in u["keep"].items() if k.endswith(DELETED_FILE)}
    assert {k: v for k, v in u["lib_after"].items() if k in u["lib_before"]} == u["lib_before"]
    assert set(u["lib_after"]) - set(u["lib_before"]) == {missed} and u["lib_after"][missed][3]
    # ---- the yt-dlp v0.13 installed without its yt-dlp-ejs: offered again with its pair (the cache, no request)
    info = u["update_info"]["yt_dlp"]
    assert (info["current"], info["update_available"], info.get("note")) == (V013_YTDLP, True, LEGACY_NOTE), info
    assert u["active"]["yt_dlp"] == (V013_YTDLP, U.UPDATED) and u["pypi_new_hits"] == [], u["pypi_new_hits"]
    assert LEGACY_NOTE in u["status_after_update"], u["status_after_update"]
    # ---- v0.13's bookkeeping as it was: deleted works, the userdata snapshot, the extractor record and cache
    changed = [k for k, data in u["keep"].items() if u["keep_after"].get(k) != data]
    assert changed == [str(subscriptions_file())], changed          # (the batch's run records only)
    _day, snap = u["newest"]
    assert o13["star"] in {e["w"] for e in snap["posts"] if e.get("fav")}, "v0.14 reads v0.13's snapshot"
    assert u["accounts"] == {UP_A: frozenset({f"bilibili:{MID_A}"}), UP_B: frozenset({f"bilibili:{MID_B}"})}
    assert u["x_marker"]["kind"] == "interrupted", u["x_marker"]
    (d13,) = runs(res, "delete")
    assert d13["done"] and [r[0] for r in u["deleted_window"]] == sorted([UP_A, XH]), u["deleted_window"]
    gone = [n for _f, names in u["deleted_window"] for n in names]
    assert any(o13["gone_video"] in n for n in gone) and any(o13["gone_tweet"] in n for n in gone), gone


# ====================================================================== U2
def test_u2_rollback_to_v013_keeps_the_old_data_and_pins_what_it_does_with_v014s(flow):
    flow.ensure("v013_back")
    v, b, out = flow.o["v014"], flow.o["v013_back"], flow.out
    res = b["res"]
    # ---- what v0.14 made (its own formats)
    assert v["apply"]["yt_dlp"]["status"] == "updated", v["apply"]
    rec = v["record"]["yt_dlp"]
    assert rec["dir"] == f"yt_dlp-{V014_YTDLP}-ejs{EJS}" and rec["ejs"] == EJS
    assert rec["previous"]["dir"] == f"yt_dlp-{V013_YTDLP}"
    assert all(t.status == DONE for t in v["yt_batch"].values()), [(t.spec.url, t.message)
                                                                   for t in v["yt_batch"].values()]
    done = v["ledgers"][YL.DONE_FILE]
    assert all(x in done for x in VIDS + SHORTS + LIVES + [ONE]), done
    assert v["ledgers"][YL.SKIP_FILE].split()[:2] == [MEMBER, "members"] and v["pl_ledger"]
    assert v["t1"][0] == DONE and v["t1"][2] == str(out / "bt" / "完成的种子"), v["t1"]
    assert v["t2"][0] == PAUSED and 0 < v["t2"][2]["done"] < v["t2"][2]["total"], v["t2"]
    assert v["t2"][3].get("files") == [0, 2], v["t2"][3]
    assert v["t3"][:2] == (QUEUED, "上次未完成，已重新排队") and 0 < v["t3"][2].get("done", 0), v["t3"]
    assert v["yt_one"][:2] == (DONE, 1), v["yt_one"]
    assert v["queued"] == (QUEUED, QUEUED) and v["exit_saved"] and v["exit_seconds"] < S.BT_STOP_GRACE + 5
    states = v["states"]
    assert states["t2"]["root"] == str(out / "bt") and states["t2"]["files"] == [0, 2]
    assert states["t3"]["root"] == str(flow.custom_bt) and not states["t4"], states
    ids = v["idents"]
    assert {(Path(k).parent.name, Path(k).name) for k in b["keep"]} == \
        {("torrents", f"{ids[k]}.torrent") for k in ("t1", "t2", "t3")} | \
        {("state", f"{ids[k]}.json") for k in ("t1", "t2", "t3")} | \
        {("resume", f"{ids[k]}.fastresume") for k in ("t2", "t3")}, sorted(b["keep"])
    assert sorted(b["bt_tree"]) == [f".incomplete/{ids['t2'][:16]}/选了文件的种子/第1集.mkv",
                                    f".incomplete/{ids['t2'][:16]}/选了文件的种子/第3集.mkv",
                                    "完成的种子/封面.jpg", "完成的种子/正片.mp4", "完成的种子/附件/sample.part"]
    assert sorted(b["custom_tree"]) == [f".incomplete/{ids['t3'][:16]}/换了目录的种子.bin"]
    saved = by_url([{"url": t["spec"]["url"], **t} for t in v["tasks_json"]])
    assert saved[v["t2_url"]]["spec"]["options"]["bt"]["files"] == [0, 2] and saved[v["t2_url"]]["xfer"]
    assert v["settings_json"]["bt_dir"] == str(flow.custom_bt) and v["settings_json"]["yt_codec"] == "best"
    # ---- v0.13 starts on it: no crash, no note
    assert res["load_errors"] == [] and not [x for x in res["notices"] if "设置文件有误" in x], res["notices"]
    loaded = res["states"][0]
    assert posts_of(loaded) == {k: val for k, val in v["lib"].items()}, "v0.13 opens v0.14's index as it is"
    t13 = by_url(loaded["tasks"])
    assert t13[v["t2_url"]]["status"] == PAUSED and t13[v["t3_url"]]["status"] == QUEUED
    assert t13[v["t4_url"]]["status"] == QUEUED and t13[WATCH.format(id=YT_LATE)]["status"] == QUEUED
    assert loaded["queue_paused"], "a visible start with queued tasks: the queue waits for 继续"
    late, one = WATCH.format(id=YT_LATE), WATCH.format(id=ONE)
    # ---- v0.13's task list: the v0.14 rows with the platform's own name, a torrent's magnet link as 目标
    view = by_url(runs(res, "tasks_view")[0]["rows"])
    bts = (v["t1_url"], v["t2_url"], v["t3_url"], v["t4_url"])
    assert {u: view[u]["cells"][:2] for u in bts + (YT_CH, YT_PL, one, late)} == \
        {**{u: ["bt", "单个"] for u in bts}, YT_CH: ["youtube", "主页"], YT_PL: ["youtube", "合集"],
         one: ["youtube", "单个"], late: ["youtube", "单个"]}
    assert [view[u]["cells"][2] for u in bts + (YT_CH, YT_PL, one)] == list(bts) + [CH_NAME, PL_TITLE, one]
    assert view[v["t1_url"]]["cells"][3:] == ["完成", "1.0", "3/3", "完成：3 个文件，1 MB（上传 0 MB）"]
    assert view[v["t2_url"]]["cells"][3:] == ["已暂停", "0.0", "", "已暂停（续传点已保留）"], "(no size, no share)"
    assert view[v["t3_url"]]["cells"][3:] == ["排队中", "0.0", "", "上次未完成，已重新排队"]
    assert [view[u]["cells"][3:] for u in (v["t4_url"], late)] == [["排队中", "0.0", "", ""]] * 2
    # ---- the 订阅 window: both YouTube subscriptions, the platform as its own name
    (subs_w,) = runs(res, "subs_window")
    assert [r[:3] for r in subs_w["rows"] if r[-1] in (YT_CH, YT_PL)] == \
        [["youtube", "主页", CH_NAME], ["youtube", "合集", f"{CH_NAME} / {PL_TITLE}"]]
    assert len(subs_w["rows"]) == 7 and {"全部更新", "更新选中"} <= set(subs_w["buttons"])
    # ---- links pasted: YouTube ones are refused with v0.13's text; a magnet is no link to v0.13 (dropped silently)
    (paste,) = runs(res, "paste")
    assert paste["tasks"] == [] and paste["left"] == "", paste
    assert paste["boxes"] == [["warning", "部分链接无法识别",
                               V013_NOT_PLATFORM + "\n" + WATCH.format(id=YT_NEW) + "\n" + YT_CH]], paste["boxes"]
    # ---- 继续队列: the queued torrents and the queued YouTube task fail at once, never retried
    (waited,) = runs(res, "wait")
    assert [(t["status"], t["message"], t["retries"]) for t in waited["tasks"]] == [(FAILED, V013_UNKNOWN, 0)] * 3
    # ---- an update batch leaves the YouTube subscriptions out and counts them as 「跳过 … 已在队列中的」
    upd = runs(res, "update")[0]
    by = by_url(upd["tasks"])
    assert set(by) == {A_URL, B_URL, X_URL, WB_URL}, sorted(by)
    assert upd["added"] == [4, 2] and upd["last_queue"]["skipped"] == 2, upd["last_queue"]
    assert upd["notices"][0] == "订阅自动更新：已加入 4 个任务，跳过 2 个已在队列中的，1 个已暂停的订阅没有更新"
    # ... the old platforms as ever: A's new video (yt-dlp breaks at the older one: v0.13's cut marker), X's tweet
    assert by[A_URL]["ok"] == 1 and "yt-dlp 内部错误" in by[A_URL]["message"]
    assert by[X_URL]["ok"] == 1 and (by[B_URL]["ok"], by[WB_URL]["ok"]) == (0, 0)
    assert b["marker_a"]["kind"] == "interrupted", b["marker_a"]
    # ---- 重建索引 indexes <下载目录>\bt as a platform 「bt」 (a finished torrent's pictures and videos) and the
    # YouTube files as 「youtube」 (their ids with ~, one work each); 已下载内容 lists both under these names
    (rb,) = runs(res, "rebuild")
    assert rb["done"] and rb["hint"].startswith("索引完成：") and not rb["boxes"], rb
    (lib,) = runs(res, "library")
    assert lib["platforms"] == [["全部平台", None], ["哔哩哔哩", "bilibili"], ["bt", "bt"], ["微博", "weibo"],
                                ["X / Twitter", "x"], ["youtube", "youtube"]], lib["platforms"]
    assert sorted((r["author"], r["work_id"]) for r in lib["rows"] if r["platform"] == "bt") == \
        [("完成的种子", "封面"), ("完成的种子", "正片")]
    assert sorted(r["work_id"] for r in lib["rows"] if r["platform"] == "youtube") == \
        sorted(og_id(x) for x in VIDS + LIVES + SHORTS + PL_VIDS + [ONE])
    (dele,) = runs(res, "deleted")
    assert len(dele["records"]) == 2, dele                   # (v0.13's own two: the torrents' files are none)
    # ---- 维护: 存储占用 has rows 「bt」 and 「youtube」; 清理 offers a file of the finished torrent (checked)
    (mt,) = runs(res, "maintenance")
    assert {"bt", "youtube"} <= {r[0] for r in mt["usage_text"]}, mt["usage_text"]
    assert mt["plan"]["parts"] == [b["part"]] and "parts" in mt["checked"], mt
    assert mt["plan"]["old_extractors"] == [], "v0.14's yt-dlp folders are not offered"
    (cl,) = runs(res, "cleanup")
    assert cl["items"] == [["parts", b["part"]]], cl
    # ---- its updater uses v0.14's yt-dlp (yt-dlp-ejs beside it is not routed); nothing pruned
    up0, up1 = runs(res, "updater")
    assert up0["active_dirs"] == {"yt_dlp": str(U.extractors_dir() / f"yt_dlp-{V014_YTDLP}-ejs{EJS}")}
    assert up0["active"]["yt_dlp"] == [V014_YTDLP, U.UPDATED] and up1["record"] == v["record"]
    assert up1["dirs"] == ["tmp", f"yt_dlp-{V013_YTDLP}", f"yt_dlp-{V014_YTDLP}-ejs{EJS}"], up1["dirs"]
    assert b["ext_after"] == b["ext_before"], (b["ext_before"], b["ext_after"])
    # ---- what v0.13 keeps: settings.json without every bt_* / yt_* key (the rest, YouTube's rows included, stays);
    # (v0.16: and without the C12 keys, declared in tests/test_v016_pins.py)
    from tests.test_v016_pins import V016_KEYS
    from tests.tools.v019_settings_rules import legacy_document

    # v0.19 declares exactly this empty help preference on an existing profile.
    # Keep the original old-reader key checks against every other field.
    legacy_settings = legacy_document(v["settings_json"], expected="")
    assert "onboarding_state" not in b["settings_json"]
    assert set(V016_KEYS) <= set(legacy_settings) - set(b["settings_json"])
    lost = sorted(set(legacy_settings) - set(b["settings_json"]) - set(V016_KEYS))
    assert lost == sorted(k for k in legacy_settings if k.startswith(("bt_", "yt_"))) and len(lost) == 17, lost
    assert not set(b["settings_json"]) - set(legacy_settings)
    assert (b["settings_json"]["limits"]["bt"], b["settings_json"]["limits"]["youtube"]) == (2, 1)
    assert {k: b["settings_json"][k]["youtube"] for k in ("sleep", "proxy_policy", "proxy_custom", "quality_cap")} \
        == {k: v["settings_json"][k]["youtube"] for k in ("sleep", "proxy_policy", "proxy_custom", "quality_cap")}
    (st13,) = runs(res, "settings")
    assert st13["errors"] == [], st13
    # ... subscriptions.json: the YouTube ones as they were
    assert {u: b["subs_json"][u] for u in (YT_CH, YT_PL)} == {u: v["subs_json"][u] for u in (YT_CH, YT_PL)}
    # ... tasks.json: no options.bt / .yt, no 'xfer'; its paused / failed torrents keep the download dir as out_dir;
    # the old platforms' entries as v0.14 left them
    t14 = {t["spec"]["id"]: t for t in v["tasks_json"]}
    t13j = {t["spec"]["id"]: t for t in b["tasks_json"]}
    archived = {d["spec"]["id"]: d for d in b["archive"]}
    for i, t in t14.items():
        o = t13j.get(i)
        if o is None:
            # (an automatic update that found nothing goes to the archive once its link has a newer one, as ever)
            assert t["spec"]["platform"] not in ("bt", "youtube") and t["ok"] == 0 and i in archived, t
            assert {k: x for k, x in archived[i].items() if k != "archived_at"} == t
            continue
        if t["spec"]["platform"] in ("bt", "youtube"):
            assert "bt" not in o["spec"]["options"] and "yt" not in o["spec"]["options"] and "xfer" not in o, o
        else:
            assert o == t, t["spec"]["url"]
    by13 = {t["spec"]["url"]: t for t in b["tasks_json"]}
    assert (by13[v["t2_url"]]["status"], by13[v["t2_url"]]["spec"]["out_dir"]) == (PAUSED, str(out))
    assert [by13[x]["status"] for x in (v["t3_url"], v["t4_url"], late)] == [FAILED] * 3
    # ---- the old platforms' library: ★ / 标签 / 新 kept through the update, 重建索引 and 清理's scan
    now = posts_of(res["states"][-1])
    assert {k: val for k, val in now.items() if k in v["lib"]} == v["lib"], "★ / 标签 / 新 kept"
    # ---- v0.14's own files: untouched
    assert b["keep_after"] == b["keep"] and len(b["keep"]) >= 7, "bt\\torrents / state / resume"
    assert b["bt_tree_after"] == b["bt_tree"] and b["custom_tree_after"] == b["custom_tree"]
    assert b["yt_tree_after"] == b["yt_tree"]
    assert b["yt_requests_after"] == b["yt_requests"], "v0.13 never asked YouTube"


# ====================================================================== U3
def test_u3_forward_again_downloads_nothing_twice_and_resumes_the_torrents_in_place(flow):
    flow.ensure("u3")
    v, b, f, out = flow.o["v014"], flow.o["v013_back"], flow.o["u3"], flow.out
    sw = flow.swarm
    late = WATCH.format(id=YT_LATE)
    # ---- v0.13's settings.json: no note; the BT / YouTube settings are back at their defaults (the rollback's loss)
    s = f["settings"]
    assert f["load_errors"] == [], f["load_errors"]
    assert (s.bt_dir, s.bt_up_kb, s.bt_dht, s.bt_notice_ack, s.yt_codec, s.yt_pace) == \
        ("", 1024, True, 0, "compat", "safe")
    assert s.limits["bt"] == 2 and s.bt_root() == str(out / "bt")
    # ---- restore preserves the old reader's record without probing its drive.
    # The scheduler hydrates root/selection from state when the user resumes;
    # the transfer assertions below check the resulting pinned root and files.
    restored = f["restored"]
    assert restored[v["t2_url"]][0] == PAUSED and not f["paused_at_start"]
    assert [restored[x] for x in (v["t3_url"], v["t4_url"], late)] == [(FAILED, V013_UNKNOWN)] * 3
    assert f["specs"][v["t2_url"]] == (str(out), {})
    # ---- BT: the paused torrent resumes from its pinned root with its two files, fetching only what was missing
    t2 = sw.t["t2"]
    assert f["t2"][0] == DONE and f["t2"][1].startswith("完成：2 个文件，8 MB"), f["t2"]
    assert f["t2"][3] == str(out / "bt") and f["t2"][4].get("files") == [0, 2], f["t2"]
    final2 = out / "bt" / "选了文件的种子"
    assert sorted(p.name for p in final2.iterdir()) == ["第1集.mkv", "第3集.mkv"], "the file not chosen stays out"
    for n in ("第1集.mkv", "第3集.mkv"):
        assert BL.digest(final2 / n) == BL.digest(t2["src"] / "选了文件的种子" / n)
    saved2 = v["states"]["t2"]["done"]
    assert 0 < f["t2_got"] <= 8 * MB - saved2 + t2["info"].piece_length, (f["t2_got"], saved2)
    # ... the one 退出 interrupted (v0.13 failed it; 重试 here): in the BT folder it started in, which the settings
    # no longer name
    t3 = sw.t["t3"]
    assert f["t3"][0] == DONE and f["t3"][3] == str(flow.custom_bt), f["t3"]
    assert BL.digest(flow.custom_bt / "换了目录的种子.bin") == BL.digest(t3["src"] / "换了目录的种子.bin")
    saved3 = v["states"]["t3"]["done"]
    assert 0 < f["t3_got"] <= 8 * MB - saved3 + t3["info"].piece_length, (f["t3_got"], saved3)
    assert not (out / "bt" / "换了目录的种子.bin").exists()
    # ... the one that never started (v0.13 failed it; 重试 here) goes where new torrents go now: <下载目录>\bt
    assert f["t4"][0] == DONE and f["t4"][3] == str(out / "bt"), f["t4"]
    assert BL.digest(out / "bt" / "没开始的种子.bin") == BL.digest(sw.t["t4"]["src"] / "没开始的种子.bin")
    # ---- YouTube: the ledgers hold - the video v0.13 failed (重试) and the one posted meanwhile, nothing else
    assert f["yt_late"][:2] == (DONE, 1), f["yt_late"]
    assert [r[1] for r in f["yt_batch_requests"] if r[0] == "video"] == [YT_NEW], f["yt_batch_requests"]
    assert MEMBER not in [r[1] for r in f["yt_requests_since_start"] if r[0] == "video"], "never asked again"
    batch = f["batch"]
    assert all(t.status == DONE for t in batch.values()), [(t.spec.url, t.message) for t in batch.values()]
    assert (batch[YT_CH].ok, batch[YT_PL].ok) == (1, 0)
    added = set(f["yt_after"]) - set(f["yt_before"])
    assert len(added) == 1 and og_id(YT_NEW) in next(iter(added)) and not set(f["yt_before"]) - set(f["yt_after"])
    # ---- the old platforms: v0.13's cut marker taken over (one full scan: only the video it missed), its tweet
    # and videos not fetched again
    ta = batch[A_URL]
    assert FULL_SCAN in log_text(ta) and ta.ok == 1, (ta.message, log_text(ta))
    assert (batch[B_URL].ok, batch[X_URL].ok, batch[WB_URL].ok) == (0, 0, 0)
    wb, wa, key_a = f["works_before"], f["works_after"], f"bilibili/{UP_A}"
    assert {k: x for k, x in wa.items() if k != key_a} == {k: x for k, x in wb.items() if k != key_a}
    new_a = set(wa[key_a]) - set(wb[key_a])
    assert len(new_a) == 1 and b["new_a"][1]["bvid"] in next(iter(new_a)), new_a
    # ---- the library: what v0.13 left (★ / 标签 / 新 / 下载时间, its new posts) as it left it
    before = posts_of(b["res"]["states"][-1])
    assert {k: val for k, val in f["lib_at_start"].items() if k in before} == before
    assert {k: val for k, val in f["lib_after"].items() if k in before} == before
    assert f["lib_after"][v["yt_star"]][1], "the ★ of a YouTube video, through v0.13's 重建索引"
    # ---- the updater: v0.14's own yt-dlp with its pair needs no note
    info = f["update_info"]["yt_dlp"]
    assert (info["current"], info["update_available"], info.get("note")) == (V014_YTDLP, False, None), info


def test_u3_v014s_rebuild_drops_what_v013_indexed_in_the_bt_folder(flow):
    """v0.13's 重建索引 indexed a finished torrent's pictures / videos below <下载目录>\\bt as a platform 「bt」 (U2).
    v0.14 never indexes BT downloads (Library._walk skips <下载目录>\\bt); after the rollback its 已下载内容 still lists
    them as 「BT / 磁力」 posts, and its own 重建索引 must drop them - their files are there, so ``remove_missing``
    keeps them."""
    flow.ensure("u3")
    f = flow.o["u3"]
    assert "bt" in f["platforms_at_start"], "(what v0.13 left)"
    assert f["bt_work_ids_before"] == ["封面", "正片"], "(the two real posts v0.13 indexed)"
    assert [text for key, text in f["lib_combo_data_before"] if key == "bt"] == \
        [f"BT / 磁力（{len(f['bt_work_ids_before'])}）"], f["lib_combo_data_before"]
    assert f["bt_rows"] == [] and "bt" not in f["platforms_rebuilt"], \
        (f["rebuild_hint"], f["platforms_rebuilt"], f["bt_rows"], f["lib_combo_after"])
    assert all(key != "bt" for key, _text in f["lib_combo_data_after"]), f["lib_combo_data_after"]
