"""Public Twitch recordings and clips; live broadcasts are refused by the runner."""
from __future__ import annotations

from ..core.errors import PermanentError
from .site_ytdl import YtdlSiteEngine


class TwitchEngine(YtdlSiteEngine):
    name = "twitch"
    name_fields = ("channel", "uploader", "uploader_id")

    errors = ((r"subscriber.?only|subscribers only|only available.*subscri|must be subscribed", PermanentError,
               "这个录像只给订阅者看"),)

    def entry_url(self, entry: dict) -> str:
        url = super().entry_url(entry)
        if url and (not entry.get("id") or "/clip/" in url or "clips.twitch.tv/" in url):
            tail = url.rstrip("/").rsplit("/", 1)[-1]
            entry["id"] = "v" + tail if "/videos/" in url and tail.isdigit() else tail
        return url

    def _info_hook(self, info: dict) -> None:
        if info.get("display_id") and not str(info.get("id") or "").startswith("v"):
            info["id"] = info["display_id"]       # clip slugs retain their spelling and case on disk and in ledger
        super()._info_hook(info)
