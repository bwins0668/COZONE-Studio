"""Pixeldrain（pixeldrain.com）下载引擎。"""
from __future__ import annotations

from ..core.errors import UnsupportedError
from .base import Engine
from .netdisk import GenericNetdiskEngine


class PixeldrainEngine(GenericNetdiskEngine, Engine):
    name = "pixeldrain"
    key = "pixeldrain"
    label = "Pixeldrain"

    def validate_url(self, url: str) -> str:
        from .pixeldrain import parse_pixeldrain_url

        if not parse_pixeldrain_url(url)[1]:
            raise UnsupportedError("无法从链接中识别 Pixeldrain ID")
        return url

    def make_resolver(self, http):
        from .pixeldrain import PixeldrainResolver

        return PixeldrainResolver(http)
