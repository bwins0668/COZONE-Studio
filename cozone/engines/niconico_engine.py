"""Anonymous niconico videos, uploads, mylists and series through the shared yt-dlp engine."""
from __future__ import annotations

import re

from ..core.errors import PermanentError
from .site_ytdl import YtdlSiteEngine


class NiconicoEngine(YtdlSiteEngine):
    name = "niconico"

    needs_ffmpeg = True
    gap = (10.0, 20.0)
    errors = (
        (r"not available.*country|not available.*region|only available in Japan|geo.?restrict", PermanentError,
         "这个视频只能在日本观看"),
        (r"sensitive|display settings|HARMFUL_VIDEO", PermanentError,
         "此视频需要登录并修改显示设置，仅支持免登录下载"),
        (r"premium|paid|payment|member|PPV_VIDEO|CHANNEL_MEMBER_ONLY", PermanentError,
         "此视频需要 niconico 付费会员，仅支持下载公开视频"),
        (r"deleted|not found|does not exist|VIDEO_NOT_FOUND|HTTP Error 404", PermanentError,
         "视频不存在或已删除"),
    )

    def normalize(self, route) -> str:
        if route.kind.value == "single":
            return f"https://www.nicovideo.jp/watch/{route.ident}"
        if route.kind.value == "profile":
            return f"https://www.nicovideo.jp/user/{route.ident}/video"
        return route.url

    def entry_url(self, entry: dict) -> str:
        url = super().entry_url(entry)
        match = re.search(r"/(?:watch|shorts)/([a-z]{2}\d+)", url)
        if match:
            entry.setdefault("id", match[1])
        return url
