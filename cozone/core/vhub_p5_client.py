"""Encrypted HTTP client and account/catalog/stream service for P5 VOD (p5vod).

Pure stdlib + ``requests`` + ``certifi`` + ``cozone.engines.aes_pure`` + ``cozone.core.*`` —
zero ``PySide6`` or ``pycryptodome`` imports so both Full and Lite builds remain
clean and headless-testable.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import threading
from typing import Any
from urllib.parse import urljoin, urlsplit
import uuid
import weakref

import certifi
import requests
from requests.adapters import HTTPAdapter
from ..engines.aes_pure import aes_cbc_decrypt_bytes, aes_cbc_encrypt_bytes

from . import durable, settings
from .vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
    _is_loopback_host,
    extract_av_code,
    filter_compliant_catalog_page,
    get_vhub_proxy_url,
    normalize_relative_url,
    validate_vhub_url,
)

logger = logging.getLogger(__name__)

P5_SITE_KEY = "p5vod"
P5_STATE_FILENAME = "db_p5_state.json"
P5_UA = "okhttp/4.12.0"

DEFAULT_P5_HOSTS: tuple[str, ...] = (
    "https://appp501api.whcgli.com",
    "https://p5api.whcgli.com",
    "https://p51api.kyxzjzx.com",
)

KEY_DEFAULT: bytes = base64.b64decode("QmlvSXR1bjRKSU9GTDc4aGxRRUNJYj09")  # 24 bytes AES-192-CBC
IV_DEFAULT: bytes = base64.b64decode("ZGZnMnM4ZzlrbGMzamFiMQ==")  # 16 bytes

P5_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory("all", "全部片库"),
    VhubCategory("free", "免费直看"),
    VhubCategory("purchased", "已购片库"),
)

_AES_BLOCK_SIZE = 16
_MAX_COVER_BYTES = 4 * 1024 * 1024
_MAX_COVER_REDIRECTS = 5
_STATE_SCHEMA_VERSION = 1
_MIN_OAUTH_LEN = 12
_MAX_EMPTY_TRIAL_SKIP_PAGES = 3
_MAX_OWNED_SESSIONS = 24


class _TlsSessionOwner:
    """Thread-local lifetime token freed immediately when a non-Python thread exits."""

    __slots__ = ("__weakref__",)

    @staticmethod
    def is_alive() -> bool:
        return True

_AUTH_EXPIRED_KEYWORDS: tuple[str, ...] = (
    "token",
    "unauthorized",
    "expired",
    "未登录",
    "登录失效",
    "登录已过期",
    "重新登录",
    "请登录",
    "鉴权失败",
    "凭证失效",
)


def _validate_aes_params(key: bytes, iv: bytes) -> None:
    if not isinstance(key, (bytes, bytearray)) or len(key) not in (16, 24, 32):
        raise ValueError("AES key must be 16, 24, or 32 bytes")
    if not isinstance(iv, (bytes, bytearray)) or len(iv) != _AES_BLOCK_SIZE:
        raise ValueError("AES IV must be exactly 16 bytes")


def _pkcs7_pad(data: bytes, block_size: int = _AES_BLOCK_SIZE) -> bytes:
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len]) * pad_len


def _pkcs7_unpad(data: bytes, block_size: int = _AES_BLOCK_SIZE) -> bytes:
    if not data or (len(data) % block_size) != 0:
        raise ValueError("Invalid AES-CBC decrypted block length")
    pad_len = data[-1]
    if pad_len < 1 or pad_len > block_size or pad_len > len(data):
        raise ValueError("Invalid PKCS#7 padding length")
    if data[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("Invalid PKCS#7 padding bytes")
    return data[:-pad_len]


def p5_encrypt_payload(
    plaintext: str,
    key: bytes = KEY_DEFAULT,
    iv: bytes = IV_DEFAULT,
) -> str:
    """Encrypt UTF-8 text with AES-CBC + PKCS#7 (16-byte) and return base64."""
    _validate_aes_params(key, iv)
    raw = plaintext if isinstance(plaintext, bytes) else str(plaintext).encode("utf-8")
    padded = _pkcs7_pad(raw, _AES_BLOCK_SIZE)
    encrypted = aes_cbc_encrypt_bytes(padded, bytes(key), bytes(iv))
    return base64.b64encode(encrypted).decode("ascii")


def p5_decrypt_payload(
    ciphertext_b64: str,
    key: bytes = KEY_DEFAULT,
    iv: bytes = IV_DEFAULT,
) -> str:
    """Decode base64 AES-CBC + PKCS#7 (16-byte) payload into UTF-8 text."""
    _validate_aes_params(key, iv)
    cleaned = "".join(str(ciphertext_b64 or "").split())
    if not cleaned:
        raise ValueError("Empty encrypted payload")
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 ciphertext") from exc
    if not raw or (len(raw) % _AES_BLOCK_SIZE) != 0:
        raise ValueError("Ciphertext length must be a non-zero multiple of 16 bytes")
    decrypted = aes_cbc_decrypt_bytes(raw, bytes(key), bytes(iv))
    unpadded = _pkcs7_unpad(decrypted, _AES_BLOCK_SIZE)
    try:
        return unpadded.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Decrypted payload is not valid UTF-8") from exc


