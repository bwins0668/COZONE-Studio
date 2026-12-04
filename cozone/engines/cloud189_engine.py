"""天翼云盘（cloud189）下载引擎。"""
from __future__ import annotations

from ..core.errors import UnsupportedError
from .base import Engine
from .netdisk import GenericNetdiskEngine


class Cloud189Engine(GenericNetdiskEngine, Engine):
    name = "cloud189"
    key = "cloud189"
    label = "天翼云盘"

    def validate_url(self, url: str) -> str:
        from .cloud189 import share_code_of

        if not share_code_of(url):
            raise UnsupportedError("无法从链接中识别天翼云盘分享码")
        return url

    def make_resolver(self, http):
        from .cloud189 import Cloud189Resolver

        return Cloud189Resolver(http)
