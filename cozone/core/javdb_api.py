"""JavDB official mobile API client for the isolated workspace.

This module talks to the official JavDB mobile-API backend (``jdforrepam.com``)
using the publicly documented ``jdsignature`` request-signing convention (the
same static build constants used by the community javapi/AVdb ecosystem).  It
exists because the classic ``javdb.com`` HTML routes are geo-blocked from this
host while the mobile API host is reachable.

Security posture (matches ``javdb_transport`` red lines):
- Only ``https://jdforrepam.com`` over regular TLS on port 443; redirects are
  refused so the caller can never be bounced to another host.
- No cookies are stored or sent; authentication is a bearer-style
  ``authorization`` header holding the user's own account token.
- The token lives only in the RAM-only ``JavdbSessionStore``; it is never
  written to disk and is cleared together with the workspace session.
- Every error surfaced to the UI goes through ``redact_sensitive_text``.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import logging
import hashlib
import json
import re
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable, Iterable, Mapping, Sequence

import requests

from .cinema_models import CinemaItem
from .javdb_models import (
    PRIMARY_API_HOST,
    JavdbApiHostHealth,
    JavdbCatalogResult,
    JavdbDetailResult,
    JavdbMagnet,
    JavdbPageState,
    JavdbRelatedList,
    JavdbReview,
    JavdbStreamCandidate,
    JavdbUserInfo,
    extract_official_api_hosts_from_startup,
    extract_official_mirrors_from_startup,
    is_official_api_host,
    ordered_api_hosts,
    record_api_host_outcome,
    register_official_api_hosts,
    snapshot_api_host_health,
)
from .javdb_session import redact_sensitive_text
from .javdb_transport import is_safe_public_https_url

__all__ = [
    "API_BASE_URL",
    "API_HOSTS",
    "JavdbApiClient",
    "JavdbApiError",
    "JavdbLoginCaptcha",
    "jd_signature",
    "movie_record_to_item",
    "records_to_catalog_result",
    "detail_payload_to_detail_result",
    "enrich_detail_result",
    "normalize_movie_detail",
    "preview_candidates_from_detail",
    "review_records_to_reviews",
    "magnet_records_to_magnets",
    "related_list_records_to_related_lists",
    "user_record_to_user_info",
    "extract_play_candidates",
    "extract_play_source_ids",
]

API_BASE_URL: str = f"https://{PRIMARY_API_HOST}"
API_HOSTS: frozenset[str] = frozenset({PRIMARY_API_HOST})

# Public static build constants of the official app's request signing scheme
# (published across the javapi/AVdb/userscript ecosystem; not per-account or
# per-device credentials).  Format: "<unix_seconds>.<middle>.<md5(ts+suffix)>".
_SIG_MIDDLE: str = "lpw6vgqzsp"
_SIG_SUFFIX: str = (
    "71cf27bb3c0bcdf207b64abecddc970098c7421ee7203b9cdae54478478a199e7d5a"
    "6e1a57691123c1a931c057842fb73ba3b3c83bcd69c17ccf174081e3d8aa"
)

_API_USER_AGENT: str = "Mozilla/5.0"
_MAX_BODY_BYTES = 8 * 1024 * 1024
_MAX_URL_LENGTH = 2048
_CONNECT_TIMEOUT = 8.0
_READ_TIMEOUT = 25.0
_MAX_RETRIES = 1
_POOL_CONNECTIONS = 8
_POOL_MAXSIZE = 16
_PREWARM_CACHE_MAX = 16
_PREWARM_CACHE_TTL_S = 180.0

# Device metadata attached to the login request (static client build facts,
# identical shape to the official app's POST /api/v1/sessions body).
_LOGIN_DEVICE_FIELDS: dict[str, str] = {
    "device_name": "Windows Desktop",
    "device_model": "COZONE",
    "platform": "android",
    "system_version": "14",
    "app_version": "official",
    "app_version_number": "1.9.44",
    "app_channel": "official",
}

_STARTUP_QUERY_FIELDS: tuple[str, ...] = (
    "platform",
    "app_channel",
    "app_version",
    "app_version_number",
    "system_version",
)

_UPGRADE_REQUIRED_COPY: str = (
    "官方接口已限制旧版密码直登（需官方客户端校验），"
    "请切换至访问令牌（Authorization Token）登录或使用内置网页登录"
)

_RE_AUTH_PREFIX: re.Pattern[str] = re.compile(
    r"(?i)^(?:authorization\s*:\s*)?(?:bearer(?:\s+|$))?"
)
_RE_BARE_JWT: re.Pattern[str] = re.compile(
    r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"
)
_RE_INLINE_KV_SECRET: re.Pattern[str] = re.compile(
    r"(?i)\b(token|auth|authorization|jwt|password|pass|secret|api_key|apikey)"
    r"([ \t]*[:=][ \t]*)(?!\[REDACTED\])([^\s\"';,<>)\]]+)"
)

# source_id values the play endpoint understands (documented community matrix).
_DEFAULT_PLAY_SOURCE_IDS: tuple[str, ...] = ("1", "2", "4", "3", "5", "0")

_PLAYABLE_URL_EXTS: tuple[str, ...] = (".m3u8", ".mp4", ".flv", ".ts", ".webm", ".mkv")


_MAX_CAPTCHA_IMAGE_BYTES = 2 * 1024 * 1024
_CAPTCHA_IMAGE_MAGICS: tuple[bytes, ...] = (
    b"GIF87a",
    b"GIF89a",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"RIFF",
)


@dataclass(frozen=True, slots=True)
class JavdbLoginCaptcha:
    """Server-issued manual verification image challenge for account/password login."""

    captcha_type: str
    captcha_key: str
    image_bytes: bytes
    expires_in: int = 300


def jd_signature() -> str:
    """Build a fresh ``jdsignature`` header value for the current time."""
    ts = str(int(time.time()))
    digest = hashlib.md5((ts + _SIG_SUFFIX).encode("utf-8")).hexdigest()
    return f"{ts}.{_SIG_MIDDLE}.{digest}"


class JavdbApiError(RuntimeError):
    """API-level failure mapped onto the workspace ``JavdbPageState`` model."""

    __slots__ = ("state", "action", "message", "status_code")

    def __init__(
        self,
        message: str,
        *,
        state: JavdbPageState = JavdbPageState.NETWORK_ERROR,
        action: str = "",
        status_code: int = 0,
    ) -> None:
        super().__init__(message)
        self.state = state
        self.action = str(action or "")
        self.message = str(message or "")
        self.status_code = int(status_code or 0)


def _strip_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _clean_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _clean_movie_id(movie_id: str) -> str:
    """Validate a movie id exactly like ``movie_detail``/``play`` (same error text)."""
    clean_id = _strip_text(movie_id)
    if not clean_id or not clean_id.isalnum() or len(clean_id) > 64:
        raise JavdbApiError("无效的影片 ID", state=JavdbPageState.NETWORK_ERROR)
    return clean_id


def _redact_api_text(text: Any) -> str:
    """Scrub sensitive tokens, headers, credentials, and bare JWTs from API diagnostics."""
    cleaned = redact_sensitive_text(_strip_text(text))
    if not cleaned:
        return ""
    cleaned = _RE_BARE_JWT.sub("[REDACTED]", cleaned)
    cleaned = _RE_INLINE_KV_SECRET.sub(r"\1\2[REDACTED]", cleaned)
    return cleaned


def _normalize_auth_token(token: Any) -> str:
    """Normalize a user-supplied Authorization/Bearer token for RAM-only header use."""
    if not isinstance(token, str):
        return ""
    cleaned = _RE_AUTH_PREFIX.sub("", token.strip()).strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return ""
    return cleaned


def _map_envelope_error(
    action: str,
    message: str,
    *,
    had_token: bool,
    status_code: int = 0,
) -> JavdbApiError:
    act = _strip_text(action)
    msg = _redact_api_text(message)
    if act == "UpgradeRequired":
        text = _UPGRADE_REQUIRED_COPY
        if msg and msg != text:
            text = f"{_UPGRADE_REQUIRED_COPY}（服务端提示：{msg}）"
        return JavdbApiError(
            text,
            state=JavdbPageState.UNAUTHENTICATED,
            action=act,
            status_code=status_code,
        )
    if act == "JWTVerificationError":
        state = JavdbPageState.SESSION_EXPIRED if had_token else JavdbPageState.UNAUTHENTICATED
        text = "账号未登录或登录已过期，请登录账号" if not msg else msg
        return JavdbApiError(text, state=state, action=act, status_code=status_code)
    if act in ("InvalidCaptcha", "CaptchaExpired", "CaptchaRequired"):
        text = msg or "验证码错误或已过期，请重新输入"
        return JavdbApiError(
            text,
            state=JavdbPageState.UNAUTHENTICATED,
            action=act,
            status_code=status_code,
        )
    if act in (
        "InvalidCredentials",
        "AuthenticationFailed",
        "AccountOrPasswordIncorrect",
        "InvalidPassword",
        "UserNotFound",
    ) or any(
        hint in msg
        for hint in ("密码错误", "密碼錯誤", "账号或密码", "帳號或密碼", "用戶不存在", "用户不存在")
    ):
        return JavdbApiError(
            msg or "账号或密码不正确",
            state=JavdbPageState.UNAUTHENTICATED,
            action=act,
            status_code=status_code,
        )
    if act == "PermissionDeniedToPayment":
        text = "此内容需要 VIP 权限才能播放" if not msg else msg
        return JavdbApiError(text, state=JavdbPageState.PERMISSION_DENIED, action=act, status_code=status_code)
    if "不支持在线播放" in msg or "not support" in msg.lower():
        return JavdbApiError(
            "此影片不支持在线播放" if not msg else msg,
            state=JavdbPageState.NO_ONLINE_SOURCE,
            action=act,
            status_code=status_code,
        )
    return JavdbApiError(
        msg or "官方接口请求失败",
        state=JavdbPageState.NETWORK_ERROR,
        action=act,
        status_code=status_code,
    )


def _is_success(value: Any) -> bool:
    """Envelope success flag: ``1`` officially; bool/text spellings tolerated, never raises."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true")
    return False


