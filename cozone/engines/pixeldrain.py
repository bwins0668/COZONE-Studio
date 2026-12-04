"""Pixeldrain（pixeldrain.com）单文件 / 合集公开 REST 解析器。"""
from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

from ..core.errors import PermanentError, RateLimitedError, TransientError, UnsupportedError
from .netdisk import NetdiskFile, NetdiskLink, NetdiskResolver, NetdiskSession

API_BASE = "https://pixeldrain.com/api"
_PATH_RE = re.compile(r"/(u|l|d)/([A-Za-z0-9_-]+)")
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


def parse_pixeldrain_url(url: str) -> tuple[str, str]:
    """Return ('u'|'l'|'', ident) for a Pixeldrain URL."""
    try:
        path = urlsplit(str(url or "")).path
    except ValueError:
        return "", ""
    m = _PATH_RE.search(path)
    if not m:
        return "", ""
    kind = "l" if m.group(1) == "l" else "u"
    return kind, m.group(2)


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


class PixeldrainResolver(NetdiskResolver):
    """Pixeldrain public REST file & album resolver."""

    platform = "pixeldrain"

    def _get_json(self, path: str) -> dict:
        res = self.http.get(API_BASE + path, headers={"User-Agent": WEB_UA, "Accept": "application/json"})
        if res.status == 429:
            raise RateLimitedError("Pixeldrain 请求过于频繁，请稍后重试")
        if res.status == 404:
            raise PermanentError("Pixeldrain 分享不存在或已过期删除")
        data = res.json_or_none()
        if not isinstance(data, dict):
            raise TransientError(f"Pixeldrain 接口异常（HTTP {res.status}）")
        if data.get("success") is False:
            val = str(data.get("value") or "")
            msg = str(data.get("message") or val)
            if "not_found" in val or "deleted" in val:
                raise PermanentError(f"Pixeldrain 分享已失效：{msg}")
            raise TransientError(msg or "Pixeldrain 解析失败")
        return data

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        kind, ident = parse_pixeldrain_url(url)
        if not ident:
            raise PermanentError("无法从链接中识别 Pixeldrain ID")
        files: list[NetdiskFile] = []
        if kind == "l":
            data = self._get_json(f"/list/{quote(ident, safe='')}")
            title = str(data.get("title") or f"Pixeldrain合集_{ident}")
            for it in data.get("files") or ():
                if isinstance(it, dict) and it.get("id"):
                    fid = str(it["id"])
                    files.append(
                        NetdiskFile(
                            fid=fid,
                            name=str(it.get("name") or fid),
                            size=_int(it.get("size")),
                            is_dir=False,
                            token=f"{API_BASE}/file/{quote(fid, safe='')}?download",
                            modified=str(it.get("date_upload") or ""),
                        )
                    )
        else:
            info = self._get_json(f"/file/{quote(ident, safe='')}/info")
            if info.get("availability") and "hotlink_protection" in str(info.get("availability")):
                pass
            title = str(info.get("name") or f"Pixeldrain_{ident}")
            files.append(
                NetdiskFile(
                    fid=ident,
                    name=title,
                    size=_int(info.get("size")),
                    is_dir=False,
                    token=f"{API_BASE}/file/{quote(ident, safe='')}?download",
                    modified=str(info.get("date_upload") or ""),
                )
            )
        return NetdiskSession(
            platform=self.platform,
            share_id=ident,
            title=title,
            pwd="",
            root_id="",
            state={"files": files},
        )

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        if dir_id:
            return []
        return list(session.state.get("files") or ())

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        url = str(file.token or f"{API_BASE}/file/{quote(file.fid, safe='')}?download")
        return NetdiskLink(
            url=url,
            name=file.name,
            size=file.size,
            headers={"User-Agent": WEB_UA, "Referer": "https://pixeldrain.com/"},
        )
