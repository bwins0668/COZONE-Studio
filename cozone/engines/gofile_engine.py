"""Gofile（gofile.io）下载引擎。"""
from __future__ import annotations

from ..core.errors import UnsupportedError
from .base import Engine
from .netdisk import GenericNetdiskEngine


class GofileEngine(GenericNetdiskEngine, Engine):
    name = "gofile"
    key = "gofile"
    label = "Gofile"

    def validate_url(self, url: str) -> str:
        from .gofile import share_id_of

        if not share_id_of(url):
            raise UnsupportedError("无法从链接中识别 Gofile 分享 ID")
        return url

    def make_resolver(self, http):
        from .gofile import GofileResolver

        return GofileResolver(http)
