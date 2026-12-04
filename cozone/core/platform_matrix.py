"""Read-only platform overview. Inputs are snapshots; no network, extractor imports or cookie reads."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from . import platforms as PF
from .task_display import clock_text


@dataclass(frozen=True)
class MatrixRow:
    key: str
    label: str
    shown: bool
    engine: str
    login: str
    login_role: str
    concurrency: str
    interval: str
    pacing: str
    cooldown: str
    folder: str
    status: str
    status_role: str
    detail: str


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def rows(settings, health, states, *, login_files=None, versions=None) -> list[MatrixRow]:
    """Build rows from metadata only. login_files maps keys to presence/expiry snapshots, never file contents."""
    states, health, versions, login_files = states or {}, health or {}, versions or {}, login_files or {}
    shown = set(PF.visible(settings, PF.keys())) if PF.my_choice(settings) == "auto" else set(PF.my_choice(settings))
    limits, sleeps = _get(settings, "limits", {}) or {}, _get(settings, "sleep", {}) or {}
    pacing = _get(settings, "bulk_pacing", {}) or {}
    out = []
    for p in PF.REGISTRY:
        if p.key == "bt":
            # v0.44: the built-in BT gate decides whether the overview advertises BT;
            # with the gate closed the descriptor only decodes historical task records.
            from . import bt_policy

            if not bt_policy.bt_enabled():
                continue
        block, until = states.get(p.key, ("", None))
        if block in ("paused", "held", "cooldown", "rest"):
            status = {"paused": "已暂停", "held": "需要验证", "cooldown": "限流", "rest": "休息中"}[block]
            if until and block in ("cooldown", "rest"):
                status = ("冷却至 " if block == "cooldown" else "休息至 ") + clock_text(until)
            role = "error" if block == "held" else "warn"
        else:
            probe = health.get(p.key)
            status = ("正常" if _get(probe, "ok") else "探测失败") if probe is not None else (
                "不自动探测" if p.key == "instagram" else "不探测" if not p.auto_probe else "尚未探测")
            role = ("ok" if _get(probe, "ok") else "error") if probe is not None else "muted"
            if p.key == "instagram":
                status, role = "不自动探测", "muted"
        saved = login_files.get(p.key)
        if not p.login:
            login, login_role = "不需要（只下载公开内容）", "muted"
        elif _get(saved, "expired", False):
            login, login_role = "已过期", "error"
        elif _get(saved, "soon", False):
            login, login_role = "7 天内过期", "warn"
        elif _get(saved, "browser", False):
            login, login_role = "浏览器登录（未验证）", "warn"
        elif bool(_get(saved, "present", saved)):
            login, login_role = "已保存登录（未验证）", "ok"
        else:
            login, login_role = "未保存登录", "muted"
        kernel = p.engine_text or p.kernel
        version = versions.get(p.kernel, versions.get(p.kernel.replace("-", "_"), "?"))
        version = version[0] if isinstance(version, (list, tuple)) else version
        engine = kernel + (f" · {version}" if p.kernel in ("gallery-dl", "yt-dlp") else "")
        if p.key == "sites":
            engine = " / ".join(name + " · " + str((versions.get(name.replace("-", "_")) or ("?",))[0])
                                for name in ("gallery-dl", "yt-dlp"))
        bulk = pacing.get(p.key, {}) or {}
        default = p.bulk or (0, 0, 0)
        lo, hi = bulk.get("gap_s", default[:2])
        cap = bulk.get("daily_cap", default[2])
        pace = f"{lo:g}–{hi:g} 秒" + (f" · 每天 {cap:,} 条" if cap else "")
        interval = f"{float(sleeps.get(p.key, p.sleep)):g} 秒"
        if p.key == "instagram":
            raw_sleep = float(sleeps.get(p.key, p.sleep))
            interval = f"{max(raw_sleep, 6):g}–{max(raw_sleep * 2, 12):g} 秒"
        count = str(limits.get(p.key, p.limit))
        cool = f"至少 {p.min_cooldown / 60:g} 分钟" if p.min_cooldown else "随响应退避"
        folder = p.naming or f"下载目录\\{p.key}\\<作者>"
        detail = (f"{p.label}：{engine}\n登录：{login}。仅根据保存状态显示，不读取 Cookie，也不发送验证请求。\n"
                  f"节奏：同时 {count} 个任务；请求间隔 {interval}；批量 {pace}；冷却 {cool}。\n"
                  f"保存到：{folder}\n支持链接：{p.links or '请使用作品或主页链接'}\n状态：{status}。"
                  + ("不会自动更新内核。" if not p.auto_update else ""))
        out.append(MatrixRow(p.key, p.label, p.key in shown, engine, login, login_role, count, interval, pace,
                             cool, folder, status, role, detail))
    return out
