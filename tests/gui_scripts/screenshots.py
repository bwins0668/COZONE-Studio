"""Visual review of every COZONE window in both themes -> docs/screenshots/<theme>/<name>.png + README.md.

    python -X utf8 tests/gui_scripts/screenshots.py [--out docs/screenshots] [--themes light,dark]
                                                     [--only main,settings,...] [--platform windows|offscreen]
                                                     [--hidpi] [--no-readme]

What it does (nothing here touches the network, the real %APPDATA%\\COZONE or any browser profile):

* %APPDATA% is redirected to a fresh temp dir under %LOCALAPPDATA%\\Temp\\og\\shots_* (settings.json,
  tasks.json, subscriptions.json, health.json, library.db, thumbs/ all land there), QtWebEngine is blocked
  so the lite ManualLoginDialog is what renders, ``core.updater.check`` is replaced by an offline stub and
  ``scheduler.spawn_worker`` raises (no worker process can ever start).
* For each theme ``apply_theme(theme)`` is applied and every window is built from seeded data: a main
  window with 13 tasks covering every TaskState status (排队中 / 下载中 with progress / 完成 / 失败 / 需要登录 /
  已取消 / 已暂停 / 等待下载时段), a warn notice in the notice bar, an active filter row; the settings dialog
  (every page), subscriptions (4, fail_streak 3 / 1, v0.9: the 「新 N」 pill of unseen posts), platform health
  (ok / rate_limited / unsupported), the library in list and grid view over ~30 synthetic posts (real PNG/JPG
  files drawn with Qt, a few real ffmpeg test videos; v0.9: 5 posts 「新」, the 新内容 list and 大图浏览 on a
  nine-picture post), the update dialog idle, the lite login dialog and the login manager.
* Windows are shown with ``WA_DontShowOnScreen`` on the *windows* QPA platform: real fonts / DirectWrite
  rendering, nothing appears on the desktop (the tray icon is disabled).  ``--platform offscreen`` falls back
  to the offscreen plugin with %WINDIR%\\Fonts (symbol glyphs such as ✕ ☰ ⏸ are missing there).
* Every grab is run through the mechanical checks (a)–(e) of docs/screenshots/README.md; the results are
  written to checks.json and the README (index + table + violations; the hand-written notes between the
  ``manual-notes`` markers are preserved).

Default: 1280×800 per window, the main window additionally at 1000×640, every dialog additionally at its
own default size (``<name>@default.png``).  Grabs are 1:1 device pixels at 96 DPI unless ``--hidpi``.

v0.16 (C15):
* every theme starts through ``gui.theme.bootstrap`` - the app's own start-up path (Fusion, palette, the generated
  style sheet, the font, the wheel guard);
* ``--scale 1.5`` renders at the user's 150 % (``QT_SCALE_FACTOR``): the PNGs are 1.5× as large and named
  ``<name>@150.png``, the results go to ``checks@150.json``;
* the scenes live in ``tests/gui_scripts/scenes/`` (``main`` G1, ``dialogs`` G4, ``bulk`` G3, ``safety`` G4), each
  group edits only its own file;
* check **(f)** measures what was painted: the progress cells of the task table (the fill starts at the left and
  never fills a whole row below 100 %, its hue is the status colour), the edges of enabled check boxes and text /
  number / date boxes and every enabled icon (>= 3:1 against what is around them), and no base-coloured vertical
  line inside a selected table row.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import scenes  # noqa: E402  (v0.16: the scene builders; no Qt at import time)
from tests.qt_helpers import end_process  # noqa: E402

THEMES = ("light", "dark")
# main, settings, subscriptions, health, library, update, login, cookie, maintenance (+ what G3 / G4 add)
WINDOWS = scenes.windows()
FULL = (1280, 800)
MAIN_DEFAULT = (1000, 640)
MANUAL_START, MANUAL_END = "<!-- manual-notes:start -->", "<!-- manual-notes:end -->"
WHITE_MIN = 40                      # check (e): a pure-white square of at least this size is a violation
MIN_CONTRAST = 3.0


# ====================================================================== environment (before Qt is imported)
def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default=str(ROOT / "docs" / "screenshots"))
    ap.add_argument("--themes", default=",".join(THEMES))
    ap.add_argument("--only", default="", help="comma list of windows: " + ",".join(WINDOWS))
    ap.add_argument("--platform", default=os.environ.get("OG_SHOTS_PLATFORM", "windows"),
                    choices=("windows", "offscreen"))
    ap.add_argument("--hidpi", action="store_true", help="keep the screen's device pixel ratio (bigger PNGs)")
    ap.add_argument("--scale", type=float, default=1.0,
                    help="v0.16: render at this scale (QT_SCALE_FACTOR; 1.5 = the user's 150 %%): <name>@150.png")
    ap.add_argument("--no-readme", action="store_true", help="only write the PNGs and checks.json")
    ap.add_argument("--readme-only", action="store_true",
                    help="rebuild README.md from an existing checks.json (no rendering)")
    return ap.parse_args(argv)


def setup_env(platform: str, hidpi: bool, scale: float = 1.0) -> str:
    """Isolate %APPDATA%, pick the QPA platform, block QtWebEngine.  Returns the download dir.  v0.16: ``scale`` is
    the QT_SCALE_FACTOR (1.5 = 150 %)."""
    base = os.environ.get("LOCALAPPDATA")
    root = os.path.join(base, "Temp", "og") if base else tempfile.gettempdir()
    os.makedirs(root, exist_ok=True)
    home = tempfile.mkdtemp(prefix="shots_", dir=root)
    os.environ["APPDATA"] = home
    os.environ["OG_TEST_HOME"] = home
    os.environ["QT_QPA_PLATFORM"] = platform
    if platform == "offscreen":
        os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"))
    if not hidpi:
        os.environ["QT_ENABLE_HIGHDPI_SCALING"] = "0"
        os.environ["QT_SCALE_FACTOR"] = f"{scale:g}" if scale and scale > 0 else "1"
        os.environ["QT_FONT_DPI"] = "96"
    sys.modules["PySide6.QtWebEngineWidgets"] = None        # lite build: ManualLoginDialog renders
    sys.modules["PySide6.QtWebEngineCore"] = None
    out = os.path.join(home, "downloads")
    os.makedirs(out, exist_ok=True)
    return out


ARGS = parse_args()
OUT_DIR = setup_env(ARGS.platform, ARGS.hidpi, ARGS.scale)
SCALE_TAG = "" if abs(ARGS.scale - 1.0) < 1e-6 else f"@{round(ARGS.scale * 100)}"     # v0.16: main@150.png


def fresh_home() -> str:
    """v0.14 review known (d): a clean temp %APPDATA% (and download dir) for the next theme - its main window restored
    the tasks and the paused queue the last theme's window saved (the dark main shots showed 26 rows, 「继续队列」 and
    「排队 8 · 队列已暂停」).  Returns the new download dir (also ``OUT_DIR``)."""
    global OUT_DIR
    root = os.path.dirname(os.environ["APPDATA"])
    home = tempfile.mkdtemp(prefix="shots_", dir=root)
    os.environ["APPDATA"] = home
    os.environ["OG_TEST_HOME"] = home
    OUT_DIR = os.path.join(home, "downloads")
    os.makedirs(OUT_DIR, exist_ok=True)
    return OUT_DIR

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QIcon, QImage, QLinearGradient, QPainter, QPalette, QPen  # noqa: E402
from PySide6.QtGui import Qt as GuiQt  # noqa: E402  (Qt.mightBeRichText lives in the QtGui namespace)
from PySide6.QtWidgets import (QAbstractButton, QAbstractScrollArea, QAbstractSpinBox, QApplication,  # noqa: E402
                               QCheckBox, QComboBox, QGroupBox, QLabel, QLineEdit, QPlainTextEdit, QSizePolicy,
                               QStyle, QStyleOptionButton, QTableView, QTabWidget, QTextEdit, QToolButton, QWidget)

from cozone.core import health as H  # noqa: E402
from cozone.core import scheduler as S  # noqa: E402
from cozone.core import updater as U  # noqa: E402
from cozone.core.models import TaskSpec  # noqa: E402
from cozone.core.router import classify  # noqa: E402
from cozone.core.scheduler import CANCELED, DONE, FAILED, NEED_LOGIN, QUEUED, RUNNING, TaskState  # noqa: E402
from cozone.core.settings import Settings, app_dir, cookies_dir  # noqa: E402
from cozone.gui import app as gui_app  # noqa: E402
from cozone.gui import theme as gui_theme  # noqa: E402  (v0.16)
from tests.visual import pixels as PX  # noqa: E402  (v0.16: check (f))
from cozone.gui import login_dialog as ld  # noqa: E402
from cozone.gui import main_window as mw  # noqa: E402
from cozone.gui import settings_dialog as sd  # noqa: E402
from cozone.gui import update_dialog as ud  # noqa: E402
from cozone.gui.main_window import MainWindow  # noqa: E402

PAUSED = getattr(S, "PAUSED", None)


def step(msg: str) -> None:
    print("..", msg, flush=True)


# ====================================================================== offline guards
def _no_worker(*a, **k):
    raise RuntimeError("screenshots.py: no worker process may start")


S.spawn_worker = _no_worker
for mod in (mw, sd, ud, ld):
    box = getattr(mod, "QMessageBox", None)
    if box is not None:
        box.information = lambda *a, **k: print("   [QMessageBox.information]", a[1:3])
        box.warning = lambda *a, **k: print("   [QMessageBox.warning]", a[1:3])
        box.question = lambda *a, _no=box.No, **k: _no
mw.MainWindow._tray_available = staticmethod(lambda: False)      # never a real tray icon on the desktop


def _fake_check() -> dict:
    """Offline stand-in for updater.check(): both packages 'up to date' with their active versions."""
    out: dict = {"error": None}
    try:
        active = U.active_versions()
    except Exception:  # noqa: BLE001
        active = {}
    for pkg in U.PACKAGES:
        cur, kind = active.get(pkg, ("1.0.0", getattr(U, "BUILTIN", "内置")))
        out[pkg] = {"current": cur, "latest": cur, "update_available": False, "bundled": cur,
                    "source": kind, "mirror": "pypi.org（离线桩）"}
    return out


U.check = _fake_check


# ====================================================================== helpers
def pump(seconds: float = 0.05) -> None:
    end = time.monotonic() + seconds
    while True:
        QApplication.processEvents()
        if time.monotonic() >= end:
            break
        time.sleep(0.01)


def show_hidden(widget: QWidget) -> None:
    widget.setAttribute(Qt.WA_DontShowOnScreen, True)
    widget.show()
    pump(0.05)


def wait_until(cond, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


def closed_window() -> tuple[str, str]:
    """A download window that never contains 'now' (so queued tasks show 等待下载时段 and never start)."""
    h = time.localtime().tm_hour
    return f"{(h + 2) % 24:02d}:00", f"{(h + 4) % 24:02d}:00"


# ====================================================================== seeding
TASKS = [
    # url, status, fields
    ("https://www.instagram.com/nasa/", RUNNING,
     dict(total=40, ok=17, skip=3, cur_name="20251030_DQ4xk2Lm_2.jpg", cur_done=2_200_000, cur_total=4_900_000,
          speed=1_650_000.0, folder=r"D:\下载\COZONE\instagram\nasa",
          logs=[("14:02:01", "info", "开始解析主页 nasa（只补新内容：连续 10 个已存在即停止）"),
                ("14:02:02", "debug", "GET https://www.instagram.com/api/v1/users/web_profile_info/?username=nasa"),
                ("14:02:04", "info", "[ok] 20251031_DQ7aBcDe_1.jpg  1.4 MB"),
                ("14:02:05", "info", "[ok] 20251031_DQ7aBcDe_2.jpg  1.1 MB"),
                ("14:02:06", "warn", "20251030_DQ4xk2Lm_1.mp4：节点 12 秒平均 120 KB/s，切换备用地址"),
                ("14:02:09", "info", "[ok] 20251030_DQ4xk2Lm_1.mp4  8.2 MB"),
                ("14:02:10", "info", "[skip] 20251029_DQ2PqRsT_1.jpg 已存在"),
                ("14:02:11", "info", "下载 20251030_DQ4xk2Lm_2.jpg …")])),
    ("https://www.bilibili.com/video/BV1GJ411x7h7", RUNNING,
     dict(total=1, ok=0, cur_name="20251028_BV1GJ411x7h7_《Lemon》翻唱.mp4", cur_done=38_000_000, cur_total=108_000_000,
          speed=6_300_000.0, folder=r"D:\下载\COZONE\bilibili\老番茄")),
    ("https://x.com/nasa", QUEUED, dict()),                                   # 等待下载时段 (set by the scheduler)
    ("https://www.douyin.com/user/MS4wLjABAAAAv7iSuuXDJGDvJkmH_ZzfFNwL8SHNvY9S5VhLm7OE1QrAg", QUEUED,
     dict(not_before=time.time() + 3600, message="平台限流，120 秒后自动重试", retries=1)),
    ("https://www.threads.com/@zuck", DONE,
     dict(total=25, ok=25, message="完成：新下载 25，已存在 0", folder=r"D:\下载\COZONE\threads\zuck")),
    ("https://weibo.com/u/2803301701", DONE,
     dict(total=42, ok=12, skip=30, incomplete=True, message="不完整：完成：新下载 12，已存在 30",
          folder=r"D:\下载\COZONE\weibo\人民日报")),
    ("https://www.tiktok.com/@scout2015", FAILED,
     dict(total=5, ok=3, fail=2, error_kind="transient",
          message="失败，HTTPSConnectionPool(host='www.tiktok.com', port=443): Read timed out；多次失败，可能是平台改版，请稍后再试或等待程序更新")),
    ("https://www.instagram.com/p/DQ7aBcDe/", NEED_LOGIN,
     dict(error_kind="need_login", message="需要登录：该内容仅登录后可见（右键任务 → 登录后重试）")),
    ("https://x.com/nasa/status/1850000000000000000", CANCELED, dict(message="已取消")),
    ("https://www.douyin.com/video/7430000000000000000", DONE,
     dict(total=1, ok=1, message="完成：新下载 1，已存在 0", folder=r"D:\下载\COZONE\douyin\某位博主")),
    ("https://www.tiktok.com/@scout2015/video/7300000000000000000", PAUSED or QUEUED,
     dict(message="已暂停（右键 → 继续）" if PAUSED else "")),
    ("https://www.threads.com/@zuck/post/DQ5zYxWv", DONE,
     dict(total=3, ok=2, fail=1, message="完成：新下载 2，已存在 0，失败 1")),
    ("https://space.bilibili.com/546195/favlist?fid=1234567890", QUEUED, dict()),
]


def seed_tasks(w: MainWindow) -> list[TaskState]:
    states = []
    for url, status, fields in TASKS:
        r = classify(url)
        if r.platform.value == "unknown":
            step(f"skip unknown link {url}")
            continue
        spec = TaskSpec(url=r.url, platform=r.platform.value, kind=r.kind.value, out_dir=w.s.out_dir,
                        options=w._task_options(r.platform.value, 10))
        st = TaskState(spec)
        st.status = status
        for k, v in fields.items():
            setattr(st, k, v)
        if status == RUNNING:
            st.started = time.time() - 95
            st.last_bytes_at = time.monotonic()
            st.bytes_done = st.cur_done + 20_000_000
        elif status in (DONE, FAILED, CANCELED, NEED_LOGIN):
            st.started, st.ended = time.time() - 600, time.time() - 300
        w._sub_skip.add(st.id)                      # never counts as a subscription run
        w.sched.restore(st)
        states.append(st)
    return states


SUBS = [
    ("https://www.instagram.com/nasa/", dict(last_run=time.time() - 3 * 3600, last_new=7)),
    ("https://www.threads.com/@zuck", dict(last_run=time.time() - 3 * 3600, last_new=0, last_ok=False, fail_streak=1,
                                            last_error_kind="transient",
                                            last_error="HTTPSConnectionPool(host='www.threads.com', port=443): Read timed out. (read timeout=30)")),
    ("https://www.tiktok.com/@scout2015", dict(last_run=time.time() - 3 * 3600, last_new=0, last_ok=False, fail_streak=3,
                                               last_error_kind="need_login",
                                               last_error="登录后查看更多作品（匿名访问受限）")),
    ("https://weibo.com/u/2803301701", dict(last_run=time.time() - 26 * 3600, last_new=0,
                                            images=True, videos=False, max_height=720,      # 仅图片 · 720p
                                            interval_hours=24, notify=False,                # 每天 · 不通知
                                            last_check=time.time() - 3 * 3600)),
]


def seed_subscriptions(w: MainWindow) -> None:
    for url, fields in SUBS:
        sub, _created = w.subs.add(url)
        if sub is None:
            step(f"skip unsubscribable {url}")
            continue
        sub.added = time.time() - 40 * 86400
        for k, v in fields.items():
            setattr(sub, k, v)
    w.subs.save()


def seed_health(w: MainWindow) -> None:
    now = time.time()
    r = H.ProbeResult
    w.health.add_run({
        "instagram": r(True, None, "ok", now - 86400, 4.1), "x": r(True, None, "ok", now - 86400, 3.6),
        "threads": r(True, None, "ok", now - 86400, 5.0), "weibo": r(True, None, "ok", now - 86400, 2.2),
        "bilibili": r(False, "transient", "HTTPSConnectionPool(host='api.bilibili.com'): Read timed out", now - 86400, 60.0),
        "douyin": r(True, None, "ok", now - 86400, 7.9), "tiktok": r(True, None, "ok", now - 86400, 6.4),
    }, now - 86400)
    w.health.add_run({
        "instagram": r(True, None, "ok", now - 3600, 3.8), "x": r(True, None, "ok", now - 3600, 3.1),
        "threads": r(True, None, "ok", now - 3600, 4.6), "weibo": r(True, None, "ok", now - 3600, 2.0),
        "bilibili": r(True, None, "ok", now - 3600, 2.9),
        "douyin": r(False, "rate_limited", "HTTP 429 Too Many Requests（抖音接口限流）", now - 3600, 9.5),
        "tiktok": r(False, "unsupported", "精简版不支持 TikTok 主页/合集，请使用完整版", now - 3600, 0.4),
    }, now - 3600)


LIBRARY = [
    # platform, author, posts: (date, id, n_images, caption, video)
    ("instagram", "nasa", [("20251031", "DQ7aBcDe", 2, "阿尔忒弥斯二号火箭运抵发射台 🚀 Artemis II rolls out to the pad", False),
                           ("20251030", "DQ4xk2Lm", 3, "来自国际空间站的日出 Sunrise from the ISS", False),
                           ("20251029", "DQ2PqRsT", 1, "木星大红斑新照 Jupiter's Great Red Spot", False),
                           ("20251027", "DQ0MnOpQ", 4, "", False),
                           ("20251025", "DPzXyWvU", 1, "韦布望远镜拍摄的创生之柱 Pillars of Creation", False),
                           ("20251022", "DPwKlMnO", 2, "", False),
                           ("20251020", "DPsGhIjK", 1, "月球南极陨石坑 Shackleton crater", False),
                           ("20251018", "DPqAbCdE", 6, "本周最佳图片合集 Best of the week", False)]),
    ("instagram", "natgeo", [("20251030", "DQ5aaa111", 1, "肯尼亚马赛马拉的狮群 Lions of the Maasai Mara", False),
                             ("20251028", "DQ3bbb222", 2, "冰岛极光 Aurora over Iceland", False),
                             ("20251024", "DPybbb333", 1, "", False),
                             ("20251021", "DPtccc444", 3, "亚马逊雨林航拍 Amazon from above", False)]),
    ("x", "elonmusk", [("20251031", "1984000000000000001", 1, "星舰第 12 次飞行测试 Starship flight 12", False),
                       ("20251029", "1983000000000000002", 2, "", False),
                       ("20251026", "1982000000000000003", 1, "Cybertruck 新配色", False),
                       ("20251023", "1981000000000000004", 1, "", False)]),
    ("threads", "zuck", [("20251030", "DQ5zYxWv", 1, "Meta 眼镜的新功能演示", False),
                         ("20251027", "DQ1tUvWx", 2, "", False),
                         ("20251024", "DPxRsTuV", 1, "周末冲浪 🏄", False)]),
    ("weibo", "人民日报", [("20251031", "5100000000000001", 3, "【早安】今天是 10 月的最后一天，愿你所有的努力都有回响。", False),
                           ("20251030", "5100000000000002", 1, "#杭州亚残运会# 开幕式现场", False),
                           ("20251029", "5100000000000003", 9, "九图回顾本周大事", False)]),
    ("bilibili", "老番茄", [("20251028", "BV1GJ411x7h7", 1, "《Lemon》翻唱 · 简介：第一次尝试日语歌，多多包涵", True),
                            ("20251021", "BV1xx411c7mD", 0, "【4K】东京街头 City Walk", True),
                            ("20251014", "BV1yy411c7mE", 0, "", True)]),
    ("douyin", "某位博主", [("20251031", "7430000000000000001", 0, "今天也要加油鸭 #日常 #vlog", True),
                            ("20251029", "7430000000000000002", 2, "家里的猫又拆家了 🐱", False),
                            ("20251026", "7430000000000000003", 1, "", False)]),
    ("tiktok", "scout2015", [("20251030", "7300000000000000001", 1, "weekend vibes ✨", False),
                             ("20251027", "7300000000000000002", 1, "", False)]),
]
PALETTES = [("#ff9a9e", "#fad0c4"), ("#a18cd1", "#fbc2eb"), ("#84fab0", "#8fd3f4"), ("#fccb90", "#d57eeb"),
            ("#5ee7df", "#b490ca"), ("#ffecd2", "#fcb69f"), ("#667eea", "#764ba2"), ("#f6d365", "#fda085"),
            ("#30cfd0", "#330867"), ("#2b5876", "#4e4376"), ("#c2e9fb", "#a1c4fd"), ("#f093fb", "#f5576c")]


def _draw_image(path: Path, seed: int, label: str) -> None:
    sizes = [(640, 400), (400, 640), (500, 500), (720, 405), (360, 540)]
    wdt, hgt = sizes[seed % len(sizes)]
    c1, c2 = PALETTES[seed % len(PALETTES)]
    img = QImage(wdt, hgt, QImage.Format_RGB32)
    p = QPainter(img)
    g = QLinearGradient(0, 0, wdt, hgt)
    g.setColorAt(0, QColor(c1))
    g.setColorAt(1, QColor(c2))
    p.fillRect(img.rect(), g)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255, 255, 255, 60))
    for i in range(3):
        d = 80 + 50 * ((seed + i) % 4)
        p.drawEllipse(QPoint((seed * 37 + i * 160) % wdt, (seed * 53 + i * 120) % hgt), d, d)
    p.setPen(QPen(QColor(0, 0, 0, 120), 2))
    p.setFont(QFont("Segoe UI", 20, QFont.Bold))
    p.drawText(img.rect().adjusted(16, 16, -16, -16), Qt.AlignBottom | Qt.AlignLeft, label)
    p.end()
    ext = path.suffix.lower()
    img.save(str(path), "JPG" if ext in (".jpg", ".jpeg") else "PNG", 85)


def _make_video(path: Path, seed: int) -> bool:
    """A real 1.5 s test video via the bundled ffmpeg (so the grid shows a true first-frame thumbnail);
    False (junk bytes written instead) when ffmpeg is unavailable."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        exe = None
    if exe:
        src = ["testsrc2=size=480x270:rate=10", "smptebars=size=270x480:rate=10", "testsrc=size=320x240:rate=10"][seed % 3]
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run([exe, "-y", "-v", "error", "-f", "lavfi", "-i", src, "-t", "1.5", "-pix_fmt", "yuv420p",
                            str(path)], check=True, timeout=30, creationflags=flags, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:  # noqa: BLE001
            pass
    path.write_bytes(b"\x00" * 4096)
    return False


_LIBRARY_SEEDED: dict[str, int] = {}


def seed_library(out_dir: str) -> int:
    """Write the synthetic download tree once per process (library + maintenance both need it)."""
    if out_dir in _LIBRARY_SEEDED:
        return _LIBRARY_SEEDED[out_dir]
    try:
        from cozone.engines.base import write_caption
    except Exception:  # noqa: BLE001
        write_caption = None
    n = 0
    seed = 0
    for platform, author, posts in LIBRARY:
        folder = Path(out_dir) / platform / author
        folder.mkdir(parents=True, exist_ok=True)
        for date, wid, n_img, caption, video in posts:
            stem = f"{date}_{wid}"
            k = 1
            for _ in range(n_img):
                _draw_image(folder / f"{stem}_{k}.{'png' if seed % 3 == 0 else 'jpg'}", seed, f"{author} · {wid[:8]}")
                seed += 1
                k += 1
            if video:
                _make_video(folder / f"{stem}_{k}.mp4", seed)
                seed += 1
            if caption and write_caption is not None:
                try:
                    write_caption(folder, stem, platform=platform, author=author, date=date,
                                  url=f"https://example.invalid/{platform}/{wid}", text=caption)
                except Exception:  # noqa: BLE001
                    pass
            n += 1
    _LIBRARY_SEEDED[out_dir] = n
    return n


# (platform, author, newest n, subscription): posts marked 「新」; NINE: the nine-picture 微博 post (大图浏览)
NEW_POSTS = (("instagram", "nasa", 3, "https://www.instagram.com/nasa/"),
             ("weibo", "人民日报", 2, "https://weibo.com/u/2803301701"))
NINE = "5100000000000003"


def seed_new(w: MainWindow) -> int:
    """v0.9: index the synthetic tree (once) and mark the newest posts of two subscribed authors 「新」, as their
    subscription's automatic update would (``new_src`` = the subscription key: the 订阅 window's 「新 N」 pill).
    Run in every theme pass, so a post the light pass showed in 大图浏览 is new again for the dark one."""
    if w.library is None:
        return 0
    from cozone.core.subscriptions import sub_key

    seed_library(OUT_DIR)
    if not w.library.stats()["items"]:
        w.library.scan(OUT_DIR)
    n = 0
    for platform, author, k, sub_url in NEW_POSTS:
        n += w.library.mark_new(w.library.item_ids(platform, author)[:k], src=sub_key(sub_url))
    return n


def _netscape(path: Path, domain: str, cookies: list[tuple[str, float]]) -> None:
    """A Netscape cookies.txt with *dummy* values (name / domain / expiry are all the dialog reads)."""
    lines = ["# Netscape HTTP Cookie File", "# synthetic – screenshots.py"]
    for name, exp in cookies:
        lines.append("\t".join([domain, "TRUE", "/", "TRUE", str(int(exp)), name, "x" * 12]))
    path.write_text("\n".join(lines) + "\n", "utf-8")


def seed_cookies(w: MainWindow) -> None:
    """Cookie 状态 rows covering every state: 正常 (Instagram) / 7 天内过期 (X) / 已过期 (微博) / 文件不存在
    (哔哩哔哩, a configured cookies.txt that is gone) / 由浏览器提供 (抖音) / 未配置 (Threads, TikTok)."""
    now = time.time()
    d = cookies_dir()
    _netscape(d / "instagram.txt", ".instagram.com",
              [("sessionid", now + 61 * 86400), ("ds_user_id", now + 61 * 86400), ("csrftoken", now + 365 * 86400),
               ("mid", now + 365 * 86400), ("ig_did", now + 365 * 86400)])
    _netscape(d / "x.txt", ".x.com", [("auth_token", now + 3 * 86400), ("ct0", now + 3 * 86400), ("twid", 0)])
    _netscape(d / "weibo.txt", ".weibo.com", [("SUB", now - 5 * 86400), ("SUBP", now - 5 * 86400), ("SCF", now + 86400)])
    w.s.cookies["bilibili"] = {"mode": "file", "browser": "firefox",
                               "file": os.path.join(os.environ["APPDATA"], "导出", "bilibili_cookies.txt")}
    w.s.cookies["douyin"] = {"mode": "browser", "browser": "firefox", "file": ""}
    for p in ("instagram", "x", "weibo", "threads", "tiktok"):
        w.s.cookies[p] = {"mode": "auto", "browser": "firefox", "file": ""}
    w.s.save()


def _age(path: Path, days: float) -> None:
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def seed_maintenance(out_dir: str) -> None:
    """Fake %APPDATA% content for 维护: a thumbnail cache, two old task-log days + a rotated app.log, stale
    .part files in the download tree and an old diagnostics bundle - so 清理 lists real sizes."""
    app = app_dir()
    thumbs = app / "thumbs"
    thumbs.mkdir(exist_ok=True)
    for i in range(14):
        (thumbs / f"{i:02d}{'ab' * 14}.jpg").write_bytes(b"\xff\xd8" + bytes(1800 + 97 * i))
    logs = app / "logs"
    for day, n in (("2025-09-28", 5), ("2025-10-03", 3)):
        d = logs / day
        d.mkdir(parents=True, exist_ok=True)
        for k in range(n):
            (d / f"task_{k:02d}.log").write_text("2025 … 下载完成\n" * 200, "utf-8")
        _age(d, 40)
    (logs / "app.log.1").write_text("rotated\n" * 4000, "utf-8")
    for rel in (("instagram", "nasa", "20251001_DPaBcDeF_1.jpg.part"), ("bilibili", "老番茄", "20250920_BV1a1b1c1d_1.fv.m4v"),
                ("bilibili", "老番茄", "20250920_BV1a1b1c1d_1.fa.m4a")):
        f = Path(out_dir, *rel)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(bytes(300_000 if rel[-1].endswith(".part") else 2_400_000))
        _age(f, 12)
    diag = app / "diagnostics"
    diag.mkdir(exist_ok=True)
    (diag / "cozone-diag-20250901-101500.zip").write_bytes(b"PK\x05\x06" + bytes(120_000))
    _age(diag / "cozone-diag-20250901-101500.zip", 45)


# ====================================================================== mechanical checks
def _fmt(c: QColor) -> str:
    return c.name()


def _css_color(widget: QWidget) -> QColor | None:
    m = re.search(r"(?<![-\w])color\s*:\s*(#[0-9a-fA-F]{6}|[A-Za-z]+)", widget.styleSheet() or "")
    if not m:
        return None
    c = QColor(m.group(1))
    return c if c.isValid() else None


def _ident(w: QWidget) -> str:
    name = w.objectName()
    text = ""
    for attr in ("text", "currentText", "title"):
        f = getattr(w, attr, None)
        if callable(f):
            try:
                text = str(f())
                break
            except Exception:  # noqa: BLE001
                pass
    text = " ".join(text.split())
    if len(text) > 40:
        text = text[:39] + "…"
    return f"{type(w).__name__}" + (f"#{name}" if name else "") + (f" “{text}”" if text else "")


def _in_viewport(w: QWidget) -> bool:
    p = w.parentWidget()
    while p is not None:
        gp = p.parentWidget()
        if isinstance(gp, QAbstractScrollArea) and p is gp.viewport():
            return True
        p = gp
    return False


def _is_rich(label: QLabel) -> bool:
    fmt = label.textFormat()
    if fmt == Qt.RichText:
        return True
    return fmt == Qt.AutoText and GuiQt.mightBeRichText(label.text())


def check_toolbar(top: QWidget) -> list[str]:
    out = []
    for btn in top.findChildren(QToolButton, "qt_toolbar_ext_button"):
        if btn.isVisible():
            tb = btn.parentWidget()
            buttons = [b for b in tb.findChildren(QToolButton) if b is not btn and b.isVisible()]
            last = max((b.geometry().right() for b in buttons), default=0)
            out.append(f"toolbar overflow button visible at x={btn.geometry().x()} (toolbar {tb.width()} px wide, "
                       f"sizeHint {tb.sizeHint().width()} px, last button ends at {last} px, window {top.width()} px)")
    return out


def check_text_fits(top: QWidget) -> list[str]:
    out = []
    for lab in top.findChildren(QLabel):
        if not lab.isVisible() or lab.pixmap() is not None and not lab.text():
            continue
        text = lab.text()
        if not text.strip():
            continue
        fm = lab.fontMetrics()
        avail_w = lab.contentsRect().width() - lab.indent() if lab.indent() > 0 else lab.contentsRect().width()
        elide = lab.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored     # self-eliding labels
        if lab.wordWrap() or _is_rich(lab):
            need_h = lab.heightForWidth(lab.width())
            if need_h > lab.height() + 1:
                out.append(f"{_ident(lab)}: wrapped text needs {need_h} px height, has {lab.height()} px")
            if not lab.wordWrap():
                need_w = lab.sizeHint().width()
                if need_w > lab.width():
                    out.append(f"{_ident(lab)}: rich text needs {need_w} px, has {lab.width()} px")
            continue
        lines = text.split("\n")
        adv = max(fm.horizontalAdvance(ln) for ln in lines)
        if adv > avail_w and not elide:          # self-eliding labels (SizePolicy.Ignored) end in … by design
            out.append(f"{_ident(lab)}: text {adv} px > label {avail_w} px")
        if len(lines) > 1 and fm.lineSpacing() * len(lines) > lab.height() + 1:
            out.append(f"{_ident(lab)}: {len(lines)} lines need {fm.lineSpacing() * len(lines)} px, has {lab.height()} px")
    for b in top.findChildren(QAbstractButton):
        if not b.isVisible() or not b.text().strip():
            continue
        need = b.sizeHint().width()
        if need > b.width():
            out.append(f"{_ident(b)}: needs {need} px (sizeHint), has {b.width()} px")
    for cb in top.findChildren(QComboBox):
        if not cb.isVisible():
            continue
        need = cb.sizeHint().width()
        if need > cb.width():
            out.append(f"{_ident(cb)}: longest item needs {need} px, has {cb.width()} px")
    for g in top.findChildren(QGroupBox):
        if g.isVisible() and g.title():
            need = g.fontMetrics().horizontalAdvance(g.title()) + 24
            if need > g.width():
                out.append(f"{_ident(g)}: title needs {need} px, has {g.width()} px")
    for tw in top.findChildren(QTabWidget):
        if not tw.isVisible():
            continue
        bar = tw.tabBar()
        for i in range(bar.count()):
            need = bar.fontMetrics().horizontalAdvance(bar.tabText(i)) + 16
            if need > bar.tabRect(i).width():
                out.append(f"tab “{bar.tabText(i)}”: needs {need} px, has {bar.tabRect(i).width()} px")
    for tv in top.findChildren(QTableView):
        if not tv.isVisible():
            continue
        h = tv.horizontalHeader()
        model = tv.model()
        if h is None or model is None or not h.isVisible():
            continue
        for i in range(model.columnCount()):
            if h.isSectionHidden(i):
                continue
            text = model.headerData(i, Qt.Horizontal, Qt.DisplayRole)
            if not text:
                continue
            need = h.fontMetrics().horizontalAdvance(str(text)) + 12
            if h.isSortIndicatorShown() and h.sortIndicatorSection() == i:
                need += 14
            size = h.sectionSize(i)
            if need > size:
                out.append(f"{_ident(tv)} header “{text}”: needs {need} px, column is {size} px")
    return out


def _sample_bg(img: QImage, rect: QRect, fg: QColor, dpr: float) -> QColor | None:
    pts = []
    x0, y0, x1, y1 = rect.left(), rect.top(), rect.right(), rect.bottom()
    xm, ym = (x0 + x1) // 2, (y0 + y1) // 2
    for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1), (xm, y0), (xm, y1), (x0, ym), (x1, ym)):
        px, py = int(x * dpr), int(y * dpr)
        if 0 <= px < img.width() and 0 <= py < img.height():
            pts.append(img.pixel(px, py) & 0xFFFFFF)
    if not pts:
        return None
    for rgb, _ in Counter(pts).most_common():
        c = QColor(rgb)
        if c.name() != fg.name():
            return c
    return QColor(pts[0])


