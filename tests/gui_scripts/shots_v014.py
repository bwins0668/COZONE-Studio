"""v0.14 screenshots and the mechanical checks (a)-(e) of tests/gui_scripts/screenshots.py, in both themes: BT and
YouTube task rows (1280×800 and 1000×640), the 「BT 下载」 / 「YouTube」 pages and the 并发 / 网络 / 画质 pages with
nine platforms, 「BT / 磁力下载须知」, 选择要下载的文件 (room / no room) and 维护 → 清理 with 「BT 未完成的数据」.

Two checks are added to (b) of the window they belong to: every visible task row's 平台 / 类型 / 状态 / 文件 cell
fits its column and a BT / YouTube row's 信息 cell after dropping its parts from the end fits too (the 目标 cell and
the other rows' 信息 are elided by design), and the settings tables / pages show no scroll bar at the dialog's default
size.

    python -X utf8 tests/gui_scripts/shots_v014.py --out <dir> [--themes light,dark] [--platform windows|offscreen]
                                                   [--scale 1.5]

Nothing touches the network, the real %APPDATA% or a real worker (screenshots.py's offline guards and its own temp
%APPDATA%; ``_env.setup`` isolates %USERPROFILE% when the script is run by hand).  Writes ``checks.json`` in the format
of screenshots.py and prints ``V014 SHOTS OK: <n> png, <findings> findings``.  v0.17: ``--scale 1.5`` renders at the
user's 150 % (screenshots.py's ``--scale``): the PNGs are named ``<name>@150.png`` and the results go to
``checks@150.json``; Qt's own texts are Chinese, as in the app.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import _env  # noqa: E402  (the project root on sys.path; isolated %APPDATA% / %USERPROFILE%)


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--themes", default="light,dark")
    ap.add_argument("--platform", default=os.environ.get("OG_SHOTS_PLATFORM", "windows"),
                    choices=("windows", "offscreen"))
    ap.add_argument("--scale", type=float, default=1.0,
                    help="v0.17: render at this scale (1.5 = the user's 150 %%): <name>@150.png, checks@150.json")
    return ap.parse_args()


ARGS = _args()
_env.setup("og_v014shots_")
sys.argv = [sys.argv[0], "--out", ARGS.out, "--themes", ARGS.themes, "--platform", ARGS.platform, "--no-readme",
            "--only", "main", "--scale", f"{ARGS.scale:g}"]
import screenshots as SH  # noqa: E402  (its temp %APPDATA%, the offline guards, the checks)

from PySide6.QtWidgets import QApplication, QScrollArea, QStyle  # noqa: E402

from cozone.core import torrent_meta as TM  # noqa: E402
from cozone.core.models import TaskOptions, TaskSpec  # noqa: E402
from cozone.core.scheduler import DONE, LONG_DONE, PAUSED, RUNNING, STOP_NOTES, TaskState  # noqa: E402
from cozone.gui import bt_files_dialog as BF  # noqa: E402
from cozone.gui import task_model as TMOD  # noqa: E402
from cozone.gui.bt_notice import BtNoticeDialog  # noqa: E402
from cozone.gui.maintenance_dialog import MaintenanceDialog  # noqa: E402
from cozone.gui.settings_dialog import SettingsDialog  # noqa: E402

GB, MIB = 1024 ** 3, 1024 * 1024
HOMES = [os.environ["APPDATA"]]                       # the temp %APPDATA% of each theme (removed at the end)
IDS = ["c12fe1c06bba254a9dc9f519b335aa7c1367a88a", "a" * 40, "b" * 40, "0123456789abcdef" * 2 + "01234567",
       "fedcba9876543210" * 2 + "fedcba98", "9" * 40]


def _magnet(ident: str, name: str) -> str:
    return f"magnet:?xt=urn:btih:{ident}&dn={quote(name, safe='')}"


def _bt(w, ident: str, name: str, status: str, **fields) -> TaskState:
    root = w.s.bt_root()
    spec = TaskSpec(url=_magnet(ident, name), platform="bt", kind="single", out_dir=root,
                    options=TaskOptions(bt={"root": root, **fields.pop("bt", {})}))
    st = TaskState(spec)
    st.status = status
    st.xfer_name = name
    for k, v in fields.items():
        setattr(st, k, v)
    st.xfer = st.xfer_snapshot()
    return st


def _web(w, url: str, platform: str, kind: str, status: str, **fields) -> TaskState:
    st = TaskState(TaskSpec(url=url, platform=platform, kind=kind, out_dir=w.s.out_dir))
    st.status = status
    for k, v in fields.items():
        setattr(st, k, v)
    return st


def seed_rows(w) -> list[TaskState]:
    name1 = "ubuntu-24.04.2-desktop-amd64.iso"
    rows = [
        _bt(w, IDS[0], name1, RUNNING, xfer_state="downloading", xfer_done=int(1.2 * GB), xfer_total=int(5.9 * GB),
            xfer_down=112 * MIB, xfer_up=MIB, xfer_eta=52, xfer_peers=63, xfer_seeds=41, xfer_files=1,
            xfer_uploaded=180 * MIB, folder=os.path.join(w.s.bt_root(), ".incomplete", IDS[0][:16])),
        _bt(w, IDS[1], "[字幕组] 某动画 第01-12话 合集 [1080p]", RUNNING, xfer_state="metadata", xfer_peers=5),
        _bt(w, IDS[2], "debian-13.1.0-amd64-DVD-1.iso", RUNNING, xfer_state="stalled", xfer_done=int(0.4 * GB),
            xfer_total=int(3.7 * GB), xfer_seeds=0),
        _bt(w, IDS[3], "Big.Buck.Bunny.4K", RUNNING, xfer_state="checking", xfer_done=37, xfer_total=100),
        _bt(w, IDS[4], "数据集-2025", PAUSED, xfer_state="downloading", xfer_done=int(9.6 * GB),
            xfer_total=int(23.4 * GB), xfer_files=12, message="已暂停（续传点已保留）", bt={"torrent": "x.torrent"}),
        _bt(w, IDS[5], "Sintel.2010.1080p", DONE, xfer_state="finished", xfer_done=int(1.1 * GB),
            xfer_total=int(1.1 * GB), xfer_files=3, message=LONG_DONE.format(files=3, size="1.1 GB", up="56 MB")),
        _web(w, "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube", "single", RUNNING, total=1,
             cur_name="20091025_dQw4w9WgXcQ_Never Gonna Give You Up.mp4", cur_done=120 * MIB, cur_total=310 * MIB,
             speed=9.5 * MIB),
        _web(w, "https://www.youtube.com/@LinusTechTips", "youtube", "profile", DONE, total=30, ok=30,
             message="完成：新下载 30，已存在 0", folder=os.path.join(w.s.out_dir, "youtube", "Linus Tech Tips")),
        _web(w, "https://www.instagram.com/nasa/", "instagram", "profile", DONE, total=25, ok=25,
             message="完成：新下载 25，已存在 0"),
    ]
    stopping = _bt(w, "8" * 40, "archlinux-2025.11.01-x86_64.iso", RUNNING, xfer_state="downloading",
                   xfer_done=int(0.2 * GB), xfer_total=int(1.2 * GB))
    stopping.stopping, stopping.message = "pause", STOP_NOTES["pause"]
    rows.insert(1, stopping)
    for st in rows:
        w._sub_skip.add(st.id)
        w.sched.restore(st)
    return rows


def keep_live(rows) -> None:
    now = time.monotonic()
    for st in rows:
        if st.status == RUNNING:
            if st.spec.platform == "bt":
                st.xfer_at = now
            else:
                st.last_bytes_at = now


def check_rows(w) -> list[str]:
    """Every visible row: 平台 / 类型 / 状态 / 文件 fit their columns, 信息 fits once its parts were dropped."""
    out = []
    view, proxy = w.table, w.proxy
    style = view.style()
    margin = 2 * (style.pixelMetric(QStyle.PM_FocusFrameHMargin, None, view) + 1)
    fm = view.fontMetrics()
    vp = view.viewport().rect()
    for r in range(proxy.rowCount()):
        rect = view.visualRect(proxy.index(r, 0))
        if not rect.isValid() or not rect.intersects(vp):
            continue
        st = proxy.task_at(r)
        for c in (0, 1, TMOD.COL_STATUS, TMOD.COL_FILES, TMOD.COL_INFO):
            text = str(proxy.index(r, c).data() or "")
            avail = view.horizontalHeader().sectionSize(c) - margin
            if c == TMOD.COL_INFO:
                if st is None or st.spec.platform not in TMOD.FIT_PLATFORMS:
                    continue                      # (the other rows end in … as they always did)
                text = TMOD.fit_parts(text, fm, avail)
            if text and fm.horizontalAdvance(text) > avail:
                out.append(f"row {r} {TMOD.COLUMNS[c]} “{text}” needs {fm.horizontalAdvance(text)} px, has {avail} px")
    return out


def check_scrolls(dlg) -> list[str]:
    out = []
    for name in ("plat", "px", "quality_table"):
        t = getattr(dlg, name, None)
        if t is not None and t.isVisible() and t.verticalScrollBar().isVisible():
            out.append(f"table {name} scrolls at the default size ({t.viewport().height()} px for "
                       f"{sum(t.verticalHeader().sectionSize(i) for i in range(t.rowCount()))} px of rows)")
    for sc in dlg.findChildren(QScrollArea):
        if sc.isVisible() and (sc.verticalScrollBar().isVisible() or sc.horizontalScrollBar().isVisible()):
            out.append(f"page {dlg.tabs.tabText(dlg.tabs.currentIndex())} scrolls at the default size")
    return out


def check_deep_bt_folder(w) -> list[str]:
    """v0.14 review known (c): with a BT folder deep enough to be longer than the page is wide, the 「BT 下载」 page at
    the dialog's default size shows no scroll bar and the notice keeps its default width (the path wraps at its
    separators)."""
    out: list[str] = []
    old = w.s.bt_dir
    w.s.bt_dir = os.path.join(w.s.out_dir, *(["很深的文件夹_" + "x" * 24] * 6), "COZONE-BT")
    try:
        dlg = SettingsDialog(w.s, w, tab="bt")
        SH.show_hidden(dlg)
        SH.pump(0.1)
        out += [f"deep BT folder: {x}" for x in check_scrolls(dlg)]
        dlg.close()
        dlg.deleteLater()
        nd = BtNoticeDialog(w.s, w)
        SH.show_hidden(nd)
        SH.pump(0.1)
        if nd.minimumSizeHint().width() > 560 or nd.width() > 560:
            out.append(f"deep BT folder: the notice is {nd.width()} px wide (min {nd.minimumSizeHint().width()})")
        nd.close()
        nd.deleteLater()
    finally:
        w.s.bt_dir = old
    return out


def check_four_partials(w) -> list[str]:
    """v0.14 review ux_docs-7: 维护 → 清理 with four 「BT 未完成的数据」 rows: the 清理 list does not scroll at the size
    the dialog opens with (it did from three rows on at 780×720)."""
    for ident in ("5" * 40, "6" * 40):
        folder = Path(w.s.bt_root()) / TM.INCOMPLETE_DIR / ident[:16]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "part.bin").write_bytes(b"\0" * MIB)
    md = MaintenanceDialog(w.s, lib=w.library, sched=w.sched, parent=w)
    SH.show_hidden(md)
    md.wait_idle(20)
    md.tabs.setCurrentIndex(1)
    SH.pump(0.2)
    out = [f"four BT rows ({md.bt_table.rowCount()}): 清理 list scrolls at {md.width()}×{md.height()}"
           for sc in md.findChildren(QScrollArea) if sc.isVisible() and sc.verticalScrollBar().isVisible()]
    if md.bt_table.rowCount() < 4:
        out.append(f"four BT rows: only {md.bt_table.rowCount()} listed")
    md.close()
    md.deleteLater()
    SH.pump(0.05)
    return out


def files_info() -> TM.TorrentInfo:
    files = [(("第一季", f"S01E{i:02d}.mkv"), int(1.9 * GB)) for i in range(1, 9)]
    files += [(("第一季", ".pad", "1"), 100, "p"), (("字幕", "S01E01.简体中文.ass"), 80_000),
              (("字幕", "S01E02.简体中文.ass"), 81_000), (("花絮", "making-of [4K HDR].mp4"), int(6.9 * GB)),
              (("说明.txt",), 1200)]
    info: dict = {b"name": "某剧 第一季 [1080p]".encode(), b"piece length": 16 * MIB, b"private": 1}
    lst = []
    for f in files:
        d = {b"length": f[1], b"path": [p.encode() for p in f[0]]}
        if len(f) > 2:
            d[b"attr"] = f[2].encode()
        lst.append(d)
    info[b"files"] = lst
    total = sum(f[1] for f in files)
    info[b"pieces"] = b"\0" * 20 * (-(-total // (16 * MIB)))
    return TM.read_torrent(TM.bencode({b"info": info, b"announce": b"http://127.0.0.1:1/announce"}))


def seed_partials(w, owner: TaskState) -> None:
    for ident, size in ((owner.spec.url and TM.magnet_ident(owner.spec.url), 3 * MIB), ("7" * 40, 5 * MIB)):
        folder = Path(w.s.bt_root()) / TM.INCOMPLETE_DIR / ident[:16]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "part.bin").write_bytes(b"\0" * size)


def shoot(theme: str, out: Path) -> SH.Shots:
    SH.gui_app.apply_theme(theme)
    SH.app_font()
    shots = SH.Shots(out, theme)
    shots.results["_theme"] = {"palette": SH.theme_color_checks(theme)}
    w = SH.build_main(theme)
    SH.show_hidden(w)
    w.resize(*SH.FULL)
    SH.pump(0.1)
    rows = seed_rows(w)
    w.input.setPlainText(_magnet(IDS[0], "ubuntu-24.04.2-desktop-amd64.iso") + "&tr=udp%3A%2F%2Ftracker.example%3A80"
                         + "\nhttps://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLBB231211A4F62143")
    SH.pump(0.3)
    # (known (d): the same rows in both themes - the second theme's window restored the first one's tasks; counted
    # once the model has taken the restored rows)
    shots.results["_rows"] = {"n": w.model.rowCount(), "paused": bool(w.sched.paused)}
    for size, name in ((SH.FULL, "main_v014"), (SH.MAIN_DEFAULT, "main_v014@1000x640")):
        w.resize(*size)
        keep_live(rows)
        w._update_status()
        w.model.refresh_running()
        SH.pump(0.2)
        keep_live(rows)
        w.model.refresh_running()
        shots.grab(w, name, size, toolbar=True)
        shots.results[name + SH.SCALE_TAG]["b_text_fits"] += check_rows(w)
    w.resize(*SH.FULL)
    SH.pump(0.1)

    # ---- 设置: the pages with nine platforms and the two new ones
    for tab in ("concurrency", "network", "quality", "bt", "youtube"):
        dlg = SettingsDialog(w.s, w, tab=tab)
        SH.show_hidden(dlg)
        SH.pump(0.1)
        name = f"settings_v014_{tab}"
        SH.WINDOW_TITLES.setdefault(name, f"设置 → {dlg.tabs.tabText(dlg.tabs.currentIndex())}")
        shots.grab(dlg, f"{name}@default", None)
        shots.results[f"{name}@default{SH.SCALE_TAG}"]["b_text_fits"] += check_scrolls(dlg)
        shots.grab(dlg, name, SH.FULL)
        dlg.close()
        dlg.deleteLater()
        SH.pump(0.05)

    # ---- 「BT / 磁力下载须知」
    nd = BtNoticeDialog(w.s, w)
    SH.show_hidden(nd)
    shots.grab(nd, "bt_notice@default", None)
    nd.close()
    nd.deleteLater()

    # ---- v0.14 review known (c): a deep BT folder wraps anywhere - the BT page keeps its default size without
    # scroll bars, the notice its width (a check of its own, no picture)
    shots.results["deep_bt_folder"] = {"b_text_fits": check_deep_bt_folder(w)}

    # ---- 选择要下载的文件 (room with some files not chosen, not enough room, and 「保存选择」 of a started torrent)
    info = files_info()
    progress = [0.6, 1.0, 0.0, 0.25, 0.0, 0.0, 0.0, 0.0, None, 1.0, 1.0, 0.1, 1.0]
    chosen = [i for i in range(len(info.files)) if i not in (2, 3)]          # (ux_docs-3: unchecked boxes show)
    for name, free, ask_all, ok in (("bt_files", 120 * GB, True, None), ("bt_files_noroom", 8 * GB, True, None),
                                    ("bt_files_save", 120 * GB, False, BF.OK_SAVE)):
        kw = {"ok_text": ok} if ok else {}
        fd = BF.BtFilesDialog(info, w.s.bt_root(), out_dir=w.s.out_dir, progress=progress, reserve=2 * GB,
                              ask_all=ask_all, free_space_fn=lambda p, f=free: (f, 500 * GB), parent=w,
                              selected=chosen if name != "bt_files_noroom" else None, **kw)
        SH.show_hidden(fd)
        fd.tree.expandAll()
        SH.pump(0.1)
        shots.grab(fd, f"{name}@default", None)
        if name == "bt_files":
            shots.grab(fd, name, SH.FULL)
        fd.close()
        fd.deleteLater()

    # ---- 维护 → 清理 → BT 未完成的数据
    seed_partials(w, rows[0])
    md = MaintenanceDialog(w.s, lib=w.library, sched=w.sched, parent=w)
    SH.show_hidden(md)
    md.wait_idle(20)
    md.tabs.setCurrentIndex(1)
    SH.pump(0.2)
    if md.bt_table.rowCount():
        md.bt_table.selectRow(md.bt_table.rowCount() - 1)
    shots.grab(md, "maintenance_bt@default", None)
    shots.results["maintenance_bt@default" + SH.SCALE_TAG]["b_text_fits"] += [
        "清理 list scrolls at the default size" for sc in md.findChildren(QScrollArea)
        if sc.isVisible() and sc.verticalScrollBar().isVisible()]
    shots.grab(md, "maintenance_bt", SH.FULL)
    md.close()
    md.deleteLater()
    SH.pump(0.05)
    shots.results["maintenance_bt_four_rows"] = {"b_text_fits": check_four_partials(w)}
    try:
        w.sched.shutdown()
    except Exception as e:  # noqa: BLE001
        SH.step(f"scheduler shutdown: {e}")
    w.close()
    SH.pump(0.1)
    return shots


def main() -> int:
    out = Path(ARGS.out).resolve()
    themes = [t for t in ARGS.themes.split(",") if t in SH.THEMES]
    app = QApplication(sys.argv)
    app.setApplicationName("COZONE")
    SH.gui_app.install_qt_translations(app)       # v0.17: as screenshots.py and the app
    SH.app_font()
    SH.step(f"APPDATA={os.environ['APPDATA']}  platform={ARGS.platform}  out={out}  themes={themes}")
    results = {}
    for i, t in enumerate(themes):
        if i:
            SH.fresh_home()                       # (known (d): the dark main window restored the light one's tasks)
            HOMES.append(os.environ["APPDATA"])
        results[t] = shoot(t, out)
    data = {t: {"sizes": sh.sizes, "results": sh.results} for t, sh in results.items()}
    (out / f"checks{SH.SCALE_TAG}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    n_png = sum(len(sh.sizes) for sh in results.values())
    n_find = sum(len(v) for sh in results.values() for r in sh.results.values()
                 for k, v in r.items() if isinstance(v, list) and k != "size")
    print(f"V014 SHOTS OK: {n_png} png, {n_find} findings -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    t0 = time.monotonic()
    try:
        code = main()
    except Exception:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        code = 1
    for home in HOMES:
        if os.path.basename(home).startswith("shots_"):      # (screenshots.py's own temp %APPDATA% - one per theme)
            shutil.rmtree(home, ignore_errors=True)
    SH.step(f"{time.monotonic() - t0:.0f} s")
    sys.stdout.flush()
    sys.stderr.flush()
    _env.end_process(code)
