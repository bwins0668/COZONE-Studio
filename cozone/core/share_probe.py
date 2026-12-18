"""Cross-engine read-only share probing, TTL negative cache, and self-healing verification."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
import ipaddress
import json
from pathlib import Path
import re
import socket
import threading
import time
from typing import Callable, Iterable
from urllib.parse import urljoin, urlsplit

import requests

from . import durable
from ..core.errors import RateLimitedError
from ..engines.netdisk import (
    NetdiskHttp,
    NetdiskPasswordRequired,
    NetdiskVerifyRequired,
    PermanentError,
    pwd_from_query,
)
from .netdisk_search_models import (
    VALIDITY_CHALLENGE,
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    LocalNetdiskCapability,
    NetdiskHit,
    extract_formats_and_category,
    format_size_compact,
    normalize_platform,
)

MAX_CACHE_ENTRIES = 4000
VALID_TTL_SECONDS = 1800.0
EXPIRED_TTL_SECONDS = 86400.0
CHALLENGE_TTL_SECONDS = 600.0

_ENGINE_PROBE_PLATFORMS: frozenset[str] = frozenset(
    {
        "baidu", "quark", "uc", "aliyun", "pan123", "xunlei", "lanzou", "ctfile",
        "cloud189", "cloud139", "pikpak", "gofile", "pixeldrain", "mediafire", "gdrive",
    }
)

_STATIC_HTML_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

EXPIRED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"来晚[了啦][，,]?\s*(?:你来晚[了啦][，,]?\s*)?(?:该)?分享(?:文件)?已被?取消"
        r"|该分享已(?:失效|过期|取消)|分享链接已失效|分享的文件已经被取消|分享已取消"
        r"|该文件已被取消分享|已被取消或不存在",
        re.I,
    ),
    re.compile(
        r"啊哦[，,]?\s*你所访问的页面不存在|文件取消分享了|文件不存在或已删除"
        r"|此链接分享内容可能因为涉及侵权|此链接已失效|链接已过期|已被删除或取消分享",
        re.I,
    ),
    re.compile(
        r"分享链接不存在|提取的文件不存在|资源不存在|share[_\s-]*nofound|share[_\s-]*(?:expired|cancelled?)"
        r"|not[_\s]+found|already\s+expired"
        r"|has\s+been\s+deleted|was\s+deleted|file[_\s-]+deleted|share[_\s-]*deleted"
        r"|\"(?:is_)?deleted\"\s*:\s*(?:true|1)(?![0-9])",
        re.I,
    ),
)

CHALLENGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"captcha|cloudflare|turnstile|hcaptcha|recaptcha|人机验证|安全验证|滑动验证|拖动下方滑块", re.I),
)

_AD_FILENAME_RE = re.compile(
    r"(?:公众号|加群|微信群|qq群|防走丢|解压密码看|关注|推广|营销|引流|二维码|扫码|教程链接|先看这里|必看说明)",
    re.I,
)
_IMAGE_OR_TXT_EXTS: frozenset[str] = frozenset({"txt", "png", "jpg", "jpeg", "gif", "webp", "bmp", "url", "lnk", "html", "htm"})
_PWD_CANDIDATE_RE = re.compile(
    r"(?:提取码|访问码|密码|口令|pwd|code)\s*[:：=]?\s*([A-Za-z0-9]{4,8})",
    re.I,
)


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None:
            return True
    return bool(
        (not ip.is_global)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_private_host(url: str, *, resolve_dns: bool = True) -> bool:
    sp = urlsplit(url)
    if sp.scheme and sp.scheme.lower() not in ("http", "https"):
        return True
    host = (sp.hostname or "").strip().lower()
    if not host:
        return True
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".localhost")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return _is_non_public_ip(ip)
    except ValueError:
        pass
    if not resolve_dns:
        return False
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        try:
            if _is_non_public_ip(ipaddress.ip_address(addr)):
                return True
        except ValueError:
            return True
    return False


_MAX_PLATFORM_SEMAPHORES = 64
_SEMAPHORE_LOCK = threading.Lock()
_PLATFORM_SEMAPHORES: OrderedDict[str, threading.Semaphore] = OrderedDict()


def _platform_semaphore(platform: str) -> threading.Semaphore:
    with _SEMAPHORE_LOCK:
        sem = _PLATFORM_SEMAPHORES.get(platform)
        if sem is not None:
            _PLATFORM_SEMAPHORES.move_to_end(platform)
            return sem
        sem = threading.Semaphore(2)
        _PLATFORM_SEMAPHORES[platform] = sem
        while len(_PLATFORM_SEMAPHORES) > _MAX_PLATFORM_SEMAPHORES:
            _PLATFORM_SEMAPHORES.popitem(last=False)
        return sem


@dataclass(frozen=True)
class ShareProbeResult:
    key: str
    url: str
    platform: str
    validity: str = VALIDITY_UNKNOWN
    reason: str = ""
    size_bytes: int | None = None
    formats: tuple[str, ...] = ()
    category: str = ""
    title: str = ""
    password: str = ""
    file_count: int = 0
    needs_password: bool = False
    suspected_ad: bool = False
    verified_at: float = 0.0
    from_cache: bool = False

    def apply_to_hit(self, hit: NetdiskHit) -> NetdiskHit:
        """Return a copy of *hit* enriched with verified status, real file size/formats, and recovered code."""
        updates: dict = {
            "validity": self.validity,
            "validity_reason": self.reason[:128],
            "verified_at": self.verified_at or hit.verified_at,
        }
        if self.size_bytes is not None and self.size_bytes > 0:
            if hit.size_bytes is None or abs(self.size_bytes - hit.size_bytes) > 1024:
                updates["size_bytes"] = self.size_bytes
                updates["size_text"] = format_size_compact(self.size_bytes)
        if self.formats:
            merged_fmts = tuple(dict.fromkeys((*self.formats, *hit.formats)))[:6]
            updates["formats"] = merged_fmts
        if self.category and not hit.category:
            updates["category"] = self.category
        if self.title and self.title not in ("百度网盘分享", "阿里云盘分享", "123 云盘分享") and (
            not hit.title or hit.title == hit.url or len(hit.title) < 8
        ):
            updates["title"] = self.title[:512]
        if self.password and self.password != hit.password:
            updates["password"] = self.password[:32]
        if self.suspected_ad:
            updates["availability_tier"] = "L4"
            if not updates["validity_reason"]:
                updates["validity_reason"] = "疑似引流/空壳广告文件"
        return replace(hit, **updates)


class ShareProbeCache:
    """Thread-safe JSON TTL cache storing share probe verdicts & metadata in app_dir()."""

    def __init__(self, directory: Path | None = None):
        if directory is None:
            from .settings import app_dir

            directory = app_dir()
        self._dir = Path(directory)
        self._path = self._dir / "share_probe_cache.json"
        self._lock = threading.RLock()
        self._entries: dict[str, dict] | None = None

    def _load(self) -> dict[str, dict]:
        if self._entries is not None:
            return self._entries
        try:
            if self._path.exists():
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
                    self._entries = dict(raw["entries"])
                    return self._entries
        except Exception:
            pass
        self._entries = {}
        return self._entries

    def _save(self, entries: dict[str, dict]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        if len(entries) > MAX_CACHE_ENTRIES:
            ordered = sorted(entries.items(), key=lambda kv: float((kv[1] or {}).get("verified_at") or 0.0), reverse=True)
            entries = dict(ordered[:MAX_CACHE_ENTRIES])
            self._entries = entries
        durable.atomic_write_text(self._path, json.dumps({"schema": 1, "entries": entries}, ensure_ascii=False))

    def get(self, key: str, *, now: float | None = None) -> ShareProbeResult | None:
        if not key:
            return None
        cur = float(now) if now is not None else time.time()
        with self._lock:
            entries = self._load()
            rec = entries.get(key)
            if not isinstance(rec, dict):
                return None
            exp = float(rec.get("expires_at") or 0.0)
            if cur >= exp:
                entries.pop(key, None)
                return None
            return ShareProbeResult(
                key=key,
                url=str(rec.get("url") or ""),
                platform=str(rec.get("platform") or ""),
                validity=str(rec.get("validity") or VALIDITY_UNKNOWN),
                reason=str(rec.get("reason") or ""),
                size_bytes=rec.get("size_bytes") if isinstance(rec.get("size_bytes"), int) else None,
                formats=tuple(rec.get("formats") or ()),
                category=str(rec.get("category") or ""),
                title=str(rec.get("title") or ""),
                password=str(rec.get("password") or ""),
                file_count=int(rec.get("file_count") or 0),
                needs_password=bool(rec.get("needs_password", False)),
                suspected_ad=bool(rec.get("suspected_ad", False)),
                verified_at=float(rec.get("verified_at") or 0.0),
                from_cache=True,
            )

    def put(self, res: ShareProbeResult, *, now: float | None = None) -> None:
        if not res.key or res.validity == VALIDITY_UNKNOWN:
            return
        cur = float(now) if now is not None else time.time()
        ttl = (
            EXPIRED_TTL_SECONDS
            if res.validity == VALIDITY_EXPIRED
            else (CHALLENGE_TTL_SECONDS if res.validity == VALIDITY_CHALLENGE else VALID_TTL_SECONDS)
        )
        with self._lock:
            entries = self._load()
            entries[res.key] = {
                "url": res.url,
                "platform": res.platform,
                "validity": res.validity,
                "reason": res.reason,
                "size_bytes": res.size_bytes,
                "formats": list(res.formats),
                "category": res.category,
                "title": res.title,
                "password": res.password,
                "file_count": res.file_count,
                "needs_password": res.needs_password,
                "suspected_ad": res.suspected_ad,
                "verified_at": res.verified_at or cur,
                "expires_at": cur + ttl,
            }
            try:
                self._save(entries)
            except Exception:
                pass


def generate_password_candidates(hit: NetdiskHit) -> tuple[str, ...]:
    """Generate <= 3 plausible access-code candidates from query/title/fuzzy OCR variants."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(cand: str) -> None:
        c = (cand or "").strip()
        if not c or c in seen or len(c) < 3 or len(c) > 12:
            return
        seen.add(c)
        ordered.append(c)

    if hit.password:
        _add(hit.password)
    qpwd = pwd_from_query(hit.url)
    if qpwd:
        _add(qpwd)
    for m in _PWD_CANDIDATE_RE.finditer(f"{hit.title} {hit.channel}"):
        _add(m.group(1))
    # Common 0/O and 1/l OCR confusions on primary candidate
    if hit.password:
        swapped = (
            hit.password.replace("O", "0").replace("l", "1").replace("I", "1")
            if any(ch in hit.password for ch in "OlI")
            else hit.password.replace("0", "o").replace("1", "l")
        )
        _add(swapped)
    return tuple(ordered[:3])