def _error_envelope(raw: bytes) -> Mapping[str, Any]:
    """The JSON envelope of a non-200 response body, ``{}`` when it is not one."""
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except (ValueError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _normalize_media_url(value: Any) -> str:
    """Protocol-relative / http media URL -> https; anything that is no URL -> ''."""
    url = value.strip() if isinstance(value, str) else ""
    if url.startswith("//"):
        url = "https:" + url
    elif url[:7].lower() == "http://":
        url = "https://" + url[7:]
    elif url[:8].lower() == "https://":
        url = "https://" + url[8:]
    else:
        return ""
    return url if len(url) <= _MAX_URL_LENGTH else ""


_MEDIA_URL_KEYS: frozenset[str] = frozenset(
    {
        "url", "urls", "play_url", "play_urls", "video_url", "video_urls", "m3u8", "m3u8_url",
        "hls", "hls_url", "src", "source", "sources", "stream", "streams", "stream_url",
        "mp4", "mp4_url", "file", "path",
    }
)
_NON_MEDIA_KEY_WORDS: frozenset[str] = frozenset(
    {
        "share", "poster", "cover", "thumb", "thumbnail", "subtitle", "subtitles", "ad", "ads",
        "image", "images", "avatar", "logo", "banner", "icon", "caption", "captions",
        "advertisement", "advertisements",
    }
)
_NON_MEDIA_EXTS: tuple[str, ...] = (
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".svg", ".vtt", ".srt", ".ass",
)


def _iter_media_strings(node: Any, *, keyed: bool = False, depth: int = 0) -> Iterable[tuple[str, bool]]:
    """Yield ``(text, under_media_key)`` from a play payload, skipping share/cover/subtitle/ad branches.

    List items and resolution keys (e.g. ``"720p"``) inherit the key context of their parent.
    """
    if depth > 8:
        return
    if isinstance(node, str):
        if node:
            yield node, keyed
    elif isinstance(node, Mapping):
        for key, value in node.items():
            name = _strip_text(key).lower()
            words = name.replace("-", "_").split("_")
            if any(word in _NON_MEDIA_KEY_WORDS for word in words):
                continue
            hit = name in _MEDIA_URL_KEYS or (keyed and name[:1].isdigit())
            yield from _iter_media_strings(value, keyed=hit, depth=depth + 1)
    elif isinstance(node, (list, tuple, set)):
        for value in node:
            yield from _iter_media_strings(value, keyed=keyed, depth=depth + 1)


def _looks_like_playable_url(url: str) -> bool:
    lowered = url.lower().split("?")[0]
    if lowered.endswith(_PLAYABLE_URL_EXTS):
        return True
    # signed CDN links may omit an extension; accept obvious media path hints
    return "/video" in lowered or "/stream" in lowered or "/playlist" in lowered


class JavdbApiClient:
    """Thread-confined worker client for the official mobile API.

    The workspace calls this from ``FnWorker`` background threads only, one
    request in flight at a time.  No cookies, no disk persistence: the account
    token is injected per request from the RAM-only session store.
    """

    def __init__(
        self,
        *,
        proxy_getter: Callable[[], str | None] | None = None,
        timeout: float = _READ_TIMEOUT,
        backup_hosts: Sequence[str] = (),
    ) -> None:
        self._lock = threading.Lock()
        self._proxy_getter = proxy_getter
        self._timeout = float(timeout)
        self._token = ""
        self._device_uuid = ""
        self._closed = False
        self._last_used_host = PRIMARY_API_HOST
        self._backup_hosts: list[str] = []
        self._prewarm_cache: OrderedDict[tuple[str, str, int], tuple[float, dict[str, Any]]] = OrderedDict()
        self._session = requests.Session()
        self._session.trust_env = False
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=_POOL_CONNECTIONS,
            pool_maxsize=_POOL_MAXSIZE,
            max_retries=_MAX_RETRIES,
        )
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)
        if backup_hosts:
            self.register_backup_hosts(backup_hosts)

    # ------------------------------------------------------------------ config
    def register_backup_hosts(self, hosts: Iterable[str]) -> list[str]:
        """Register verified official backup API mirror hosts for failover (SSRF & HTTPS validated)."""
        registered = register_official_api_hosts(hosts)
        raw_items: Iterable[object] = (hosts,) if isinstance(hosts, str) else hosts
        accepted: list[str] = []
        for item in raw_items:
            if isinstance(item, str) and is_official_api_host(item):
                for h in registered:
                    if h not in accepted:
                        accepted.append(h)
        with self._lock:
            for host in registered:
                if host != PRIMARY_API_HOST and host not in self._backup_hosts:
                    self._backup_hosts.append(host)
            return list(self._backup_hosts)

    def candidate_api_hosts(self) -> tuple[str, ...]:
        """Return candidate API hosts with ``jdforrepam.com`` first and verified backups ordered by health."""
        with self._lock:
            local_backups = tuple(self._backup_hosts)
        return ordered_api_hosts(extra_backups=local_backups)

    def host_health_snapshot(self) -> dict[str, JavdbApiHostHealth]:
        """Return in-memory latency and failure health records across official API hosts."""
        return snapshot_api_host_health()

    @property
    def last_used_host(self) -> str:
        with self._lock:
            return self._last_used_host

    def clear_prewarm_cache(self) -> None:
        with self._lock:
            self._prewarm_cache.clear()

    def get_prewarmed_catalog(
        self,
        *,
        type: str = "all",
        filter_by: str = "all",
        page: int = 1,
    ) -> dict[str, Any] | None:
        """Read a warm RAM-only catalog payload if still within TTL, else ``None``."""
        key = (_strip_text(type) or "all", _strip_text(filter_by) or "all", max(1, int(page or 1)))
        now = time.monotonic()
        with self._lock:
            entry = self._prewarm_cache.get(key)
            if entry is None:
                return None
            ts, payload = entry
            if (now - ts) > _PREWARM_CACHE_TTL_S:
                self._prewarm_cache.pop(key, None)
                return None
            self._prewarm_cache.move_to_end(key)
            return dict(payload)

    def prewarm_catalog_cache(
        self,
        *,
        filters: Sequence[tuple[str, str]] = (("all", "all"), ("all", "can_play")),
        limit: int = 48,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Prewarm high-frequency catalog slices into bounded RAM-only cache (zero disk writes)."""
        warmed: dict[str, dict[str, Any]] = {}
        for movie_type, filter_by in filters:
            if self.is_closed() or (cancel_check is not None and cancel_check()):
                break
            t_norm = _strip_text(movie_type) or "all"
            f_norm = _strip_text(filter_by) or "all"
            data = self.latest_movies(
                page=1,
                type=t_norm,
                filter_by=f_norm,
                limit=limit,
                cancel_check=cancel_check,
            )
            if isinstance(data, Mapping) and data:
                snap = dict(data)
                key = (t_norm, f_norm, 1)
                with self._lock:
                    self._prewarm_cache[key] = (time.monotonic(), snap)
                    self._prewarm_cache.move_to_end(key)
                    while len(self._prewarm_cache) > _PREWARM_CACHE_MAX:
                        self._prewarm_cache.popitem(last=False)
                warmed[f"{t_norm}:{f_norm}"] = snap
        return warmed

    def set_proxy_getter(self, proxy_getter: Callable[[], str | None] | None) -> None:
        with self._lock:
            self._proxy_getter = proxy_getter

    def set_token(self, token: str) -> None:
        clean = _strip_text(token)
        with self._lock:
            if self._token != clean:
                self._prewarm_cache.clear()
            self._token = clean

    def set_device_uuid(self, device_uuid: str) -> None:
        with self._lock:
            self._device_uuid = _strip_text(device_uuid)

    def clear_token(self) -> None:
        self.set_token("")

    @property
    def has_token(self) -> bool:
        with self._lock:
            return bool(self._token)

    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._token = ""
            self._device_uuid = ""
            self._backup_hosts.clear()
            self._prewarm_cache.clear()
        try:
            self._session.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ core
    def _effective_proxy(self) -> str | None:
        getter = self._proxy_getter
        if getter is None:
            return None
        try:
            proxy = getter()
        except Exception:
            return None
        proxy = _strip_text(proxy)
        return proxy or None

    def _ensure_device_uuid(self) -> str:
        with self._lock:
            if not self._device_uuid:
                self._device_uuid = uuid.uuid4().hex
            return self._device_uuid

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        form_body: Mapping[str, Any] | None = None,
        multipart_body: Mapping[str, Any] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Perform one signed API call and return the ``data`` payload.

        Raises ``JavdbApiError`` with a mapped ``JavdbPageState`` on failure.
        """
        clean_path = _strip_text(path)
        if not clean_path.startswith("/api/") or len(clean_path) > _MAX_URL_LENGTH:
            raise JavdbApiError("无效的 API 路径", state=JavdbPageState.NETWORK_ERROR)
        if self.is_closed():
            raise JavdbApiError("API 客户端已关闭", state=JavdbPageState.NETWORK_ERROR)

        query = ""
        if params:
            query = urllib.parse.urlencode(
                {str(k): str(v) for k, v in params.items() if v is not None}
            )

        with self._lock:
            token = self._token
            proxy = self._effective_proxy()
            session = self._session
            timeout = self._timeout

        candidates = [
            host
            for host in self.candidate_api_hosts()
            if is_official_api_host(host)
        ]
        if not candidates:
            candidates = [PRIMARY_API_HOST]

        proxies = {"http": proxy, "https": proxy} if proxy else None
        last_failover_error: JavdbApiError | None = None

        for idx, host in enumerate(candidates):
            if cancel_check is not None and cancel_check():
                raise JavdbApiError("已取消", state=JavdbPageState.NETWORK_ERROR)

            url = f"https://{host}{clean_path}" + (f"?{query}" if query else "")
            if not is_safe_public_https_url(url, resolve_dns=False):
                raise JavdbApiError("不安全的 API 目标主机（已拦截）", state=JavdbPageState.NETWORK_ERROR)

            headers: dict[str, str] = {
                "jdsignature": jd_signature(),
                "user-agent": _API_USER_AGENT,
                "accept": "application/json",
                "accept-language": "zh-CN,zh;q=0.9",
            }
            if token:
                headers["authorization"] = token
            if json_body is not None:
                headers["content-type"] = "application/json"

            extra_req_kwargs: dict[str, Any] = {}
            if form_body is not None:
                extra_req_kwargs["data"] = {
                    str(k): str(v) for k, v in form_body.items() if v is not None
                }
            elif multipart_body is not None:
                extra_req_kwargs["files"] = {
                    str(k): (None, str(v))
                    for k, v in multipart_body.items()
                    if v is not None
                }

            t0 = time.perf_counter()
            try:
                resp = session.request(
                    method.upper(),
                    url,
                    params=None,
                    json=json_body,
                    headers=headers,
                    timeout=(_CONNECT_TIMEOUT, timeout),
                    allow_redirects=False,
                    verify=True,
                    proxies=proxies,
                    **extra_req_kwargs,
                )
            except (requests.RequestException, OSError) as exc:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if cancel_check is not None and cancel_check():
                    raise JavdbApiError("已取消", state=JavdbPageState.NETWORK_ERROR) from None
                record_api_host_outcome(host, ok=False, latency_ms=elapsed_ms, status_code=0)
                logging.getLogger("cozone.db").info(
                    "API 连接失败（host=%s）：%s",
                    host,
                    _redact_api_text(str(exc)),
                )
                last_failover_error = JavdbApiError(
                    "网络连接失败，可检查网络或代理后重试",
                    state=JavdbPageState.NETWORK_ERROR,
                )
                if idx + 1 < len(candidates):
                    continue
                raise last_failover_error from None

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            try:
                status_code = int(resp.status_code)
                if 300 <= status_code < 400:
                    raise JavdbApiError(
                        "JavDB API 意外重定向（已拒绝）",
                        state=JavdbPageState.NETWORK_ERROR,
                        status_code=status_code,
                    )
                raw = resp.content
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

            if len(raw) > _MAX_BODY_BYTES:
                raise JavdbApiError(
                    "JavDB API 响应过大（已拒绝）",
                    state=JavdbPageState.NETWORK_ERROR,
                    status_code=status_code,
                )

            if 500 <= status_code < 600:
                record_api_host_outcome(
                    host, ok=False, latency_ms=elapsed_ms, status_code=status_code
                )
                last_failover_error = JavdbApiError(
                    f"JavDB API HTTP {status_code}",
                    state=JavdbPageState.NETWORK_ERROR,
                    status_code=status_code,
                )
                if idx + 1 < len(candidates):
                    logging.getLogger("cozone.db").info(
                        "API 主机 HTTP %d（host=%s），切换备用镜像",
                        status_code,
                        host,
                    )
                    continue
                raise last_failover_error

            record_api_host_outcome(
                host, ok=True, latency_ms=elapsed_ms, status_code=status_code
            )
            with self._lock:
                self._last_used_host = host

            if status_code != 200:
                envelope = _error_envelope(raw)
                if _strip_text(envelope.get("action")) in (
                    "JWTVerificationError",
                    "PermissionDeniedToPayment",
                    "UpgradeRequired",
                    "InvalidCaptcha",
                    "CaptchaExpired",
                    "CaptchaRequired",
                    "InvalidCredentials",
                    "AuthenticationFailed",
                ):
                    raise _map_envelope_error(
                        envelope.get("action", ""),
                        envelope.get("message", ""),
                        had_token=bool(token),
                        status_code=status_code,
                    )
                if status_code == 401:
                    raise _map_envelope_error(
                        "JWTVerificationError", "", had_token=bool(token), status_code=status_code
                    )
                if status_code == 403:
                    raise JavdbApiError(
                        "当前账号暂无权访问此内容",
                        state=JavdbPageState.PERMISSION_DENIED,
                        status_code=status_code,
                    )
                raise JavdbApiError(
                    f"JavDB API HTTP {status_code}",
                    state=JavdbPageState.NETWORK_ERROR,
                    status_code=status_code,
                )

            try:
                payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
            except (ValueError, UnicodeDecodeError):
                raise JavdbApiError(
                    "JavDB API 响应解析失败",
                    state=JavdbPageState.NETWORK_ERROR,
                    status_code=status_code,
                ) from None
            if not isinstance(payload, dict):
                raise JavdbApiError(
                    "JavDB API 响应格式异常",
                    state=JavdbPageState.NETWORK_ERROR,
                    status_code=status_code,
                )

            if _is_success(payload.get("success")):
                data = payload.get("data")
                return data if isinstance(data, dict) else {}

            raise _map_envelope_error(
                payload.get("action", ""),
                payload.get("message", ""),
                had_token=bool(token),
                status_code=status_code,
            )

        if last_failover_error is not None:
            raise last_failover_error
        raise JavdbApiError(
            "网络连接失败，可检查网络或代理后重试",
            state=JavdbPageState.NETWORK_ERROR,
        )

    # ------------------------------------------------------------------ endpoints
    def latest_movies(
        self,
        *,
        page: int = 1,
        type: str = "all",
        filter_by: str = "all",
        sort_by: str = "update",
        limit: int = 48,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/movies/latest",
            params={
                "type": type,
                "filter_by": filter_by,
                "sort_by": sort_by,
                "order_by": "desc",
                "page": max(1, int(page or 1)),
                "limit": max(1, min(int(limit or 48), 48)),
            },
            cancel_check=cancel_check,
        )

    def rankings(
        self,
        *,
        type: str = "0",
        period: str = "daily",
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/rankings",
            params={"type": type, "period": period},
            cancel_check=cancel_check,
        )

    def search(
        self,
        keyword: str,
        *,
        page: int = 1,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v2/search",
            params={"q": _strip_text(keyword), "page": max(1, int(page or 1))},
            cancel_check=cancel_check,
        )

    def review_movies(
        self,
        status: str,
        *,
        page: int = 1,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v2/users/review_movies",
            params={
                "status": "watched" if status == "watched" else "want_watch",
                "type": "0",
                "sort_by": "create",
                "order_by": "desc",
                "page": max(1, int(page or 1)),
                "limit": 48,
            },
            cancel_check=cancel_check,
        )

    def movie_detail(
        self,
        movie_id: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        clean_id = _strip_text(movie_id)
        if not clean_id or not clean_id.isalnum() or len(clean_id) > 64:
            raise JavdbApiError("无效的影片 ID", state=JavdbPageState.NETWORK_ERROR)
        return self._request(
            "GET", f"/api/v4/movies/{clean_id}", cancel_check=cancel_check
        )

    def play(
        self,
        movie_id: str,
        *,
        source_id: str = "1",
        episode: int = 1,
        resolution: str = "",
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        clean_id = _strip_text(movie_id)
        if not clean_id or not clean_id.isalnum() or len(clean_id) > 64:
            raise JavdbApiError("无效的影片 ID", state=JavdbPageState.NETWORK_ERROR)
        params: dict[str, Any] = {
            "source_id": _strip_text(source_id) or "1",
            "episode": max(1, int(episode or 1)),
        }
        if _strip_text(resolution):
            params["resolution"] = _strip_text(resolution)
            params["platform"] = "android"
        return self._request(
            "GET", f"/api/v1/movies/{clean_id}/play", params=params, cancel_check=cancel_check
        )

    def login(
        self,
        username: str,
        password: str,
    ) -> tuple[str, dict[str, Any]]:
        """Log in with the user's own account; returns ``(token, user_info)``.

        Raises ``JavdbApiError`` (UNAUTHENTICATED) on bad credentials.
        """
        user = _strip_text(username)
        secret = password if isinstance(password, str) else ""
        if not user or not secret:
            raise JavdbApiError(
                "请输入账号与密码", state=JavdbPageState.UNAUTHENTICATED
            )
        device_uuid = ""
        with self._lock:
            device_uuid = self._device_uuid
        body: dict[str, str] = dict(_LOGIN_DEVICE_FIELDS)
        body["username"] = user
        body["password"] = secret
        body["device_uuid"] = device_uuid or "cozone-workspace"
        data = self._request("POST", "/api/v1/sessions", json_body=body)

        token = _strip_text(data.get("token") or data.get("access_token") or "")
        if not token:
            # token may live one level down (e.g. {"user": {...}, "token": ...})
            nested = data.get("user") if isinstance(data.get("user"), Mapping) else {}
            token = _strip_text((nested or {}).get("token") or "")
        if not token:
            raise JavdbApiError(
                "登录成功但未返回令牌（协议异常）",
                state=JavdbPageState.UNAUTHENTICATED,
            )
        self.set_token(token)
        return token, data

    def fetch_login_captcha(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> JavdbLoginCaptcha:
        """Request a server-issued verification image for manual human entry in the login UI."""
        device_uuid = self._ensure_device_uuid()
        form = dict(_LOGIN_DEVICE_FIELDS)
        form["device_uuid"] = device_uuid
        data = self._request(
            "POST",
            "/api/v1/auth/captcha",
            form_body=form,
            cancel_check=cancel_check,
        )
        ctype = _strip_text(data.get("captcha_type")).lower()
        ckey = _strip_text(data.get("captcha_key"))
        raw_b64 = _strip_text(data.get("image"))
        if ctype != "image" or not ckey or not raw_b64:
            raise JavdbApiError(
                "图形验证码获取失败，请点击刷新重试",
                state=JavdbPageState.NETWORK_ERROR,
            )
        if "," in raw_b64 and raw_b64.lower().startswith("data:image/"):
            raw_b64 = raw_b64.split(",", 1)[1].strip()
        try:
            image_bytes = base64.b64decode(raw_b64, validate=False)
        except (ValueError, TypeError):
            raise JavdbApiError(
                "图形验证码图片解析失败，请点击刷新重试",
                state=JavdbPageState.NETWORK_ERROR,
            ) from None
        if (
            not image_bytes
            or len(image_bytes) > _MAX_CAPTCHA_IMAGE_BYTES
            or not any(image_bytes.startswith(magic) for magic in _CAPTCHA_IMAGE_MAGICS)
        ):
            raise JavdbApiError(
                "图形验证码图片无效，请点击刷新重试",
                state=JavdbPageState.NETWORK_ERROR,
            )
        expires = _clean_int(data.get("expires_in"), 300)
        return JavdbLoginCaptcha(
            captcha_type=ctype,
            captcha_key=ckey,
            image_bytes=image_bytes,
            expires_in=max(15, min(expires, 3600)),
        )

    def login_with_captcha(
        self,
        username: str,
        password: str,
        captcha_key: str,
        captcha_code: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Submit account, password, and user-typed verification code to ``POST /api/v1/sessions``."""
        user = _strip_text(username)
        secret = password if isinstance(password, str) else ""
        if not user or not secret:
            raise JavdbApiError(
                "请输入账号与密码", state=JavdbPageState.UNAUTHENTICATED
            )
        clean_key = _strip_text(captcha_key)
        clean_code = _strip_text(captcha_code)
        if not clean_key or not clean_code:
            raise JavdbApiError(
                "请输入图形验证码",
                state=JavdbPageState.UNAUTHENTICATED,
                action="CaptchaRequired",
            )
        device_uuid = self._ensure_device_uuid()
        fields: dict[str, str] = dict(_LOGIN_DEVICE_FIELDS)
        fields.update(
            {
                "device_uuid": device_uuid,
                "username": user,
                "password": secret,
                "captcha_key": clean_key,
                "captcha": clean_code,
            }
        )
        data = self._request(
            "POST",
            "/api/v1/sessions",
            multipart_body=fields,
            cancel_check=cancel_check,
        )
        token = _strip_text(data.get("token") or data.get("access_token") or "")
        if not token:
            nested = data.get("user") if isinstance(data.get("user"), Mapping) else {}
            token = _strip_text((nested or {}).get("token") or "")
        if not token:
            raise JavdbApiError(
                "登录成功但未返回令牌（协议异常）",
                state=JavdbPageState.UNAUTHENTICATED,
            )
        self.set_token(token)
        return token, data

    def login_with_token(
        self,
        token: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Authenticate using a user-supplied Authorization/Bearer token (RAM-only).

        Strips an optional leading ``Bearer `` prefix, stores the token in RAM,
        verifies it against ``GET /api/v1/users``, and returns ``(clean_token, data)``.
        Clears the in-memory token and raises ``JavdbApiError`` (UNAUTHENTICATED) on
        any validation failure.
        """
        clean_token = _normalize_auth_token(token)
        if not clean_token:
            raise JavdbApiError(
                "请输入有效的访问令牌", state=JavdbPageState.UNAUTHENTICATED
            )
        self.set_token(clean_token)
        try:
            data = self._request("GET", "/api/v1/users", cancel_check=cancel_check)
        except JavdbApiError as exc:
            self.clear_token()
            safe_msg = _redact_api_text(exc.message or str(exc))
            if clean_token in safe_msg:
                safe_msg = safe_msg.replace(clean_token, "[REDACTED]")
            if exc.state in (JavdbPageState.UNAUTHENTICATED, JavdbPageState.SESSION_EXPIRED):
                msg = "访问令牌无效或已过期，请核对后重试"
            else:
                msg = safe_msg or "访问令牌验证失败，请核对后重试"
            raise JavdbApiError(
                msg,
                state=JavdbPageState.UNAUTHENTICATED,
                action=exc.action,
                status_code=exc.status_code,
            ) from None
        except Exception as exc:
            self.clear_token()
            safe_err = _redact_api_text(str(exc))
            if clean_token in safe_err:
                safe_err = safe_err.replace(clean_token, "[REDACTED]")
            raise JavdbApiError(
                safe_err or "访问令牌验证失败，请重试",
                state=JavdbPageState.UNAUTHENTICATED,
            ) from None
        return clean_token, data

    def startup(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        params = {field: _LOGIN_DEVICE_FIELDS[field] for field in _STARTUP_QUERY_FIELDS}
        data = self._request(
            "GET",
            "/api/v1/startup",
            params=params,
            cancel_check=cancel_check,
        )
        if isinstance(data, Mapping):
            api_hosts = extract_official_api_hosts_from_startup(data)
            if api_hosts:
                self.register_backup_hosts(api_hosts)
            extract_official_mirrors_from_startup(data)
        return data

    # ---------------------------------------------- gateway endpoint methods (B3)
    def movie_reviews(
        self,
        movie_id: str,
        page: int = 1,
        limit: int = 20,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[JavdbReview, ...]:
        """Fetch one page of user reviews for a movie (``/api/v1/movies/{id}/reviews``).

        The endpoint ships no pagination metadata: the caller detects the last
        page by ``len(result) < limit`` (A01).  ``null`` rows are dropped and
        ``created_at`` is normalized to text.
        """
        clean_id = _clean_movie_id(movie_id)
        data = self._request(
            "GET",
            f"/api/v1/movies/{clean_id}/reviews",
            params={
                "page": max(1, int(page or 1)),
                "limit": max(1, min(int(limit or 20), 100)),
            },
            cancel_check=cancel_check,
        )
        return tuple(review_records_to_reviews(data))

    def movie_magnets(
        self,
        movie_id: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[JavdbMagnet, ...]:
        """Fetch the magnet list of a movie (``/api/v1/movies/{id}/magnets``, no pagination).

        ``size`` keeps the raw response value (unit MiB per A02); the magnet
        URI itself is assembled client-side via ``JavdbMagnet.magnet_uri``.
        """
        clean_id = _clean_movie_id(movie_id)
        data = self._request(
            "GET",
            f"/api/v1/movies/{clean_id}/magnets",
            cancel_check=cancel_check,
        )
        return tuple(magnet_records_to_magnets(data))

    def related_lists(
        self,
        movie_id: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[JavdbRelatedList, ...]:
        """Fetch related list cards (片单元数据) of a movie (``/api/v1/lists/related``)."""
        clean_id = _clean_movie_id(movie_id)
        data = self._request(
            "GET",
            "/api/v1/lists/related",
            params={"movie_id": clean_id},
            cancel_check=cancel_check,
        )
        return tuple(related_list_records_to_related_lists(data))

    def user_info(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> JavdbUserInfo:
        """Fetch the logged-in account profile (``/api/v1/users`` → ``data.user``).

        Uses the client's stored login token when present; a missing token is
        answered by the server with ``JWTVerificationError`` and surfaces as
        ``UNAUTHENTICATED``.
        """
        data = self._request("GET", "/api/v1/users", cancel_check=cancel_check)
        user = data.get("user")
        return user_record_to_user_info(user if isinstance(user, Mapping) else data)


# --------------------------------------------------------------------- mappers
_MOVIE_TYPE_LABELS: dict[int, str] = {0: "有码", 1: "无码", 2: "欧美", 3: "FC2"}


def _category_label(value: Any) -> str:
    """``movie.type`` is an int (0-3); text passes through unless it is a digit."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return _MOVIE_TYPE_LABELS.get(value, "")
    if isinstance(value, str):
        text = value.strip()
        return _MOVIE_TYPE_LABELS.get(int(text), "") if text in ("0", "1", "2", "3") else text
    return ""


def movie_record_to_item(record: Mapping[str, Any]) -> CinemaItem:
    """Convert one API ``movie`` object into a ``CinemaItem`` card."""
    movie_id = _strip_text(record.get("id"))
    number = _strip_text(record.get("number"))
    title = _strip_text(record.get("title"))
    poster = _strip_text(record.get("cover_url")) or _strip_text(record.get("thumb_url"))
    release = _strip_text(record.get("release_date"))
    year = release[:4] if len(release) >= 4 and release[:4].isdigit() else ""
    duration = _clean_int(record.get("duration"), 0)
    remarks: list[str] = []
    if number:
        remarks.append(number)
    if duration > 0:
        remarks.append(f"{duration} 分钟")
    if record.get("has_cnsub"):
        remarks.append("中文字幕")
    can_play = bool(record.get("can_play"))
    if can_play:
        remarks.append("可在线播放")
    display_title = f"{number} {title}".strip() if number and number not in title else (title or number)
    return CinemaItem(
        key=f"javdb:{movie_id}" if movie_id else f"javdb:{number or display_title}",
        title=display_title or "未命名影片",
        source_id="javdb",
        source_name="JavDB",
        vod_id=movie_id,
        poster_url=poster,
        year=year,
        category=_category_label(record.get("type")),
        remarks=" · ".join(remarks),
        detail_url=f"https://javdb.com/v/{movie_id}" if movie_id else "",
        routes=(),
    )


def _extract_movie_records(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    for key in ("movies", "items", "list", "results"):
        value = data.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, Mapping)]
    return []


def records_to_catalog_result(
    data: Mapping[str, Any],
    *,
    authenticated: bool = False,
    account_hint: str = "",
    limit: int = 48,
) -> JavdbCatalogResult:
    """Build a catalog result from a latest/search/rankings payload."""
    records = _extract_movie_records(data)
    items = tuple(movie_record_to_item(row) for row in records if row)
    has_next = len(records) >= max(1, min(int(limit or 48), 48))
    return JavdbCatalogResult(
        state=JavdbPageState.OK,
        items=items,
        authenticated=authenticated,
        account_hint=account_hint,
        has_next_page=has_next,
        message="",
    )


def extract_play_source_ids(data: Mapping[str, Any]) -> list[str]:
    """Best-effort extraction of playable source ids from a detail payload."""
    data = _v4_movie_of(data)
    for key in ("play_online_sources", "play_sources", "sources", "play_source"):
        value = data.get(key)
        ids: list[str] = []
        if isinstance(value, list):
            for row in value:
                if isinstance(row, Mapping):
                    raw_id = row.get("source_id")
                    sid = _scalar_text(row.get("id") if raw_id in (None, "") else raw_id)
                else:
                    sid = _scalar_text(row)
                if sid and sid not in ids:
                    ids.append(sid)
            if ids:
                return ids
        if isinstance(value, Mapping):
            for sid in value.keys():
                sid_text = _strip_text(sid)
                if sid_text:
                    ids.append(sid_text)
            if ids:
                return ids
    return list(_DEFAULT_PLAY_SOURCE_IDS)


def extract_play_candidates(data: Mapping[str, Any]) -> list[JavdbStreamCandidate]:
    """Extract verified stream candidates from a play response payload.

    The exact play response shape is not publicly documented; this walks the
    JSON for playable public HTTPS URLs (manifest/mp4 style), which covers both
    a flat URL list and nested per-resolution stream maps.
    """
    candidates: list[JavdbStreamCandidate] = []
    seen: set[str] = set()
    for text, keyed in _iter_media_strings(data):
        url = text.strip()
        if url.startswith("//"):
            url = "https:" + url
        if not url.startswith("https://") or len(url) > _MAX_URL_LENGTH:
            continue
        if url in seen:
            continue
        path_only = url.lower().split("?")[0].split("#")[0]
        if path_only.endswith(_NON_MEDIA_EXTS):
            continue
        if not keyed and not _looks_like_playable_url(url):
            continue
        if not is_safe_public_https_url(url, resolve_dns=False):
            continue
        seen.add(url)
        quality = ""
        lowered = url.lower()
        if "1080" in lowered:
            quality = "1080p"
        elif "720" in lowered:
            quality = "720p"
        elif "480" in lowered:
            quality = "480p"
        candidates.append(
            JavdbStreamCandidate(
                url=url,
                label=f"在线播放 {len(candidates) + 1}",
                kind="full",
                mime="application/vnd.apple.mpegurl" if path_only.endswith(".m3u8") else "",
                quality=quality,
            )
        )
    return candidates


def _detail_actors(data: Mapping[str, Any]) -> str:
    for key in ("actors", "actor", "casts"):
        value = data.get(key)
        if isinstance(value, list):
            names: list[str] = []
            for row in value:
                if isinstance(row, Mapping):
                    name = _strip_text(row.get("name") or row.get("title"))
                else:
                    name = _strip_text(row)
                if name:
                    names.append(name)
            if names:
                return "、".join(names[:8])
        elif isinstance(value, str):
            return _strip_text(value)
    return ""


def _detail_tags(data: Mapping[str, Any]) -> str:
    for key in ("tags", "genres", "tag_list"):
        value = data.get(key)
        if isinstance(value, list):
            names: list[str] = []
            for row in value:
                if isinstance(row, Mapping):
                    name = _strip_text(row.get("name") or row.get("title"))
                else:
                    name = _strip_text(row)
                if name:
                    names.append(name)
            if names:
                return " / ".join(names[:12])
        elif isinstance(value, str):
            return _strip_text(value)
    return ""


def detail_payload_to_detail_result(
    data: Mapping[str, Any],
    base_item: CinemaItem,
    *,
    full_candidates: Sequence[JavdbStreamCandidate] = (),
    preview_candidates: Sequence[JavdbStreamCandidate] = (),
    message: str = "",
) -> JavdbDetailResult:
    """Build a ``JavdbDetailResult`` from a v4 detail payload.

    ``full_candidates`` are the verified play-URL candidates resolved by the
    caller (requires an authenticated account); ``preview_candidates`` are the
    trailer streams announced by the detail payload itself.
    """
    payload, data = data, _v4_movie_of(data)
    movie_id = _strip_text(data.get("id")) or _strip_text(base_item.vod_id)
    number = _strip_text(data.get("number"))
    title = _strip_text(data.get("title"))
    score = data.get("score")
    poster = _strip_text(data.get("cover_url")) or _strip_text(data.get("thumb_url")) or base_item.poster_url
    release = _strip_text(data.get("release_date"))
    year = release[:4] if len(release) >= 4 and release[:4].isdigit() else base_item.year

    remarks: list[str] = []
    if number:
        remarks.append(number)
    duration = _clean_int(data.get("duration"), 0)
    if duration > 0:
        remarks.append(f"{duration} 分钟")
    try:
        score_text = f"{float(score):.1f}" if score is not None and float(score) > 0 else ""
    except (TypeError, ValueError):
        score_text = ""
    if score_text:
        remarks.append(f"评分 {score_text}")
    if data.get("has_cnsub"):
        remarks.append("中文字幕")
    if data.get("play_subtitle"):
        remarks.append("有字幕")

    display_title = f"{number} {title}".strip() if number and title and number not in title else (title or base_item.title)
    item = CinemaItem(
        key=base_item.key if base_item.key else f"javdb:{movie_id}",
        title=display_title or base_item.title,
        source_id="javdb",
        source_name="JavDB",
        vod_id=movie_id or base_item.vod_id,
        poster_url=poster,
        year=year or base_item.year,
        category=_category_label(data.get("type")) or base_item.category,
        remarks=" · ".join(remarks) or base_item.remarks,
        actor=_detail_actors(data),
        director=_strip_text(data.get("director_name") or data.get("director")),
        summary=_strip_text(data.get("summary")),
        detail_url=base_item.detail_url or (f"https://javdb.com/v/{movie_id}" if movie_id else ""),
        routes=(),
    )

    streams: list[JavdbStreamCandidate] = list(full_candidates) + list(preview_candidates)
    has_full = bool(full_candidates)
    has_preview_only = (not has_full) and bool(preview_candidates)
    result = JavdbDetailResult(
        state=JavdbPageState.OK if (has_full or has_preview_only) else JavdbPageState.NO_ONLINE_SOURCE,
        item=item,
        streams=tuple(streams),
        has_full_stream=has_full,
        has_preview_only=has_preview_only,
        message=_strip_text(message),
    )
    return enrich_detail_result(result, payload)


def preview_candidates_from_detail(data: Mapping[str, Any]) -> list[JavdbStreamCandidate]:
    """Extract trailer/preview stream candidates from a v4 detail payload."""
    data = _v4_movie_of(data)
    preview_urls: list[str] = []
    for key in ("preview_video_url", "preview_url", "preview_video"):
        value = data.get(key)
        url = ""
        if isinstance(value, Mapping):
            url = _normalize_media_url(value.get("url") or value.get("video_url"))
        elif isinstance(value, str):
            url = _normalize_media_url(value)
        if url and url not in preview_urls:
            preview_urls.append(url)
    candidates: list[JavdbStreamCandidate] = []
    for url in preview_urls:
        if not is_safe_public_https_url(url, resolve_dns=False):
            continue
        candidates.append(
            JavdbStreamCandidate(
                url=url,
                label="官方预告片",
                kind="preview",
                mime="video/mp4" if url.lower().split("?")[0].endswith(".mp4") else "",
                quality="",
            )
        )
    return candidates


# --------------------------------------------------- B3 gateway payload mappers
def _truthy(value: Any) -> bool:
    """Loose boolean coercion (bool / 0-1 / "1" / "true" shapes observed in A02)."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _normalize_created_at(value: Any) -> str:
    """Normalize ``created_at`` (dual form): Unix seconds → "YYYY-MM-DD HH:MM:SS" (UTC), text passes through."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            return ""
        if seconds <= 0:
            return ""
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return ""


def _rows_from(data: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    """Flat ``data.<key>`` rows as Mappings; ``null``/scalar rows are dropped."""
    value = data.get(key)
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, Mapping)]


def review_records_to_reviews(data: Mapping[str, Any]) -> list[JavdbReview]:
    """Convert a reviews payload (``data.reviews``) into ``JavdbReview`` models."""
    reviews: list[JavdbReview] = []
    for row in _rows_from(data, "reviews"):
        reviews.append(
            JavdbReview(
                id=_strip_text(row.get("id")),
                user_id=_strip_text(row.get("user_id")),
                username=_strip_text(row.get("username")),
                content=_strip_text(row.get("content")),
                score=_strip_text(row.get("score")),
                likes_count=_clean_int(row.get("likes_count"), 0),
                liked=_truthy(row.get("liked")),
                created_at=_normalize_created_at(row.get("created_at")),
                status_title=_strip_text(row.get("status_title")),
            )
        )
    return reviews


def magnet_records_to_magnets(data: Mapping[str, Any]) -> list[JavdbMagnet]:
    """Convert a magnets payload (``data.magnets``) into ``JavdbMagnet`` models.

    ``hash`` is kept verbatim (case preserved, urn:btih is case-insensitive) and
    ``size`` keeps the raw response number (unit MiB per A02, never converted).
    """
    magnets: list[JavdbMagnet] = []
    for row in _rows_from(data, "magnets"):
        magnets.append(
            JavdbMagnet(
                name=_strip_text(row.get("name")),
                hash=_strip_text(row.get("hash")),
                size=_clean_int(row.get("size"), 0),
                cnsub=_truthy(row.get("cnsub")),
                hd=_truthy(row.get("hd")),
                files_count=_clean_int(row.get("files_count"), 0),
                created_at=_normalize_created_at(row.get("created_at")),
                pikpak_url=_strip_text(row.get("pikpak_url")),
            )
        )
    return magnets


def related_list_records_to_related_lists(data: Mapping[str, Any]) -> list[JavdbRelatedList]:
    """Convert a related-lists payload (``data.lists``) into ``JavdbRelatedList`` cards."""
    cards: list[JavdbRelatedList] = []
    for row in _rows_from(data, "lists"):
        cards.append(
            JavdbRelatedList(
                id=_strip_text(row.get("id")),
                name=_strip_text(row.get("name")),
                description=_strip_text(row.get("description")),
                movies_count=_clean_int(row.get("movies_count"), 0),
                views_count=_clean_int(row.get("views_count"), 0),
                collections_count=_clean_int(row.get("collections_count"), 0),
            )
        )
    return cards


def user_record_to_user_info(user: Mapping[str, Any]) -> JavdbUserInfo:
    """Convert a ``data.user`` object into a ``JavdbUserInfo`` profile."""
    return JavdbUserInfo(
        username=_strip_text(user.get("username")),
        email=_strip_text(user.get("email")),
        is_vip=_truthy(user.get("is_vip")),
        vip_expired_at=_strip_text(user.get("vip_expired_at")),
        want_watch_count=_clean_int(user.get("want_watch_count"), 0),
        watched_count=_clean_int(user.get("watched_count"), 0),
    )


def _v4_movie_of(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Accept either the full v4 envelope (``data.movie``) or a flat movie object."""
    if not isinstance(payload, Mapping):
        return {}
    movie = payload.get("movie")
    return movie if isinstance(movie, Mapping) else payload


def _scalar_text(value: Any) -> str:
    """Text of a str/number; '' for containers, bools, None and other objects."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _scalar_int(value: Any) -> int:
    try:
        return int(float(value)) if isinstance(value, str) else int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _scalar_url(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return "https:" + text if text.startswith("//") else text


def _list_of(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _first_present(data: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value:
            return value
    return None


def _name_list(value: Any) -> list[str]:
    """Names of actors/tags given as text, ``{name}`` mappings or objects with ``.name``."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    names: list[str] = []
    for row in _list_of(value):
        if isinstance(row, Mapping):
            name = _scalar_text(row.get("name") or row.get("title"))
        else:
            name = _scalar_text(row) or _scalar_text(getattr(row, "name", None))
        if name and name not in names:
            names.append(name)
    return names


def _normalize_preview_images(value: Any) -> list[dict[str, str]]:
    images: list[dict[str, str]] = []
    for row in _list_of(value):
        if isinstance(row, Mapping):
            large = row.get("large_url") or row.get("url") or row.get("thumb_url")
            thumb = row.get("thumb_url") or row.get("url") or row.get("large_url")
        else:
            large = thumb = row
        entry = {"thumb_url": _scalar_url(thumb), "large_url": _scalar_url(large)}
        if entry["large_url"] and entry not in images:
            images.append(entry)
    return images


def _normalize_movie_rows(value: Any) -> list[Any]:
    """Movie cards as plain dicts (id required); non-Mapping objects are kept verbatim."""
    rows: list[Any] = []
    for row in _list_of(value):
        if isinstance(row, Mapping):
            movie_id = _scalar_text(row.get("id"))
            if movie_id:
                rows.append({
                    **row,
                    "id": movie_id,
                    "number": _scalar_text(row.get("number")),
                    "title": _scalar_text(row.get("title")),
                    "cover_url": _scalar_url(row.get("cover_url")),
                    "thumb_url": _scalar_url(row.get("thumb_url")),
                    "can_play": _truthy(row.get("can_play")),
                })
        elif row is not None and not isinstance(row, (str, bytes, int, float, list, tuple, set)):
            rows.append(row)
    return rows


_COUNT_KEYS: tuple[str, ...] = (
    "reviews_count", "comments_count", "want_watch_count", "watched_count", "magnets_count",
)


def normalize_movie_detail(data: Any) -> dict[str, Any]:
    """Flatten a v4 detail payload (``data.movie`` or already flat) into the detail page's stable shape.

    Total and idempotent: missing keys, nulls and wrong types become safe defaults.  A payload that
    holds no movie at all gives ``{}`` so the caller can show its "not found" state.
    """
    movie = _v4_movie_of(data)
    if not movie:
        return {}
    preview = preview_candidates_from_detail(movie)
    can_play = movie.get("can_play")
    score = movie.get("score")
    out: dict[str, Any] = {
        "can_play": True if can_play is None else _truthy(can_play),
        "has_cnsub": _truthy(movie.get("has_cnsub")),
        "duration": _scalar_int(movie.get("duration")),
        "score": score
        if isinstance(score, (int, float)) and not isinstance(score, bool)
        else _scalar_text(score),
        "actors": _name_list(_first_present(movie, "actors", "actor", "casts")),
        "tags": _name_list(_first_present(movie, "tags", "genres", "tag_list")),
        "preview_video_url": preview[0].url if preview else "",
        "preview_images": _normalize_preview_images(movie.get("preview_images")),
        "related": _normalize_movie_rows(_first_present(movie, "relative_movies", "related")),
        "actor_movies": _normalize_movie_rows(movie.get("actor_movies")),
        "play_sources": _first_present(
            movie, "play_online_sources", "play_sources", "sources", "play_source"
        ),
        "show_vip_banner": _truthy(data.get("show_vip_banner", movie.get("show_vip_banner"))),
        "category": _category_label(movie.get("type")) or _scalar_text(movie.get("category")),
        "director_name": _scalar_text(movie.get("director_name") or movie.get("director")),
        "cover_url": _scalar_url(movie.get("cover_url")),
        "thumb_url": _scalar_url(movie.get("thumb_url")),
    }
    for key in (
        "id", "number", "number_letter", "title", "origin_title", "summary", "release_date",
        "maker_name", "publisher_name", "series_name",
    ):
        out[key] = _scalar_text(movie.get(key))
    for key in _COUNT_KEYS:
        out[key] = _scalar_int(movie.get(key))
    return out


def _detail_preview_images(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Collect preview image URLs (dual form): plain strings or ``{large_url, thumb_url}`` dicts."""
    images: list[str] = []
    value = data.get("preview_images")
    if isinstance(value, list):
        for row in value:
            url = ""
            if isinstance(row, Mapping):
                url = _strip_text(row.get("large_url") or row.get("url") or row.get("thumb_url"))
            elif isinstance(row, str):
                url = _strip_text(row)
            if url and url not in images:
                images.append(url)
    return tuple(images)


def _detail_movie_items(data: Mapping[str, Any], key: str) -> tuple[CinemaItem, ...]:
    """Map ``relative_movies``/``actor_movies`` rows to cards (rows without id skipped)."""
    items: list[CinemaItem] = []
    value = data.get(key)
    if isinstance(value, list):
        for row in value:
            if isinstance(row, Mapping) and _strip_text(row.get("id")):
                items.append(movie_record_to_item(row))
    return tuple(items)


def enrich_detail_result(result: JavdbDetailResult, payload: Mapping[str, Any]) -> JavdbDetailResult:
    """Return ``result`` with the v4-only detail extras filled in (A03/A05).

    ``payload`` is the v4 detail payload (``data.movie`` is dug out when
    present) or a flat movie object.  Missing keys keep the previous empty
    defaults, so classic (non-v4) results pass through unchanged.
    """
    movie = _v4_movie_of(payload)
    return replace(
        result,
        release_date=_strip_text(movie.get("release_date")),
        preview_images=_detail_preview_images(movie),
        related=_detail_movie_items(movie, "relative_movies"),
        actor_movies=_detail_movie_items(movie, "actor_movies"),
    )
