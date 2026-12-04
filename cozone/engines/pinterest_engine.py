"""Anonymous pins and boards, configured on the shared gallery-dl engine."""
from __future__ import annotations

from .gdl_runner import GDL_DAY
from .site_gdl import GdlSiteEngine, gdl_id


def _directory(route, spec):
    if route.kind.value == "single" or route.section == "created":
        return ["pinterest", "{pinner[username]|board[owner][username]|user|category}"]
    return ["pinterest", "{board[owner][username]|pinner[username]|user|category}",
            "{board[name]:?//}", "{section[title]:?//}"]


class PinterestEngine(GdlSiteEngine):
    name = "pinterest"
    category = "pinterest"

    directory = staticmethod(_directory)
    caption = {
        "stem": GDL_DAY + "_" + gdl_id(), "title": "{title}", "text": "{description}",
        "author": "{pinner[username]|board[owner][username]|user}", "date": GDL_DAY,
        "url": "https://www.pinterest.com/pin/{id}/", "extra": {"来源链接": "{link}", "画板": "{board[name]}"},
    }
    texts = {**GdlSiteEngine.texts, "not_found": "Pin / 画板不存在、已删除或不公开"}

    def opts(self, spec):
        return {"sections": True, "keywords-eval": True,
                "keywords": {"date": "{created_at:D%a, %d %b %Y %H:%M:%S %z/}"}}