def _assess_ad_shell(files: list) -> bool:
    """Detect shares containing only tiny promo/QR/txt lures and zero real content."""
    if not files:
        return False
    non_dirs = [f for f in files if not getattr(f, "is_dir", False)]
    if not non_dirs or any(getattr(f, "is_dir", False) for f in files):
        return False
    total = sum(max(0, int(getattr(f, "size", 0) or 0)) for f in non_dirs)
    if total >= 64 * 1024:
        return False
    ad_hits = 0
    for f in non_dirs:
        name = str(getattr(f, "name", "") or "").strip()
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext in _IMAGE_OR_TXT_EXTS and (_AD_FILENAME_RE.search(name) or total < 10 * 1024):
            ad_hits += 1
    return ad_hits == len(non_dirs)


def _inspect_static_html(url: str, plat: str, *, proxy: str | None, timeout: float, fetcher: Callable | None) -> tuple[str, str]:
    """Read-only HTTP check honoring private-IP refusal & Accept-Encoding: identity."""
    if _is_private_host(url, resolve_dns=(fetcher is None)):
        return VALIDITY_UNKNOWN, "内网地址跳过外部探测"
    if fetcher is not None:
        try:
            status, text, _ = fetcher(url, method="GET", proxy=proxy, timeout=timeout, allow_private=False)
        except ValueError:
            return VALIDITY_UNKNOWN, "非法或受限地址"
        except Exception as exc:
            return VALIDITY_UNKNOWN, str(exc)[:96]
    else:
        proxies = {"http": proxy, "https": proxy} if proxy else None
        status = 0
        text = ""
        try:
            with requests.Session() as s:
                s.trust_env = False
                cur_url = url
                for hop in range(6):
                    if _is_private_host(cur_url):
                        return VALIDITY_UNKNOWN, "内网地址跳过外部探测"
                    resp = s.get(
                        cur_url,
                        headers={
                            "User-Agent": _STATIC_HTML_UA,
                            "Accept-Encoding": "identity",
                            "Accept-Language": "zh-CN,zh;q=0.9",
                        },
                        proxies=proxies,
                        timeout=(min(5.0, timeout), timeout),
                        stream=True,
                        allow_redirects=False,
                    )
                    try:
                        status = int(resp.status_code)
                        loc = resp.headers.get("Location") or ""
                        if status in (301, 302, 303, 307, 308) and loc:
                            if hop >= 5:
                                return VALIDITY_UNKNOWN, "重定向次数过多"
                            nxt = urljoin(cur_url, loc.strip())
                            sp_nxt = urlsplit(nxt)
                            if sp_nxt.scheme.lower() not in ("http", "https") or _is_private_host(nxt):
                                return VALIDITY_UNKNOWN, "重定向指向受限或内网地址"
                            cur_url = nxt
                            continue
                        chunks: list[bytes] = []
                        total = 0
                        for chunk in resp.iter_content(chunk_size=16384):
                            if not chunk:
                                continue
                            total += len(chunk)
                            chunks.append(chunk[: max(0, 65536 - (total - len(chunk)))])
                            if total >= 65536:
                                break
                        raw = b"".join(chunks)
                        enc = resp.encoding or resp.apparent_encoding or "utf-8"
                        text = raw.decode(enc, errors="replace")
                        break
                    finally:
                        resp.close()
        except Exception as exc:
            return VALIDITY_UNKNOWN, str(exc)[:96]

    snippet = (text or "")[:16000]
    if status >= 500:
        return VALIDITY_UNKNOWN, f"HTTP {status} 服务端暂时异常"
    if status in (404, 410):
        return VALIDITY_EXPIRED, f"HTTP {status} 分享不存在"
    if status in (403, 429):
        return VALIDITY_CHALLENGE, f"HTTP {status} 访问受限或需验证"
    if any(p.search(snippet) for p in EXPIRED_PATTERNS):
        return VALIDITY_EXPIRED, "分享页面显示已失效或已被取消"
    if any(p.search(snippet) for p in CHALLENGE_PATTERNS):
        return VALIDITY_CHALLENGE, "页面触发人机/安全验证"
    if 200 <= status < 400 and plat in ("lanzou", "ctfile"):
        return VALIDITY_VALID, "直连分享页可达"
    return VALIDITY_UNKNOWN, ""


