"""天翼云盘（cloud.189.cn）公开分享解析器：免登录官方 open/share 接口列目录与提取下载链接。"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, quote, urlsplit

from ..core.errors import NeedLoginError, PermanentError, RateLimitedError, TransientError, UnsupportedError
from .netdisk import (
    NetdiskFile,
    NetdiskLink,
    NetdiskPasswordRequired,
    NetdiskResolver,
    NetdiskSession,
    pwd_from_query,
)

API_ROOT = "https://cloud.189.cn"
_CODE_PATH_RE = re.compile(r"/t/([A-Za-z0-9]+)")
_CODE_HASH_RE = re.compile(r"(?:^|[/?&])code=([A-Za-z0-9]+)")
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


def share_code_of(url: str) -> str:
    """Extract shareCode from ``cloud.189.cn/t/<code>`` or ``/web/share?code=<code>``."""
    raw = str(url or "").strip()
    try:
        sp = urlsplit(raw)
    except ValueError:
        return ""
    m = _CODE_PATH_RE.search(sp.path)
    if m:
        return m.group(1)
    q = parse_qs(sp.query)
    code = (q.get("code") or q.get("shareCode") or [""])[0].strip()
    if code and re.fullmatch(r"[A-Za-z0-9]+", code):
        return code
    m_h = _CODE_HASH_RE.search(sp.fragment or "")
    return m_h.group(1) if m_h else ""


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


class Cloud189Resolver(NetdiskResolver):
    """Official Tianyi Cloud public share protocol."""

    platform = "cloud189"

    def _headers(self, referer: str = "") -> dict[str, str]:
        return {
            "User-Agent": WEB_UA,
            "Accept": "application/json;charset=UTF-8",
            "Referer": referer or f"{API_ROOT}/",
        }

    def _get_json(self, url: str, referer: str = "") -> dict:
        res = self.http.get(url, headers=self._headers(referer))
        if res.status == 429:
            raise RateLimitedError("天翼云盘请求过于频繁，请稍后重试")
        if res.status == 404:
            raise PermanentError("天翼云盘分享不存在或已失效")
        data = res.json_or_none()
        if not isinstance(data, dict):
            raise TransientError(f"天翼云盘返回异常（HTTP {res.status}）")
        return data

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        code = share_code_of(url)
        if not code:
            raise PermanentError("无法从链接中识别天翼云盘分享码")
        eff_pwd = str(pwd or "").strip() or pwd_from_query(url)
        ref = f"{API_ROOT}/web/share?code={quote(code, safe='')}"
        info_url = f"{API_ROOT}/api/open/share/getShareInfoByCodeV2.action?shareCode={quote(code, safe='')}"
        data = self._get_json(info_url, ref)
        res_code = data.get("res_code")
        res_msg = str(data.get("res_message") or "")
        if res_code not in (0, "0", None):
            low = res_msg.lower()
            if any(k in low for k in ("notfound", "expire", "cancel")) or any(
                k in res_msg for k in ("不存在", "取消", "失效", "过期", "违规")
            ):
                raise PermanentError(f"天翼云盘分享已取消或失效：{res_msg}" if res_msg else "天翼云盘分享已取消或失效")
            raise TransientError(res_msg or f"打开天翼云盘分享失败（{res_code}）")

        share_id = str(data.get("shareId") or "")
        file_id = str(data.get("fileId") or "")
        if not share_id and not file_id:
            raise PermanentError("天翼云盘分享已被取消或内容为空")

        need_pwd = bool(data.get("needAccessCode")) or _int(data.get("shareMode")) == 1
        if need_pwd and not eff_pwd:
            raise NetdiskPasswordRequired("该天翼云盘分享需要提取码")
        if eff_pwd:
            chk_url = (
                f"{API_ROOT}/api/open/share/checkAccessCode.action"
                f"?shareCode={quote(code, safe='')}&accessCode={quote(eff_pwd, safe='')}"
            )
            chk = self._get_json(chk_url, ref)
            if chk.get("res_code") not in (0, "0", None):
                raise NetdiskPasswordRequired(f"天翼云盘提取码错误：{chk.get('res_message') or '请核对提取码'}")
            share_id = str(chk.get("shareId") or share_id)

        title = str(data.get("fileName") or f"天翼云盘_{code}").strip()
        is_folder = bool(data.get("isFolder"))
        root_file = None if is_folder or not file_id else {
            "id": file_id,
            "name": title,
            "size": _int(data.get("fileSize")),
            "lastOpTime": str(data.get("fileCreateDate") or ""),
        }
        return NetdiskSession(
            platform=self.platform,
            share_id=share_id or code,
            title=title,
            pwd=eff_pwd,
            root_id=file_id,
            state={
                "code": code,
                "share_id": share_id or code,
                "share_mode": _int(data.get("shareMode") or (1 if eff_pwd else 2)),
                "root_file": root_file,
                "is_folder": is_folder,
                "referer": ref,
            },
        )

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        st = session.state
        if not dir_id and not st.get("is_folder") and isinstance(st.get("root_file"), dict):
            rf = st["root_file"]
            return [
                NetdiskFile(
                    fid=str(rf.get("id") or ""),
                    name=str(rf.get("name") or session.title or "天翼文件"),
                    size=_int(rf.get("size")),
                    is_dir=False,
                    modified=str(rf.get("lastOpTime") or ""),
                )
            ]
        fid = str(dir_id or "").strip() or str(session.root_id or "")
        share_id = str(st.get("share_id") or session.share_id)
        share_mode = _int(st.get("share_mode") or 2)
        ref = str(st.get("referer") or "")
        out: list[NetdiskFile] = []
        seen: set[str] = set()
        for page in range(1, 51):
            self.http.check()
            url = (
                f"{API_ROOT}/api/open/share/listShareDir.action"
                f"?pageNum={page}&pageSize=100&fileId={quote(fid, safe='')}"
                f"&shareDirFileId={quote(str(session.root_id or fid), safe='')}"
                f"&isFolder=true&shareId={quote(share_id, safe='')}&shareMode={share_mode}"
                f"&iconOption=5&orderBy=lastOpTime&descending=true"
                f"&accessCode={quote(session.pwd or '', safe='')}"
            )
            data = self._get_json(url, ref)
            if data.get("res_code") not in (0, "0", None):
                msg = str(data.get("res_message") or "")
                if "提取码" in msg or "accessCode" in msg.lower():
                    raise NetdiskPasswordRequired(f"天翼云盘提取码错误：{msg}")
                raise TransientError(msg or "获取天翼云盘目录失败")
            ao = data.get("fileListAO") or {}
            added = 0
            for item in ao.get("folderList") or ():
                if isinstance(item, dict):
                    item_id = str(item.get("id") or "")
                    if item_id and item_id not in seen:
                        seen.add(item_id)
                        out.append(NetdiskFile(
                            fid=item_id,
                            name=str(item.get("name") or item_id),
                            size=0,
                            is_dir=True,
                            modified=str(item.get("lastOpTime") or ""),
                        ))
                        added += 1
            for item in ao.get("fileList") or ():
                if isinstance(item, dict):
                    item_id = str(item.get("id") or "")
                    if item_id and item_id not in seen:
                        seen.add(item_id)
                        out.append(NetdiskFile(
                            fid=item_id,
                            name=str(item.get("name") or item_id),
                            size=_int(item.get("size")),
                            is_dir=False,
                            modified=str(item.get("lastOpTime") or ""),
                        ))
                        added += 1
            if added < 100:
                break
        return out

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        share_id = str(session.state.get("share_id") or session.share_id)
        ref = str(session.state.get("referer") or f"{API_ROOT}/")
        url = (
            f"{API_ROOT}/api/open/share/getFileDownloadUrl.action"
            f"?fileId={quote(file.fid, safe='')}&dt=1&shareId={quote(share_id, safe='')}"
        )
        data = self._get_json(url, ref)
        dl_url = str(data.get("fileDownloadUrl") or "").strip()
        if not dl_url:
            msg = str(data.get("res_message") or "")
            if any(k in msg for k in ("登录", "login", "InvalidSession")) or data.get("res_code") in (-1, "InvalidSession"):
                raise NeedLoginError("该天翼云盘文件需要登录账号 Cookie 后才能获取直链")
            raise TransientError(msg or "未获取到天翼云盘下载地址")
        return NetdiskLink(
            url=dl_url,
            name=file.name,
            size=file.size,
            headers={"User-Agent": WEB_UA, "Referer": ref},
        )
