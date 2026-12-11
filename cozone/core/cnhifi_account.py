"""User-authorized CNHiFi (hires.cnhifi.net) VIP session with anti-risk-control safeguards.

Security & Anti-Risk-Control design ("避免安全风控"):
1. Plaintext phone/password is used ONLY in RAM during a single login POST and never
   written to disk, logs, exceptions, or diagnostics bundles. Only masked phone ID
   and site-issued session cookies are persisted under Windows DPAPI.
2. Strict serial pacing lock: max 1 concurrent HTTP request, >=2.5s + jitter cooldown
   between live requests, bounded TTL RAM cache for search/detail pages, and zero
   background batch prefetching.
3. Daily soft request budget + automatic 30-minute circuit breaker on 403/429/WAF/
   blacklist warnings, refusing retries until cooldown expires or user resets.
"""
from __future__ import annotations

from collections import OrderedDict
from .legacy_names import legacy_schema
from datetime import date
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
import json
import logging
import math
from pathlib import Path
import random
import re
import threading
import time
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from . import media_transport as T

_log = logging.getLogger("cozone.cnhifi_account")

ORIGIN = "https://hires.cnhifi.net"
HOST = "hires.cnhifi.net"
DISPLAY_NAME = "CNHiRes / CNHiFi (cnhires.com 会员库)"
ALIAS_HOSTS = ("cnhires.com", "www.cnhires.com", "hires.cnhifi.net", "cnhifi.net", "www.cnhifi.net")
LOGIN_URL = ORIGIN + "/user/?action=login"
USER_URL = ORIGIN + "/user/?action=user"
MAX_COOKIES = 48
MAX_STATE_SECONDS = 30 * 86400

SCHEMA = "cozone.cnhifi-account.v1"
STORE_FILENAME = "cnhifi_account.bin"

DEFAULT_MIN_INTERVAL = 2.5
DEFAULT_JITTER = 0.6
DEFAULT_MAX_DAILY = 180
DEFAULT_RISK_COOLDOWN = 30 * 60.0
SEARCH_CACHE_TTL = 300.0
SHOW_CACHE_TTL = 900.0
MAX_SEARCH_CACHE = 24
MAX_SHOW_CACHE = 64

_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_PHONE = re.compile(r"1[3-9]\d{9}\Z")
_ITEM_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_BROWSE_CAT = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
_COOKIE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_AUTH_COOKIES = frozenset(("acc", "uid"))
_STATE_KEYS = frozenset(("name", "value", "expires"))
_VIP_RE = re.compile(r"会员级别[:：]?\s*(?:<[^>]+>\s*)*([^<\r\n]{2,24})", re.I)
MAX_PERSISTED_COOLDOWN = 24 * 3600.0

# Module-wide anti-risk-control pacing: login workers and active_account() build separate instances,
# so the 'one live request at a time + >=2.5s spacing' contract must live at module scope.
_IO_LOCK = threading.Lock()
_LAST_IO_AT = 0.0
# One writer at a time for the DPAPI store; a stale instance must not clobber a newer login.
_STORE_LOCK = threading.RLock()


def _reset_pacing_state() -> None:
    """Test hook: forget the module-wide last-request timestamp (no live request may run)."""
    global _LAST_IO_AT
    _LAST_IO_AT = 0.0


def _disk_key_of(path: Path) -> tuple[int, int] | None:
    """File identity used to detect a store changed by another instance since our last read/write."""
    try:
        stat = path.stat()
    except (OSError, ValueError):
        return None
    return (stat.st_mtime_ns, stat.st_size)


class CnhifiAccountError(T.MediaTransportError):
    """A CNHiFi account or risk-control error; messages never leak raw credentials."""

    def __init__(self, message: str, *, code: str = "error"):
        super().__init__(message)
        self.code = code


def _need(condition: bool, message: str = "CNHiFi 会话策略无效", *, code: str = "error") -> None:
    if not condition:
        raise CnhifiAccountError(message, code=code)


def mask_phone(phone: str) -> str:
    raw = str(phone or "").strip()
    if _PHONE.fullmatch(raw):
        return f"{raw[:3]}****{raw[-4:]}"
    if len(raw) >= 4:
        return f"{raw[:2]}****{raw[-2:]}"
    return "VIP 账号" if raw else ""


