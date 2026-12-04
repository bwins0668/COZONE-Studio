"""中国移动云盘 / 和彩云（caiyun.139.com / yun.139.com）公开分享解析器。"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from ..core.errors import NeedLoginError, PermanentError, RateLimitedError, TransientError, UnsupportedError
from .netdisk import (
    NetdiskFile,
    NetdiskLink,
    NetdiskPasswordRequired,
    NetdiskResolver,
    NetdiskSession,
    pwd_from_query,
)

OUTER_API = "https://share-api-outer.yun.139.com"
OUTLINK_INFO_PATH = "/hcy/share/outLink/getOutLinkInfoV6"
OUTLINK_DL_PATH = "/hcy/share/outLink/dlLink"
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
_SHARE_PATH_RE = re.compile(r"/(?:w|m)/i/([A-Za-z0-9_-]+)")


def share_id_of(url: str) -> str:
    """Extract share linkID from ``caiyun.139.com/w/i/<id>`` / ``#/w/i/<id>`` / ``?linkID=<id>``."""
    raw = str(url or "").strip()
    try:
        sp = urlsplit(raw)
    except ValueError:
        return ""
    for text in (sp.path, sp.fragment or ""):
        m = _SHARE_PATH_RE.search(text)
        if m:
            return m.group(1)
    q = parse_qs(sp.query)
    lid = (q.get("linkID") or q.get("linkId") or q.get("id") or [""])[0].strip()
    return lid if (lid and re.fullmatch(r"[A-Za-z0-9_-]+", lid)) else ""


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


class Cloud139Resolver(NetdiskResolver):
    """Official China Mobile Cloud (139 / Caiyun) share protocol."""

    platform = "cloud139"

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": WEB_UA,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json;charset=UTF-8",
            "hcy-os": "web",
            "Origin": "https://yun.139.com",
            "Referer": "https://yun.139.com/",
        }

    def _post_api(self, path: str, payload: dict) -> dict:
        res = self.http.post_json(OUTER_API + path, payload, headers=self._headers())
        if res.status == 429:
            raise RateLimitedError("移动云盘请求过于频繁，请稍后重试")
        data = res.json_or_none()
        if not isinstance(data, dict):
            raise TransientError(f"移动云盘接口返回异常（HTTP {res.status}）")
        if data.get("success") is False:
            msg = str(data.get("message") or data.get("desc") or "")
            code = str(data.get("resultCode") or data.get("code") or "")
            if "密码" in msg or "口令" in msg or code in ("4001", "8004"):
                raise NetdiskPasswordRequired(f"移动云盘分享需要正确的提取码：{msg}")
            if any(k in msg for k in ("失效", "过期", "取消", "不存在", "删除")):
                raise PermanentError(f"移动云盘分享已取消或失效：{msg}")
            raise TransientError(msg or f"移动云盘请求失败（{code}）")
        return data.get("data") if isinstance(data.get("data"), dict) else data

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        lid = share_id_of(url)
        if not lid:
            raise PermanentError("无法从链接中识别移动云盘分享 ID")
        eff_pwd = str(pwd or "").strip() or pwd_from_query(url)
        data = self._post_api(
            OUTLINK_INFO_PATH,
            {
                "getOutLinkInfoReq": {
                    "account": "",
                    "linkID": lid,
                    "passwd": eff_pwd,
                    "caSrt": 1,
                    "coSrt": 1,
                    "srtDr": 0,
                    "bNum": 1,
                    "eNum": 100,
                    "pCaID": "root",
                    "path": "",
                }
            },
        )
        title = str(data.get("linkName") or data.get("title") or "").strip()
        ca_lst = list(data.get("caLst") or ())
        co_lst = list(data.get("coLst") or ())
        if not title:
            if len(co_lst) == 1 and isinstance(co_lst[0], dict):
                title = str(co_lst[0].get("coName") or "")
            elif len(ca_lst) == 1 and isinstance(ca_lst[0], dict):
                title = str(ca_lst[0].get("caName") or "")
        return NetdiskSession(
            platform=self.platform,
            share_id=lid,
            title=title or f"移动云盘_{lid[:10]}",
            pwd=eff_pwd,
            root_id="root",
            state={"initial": data, "link_id": lid},
        )

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        parent = str(dir_id or "").strip() or "root"
        out: list[NetdiskFile] = []
        seen: set[str] = set()
        if parent == "root" and isinstance(session.state.get("initial"), dict):
            batches = [session.state["initial"]]
        else:
            batches = []

        start = 1
        while True:
            self.http.check()
            if batches:
                data = batches.pop(0)
            else:
                data = self._post_api(
                    OUTLINK_INFO_PATH,
                    {
                        "getOutLinkInfoReq": {
                            "account": "",
                            "linkID": session.share_id,
                            "passwd": session.pwd or "",
                            "caSrt": 1,
                            "coSrt": 1,
                            "srtDr": 0,
                            "bNum": start,
                            "eNum": start + 99,
                            "pCaID": parent,
                            "path": "",
                        }
                    },
                )
            added = 0
            for item in data.get("caLst") or ():
                if isinstance(item, dict):
                    cid = str(item.get("path") or item.get("caID") or "")
                    if cid and cid not in seen:
                        seen.add(cid)
                        out.append(NetdiskFile(
                            fid=cid,
                            name=str(item.get("caName") or cid),
                            size=0,
                            is_dir=True,
                            modified=str(item.get("updateTime") or ""),
                        ))
                        added += 1
            for item in data.get("coLst") or ():
                if isinstance(item, dict):
                    coid = str(item.get("coID") or item.get("path") or "")
                    if coid and coid not in seen:
                        seen.add(coid)
                        out.append(NetdiskFile(
                            fid=coid,
                            name=str(item.get("coName") or coid),
                            size=_int(item.get("coSize")),
                            is_dir=False,
                            token=str(item.get("path") or ""),
                            modified=str(item.get("updateTime") or ""),
                        ))
                        added += 1
            if added < 100:
                break
            start += 100
        return out

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        data = self._post_api(
            OUTLINK_DL_PATH,
            {
                "dlLinkReq": {
                    "coID": file.fid,
                    "linkID": session.share_id,
                    "passwd": session.pwd or "",
                }
            },
        )
        dl_url = str(data.get("redrUrl") or data.get("downloadUrl") or "").strip()
        if not dl_url:
            raise NeedLoginError("移动云盘未能匿名取得直链，请在账号中心配置 Cookie 或工坊接管")
        return NetdiskLink(
            url=dl_url,
            name=file.name,
            size=file.size,
            headers={"User-Agent": WEB_UA, "Referer": "https://yun.139.com/"},
        )
