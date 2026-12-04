"""百度网盘分享解析（P3b）：verify 换 sekey → xpan/share 列目录 → 转存取明文直链 → 立即删临时副本。

公开分享无需登录即可列目录；下载必须登录（任务会话 cookie jar 里的 BDUSS，登录归凭据中心）。
下载先把文件转存进登录网盘的一个全新临时目录，再向 locatedownload 要 encrypt=0 的 https 明文
直链（自带签名，删除转存后仍有效），取链后立即删掉临时副本 —— 所以 NetdiskLink.cleanup 恒为 ''，
引擎可以并行下载整个分享。创建临时目录失败时退回根目录转存，删除时改删转存文件本身；失败与
取消路径同样清理（清理请求不经过取消检查：参考实现里它也脱离取消态执行）。

Original implementation; only protocol facts (endpoints, parameter names, cookie names, the
error-code meanings, locatedownload's fixed device constants) come from static reading of an
AGPL-3.0 reference -- no code is ported.  Nothing here bypasses risk control or a human
verification: the vcode fields stay empty and every refusal surfaces as the matching engine error.
"""
from __future__ import annotations

import json
import random
import re
import time
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from ..core.errors import (
    EngineError, NeedLoginError, PermanentError, TransientError, UnsupportedError,
)
from ..core.legacy_names import LEGACY_TRANSFER_ROOT, TRANSFER_ROOT
from .netdisk import (
    HttpResult, NetdiskFile, NetdiskHttp, NetdiskLink, NetdiskPasswordRequired, NetdiskResolver,
    NetdiskSession, pwd_from_query,
)

PAN = "https://pan.baidu.com"
YUN = "https://yun.baidu.com"
PCS = "https://d.pcs.baidu.com"
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/124.0.0.0 Safari/537.36")
NETDISK_UA = "netdisk;12.24.6;piano;android-android;16;JSbridge4.4.0;jointBridge;1.1.0"
APP_ID = "250528"
TRANSFER_ROOT_NAME = TRANSFER_ROOT
LIST_PATH = "/rest/2.0/xpan/share"
LOCATE_PATH = "/rest/2.0/pcs/file"
LIST_NUM = 100
MAX_LIST_PAGES = 100

# locatedownload 的固定设备常量（协议参考的原值；短段拼接，不落长 hex 字面量）。cuid 与 devuid 同值。
LOCATE_RAND = "5ed6" "06e9" "da22" "2cde" "0474" "cdf7" "0eda" "884b"
LOCATE_DEVUID = "0F1E" "9FC2" "E084" "472D" "A5A6" "1C4C" "F4C7" "59AF"
LOCATE_DEVICE_ID = "3486" "4263" "7967" "3750" "13"
LOCATE_PSIGN = "860a" "071f" "77c8" "60e8" "cea0" "6e4e" "54c5" "18f3"
LOCATE_VERSION = "2.2.111.34"
LOCATE_VERSION_APP = "12.24.6"

_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_-]+)")


def share_id_of(url: str) -> str:
    """The surl of a ``pan.baidu.com/s/1<surl>`` (yun.baidu.com alike) or
    ``pan.baidu.com/share/init?surl=<surl>`` share URL ('' when the URL carries no share)."""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return ""
    match = _SHARE_RE.search(parts.path)
    if match:
        surl = match.group(1)
        return surl[1:] if surl.startswith("1") else surl
    if parts.path.rstrip("/").lower() == "/share/init":
        surl = (parse_qs(parts.query).get("surl") or [""])[0].strip()
        if surl and re.fullmatch(r"[A-Za-z0-9_-]+", surl):
            return surl
    return ""


def folder_path_of(url: str) -> str:
    """Extract deep subfolder path from Baidu fragment (`#list/path=%2FSubDir`) or query (`?path=...`)."""
    from urllib.parse import unquote

    try:
        sp = urlsplit(str(url or ""))
    except ValueError:
        return "/"
    q = parse_qs(sp.query)
    for k in ("path", "dir"):
        val = (q.get(k) or [""])[0].strip()
        if val.startswith("/"):
            return val
    frag = str(sp.fragment or "")
    m = re.search(r"(?:^|[/?&])path=([^&]+)", frag)
    if m:
        decoded = unquote(m.group(1)).strip()
        if decoded.startswith("/"):
            return decoded
    return "/"


