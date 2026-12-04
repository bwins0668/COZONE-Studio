"""v0.13 资料库 screenshots and the mechanical checks (a)-(e) of tests/gui_scripts/screenshots.py, in both themes:
大图浏览 at 原尺寸 (1:1) and in fullscreen, 「重复作品」 with a group whose copy in use lacks a file, 已删除的作品, the
「导入」 question and its result line, and the 一键恢复 window before and after it ran.

    python -X utf8 tests/gui_scripts/shots_v013_library.py --out <dir> [--themes light,dark]
                                                            [--platform windows|offscreen]

Nothing touches the network, the real %APPDATA% or the real Recycle Bin (screenshots.py's offline guards and its own
temp %APPDATA%; ``_env.setup`` isolates %USERPROFILE% when the script is run by hand).  Writes ``checks.json`` in the
format of screenshots.py and prints ``V013 SHOTS OK: <n> png, <findings> findings``.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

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
    return ap.parse_args()


ARGS = _args()
_env.setup("og_v013shots_")
sys.argv = [sys.argv[0], "--out", ARGS.out, "--themes", ARGS.themes, "--platform", ARGS.platform, "--no-readme",
            "--only", "library"]
import screenshots as SH  # noqa: E402  (its temp %APPDATA%, the offline guards, the checks)

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from cozone.core import trash  # noqa: E402
from cozone.core import userdata  # noqa: E402
from cozone.core.library import Library  # noqa: E402
from cozone.gui import library_dialog as LD  # noqa: E402
from cozone.gui.viewer import ViewerDialog  # noqa: E402

BIG = "BIGPHOTO01"
W = "7400000000000000001"


def seed_v013(out_dir: str) -> None:
    """A 3072x4096 photo (原尺寸), a rename pair (重复作品: the copy in use lacks a file), deleted works."""
    big = Path(out_dir) / "xiaohongshu" / "摄影师"
    big.mkdir(parents=True, exist_ok=True)
    p = big / f"20251101_{BIG}_1.jpg"
    if not p.exists():
        img = QImage(3072, 4096, QImage.Format_RGB32)
        pt = QPainter(img)
        g = QLinearGradient(0, 0, 3072, 4096)
        g.setColorAt(0, QColor("#2b5876"))
        g.setColorAt(1, QColor("#f6d365"))
        pt.fillRect(img.rect(), g)
        pt.setPen(QColor(0, 0, 0, 150))
        pt.setFont(QFont("Segoe UI", 28, QFont.Bold))
        for y in range(0, 4096, 128):                          # small text everywhere: readable only at 1:1
            for x in range(0, 3072, 512):
                pt.drawText(QRect(x + 16, y, 496, 128), Qt.AlignLeft | Qt.AlignVCenter, f"原尺寸 {x // 512},{y // 128}")
        pt.end()
        img.save(str(p), "JPG", 85)
    a, old = Path(out_dir) / "douyin" / "作者A", Path(out_dir) / "douyin" / "作者A_旧"
    for d in (a, old):
        d.mkdir(parents=True, exist_ok=True)
    (a / ".og_account").write_text("# x\ndouyin:MS4wLjABAAAAshots\t作者A\n", "utf-8")
    for d, ks in ((a, (1, 2)), (old, (1, 2, 3))):
        for k in ks:
            f = d / f"20250101_{W}_{k}.jpg"
            if not f.exists():
                SH._draw_image(f, k, f"作者A · {k}")
    gone = Path(out_dir) / "weibo" / "某人"
    gone.mkdir(parents=True, exist_ok=True)
    trash.record_deleted([str(gone / f"20250{m}01_51000000000000{m}_1.jpg") for m in range(1, 6)])


def canvas_rect(v: ViewerDialog) -> list[QRect]:
    return [QRect(v.canvas.mapTo(v, QPoint(0, 0)), v.canvas.size())]


def shoot(theme: str, out: Path) -> SH.Shots:
    SH.gui_app.apply_theme(theme)
    SH.app_font()
    shots = SH.Shots(out, theme)
    shots.results["_theme"] = {"palette": SH.theme_color_checks(theme)}
    w = SH.build_main(theme)
    SH.show_hidden(w)
    w.resize(*SH.FULL)
    SH.pump(0.1)
    SH.seed_library(SH.OUT_DIR)
    seed_v013(SH.OUT_DIR)
    w.library.scan(SH.OUT_DIR)
    lib = w.library
    ids = lib.item_ids()
    lib.set_favorite(ids[0:8:2], True)
    lib.add_tags(ids[:5], "旅行, 风景")
    dlg = w._open_library()
    dlg.hide()
    SH.show_hidden(dlg)
    dlg.resize(*SH.FULL)
    dlg.set_view("list", persist=False)
    dlg.refresh()
    dlg.wait_idle(15)
    SH.pump(0.2)

    # ---- 大图浏览: 原尺寸 (1:1) and fullscreen
    idx = next(i for i, r in enumerate(dlg.rows) if r["work_id"] == BIG)
    v = ViewerDialog(dlg, dlg.rows, idx, dlg.query(), dlg.total, parent=dlg)
    v.setAttribute(Qt.WA_DontShowOnScreen, True)
    v.resize(1180, 780)
    v.show()
    SH.pump(0.3)
    v.decoder.wait_idle(20)
    SH.pump(0.2)
    v.toggle_zoom()
    SH.wait_until(lambda: v.full_image is not None, 20)
    SH.pump(0.3)
    shots.grab(v, "viewer_zoom", None, exclude=canvas_rect(v))
    v.set_fullscreen(True)
    SH.pump(0.6)
    shots.grab(v, "viewer_fullscreen", None, exclude=canvas_rect(v))
    v.set_fullscreen(False)
    SH.pump(0.3)
    shots.grab(v, "viewer_after_fullscreen", None, exclude=canvas_rect(v))
    v.close()
    SH.pump(0.1)

    # ---- 重复作品 (the copy in use lacks a file) / 已删除的作品
    d = dlg.open_duplicates()
    d.hide()
    SH.show_hidden(d)
    d.tree.setCurrentItem(d.tree.topLevelItem(0))
    shots.grab(d, "duplicates@default", None)
    shots.grab(d, "duplicates", SH.FULL)
    d.close()
    dd = dlg.open_deleted()
    dd.hide()
    SH.show_hidden(dd)
    dd.search.setText("2025")
    dd._apply_filter()
    shots.grab(dd, "deleted@default", None)
    dd.close()

    # ---- 导出收藏与标签… / 导入… (the question and the result line)
    path = Path(os.environ["APPDATA"]) / "收藏与标签.json"
    dlg.export_userdata(str(path))
    SH.pump(0.1)
    shots.grab(dlg, "library_export", SH.FULL)
    box = QMessageBox(QMessageBox.Question, "导入收藏与标签",
                      LD.UD_ASK.format(name=path.name, n=userdata.counts(userdata.load(path))["posts"]),
                      QMessageBox.Yes | QMessageBox.No, dlg)
    SH.show_hidden(box)
    shots.grab(box, "import_ask", None)
    box.close()
    lib.set_favorite(ids, False)
    dlg.import_userdata(str(path), confirm=False)
    dlg.wait_op(30)
    dlg.wait_idle(15)
    SH.pump(0.2)
    shots.grab(dlg, "library_import", SH.FULL)

    # ---- 一键恢复 (a damaged copy of the index in a temp folder; the window's own path)
    userdata.snapshot(lib, root=SH.OUT_DIR)
    bad_dir = Path(os.environ["APPDATA"]) / f"restore_{theme}"
    bad_dir.mkdir(exist_ok=True)
    bad = bad_dir / "library.db"
    bad.write_bytes(b"not a database " * 300)
    rd = LD.RestoreDialog(bad, lambda: SH.OUT_DIR, "file is not a database", Library, lambda lib2: lib2.close(), w)
    SH.show_hidden(rd)
    shots.grab(rd, "restore@default", None)
    rd.start()
    rd.wait(120)
    SH.pump(0.2)
    shots.grab(rd, "restore_done@default", None)
    rd.close()
    dlg.close()
    SH.pump(0.1)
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
    SH.app_font()
    SH.step(f"APPDATA={os.environ['APPDATA']}  platform={ARGS.platform}  out={out}  themes={themes}")
    results = {t: shoot(t, out) for t in themes}
    data = {t: {"sizes": sh.sizes, "results": sh.results} for t, sh in results.items()}
    (out / "checks.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    n_png = sum(len(sh.sizes) for sh in results.values())
    n_find = sum(len(v) for sh in results.values() for r in sh.results.values()
                 for k, v in r.items() if isinstance(v, list) and k != "size")
    print(f"V013 SHOTS OK: {n_png} png, {n_find} findings -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    t0 = time.monotonic()
    try:
        code = main()
    except Exception:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        code = 1
    home = os.environ.get("APPDATA", "")
    if os.path.basename(home).startswith("shots_"):          # (screenshots.py's own temp %APPDATA%)
        shutil.rmtree(home, ignore_errors=True)
    SH.step(f"{time.monotonic() - t0:.0f} s")
    sys.stdout.flush()
    sys.stderr.flush()
    _env.end_process(code)
