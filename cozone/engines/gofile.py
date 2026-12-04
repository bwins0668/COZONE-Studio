"""Gofile（gofile.io）公开分享解析器：匿名 guest token + /contents 目录递归 + 高速直链提取。"""
from __future__ import annotations

import hashlib
import re
from urllib.parse import quote, urlsplit

from ..core.errors import PermanentError, RateLimitedError, TransientError, UnsupportedError
from .netdisk import (
    NetdiskFile,
    NetdiskLink,
    NetdiskPasswordRequired,
    NetdiskResolver,
    NetdiskSession,
    pwd_from_query,
)

GOFILE_API = "https://api.gofile.io"
GOFILE_DEFAULT_WT = "4fd6sg89d7s6"
_SHARE_RE = re.compile(r"/d/([A-Za-z0-9]+)")
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


def share_id_of(url: str) -> str:
    try:
        path = urlsplit(str(url or "")).path
    except ValueError:
        return ""
    m = _SHARE_RE.search(path)
    return m.group(1) if m else ""


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


class GofileResolver(NetdiskResolver):
    """Official Gofile public REST v2 protocol."""

    platform = "gofile"

    def _guest_token(self) -> str:
        res = self.http.post_json(f"{GOFILE_API}/accounts", {}, headers={"User-Agent": WEB_UA})
        data = res.json_or_none() or {}
        if data.get("status") == "ok" and isinstance(data.get("data"), dict):
            tok = str(data["data"].get("token") or "").strip()
            if tok:
                return tok
        return ""

    def _fetch_content(self, content_id: str, token: str, pwd: str = "") -> dict:
        qs = f"wt={GOFILE_DEFAULT_WT}"
        if pwd:
            pwd_hash = hashlib.sha256(pwd.encode("utf-8")).hexdigest()
            qs += f"&password={quote(pwd_hash, safe='')}"
        headers = {
            "User-Agent": WEB_UA,
            "Accept": "application/json",
            "Referer": "https://gofile.io/",
            "X-Website-Token": GOFILE_DEFAULT_WT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        res = self.http.get(f"{GOFILE_API}/contents/{quote(content_id, safe='')}?{qs}", headers=headers)
        if res.status == 429:
            raise RateLimitedError("Gofile 请求过于频繁，请稍后重试")
        data = res.json_or_none()
        if not isinstance(data, dict):
            if res.status == 404:
                raise PermanentError("Gofile 分享不存在或已失效")
            raise TransientError(f"Gofile 接口返回异常（HTTP {res.status}）")
        status = str(data.get("status") or "")
        if status == "error-notFound" or status == "error-notPublic":
            raise PermanentError("Gofile 分享不存在或未公开")
        if status in ("error-passwordRequired", "error-passwordWrong"):
            raise NetdiskPasswordRequired("Gofile 分享需要正确的访问密码")
        if status != "ok":
            raise TransientError(f"Gofile 返回状态异常：{status or res.status}")
        node = data.get("data")
        if not isinstance(node, dict):
            raise PermanentError("Gofile 分享内容为空")
        if str(node.get("passwordStatus") or "") in ("passwordRequired", "passwordWrong"):
            raise NetdiskPasswordRequired("Gofile 分享需要正确的访问密码")
        return node

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        cid = share_id_of(url)
        if not cid:
            raise PermanentError("无法从链接中识别 Gofile 分享 ID")
        eff_pwd = str(pwd or "").strip() or pwd_from_query(url)
        token = self._guest_token()
        root = self._fetch_content(cid, token, eff_pwd)
        return NetdiskSession(
            platform=self.platform,
            share_id=cid,
            title=str(root.get("name") or f"Gofile_{cid}"),
            pwd=eff_pwd,
            root_id=str(root.get("id") or cid),
            state={"token": token, "nodes": {str(root.get("id") or cid): root}},
        )

    def _to_files(self, node: dict, nodes_cache: dict) -> list[NetdiskFile]:
        children = node.get("children")
        if isinstance(children, list):
            items = [c for c in children if isinstance(c, dict)]
        elif isinstance(children, dict):
            items = [c for c in children.values() if isinstance(c, dict)]
        else:
            items = []
        out: list[NetdiskFile] = []
        for ch in items:
            fid = str(ch.get("id") or "")
            if not fid:
                continue
            nodes_cache[fid] = ch
            is_dir = str(ch.get("type") or "") == "folder"
            out.append(
                NetdiskFile(
                    fid=fid,
                    name=str(ch.get("name") or fid),
                    size=0 if is_dir else _int(ch.get("size")),
                    is_dir=is_dir,
                    token=str(ch.get("link") or ch.get("directLink") or ""),
                    modified=str(ch.get("modTime") or ""),
                )
            )
        return out

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        target_id = str(dir_id or "").strip() or str(session.root_id or session.share_id)
        nodes_cache = session.state.setdefault("nodes", {})
        node = nodes_cache.get(target_id)
        if not isinstance(node, dict) or not node.get("children"):
            node = self._fetch_content(target_id, str(session.state.get("token") or ""), session.pwd or "")
            nodes_cache[target_id] = node
        return self._to_files(node, nodes_cache)

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        direct = str(file.token or "").strip()
        if not direct:
            raise TransientError(f"未获取到文件 {file.name} 的 Gofile 直链")
        tok = str(session.state.get("token") or "")
        headers = {"User-Agent": WEB_UA, "Referer": "https://gofile.io/"}
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
            headers["Cookie"] = f"accountToken={tok}"
        return NetdiskLink(url=direct, name=file.name, size=file.size, headers=headers)