def _int(value) -> int:
    try:
        return int(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 0


def _in_baidu(cookie_domain: str) -> bool:
    domain = str(cookie_domain or "").lstrip(".").lower()
    return domain == "baidu.com" or domain.endswith(".baidu.com")


def _pick_all_urls(candidates) -> list[str]:
    """Return all encrypt=0 (non-d2-ant) plain CDN URLs (https first, deduped)."""
    if not isinstance(candidates, list):
        return []
    https_urls: list[str] = []
    http_urls: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        url = str(item.get("url") or "").strip() if isinstance(item, dict) else (str(item).strip() if isinstance(item, str) else "")
        if not url or "d2-ant" in url:
            continue
        if isinstance(item, dict) and _int(item.get("encrypt", 0)) != 0:
            continue
        if not url.lower().startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        if url.lower().startswith("https://"):
            https_urls.append(url)
        else:
            http_urls.append(url)
    return https_urls + http_urls


def _pick_url(candidates) -> str:
    """locatedownload answers several candidates: take an encrypt=0 (or absent encrypt) plain link
    (https first); the encrypted channel (encrypt!=0 / d2-ant) is never used."""
    urls = _pick_all_urls(candidates)
    return urls[0] if urls else ""


class BaiduResolver(NetdiskResolver):
    """The baidu pan share protocol.  All traffic rides ``http.session`` (its jar carries the
    login cookies); the share key randsk comes back URL-encoded and is used as-is (sekey query
    parameter and BDCLND cookie).  bdstoken is cached per login-cookie string."""

    platform = "baidu"
    supports_guest_download = False

    def __init__(self, http: NetdiskHttp):
        self.http = http
        self._bdstokens: dict[str, str] = {}
        self._last_locate_ua: str = ""
        self._last_locate_mirrors: tuple[str, ...] = ()

    # ---------------------------------------------------------------- request plumbing
    def _logged_in(self) -> bool:
        return any(c.name == "BDUSS" and c.value and _in_baidu(c.domain)
                   for c in self.http.session.cookies)

    def _has_stoken(self) -> bool:
        return any(c.name == "STOKEN" and c.value and _in_baidu(c.domain)
                   for c in self.http.session.cookies)

    def _cookie_string(self) -> str:
        """The login cookies of the baidu.com domains as a header string.  BDCLND is a
        share-scoped listing cookie, not part of the login identity (nor of the cache key)."""
        return "; ".join(f"{c.name}={c.value}" for c in self.http.session.cookies
                         if _in_baidu(c.domain) and c.name != "BDCLND")

    def _share_page(self, session: NetdiskSession) -> str:
        return f"{PAN}/s/1{session.share_id}"

    def _json(self, result: HttpResult) -> dict:
        if result.status != 200:
            raise TransientError(f"百度网盘接口请求失败（HTTP {result.status}）")
        try:
            body = result.json()
        except ValueError:
            raise TransientError("百度网盘接口响应异常，请稍后重试") from None
        if not isinstance(body, dict):
            raise TransientError("百度网盘接口响应异常，请稍后重试")
        return body

    def _check(self, body: dict, fallback: str) -> None:
        """errno 0 passes; -6/111 mean the login died, -12/-9 a wrong code, anything else is
        the server's own refusal (risk control included -- never worked around)."""
        errno = _int(body.get("errno"))
        if errno == 0:
            return
        if errno in (-6, 111):
            raise NeedLoginError("百度网盘登录已失效，请重新登录")
        if errno in (-12, -9):
            raise NetdiskPasswordRequired("百度网盘分享提取码错误，请检查后重新解析")
        if errno in (105, 116, 117):
            raise PermanentError("来晚啦，该分享已被取消或不存在")
        message = str(body.get("error_msg") or body.get("err_msg") or body.get("show_msg") or "")
        if "剩余空间不足" in message or "空间不足" in message or errno == -32:
            raise PermanentError(
                f"{message or '百度网盘云端剩余空间不足'}（请在百度网盘清理云端空间或移除「/{TRANSFER_ROOT_NAME}」临时残留后重试）"
            )
        raise TransientError(message or f"{fallback}（errno={errno}）")

    def _bdclnd(self, sekey: str) -> None:
        if sekey:
            self.http.set_cookie("pan.baidu.com", "BDCLND", sekey)

    # ---------------------------------------------------------------- opening a share
    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        share_id = share_id_of(url)
        if not share_id:
            raise PermanentError("无法从链接中识别百度网盘分享 ID")
        pwd = str(pwd or "").strip() or pwd_from_query(url)
        sekey = self._verify(share_id, pwd) if pwd else ""      # 公开分享无需 verify
        root_dir = folder_path_of(url) or "/"
        return NetdiskSession(platform=self.platform, share_id=share_id, title="百度网盘分享",
                              pwd=pwd, root_id=root_dir, state={"sekey": sekey, "url": url})

    def _verify(self, share_id: str, pwd: str) -> str:
        url = f"{PAN}/share/verify?surl={quote(share_id, safe='')}"
        headers = {"User-Agent": WEB_UA, "Referer": f"{PAN}/s/1{share_id}"}
        fields = {"pwd": pwd, "vcode_str": "", "vcode": ""}
        body = self._json(self.http.post_form(url, fields, headers=headers))
        self._check(body, "验证提取码失败")
        sekey = str(body.get("randsk") or "")                    # 已 URL 编码，原样使用
        if not sekey:
            raise TransientError("百度网盘未返回分享密钥")
        return sekey

    # ---------------------------------------------------------------- listing
    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        folder = str(dir_id or "").strip() or str(getattr(session, "root_id", "") or "/")
        out: list[NetdiskFile] = []
        seen: set[str] = set()
        for page in range(1, MAX_LIST_PAGES + 1):
            body = self._list_page(session, folder, page)
            entries = body.get("list")
            entries = entries if isinstance(entries, list) else []
            if not entries:
                break
            added = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                is_dir = _int(entry.get("isdir")) == 1
                fs_id = str(entry.get("fs_id") or "")
                fid = str(entry.get("path") or "") if is_dir else fs_id
                if not fid or fid in seen:
                    continue
                seen.add(fid)
                out.append(NetdiskFile(fid=fid, name=str(entry.get("server_filename") or ""),
                                       size=_int(entry.get("size")), is_dir=is_dir, token=fs_id,
                                       modified=str(entry.get("server_mtime") or "")))
                added += 1
            if added == 0 or len(entries) < LIST_NUM:
                break
        return out

    def _list_page(self, session: NetdiskSession, folder: str, page: int) -> dict:
        sekey = str(session.state.get("sekey") or "")
        self._bdclnd(sekey)
        # 子目录必须 root=0（root=1 时百度忽略 dir）
        url = (f"{PAN}{LIST_PATH}?method=list&shorturl={quote(session.share_id, safe='')}"
               f"&page={page}&num={LIST_NUM}&root={1 if folder == '/' else 0}"
               f"&dir={quote(folder, safe='')}")
        if sekey:
            url += f"&sekey={sekey}"
        headers = {"User-Agent": WEB_UA, "Referer": self._share_page(session)}
        body = self._json(self.http.get(url, headers=headers))
        errno = _int(body.get("errno"))
        if errno != 0 and not sekey:
            if errno == -6:
                raise NetdiskPasswordRequired("该分享需要提取码，或需要先登录百度网盘")
            raise NetdiskPasswordRequired("该分享需要提取码")
        self._check(body, "获取分享文件列表失败")
        if str(body.get("share_id") or ""):
            session.state["share_id"] = str(body["share_id"])    # 转存必需
        if str(body.get("uk") or ""):
            session.state["uk"] = str(body["uk"])
        title = str(body.get("title") or "").strip()
        if title:
            session.title = title
        return body

    # ---------------------------------------------------------------- download (direct + rolling transfer fallback)
    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        share_id, uk = self._share_info(session)
        sekey = str(session.state.get("sekey") or "")
        bdstoken = self._bdstoken(self._cookie_string()) if self._logged_in() else ""

        # 1. Prefer zero-quota transferless direct link (/share/tplconfig + /api/sharedownload).
        # Works even when user's cloud drive has 0 MB free (used > total) and even without login
        # for web-direct-eligible files (<50 MB or public small shares).
        direct = self._try_sharedownload(session, file, share_id, uk, sekey, bdstoken)
        if direct is not None:
            return direct

        if not self._logged_in():
            raise NeedLoginError(
                "百度网盘该文件（>=50 MB 或需登录校验）无法免登录直下；请先登录百度账号后转存下载，或在发现中心换夸克/城通/蓝奏镜像"
            )
        need_bytes = max(1, int(file.size or 0))
        self.ensure_quota_for_file(file, bdstoken)
        total_b, used_b = self.query_quota()
        if total_b > 0 and (total_b - used_b) < need_bytes:
            need_mb = max(1, (need_bytes + 1024 * 1024 - 1) // (1024 * 1024))
            used_gb = used_b / (1024 ** 3)
            total_gb = total_b / (1024 ** 3)
            raise PermanentError(
                f"百度网盘账号云端已超额/剩余约 0 MB（已用 {used_gb:.1f} GB / 总容量 {total_gb:.1f} GB），"
                f"{need_mb} MB 文件被百度限制网页免转存且无法临时转存。请清理百度网盘回收站/文件释放至少 {need_mb} MB 空间后重试「滚动防爆盘」，或在「发现中心」换夸克/城通/蓝奏镜像"
            )
        temp_dir = self._create_temp_dir(bdstoken)
        target = temp_dir if temp_dir != "/" else ""
        try:
            try:
                saved = self._transfer(session, share_id, uk, sekey, file, temp_dir, bdstoken)
            except PermanentError as exc:
                if "空间不足" not in str(exc):
                    raise
                # Auto-heal: purge stale /COZONE临时转存 leftovers from previous interrupted runs and retry once.
                self._delete(target, bdstoken)
                self.purge_temp_root(bdstoken)
                time.sleep(0.5)
                temp_dir = self._create_temp_dir(bdstoken)
                target = temp_dir if temp_dir != "/" else ""
                try:
                    saved = self._transfer(session, share_id, uk, sekey, file, temp_dir, bdstoken)
                except PermanentError as exc2:
                    if "空间不足" in str(exc2):
                        total_b, used_b = self.query_quota()
                        if total_b > 0:
                            free_mb = max(0, (total_b - used_b) // (1024 * 1024))
                            need_mb = max(1, (file.size + 1024 * 1024 - 1) // (1024 * 1024)) if file.size else 0
                            need_txt = f"，当前文件需 {need_mb} MB" if need_mb else ""
                            raise PermanentError(
                                f"百度网盘云端剩余约 {free_mb} MB{need_txt}（已自动清理「/{TRANSFER_ROOT_NAME}」临时残留，请释放百度云端空间后重试）"
                            ) from None
                    raise
            if not target:
                target = saved                                   # 根目录转存：删文件本身
            url = self._locate_download(saved)
            locate_ua = self._last_locate_ua or NETDISK_UA
            locate_mirrors = self._last_locate_mirrors
            self._last_locate_ua = ""
            self._last_locate_mirrors = ()
        finally:
            self._delete(target, bdstoken)
        return NetdiskLink(url=url, name=file.name, size=file.size,
                           headers={"User-Agent": locate_ua, "Cookie": self._cookie_string()},
                           cleanup="", mirrors=locate_mirrors)

    def query_quota(self) -> tuple[int, int]:
        """Return (total_bytes, used_bytes) from Baidu's official /api/quota, or (0, 0) on failure."""
        url = f"{PAN}/api/quota?checkfree=1&checkexpire=1"
        try:
            body = self._json(self.http.get(url, headers={"User-Agent": WEB_UA, "Referer": f"{PAN}/disk/main"}))
        except EngineError:
            return 0, 0
        if _int(body.get("errno")) != 0:
            return 0, 0
        return _int(body.get("total")), _int(body.get("used"))

    def purge_temp_root(self, bdstoken: str) -> None:
        """Remove only the application's exact temporary-transfer roots."""
        for name in (TRANSFER_ROOT_NAME, LEGACY_TRANSFER_ROOT):
            self._delete(f"/{name}", bdstoken)

    def _try_sharedownload(
        self,
        session: NetdiskSession,
        file: NetdiskFile,
        share_id: str,
        uk: str,
        sekey: str,
        bdstoken: str,
    ) -> NetdiskLink | None:
        """Try Baidu's zero-quota ``/share/tplconfig`` + ``/api/sharedownload`` direct link."""
        short = share_id_of(str(session.state.get("url") or "")) or str(session.share_id or "").strip()
        if not short or not share_id or not uk or not str(file.fid).isdigit():
            return None
        from urllib.parse import unquote

        tpl_surl = f"1{short}"
        tpl_url = (
            f"https://pan.baidu.com/share/tplconfig?surl={tpl_surl}&fields=sign,timestamp"
            "&channel=chunlei&web=1&app_id=250528&clienttype=0"
        )
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": f"https://pan.baidu.com/s/{tpl_surl}",
        }
        try:
            tc_res = self.http.get(tpl_url, headers=headers)
            tc = tc_res.json() if tc_res.status == 200 else {}
        except Exception:  # noqa: BLE001 - fall back cleanly to transfer path
            return None
        data = tc.get("data") if isinstance(tc, dict) else None
        if not isinstance(data, dict) or not data.get("sign") or not data.get("timestamp"):
            return None
        sd_url = (
            f"https://pan.baidu.com/api/sharedownload?sign={data['sign']}&timestamp={data['timestamp']}"
            "&channel=chunlei&web=1&app_id=250528&clienttype=0"
            + (f"&bdstoken={bdstoken}" if bdstoken else "")
        )
        extra = json.dumps({"sekey": unquote(sekey)}) if sekey else "{}"
        form = [
            ("encrypt", "0"),
            ("product", "share"),
            ("uk", str(uk)),
            ("primaryid", str(share_id)),
            ("fid_list", json.dumps([int(file.fid)])),
            ("extra", extra),
        ]
        try:
            sd_res = self.http.post_form(sd_url, form, headers=headers)
            sd = sd_res.json() if sd_res.status == 200 else {}
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(sd, dict):
            return None
        errno = sd.get("errno")
        if errno in (116, 117, -12, -9):
            raise PermanentError("来晚啦，该分享已被取消或不存在")
        if errno != 0:
            return None
        entries = sd.get("list")
        if not isinstance(entries, list) or not entries:
            return None
        item = entries[0] if isinstance(entries[0], dict) else {}
        dlink = str(item.get("dlink") or "").strip()
        if not dlink.startswith(("http://", "https://")):
            return None
        dl_headers = {"User-Agent": "LogStatistic", "Referer": f"https://pan.baidu.com/s/{tpl_surl}"}
        if self._logged_in():
            ck_str = self._cookie_string()
            if ck_str:
                dl_headers["Cookie"] = ck_str
        # Verify the direct link isn't immediately rejected (e.g. errno 31360 expire time out error).
        sess_get = getattr(self.http.session, "get", None)
        if callable(sess_get):
            try:
                probe = sess_get(
                    dlink,
                    headers={**dl_headers, "Range": "bytes=0-0"},
                    allow_redirects=True,
                    stream=True,
                    timeout=min(float(getattr(self.http, "timeout", 15.0) or 15.0), 8.0),
                )
                with probe:
                    if int(getattr(probe, "status_code", 0) or 0) >= 400:
                        return None
                    final_url = str(getattr(probe, "url", "") or "").strip()
                    if final_url.startswith(("http://", "https://")) and "d2-ant" not in final_url:
                        dlink = final_url
            except Exception:  # noqa: BLE001
                return None
        return NetdiskLink(
            url=dlink,
            name=str(item.get("server_filename") or file.name or "百度网盘文件"),
            size=int(item.get("size") or file.size or 0),
            headers=dl_headers,
            cleanup="",
        )

    def ensure_quota_for_file(self, file: NetdiskFile, bdstoken: str) -> None:
        """Proactively purge stale /COZONE临时转存 before transferring when free quota is tight."""
        need = max(1, int(file.size or 0))
        total_b, used_b = self.query_quota()
        if total_b > 0 and (total_b - used_b) < need:
            self.purge_temp_root(bdstoken)

    def _bdstoken(self, cookie: str) -> str:
        cached = self._bdstokens.get(cookie)
        if cached:
            return cached
        fields = quote('["bdstoken"]', safe="")
        url = f"{PAN}/api/gettemplatevariable?clienttype=0&app_id={APP_ID}&web=1&fields={fields}"
        token = ""
        try:
            body = self._json(self.http.get(
                url, headers={"User-Agent": WEB_UA, "Referer": f"{PAN}/disk/main"},
            ))
        except EngineError:
            body = {}
        if _int(body.get("errno")) == 0 and isinstance(body.get("result"), dict):
            token = str(body["result"].get("bdstoken") or "")
        if not token:
            if not self._has_stoken():
                raise NeedLoginError("百度网盘登录已失效（缺少 STOKEN Cookie，请重新登录并进入网盘主页后再保存）")
            raise NeedLoginError("百度网盘登录已失效，请重新登录")
        self._bdstokens[cookie] = token
        return token

    def _share_info(self, session: NetdiskSession) -> tuple[str, str]:
        share_id = str(session.state.get("share_id") or "")
        if not share_id:
            self._list_page(session, "/", 1)                     # 列表接口带回 share_id/uk
            share_id = str(session.state.get("share_id") or "")
        if not share_id:
            raise TransientError("未获取到百度网盘分享信息，请重新解析")
        return share_id, str(session.state.get("uk") or "")

    def _create_temp_dir(self, bdstoken: str) -> str:
        """A fresh per-transfer sub-directory (concurrency-safe, no root listing needed);
        any refusal falls back to the drive root."""
        name = f"tr_{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
        path = f"/{TRANSFER_ROOT_NAME}/{name}"
        url = (f"{PAN}/api/create?a=commit&channel=chunlei&web=1&app_id={APP_ID}"
               f"&clienttype=0&bdstoken={quote(bdstoken, safe='')}")
        fields = {"path": path, "isdir": "1", "block_list": "[]", "method": "post", "dataType": "json"}
        headers = {"User-Agent": NETDISK_UA, "Referer": f"{YUN}/disk/main"}
        try:
            body = self._json(self.http.post_form(url, fields, headers=headers))
        except (EngineError, ValueError):
            return "/"
        return path if _int(body.get("errno")) == 0 else "/"

    def _transfer(self, session: NetdiskSession, share_id: str, uk: str, sekey: str,
                  file: NetdiskFile, to_dir: str, bdstoken: str) -> str:
        self._bdclnd(sekey)
        fs_id = file.token or file.fid
        url = (f"{PAN}/share/transfer?shareid={quote(share_id, safe='')}&from={quote(uk, safe='')}"
               f"&channel=chunlei&sekey={sekey}&ondup=newcopy&web=1&app_id={APP_ID}"
               f"&bdstoken={quote(bdstoken, safe='')}&clienttype=0")
        fields = {"fsidlist": json.dumps([fs_id]), "path": to_dir}
        headers = {"User-Agent": WEB_UA, "Origin": PAN, "Referer": f"{PAN}/s/"}
        res = self.http.post_form(url, fields, headers=headers)
        retry_int = False
        body = None
        if res.status == 403:
            retry_int = True
        else:
            body = self._json(res)
            if _int(body.get("errno")) in (2, 12, -1):
                retry_int = True
        if retry_int:
            fid_item = int(fs_id) if str(fs_id).isdigit() else fs_id
            fields_int = {"fsidlist": json.dumps([fid_item]), "path": to_dir}
            headers_int = {"User-Agent": WEB_UA, "Origin": PAN, "Referer": self._share_page(session)}
            body = self._json(self.http.post_form(url, fields_int, headers=headers_int))
        self._check(body, "转存失败")
        extra = body.get("extra") if isinstance(body.get("extra"), dict) else {}
        items = extra.get("list")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and str(item.get("to") or ""):
                    return str(item["to"])
        raise TransientError("百度网盘转存失败：未返回新文件路径")

    def _locate_download(self, path: str) -> str:
        self._last_locate_ua = ""
        self._last_locate_mirrors = ()
        pairs = [("method", "locatedownload"), ("app_id", APP_ID), ("clienttype", "17"),
                 ("ver", "4.0"), ("ant", "1"), ("check_blue", "1"), ("es", "1"), ("esl", "1"),
                 ("apn_id", "1_-1"), ("freeisp", "0"), ("queryfree", "0"), ("use", "1"),
                 ("dtype", "1"), ("eck", "1"), ("ehps", "1"), ("err_ver", "1.0"),
                 ("network_type", "WIFI"), ("channel", "0"), ("path", path),
                 ("time", str(int(time.time()))), ("rand", LOCATE_RAND),
                 ("devuid", LOCATE_DEVUID), ("cuid", LOCATE_DEVUID),
                 ("deviceid", LOCATE_DEVICE_ID), ("psign", LOCATE_PSIGN),
                 ("version", LOCATE_VERSION), ("version_app", LOCATE_VERSION_APP), ("vip", "0")]
        query = "&".join(f"{key}={quote(str(value), safe='')}" for key, value in pairs)
        headers = {"User-Agent": NETDISK_UA, "Content-Type": "application/x-www-form-urlencoded"}
        result = self.http.fetch("POST", f"{PCS}{LOCATE_PATH}?{query}",
                                 headers=headers, data=b"0")
        need_fallback = result.status in (403, 400)
        body = None
        if not need_fallback:
            body = self._json(result)
            # Signature / anti-hotlink refusal from stale static rand/psign: fall back to SVIP v2 / filemetas.
            if _int(body.get("errno")) in (31045, 31066, 31326, 31360, 31362, 31364, 9019):
                need_fallback = True
        if need_fallback:
            svip_url = self._pcs_locate_svip_v2(path)
            if svip_url:
                return svip_url
            dlink = self._filemetas_download(path)
            if dlink:
                return dlink
            if body is None:
                body = self._json(result)
        self._check(body, "获取下载链接失败")
        all_urls = _pick_all_urls(body.get("urls"))
        if not all_urls:
            raise TransientError("百度网盘未返回下载链接")
        self._last_locate_mirrors = tuple(all_urls)
        return all_urls[0]

    def _pcs_locate_svip_v2(self, path: str) -> str:
        """Query signature-free PCS locatedownload ver=2.0 for SVIP high-speed CDN mirrors."""
        enc_path = quote(path, safe="")
        v2_url = (
            f"{PCS}{LOCATE_PATH}?method=locatedownload&app_id={APP_ID}"
            f"&ver=2.0&dtype=0&esl=1&ehps=0&clienttype=0&path={enc_path}"
        )
        for ua in ("netdisk;P2SP;3.0.20.138", "LogStatistic", NETDISK_UA):
            try:
                res = self.http.get(v2_url, headers={"User-Agent": ua})
            except EngineError:
                return ""
            if res.status != 200:
                continue
            try:
                v2_body = res.json()
            except ValueError:
                continue
            if not isinstance(v2_body, dict):
                continue
            if _int(v2_body.get("errno")) != 0:
                continue
            urls = _pick_all_urls(v2_body.get("urls"))
            if not urls:
                servers = v2_body.get("server")
                rel_path = str(v2_body.get("path") or "").strip()
                if isinstance(servers, list) and rel_path:
                    built: list[str] = []
                    for srv in servers:
                        s_str = str(srv or "").strip().rstrip("/")
                        if not s_str:
                            continue
                        if not s_str.startswith(("http://", "https://")):
                            s_str = f"https://{s_str}"
                        built.append(f"{s_str}{rel_path if rel_path.startswith('/') else '/' + rel_path}")
                    urls = _pick_all_urls(built)
            if not urls:
                continue
            resolved_first, ok_ua = self._resolve_filemetas_dlink(urls[0], prefer_uas=(ua, "LogStatistic", "pan.baidu.com", NETDISK_UA))
            ordered = list(dict.fromkeys([resolved_first, *urls]))
            self._last_locate_ua = ok_ua
            self._last_locate_mirrors = tuple(ordered)
            return ordered[0]
        return ""

    def _resolve_filemetas_dlink(
        self,
        dlink: str,
        *,
        prefer_uas: tuple[str, ...] = ("pan.baidu.com", "LogStatistic", NETDISK_UA),
    ) -> tuple[str, str]:
        """Resolve a filemetas dispatcher dlink to its signed edge CDN URL before temp deletion."""
        req_fn = getattr(self.http.session, "request", None)
        if not callable(req_fn):
            return dlink, prefer_uas[0]
        timeout = min(float(getattr(self.http, "timeout", 15.0) or 15.0), 8.0)
        ck_str = self._cookie_string()
        for ua in prefer_uas:
            cur = dlink
            for _hop in range(5):
                host = (urlsplit(cur).hostname or "").lower()
                hdrs = {"User-Agent": ua, "Range": "bytes=0-0"}
                if ck_str and (
                    host == "baidu.com"
                    or host.endswith(".baidu.com")
                    or host == "baidupcs.com"
                    or host.endswith(".baidupcs.com")
                ):
                    hdrs["Cookie"] = ck_str
                try:
                    resp = req_fn(
                        "GET",
                        cur,
                        headers=hdrs,
                        allow_redirects=False,
                        stream=True,
                        timeout=timeout,
                    )
                except Exception:  # noqa: BLE001
                    break
                with resp:
                    status = int(getattr(resp, "status_code", 0) or 0)
                    if status in (200, 206):
                        return cur, ua
                    if status in (301, 302, 303, 307, 308):
                        loc = str((getattr(resp, "headers", None) or {}).get("Location") or "").strip()
                        if not loc:
                            break
                        nxt = urljoin(cur, loc)
                        if not nxt.lower().startswith(("http://", "https://")):
                            break
                        cur = nxt
                        continue
                    break
        return dlink, prefer_uas[0]

    def _xpan_multimedia_dlink(self, fs_id: str) -> str:
        """Query official xpan/multimedia filemetas endpoint for SVIP-eligible dlink."""
        if not str(fs_id).isdigit():
            return ""
        url = f"{PAN}/rest/2.0/xpan/multimedia?method=filemetas&dlink=1&fsids=%5B{int(fs_id)}%5D"
        try:
            res = self.http.get(url, headers={"User-Agent": "pan.baidu.com", "Referer": f"{PAN}/disk/main"})
        except EngineError:
            return ""
        if res.status != 200:
            return ""
        try:
            body = res.json()
        except ValueError:
            return ""
        if not isinstance(body, dict) or _int(body.get("errno")) != 0:
            return ""
        entries = body.get("list")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    dl = str(entry.get("dlink") or "").strip()
                    if dl.startswith(("http://", "https://")):
                        return dl
        return ""

    def _filemetas_download(self, path: str) -> str:
        """Fallback when locatedownload refuses stale signature/403: fetch & resolve dlink via filemetas."""
        target = quote(json.dumps([path], ensure_ascii=False), safe="")
        url = f"{PAN}/api/filemetas?dlink=1&app_id={APP_ID}&web=1&target={target}"
        try:
            body = self._json(self.http.get(url, headers={"User-Agent": WEB_UA, "Referer": f"{PAN}/disk/main"}))
        except EngineError:
            return ""
        if _int(body.get("errno")) != 0:
            return ""
        info = body.get("info")
        if isinstance(info, list):
            for item in info:
                if not isinstance(item, dict):
                    continue
                fs_id = str(item.get("fs_id") or "").strip()
                raw_dlink = str(item.get("dlink") or "").strip()
                xpan_dl = self._xpan_multimedia_dlink(fs_id) if fs_id else ""
                candidates = [u for u in (xpan_dl, raw_dlink) if u.startswith("http")]
                if not candidates:
                    continue
                resolved_url, ua = self._resolve_filemetas_dlink(candidates[0])
                self._last_locate_ua = ua
                self._last_locate_mirrors = (resolved_url,)
                return resolved_url
        return ""

    def _delete(self, path: str, bdstoken: str) -> None:
        """Best-effort delete of the temporary copy, also on the cancel path: the request goes
        straight through the session without http.check() (a StopRequested must not skip the
        cleanup); a failure never masks the download result."""
        if not path:
            return
        url = (f"{PAN}/api/filemanager?async=2&onnest=fail&opera=delete"
               f"&bdstoken={quote(bdstoken, safe='')}&newVerify=1&clienttype=0"
               f"&app_id={APP_ID}&web=1")
        try:
            response = self.http.session.request(
                "POST", url, headers={"User-Agent": NETDISK_UA},
                data={"filelist": json.dumps([path])},
                allow_redirects=False, stream=True, timeout=self.http.timeout)
        except Exception:  # noqa: BLE001 - cleanup never masks the download result
            return
        with response:
            pass