def check_contrast(top: QWidget, img: QImage, dpr: float) -> list[str]:
    out = []
    widgets: list[QWidget] = [w for w in top.findChildren(QLabel) if w.isVisible() and w.text().strip()]
    widgets += [w for w in top.findChildren(QAbstractButton) if w.isVisible() and w.text().strip()]
    for w in widgets:
        group = QPalette.Active if w.isEnabled() else QPalette.Disabled
        if isinstance(w, QAbstractButton) and gui_theme.tier_of(w) == "primary" and w.isEnabled():
            fg = QColor("white")                              # QPushButton#primary / [tier="primary"]: white
        else:
            fg = _css_color(w)
            if fg is None:
                role = w.foregroundRole() if isinstance(w, QLabel) else QPalette.ButtonText
                if isinstance(w, QAbstractButton) and not hasattr(w, "isFlat"):
                    role = QPalette.WindowText                # check boxes draw with the window text
                fg = w.palette().color(group, role)
        pos = w.mapTo(top, QPoint(0, 0))
        rect = QRect(pos, w.size()).adjusted(1, 1, -2, -2)
        if rect.width() < 2 or rect.height() < 2:
            continue
        bg = _sample_bg(img, rect, fg, dpr)
        if bg is None:
            continue
        ratio = gui_app.contrast(fg, bg)
        if ratio < MIN_CONTRAST:
            out.append(f"{_ident(w)}: {_fmt(fg)} on {_fmt(bg)} = {ratio:.2f}:1" + ("（disabled）" if not w.isEnabled() else ""))
    return out


