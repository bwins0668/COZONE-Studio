"""Cookie *status* (Cookie 状态): what login state each platform would send, and whether it still looks
usable -- without ever touching cookie values.

For every platform :func:`cookie_status` resolves the effective source (the same decision as
``Settings.cookie_spec``: 无 / 登录助手 / cookies.txt 文件 / 浏览器 <name>) and, for a file source, parses
the Netscape ``cookies.txt`` tolerantly (:func:`parse_netscape`) keeping only name / domain / expiry per
cookie.  The "session-relevant" cookies of a platform (:data:`SESSION_COOKIES`) decide the state:

    ok           正常            every key cookie present, none expires within SOON_DAYS
    soon         7 天内过期      the earliest key-cookie expiry is within SOON_DAYS
    expired      已过期          a key cookie's expiry is in the past
    missing_key  缺少关键 Cookie the primary key cookie (first name) is not in the file
    no_file      文件不存在      the configured / login-helper file is missing or empty
    malformed    文件无法解析    the file exists but holds no Netscape cookie line
    browser      由浏览器提供    "从浏览器读取" -- nothing is inspected (the browser's store is never read here)
    none         未配置          mode "none", or "auto" without a saved login

GUI-agnostic: ``gui/cookie_dialog.py`` shows the table, the main window appends :func:`need_login_hint`
to NEED_LOGIN failures.  Values never leave :func:`parse_netscape` and nothing here logs.

v0.11 additions:

* ``cookies/<platform>.meta.json`` next to the login helper's export (:func:`read_login_meta` /
  :func:`write_login_meta`): the account nickname the login window read (``confirmed`` = the site said who is
  logged in), when it was saved, the window's user agent and the last 「检查登录」 (``check``).  Written
  atomically; :func:`known_nicknames` feeds the diagnostics redaction.
* :func:`check_login` (「检查登录」): one read-only request with the same cookies, user agent and proxy as a
  download task -- B站 ``x/web-interface/nav``, 小红书 the ``user.loggedIn`` of a page state (the engine's own
  test), 抖音 ``user/profile/self`` (only with a login cookie) -- optionally followed by a dry run that lists the
  first 2 posts of a profile (nothing is downloaded).  Other platforms: the local cookie state only.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .settings import LOGIN_PLATFORMS, Settings, atomic_write_text, cookies_dir, login_cookie_file

_log = logging.getLogger("cozone.cookies")

SOON_DAYS = 7
# expiry sanity range (audit K1): values above MS_THRESHOLD are milliseconds (same rule as
# engines/common.day_str); anything still beyond MAX_EXPIRY (2100-01-01) or negative is not a usable
# timestamp (time.localtime raises OSError on Windows) and counts as a session cookie, like a non-numeric one
MS_THRESHOLD = 1e11
MAX_EXPIRY = 4102444800.0

# per platform: the cookies that carry the login; the FIRST one is required ("primary"), the others are
# reported when missing but do not flip the state (some exporters leave them out)
SESSION_COOKIES: dict[str, tuple[str, ...]] = {
    "instagram": ("sessionid", "ds_user_id"),
    "x": ("auth_token", "ct0"),
    "threads": ("sessionid",),
    "weibo": ("SUB", "SUBP"),
    "bilibili": ("SESSDATA", "bili_jct"),
    "douyin": ("sessionid", "sessionid_ss"),
    "tiktok": ("sessionid",),
    "xiaohongshu": ("web_session",),
    # v0.48 netdisk cookie logins (P3); pan123/aliyun authenticate with a Bearer token in login_meta,
    # not a session cookie (see TOKEN_LOGIN), so their key-cookie tuple is empty.
    "quark": ("__pus",),
    "uc": ("__pus",),
    "baidu": ("BDUSS",),
    "pan123": (),
    "aliyun": (),
}
# v0.48: token-based netdisk logins detected via login_meta (field name), not the cookie file.
TOKEN_LOGIN: dict[str, str] = {"pan123": "authorToken", "aliyun": "access_token"}
TOKEN_LOGIN_FIELDS: dict[str, tuple[str, ...]] = {
    "pan123": ("authorToken",),
    "aliyun": ("access_token", "refresh_token"),
}
# per platform: the domains a key cookie must belong to (suffix match on the domain without its leading
# dot).  A merged export holding ``.douyin.com sessionid`` must not make TikTok look logged in (audit K2).
# Kept in step with gui/login_dialog.COOKIE_DOMAINS (the login helper exports exactly these domains).
SESSION_DOMAINS: dict[str, tuple[str, ...]] = {
    "instagram": ("instagram.com",),
    "x": ("x.com", "twitter.com"),
    "threads": ("threads.com", "threads.net", "instagram.com"),
    "weibo": ("weibo.com", "weibo.cn", "sina.com.cn"),
    "bilibili": ("bilibili.com",),
    "douyin": ("douyin.com",),
    "tiktok": ("tiktok.com",),
    "xiaohongshu": ("xiaohongshu.com", "rednote.com"),       # rednote.com: where overseas logins live
    # v0.48 netdisk platforms (P3)
    "quark": ("quark.cn",),
    "uc": ("uc.cn",),
    "baidu": ("baidu.com",),
    "pan123": ("123pan.com", "123pan.cn", "123684.com", "123865.com", "123912.com"),
    "aliyun": ("alipan.com", "aliyundrive.com"),
}

SOURCE_TEXT ={"none": "无", "login": "登录助手", "file": "cookies.txt 文件", "browser": "浏览器"}
STATE_TEXT = {
    "ok": "正常", "soon": f"{SOON_DAYS} 天内过期", "expired": "已过期", "missing_key": "缺少关键 Cookie",
    "no_file": "文件不存在", "malformed": "文件无法解析", "browser": "由浏览器提供", "none": "未配置",
}
# semantic colour name (gui/app.py SEMANTIC_COLORS) per state; "" = default text colour
STATE_COLOR = {"ok": "ok", "soon": "warn", "expired": "error", "missing_key": "error", "no_file": "error",
               "malformed": "error", "browser": "muted", "none": "muted"}


@dataclass
class CookieInfo:
    """One cookie line of a Netscape file -- deliberately without the value."""
    name: str
    domain: str
    expires: float = 0.0          # unix time; 0 = session cookie (no expiry)
    secure: bool = False


@dataclass
class CookieStatus:
    platform: str
    source: str                       # none | login | file | browser
    path: str = ""                    # the file inspected (login helper export or user file)
    browser: str = ""                 # for source == "browser"
    state: str = "none"               # see module docstring
    count: int = 0                    # cookies in the file
    domains: list[str] = field(default_factory=list)
    key_names: list[str] = field(default_factory=list)      # SESSION_COOKIES found in the file
    missing: list[str] = field(default_factory=list)        # SESSION_COOKIES not found
    earliest_expiry: Optional[float] = None                 # of the key cookies (None: session cookies only)
    days_left: Optional[int] = None                         # floor((earliest_expiry - now) / 86400), may be < 0

    # ---------------------------------------------------------------- texts
    @property
    def source_text(self) -> str:
        if self.source == "browser":
            return f"浏览器 {self.browser}".strip()
        return SOURCE_TEXT.get(self.source, self.source)

    @property
    def state_text(self) -> str:
        return STATE_TEXT.get(self.state, self.state)

    @property
    def color(self) -> str:
        return STATE_COLOR.get(self.state, "")

    @property
    def usable(self) -> bool:
        """Whether a task of this platform would send a login state that looks valid right now."""
        return self.state in ("ok", "soon", "browser")

    def expiry_text(self) -> str:
        """'2026-11-20（还有 19 天）' / '已于 2026-10-01 过期' / '会话 Cookie（不过期）' / ''."""
        if self.earliest_expiry is None:
            return "会话 Cookie（不过期）" if self.key_names else ""
        try:
            day = time.strftime("%Y-%m-%d", time.localtime(self.earliest_expiry))
        except (OSError, OverflowError, ValueError):          # out of range for the C library (defence in depth)
            return "到期时间无效"
        d = self.days_left if self.days_left is not None else 0
        if d < 0:
            return f"已于 {day} 过期"
        return f"{day}（{'今天' if d == 0 else f'还有 {d} 天'}）"

    def detail(self) -> str:
        """Tooltip: source, counts, key cookies, missing ones.  Never a value."""
        parts = [f"来源：{self.source_text}"]
        if self.path:
            parts.append(f"文件：{self.path}")
        if self.source in ("login", "file") and self.state not in ("no_file",):
            parts.append(f"{self.count} 个 Cookie，{len(self.domains)} 个域名" +
                         (f"：{', '.join(self.domains[:6])}{'…' if len(self.domains) > 6 else ''}" if self.domains else ""))
            if self.key_names:
                parts.append("关键 Cookie：" + ", ".join(self.key_names))
            if self.missing:
                parts.append("缺少：" + ", ".join(self.missing))
            exp = self.expiry_text()
            if exp:
                parts.append("到期：" + exp)
        parts.append("状态：" + self.state_text)
        return "\n".join(parts)

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in ("platform", "source", "path", "browser", "state", "count", "domains",
                                            "key_names", "missing", "earliest_expiry", "days_left")}
        d.update(source_text=self.source_text, state_text=self.state_text, color=self.color, usable=self.usable,
                 expiry_text=self.expiry_text())
        return d

    def __getitem__(self, key: str):
        """dict-style access (``status["state"]``) for callers that treat the status as a plain dict."""
        return self.to_dict()[key]


# ====================================================================== parsing
def parse_netscape(path: str | Path) -> list[CookieInfo]:
    """Cookies (name / domain / expiry only) of a Netscape ``cookies.txt``.

    Tolerant: comment / blank lines are skipped, the ``#HttpOnly_`` prefix some exporters write is
    accepted, a line is split on tabs and -- when that gives fewer than 6 fields -- on any whitespace;
    lines that still do not look like a cookie are ignored; a non-numeric, negative or out-of-range
    expiry counts as a session cookie and a millisecond expiry is converted to seconds (see
    :data:`MS_THRESHOLD` / :data:`MAX_EXPIRY`).  Raises OSError when the file cannot be read."""
    out: list[CookieInfo] = []
    text = Path(path).read_text("utf-8-sig", errors="replace")
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.lstrip().startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < 6:
            fields = line.split()
        if len(fields) < 6:                     # 6: the value may be empty after a trailing tab
            continue
        domain, _flag, _path, secure, expires, name = fields[:6]
        name = name.strip()
        domain = domain.strip()
        if not name or not domain:
            continue
        out.append(CookieInfo(name=name, domain=domain, expires=normalize_expiry(expires),
                              secure=secure.strip().upper() == "TRUE"))
    return out


def normalize_expiry(raw) -> float:
    """Expiry field -> unix seconds, 0.0 for a session cookie / anything unusable (see :func:`parse_netscape`)."""
    try:
        exp = float(str(raw).strip() or 0)
    except (TypeError, ValueError):
        return 0.0
    if exp != exp or exp in (float("inf"), float("-inf")):      # NaN / inf
        return 0.0
    if exp > MS_THRESHOLD:
        exp /= 1000.0
    if exp <= 0 or exp > MAX_EXPIRY:
        return 0.0
    return exp


def domain_matches(domain: str, suffixes: tuple[str, ...]) -> bool:
    """``.www.x.com`` matches ``x.com``; ``x.com.evil`` and ``notx.com`` do not.  No suffixes -> every domain."""
    if not suffixes:
        return True
    d = domain.lstrip(".").lower().rstrip(".")
    return any(d == s or d.endswith("." + s) for s in suffixes)


def _domains(cookies: list[CookieInfo]) -> list[str]:
    return sorted({c.domain.lstrip(".").lower() for c in cookies if c.domain})


# ====================================================================== status
def _source(platform: str, settings: Settings) -> tuple[str, str, str]:
    """(source, path, browser) -- mirrors ``Settings.cookie_spec`` but also reports a configured file
    that does not exist (cookie_spec silently returns None for it)."""
    c = settings.cookie_choice(platform)      # tolerant: never raises on a hand-edited settings.json
    if c.mode == "none":
        return "none", "", ""
    if c.mode == "file":
        return ("file", c.file.strip(), "") if c.file.strip() else ("none", "", "")
    if c.mode == "browser":
        return "browser", "", c.browser or "firefox"
    f = login_cookie_file(platform)                       # "auto"
    if f.exists():
        return "login", str(f), ""
    return "none", "", ""


def has_token_login(platform: str, meta: Optional[dict] = None) -> bool:
    """True when ``platform`` is a token-login platform and ``login_meta`` holds a usable token."""
    fields = TOKEN_LOGIN_FIELDS.get(platform)
    if not fields:
        return False
    data = read_login_meta(platform) if meta is None else (meta or {})
    return any(bool(str(data.get(field) or "").strip()) for field in fields)


def cookie_status(platform: str, settings: Optional[Settings] = None, now: Optional[float] = None) -> CookieStatus:
    """Status of the login state ``platform`` would use (see module docstring).  Never raises."""
    s = settings if settings is not None else Settings.load()
    now = time.time() if now is None else float(now)
    if platform in TOKEN_LOGIN:
        # Check explicit mode == "none" BEFORE token_meta so opt-out reports source="none"
        # without carrying stale file/browser fields.
        if s.cookie_choice(platform).mode == "none":
            return CookieStatus(platform=platform, source="none", state="none")
        meta = read_login_meta(platform) or {}
        logged = has_token_login(platform, meta)
        return CookieStatus(platform=platform, source="login" if logged else "none",
                            state="ok" if logged else "none")
    source, path, browser = _source(platform, s)
    st = CookieStatus(platform=platform, source=source, path=path, browser=browser)
    if source == "none":
        st.state = "none"
        return st
    if source == "browser":
        st.state = "browser"
        return st
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size == 0:
            st.state = "no_file"
            return st
        cookies = parse_netscape(p)
    except OSError:
        st.state = "no_file"
        return st
    st.count = len(cookies)
    st.domains = _domains(cookies)
    if not cookies:
        st.state = "malformed"
        return st
    keys = SESSION_COOKIES.get(platform, ())
    doms = SESSION_DOMAINS.get(platform, ())
    by_name: dict[str, list[CookieInfo]] = {}
    for c in cookies:
        if c.name in keys and domain_matches(c.domain, doms):
            by_name.setdefault(c.name, []).append(c)
    st.key_names = [k for k in keys if k in by_name]
    st.missing = [k for k in keys if k not in by_name]
    if keys and keys[0] not in by_name:
        st.state = "missing_key"
        return st
    # the earliest expiry among the key cookies; a session cookie (0) has none
    expiries = [c.expires for k in st.key_names for c in by_name[k] if c.expires > 0]
    if expiries:
        st.earliest_expiry = min(expiries)
        st.days_left = int((st.earliest_expiry - now) // 86400)
        if st.earliest_expiry <= now:
            st.state = "expired"
        elif st.earliest_expiry - now < SOON_DAYS * 86400:
            st.state = "soon"
        else:
            st.state = "ok"
    else:
        st.state = "ok"
    return st


def all_cookie_status(settings: Optional[Settings] = None, now: Optional[float] = None) -> dict[str, CookieStatus]:
    s = settings if settings is not None else Settings.load()
    return {p: cookie_status(p, s, now) for p in LOGIN_PLATFORMS}


def need_login_hint(platform: str, settings: Optional[Settings] = None, now: Optional[float] = None) -> str:
    """Suffix for a 需要登录 failure explaining the likely cause from the cookie state, '' only when the
    cookies look fine (then the state gives no clue).  No login configured and the browser source -- the
    two most common causes -- get a hint too (audit K3).  v0.14: '' for a platform without a login (YouTube)."""
    if platform not in LOGIN_PLATFORMS:
        return ""
    try:
        st = cookie_status(platform, settings, now)
    except Exception:  # noqa: BLE001 - a hint must never break the failure path
        return ""
    if st.state == "expired":
        return "（Cookie 可能已过期）"
    if st.state == "soon":
        return "（Cookie 即将过期）"
    if st.state == "missing_key":
        return "（Cookie 文件缺少关键 Cookie）"
    if st.state in ("no_file", "malformed"):
        return "（Cookie 文件不可用）"
    if st.state == "none":
        return "（未配置登录 Cookie）"
    if st.state == "browser":
        return "（从浏览器读取 Cookie 可能失败：浏览器未登录或正在运行，可改用 cookies.txt）"
    return ""


# ====================================================================== login meta (v0.11)
META_KEYS = ("nickname", "confirmed", "saved_at", "ua", "site", "check",
             "authorToken", "access_token", "refresh_token")


def login_meta_file(platform: str) -> Path:
    return cookies_dir() / f"{platform}.meta.json"


def read_login_meta(platform: str) -> dict:
    """The meta of ``platform``'s saved login ({} when there is none or it is unreadable).  Never raises."""
    try:
        d = json.loads(login_meta_file(platform).read_text("utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    out = {k: d[k] for k in META_KEYS if k in d}
    if not isinstance(out.get("nickname", ""), str):
        out["nickname"] = "" if out["nickname"] is None else str(out["nickname"])   # null must not read "None"
    if not isinstance(out.get("check", {}), dict):
        out.pop("check", None)
    return out


def write_login_meta(platform: str, replace: bool = False, **fields) -> dict:
    """Merge ``fields`` into the meta (``replace``: start from scratch) and write it atomically.  Returns the new
    meta; a failed write is logged as a warning."""
    meta = {} if replace else read_login_meta(platform)
    meta.update({k: v for k, v in fields.items() if k in META_KEYS})
    try:
        atomic_write_text(login_meta_file(platform), json.dumps(meta, ensure_ascii=False, indent=1))
    except OSError as exc:
        _log.warning("无法保存 %s 的登录元数据：%s", platform, exc)
    return meta


def clear_login_meta(platform: str) -> None:
    try:
        login_meta_file(platform).unlink(missing_ok=True)
    except OSError:
        pass


def parse_pan123_token(raw: str) -> str:
    """网页 localStorage ``authorToken`` 的值 → 裸 JWT（去 surrounding 引号与 ``Bearer `` 前缀）。"""
    t = str(raw or "").strip()
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        t = t[1:-1].strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    if t.lower() in ("null", "undefined", "none"):
        return ""
    return t


def parse_aliyun_token(raw: str) -> dict:
    """网页 localStorage ``token`` → {refresh_token, access_token, nickname}。

    支持 JSON（refresh_token/refreshToken、access_token/accessToken、nick_name/user_name/nickname）
    或裸 refresh_token（20–128 位字母数字）；无效返回 {}。原创解析，仅取协议事实。
    """
    t = str(raw or "").strip()
    if not t:
        return {}
    try:
        obj = json.loads(t)
    except (ValueError, TypeError):
        obj = None
    if isinstance(obj, dict):
        refresh = str(obj.get("refresh_token") or obj.get("refreshToken") or "")
        if not refresh:
            return {}
        return {"refresh_token": refresh,
                "access_token": str(obj.get("access_token") or obj.get("accessToken") or ""),
                "nickname": str(obj.get("nick_name") or obj.get("user_name") or obj.get("nickname") or "")}
    if 20 <= len(t) <= 128 and t.isalnum():
        return {"refresh_token": t, "access_token": "", "nickname": ""}
    return {}


def known_nicknames() -> list[str]:
    """Every account nickname the login window saved (for the diagnostics redaction), longest first."""
    out = set()
    for p in LOGIN_PLATFORMS:
        m = read_login_meta(p)
        for nick in (m.get("nickname"), (m.get("check") or {}).get("nickname")):
            if isinstance(nick, str) and nick.strip():
                out.add(nick.strip())
    return sorted(out, key=lambda s: (-len(s), s))


def account_text(platform: str) -> str:
    """登录管理's 账号 column: the nickname, 「（未确认）」 for a saved login whose account was not read, ''."""
    m = read_login_meta(platform)
    nick = str(m.get("nickname") or "").strip()
    if nick:
        return nick
    return "（未确认）" if m.get("saved_at") else ""


# ====================================================================== 「检查登录」 (v0.11)
CHECK_STATE_TEXT = {"logged_in": "已登录", "guest": "未登录 / 游客", "unknown": "未能确认", "verify": "需要验证",
                    "error": "检查失败", "local": "只核对了本地 Cookie"}
LIST_PROBE_ITEMS = 2


@dataclass
class LoginCheck:
    platform: str
    state: str = "unknown"            # see CHECK_STATE_TEXT
    nickname: str = ""
    detail: str = ""                  # what was asked and what it said (no values)
    egress: str = "直连"              # 「直连」 / 「代理 http://host:port」
    site: str = ""                    # host that answered (a redirect shows here: www.rednote.com)
    listed: Optional[int] = None      # dry run of a profile: planned files of its first LIST_PROBE_ITEMS posts
    list_msg: str = ""
    at: float = field(default_factory=time.time)

    def text(self) -> str:
        """One line for the dialog: 「已登录：小号 · 试列 2 条：解析到 5 个文件 · 直连」."""
        head = CHECK_STATE_TEXT.get(self.state, self.state)
        if self.state == "logged_in" and self.nickname:
            head = f"已登录：{self.nickname}"
        parts = [head]
        if self.list_msg:
            parts.append(f"试列 {LIST_PROBE_ITEMS} 条：{self.list_msg}")
        # the line (直连 / 代理) only when a request was sent: the online check, or the 试列 of a local-only one
        if self.state != "local" or self.list_msg:
            parts.append(self.egress + (f"（{self.site}）" if self.site else ""))
        return " · ".join(parts)

    def to_dict(self) -> dict:
        return asdict(self)


def egress_text(proxy: Optional[str]) -> str:
    if not proxy:
        return "直连"
    try:
        from .diagnostics import redact_proxy

        return f"代理 {redact_proxy(proxy)}"
    except Exception:  # noqa: BLE001
        return "代理"


def _host(url: str) -> str:
    try:
        from urllib.parse import urlsplit

        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def _check_spec(platform: str, settings: Settings, url: str = ""):
    from .models import TaskOptions, TaskSpec

    sleep = settings.sleep.get(platform, 1.0) if isinstance(settings.sleep, dict) else 1.0
    return TaskSpec(url=url or "https://example.invalid/", platform=platform, kind="profile",
                    out_dir=str(cookies_dir().parent / "probe_tmp"), cookies=settings.cookie_spec(platform),
                    proxy=settings.proxy_for(platform),
                    options=TaskOptions(max_items=LIST_PROBE_ITEMS, file_workers=1, chunks=1, sleep=float(sleep or 0),
                                        timeout=30.0, dry_run=True))


def _check_bilibili(spec, res: LoginCheck) -> None:
    from ..engines.base import make_session

    s = make_session(spec, {"Referer": "https://www.bilibili.com/"})
    try:
        r = s.get("https://api.bilibili.com/x/web-interface/nav", timeout=20)
        res.site = _host(getattr(r, "url", "") or "") or "api.bilibili.com"
        try:
            d = r.json()
        except ValueError:
            d = {}
        data = d.get("data") if isinstance(d, dict) and isinstance(d.get("data"), dict) else {}
        if data.get("isLogin"):
            res.state, res.nickname = "logged_in", str(data.get("uname") or "").strip()
            res.detail = "B站 nav：已登录"
        elif r.status_code == 200 and isinstance(d, dict) and "code" in d:
            res.state, res.detail = "guest", f"B站 nav：未登录（code {d.get('code')}）"
        else:
            res.state, res.detail = "error", f"B站 nav：HTTP {r.status_code}"
    finally:
        s.close()


def _xhs_nickname(state) -> str:
    u = state.get("user") if isinstance(state, dict) else None
    info = u.get("userInfo") if isinstance(u, dict) else None
    nick = info.get("nickname") if isinstance(info, dict) else ""
    return str(nick or "").strip()


def _check_xiaohongshu(spec, res: LoginCheck) -> None:
    from ..engines import xiaohongshu_engine as XE
    from ..engines import xiaohongshu_parse as X
    from ..engines.base import make_session

    s = make_session(spec)
    logged = any(c.name == "web_session" and c.value and X.is_host((c.domain or "").lstrip("."), X.SITE_HOSTS)
                 for c in s.cookies)
    if not logged:                     # like the engine: a visitor gets fresh device ids, never a stored login
        s.close()
        s = XE.anonymous_session(spec)
    site = (X.login_sites(s.cookies) or [X.SITE])[0] if logged else X.SITE
    try:
        r = s.get(site + "/explore", headers=XE.WEB_HEADERS, timeout=20, allow_redirects=True)
        final = getattr(r, "url", "") or ""
        res.site = _host(final) or _host(site)
        issue = X.classify_final_url(final)
        if issue is None and r.status_code != 200:
            issue = X.issue_from_status(r.status_code) or X.PageIssue("server", str(r.status_code))
        if issue is not None:
            if issue.kind == "login":
                res.state, res.detail = "guest", "小红书跳转到登录页（未登录）"
            elif XE.is_verify(issue):
                res.state, res.detail = "verify", f"小红书要求安全验证（{issue.code or issue.kind}）"
            else:
                res.state, res.detail = "error", f"小红书没有正常返回页面（{issue.kind} {issue.code}）".strip()
            return
        state = X.extract_state(r.text)
        li = X.state_logged_in(state)
        if li is True:
            res.state, res.nickname, res.detail = "logged_in", _xhs_nickname(state), "小红书页面：已登录"
        elif li is False:
            res.state, res.detail = "guest", "小红书页面：游客（未登录）"
        else:
            res.state, res.detail = "unknown", "小红书页面没有登录状态信息"
    finally:
        s.close()


def _check_douyin(spec, res: LoginCheck) -> None:
    from ..engines.base import load_cookiejar
    from ..engines.dy_sign import LOGIN_COOKIES, DyClient

    jar = load_cookiejar(spec)
    if jar is None or not any(c.name in LOGIN_COOKIES and (c.domain or "").lstrip(".").endswith("douyin.com")
                              for c in jar):
        res.state, res.detail = "guest", "没有抖音登录 Cookie（sessionid）"
        return
    cl = DyClient(proxy=spec.proxy, cookiejar=jar)
    try:
        cl.open("https://www.douyin.com/")
        res.site = "www.douyin.com"
        d = cl.get_json("/aweme/v1/web/user/profile/self/", {"publish_video_strategy_type": "2",
                                                             "source": "channel_pc_web",
                                                             "personal_center_strategy": "1"}, retries=1)
        nick = str(((d or {}).get("user") or {}).get("nickname") or "").strip()
        if nick:
            res.state, res.nickname, res.detail = "logged_in", nick, "抖音 user/profile/self：已登录"
        else:
            code = (d or {}).get("status_code")
            res.state, res.detail = "unknown", f"抖音没有返回账号信息（status_code {code}）"
    finally:
        cl.close()


_CHECKERS: dict[str, Callable] = {"bilibili": _check_bilibili, "xiaohongshu": _check_xiaohongshu,
                                  "douyin": _check_douyin}
_LISTED = re.compile(r"解析到\s*(\d+)\s*个文件")


def _probe_list(spec, res: LoginCheck, runner: Optional[Callable] = None) -> None:
    """Dry run of a profile: the planned files of its first LIST_PROBE_ITEMS posts (nothing is written)."""
    from . import health

    root = health.probe_dir()
    run_dir = root / health.new_run_id()
    spec.out_dir = str(run_dir)
    try:
        r = (runner or health.run_probe)(spec)
        m = _LISTED.search(r.msg or "")
        res.listed = int(m.group(1)) if (r.ok and m) else (0 if r.ok else None)
        res.list_msg = r.msg if r.ok else f"失败：{r.msg}"
    finally:
        health.cleanup_probe_dir(run_dir, parent=root)


def login_check_block(platform: str, settings: Settings, scheduler=None) -> str:
    """A local snapshot of why an explicit login check must not send requests."""
    from . import login_guard

    try:
        if login_guard.held(platform) is not None or (
                scheduler is not None and platform in scheduler.held_platforms()):
            return "正在等待人工验证，请先处理验证"
        if platform in (settings.paused_platforms or ()):
            return "这个平台已暂停，请先继续本平台"
        if scheduler is not None:
            waits = scheduler.export_waits()
            if float(waits.get("cooldown_until", {}).get(platform, 0) or 0) > scheduler.clock():
                return "这个平台仍在冷却，请等冷却结束后再检查"
    except Exception:  # noqa: BLE001 - unreadable protection is not permission to probe
        return "暂时无法读取平台保护状态，请稍后再检查"
    return ""


def check_login(platform: str, settings: Optional[Settings] = None, profile_url: str = "", record: bool = True,
                runner: Optional[Callable] = None) -> LoginCheck:
    """「检查登录」 of ``platform`` (see the module docstring); with ``profile_url`` (a profile of this platform)
    also a dry run of its first posts.  ``record`` stores the result as the meta's ``check``.  Never raises."""
    s = settings if settings is not None else Settings.load()
    blocked = login_check_block(platform, s)
    if blocked:
        result = LoginCheck(platform=platform, state="local", detail=blocked + "；本次未联网，也未试列主页")
        if record:
            write_login_meta(platform, check=result.to_dict())
        return result
    spec = _check_spec(platform, s)
    res = LoginCheck(platform=platform, egress=egress_text(spec.proxy))
    try:
        fn = _CHECKERS.get(platform)
        if fn is None:
            st = cookie_status(platform, s)
            res.state = "local"
            res.detail = f"只核对了本地 Cookie（未联网）：{st.source_text} · {st.state_text}"
        else:
            fn(spec, res)
    except Exception as e:  # noqa: BLE001 - a check reports, it never breaks the dialog
        res.state, res.detail = "error", f"{type(e).__name__}: {str(e)[:160]}"
    if profile_url and platform == "instagram":
        res.detail += "；Instagram 不试列主页，请在主窗口查看链接预览并显式开始下载"
    elif profile_url:
        try:
            _probe_list(_check_spec(platform, s, profile_url), res, runner)
        except Exception as e:  # noqa: BLE001
            res.list_msg = f"失败：{type(e).__name__}"
        if res.state == "local":
            # the Cookie itself was only looked at locally, but the 试列 went online (through res.egress)
            res.detail = res.detail.replace("（未联网）", f"（Cookie 未联网核对；试列经{res.egress}）", 1)
    if record:
        write_login_meta(platform, check=res.to_dict())
    return res


__all__ = ["CookieInfo", "CookieStatus", "SESSION_COOKIES", "SESSION_DOMAINS", "TOKEN_LOGIN",
           "TOKEN_LOGIN_FIELDS", "has_token_login", "SOON_DAYS", "MAX_EXPIRY",
           "MS_THRESHOLD", "STATE_TEXT", "STATE_COLOR", "SOURCE_TEXT", "parse_netscape", "normalize_expiry",
           "domain_matches", "cookie_status", "all_cookie_status", "need_login_hint",
           "login_meta_file", "read_login_meta", "write_login_meta", "clear_login_meta", "known_nicknames",
           "account_text", "LoginCheck", "check_login", "login_check_block", "egress_text", "CHECK_STATE_TEXT"]
