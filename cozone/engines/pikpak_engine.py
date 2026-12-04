"""PikPak（mypikpak.com）分享下载引擎。"""
from __future__ import annotations

from ..core.errors import UnsupportedError
from .base import Engine
from .netdisk import GenericNetdiskEngine


class PikPakEngine(GenericNetdiskEngine, Engine):
    name = "pikpak"
    key = "pikpak"
    label = "PikPak"

    def validate_url(self, url: str) -> str:
        from .pikpak import share_id_of

        if not share_id_of(url):
            raise UnsupportedError("无法从链接中识别 PikPak 分享 ID")
        return url

    def make_resolver(self, http):
        from .pikpak import PikPakResolver

        return PikPakResolver(http)