def check_bounds(top: QWidget) -> list[str]:
    out = []
    for w in top.findChildren(QWidget):
        if not w.isVisible() or w.isWindow() or _in_viewport(w):
            continue
        p = w.parentWidget()
        if p is None or p.isWindow() and p is not top and p.windowFlags() & Qt.Popup:
            continue
        g = w.geometry()
        pr = p.rect()
        over = (max(0, pr.left() - g.left()), max(0, pr.top() - g.top()),
                max(0, g.right() - pr.right()), max(0, g.bottom() - pr.bottom()))
        if any(over) and g.width() > 0 and g.height() > 0:
            out.append(f"{_ident(w)} {g.x()},{g.y()} {g.width()}×{g.height()} exceeds {_ident(p)} "
                       f"{pr.width()}×{pr.height()} by L{over[0]} T{over[1]} R{over[2]} B{over[3]} px")
    return out


def _white_runs(row: bytes, min_px: int) -> list[tuple[int, int]]:
    runs = []
    for m in re.finditer(rb"\xff{%d,}" % (min_px * 4), row):
        a = (m.start() + 3) // 4
        b = m.end() // 4
        if b - a >= min_px:
            runs.append((a, b))
    return runs


def check_white_rects(img: QImage, exclude: list[QRect], dpr: float, min_px: int = WHITE_MIN) -> list[str]:
    """Pure-white axis-aligned squares of at least min_px × min_px (device px) outside ``exclude`` (logical rects)."""
    if img.format() != QImage.Format_RGB32:
        img = img.convertToFormat(QImage.Format_RGB32)
    w, h = img.width(), img.height()
    bpl = img.bytesPerLine()
    buf = bytes(img.constBits())
    rows: dict[int, list[tuple[int, int]]] = {}
    for y in range(h):
        row = buf[y * bpl:y * bpl + w * 4]
        if row.find(b"\xff" * (min_px * 4)) >= 0:
            rows[y] = _white_runs(row, min_px)
    excl = [QRect(int(r.x() * dpr), int(r.y() * dpr), int(r.width() * dpr), int(r.height() * dpr)) for r in exclude]
    found: list[QRect] = []
    for y in sorted(rows):
        for a, b in rows[y]:
            if any(f.contains(a, y) for f in found):
                continue
            ca, cb, yy = a, b, y
            while yy + 1 in rows:
                nxt = [(max(ca, ra), min(cb, rb)) for ra, rb in rows[yy + 1] if min(cb, rb) - max(ca, ra) >= min_px]
                if not nxt:
                    break
                ca, cb = max(nxt, key=lambda t: t[1] - t[0])
                yy += 1
            if yy - y + 1 >= min_px:
                r = QRect(ca, y, cb - ca, yy - y + 1)
                if not any(e.contains(r) for e in excl):
                    found.append(r)
    return [f"white rectangle {r.width()}×{r.height()} px at ({r.x()}, {r.y()})" for r in found]


