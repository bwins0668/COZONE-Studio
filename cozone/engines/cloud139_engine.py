"""中国移动云盘（cloud139）下载引擎。"""
from __future__ import annotations

from ..core.errors import UnsupportedError
from .base import Engine
from .netdisk import GenericNetdiskEngine


class Cloud139Engine(GenericNetdiskEngine, Engine):
    name = "cloud139"
    key = "cloud139"
    label = "移动云盘"

    def validate_url(self, url: str) -> str:
        from .cloud139 import share_id_of

        if not share_id_of(url):
            raise UnsupportedError("无法从链接中识别移动云盘分享 ID")
        return url

    def make_resolver(self, http):
        from .cloud139 import Cloud139Resolver

        return Cloud139Resolver(http)