def canonicalize_cnhires_url(url_or_host: str) -> str:
    """Map cnhires.com / www.cnhires.com (and cnhifi aliases) seamlessly to https://hires.cnhifi.net.

    Solves cnhires.com's SSL hostname mismatch while preserving any path, query, and fragment.
    Non-CNHiRes URLs are returned stripped and unchanged.
    """
    raw = str(url_or_host or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        # Handle bare host or host/path (e.g. "cnhires.com", "www.cnhires.com/show/?id=123")
        candidate = "https://" + raw.lstrip("/")
        try:
            sp = urlsplit(candidate)
        except ValueError:
            return raw
        host = (sp.hostname or "").lower()
        if host in ALIAS_HOSTS:
            path = sp.path or ""
            if path == "/" and not sp.query and not sp.fragment and "/" not in raw:
                path = ""
            return urlunsplit(("https", HOST, path, sp.query, sp.fragment))
        return raw
    try:
        sp = urlsplit(raw)
    except ValueError:
        return raw
    if sp.scheme.lower() not in ("http", "https"):
        return raw
    host = (sp.hostname or "").lower()
    if host not in ALIAS_HOSTS:
        return raw
    return urlunsplit(("https", HOST, sp.path or "", sp.query, sp.fragment))


def _bounded_text(value: object, maximum: int) -> str:
    _need(
        isinstance(value, str)
        and 0 < len(value) <= maximum
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )
    return value  # type: ignore[return-value]


def _valid_cookie_value(value: object) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        return False
    return not any(ord(c) < 32 or ord(c) >= 127 or c in ";\r\n" for c in value)


def _spec(endpoint: str, params: dict) -> tuple[str, str, bytes | None]:
    """Pure exact endpoint/form schema; re-validated independently inside worker."""
    _need(isinstance(endpoint, str) and isinstance(params, dict) and all(isinstance(k, str) for k in params))
    if endpoint == "login_page":
        _need(not params)
        return LOGIN_URL, "GET", None
    if endpoint == "login":
        _need(set(params) <= {"phone", "password", "remember"} and {"phone", "password"} <= set(params))
        phone = _bounded_text(params["phone"], 32).strip()
        password = _bounded_text(params["password"], 256)
        _need(_PHONE.fullmatch(phone) is not None, "请输入有效的 11 位手机号码", code="invalid_input")
        form = {
            "user_login": phone,
            "user_pass": password,
            "remember": "1" if params.get("remember", True) else "0",
        }
        body = urlencode(form).encode("utf-8")
        _need(len(body) <= 1024)
        return LOGIN_URL, "POST", body
    if endpoint == "user":
        _need(not params)
        return USER_URL, "GET", None
    if endpoint == "search":
        _need(set(params) <= {"key"})
        query = _bounded_text(params.get("key", ""), 160).strip()
        _need(bool(query), "请输入搜索关键词", code="invalid_input")
        url = f"{ORIGIN}/search/?key={quote(query)}"
        _need(len(url) <= 2048)
        return url, "GET", None
    if endpoint == "show":
        _need(set(params) == {"id"})
        item_id = _bounded_text(params["id"], 64).strip()
        _need(_ITEM_ID.fullmatch(item_id) is not None, "CNHiFi 专辑编号无效")
        return f"{ORIGIN}/show/?id={item_id}", "GET", None
    if endpoint == "browse":
        _need(set(params) <= {"category", "cat", "page"})
        raw_cat = params.get("cat")
        if raw_cat is None or raw_cat == "":
            raw_cat = params.get("category")
        cat = ""
        if raw_cat is not None and raw_cat != "":
            if isinstance(raw_cat, int) and not isinstance(raw_cat, bool):
                _need(0 <= raw_cat <= 999999, "CNHiFi 分类参数无效", code="invalid_input")
                cat = str(raw_cat)
            else:
                cat = _bounded_text(raw_cat, 32).strip()
                _need(_BROWSE_CAT.fullmatch(cat) is not None, "CNHiFi 分类参数无效", code="invalid_input")
        page: int | None = None
        if "page" in params and params["page"] is not None and params["page"] != "":
            raw_page = params["page"]
            if isinstance(raw_page, bool):
                raise CnhifiAccountError("CNHiFi 页码参数无效", code="invalid_input")
            if isinstance(raw_page, int):
                page = raw_page
            elif isinstance(raw_page, str) and raw_page.strip().isdigit():
                page = int(raw_page.strip())
            else:
                raise CnhifiAccountError("CNHiFi 页码参数无效", code="invalid_input")
            _need(1 <= page <= 999, "CNHiFi 页码超出范围", code="invalid_input")
        query_items: list[tuple[str, str]] = []
        if cat and cat.lower() not in ("latest", "home", "index", "all"):
            query_items.append(("cat", cat))
        if page is not None and page > 1:
            query_items.append(("page", str(page)))
        url = f"{ORIGIN}/?{urlencode(query_items)}" if query_items else f"{ORIGIN}/"
        _need(len(url) <= 2048)
        return url, "GET", None
    raise CnhifiAccountError("不支持的 CNHiFi 接口端点")


def _state(value, *, now: float | None = None) -> list[dict]:
    now_ts = time.time() if now is None else float(now)
    _need(isinstance(value, list) and len(value) <= MAX_COOKIES, "CNHiFi 会话状态无效")
    result: list[dict] = []
    seen: set[str] = set()
    for row in value:
        _need(
            isinstance(row, dict)
            and set(row) == _STATE_KEYS
            and isinstance(row["name"], str)
            and _COOKIE_NAME.fullmatch(row["name"]) is not None
            and _valid_cookie_value(row["value"])
            and type(row["expires"]) in (int, float)
            and 0 < row["expires"] <= now_ts + MAX_STATE_SECONDS + 300,
            "CNHiFi 会话状态无效",
        )
        if row["name"] in seen:
            continue
        seen.add(row["name"])
        if row["expires"] > now_ts:
            result.append({"name": row["name"], "value": row["value"], "expires": float(row["expires"])})
    return result


def _merge_cookies(state: list[dict], response, url: str, now: float | None = None) -> list[dict]:
    now_ts = time.time() if now is None else float(now)
    if urlsplit(url).hostname != HOST:
        return _state(state, now=now_ts)
    result = {row["name"]: row for row in _state(state, now=now_ts)}
    headers = response.headers.get_all("Set-Cookie", [])
    _need(len(headers) <= MAX_COOKIES, "CNHiFi 响应 Cookie 数量超过上限")
    for raw in headers:
        if not isinstance(raw, str) or len(raw) > 4096:
            continue
        parsed = SimpleCookie()
        try:
            parsed.load(raw)
        except CookieError:
            continue
        for name, morsel in parsed.items():
            if not _COOKIE_NAME.fullmatch(name):
                continue
            domain = morsel["domain"].lower().removeprefix(".")
            if domain and domain not in (HOST, "cnhifi.net"):
                continue
            # Same-origin cookies only; any path on that host is acceptable because the worker
            # re-attaches the jar manually and never relies on the browser path scope.
            path = (morsel["path"] or "").strip()
            if len(path) > 1024 or (path and not path.startswith("/")):
                continue
            value = morsel.value
            if not value or not _valid_cookie_value(value):
                result.pop(name, None)
                continue
            expires = now_ts + MAX_STATE_SECONDS
            try:
                if morsel["max-age"]:
                    expires = min(expires, now_ts + int(morsel["max-age"]))
                elif morsel["expires"]:
                    expires = min(expires, parsedate_to_datetime(morsel["expires"]).timestamp())
            except (ValueError, TypeError, OverflowError):
                continue
            if expires <= now_ts:
                result.pop(name, None)
            else:
                result[name] = {"name": name, "value": value, "expires": float(expires)}
    return list(result.values())[:MAX_COOKIES]


def inspect_response_safety(raw_body: bytes, final_url: str = "", *, endpoint: str = "") -> str | None:
    """Detect site warnings, bans, rate limits, or expired login states.

    Returns one of: ``None`` (clean), ``"rate_limit"``, ``"logged_out"``,
    ``"bad_credentials"``, or ``"captcha"``.
    """
    text = raw_body.decode("utf-8", "replace") if isinstance(raw_body, bytes) else str(raw_body or "")
    low = text.lower()
    url_low = str(final_url or "").lower()

    if (
        "cloudflare" in low and ("just a moment" in low or "cf-chl-" in low or "turnstile" in low)
        or "verify you are human" in low
    ):
        return "captcha"
    if any(
        marker in text
        for marker in ("黑名单", "永久删号", "过于频繁", "异常访问", "访问频率", "请求过快", "已被限制")
    ) and "VIP会员中心" not in text:
        return "rate_limit"
    if endpoint == "login" and any(marker in text for marker in ("密码错误", "账号不存在", "手机号不存在", "登录失败")):
        return "bad_credentials"
    if "action=logout" in url_low or "alert('请登录')" in text or "alert(\"请登录\")" in text:
        return "logged_out"
    if endpoint in ("search", "show", "user", "browse") and (
        "<title>访问受限</title>" in text
        or ("请登录后再操作" in text and "/user/?action=login" in text)
        or ("<form id=\"regForm\"" in text and "action=\"?action=login\"" in text and "会员级别" not in text)
    ):
        return "logged_out"
    return None


def parse_vip_summary(raw_body: bytes) -> dict[str, object]:
    """Extract logged-in VIP badge & safety state from /user/?action=user HTML."""
    text = raw_body.decode("utf-8", "replace") if isinstance(raw_body, bytes) else str(raw_body or "")
    safety = inspect_response_safety(raw_body, endpoint="user")
    if safety in ("logged_out", "rate_limit", "captcha"):
        return {"authenticated": False, "vip_level": "", "safety": safety}
    m = _VIP_RE.search(text)
    vip_level = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    authed = ("会员级别" in text or "退出登录" in text or "?action=logout" in text) and "alert('请登录')" not in text
    return {"authenticated": bool(authed), "vip_level": vip_level, "safety": None}


def worker_policy(request: dict) -> dict:
    """Worker-side validation; no files, network or profile reads."""
    _need(request.get("operation") == "metadata" and "user_agent" not in request)
    _need(
        set(request)
        <= {
            "operation",
            "url",
            "referer",
            "max_bytes",
            "io_timeout",
            "proxy",
            "timeout",
            "allow_loopback",
            "fixture_scope",
            "_fixture_origins",
            "cnhifi_session",
        }
    )
    value = request["cnhifi_session"]
    _need(
        isinstance(value, dict)
        and set(value) == {"policy", "endpoint", "params", "state"}
        and value["policy"] == "cnhifi"
    )
    url, method, body = _spec(value["endpoint"], value["params"])
    _need(request.get("url") == url and request.get("referer") == "")
    return {
        "policy": "cnhifi",
        "endpoint": value["endpoint"],
        "url": url,
        "method": method,
        "body": body,
        "state": _state(value["state"]),
        "capture_redirect": value["endpoint"] == "login",
    }


def worker_headers(policy: dict, current: str) -> dict[str, str]:
    if urlsplit(current).hostname != HOST:
        return {}
    endpoint = policy.get("endpoint", "")
    referer = LOGIN_URL if endpoint == "login" else (f"{ORIGIN}/search/" if endpoint == "show" else ORIGIN + "/")
    headers = {
        "User-Agent": _AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": referer,
    }
    sent = [row["name"] + "=" + row["value"] for row in _state(policy["state"])]
    if sent:
        headers["Cookie"] = "; ".join(sent)
    if policy.get("method") == "POST":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Origin"] = ORIGIN
    return headers


def worker_response(policy: dict, response, current: str) -> None:
    policy["state"] = _merge_cookies(policy["state"], response, current)


def worker_result(policy: dict, _body: bytes) -> list[dict]:
    return _state(policy["state"])


def _exchange(endpoint: str, params: dict, state: list[dict], cancel, deadline: float, proxy):
    url, _method, _body = _spec(endpoint, params)
    T._check(cancel, deadline)
    request = {
        "operation": "metadata",
        "url": url,
        "referer": "",
        "max_bytes": T.MAX_METADATA_BYTES,
        "io_timeout": 12.0,
        "proxy": proxy,
        "cnhifi_session": {"policy": "cnhifi", "endpoint": endpoint, "params": params, "state": state},
    }
    result = T._run_owned(request, cancel=cancel, deadline=deadline)
    allowed = (200, 302, 303) if endpoint == "login" else (200,)
    _need(type(result.get("status")) is int and result["status"] in allowed, "CNHiFi 响应状态超出预期")
    body = T.base64.b64decode(result["body"], validate=True)
    _need(len(body) <= T.MAX_METADATA_BYTES and result.get("body_truncated") is False)
    new_state = _state(result.get("public_session_state"))
    response = T.MetadataResponse(
        result["url"], body, result["content_type"], result["status"], result["headers"], False, result["total_bytes"]
    )
    return response, new_state


class _Secrets:
    def __init__(self):
        from .legacy_names import LEGACY_CNHIFI_ENTROPY
        from .proxy_secrets import DPAPISecrets

        class _CnhifiSecrets(DPAPISecrets):
            _entropy = b"COZONE/cnhifi-account/v1"
            _legacy_entropy = LEGACY_CNHIFI_ENTROPY

        self._impl = _CnhifiSecrets()

    def protect(self, value: bytes) -> str:
        return self._impl.protect(value)

    def unprotect(self, value: str) -> bytes:
        return self._impl.unprotect(value)


class CnhifiAccount:
    """User-authorized CNHiFi VIP account; DPAPI cookies, serial pacing & risk-control fuse."""

    def __init__(
        self,
        root=None,
        *,
        exchange=None,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        jitter: float = DEFAULT_JITTER,
        max_daily: int = DEFAULT_MAX_DAILY,
        monotonic=None,
        now=None,
        sleep=None,
    ):
        self._lock = threading.RLock()
        self._root = Path(root) if root is not None else None
        self._exchange = exchange if exchange is not None else _exchange
        self._min_interval = max(0.0, float(min_interval))
        self._jitter = max(0.0, float(jitter))
        self._max_daily = max(1, int(max_daily))
        self._monotonic = monotonic or time.monotonic
        self._now = now or time.time
        self._sleep = sleep or time.sleep

        self._state: list[dict] = []
        self._account_mask: str = ""
        self._vip_level: str = ""
        self._saved_at: float = 0.0
        self._disk_key: tuple[int, int] | None = None
        self._cooldown_until: float = 0.0
        self._daily_date: str = ""
        self._daily_requests: int = 0
        self._search_cache: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._show_cache: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._load()

    def _path(self) -> Path:
        return self._root / STORE_FILENAME if self._root is not None else _store_path()

    def _today(self) -> str:
        return date.fromtimestamp(self._now()).isoformat()

    def _sync_daily(self) -> None:
        today = self._today()
        if self._daily_date != today:
            self._daily_date = today
            self._daily_requests = 0

    def _persisted_cooldown(self, value: object) -> float:
        """Accept only a plausible future cooldown stamp; corrupt/huge values must not lock the account."""
        if type(value) not in (int, float):
            return 0.0
        cooldown = float(value)
        if not math.isfinite(cooldown) or cooldown <= 0.0:
            return 0.0
        return cooldown if cooldown <= self._now() + MAX_PERSISTED_COOLDOWN else 0.0

    def _load(self) -> None:
        path = self._path()
        with _STORE_LOCK:
            key = _disk_key_of(path)
            raw = b""
            if key is not None:
                try:
                    raw = path.read_bytes()
                except OSError:
                    key, raw = None, b""
        # Remember the observed identity even when decryption/JSON fails, so an explicit later
        # write can replace a corrupt store instead of being skipped as stale.
        self._disk_key = key
        if key is None or len(raw) > 128 * 1024:
            return
        try:
            data = json.loads(_Secrets().unprotect(raw.decode("ascii")))
            if not isinstance(data, dict) or data.get("schema") not in (SCHEMA, legacy_schema(SCHEMA)):
                return
            cookies = _state(data.get("cookies", []), now=self._now())
            cooldown = self._persisted_cooldown(data.get("cooldown_until"))
            with self._lock:
                self._account_mask = str(data.get("account_mask") or "")[:64]
                self._vip_level = str(data.get("vip_level") or "")[:32]
                self._state = cookies
                self._cooldown_until = cooldown
                self._daily_date = str(data.get("daily_date") or "")[:16]
                self._daily_requests = max(0, int(data.get("daily_requests") or 0))
                self._sync_daily()
        except (OSError, ValueError, TypeError, RuntimeError):
            return

    def _persist(self, *, force: bool = False) -> bool:
        """Write the DPAPI store atomically; False when another instance changed it meanwhile.

        A stale instance (its _disk_key no longer matches the file) must not overwrite a newer
        login or cooldown, so callers treat that as a best-effort persistence failure.
        """
        from .proxy_secrets import private_write

        with self._lock:
            self._sync_daily()
            payload = json.dumps(
                {
                    "schema": SCHEMA,
                    "account_mask": self._account_mask,
                    "vip_level": self._vip_level,
                    "cookies": self._state,
                    "cooldown_until": self._cooldown_until,
                    "daily_date": self._daily_date,
                    "daily_requests": self._daily_requests,
                },
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("utf-8")
        protected = _Secrets().protect(payload).encode("ascii")
        path = self._path()
        with _STORE_LOCK:
            if not force and _disk_key_of(path) != self._disk_key:
                return False
            private_write(path, protected)
            self._disk_key = _disk_key_of(path)
        self._saved_at = self._monotonic()
        return True

    @property
    def account_label(self) -> str:
        with self._lock:
            return self._account_mask

    @property
    def vip_level(self) -> str:
        with self._lock:
            return self._vip_level

    @property
    def logged_in(self) -> bool:
        now_ts = self._now()
        with self._lock:
            active = _state(self._state, now=now_ts)
            names = {row["name"] for row in active}
            return bool(names & _AUTH_COOKIES)

    def same_origin_cookie_header(self, url: str) -> str:
        """Return Cookie header strictly for same-origin ``hires.cnhifi.net`` URLs (no budget cost)."""
        try:
            sp = urlsplit(str(url or "").strip())
        except ValueError:
            return ""
        if sp.scheme.lower() not in ("http", "https") or (sp.hostname or "").lower() != HOST:
            return ""
        now_ts = self._now()
        with self._lock:
            active = _state(self._state, now=now_ts)
            names = {row["name"] for row in active}
            if not (names & _AUTH_COOKIES):
                return ""
            return "; ".join(f"{row['name']}={row['value']}" for row in active if row.get("name"))

    @property
    def cooldown_remaining(self) -> float:
        with self._lock:
            return max(0.0, self._cooldown_until - self._now())

    @property
    def daily_requests(self) -> int:
        with self._lock:
            self._sync_daily()
            return self._daily_requests

    @property
    def max_daily(self) -> int:
        return self._max_daily

    def reset_risk_cooldown(self) -> None:
        """User-initiated fuse reset. Always persisted, including when no account is logged in."""
        with self._lock:
            self._cooldown_until = 0.0
            try:
                if not self._persist():
                    # The store changed underneath us: refresh it, re-apply the explicit reset
                    # and force this one write so a restart cannot resurrect the cooldown.
                    self._load()
                    self._cooldown_until = 0.0
                    self._persist(force=True)
            except (OSError, ValueError, RuntimeError):
                pass
        invalidate_active()

    def reset_cooldown(self) -> None:
        """Backward-compatible alias of reset_risk_cooldown."""
        self.reset_risk_cooldown()

    def clear_cache(self) -> None:
        with self._lock:
            self._search_cache.clear()
            self._show_cache.clear()

    def logout(self) -> None:
        with self._lock:
            self._state = []
            self._account_mask = ""
            self._vip_level = ""
            self._cooldown_until = 0.0
            self._search_cache.clear()
            self._show_cache.clear()
        try:
            self._path().unlink(missing_ok=True)
        except OSError:
            pass
        with _STORE_LOCK:
            self._disk_key = None
        invalidate_active()

    def _check_deadline(self, cancel, deadline: float) -> None:
        stopped = cancel() if callable(cancel) else cancel.is_set() if cancel is not None else False
        if stopped:
            raise T.MediaCancelled("媒体请求已取消")
        if self._monotonic() >= deadline:
            raise T.MediaTransportError("媒体请求超过总时限")

    def _pace(self, cancel, deadline: float) -> None:
        if (self._min_interval <= 0 and self._jitter <= 0) or _LAST_IO_AT <= 0:
            return
        delay = self._min_interval + (random.uniform(0.0, self._jitter) if self._jitter > 0 else 0.0)
        wait_until = _LAST_IO_AT + delay
        while True:
            self._check_deadline(cancel, deadline)
            rem = wait_until - self._monotonic()
            if rem <= 0:
                return
            self._sleep(min(0.05, rem))

    def _trip_cooldown(self, seconds: float = DEFAULT_RISK_COOLDOWN) -> None:
        with self._lock:
            self._cooldown_until = self._now() + max(60.0, float(seconds))
            try:
                self._persist()
            except (OSError, ValueError, RuntimeError):
                pass
        invalidate_active()

    def _clear_auth_cookies(self) -> None:
        with self._lock:
            self._state = [r for r in self._state if r["name"] not in _AUTH_COOKIES]
            self._vip_level = ""
            self._search_cache.clear()
            self._show_cache.clear()
            try:
                self._persist()
            except (OSError, ValueError, RuntimeError):
                pass
        invalidate_active()

    def _assert_cooldown(self) -> None:
        rem = self.cooldown_remaining
        if rem > 0:
            mins = max(1, int((rem + 59) // 60))
            raise CnhifiAccountError(
                f"已触发 CNHiFi 防风控安全保护，请求暂停中（约剩 {mins} 分钟）；请稍后重试或手动在网页确认。",
                code="cooldown",
            )

    def _assert_daily_available(self, endpoint: str) -> None:
        """Fast pre-check before pacing so daily-capped requests fail without sleeping."""
        if endpoint not in ("search", "show", "browse"):
            return
        with self._lock:
            self._sync_daily()
            if self._daily_requests >= self._max_daily:
                raise CnhifiAccountError(
                    f"今日 CNHiFi 检索/详情次数已达安全保护上限（{self._max_daily} 次），请明日继续或直接在官网浏览。",
                    code="daily_cap",
                )

    def _reserve_daily(self, endpoint: str) -> None:
        """Check and increment one search/show/browse slot atomically (called after pacing succeeds)."""
        if endpoint not in ("search", "show", "browse"):
            return
        with self._lock:
            self._sync_daily()
            if self._daily_requests >= self._max_daily:
                raise CnhifiAccountError(
                    f"今日 CNHiFi 检索/详情次数已达安全保护上限（{self._max_daily} 次），请明日继续或直接在官网浏览。",
                    code="daily_cap",
                )
            self._daily_requests += 1

    def _assert_safe_to_request(self, endpoint: str) -> None:
        self._assert_cooldown()
        self._reserve_daily(endpoint)

    def _run_io(
        self,
        endpoint: str,
        params: dict,
        state: list[dict],
        *,
        cancel,
        deadline: float,
        proxy,
        count_daily: bool = False,
    ):
        global _LAST_IO_AT
        with _IO_LOCK:
            self._pace(cancel, deadline)
            self._check_deadline(cancel, deadline)
            if count_daily:
                self._reserve_daily(endpoint)
            now_m = self._monotonic()
            ex_deadline = now_m + max(0.05, deadline - now_m)
            try:
                resp, new_state = self._exchange(endpoint, params, state, cancel, ex_deadline, proxy)
            except T.MediaTransportError as exc:
                status = getattr(exc, "status", None)
                msg = str(exc)
                limited = (type(status) is int and status in (403, 429)) or "403" in msg or "429" in msg or "频繁" in msg
                if limited:
                    self._trip_cooldown()
                    raise CnhifiAccountError(
                        "CNHiFi 返回访问受限或频率限制（403/429），已自动熔断暂停 30 分钟以保护 VIP 账号。",
                        code="rate_limit",
                    ) from None
                raise
            finally:
                _LAST_IO_AT = self._monotonic()
        return resp, new_state

    def login(self, phone: str, password: str, *, cancel=None, timeout: float = 45, proxy=None) -> str:
        raw_phone = str(phone or "").strip()
        _need(_PHONE.fullmatch(raw_phone) is not None, "请输入有效的 11 位手机号码", code="invalid_input")
        _need(isinstance(password, str) and 1 <= len(password) <= 256, "请输入密码（不超过 256 字符）", code="invalid_input")
        masked = mask_phone(raw_phone)
        rem = self.cooldown_remaining
        if rem > 0:
            mins = max(1, int((rem + 59) // 60))
            raise CnhifiAccountError(
                f"CNHiFi 防风控冷却保护中（约剩 {mins} 分钟），暂时不能登录；请稍后重试，"
                "确需继续请在账号窗口点“解除冷却保护”。",
                code="cooldown",
            )
        deadline = self._monotonic() + T._timeout(timeout, 120)

        with self._lock:
            state = _state(self._state, now=self._now())
        try:
            resp_page, state = self._run_io("login_page", {}, state, cancel=cancel, deadline=deadline, proxy=proxy)
            safety_page = inspect_response_safety(resp_page.body, resp_page.url, endpoint="login_page")
            if safety_page in ("rate_limit", "captcha"):
                self._trip_cooldown()
                raise CnhifiAccountError(
                    "CNHiFi 登录页检测到站点安全验证或风控拦截，已自动熔断暂停 30 分钟；请稍后到网页确认。",
                    code=safety_page,
                )
            resp_post, state = self._run_io(
                "login",
                {"phone": raw_phone, "password": password, "remember": True},
                state,
                cancel=cancel,
                deadline=deadline,
                proxy=proxy,
            )
        finally:
            raw_phone = ""
            password = ""

        safety_post = inspect_response_safety(resp_post.body, resp_post.url, endpoint="login")
        if safety_post == "bad_credentials":
            raise CnhifiAccountError("CNHiFi 账号不存在或密码错误，未登录", code="bad_credentials")
        if safety_post in ("rate_limit", "captcha"):
            self._trip_cooldown()
            raise CnhifiAccountError("登录阶段检测到站点安全验证或风控拦截，已暂停请求；请稍后到网页确认。", code=safety_post)

        resp_user, state = self._run_io("user", {}, state, cancel=cancel, deadline=deadline, proxy=proxy)
        info = parse_vip_summary(resp_user.body)
        if info["safety"] in ("rate_limit", "captcha"):
            self._trip_cooldown()
            raise CnhifiAccountError("核验会员中心时检测到站点风控或验证码拦截，已自动熔断暂停 30 分钟。", code=str(info["safety"]))
        if not info["authenticated"] and not ({"acc", "uid"} & {r["name"] for r in state}):
            raise CnhifiAccountError("未能建立 CNHiFi 会员会话，请检查手机号与密码是否正确", code="bad_credentials")

        persisted = False
        with self._lock:
            self._state = state
            self._account_mask = masked
            self._vip_level = str(info.get("vip_level") or "")
            self._cooldown_until = 0.0
            self._search_cache.clear()
            self._show_cache.clear()
            try:
                persisted = bool(self._persist())
            except (OSError, ValueError, RuntimeError) as exc:
                _log.warning("CNHiFi DPAPI 会话持久化失败，已保留当前内存会话：%s", exc)
                persisted = False
        invalidate_active()
        if not persisted and self._root is None:
            _activate_ram_session(self)
        return f"{masked}（{self._vip_level}）" if self._vip_level else masked

    def account_status(self, *, cancel=None, timeout: float = 25, proxy=None) -> dict[str, object]:
        deadline = self._monotonic() + T._timeout(timeout, 90)
        with self._lock:
            logged = self.logged_in
            state = _state(self._state, now=self._now())
        if not logged:
            return {
                "authenticated": False,
                "vip_level": "",
                "account": self._account_mask,
                "cooldown_remaining": self.cooldown_remaining,
                "daily_requests": self.daily_requests,
                "max_daily": self._max_daily,
            }
        self._assert_safe_to_request("user")
        resp, new_state = self._run_io("user", {}, state, cancel=cancel, deadline=deadline, proxy=proxy)
        info = parse_vip_summary(resp.body)
        if info["safety"] in ("rate_limit", "captcha"):
            self._trip_cooldown()
            raise CnhifiAccountError("检测到站方风控或验证码提示，已自动暂停请求 30 分钟。", code=str(info["safety"]))
        if not info["authenticated"]:
            self._clear_auth_cookies()
            return {
                "authenticated": False,
                "vip_level": "",
                "account": self._account_mask,
                "cooldown_remaining": 0.0,
                "daily_requests": self.daily_requests,
                "max_daily": self._max_daily,
            }
        with self._lock:
            self._state = new_state
            self._vip_level = str(info.get("vip_level") or self._vip_level)
            try:
                self._persist()
            except (OSError, ValueError, RuntimeError):
                pass
        return {
            "authenticated": True,
            "vip_level": self._vip_level,
            "account": self._account_mask,
            "cooldown_remaining": self.cooldown_remaining,
            "daily_requests": self.daily_requests,
            "max_daily": self._max_daily,
        }

    def fetch(self, endpoint: str, params: dict | None = None, *, cancel=None, timeout: float = 25, proxy=None,
              use_cache: bool = True):
        params = {} if params is None else dict(params)
        _spec(endpoint, params)
        if endpoint not in ("search", "show", "user", "browse"):
            raise CnhifiAccountError("不允许直接调用该接口")
        if not self.logged_in:
            raise CnhifiAccountError("CNHiFi 未登录；请先在音乐工坊或账号中心登录个人账号", code="needs_auth")
        self._assert_cooldown()

        cache_key = json.dumps([endpoint, sorted(params.items())], ensure_ascii=False)
        now_m = self._monotonic()
        if use_cache and endpoint in ("search", "show", "browse"):
            with self._lock:
                bucket = self._show_cache if endpoint == "show" else self._search_cache
                ttl = SHOW_CACHE_TTL if endpoint == "show" else SEARCH_CACHE_TTL
                entry = bucket.get(cache_key)
                if entry is not None and now_m - entry[0] < ttl:
                    bucket.move_to_end(cache_key)
                    return entry[1]

        # Fast pre-check before pacing; actual increment happens inside _IO_LOCK AFTER _pace() succeeds.
        self._assert_daily_available(endpoint)

        deadline = now_m + T._timeout(timeout, 120)
        with self._lock:
            state = _state(self._state, now=self._now())

        response, new_state = self._run_io(
            endpoint, params, state, cancel=cancel, deadline=deadline, proxy=proxy, count_daily=True
        )
        safety = inspect_response_safety(response.body, response.url, endpoint=endpoint)
        if safety in ("rate_limit", "captcha"):
            self._trip_cooldown()
            raise CnhifiAccountError("触发 CNHiFi 安全风控或验证码保护，已自动熔断暂停 30 分钟。", code=safety)
        if safety == "logged_out":
            self._clear_auth_cookies()
            raise CnhifiAccountError("CNHiFi 登录会话已过期或未授权，请重新登录账号", code="logged_out")

        with self._lock:
            self._state = new_state
            if use_cache and endpoint in ("search", "show", "browse"):
                bucket = self._show_cache if endpoint == "show" else self._search_cache
                cap = MAX_SHOW_CACHE if endpoint == "show" else MAX_SEARCH_CACHE
                bucket[cache_key] = (self._monotonic(), response)
                bucket.move_to_end(cache_key)
                while len(bucket) > cap:
                    bucket.popitem(last=False)
            if self._monotonic() - self._saved_at >= 30:
                try:
                    self._persist()
                except (OSError, ValueError, RuntimeError):
                    pass
        return response


def _store_path() -> Path:
    from .settings import app_dir

    return app_dir() / STORE_FILENAME


_ACTIVE: CnhifiAccount | None = None
_ACTIVE_KEY: tuple[int, int] | None = None
_ACTIVE_RAM_ONLY: bool = False
_ACTIVE_LOCK = threading.Lock()


def invalidate_active() -> None:
    global _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY
    with _ACTIVE_LOCK:
        _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY = None, None, False


def _activate_ram_session(account: CnhifiAccount) -> None:
    """Keep a freshly logged-in RAM session active when DPAPI disk persistence failed."""
    global _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY
    with _ACTIVE_LOCK:
        _ACTIVE = account
        _ACTIVE_KEY = _disk_key_of(_store_path())
        _ACTIVE_RAM_ONLY = True


def active_account() -> CnhifiAccount | None:
    """Return persisted DPAPI-protected CNHiFi session for current Windows user, or None."""
    global _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY
    with _ACTIVE_LOCK:
        key = _disk_key_of(_store_path())
        if _ACTIVE is not None and _ACTIVE_RAM_ONLY:
            if key == _ACTIVE_KEY and _ACTIVE.logged_in:
                return _ACTIVE
            _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY = None, None, False
        if key is None:
            _ACTIVE, _ACTIVE_KEY, _ACTIVE_RAM_ONLY = None, None, False
            return None
        if _ACTIVE is None or _ACTIVE_KEY != key:
            try:
                _ACTIVE = CnhifiAccount()
            except (OSError, ValueError, RuntimeError):
                _ACTIVE = None
            _ACTIVE_KEY = key
            _ACTIVE_RAM_ONLY = False
        return _ACTIVE


__all__ = [
    "ALIAS_HOSTS",
    "CnhifiAccount",
    "CnhifiAccountError",
    "DEFAULT_MAX_DAILY",
    "DEFAULT_MIN_INTERVAL",
    "DEFAULT_RISK_COOLDOWN",
    "DISPLAY_NAME",
    "HOST",
    "LOGIN_URL",
    "ORIGIN",
    "SCHEMA",
    "STORE_FILENAME",
    "USER_URL",
    "active_account",
    "canonicalize_cnhires_url",
    "inspect_response_safety",
    "invalidate_active",
    "mask_phone",
    "parse_vip_summary",
    "worker_headers",
    "worker_policy",
    "worker_response",
    "worker_result",
]