def mask_oauth_id(ident: str) -> str:
    """Mask an account oauth_id so raw credentials never appear in logs or UI."""
    text = str(ident or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    if len(text) <= 10:
        return f"{text[:2]}****{text[-2:]}"
    return f"{text[:4]}****{text[-4:]}"


@dataclass
class P5AccountInfo:
    oauth_id: str
    token: str
    nickname: str = ""
    user_id: str = ""
    coin: int = 0
    host: str = ""

    def __repr__(self) -> str:
        tok = "***" if self.token else ""
        return (
            f"P5AccountInfo(oauth_id={mask_oauth_id(self.oauth_id)!r}, "
            f"token={tok!r}, nickname={self.nickname!r}, "
            f"user_id={self.user_id!r}, coin={self.coin!r}, host={self.host!r})"
        )


def _is_valid_image_bytes(data: bytes) -> bool:
    if not data:
        return False
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    return False


def _is_stopped(stop: Any) -> bool:
    if stop is None:
        return False
    if callable(stop):
        return bool(stop())
    is_set = getattr(stop, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    return False


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _format_duration(rec: dict[str, Any]) -> str:
    dur_str = str(rec.get("durationStr") or "").strip()
    if dur_str:
        return dur_str
    raw_dur = rec.get("duration")
    if isinstance(raw_dur, str):
        cleaned = raw_dur.strip()
        if ":" in cleaned:
            return cleaned
    secs = _safe_int(raw_dur, -1)
    if secs <= 0:
        return ""
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def _is_success_code(code: Any) -> bool:
    if code is None:
        return True
    return str(code).strip() in {"0", "200"}


def _is_auth_expired_response(resp: dict[str, Any]) -> bool:
    code = resp.get("code")
    if str(code).strip() in {"401", "403"}:
        return True
    if not _is_success_code(code):
        msg = str(resp.get("message") or resp.get("msg") or "").strip().lower()
        if msg and any(kw in msg for kw in _AUTH_EXPIRED_KEYWORDS):
            return True
    return False


class P5VodClient:
    """Thread-safe encrypted API client for P5 VOD catalog, playback, and covers."""

    def __init__(
        self,
        *,
        hosts: tuple[str, ...] | list[str] = DEFAULT_P5_HOSTS,
        state_path: Path | None = None,
        session: Any = None,
        timeout: float | tuple[float, float] = (4.0, 8.0),
        allow_loopback_for_tests: bool = False,
        cover_unmask_fn: Any = None,
    ) -> None:
        cleaned_hosts = tuple(
            str(h).strip().rstrip("/") for h in (hosts or ()) if str(h or "").strip()
        )
        self.hosts: tuple[str, ...] = cleaned_hosts or DEFAULT_P5_HOSTS
        self.active_host: str = self.hosts[0]
        self._state_path: Path = (
            Path(state_path)
            if state_path is not None
            else (settings.app_dir() / P5_STATE_FILENAME)
        )
        self._session = session
        self._timeout = timeout
        self._allow_loopback = bool(allow_loopback_for_tests)
        self._cover_unmask_fn = cover_unmask_fn

        self._lock = threading.RLock()
        self._tls = threading.local()
        self._owned_sessions: list[tuple[weakref.ReferenceType[Any], requests.Session]] = []

        self._current_oauth: str = ""
        self._token: str = ""
        self._auto_unlock: bool = False
        self._preferred_host: str = ""
        self._accounts: dict[str, dict[str, Any]] = {}

        self._load_state()

    @property
    def state_path(self) -> Path:
        return self._state_path

    @property
    def preferred_host(self) -> str:
        with self._lock:
            return self._preferred_host

    @property
    def current_account(self) -> P5AccountInfo | None:
        with self._lock:
            if not self._current_oauth:
                return None
            rec = self._accounts.get(self._current_oauth)
            if not rec:
                if not self._token:
                    return None
                return P5AccountInfo(
                    oauth_id=self._current_oauth,
                    token=self._token,
                    host=self.active_host,
                )
            return self._record_to_account(self._current_oauth, rec)

    @staticmethod
    def _close_session_quietly(sess: Any) -> None:
        try:
            sess._p5_evicted = True
        except Exception:  # noqa: BLE001
            pass
        try:
            sess.close()
        except Exception:  # noqa: BLE001
            pass

    def _reap_owned_sessions_locked(self) -> list[Any]:
        alive: list[tuple[weakref.ReferenceType[Any], requests.Session]] = []
        dead_sessions: list[Any] = []
        for owner_ref, sess in self._owned_sessions:
            owner_obj = owner_ref()
            if owner_obj is not None and bool(owner_obj.is_alive()):
                alive.append((owner_ref, sess))
            else:
                try:
                    sess._p5_evicted = True
                except Exception:  # noqa: BLE001
                    pass
                dead_sessions.append(sess)
        self._owned_sessions[:] = alive
        return dead_sessions

    def close(self) -> None:
        """Close any internally created thread-local HTTP sessions."""
        with self._lock:
            entries = list(self._owned_sessions)
            self._owned_sessions.clear()
        for _ref, sess in entries:
            self._close_session_quietly(sess)

    # ------------------------------------------------------------------ state persistence
    def _record_to_account(self, oauth_id: str, rec: dict[str, Any]) -> P5AccountInfo:
        return P5AccountInfo(
            oauth_id=str(rec.get("oauth_id") or oauth_id).strip(),
            token=str(rec.get("token") or "").strip(),
            nickname=str(rec.get("nickname") or "").strip(),
            user_id=str(rec.get("user_id") or "").strip(),
            coin=_safe_int(rec.get("coin"), 0),
            host=str(rec.get("host") or "").strip(),
        )

    def _load_state(self) -> None:
        res = durable.read_json(
            self._state_path,
            expect=dict,
            retries=durable.GUI_RETRIES,
            max_wait=durable.GUI_MAX_WAIT,
        )
        data = res.data if isinstance(res.data, dict) else {}
        with self._lock:
            self._current_oauth = str(data.get("current_oauth") or "").strip()
            self._auto_unlock = bool(data.get("auto_unlock", False))
            pref = str(data.get("preferred_host") or "").strip().rstrip("/")
            self._preferred_host = pref
            raw_accounts = data.get("accounts")
            loaded: dict[str, dict[str, Any]] = {}
            if isinstance(raw_accounts, dict):
                for key, val in raw_accounts.items():
                    if not isinstance(val, dict):
                        continue
                    oid = str(val.get("oauth_id") or key or "").strip()
                    if not oid:
                        continue
                    loaded[oid] = {
                        "oauth_id": oid,
                        "token": str(val.get("token") or "").strip(),
                        "nickname": str(val.get("nickname") or "").strip(),
                        "user_id": str(val.get("user_id") or "").strip(),
                        "coin": _safe_int(val.get("coin"), 0),
                        "host": str(val.get("host") or "").strip().rstrip("/"),
                    }
            self._accounts = loaded
            if self._current_oauth and self._current_oauth in self._accounts:
                self._token = self._accounts[self._current_oauth].get("token", "")
            else:
                self._token = ""
            if self._preferred_host and self._preferred_host in self.hosts:
                self.active_host = self._preferred_host

    def _save_state(self) -> None:
        with self._lock:
            payload = {
                "schema": _STATE_SCHEMA_VERSION,
                "current_oauth": self._current_oauth,
                "auto_unlock": bool(self._auto_unlock),
                "preferred_host": self._preferred_host,
                "accounts": {
                    oid: {
                        "oauth_id": oid,
                        "token": str(rec.get("token") or ""),
                        "nickname": str(rec.get("nickname") or ""),
                        "user_id": str(rec.get("user_id") or ""),
                        "coin": _safe_int(rec.get("coin"), 0),
                        "host": str(rec.get("host") or ""),
                    }
                    for oid, rec in self._accounts.items()
                },
            }
            durable.atomic_write_json(
                self._state_path,
                payload,
                retries=durable.BACKGROUND_RETRIES,
                max_wait=durable.BACKGROUND_MAX_WAIT,
            )

    def _redact_text(self, text: str) -> str:
        out = str(text or "")
        with self._lock:
            secrets = [self._token, self._current_oauth]
            for oid, rec in self._accounts.items():
                secrets.append(oid)
                tok = str(rec.get("token") or "")
                if tok:
                    secrets.append(tok)
        for secret in secrets:
            if secret and len(secret) >= 6 and secret in out:
                out = out.replace(secret, mask_oauth_id(secret) if len(secret) >= 12 else "***")
        return out

    # ------------------------------------------------------------------ HTTP / transport
    def _get_http_session(self) -> Any:
        if self._session is not None:
            return self._session
        sess = getattr(self._tls, "session", None)
        if sess is not None and not getattr(sess, "_p5_evicted", False):
            with self._lock:
                reaped = self._reap_owned_sessions_locked()
                still_owned = any(s is sess for _, s in self._owned_sessions)
            for dead_s in reaped:
                self._close_session_quietly(dead_s)
            if still_owned:
                return sess

        sess = requests.Session()
        sess.trust_env = False
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)

        ct = threading.current_thread()
        if isinstance(ct, threading._DummyThread):
            owner: Any = _TlsSessionOwner()
            self._tls._session_owner = owner
        else:
            owner = ct

        self_ref = weakref.ref(self)

        def _on_owner_gc(dead_ref: weakref.ReferenceType[Any]) -> None:
            client = self_ref()
            if client is None or not client._lock.acquire(blocking=False):
                return
            to_close_gc: list[Any] = []
            try:
                kept: list[tuple[weakref.ReferenceType[Any], requests.Session]] = []
                for ref_item, sess_item in client._owned_sessions:
                    obj = ref_item()
                    if ref_item is dead_ref or obj is None or not bool(obj.is_alive()):
                        try:
                            sess_item._p5_evicted = True
                        except Exception:  # noqa: BLE001
                            pass
                        to_close_gc.append(sess_item)
                    else:
                        kept.append((ref_item, sess_item))
                client._owned_sessions[:] = kept
            finally:
                client._lock.release()
            for dead_s in to_close_gc:
                client._close_session_quietly(dead_s)

        owner_ref = weakref.ref(owner, _on_owner_gc)
        self._tls.session = sess

        to_close: list[Any] = []
        with self._lock:
            to_close.extend(self._reap_owned_sessions_locked())
            self._owned_sessions.append((owner_ref, sess))
            while len(self._owned_sessions) > _MAX_OWNED_SESSIONS:
                _old_ref, old_sess = self._owned_sessions.pop(0)
                try:
                    old_sess._p5_evicted = True
                except Exception:  # noqa: BLE001
                    pass
                to_close.append(old_sess)
        for old_s in to_close:
            self._close_session_quietly(old_s)
        return sess

    def _request_proxies(self, url: str) -> dict[str, str | None]:
        host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
        if host and _is_loopback_host(host):
            return {"http": None, "https": None}
        proxy = get_vhub_proxy_url()
        if proxy:
            return {"http": proxy, "https": proxy}
        return {"http": None, "https": None}

    def _ordered_hosts_from_active(self) -> list[str]:
        with self._lock:
            hosts = list(self.hosts)
            active = self.active_host
        if active in hosts:
            idx = hosts.index(active)
            return hosts[idx:] + hosts[:idx]
        return [active] + hosts

    def call_api(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        _retry: bool = True,
        _include_auth: bool = True,
        _auth_token: str | None = None,
    ) -> dict[str, Any]:
        """Execute an encrypted JSON POST against the active P5 API mirror."""
        clean_path = "/" + str(path or "").strip().lstrip("/")
        payload_dict = {} if body is None else body
        plain_json = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":"))
        enc_bytes = p5_encrypt_payload(plain_json).encode("utf-8")

        if _auth_token is not None:
            token = str(_auth_token).strip()
        elif _include_auth:
            with self._lock:
                token = self._token
        else:
            token = ""

        headers: dict[str, str] = {
            "User-Agent": P5_UA,
            "Content-Type": "application/json;charset=UTF-8",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        candidates = self._ordered_hosts_from_active()
        if not _retry:
            candidates = candidates[:1]

        sess = self._get_http_session()
        ca_bundle = certifi.where()
        last_error = ""

        for idx, base in enumerate(candidates):
            full_url = f"{base.rstrip('/')}{clean_path}"
            safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=self._allow_loopback)

            req_kwargs: dict[str, Any] = {
                "data": enc_bytes,
                "headers": headers,
                "timeout": self._timeout,
                "verify": ca_bundle,
                "allow_redirects": False,
            }
            if self._session is None:
                req_kwargs["proxies"] = self._request_proxies(safe_url)

            try:
                resp = sess.post(safe_url, **req_kwargs)
            except requests.RequestException as exc:
                last_error = self._redact_text(str(exc) or type(exc).__name__)
                logger.warning("p5 API network error on %s%s: %s", base, clean_path, last_error)
                if idx + 1 < len(candidates):
                    with self._lock:
                        self.active_host = candidates[idx + 1]
                    continue
                break

            try:
                status_code = int(getattr(resp, "status_code", 200) or 200)
                raw_text = resp.text
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()

            try:
                parsed = json.loads(raw_text)
            except (TypeError, ValueError) as exc:
                last_error = f"HTTP {status_code} 非法 JSON 响应"
                logger.warning("p5 API non-JSON response on %s%s (%s)", base, clean_path, exc)
                if idx + 1 < len(candidates):
                    with self._lock:
                        self.active_host = candidates[idx + 1]
                    continue
                break

            if not isinstance(parsed, dict):
                last_error = f"HTTP {status_code} 响应结构无效"
                if idx + 1 < len(candidates):
                    with self._lock:
                        self.active_host = candidates[idx + 1]
                    continue
                break

            if "code" not in parsed and status_code >= 400:
                parsed["code"] = status_code

            raw_data = parsed.get("data")
            if isinstance(raw_data, str) and raw_data:
                try:
                    decrypted = p5_decrypt_payload(raw_data)
                    parsed["data"] = json.loads(decrypted)
                except (ValueError, binascii.Error, UnicodeDecodeError, TypeError) as exc:
                    has_biz_error = status_code >= 400 and bool(
                        str(parsed.get("message") or parsed.get("msg") or "").strip()
                    )
                    if not has_biz_error:
                        last_error = "响应密文解密失败"
                        logger.warning(
                            "p5 API undecryptable payload on %s%s (%s)",
                            base,
                            clean_path,
                            exc,
                        )
                        if idx + 1 < len(candidates):
                            with self._lock:
                                self.active_host = candidates[idx + 1]
                            continue
                        break

            with self._lock:
                self.active_host = base
            return parsed

        raise RuntimeError(f"接口请求失败：{last_error or '全部线路不可用'}")

    # ------------------------------------------------------------------ accounts & prefs
    @staticmethod
    def new_guest_identity() -> str:
        """Generate a 40-char hexadecimal guest oauth_id."""
        return uuid.uuid4().hex + uuid.uuid4().hex[:8]

    def _extract_login_token(self, resp: dict[str, Any]) -> str:
        data = resp.get("data")
        if isinstance(data, dict):
            tok = str(data.get("token") or "").strip()
            if tok:
                return tok
        return str(resp.get("token") or "").strip()

    def _register_and_login(self, oauth_id: str, *, try_login_first: bool = False) -> P5AccountInfo:
        ident = str(oauth_id or "").strip()
        token = ""
        last_msg = ""

        if try_login_first:
            login_resp = self.call_api(
                "/user/login/v2",
                {"oauthId": ident, "password": ""},
                _include_auth=False,
            )
            token = self._extract_login_token(login_resp)
            last_msg = str(login_resp.get("message") or login_resp.get("msg") or "").strip()

        if not token:
            self.call_api(
                "/user/guest/register",
                {
                    "channelCode": "",
                    "inviteCode": "",
                    "platform": "android",
                    "token": "",
                    "oauthId": ident,
                },
                _include_auth=False,
            )
            login_resp = self.call_api(
                "/user/login/v2",
                {"oauthId": ident, "password": ""},
                _include_auth=False,
            )
            token = self._extract_login_token(login_resp)
            last_msg = str(login_resp.get("message") or login_resp.get("msg") or "").strip()

        if not token:
            safe_msg = self._redact_text(last_msg) or "未返回有效凭证"
            raise RuntimeError(f"账号登录失败：{safe_msg}")

        info_resp = self.call_api("/user/userInfo", {}, _auth_token=token)
        info_data = info_resp.get("data") if isinstance(info_resp.get("data"), dict) else {}
        nickname = str(info_data.get("nickname") or "").strip()
        user_id = str(info_data.get("id") if info_data.get("id") is not None else "").strip()
        coin = _safe_int(info_data.get("totalCoin"), 0)

        with self._lock:
            host = self.active_host
            self._current_oauth = ident
            self._token = token
            self._accounts[ident] = {
                "oauth_id": ident,
                "token": token,
                "nickname": nickname,
                "user_id": user_id,
                "coin": coin,
                "host": host,
            }
            self._save_state()

        logger.info("p5 authenticated account=%s coin=%d", mask_oauth_id(ident), coin)
        return P5AccountInfo(
            oauth_id=ident,
            token=token,
            nickname=nickname,
            user_id=user_id,
            coin=coin,
            host=host,
        )

    def _relogin_current(self) -> P5AccountInfo:
        with self._lock:
            ident = self._current_oauth
        if ident and len(ident) >= _MIN_OAUTH_LEN:
            return self._register_and_login(ident, try_login_first=True)
        return self.create_random_guest()

    def ensure_authenticated(self) -> P5AccountInfo:
        """Reuse saved token/account when available, else register a guest identity."""
        with self._lock:
            cur = self._current_oauth
            tok = self._token
            rec = dict(self._accounts[cur]) if cur and cur in self._accounts else None
            host = self.active_host
        if cur and tok:
            if rec is not None:
                return self._record_to_account(cur, rec)
            return P5AccountInfo(oauth_id=cur, token=tok, host=host)
        if cur and len(cur) >= _MIN_OAUTH_LEN:
            return self._register_and_login(cur, try_login_first=True)
        return self.create_random_guest()

    def create_random_guest(self) -> P5AccountInfo:
        """Create and persist a fresh random guest account."""
        ident = self.new_guest_identity()
        return self._register_and_login(ident, try_login_first=False)

    def switch_account(self, oauth_id: str) -> P5AccountInfo:
        """Switch to an existing or new oauth_id (min length 12), refresh info, and save."""
        ident = str(oauth_id or "").strip()
        if len(ident) < _MIN_OAUTH_LEN:
            raise ValueError(f"账号标识长度至少为 {_MIN_OAUTH_LEN} 位")
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in ident):
            raise ValueError("账号标识不能包含空白或控制字符")
        return self._register_and_login(ident, try_login_first=True)

    def remove_saved_account(self, oauth_id: str) -> bool:
        """Remove a saved account from local state; update current account if removed."""
        ident = str(oauth_id or "").strip()
        with self._lock:
            if ident not in self._accounts:
                return False
            del self._accounts[ident]
            if self._current_oauth == ident:
                if self._accounts:
                    next_oid = next(iter(self._accounts))
                    self._current_oauth = next_oid
                    self._token = str(self._accounts[next_oid].get("token") or "")
                else:
                    self._current_oauth = ""
                    self._token = ""
            self._save_state()
            return True

    def list_saved_accounts(self) -> list[P5AccountInfo]:
        """Return all locally persisted accounts."""
        with self._lock:
            return [
                self._record_to_account(oid, rec)
                for oid, rec in self._accounts.items()
            ]

    def refresh_account(self) -> P5AccountInfo:
        """Refresh nickname, user_id, and coin balance via POST /user/userInfo."""
        acct = self.ensure_authenticated()
        resp = self.call_api("/user/userInfo", {})
        if _is_auth_expired_response(resp):
            acct = self._relogin_current()
            resp = self.call_api("/user/userInfo", {})
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        nickname = str(data.get("nickname") or acct.nickname or "").strip()
        user_id = (
            str(data.get("id")).strip()
            if data.get("id") is not None
            else acct.user_id
        )
        coin = (
            _safe_int(data.get("totalCoin"), acct.coin)
            if "totalCoin" in data
            else acct.coin
        )
        with self._lock:
            oid = self._current_oauth or acct.oauth_id
            tok = self._token or acct.token
            host = self.active_host
            self._accounts[oid] = {
                "oauth_id": oid,
                "token": tok,
                "nickname": nickname,
                "user_id": user_id,
                "coin": coin,
                "host": host,
            }
            self._save_state()
        return P5AccountInfo(
            oauth_id=oid,
            token=tok,
            nickname=nickname,
            user_id=user_id,
            coin=coin,
            host=host,
        )

    def set_preferred_host(self, host: str) -> None:
        """Persist preferred API mirror host (validates HTTP(S) / SSRF rules)."""
        raw = str(host or "").strip().rstrip("/")
        if raw:
            validate_vhub_url(raw, allow_loopback_for_tests=self._allow_loopback)
        with self._lock:
            self._preferred_host = raw
            self.active_host = raw if raw else self.hosts[0]
            self._save_state()

    def set_auto_unlock(self, enabled: bool) -> None:
        """Enable or disable automatic coin unlock on stream resolution."""
        with self._lock:
            self._auto_unlock = bool(enabled)
            self._save_state()

    def auto_unlock_enabled(self) -> bool:
        """Return whether automatic coin unlock is enabled."""
        with self._lock:
            return bool(self._auto_unlock)

    # ------------------------------------------------------------------ catalog
    def _call_authed_api(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        self.ensure_authenticated()
        resp = self.call_api(path, body)
        if _is_auth_expired_response(resp):
            self._relogin_current()
            resp = self.call_api(path, body)
        return resp

    def fetch_catalog(
        self,
        *,
        mode: str = "all",
        keyword: str = "",
        page: int = 1,
        page_size: int = 24,
        stop: Any = None,
    ) -> tuple[VhubCatalogPage, int, int]:
        """Fetch one catalog page for mode in ``('all', 'free', 'purchased')``."""
        if _is_stopped(stop):
            raise RuntimeError("已取消")

        norm_mode = str(mode or "all").strip().lower()
        if norm_mode not in {"all", "free", "purchased"}:
            norm_mode = "all"
        pg = max(1, int(page or 1))
        ps = max(1, min(100, int(page_size or 24)))
        kw = str(keyword or "").strip()
        kw_fold = kw.casefold()

        cur_pg = pg
        skipped_pages = 0
        total_pages = 0
        total_count = 0
        has_next = False
        catalog_page = VhubCatalogPage(
            site_key=P5_SITE_KEY,
            items=(),
            page=cur_pg,
            has_next=False,
            categories=P5_CATEGORIES,
        )

        while True:
            if _is_stopped(stop):
                raise RuntimeError("已取消")

            if norm_mode == "purchased":
                resp = self._call_authed_api(
                    "/purchases/myVideo",
                    {"page": cur_pg, "pageSize": ps},
                )
            else:
                req_body: dict[str, Any] = {
                    "page": cur_pg,
                    "pageSize": ps,
                    "deviceType": 1,
                    "oauthType": "android",
                }
                if norm_mode == "free":
                    req_body["isFree"] = 1
                if kw:
                    req_body["title"] = kw
                resp = self._call_authed_api("/video/list", req_body)

            if _is_stopped(stop):
                raise RuntimeError("已取消")

            data = resp.get("data")
            if not _is_success_code(resp.get("code")) and not isinstance(data, (dict, list)):
                msg = self._redact_text(str(resp.get("message") or resp.get("msg") or ""))
                raise RuntimeError(f"片库加载失败：{msg or resp.get('code')}")

            raw_list: list[Any]
            total_pages = 0
            total_count = 0
            if isinstance(data, dict):
                candidates = data.get("list")
                if not isinstance(candidates, list):
                    candidates = data.get("records")
                if not isinstance(candidates, list):
                    candidates = data.get("rows")
                raw_list = candidates if isinstance(candidates, list) else []
                total_pages = _safe_int(data.get("pages"), 0)
                total_count = _safe_int(data.get("total"), 0)
            elif isinstance(data, list):
                raw_list = data
            else:
                raw_list = []

            if total_pages <= 0 and total_count > 0:
                total_pages = (total_count + ps - 1) // ps

            active_base = self.active_host.rstrip("/")
            items: list[VhubVideoItem] = []

            for rec in raw_list:
                if not isinstance(rec, dict):
                    continue
                vid_val = rec.get("id")
                if vid_val is None:
                    vid_val = rec.get("videoId")
                vid = str(vid_val if vid_val is not None else "").strip()
                if not vid:
                    continue

                title = str(rec.get("title") or rec.get("name") or "").strip()
                if norm_mode == "purchased" and kw_fold:
                    if kw_fold not in title.casefold():
                        continue

                cover_raw = str(rec.get("cover") or rec.get("coverUrl") or rec.get("pic") or "").strip()
                cover = normalize_relative_url(cover_raw, active_base) if cover_raw else ""
                dur = _format_duration(rec)

                charge_raw = rec.get("chargeAmount")
                if charge_raw is None:
                    charge_raw = rec.get("charge")
                charge = max(0, _safe_int(charge_raw, 0))
                is_free = _is_truthy_flag(rec.get("isFree"))
                is_purchased = (
                    norm_mode == "purchased"
                    or _is_truthy_flag(rec.get("isPurchased"))
                    or _is_truthy_flag(rec.get("purchased"))
                )
                vlink_raw = str(rec.get("videoLink") or "").strip()
                vlink = normalize_relative_url(vlink_raw, active_base) if vlink_raw else ""
                preview_raw = str(rec.get("previewVideoLink") or "").strip()
                preview = normalize_relative_url(preview_raw, active_base) if preview_raw else ""

                if is_purchased:
                    badge = "已购"
                elif is_free or (charge == 0 and bool(vlink)):
                    badge = "免费"
                elif charge > 0:
                    badge = f"{charge}币"
                elif norm_mode == "free":
                    badge = "免费"
                else:
                    badge = "试看"

                if badge == "试看":
                    continue

                items.append(
                    VhubVideoItem(
                        site_key=P5_SITE_KEY,
                        video_id=vid,
                        title=title,
                        url=f"{active_base}/video/{vid}",
                        cover_url=cover,
                        duration=dur,
                        badge=badge,
                        code=extract_av_code(title),
                        preview_url=preview,
                        cover_headers=(("User-Agent", P5_UA),),
                        direct_play_url=vlink,
                    )
                )

            if total_pages > 0:
                has_next = cur_pg < total_pages
            else:
                has_next = len(raw_list) >= ps

            catalog_page = VhubCatalogPage(
                site_key=P5_SITE_KEY,
                items=tuple(items),
                page=cur_pg,
                has_next=has_next,
                categories=P5_CATEGORIES,
            )
            catalog_page = filter_compliant_catalog_page(catalog_page)

            if (
                len(catalog_page.items) > 0
                or not has_next
                or norm_mode != "all"
                or skipped_pages >= _MAX_EMPTY_TRIAL_SKIP_PAGES
            ):
                break
            cur_pg += 1
            skipped_pages += 1

        if total_pages <= 0:
            total_pages = cur_pg + (1 if has_next else 0)

        eff_pages = max(1, total_pages)
        eff_total = (
            len(catalog_page.items)
            if (norm_mode == "purchased" and kw_fold and eff_pages <= 1)
            else max(len(catalog_page.items), total_count)
        )
        return catalog_page, eff_pages, eff_total

    # ------------------------------------------------------------------ stream resolution
    def _fetch_detail(self, vid_param: int | str, *, stop: Any = None) -> dict[str, Any]:
        if _is_stopped(stop):
            raise RuntimeError("已取消")
        resp = self._call_authed_api("/video/detail/v2", {"id": vid_param})
        detail = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if not detail or not str(detail.get("videoLink") or "").strip():
            if _is_stopped(stop):
                raise RuntimeError("已取消")
            resp2 = self._call_authed_api("/video/detail", {"id": vid_param})
            detail2 = resp2.get("data") if isinstance(resp2.get("data"), dict) else {}
            if detail2:
                if not detail:
                    detail = detail2
                else:
                    merged = dict(detail)
                    for k, v in detail2.items():
                        if v not in (None, ""):
                            merged[k] = v
                    detail = merged
        return detail

    def _find_in_purchased(self, video_id: str, *, max_pages: int = 5, stop: Any = None) -> dict[str, Any] | None:
        target = str(video_id).strip()
        for pg in range(1, max_pages + 1):
            if _is_stopped(stop):
                raise RuntimeError("已取消")
            resp = self._call_authed_api("/purchases/myVideo", {"page": pg, "pageSize": 50})
            data = resp.get("data")
            if isinstance(data, dict):
                arr = data.get("list")
                if not isinstance(arr, list):
                    arr = data.get("records")
                pages = _safe_int(data.get("pages"), 0)
            elif isinstance(data, list):
                arr = data
                pages = 1
            else:
                arr = []
                pages = 1
            if not isinstance(arr, list) or not arr:
                break
            for rec in arr:
                if not isinstance(rec, dict):
                    continue
                rid = str(rec.get("id") if rec.get("id") is not None else rec.get("videoId") or "").strip()
                if rid == target and str(rec.get("videoLink") or "").strip():
                    return rec
            if pages > 0 and pg >= pages:
                break
            if len(arr) < 50:
                break
        return None

    def _validate_stream_url(self, raw_url: str) -> str:
        norm = normalize_relative_url(raw_url, self.active_host)
        return validate_vhub_url(norm, allow_loopback_for_tests=self._allow_loopback)

    def resolve_stream(
        self,
        video_id: str,
        *,
        allow_auto_unlock: bool | None = None,
        stop: Any = None,
    ) -> tuple[VhubStreamResult, str]:
        """Resolve online HLS stream URL with full -> purchased -> unlocked -> preview fallback."""
        if _is_stopped(stop):
            raise RuntimeError("已取消")

        vid_str = str(video_id or "").strip()
        if not vid_str:
            raise ValueError("视频 ID 不能为空")
        vid_param: int | str = int(vid_str) if vid_str.isdigit() else vid_str

        detail = self._fetch_detail(vid_param, stop=stop)
        title = str(detail.get("title") or detail.get("name") or "").strip()
        charge_raw = detail.get("chargeAmount")
        if charge_raw is None:
            charge_raw = detail.get("charge")
        charge = max(0, _safe_int(charge_raw, 0))

        raw_vlink = str(detail.get("videoLink") or "").strip()
        raw_preview = str(detail.get("previewVideoLink") or "").strip()

        # Priority 1: full videoLink directly on detail
        if raw_vlink:
            safe_url = self._validate_stream_url(raw_vlink)
            safe_preview = self._validate_stream_url(raw_preview) if raw_preview else ""
            cands = (VhubStreamCandidate(url=safe_url, label="完整正片", quality="HD", is_hls=True),)
            return (
                VhubStreamResult(
                    url=safe_url,
                    headers={"User-Agent": P5_UA},
                    is_hls=True,
                    preview_url=safe_preview,
                    candidates=cands,
                    title=title,
                    code=extract_av_code(title),
                ),
                "full",
            )

        # Priority 2: already in /purchases/myVideo
        purchased_rec = self._find_in_purchased(vid_str, stop=stop)
        if purchased_rec is not None:
            safe_url = self._validate_stream_url(str(purchased_rec.get("videoLink") or ""))
            safe_preview = self._validate_stream_url(raw_preview) if raw_preview else ""
            eff_title = title or str(purchased_rec.get("title") or "").strip()
            cands = (VhubStreamCandidate(url=safe_url, label="已购完整版", quality="HD", is_hls=True),)
            return (
                VhubStreamResult(
                    url=safe_url,
                    headers={"User-Agent": P5_UA},
                    is_hls=True,
                    preview_url=safe_preview,
                    candidates=cands,
                    title=eff_title,
                    code=extract_av_code(eff_title),
                ),
                "purchased",
            )

        # Priority 3: optional auto-unlock when balance covers charge
        eff_auto_unlock = (
            self.auto_unlock_enabled()
            if allow_auto_unlock is None
            else bool(allow_auto_unlock)
        )
        if eff_auto_unlock and charge > 0:
            if _is_stopped(stop):
                raise RuntimeError("已取消")
            acct = self.refresh_account()
            if acct.coin >= charge:
                p_resp = self._call_authed_api("/purchases/purchase", {"id": vid_param, "type": 0})
                p_code = p_resp.get("code")
                p_msg = str(p_resp.get("message") or p_resp.get("msg") or "")
                bought_ok = _is_success_code(p_code) or (
                    str(p_code).strip() == "500" and "已购买" in p_msg
                )
                if bought_ok:
                    self.refresh_account()
                    detail2 = self._fetch_detail(vid_param, stop=stop)
                    unlocked_raw = str(detail2.get("videoLink") or "").strip()
                    if not unlocked_raw:
                        rec2 = self._find_in_purchased(vid_str, stop=stop)
                        if rec2 is not None:
                            unlocked_raw = str(rec2.get("videoLink") or "").strip()
                    if unlocked_raw:
                        safe_url = self._validate_stream_url(unlocked_raw)
                        safe_preview = self._validate_stream_url(raw_preview) if raw_preview else ""
                        eff_title = str(detail2.get("title") or title).strip()
                        cands = (
                            VhubStreamCandidate(
                                url=safe_url,
                                label="已解锁完整版",
                                quality="HD",
                                is_hls=True,
                            ),
                        )
                        return (
                            VhubStreamResult(
                                url=safe_url,
                                headers={"User-Agent": P5_UA},
                                is_hls=True,
                                preview_url=safe_preview,
                                candidates=cands,
                                title=eff_title,
                                code=extract_av_code(eff_title),
                            ),
                            "unlocked",
                        )

        # Priority 4: previewVideoLink fallback
        if raw_preview:
            safe_preview = self._validate_stream_url(raw_preview)
            return (
                VhubStreamResult(
                    url=safe_preview,
                    headers={"User-Agent": P5_UA},
                    is_hls=True,
                    preview_url=safe_preview,
                    candidates=(
                        VhubStreamCandidate(
                            url=safe_preview,
                            label="试看片段",
                            quality="HD",
                            is_hls=True,
                        ),
                    ),
                    title=title,
                    code=extract_av_code(title),
                ),
                "preview",
            )

        # Priority 5: no playable URL
        raise RuntimeError("当前条目暂无可用在线流地址")

    # ------------------------------------------------------------------ cover download
    def fetch_cover(self, cover_url: str, *, stop: Any = None) -> bytes:
        """Download up to 4 MB cover bytes with strict SSRF checks and XOR unmasking."""
        if _is_stopped(stop):
            raise RuntimeError("已取消")

        current_url = validate_vhub_url(cover_url, allow_loopback_for_tests=self._allow_loopback)
        headers = {
            "User-Agent": P5_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }
        sess = self._get_http_session()
        ca_bundle = certifi.where()

        raw = b""
        for _hop in range(_MAX_COVER_REDIRECTS + 1):
            if _is_stopped(stop):
                raise RuntimeError("已取消")
            req_kwargs: dict[str, Any] = {
                "headers": headers,
                "timeout": self._timeout,
                "verify": ca_bundle,
                "stream": True,
                "allow_redirects": False,
            }
            if self._session is None:
                req_kwargs["proxies"] = self._request_proxies(current_url)

            resp = sess.get(current_url, **req_kwargs)
            try:
                status_code = int(getattr(resp, "status_code", 200) or 200)
                if status_code in (301, 302, 303, 307, 308):
                    loc = str(resp.headers.get("Location") or "").strip()
                    if not loc:
                        raise RuntimeError(f"封面重定向缺少目标地址（HTTP {status_code}）")
                    next_url = urljoin(current_url, loc)
                    current_url = validate_vhub_url(
                        next_url,
                        allow_loopback_for_tests=self._allow_loopback,
                    )
                    continue

                if status_code >= 400:
                    raise RuntimeError(f"封面下载失败：HTTP {status_code}")

                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(64 * 1024):
                    if _is_stopped(stop):
                        raise RuntimeError("已取消")
                    if not chunk:
                        continue
                    remaining = _MAX_COVER_BYTES - total
                    if remaining <= 0:
                        break
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        total += remaining
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                raw = b"".join(chunks)
                break
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()
        else:
            raise RuntimeError("封面重定向次数过多")

        if self._cover_unmask_fn is not None:
            unmasked = bytes(self._cover_unmask_fn(raw))
        else:
            from .vhub_p5_mask import unmask_p5_cover_bytes

            unmasked = bytes(unmask_p5_cover_bytes(raw))

        if not _is_valid_image_bytes(unmasked):
            raise ValueError("封面数据不是有效的图片格式")
        return unmasked


P5Client = P5VodClient

__all__ = [
    "DEFAULT_P5_HOSTS",
    "IV_DEFAULT",
    "KEY_DEFAULT",
    "P5AccountInfo",
    "P5VodClient",
    "P5_CATEGORIES",
    "P5_SITE_KEY",
    "P5_STATE_FILENAME",
    "P5_UA",
    "mask_oauth_id",
    "p5_decrypt_payload",
    "p5_encrypt_payload",
]
