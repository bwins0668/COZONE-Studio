"""Google Drive 公开分享下载引擎。"""
from __future__ import annotations

from ..core.errors import UnsupportedError
from .base import Engine
from .netdisk import GenericNetdiskEngine


class GDriveEngine(GenericNetdiskEngine, Engine):
    name = "gdrive"
    key = "gdrive"
    label = "Google Drive"

    def validate_url(self, url: str) -> str:
        from .gdrive import parse_gdrive_url

        if not parse_gdrive_url(url)[1]:
            raise UnsupportedError("无法从链接中识别 Google Drive ID")
        return url

    def make_resolver(self, http):
        from .gdrive import GDriveResolver

        return GDriveResolver(http)
