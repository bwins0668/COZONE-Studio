"""Active web/video engines, imported lazily. Built-in BT (v0.44 revival) is refused by the single-point policy
gate (core/bt_policy.py) before its engine module is imported while the gate is closed or libtorrent is missing.

Platforms added since v0.17 come from their descriptor's ``engine`` field.
The BT descriptor's own ``engine`` stays empty (its registry entry predates the field); the gate owns the lookup.
"""
from __future__ import annotations

import importlib

from ..core import platforms as _platforms
from .base import Engine  # noqa: F401
from .common import NeedLogin  # noqa: F401  (= core.errors.NeedLoginError, also a base.NeedLogin)
from .common import NeedVerify  # noqa: F401  (= core.errors.NeedVerifyError)

REGISTRY = {
    "instagram": "instagram_engine:InstagramEngine",
    "x": "x_engine:XEngine",
    "weibo": "weibo_engine:WeiboEngine",
    "bilibili": "bilibili_engine:BilibiliEngine",
    "tiktok": "tiktok_engine:TikTokEngine",
    "douyin": "douyin_engine:DouyinEngine",
    "threads": "threads_engine:ThreadsEngine",
    "xiaohongshu": "xiaohongshu_engine:XiaohongshuEngine",
    "youtube": "youtube_engine:YouTubeEngine",
    "bt": "bt_engine:BtEngine",  # v0.44: gated by require_bt_available below (gate closed / libtorrent missing)
}
REGISTRY.update({p.key: p.engine for p in _platforms.REGISTRY if p.since >= 17 and p.engine})


def get_engine(platform: str) -> Engine:
    if platform == "bt":
        from ..core.bt_policy import require_bt_available

        require_bt_available()
    target = REGISTRY.get(platform)
    if not target:
        raise ValueError(f"不支持的平台: {platform}")
    mod_name, cls_name = target.split(":")
    mod = importlib.import_module(f"{__name__}.{mod_name}")
    return getattr(mod, cls_name)()
