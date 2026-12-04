"""MediaFire（mediafire.com）下载引擎。"""
from __future__ import annotations

from ..core.errors import UnsupportedError
from .base import Engine
from .netdisk import GenericNetdiskEngine


class MediaFireEngine(GenericNetdiskEngine, Engine):
    name = "mediafire"
    key = "mediafire"
    label = "MediaFire"

    def validate_url(self, url: str) -> str:
        from .mediafire import parse_mediafire_url

        if not parse_mediafire_url(url)[1]:
            raise UnsupportedError("无法从链接中识别 MediaFire 文件或目录 Key")
        return url

    def make_resolver(self, http):
        from .mediafire import MediaFireResolver

        return MediaFireResolver(http)
