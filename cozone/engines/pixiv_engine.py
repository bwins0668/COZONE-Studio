"""Pixiv 作品与画师下载引擎（基于内置 gallery-dl pixiv 提取器）。"""
from __future__ import annotations

from .gdl_runner import GDL_DAY
from .site_gdl import GdlSiteEngine, gdl_id


def _directory(route, spec):
    if route.kind.value == "single":
        return ["pixiv", "{user[name]|user[account]|category}"]
    return ["pixiv", "{user[name]|user[account]|category}", "{series[title]:?//}"]


class PixivEngine(GdlSiteEngine):
    name = "pixiv"
    category = "pixiv"

    directory = staticmethod(_directory)
    caption = {
        "stem": GDL_DAY + "_" + gdl_id(),
        "title": "{title}",
        "text": "{caption}",
        "author": "{user[name]|user[account]}",
        "date": GDL_DAY,
        "url": "https://www.pixiv.net/artworks/{id}",
    }
    texts = {
        **GdlSiteEngine.texts,
        "not_found": "Pixiv 作品或画师不存在、已删除或仅限关注/登录可见",
        "login_failed": "Pixiv 需要配置有效 Cookie / Refresh Token 后才能下载限制级或关注可见作品",
    }

    def opts(self, spec):
        return {"ugoira": True, "keywords-eval": True}