# ---------------------------------------------------------------------- (f) what was painted (v0.16)
MIN_EDGE = 3.0


def _fully_shown(w: QWidget) -> bool:
    return w.visibleRegion().boundingRect().size() == w.size()


def _around(img: QImage, dev: QRect, gap: int) -> QColor:
    """The most common colour just outside device rect ``dev`` (what the control sits on)."""
    pts = []
    for x in range(dev.left(), dev.right() + 1, max(1, dev.width() // 12)):
        pts += [(x, dev.top() - gap), (x, dev.bottom() + gap)]
    for y in range(dev.top(), dev.bottom() + 1, max(1, dev.height() // 6)):
        pts += [(dev.left() - gap, y), (dev.right() + gap, y)]
    seen = Counter(img.pixel(x, y) & 0xFFFFFF for x, y in pts if 0 <= x < img.width() and 0 <= y < img.height())
    return QColor(seen.most_common(1)[0][0]) if seen else QColor("#000000")


def check_edges(top: QWidget, img: QImage, dpr: float) -> list[str]:
    """Enabled check boxes (the indicator) and text / number / date boxes: the strongest pixel of their frame stands
    >= 3:1 out from what is around them (disabled controls are exempt)."""
    out = []
    for w in top.findChildren(QWidget):
        if not w.isVisible() or not w.isEnabled() or not _fully_shown(w):
            continue
        if isinstance(w, QCheckBox):
            opt = QStyleOptionButton()
            opt.initFrom(w)
            r = w.style().subElementRect(QStyle.SE_CheckBoxIndicator, opt, w)
            rect, kind = QRect(w.mapTo(top, r.topLeft()), r.size()), "check box"
        elif isinstance(w, (QLineEdit, QAbstractSpinBox, QPlainTextEdit, QTextEdit)):
            if isinstance(w, QLineEdit) and isinstance(w.parentWidget(), (QAbstractSpinBox, QComboBox)):
                continue                                  # the editor inside a spin box / editable combo
            if isinstance(w, (QTextEdit, QPlainTextEdit)) and w.isReadOnly() and w.frameShape() == 0:
                continue                                  # a frameless read-only text (a log): a label, not a box
            rect, kind = QRect(w.mapTo(top, QPoint(0, 0)), w.size()), "input"
        else:
            continue
        if rect.width() < 6 or rect.height() < 6:
            continue
        dev = PX.device_rect(rect, dpr)
        bg = _around(img, dev, max(2, round(2 * dpr)))
        ratio = PX.strongest_contrast(img, PX.ring(dev, max(1, round(dpr))), bg)
        if ratio < MIN_EDGE:
            out.append(f"{_ident(w)}: {kind} edge {ratio:.2f}:1 on {_fmt(bg)}")
    return out


def check_icons(top: QWidget, img: QImage, dpr: float) -> list[str]:
    """Every enabled button's icon, painted on what is around it: its strongest pixel >= 3:1."""
    out = []
    for b in top.findChildren(QAbstractButton):
        if not b.isVisible() or not b.isEnabled() or b.icon().isNull():
            continue
        size = b.iconSize()
        if size.width() < 4:
            continue
        dev = PX.device_rect(QRect(b.mapTo(top, QPoint(0, 0)), b.size()), dpr)
        inner = dev.adjusted(2, 2, -2, -2)
        seen = Counter(img.pixel(x, y) & 0xFFFFFF for x in range(inner.left(), inner.right() + 1, 2)
                       for y in range(inner.top(), inner.bottom() + 1, 2)
                       if 0 <= x < img.width() and 0 <= y < img.height())
        if not seen:
            continue
        bg = QColor(seen.most_common(1)[0][0])
        comp = PX.composite_icon(b.icon(), size.width(), bg, dpr=dpr, mode=QIcon.Normal)
        ink = PX.matching(comp, lambda c, bg=bg: PX.distance(c, bg) > 2)
        if not ink:
            continue
        ratio = PX.strongest_contrast(comp, ink, bg)
        if ratio < MIN_EDGE:
            label = b.text() or b.toolTip().split("\n")[0][:30] or b.objectName()
            out.append(f"{type(b).__name__} “{label}”: icon {ratio:.2f}:1 on {_fmt(bg)}")
    return out


def check_selected_rows(top: QWidget, img: QImage, dpr: float) -> list[str]:
    """A selected table row is one band: no thin base-coloured vertical line through it (Qt's transparent grid
    left the base colour between the cells).  Cells with a widget of their own (a button) are not looked at."""
    out = []
    thin = max(2, round(2 * dpr))
    for tv in top.findChildren(QTableView):
        model, sm = tv.model(), tv.selectionModel()
        if not tv.isVisible() or model is None or sm is None:
            continue
        vp = tv.viewport()
        base = vp.palette().color(QPalette.Base)
        rows = sorted({i.row() for i in sm.selectedIndexes()})[:8]
        for r in rows:
            band, skip = QRect(), []
            for c in range(model.columnCount()):
                if tv.isColumnHidden(c):
                    continue
                cell = tv.visualRect(model.index(r, c))
                band = band.united(cell)
                if tv.indexWidget(model.index(r, c)) is not None:
                    skip.append(PX.device_rect(QRect(vp.mapTo(top, cell.topLeft()), cell.size()), dpr))
            band = band.intersected(vp.rect())
            if band.height() < 8 or band.width() < 8:
                continue
            dev = PX.device_rect(QRect(vp.mapTo(top, band.topLeft()), band.size()), dpr)
            y0, y1 = dev.top() + thin, min(dev.bottom() - thin, img.height() - 1)
            xs = [x for x in range(dev.left() + 2, min(dev.right() - 1, img.width()))
                  if not any(s.left() <= x <= s.right() for s in skip)
                  and all(PX.near(QColor(img.pixel(x, y)), base, 3) for y in range(y0, y1 + 1))]
            lines = [(a, b) for a, b in PX.runs(xs) if b - a + 1 <= thin]
            if lines:
                out.append(f"{_ident(tv)}: a base-coloured line ({_fmt(base)}) through selected row {r} "
                           f"at x={lines[0][0]}")
    return out


def check_progress_cells(top: QWidget, img: QImage, dpr: float) -> list[str]:
    """The 进度 cells of the task table: a bar with a known share fills from the LEFT (no filled run wider than its
    share of the cell - the v0.15 bar grew from the bottom across the whole width) in the colour of the task's
    status (main window; G1 paints these cells)."""
    from cozone.core import task_display as TD
    from cozone.gui import task_model as TMOD

    out = []
    for tv in top.findChildren(QTableView):
        proxy = tv.model()
        if not tv.isVisible() or not isinstance(proxy, TMOD.TaskFilterProxy):
            continue
        vp = tv.viewport()
        sel = {i.row() for i in tv.selectionModel().selectedIndexes()} if tv.selectionModel() else set()
        for r in range(proxy.rowCount()):
            st = proxy.task_at(r)
            cell = tv.visualRect(proxy.index(r, TMOD.COL_PROGRESS)).intersected(vp.rect())
            if st is None or cell.height() < 8 or cell.width() < 30:
                continue
            value = TD.progress_value(st)
            status = TD.display_status(st)
            if TD.progress_mode(st) not in ("ratio", "final") or value is None or not 0.08 <= value <= 0.92:
                continue
            want = PX.hue_class(gui_theme.progress_fill(gui_theme.STATUS_ROLE.get(status, "muted"), r in sel))
            if want == "gray":
                continue
            dev = PX.device_rect(QRect(vp.mapTo(top, cell.topLeft()), cell.size()), dpr)
            # (a selected row: the selection and the track under it are no fill - both read as blue in dark)
            plain = (gui_theme.token("sel"), gui_theme.track_color(True)) if r in sel else ()
            ink = [(x, y) for x in range(dev.left(), min(dev.right() + 1, img.width()))
                   for y in range(dev.top(), min(dev.bottom() + 1, img.height()))
                   if PX.hue_class(QColor(img.pixel(x, y))) != "gray"
                   and not any(PX.near(QColor(img.pixel(x, y)), c, 8) for c in plain)]
            name = f"{TMOD.label_platform(st.spec.platform)} {TD.LABELS.get(status, status)} {value:.0%}"
            if not ink:
                out.append(f"{_ident(tv)} 进度 “{name}”: no coloured fill")
                continue
            got = PX.dominant_class(QColor(img.pixel(x, y)) for x, y in ink)
            if got != want:
                out.append(f"{_ident(tv)} 进度 “{name}”: fill is {got}, the status colour is {want}")
            by_row: dict[int, list[int]] = {}
            for x, y in ink:
                by_row.setdefault(y, []).append(x)
            widest = max(b - a + 1 for xs in by_row.values() for a, b in PX.runs(xs))
            left = min(x for x, _y in ink)
            if widest > (value + 0.12) * dev.width():
                out.append(f"{_ident(tv)} 进度 “{name}”: a filled run of {widest} of {dev.width()} px - the bar does "
                           "not fill from left to right")
            elif left > dev.left() + 0.2 * dev.width():
                out.append(f"{_ident(tv)} 进度 “{name}”: the fill starts at {left - dev.left()} px, not at the left")
    return out


def check_painted(top: QWidget, img: QImage, dpr: float) -> list[str]:
    """(f) v0.16: what was painted (module docstring)."""
    return (check_progress_cells(top, img, dpr) + check_edges(top, img, dpr) + check_icons(top, img, dpr)
            + check_selected_rows(top, img, dpr))


def theme_color_checks(theme: str) -> list[str]:
    """Palette-level: every semantic colour against the window / base / alternate-base of the theme."""
    out = []
    pal = QApplication.palette()
    dark = theme == "dark"
    bgs = {"window": pal.color(QPalette.Window), "base": pal.color(QPalette.Base),
           "alternate-base": pal.color(QPalette.AlternateBase)}
    pairs = {"badge_fg": "badge_bg", "thumb_fg": "thumb_bg"}
    for name, (light, darkc) in gui_app.SEMANTIC_COLORS.items():
        c = QColor(darkc if dark else light)
        if name in ("badge_bg", "thumb_bg", "video_mark"):
            continue
        if name in pairs:
            bg = gui_app.ui_color(pairs[name], dark)
            ratio = gui_app.contrast(c, bg)
            if ratio < MIN_CONTRAST:
                out.append(f"SEMANTIC_COLORS[{name}] {c.name()} on {pairs[name]} {bg.name()} = {ratio:.2f}:1")
            continue
        for bname, bg in bgs.items():
            ratio = gui_app.contrast(c, bg)
            if ratio < MIN_CONTRAST:
                out.append(f"SEMANTIC_COLORS[{name}] {c.name()} on {bname} {bg.name()} = {ratio:.2f}:1")
    try:
        from cozone.gui import health_dialog as hd
        from cozone.gui import subscriptions_dialog as subd
        hard = {"subscriptions_dialog.status_colors red": subd.status_colors(pal)[0],
                "subscriptions_dialog.status_colors amber": subd.status_colors(pal)[1],
                "health_dialog.status_colors ok": hd.status_colors(pal)[0],
                "health_dialog.status_colors failed": hd.status_colors(pal)[1]}
        for name, c in hard.items():
            for bname in ("base", "alternate-base"):
                ratio = gui_app.contrast(c, bgs[bname])
                if ratio < MIN_CONTRAST:
                    out.append(f"{name} {c.name()} on {bname} {bgs[bname].name()} = {ratio:.2f}:1")
    except Exception as e:  # noqa: BLE001
        out.append(f"(hard-coded table colours not checked: {e})")
    for role, bg_role in ((QPalette.WindowText, QPalette.Window), (QPalette.Text, QPalette.Base),
                          (QPalette.ButtonText, QPalette.Button), (QPalette.PlaceholderText, QPalette.Window),
                          (QPalette.PlaceholderText, QPalette.Base), (QPalette.HighlightedText, QPalette.Highlight),
                          (QPalette.Link, QPalette.Window)):
        ratio = gui_app.contrast(pal.color(role), pal.color(bg_role))
        if ratio < MIN_CONTRAST:
            out.append(f"palette {role.name} {pal.color(role).name()} on {bg_role.name} {pal.color(bg_role).name()} = {ratio:.2f}:1")
    ratio = gui_app.contrast(QColor("white"), QColor(gui_app.ACCENT))
    if ratio < MIN_CONTRAST:
        out.append(f"primary button: white on ACCENT {gui_app.ACCENT} = {ratio:.2f}:1")
    return out


# ====================================================================== grabbing
class Shots:
    def __init__(self, out: Path, theme: str):
        self.out = out / theme
        self.out.mkdir(parents=True, exist_ok=True)
        self.theme = theme
        self.results: dict[str, dict] = {}
        self.sizes: dict[str, tuple[int, int, int]] = {}

    def grab(self, top: QWidget, name: str, size: tuple[int, int] | None, exclude: list[QRect] | None = None,
             toolbar: bool = False, settle: float = 0.15) -> Path:
        if size is not None:
            top.resize(*size)
        pump(settle)
        name += SCALE_TAG                         # (v0.16: --scale 1.5 -> main@150.png)
        pm = top.grab()
        img = pm.toImage().convertToFormat(QImage.Format_RGB32)
        dpr = float(pm.devicePixelRatio()) or 1.0
        path = self.out / f"{name}.png"
        if not pm.save(str(path), "PNG"):
            raise RuntimeError(f"could not save {path}")
        self.sizes[name] = (img.width(), img.height(), os.path.getsize(path))
        res = {
            "a_toolbar": check_toolbar(top) if toolbar else None,
            "b_text_fits": check_text_fits(top),
            "c_contrast": check_contrast(top, img, dpr),
            "d_bounds": check_bounds(top),
            "e_white": check_white_rects(img, exclude or [], dpr) if self.theme == "dark" else None,
            "f_painted": check_painted(top, img, dpr),
            "size": [top.width(), top.height()],
        }
        if size is not None and (top.width(), top.height()) != tuple(size):
            msh = top.minimumSizeHint()
            note = (f"window could not take the requested {size[0]}×{size[1]}: it is {top.width()}×{top.height()} "
                    f"(minimumSizeHint {msh.width()}×{msh.height()}, minimumSize {top.minimumWidth()}×{top.minimumHeight()})")
            (res["a_toolbar"] if toolbar else res["d_bounds"]).append(note)
        self.results[name] = res
        n = sum(len(v) for k, v in res.items() if isinstance(v, list) and k != "size")
        step(f"{self.theme}/{name}.png {img.width()}×{img.height()} ({self.sizes[name][2] // 1024} KB) – {n} finding(s)")
        return path


def build_main(theme: str) -> MainWindow:
    s = Settings.load()
    s.out_dir = OUT_DIR
    s.theme = theme
    s.check_updates = False                   # no background version check
    s.health_probe = True
    s.sub_auto_hours = 6
    s.sub_last_auto_run = time.time() - 2 * 3600
    s.speed_limit_kb = 2048
    s.window_enabled = True
    s.window_start, s.window_end = closed_window()
    s.captions = True
    s.save()
    w = MainWindow(s)
    return w


def app_font() -> None:
    """The app font as ``gui.app.run_gui`` sets it - after the theme (``apply_theme`` sets the Fusion style, which
    resets the font: set before it, the tables rendered in the platform font and hid clipped cells).  v0.16:
    ``gui.theme.apply_font`` (Segoe UI Variable Text, then Microsoft YaHei UI)."""
    gui_theme.apply_font(QApplication.instance())


def shoot_theme(theme: str, out: Path, only: set[str]) -> Shots:
    gui_theme.bootstrap(QApplication.instance(), theme)       # (v0.16: the app's own start-up path)
    shots = Shots(out, theme)
    shots.results["_theme"] = {"palette": theme_color_checks(theme)}
    w = build_main(theme)
    w.setWindowTitle(w.windowTitle())
    show_hidden(w)
    w.resize(*FULL)
    pump(0.1)
    # v0.16: the scenes (tests/gui_scripts/scenes): main seeds the window, then the dialogs, bulk and safety scenes
    ctx = scenes.Context(sh=sys.modules[__name__], w=w, shots=shots, theme=theme, only=only)
    for scene in scenes.modules():
        scene.shoot(ctx)

    try:
        w.sched.shutdown()
    except Exception as e:  # noqa: BLE001
        step(f"scheduler shutdown: {e}")
    w.close()
    pump(0.1)
    return shots


# ====================================================================== README
CHECK_KEYS = [("a_toolbar", "a 工具栏不溢出"), ("b_text_fits", "b 文字放得下"), ("c_contrast", "c 对比度 ≥ 3:1"),
              ("d_bounds", "d 不超出父控件"), ("e_white", "e 深色无纯白块"), ("f_painted", "f 画出来的图形")]
WINDOW_TITLES = {
    **scenes.titles(),                    # (v0.16: each scene module names its PNGs; the entries below are v0.15's)
    "main": "主窗口 1280×800（13 个任务、通知条警告、筛选行）", "main@1000x640": "主窗口 1000×640（默认尺寸）",
    "settings_general": "设置 → 常规", "settings_concurrency": "设置 → 并发与速度", "settings_cookie": "设置 → 登录 / Cookie", "settings_quality": "设置 → 画质与大小",
    "settings_network": "设置 → 网络",                                                                    # (known (e))
    "settings_bt": "设置 → BT 下载", "settings_youtube": "设置 → YouTube",                                # (v0.14)
    "subscriptions": "订阅更新（4 个订阅，连续失败 3 / 1）", "health": "平台状态（正常 / 限流 / 当前版本不支持）",
    "library_list": "已下载内容 · 列表（含 5 条「新」）",
    "library_grid": "已下载内容 · 网格（「新」角标）",
    "library_new": "已下载内容 · 新内容（订阅自动更新带来、还没看过的作品）",
    "viewer": "大图浏览（九图作品第 2 / 9 张，收藏 + 标签）", "update": "内核更新（空闲）",
    "login_manual": "登录（精简版 ManualLoginDialog）", "login_manager": "登录管理（精简版）",
    "cookie": "Cookie 状态（正常 / 7 天内过期 / 已过期 / 文件不存在 / 浏览器 / 未配置）",
    "maintenance_storage": "维护 → 存储占用（8 个平台的占比条 + 表格）", "maintenance_cleanup": "维护 → 清理（缩略图 / .part / 旧日志 / 旧诊断包）",
    "maintenance_diag": "维护 → 诊断",
}


def _title(name: str) -> str:
    base, _, suffix = name.partition("@")
    t = WINDOW_TITLES.get(name) or WINDOW_TITLES.get(base, name)
    if suffix == "default":
        t += "（对话框默认尺寸）"
    return t


def write_readme(out: Path, themes: list[str], all_results: dict[str, Shots], platform: str, hidpi: bool) -> Path:
    path = out / "README.md"
    manual = ""
    if path.exists():
        old = path.read_text("utf-8")
        if MANUAL_START in old and MANUAL_END in old:
            manual = old.split(MANUAL_START, 1)[1].split(MANUAL_END, 1)[0]
    if not manual.strip():
        manual = "\n（由人工填写：通过了机械检查但看起来仍值得再看一眼的地方。）\n"
    names: list[str] = []
    for sh in all_results.values():
        for n in sh.results:
            if not n.startswith("_") and n not in names:
                names.append(n)
    total_png = sum(len(sh.sizes) for sh in all_results.values())
    total_kb = sum(sz[2] for sh in all_results.values() for sz in sh.sizes.values()) // 1024
    L = []
    L.append("# COZONE 界面截图与机械检查（v0.7 深色 / 浅色）\n")
    L.append(f"由 `tests/gui_scripts/screenshots.py` 生成于 {time.strftime('%Y-%m-%d %H:%M')}；"
             f"QPA 平台 `{platform}`（窗口以 `WA_DontShowOnScreen` 隐藏渲染，真实字体），"
             f"{'保留屏幕 DPR' if hidpi else '1 设备像素 = 1 逻辑像素（96 DPI）'}；"
             f"共 {total_png} 张 PNG，约 {total_kb / 1024:.1f} MB。\n")
    L.append("重新生成：`$env:PYTHONPATH = (Get-Location); python -X utf8 tests/gui_scripts/screenshots.py`"
             "（`--only main,library`、`--themes dark`、`--out <dir>` 可选；不联网、不碰真实 %APPDATA%）。\n")
    L.append("## 截图索引\n")
    L.append("同一窗口浅色在左、深色在右；点开看原图（1280×800，对话框另有一张默认尺寸 `@default`）。"
             "Cookie 状态与维护对话框的数据是脚本合成的（假 cookies.txt、假下载目录与假 %APPDATA%）。\n")
    L.append("| 窗口 | " + " | ".join({"light": "浅色", "dark": "深色"}.get(t, t) for t in themes) + " |")
    L.append("|---|" + "---|" * len(themes))
    for n in names:
        cells = []
        for t in themes:
            rel = f"{t}/{n}.png"
            cells.append(f'<a href="{rel}"><img src="{rel}" width="440" alt="{t}/{n}"></a>' if (out / rel).exists() else "—")
        L.append(f"| {_title(n)}<br><code>{n}.png</code> | " + " | ".join(cells) + " |")
    L.append("")
    L.append("## 机械检查\n")
    L.append("- **(a)** 默认宽度下工具栏没有出现溢出按钮 `qt_toolbar_ext_button`（只对主窗口）。")
    L.append("- **(b)** 每个可见 QLabel / 按钮 / 下拉框 / 表头 / 标签页的文字放得下：`fontMetrics().horizontalAdvance(text) <= width()`"
             "（自动换行的标签比较 `heightForWidth`；只有自己做省略号处理、`SizePolicy.Ignored` 的两个标签允许省略）。")
    L.append(f"- **(c)** 每个可见 QLabel / 按钮的文字色与截图里控件边缘采样到的背景色对比度 ≥ {MIN_CONTRAST:.0f}:1（`gui.app.contrast`，"
             "文字色取样式表 `color:` 或生效的调色板角色）；另外对每个主题整体检查 `SEMANTIC_COLORS`、订阅 / 平台状态表格的硬编码颜色和调色板角色对。")
    L.append("- **(d)** 没有可见控件超出其父控件的矩形（滚动区域 viewport 内的子控件除外）。")
    L.append(f"- **(e)** 深色：截图里没有 ≥ {WHITE_MIN}×{WHITE_MIN} px 的纯白 `#ffffff` 矩形（网格视图的缩略图格子除外）；浅色不检查。")
    L.append("- **(f)** v0.16，量画出来的图形：任务表进度格的填充从左边开始、低于 100 % 时没有填满整行、"
             f"颜色是状态色；可用的勾选框和输入框的边、每个可用按钮的图标与周围的对比度 ≥ {MIN_EDGE:.0f}:1；"
             "选中的表格行里没有底色竖线。\n")
    L.append("✅ = 无发现；❌ n = n 条发现（详情见下）；— = 不适用。\n")
    L.append("| 窗口 | 主题 | " + " | ".join(k for _, k in CHECK_KEYS) + " |")
    L.append("|---|---|" + "---|" * len(CHECK_KEYS))
    for n in names:
        for t in themes:
            sh = all_results.get(t)
            res = sh.results.get(n) if sh else None
            if res is None:
                continue
            cells = []
            for key, _ in CHECK_KEYS:
                v = res.get(key)
                cells.append("—" if v is None else ("✅" if not v else f"❌ {len(v)}"))
            L.append(f"| `{n}` | {t} | " + " | ".join(cells) + " |")
    L.append("")
    L.append("### 主题级颜色检查（SEMANTIC_COLORS / 硬编码表格色 / 调色板角色）\n")
    for t in themes:
        sh = all_results.get(t)
        pal = (sh.results.get("_theme", {}).get("palette") if sh else None) or []
        L.append(f"- **{t}**：" + ("全部 ≥ 3:1" if not pal else "<br>".join("❌ " + x for x in pal)))
    L.append("")
    L.append("### 发现清单\n")
    any_v = False
    for t in themes:
        sh = all_results.get(t)
        if sh is None:
            continue
        for n in names:
            res = sh.results.get(n)
            if not res:
                continue
            items = [(k, v) for k, _ in CHECK_KEYS for v in [res.get(k)] if v]
            if not items:
                continue
            any_v = True
            L.append(f"**{t}/{n}.png**\n")
            for k, v in items:
                for line, cnt in Counter(v).items():            # identical findings (7 combos …) collapse to one line
                    L.append(f"- ({k[0]}) {line}" + (f" — ×{cnt}" if cnt > 1 else ""))
            L.append("")
    if not any_v:
        L.append("没有发现。\n")
    L.append("## 值得人工看一眼\n")
    L.append(MANUAL_START + manual.rstrip() + "\n" + MANUAL_END + "\n")
    path.write_text("\n".join(L), "utf-8")
    return path


# ====================================================================== main
def main() -> int:
    out = Path(ARGS.out).resolve()
    themes = [t for t in ARGS.themes.split(",") if t in THEMES]
    only = set(ARGS.only.split(",")) & set(WINDOWS) if ARGS.only else set(WINDOWS)
    app = QApplication(sys.argv)
    app.setApplicationName("COZONE")
    gui_app.install_qt_translations(app)          # v0.17: Qt's own buttons read 确定 / 取消 / 是 / 否, as in the app
    if ARGS.readme_only:
        data = json.loads((out / "checks.json").read_text("utf-8"))
        loaded: dict[str, Shots] = {}
        for t, d in data.items():
            sh = Shots(out, t)
            sh.sizes = {k: tuple(v) for k, v in d["sizes"].items()}
            sh.results = d["results"]
            loaded[t] = sh
        p = write_readme(out, [t for t in THEMES if t in loaded], loaded, ARGS.platform, ARGS.hidpi)
        print(f"SCREENSHOTS OK: README rebuilt -> {p}", flush=True)
        return 0
    app_font()
    step(f"APPDATA={os.environ['APPDATA']}  platform={ARGS.platform}  out={out}  themes={themes}  windows={sorted(only)}")
    all_results: dict[str, Shots] = {}
    for i, theme in enumerate(themes):
        if i:
            fresh_home()                          # (known (d): each theme starts from a clean %APPDATA%)
        step(f"===== theme {theme}  APPDATA={os.environ['APPDATA']}")
        all_results[theme] = shoot_theme(theme, out, only)
    data = {t: {"sizes": sh.sizes, "results": sh.results} for t, sh in all_results.items()}
    # (v0.16: a --scale run keeps its own results next to the 100 % ones: checks@150.json, no README)
    (out / f"checks{SCALE_TAG}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    if not ARGS.no_readme and not SCALE_TAG:
        write_readme(out, themes, all_results, ARGS.platform, ARGS.hidpi)
    n_png = sum(len(sh.sizes) for sh in all_results.values())
    n_find = sum(len(v) for sh in all_results.values() for r in sh.results.values()
                 for k, v in r.items() if isinstance(v, list) and k != "size")
    print(f"SCREENSHOTS OK: {n_png} png, {n_find} findings -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        code = 1
    sys.stdout.flush()
    sys.stderr.flush()
    end_process(code)             # preserve failures without running unsafe Qt DLL detach callbacks
