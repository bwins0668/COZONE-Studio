"""Scene ``safety`` (G4): the login / platform safety notices and the 「我使用的平台」 lists.

Runs last (``scenes.ORDER``) on the seeded window, which it changes: it keeps only the Instagram / 抖音 tasks, ends the
seeded pauses and cooldowns and sets 我使用的平台 to Instagram, 抖音 and YouTube - the user's case - before it
renders 设置 (常规's 我使用的平台 and 并发与速度), 登录管理, Cookie 状态 and 平台状态 with the other platforms behind
「显示全部平台（N）」, then the main window with the login notice of three Instagram tasks and the automatic-pause
notice.
"""
from __future__ import annotations

import time

WINDOWS: tuple[str, ...] = ("safety",)
TITLES: dict[str, str] = {
    "settings_my_platforms": "设置 → 常规 → 我使用的平台（自动选出 Instagram、抖音、YouTube）",
    "settings_mine": "设置 → 并发与速度：只显示我使用的平台，其余收在「显示全部平台（6）」",
    "login_manager_mine": "登录管理：只显示我使用的平台",
    "cookie_mine": "Cookie 状态：只显示我使用的平台",
    "health_mine": "平台状态：只显示我使用的平台，Instagram 不自动探测（选中它点「探测一次」）",
    "safety_login": "三个 Instagram 任务需要登录：一条提示，「登录 Instagram 并重试」",
    "safety_pause": "Instagram 多次跳回首页被自动暂停：常驻提示带「继续本平台」",
}
MINE = ("instagram", "douyin")                     # the platforms whose tasks stay (YouTube: a subscription)


def _user_case(sh, w) -> None:
    """Only Instagram / 抖音 tasks, no pause / cooldown / rest / hold; what is in use is the user's own case (the
    seeds of the other scenes - library, logins, subscriptions - span every platform): Instagram, 抖音, YouTube."""
    from cozone.core import login_guard

    for p in list(w.sched.paused_platforms()):
        w.sched.resume_platform(p)
    with w.sched._lock:
        w.sched.cooldown_until.clear()
        w.sched.rest_until.clear()
    for p in list(w.sched.held_platforms()):
        try:
            login_guard.release(p)
        except Exception:  # noqa: BLE001
            pass
        w.sched.release_verify(p)
    w._forget({t.id for t in list(w.sched.tasks.values()) if t.spec.platform not in MINE})
    w.s.my_platforms = "auto"
    w._used_platforms = lambda: frozenset({"instagram", "douyin", "youtube"})
    sh.pump(0.3)
    sh.step(f"safety: 我使用的平台 -> {w._platform_scope()[0]}")


def _need_login(w, n: int = 3) -> None:
    from cozone.core.models import TaskSpec
    from cozone.core.scheduler import FAILED, NEED_LOGIN, TaskState

    for i in range(n):
        st = TaskState(TaskSpec(url=f"https://www.instagram.com/traveler_{i}/", platform="instagram", kind="profile",
                                out_dir=w.s.out_dir))
        st.status = NEED_LOGIN if i else FAILED
        st.error_reason = "anon_refused" if not i else ""
        st.error_kind = "need_login"
        st.message = "需要登录：Instagram 暂时限制了匿名访问"
        st.started, st.ended = time.time() - 60, time.time()
        w._sub_skip.add(st.id)
        w.sched.restore(st)


def shoot(ctx) -> None:
    sh, w, shots, only = ctx.sh, ctx.w, ctx.shots, ctx.only
    if "safety" not in only:
        return
    from cozone.gui.cookie_dialog import CookieStatusDialog
    from cozone.gui.login_dialog import LoginManager
    from cozone.gui.settings_dialog import SettingsDialog

    FULL, pump, show_hidden = sh.FULL, sh.pump, sh.show_hidden
    _user_case(sh, w)

    # ---- 我使用的平台 in 设置 / 登录管理 / Cookie 状态 / 平台状态
    dlg = SettingsDialog(w.s, w, tab="my_platforms")
    show_hidden(dlg)
    pump(0.1)
    dlg.reveal_my_platforms()
    shots.grab(dlg, "settings_my_platforms", None)
    dlg.close()
    dlg.deleteLater()
    dlg = SettingsDialog(w.s, w, tab="concurrency")
    show_hidden(dlg)
    shots.grab(dlg, "settings_mine", None)
    dlg.close()
    dlg.deleteLater()
    lm = LoginManager(w, w.s)
    show_hidden(lm)
    shots.grab(lm, "login_manager_mine", None)
    lm.close()
    lm.deleteLater()
    sh.seed_cookies(w)
    cd = CookieStatusDialog(w, w.s)
    show_hidden(cd)
    cd.wait_idle(10)
    pump(0.05)
    shots.grab(cd, "cookie_mine", None)
    cd.close()
    cd.deleteLater()
    hd = w._open_health()
    hd.hide()
    show_hidden(hd)
    hd.refresh()
    shots.grab(hd, "health_mine", None)
    hd.close()
    pump(0.05)

    # ---- the notices on the main window
    w.notices.clear()
    _need_login(w)
    sh.wait_until(lambda: "任务需要登录" in w.notices.current, 5)
    w._update_status()                             # (the status bar counts them now, not at its next tick)
    shots.grab(w, "safety_login", FULL)
    w.sched.pause_platform("instagram", reason="soft_block")
    sh.wait_until(lambda: "已暂停 Instagram" in w.notices.current, 5)
    w._update_status()
    shots.grab(w, "safety_pause", FULL)
    w.sched.resume_platform("instagram")
    pump(0.1)