def _summarize_files(files: list, share_title: str) -> tuple[int | None, tuple[str, ...], str, bool]:
    total_b = sum(max(0, int(getattr(f, "size", 0) or 0)) for f in files if not getattr(f, "is_dir", False))
    exts: list[str] = []
    seen_e: set[str] = set()
    cat = ""
    for f in files[:80]:
        if getattr(f, "is_dir", False):
            continue
        nm = str(getattr(f, "name", "") or "")
        f_fmts, f_cat = extract_formats_and_category(nm)
        for e in f_fmts:
            if e not in seen_e:
                seen_e.add(e)
                exts.append(e)
        if not cat and f_cat:
            cat = f_cat
    if not exts and share_title:
        f_fmts, f_cat = extract_formats_and_category(share_title)
        exts.extend(f_fmts)
        cat = cat or f_cat
    ad_shell = _assess_ad_shell(files)
    return (total_b if total_b > 0 else None), tuple(exts[:6]), cat, ad_shell


def probe_netdisk_hit(
    hit: NetdiskHit,
    *,
    proxy: str | None = None,
    timeout: float = 8.0,
    fetcher: Callable | None = None,
    cache: ShareProbeCache | None = None,
    cookie_spec=None,
    stop=None,
    resolver_factory: Callable | None = None,
    enable_engine_probe: bool = True,
) -> ShareProbeResult:
    """Verify live share status across all 8 netdisks (with TTL cache, CAPTCHA respect & P4 code retry)."""
    from .router import unwrap_share_url

    url = unwrap_share_url(hit.url)
    plat = hit.platform or normalize_platform("", url)
    now = time.time()

    if not url or plat == "bt" or _is_private_host(url, resolve_dns=False):
        return ShareProbeResult(key=hit.key, url=url, platform=plat, validity=VALIDITY_UNKNOWN, verified_at=now)

    if cache is not None:
        cached = cache.get(hit.key, now=now)
        if cached is not None:
            return cached

    def _finish(res: ShareProbeResult) -> ShareProbeResult:
        if cache is not None:
            cache.put(res, now=now)
        return res

    # When a custom test fetcher is passed (or engine probe disabled), honor static HTML probe exclusively
    if fetcher is not None or not enable_engine_probe or plat not in _ENGINE_PROBE_PLATFORMS:
        val, reason = _inspect_static_html(url, plat, proxy=proxy, timeout=timeout, fetcher=fetcher)
        return _finish(
            ShareProbeResult(
                key=hit.key,
                url=url,
                platform=plat,
                validity=val,
                reason=reason,
                verified_at=now,
            )
        )

    sem = _platform_semaphore(plat)
    with sem:
        if stop is not None and (stop() if callable(stop) else stop.is_set()):
            return ShareProbeResult(key=hit.key, url=url, platform=plat, validity=VALIDITY_UNKNOWN, verified_at=now)

        # Baidu: fast lightweight share HTML check catches "来晚啦，该分享已被取消" reliably even without pwd
        if plat == "baidu":
            html_val, html_reason = _inspect_static_html(url, plat, proxy=proxy, timeout=timeout, fetcher=None)
            if html_val in (VALIDITY_EXPIRED, VALIDITY_CHALLENGE):
                return _finish(
                    ShareProbeResult(
                        key=hit.key,
                        url=url,
                        platform=plat,
                        validity=html_val,
                        reason=html_reason,
                        verified_at=now,
                    )
                )

        from .netdisk_preview import _make_resolver, apply_cookie_spec

        sess = requests.Session()
        resolver = None
        try:
            sess.trust_env = False
            if proxy:
                sess.proxies = {"http": proxy, "https": proxy}
            if cookie_spec:
                apply_cookie_spec(sess, cookie_spec)

            def _check():
                if stop is not None and (stop() if callable(stop) else stop.is_set()):
                    raise RuntimeError("已取消分享探活")

            http = NetdiskHttp(sess, check=_check, timeout=timeout)
            resolver = resolver_factory(plat, url, http) if callable(resolver_factory) else _make_resolver(plat, url, http)
            candidates = generate_password_candidates(hit)
            attempts = list(candidates) if candidates else [""]
            # Avoid wasting more than 3 code attempts (account safety & speed)
            attempts = attempts[:3]

            last_pwd_err = ""
            for pwd in attempts:
                _check()
                try:
                    share = resolver.open_session(url, pwd)
                    files = resolver.list(share, str(getattr(share, "root_id", "") or ""))
                    # One bounded shallow descent into up to 2 root folders so folder shares expose real file sizes/formats
                    non_dirs = [f for f in files if not getattr(f, "is_dir", False)]
                    dirs = [f for f in files if getattr(f, "is_dir", False)]
                    inspect_files = list(files)
                    if not non_dirs and dirs:
                        for sub in dirs[:2]:
                            _check()
                            try:
                                inspect_files.extend(resolver.list(share, str(getattr(sub, "fid", "") or ""))[:40])
                            except Exception:
                                pass
                    total_b, fmts, cat, ad_shell = _summarize_files(inspect_files, str(getattr(share, "title", "") or ""))
                    if not files and not getattr(share, "title", ""):
                        return _finish(
                            ShareProbeResult(
                                key=hit.key,
                                url=url,
                                platform=plat,
                                validity=VALIDITY_EXPIRED,
                                reason="分享目录为空且未返回有效文件",
                                verified_at=now,
                            )
                        )
                    healed_pwd = bool(pwd and hit.password and pwd != hit.password) or bool(pwd and not hit.password and not pwd_from_query(url))
                    if ad_shell:
                        reason = "疑似引流/空壳广告文件"
                    elif healed_pwd:
                        reason = f"已自动纠偏提取码({pwd}) · 在线可访问（共 {len(files)} 项）"
                    else:
                        reason = f"在线可访问（共 {len(files)} 项）"
                    return _finish(
                        ShareProbeResult(
                            key=hit.key,
                            url=url,
                            platform=plat,
                            validity=VALIDITY_VALID,
                            reason=reason,
                            size_bytes=total_b,
                            formats=fmts,
                            category=cat,
                            title=str(getattr(share, "title", "") or ""),
                            password=pwd or hit.password,
                            file_count=len(files),
                            suspected_ad=ad_shell,
                            verified_at=now,
                        )
                    )
                except NetdiskPasswordRequired as exc:
                    last_pwd_err = str(exc) or "需要提取码或提取码错误"
                    continue
                except NetdiskVerifyRequired as exc:
                    return _finish(
                        ShareProbeResult(
                            key=hit.key,
                            url=url,
                            platform=plat,
                            validity=VALIDITY_CHALLENGE,
                            reason=str(exc)[:120] or "需要人机验证",
                            verified_at=now,
                        )
                    )
                except RateLimitedError as exc:
                    return _finish(
                        ShareProbeResult(
                            key=hit.key,
                            url=url,
                            platform=plat,
                            validity=VALIDITY_CHALLENGE,
                            reason=str(exc)[:120] or "请求过于频繁，暂停探活",
                            verified_at=now,
                        )
                    )
                except PermanentError as exc:
                    msg = str(exc) or "分享已取消或不存在"
                    is_dead = any(
                        tok in msg.lower()
                        for tok in (
                            "取消", "失效", "过期", "不存在", "删除", "违规",
                            "expired", "cancel", "not_found", "not exist", "404",
                        )
                    )
                    return _finish(
                        ShareProbeResult(
                            key=hit.key,
                            url=url,
                            platform=plat,
                            validity=VALIDITY_EXPIRED if is_dead else VALIDITY_UNKNOWN,
                            reason=msg[:120],
                            verified_at=now,
                        )
                    )
                except Exception as exc:
                    msg = str(exc) or ""
                    low = msg.lower()
                    if any(tok in low for tok in ("人机验证", "滑块", "captcha", "verify", "403", "频繁")):
                        return _finish(
                            ShareProbeResult(
                                key=hit.key,
                                url=url,
                                platform=plat,
                                validity=VALIDITY_CHALLENGE,
                                reason=msg[:120],
                                verified_at=now,
                            )
                        )
                    if any(tok in low for tok in ("取消", "失效", "不存在", "expired", "not_found", "cancel", "errno=105", "errno=116", "errno=117")):
                        return _finish(
                            ShareProbeResult(
                                key=hit.key,
                                url=url,
                                platform=plat,
                                validity=VALIDITY_EXPIRED,
                                reason=msg[:120],
                                verified_at=now,
                            )
                        )
                    return ShareProbeResult(
                        key=hit.key,
                        url=url,
                        platform=plat,
                        validity=VALIDITY_UNKNOWN,
                        reason=msg[:120],
                        verified_at=now,
                    )

            if last_pwd_err:
                return ShareProbeResult(
                    key=hit.key,
                    url=url,
                    platform=plat,
                    validity=VALIDITY_UNKNOWN,
                    reason="需要提取码或候选提取码未匹配",
                    needs_password=True,
                    verified_at=now,
                )
        finally:
            close_fn = getattr(resolver, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            sess.close()
    return ShareProbeResult(key=hit.key, url=url, platform=plat, validity=VALIDITY_UNKNOWN, verified_at=now)


def probe_netdisk_batch(
    hits: Iterable[NetdiskHit],
    *,
    proxy: str | None = None,
    timeout: float = 8.0,
    max_workers: int = 4,
    cache: ShareProbeCache | None = None,
    cookie_spec=None,
    stop=None,
    fetcher: Callable | None = None,
    resolver_factory: Callable | None = None,
    enable_engine_probe: bool = True,
    on_result: Callable[[ShareProbeResult], None] | None = None,
) -> dict[str, ShareProbeResult]:
    """Verify a bounded batch of NetdiskHits concurrently while respecting per-domain rate limits."""
    items = [h for h in hits if h.url and h.platform != "bt"]
    if not items:
        return {}
    results: dict[str, ShareProbeResult] = {}
    workers = max(1, min(6, int(max_workers), len(items)))
    pool = ThreadPoolExecutor(max_workers=workers)
    stopped = False
    futs: dict = {}
    try:
        futs = {
            pool.submit(
                probe_netdisk_hit,
                hit,
                proxy=proxy,
                timeout=timeout,
                fetcher=fetcher,
                cache=cache,
                cookie_spec=cookie_spec,
                stop=stop,
                resolver_factory=resolver_factory,
                enable_engine_probe=enable_engine_probe,
            ): hit
            for hit in items
        }
        for fut in as_completed(futs):
            if stop is not None and (stop() if callable(stop) else stop.is_set()):
                stopped = True
                break
            hit = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = ShareProbeResult(
                    key=hit.key,
                    url=hit.url,
                    platform=hit.platform,
                    validity=VALIDITY_UNKNOWN,
                    reason=str(exc)[:96],
                    verified_at=time.time(),
                )
            results[hit.key] = res
            if on_result is not None:
                try:
                    on_result(res)
                except Exception:
                    pass
    finally:
        if stopped:
            for fut in futs:
                fut.cancel()
        pool.shutdown(wait=not stopped, cancel_futures=True)
    return results


_BAIDU_QUOTA_CACHE: dict[str, object] = {"free": None, "ts": 0.0}


def detect_local_capability(settings_obj=None, *, query_baidu_quota: bool = False) -> LocalNetdiskCapability:
    """Inspect local netdisk login cookies (and cached Baidu cloud quota) without blocking if offline."""
    s = settings_obj
    if s is None:
        try:
            from .settings import Settings

            s = Settings.load()
        except Exception:
            s = None
    logged: set[str] = set()
    if s is not None:
        from . import cookies as _ck

        for plat in ("baidu", "quark", "uc", "aliyun", "pan123", "xunlei"):
            try:
                mode = getattr(s.cookie_choice(plat), "mode", "") if hasattr(s, "cookie_choice") else ""
                if s.cookie_spec(plat) or (mode != "none" and _ck.has_token_login(plat)):
                    logged.add(plat)
            except Exception:
                pass
    baidu_free = _BAIDU_QUOTA_CACHE.get("free") if isinstance(_BAIDU_QUOTA_CACHE.get("free"), int) else None
    now = time.time()
    if query_baidu_quota and "baidu" in logged and (now - float(_BAIDU_QUOTA_CACHE.get("ts") or 0.0)) > 600.0:
        try:
            from ..engines.baidu import BaiduResolver
            from .netdisk_preview import apply_cookie_spec

            sess = requests.Session()
            try:
                sess.trust_env = False
                apply_cookie_spec(sess, s.cookie_spec("baidu"))
                total, used = BaiduResolver(NetdiskHttp(sess, check=lambda: None, timeout=4.0)).query_quota()
            finally:
                sess.close()
            if total > 0:
                baidu_free = max(0, int(total) - int(used))
                _BAIDU_QUOTA_CACHE["free"] = baidu_free
                _BAIDU_QUOTA_CACHE["ts"] = now
        except Exception:
            pass
    return LocalNetdiskCapability(logged_in_platforms=frozenset(logged), baidu_free_bytes=baidu_free)
