"""Scene ``main`` (G1): the main window in direction A with the seeded tasks plus the v0.16 rows - a profile still
being read (count mode), one finding its files (获取中), 不完整 and 部分失败 rows - a paused platform (its chip
says 「已暂停」) and the 「内核」 update badge in the main shots only, and a warn notice.

Shots: 1280×800, 1180×760 and 1000×640 with an empty link box (the visible-row targets), the 「下载选项」 card open
with links in the box, the log drawer open, and a platform filter with the scoped toolbar texts; at ``--scale 1.5``
``main`` is the maximised window of a 150 % screen (1707×1019), and ``main@853x1019`` (v0.17) is the same screen's
half: the toolbar does not fit there, its overflow button shows.  ``prepare`` seeds the window every later scene
builds on (subscriptions, health, tasks) - also when the main window itself is not rendered.  The visible task rows
of each shot go to checks.json as ``_g1_rows``."""
from __future__ import annotations

import time

WINDOWS = ("main",)
TITLES = {
    "main": "主窗口 1280×800（方向 A：进度条、状态胶囊、两行筛选条、平台暂停徽标、内核角标）",
    "main@1180x760": "主窗口 1180×760",
    "main@1000x640": "主窗口 1000×640（筛选条换成两行）",
    "main@853x1019": "主窗口 853×1019（150 % 屏幕的半屏：工具栏放不下，右端是溢出按钮）",
    "main_options": "主窗口：「下载选项」弹出层（输入框里有两个链接）",
    "main_log": "主窗口：展开的日志抽屉",
    "main_filtered": "主窗口：只看 Instagram，按钮写明范围",
}
SIZES = {"main@1180x760": (1180, 760), "main@1000x640": (1000, 640)}
MAX_150 = (1707, 1019)              # a maximised window on the user's 150 % screen (logical px)
HALF_150 = (853, 1019)              # ... and snapped to half of it: the toolbar overflows (--scale 1.5 only)
ROW_TARGETS = {"main": 14, "main@1180x760": 13, "main@1000x640": 8, "main@150": 21}


def _extra_rows(sh, w) -> list:
    """The v0.16 rows the seed lacks: a profile finding its first files (获取中) and one still being read."""
    from cozone.core.models import TaskSpec
    from cozone.core.router import classify
    from cozone.core.scheduler import RUNNING, TaskState

    out = []
    for url, fields in (("https://x.com/spacecat_daily", dict(total=0)),
                        ("https://www.instagram.com/travel.lens/",
                         dict(total=1830, ok=1702, skip=118, fail=0, cur_name="20251102_DQ9aBcDe_1.jpg",
                              cur_done=1_100_000, cur_total=2_400_000, speed=1_200_000.0,
                              folder=r"D:\下载\COZONE\instagram\travel.lens"))):
        r = classify(url)
        spec = TaskSpec(url=r.url, platform=r.platform.value, kind=r.kind.value, out_dir=w.s.out_dir,
                        options=w._task_options(r.platform.value, 10))
        st = TaskState(spec)
        st.status = RUNNING
        for k, v in fields.items():
            setattr(st, k, v)
        st.started = time.time() - 120
        st.last_bytes_at = time.monotonic()
        w._sub_skip.add(st.id)
        w.sched.restore(st)
        out.append(st)
    return out


def prepare(ctx) -> None:
    """The main window's content: subscriptions, health runs, the tasks, two notices."""
    sh, w = ctx.sh, ctx.w
    from cozone.core import health as H
    from cozone.core.scheduler import RUNNING

    sh.seed_subscriptions(w)
    sh.seed_health(w)
    states = sh.seed_tasks(w)
    states += _extra_rows(sh, w)
    w.notify("订阅自动更新完成：3 个订阅，新增 14 个文件", timeout_ms=0)
    w.notify(H.failure_text("douyin", H.ProbeResult(False, "rate_limited", "HTTP 429")), title="平台探测", level="warn")
    w.sched.poke()
    sh.pump(1.3)                                  # one scheduler tick: queued tasks get 等待下载时段
    for st in states:
        if st.status == RUNNING:
            st.last_bytes_at = time.monotonic()
    w._update_status()
    w._facets_refresh()
    w.model.refresh_running()
    for r in range(w.proxy.rowCount()):
        if w.proxy.task_at(r) is states[1]:       # (a selected ratio row: the bilibili single work at 35 %)
            w.table.selectRow(r)
            break
    sh.pump(0.2)
    ctx.states = states


def _rows(w) -> int:
    return w.table.viewport().height() // max(1, w.table.verticalHeader().defaultSectionSize())


def _live(sh, w, states) -> None:
    from cozone.core.scheduler import RUNNING

    for st in states:
        if st.status == RUNNING:
            st.last_bytes_at = time.monotonic()
    w._update_status()
    w.model.refresh_running()
    sh.pump(0.1)


def shoot(ctx) -> None:
    prepare(ctx)
    sh, w = ctx.sh, ctx.w
    if "main" not in ctx.only:
        return
    scale = float(getattr(sh.ARGS, "scale", 1.0) or 1.0)
    rows: dict = {}
    # the main shots only (the other scenes build on the same window): a paused platform and the 内核 badge
    w.sched.pause_platform("tiktok")              # (the TikTok chip shows 「已暂停」; no TikTok task is active)
    w._set_update_badge(True)
    w._facets_refresh()
    w.input.clear()
    _live(sh, w, ctx.states)
    main_size = MAX_150 if scale > 1.01 else sh.FULL
    ctx.shots.grab(w, "main", main_size, toolbar=True)
    rows["main" + sh.SCALE_TAG] = _rows(w)
    for name, size in SIZES.items():
        _live(sh, w, ctx.states)
        ctx.shots.grab(w, name, size, toolbar=True)
        rows[name + sh.SCALE_TAG] = _rows(w)
    if scale > 1.01:
        # half of the 150 % screen: the overflow button is expected here (no toolbar check)
        name = "main@%dx%d" % HALF_150
        _live(sh, w, ctx.states)
        ctx.shots.grab(w, name, HALF_150)
        rows[name + sh.SCALE_TAG] = _rows(w)
    # the 下载选项 card with two links in the box (the box grows, the 识别到 line shows)
    w.resize(*sh.FULL)
    w.input.setPlainText("https://www.instagram.com/natgeo/\nhttps://www.bilibili.com/video/BV1xx411c7mD")
    w.cb_date.setChecked(True)
    sh.pump(0.2)
    w._toggle_options()
    _live(sh, w, ctx.states)
    ctx.shots.grab(w, "main_options", sh.FULL, toolbar=True)
    w.options_flyout.dismiss()
    w.cb_date.setChecked(False)
    w.input.clear()
    # the log drawer open on the selected task
    w._set_log_open(True)
    _live(sh, w, ctx.states)
    ctx.shots.grab(w, "main_log", sh.FULL, toolbar=True)
    w._set_log_open(False)
    # a platform filter: the scoped 重试失败 / 清除完成
    w.platform_facets.set_selection({"instagram"})
    w._facets_refresh()
    _live(sh, w, ctx.states)
    ctx.shots.grab(w, "main_filtered", sh.FULL, toolbar=True)
    w._clear_filter()
    # (the pause ends without touching a task: pause_platform paused none)
    with w.sched._lock:
        w.sched._platform_pauses.pop("tiktok", None)
    w._save_platform_pauses()
    w._set_update_badge(False)
    w._facets_refresh()
    w.resize(*sh.FULL)
    sh.pump(0.1)
    ctx.shots.results["_g1_rows"] = {"rows": rows, "targets": ROW_TARGETS}
