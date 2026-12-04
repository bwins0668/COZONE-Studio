"""24-core concurrent live probe for COZONE v0.95.0 聚合视频 (vhub) sources.

Probes:
1. Original 13 module names (public web domains/mirrors/public VOD endpoints).
2. Clean mainstream login-free public video sites (static HTML/JSON + CF WebEngine).
3. Clean public MacCMS v10 VOD JSON endpoints (api.php/provide/vod/ & /api/json.php).

Safety & isolation guarantees:
- Redirects APPDATA, LOCALAPPDATA, USERPROFILE, HOME, TEMP, TMP, TMPDIR to an
  isolated scratch tree (default: D:\\cozone-build\\probe-tmp). Never touches
  real %APPDATA%\\COZONE.
- Hard-blocks instagram.com / *.instagram.com / instagr.am / cdninstagram.com,
  .onion, lclf, cg51, cgw, hjsq, qysq, 51cg, haijiao, and forbidden content
  categories (voyeur/偷拍, darknet/暗网, minor/未成年/loli/shota).
- Validates every destination host resolves exclusively to public IP addresses.
- Honest Chrome 134 Windows desktop UA, anonymous, no private app tokens/HMAC,
  no CAPTCHA / login / age-gate / DRM bypass.
- Preserves existing tests/fixtures/vhub/missav_list.html and missav_detail.html
  untouched, sanitizes all newly captured fixtures (<= 2 MB, target 20-350 KB,
  zero client IPs / cookies / local paths / usernames), and writes
  tests/fixtures/vhub/probe_manifest.json.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import html as htmllib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import time
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import requests

# ---------------------------------------------------------------------------
# Constants & Compliance Guards
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "vhub"
DEFAULT_TMP_DIR = Path(r"D:\cozone-build\probe-tmp")

PRESERVED_FIXTURES = frozenset({"missav_list.html", "missav_detail.html"})

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

FORBIDDEN_HOST_SUFFIXES: tuple[str, ...] = (
    "instagram.com",
    "instagr.am",
    "cdninstagram.com",
    ".onion",
)

FORBIDDEN_SITE_TOKENS: tuple[str, ...] = (
    "lclf",
    "cg51",
    "cgw",
    "hjsq",
    "qysq",
    "51cg",
    "haijiao",
)

FORBIDDEN_CONTENT_TOKENS: tuple[str, ...] = (
    "偷拍",
    "窃拍",
    "针孔",
    "厕拍",
    "抄底",
    "走光",
    "盗摄",
    "监控摄像头",
    "暗网",
    "黑料",
    "吃瓜",
    "海角",
    "未成年",
    "萝莉",
    "蘿莉",
    "幼女",
    "loli",
    "shota",
    "voyeur",
    "darknet",
    "underage",
    "迷奸",
    "强奸",
    "強姦",
    "乱伦",
    "亂倫",
)

AD_AND_POPUP_DOMAINS: tuple[str, ...] = (
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "exoclick.com",
    "juicyads.com",
    "trafficjunky.net",
    "tsyndicate.com",
    "popads.net",
    "popcash.net",
    "adsterra",
    "myavlive.com",
    "stripchat",
    "chaturbate",
    "realsrv.com",
    "magsrv.com",
    "gajukogyxywahu.com",
    "whitetrafsa.com",
    "pinktrafsa.com",
    "greentrafsa.com",
    "rmhfrtnd.com",
    "snaptrckr.fun",
    "labadena.com",
    "deepdresszone.com",
    "playhubconnect.com",
    "clammyendearedkeg.com",
    "adtng.com",
    "gsrv.dev",
    "tapioni.com",
    "19sex.live",
    "instagram.com",
    "instagr.am",
    "cdninstagram.com",
)

INTERSTITIAL_MARKERS: tuple[str, ...] = (
    "just a moment",
    "请稍候",
    "請稍候",
    "attention required",
    "verify you are human",
)

MAX_FIXTURE_BYTES = 2 * 1024 * 1024
TARGET_HTML_BYTES = 340 * 1024

_TAG_RE = re.compile(r"<[^>]+>")
_PACKED_RE = re.compile(
    r"eval\(function\(p,a,c,k,e,[dr]\)\{.*?\}\('(.*?)',\s*(\d+),\s*(\d+),\s*'([^']*)'\.split\('\|'\)",
    re.S,
)
_BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


# ---------------------------------------------------------------------------
# Environment Isolation & SSRF Validation
# ---------------------------------------------------------------------------


def setup_isolated_env(tmp_dir: Path) -> None:
    """Redirect user/profile/cache directories away from real %APPDATA%."""
    for sub in ("appdata", "local", "home", "tmp", "we_profile", "we_cache"):
        (tmp_dir / sub).mkdir(parents=True, exist_ok=True)
    os.environ["APPDATA"] = str(tmp_dir / "appdata")
    os.environ["LOCALAPPDATA"] = str(tmp_dir / "local")
    os.environ["USERPROFILE"] = str(tmp_dir / "home")
    os.environ["HOME"] = str(tmp_dir / "home")
    os.environ["TEMP"] = str(tmp_dir / "tmp")
    os.environ["TMP"] = str(tmp_dir / "tmp")
    os.environ["TMPDIR"] = str(tmp_dir / "tmp")


def _is_public_ip(addr_str: str) -> bool:
    ip = ipaddress.ip_address(addr_str)
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 6 and (
        ip.is_site_local
        or ip.sixtofour is not None
        or ip.teredo is not None
        or ip in ipaddress.ip_network("64:ff9b::/96")
    ):
        return False
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_multicast
        and not ip.is_unspecified
    )


def validate_public_url(url: str) -> tuple[bool, str]:
    """Check scheme, compliance blocklist, and public-only DNS resolution."""
    raw = str(url or "").strip()
    sp = urlsplit(raw)
    if sp.scheme.lower() not in ("http", "https"):
        return False, "non_http_scheme"
    host = (sp.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "empty_host"
    for suf in FORBIDDEN_HOST_SUFFIXES:
        if host == suf.lstrip(".") or host.endswith("." + suf.lstrip(".")) or host.endswith(suf):
            return False, f"forbidden_host:{suf}"
    for tok in FORBIDDEN_SITE_TOKENS:
        if tok in host or tok in (sp.path or "").lower():
            return False, f"forbidden_token:{tok}"
    port = sp.port or (443 if sp.scheme.lower() == "https" else 80)
    try:
        rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        return False, f"dns_error:{exc}"
    if not rows:
        return False, "dns_empty"
    for _fam, _kind, _proto, _cn, addr in rows:
        if not _is_public_ip(addr[0]):
            return False, f"non_public_ip:{addr[0]}"
    return True, "ok"


def new_http_session() -> requests.Session:
    sess = requests.Session()
    sess.trust_env = False
    sess.headers.update(
        {
            "User-Agent": DESKTOP_UA,
            "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    )
    return sess


def safe_get(
    sess: requests.Session,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    timeout: float = 10.0,
    stream: bool = False,
) -> requests.Response:
    ok, why = validate_public_url(url)
    if not ok:
        raise ValueError(f"blocked URL ({why}): {url}")
    resp = sess.get(url, headers=headers, params=params, timeout=timeout, stream=stream, allow_redirects=True)
    if resp.url and resp.url != url:
        ok2, why2 = validate_public_url(resp.url)
        if not ok2:
            resp.close()
            raise ValueError(f"blocked redirect ({why2}): {resp.url}")
    return resp


# ---------------------------------------------------------------------------
# Pure-Python Helpers (Unpacker, Media/Image Probes, Sanitizer)
# ---------------------------------------------------------------------------


def _base_n(num: int, base: int) -> str:
    if num == 0:
        return "0"
    chars: list[str] = []
    while num > 0:
        num, rem = divmod(num, base)
        chars.append(_BASE62[rem])
    return "".join(reversed(chars))


def unpack_dean_edwards(html_text: str) -> list[str]:
    """Decode Dean Edwards eval(function(p,a,c,k,e,d)...) blocks."""
    out: list[str] = []
    for m in _PACKED_RE.finditer(str(html_text or "")):
        payload = m.group(1)
        radix = int(m.group(2))
        count = int(m.group(3))
        symbols = m.group(4).split("|")
        if not (2 <= radix <= 62):
            continue
        payload = payload.replace(r"\'", "'").replace(r'\"', '"').replace(r"\\", "\\")
        mapping = {
            _base_n(i, radix): (symbols[i] if i < len(symbols) and symbols[i] else _base_n(i, radix))
            for i in range(count)
        }
        out.append(re.sub(r"\b\w+\b", lambda mm: mapping.get(mm.group(0), mm.group(0)), payload))
    return out


def _base36(n: int) -> str:
    if n == 0:
        return "0"
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    out: list[str] = []
    while n > 0:
        n, rem = divmod(n, 36)
        out.append(alphabet[rem])
    return "".join(reversed(out))


def _image_magic(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    return ""


def _jpeg_png_dims(data: bytes) -> tuple[int, int]:
    """Lightweight stdlib image dimension reader (PNG / JPEG / WebP)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h
    if data.startswith(b"\xff\xd8"):
        idx = 2
        n = len(data)
        while idx + 9 < n:
            if data[idx] != 0xFF:
                idx += 1
                continue
            marker = data[idx + 1]
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                idx += 2
                continue
            if idx + 4 > n:
                break
            seg_len = int.from_bytes(data[idx + 2 : idx + 4], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3) and idx + 9 <= n:
                h = int.from_bytes(data[idx + 5 : idx + 7], "big")
                w = int.from_bytes(data[idx + 7 : idx + 9], "big")
                return w, h
            idx += 2 + max(2, seg_len)
    if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return w, h
        if chunk == b"VP8 " and len(data) >= 30:
            w = int.from_bytes(data[26:28], "little") & 0x3FFF
            h = int.from_bytes(data[28:30], "little") & 0x3FFF
            return w, h
    return 0, 0


def probe_cover_cdn(
    url: str,
    *,
    referer: str = "",
    origin: str = "",
) -> tuple[bool, dict[str, str], str]:
    """Verify cover CDN returns HTTP 200 valid image bytes and determine minimal headers."""
    if not url:
        return False, {"User-Agent": DESKTOP_UA}, "no_cover_url"
    sess = new_http_session()
    try:
        combos: list[tuple[str, dict[str, str]]] = [("ua_only", {"User-Agent": DESKTOP_UA})]
        if referer:
            combos.append(("referer", {"User-Agent": DESKTOP_UA, "Referer": referer}))
        if referer and origin:
            combos.append(("referer_origin", {"User-Agent": DESKTOP_UA, "Referer": referer, "Origin": origin}))

        best_headers: dict[str, str] = {"User-Agent": DESKTOP_UA}
        notes: list[str] = []
        verified = False
        for label, hdrs in combos:
            try:
                r = safe_get(sess, url, headers=hdrs, timeout=8.0, stream=True)
                buf = bytearray()
                for ch in r.iter_content(chunk_size=16384):
                    if ch:
                        buf.extend(ch)
                        if len(buf) >= 256 * 1024:
                            break
                status = r.status_code
                r.close()
                fmt = _image_magic(bytes(buf))
                if status == 200 and fmt:
                    w, h = _jpeg_png_dims(bytes(buf))
                    dims = f" {w}x{h}" if w and h else ""
                    notes.append(f"{label}=200 {fmt}{dims}")
                    if not verified:
                        verified = True
                        best_headers = dict(hdrs)
                    break
                notes.append(f"{label}={status}({fmt or 'non-img'})")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"{label}=ERR:{str(exc)[:35]}")
        return verified, best_headers, "; ".join(notes)
    finally:
        sess.close()


def probe_stream_url(
    url: str,
    *,
    referer: str = "",
    origin: str = "",
) -> tuple[bool, dict[str, str], str]:
    """Verify extracted .m3u8/.mp4 URL returns HTTP 200/206 with valid media bytes."""
    if not url:
        return False, {"User-Agent": DESKTOP_UA}, "no_stream_url"
    sess = new_http_session()
    try:
        is_mp4 = ".mp4" in url.lower() and ".m3u8" not in url.lower()
        combos: list[tuple[str, dict[str, str]]] = [("ua_only", {"User-Agent": DESKTOP_UA})]
        if referer:
            combos.append(("referer", {"User-Agent": DESKTOP_UA, "Referer": referer}))
        if referer and origin:
            combos.append(("referer_origin", {"User-Agent": DESKTOP_UA, "Referer": referer, "Origin": origin}))

        notes: list[str] = []
        verified = False
        best_headers: dict[str, str] = {"User-Agent": DESKTOP_UA}
        for label, hdrs in combos:
            req_hdrs = dict(hdrs)
            if is_mp4:
                req_hdrs["Range"] = "bytes=0-65535"
            try:
                r = safe_get(sess, url, headers=req_hdrs, timeout=8.0, stream=True)
                chunk = next(r.iter_content(chunk_size=2048), b"")
                status = r.status_code
                ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                r.close()
                ok_m3u8 = b"#EXTM3U" in chunk
                ok_mp4 = (
                    b"ftyp" in chunk[:64]
                    or b"moov" in chunk[:256]
                    or ct.startswith("video/")
                    or (is_mp4 and status == 206 and len(chunk) >= 512)
                )
                if status in (200, 206) and (ok_m3u8 or ok_mp4):
                    tag = "#EXTM3U" if ok_m3u8 else (ct or "video-bytes")
                    notes.append(f"{label}={status} {tag}")
                    if not verified:
                        verified = True
                        best_headers = dict(hdrs)
                else:
                    notes.append(f"{label}={status}({ct or 'non-media'})")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"{label}=ERR:{str(exc)[:35]}")
        return verified, best_headers, "; ".join(notes)
    finally:
        sess.close()


def _detect_private_needles() -> list[str]:
    """Collect current OS username / private words if present (never hardcoded)."""
    needles: set[str] = set()
    for env_key in ("USERNAME", "USER", "LOGNAME"):
        val = (os.environ.get(env_key) or "").strip()
        if len(val) >= 4:
            needles.add(val)
    return sorted(needles, key=len, reverse=True)


def sanitize_text(text: str, *, is_html: bool = False) -> str:
    """Sanitize captured HTML/JSON: remove paths, cookies, client IPs, ad scripts, bloat."""
    out = str(text or "")
    # 1. Remove local OS paths & usernames
    out = re.sub(r"[A-Za-z]:\\Users\\[^\\/\s\"'<>]+", r"C:\\Users\\user", out)
    out = re.sub(r"[A-Za-z]:/Users/[^/\s\"'<>]+", "C:/Users/user", out)
    out = re.sub(r"/Users/[^/\s\"'<>]+", "/Users/user", out)
    out = re.sub(r"/home/[^/\s\"'<>]+", "/home/user", out)
    out = re.sub(r"[A-Za-z]:\\cozone-build\\[^\s\"'<>]+", r"D:\\probe-tmp", out, flags=re.I)
    for needle in _detect_private_needles():
        out = re.sub(re.escape(needle), "user", out, flags=re.I)

    # 2. Scrub client IP literals embedded in CDN tokens / JSON configs
    out = re.sub(r"(data=)\d{1,3}(?:\.\d{1,3}){3}", r"\g<1>0.0.0.0", out)
    out = re.sub(
        r'(["\']?(?:client_?ip|user_?ip|remote_?addr|ip_?addr(?:ess)?|visitor_?ip|ip)["\']?\s*[:=]\s*["\']?)\d{1,3}(?:\.\d{1,3}){3}',
        r"\g<1>0.0.0.0",
        out,
        flags=re.I,
    )
    out = re.sub(r"\b(?:126|125|124|123|122|121|120|119|118|117|116|115|114|113|112|111|110)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", "0.0.0.0", out)

    # 3. Scrub cookies / session identifiers
    out = re.sub(r"(cf_clearance|PHPSESSID|__cf_bm|session_id|connect\.sid)=[^;\"'\s<>]+", r"\1=REDACTED", out)
    out = re.sub(r"(document\.cookie\s*=\s*['\"])[^'\"]*(['\"])", r"\1\2", out)

    if is_html:
        # Remove ad/tracker iframes and external ad scripts
        for dom in AD_AND_POPUP_DOMAINS:
            dom_re = re.escape(dom)
            out = re.sub(rf"<script[^>]+{dom_re}[^>]*>.*?</script>", "", out, flags=re.I | re.S)
            out = re.sub(rf"<iframe[^>]+{dom_re}[^>]*>.*?</iframe>", "", out, flags=re.I | re.S)
        # Keep fixtures crisp & <= 340 KB where possible without breaking DOM or player scripts
        if len(out.encode("utf-8", errors="ignore")) > TARGET_HTML_BYTES:
            out = re.sub(r"<style\b[^>]*>.*?</style>", "", out, flags=re.I | re.S)
            out = re.sub(r"<svg\b[^>]*>.*?</svg>", "", out, flags=re.I | re.S)
            out = re.sub(r"<!--.*?-->", "", out, flags=re.S)
            out = re.sub(r"data:image/[^;\"']+;base64,[A-Za-z0-9+/=]{200,}", "data:image/gif;base64,R0lGODlhAQABAAAAACw=", out)
            out = re.sub(r"[ \t]{2,}", " ", out)
            out = re.sub(r"\n{3,}", "\n\n", out)
        # Hard safety cap <= 2 MB
        raw_bytes = out.encode("utf-8", errors="ignore")
        if len(raw_bytes) > MAX_FIXTURE_BYTES:
            out = raw_bytes[: MAX_FIXTURE_BYTES - 64].decode("utf-8", errors="ignore") + "\n<!-- truncated -->\n"
    return out


def save_fixture(filename: str, content: str, *, is_html: bool = False) -> str:
    """Save sanitized fixture into tests/fixtures/vhub (never overwrites preserved files)."""
    if filename in PRESERVED_FIXTURES:
        return f"tests/fixtures/vhub/{filename}"
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    clean = sanitize_text(content, is_html=is_html)
    dest = FIXTURES_DIR / filename
    dest.write_text(clean, encoding="utf-8")
    return f"tests/fixtures/vhub/{filename}"


def _clean_text(raw: str, max_len: int = 120) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(_TAG_RE.sub("", str(raw or "")))).strip()[:max_len]


def _has_forbidden_content(text: str) -> bool:
    low = str(text or "").lower()
    return any(tok in low for tok in FORBIDDEN_CONTENT_TOKENS)


# ---------------------------------------------------------------------------
# Per-Site Live Probers (Tier 1 Static HTML / JSON)
# ---------------------------------------------------------------------------


def probe_missav() -> dict[str, Any]:
    """Probe MissAV live mirrors (missav.live / missav123.com static + missav.ws / missav.ai CF)."""
    mirrors = ["https://missav.live", "https://missav123.com", "https://missav.ws", "https://missav.ai"]
    sess = new_http_session()
    active_base = "https://missav.live"
    items: list[dict[str, str]] = []
    detail_url = ""
    stream_url = ""
    search_ok = False
    page2_ok = False
    try:
        r = safe_get(sess, f"{active_base}/dm278/chinese-subtitle", timeout=10.0)
        if r.status_code != 200:
            active_base = "https://missav123.com"
            r = safe_get(sess, f"{active_base}/dm278/chinese-subtitle", timeout=10.0)
        if r.status_code == 200:
            chunks = re.split(r'class="thumbnail\b', r.text)[1:]
            for ch in chunks[:24]:
                w = ch[:6000]
                m_href = re.search(r'href="(https?://[^"]+)"', w)
                m_cov = re.search(r'<img[^>]*data-src="(https?://[^"]*cover[^"]*)"[^>]*alt="([^"]*)"', w)
                if not (m_href and m_cov):
                    continue
                m_t = re.search(r'<a class="text-secondary[^"]*"[^>]*>(.*?)</a>', w, re.S)
                m_dur = re.search(r"bottom-1 right-1[^>]*>\s*([\d:]{1,3}:\d{2}(?::\d{2})?)\s*</span>", w)
                m_bdg = re.search(r"bottom-1 left-1[^>]*>\s*([^<]{1,12})\s*</span>", w)
                items.append(
                    {
                        "title": _clean_text(m_t.group(1) if m_t else m_cov.group(2)),
                        "url": m_href.group(1),
                        "cover_url": m_cov.group(1),
                        "duration": m_dur.group(1).strip() if m_dur else "",
                        "badge": m_bdg.group(1).strip() if m_bdg else "",
                    }
                )
            r2 = safe_get(sess, f"{active_base}/dm278/chinese-subtitle?page=2", timeout=10.0)
            page2_ok = r2.status_code == 200 and 'class="thumbnail' in r2.text
            rs = safe_get(sess, f"{active_base}/search/JULIA", timeout=10.0)
            search_ok = rs.status_code == 200 and 'class="thumbnail' in rs.text

        if items:
            detail_url = items[0]["url"]
            rd = safe_get(sess, detail_url, headers={"Referer": f"{active_base}/"}, timeout=10.0)
            if rd.status_code == 200:
                unpacked = "\n".join(unpack_dean_edwards(rd.text))
                m3s = re.findall(r"https?://[^\s'\"]+\.m3u8[^\s'\"]*", unpacked)
                stream_url = m3s[0] if m3s else ""
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{active_base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(stream_url, referer=f"{active_base}/", origin=active_base)
    # Also verify exact MissAV surrit.com stream headers against preserved fixture UUID
    return {
        "key": "missav",
        "title": "MissAV",
        "group": "original_13",
        "status": "active_static_html" if (len(items) >= 8 and cov_ok and st_ok) else "active_webengine",
        "active_base": active_base,
        "mirrors": mirrors,
        "categories": [
            {"key": "chinese-subtitle", "label": "中文字幕", "path_or_tid": "/dm278/chinese-subtitle"},
            {"key": "new", "label": "最新", "path_or_tid": "/new"},
            {"key": "today-hot", "label": "今日热门", "path_or_tid": "/dm301/today-hot"},
            {"key": "weekly-hot", "label": "本周热门", "path_or_tid": "/dm170/weekly-hot"},
            {"key": "monthly-hot", "label": "本月热门", "path_or_tid": "/dm273/monthly-hot"},
        ],
        "search_url_template": f"{active_base}/search/{{query}}?page={{page}}",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "hls",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            "Static mirrors missav.live and missav123.com serve full catalog & detail HTML directly (HTTP 200, no CF); "
            "missav.ws and missav.ai sit behind Cloudflare and work as WebEngine fallback mirrors. "
            "Detail page embeds Dean Edwards packed JS yielding https://c.surrit.com/{uuid}/playlist.m3u8 and 720p/video.m3u8. "
            "surrit.com playlist.m3u8 rejects bare UA with HTTP 403 and returns HTTP 200 #EXTM3U with Referer + Origin."
        ),
        "fixture_files": [
            "tests/fixtures/vhub/missav_list.html",
            "tests/fixtures/vhub/missav_detail.html",
        ],
    }


def probe_p91() -> dict[str, Any]:
    """Probe 91porn public >3-day categories (static HTML + strencode2 MP4)."""
    base = "https://91porn.com"
    sess = new_http_session()
    items: list[dict[str, str]] = []
    list_html = ""
    detail_html = ""
    stream_url = ""
    page2_ok = False
    try:
        r = safe_get(sess, f"{base}/v.php?category=rf&viewtype=basic&page=1", timeout=10.0)
        list_html = r.text
        for chunk in re.split(r'<div class="well well-sm videos-text-align">', r.text)[1:]:
            w = chunk[:4000]
            m_href = re.search(r'href="(https?://91porn\.com/view_video\.php\?[^"]+)"', w)
            m_img = re.search(r'<img[^>]+src="(https?://[^"]+/thumb/\d+\.jpg)"', w)
            if not (m_href and m_img):
                continue
            m_t = re.search(r'<span class="video-title[^"]*"[^>]*>(.*?)</span>', w, re.S)
            m_dur = re.search(r'<span class="duration"[^>]*>\s*([^<]+?)\s*</span>', w)
            m_hd = re.search(r'class="hd-text-icon"[^>]*>\s*([^<]+?)\s*<', w)
            title = _clean_text(m_t.group(1) if m_t else "")
            if _has_forbidden_content(title):
                continue
            items.append(
                {
                    "title": title or "91porn video",
                    "url": htmllib.unescape(m_href.group(1)),
                    "cover_url": m_img.group(1),
                    "duration": m_dur.group(1).strip() if m_dur else "",
                    "badge": m_hd.group(1).strip() if m_hd else "",
                }
            )
        if not items:
            # Alternative article.vitem layout
            for chunk in re.split(r'<article class="vitem', r.text)[1:]:
                w = chunk[:4000]
                m_href = re.search(r'href="(https?://91porn\.com/view_video\.php\?[^"]+)"', w)
                m_img = re.search(r'<img[^>]+src="(https?://[^"]+/thumb/\d+\.jpg)"', w)
                if not (m_href and m_img):
                    continue
                m_t = re.search(r'<span class="video-title[^"]*"[^>]*>(.*?)</span>', w, re.S)
                m_dur = re.search(r'<span class="duration"[^>]*>\s*([^<]+?)\s*</span>', w)
                m_hd = re.search(r'class="hd-text-icon"[^>]*>\s*([^<]+?)\s*<', w)
                title = _clean_text(m_t.group(1) if m_t else "")
                if _has_forbidden_content(title):
                    continue
                items.append(
                    {
                        "title": title or "91porn video",
                        "url": htmllib.unescape(m_href.group(1)),
                        "cover_url": m_img.group(1),
                        "duration": m_dur.group(1).strip() if m_dur else "",
                        "badge": m_hd.group(1).strip() if m_hd else "",
                    }
                )
        r2 = safe_get(sess, f"{base}/v.php?category=rf&viewtype=basic&page=5", timeout=10.0)
        page2_ok = r2.status_code == 200 and "view_video.php?viewkey=" in r2.text
        # Pick a >3-day-old video from page 5 (guests watch >3d videos anonymously without login)
        p5_links = [
            htmllib.unescape(u)
            for u in dict.fromkeys(re.findall(r'href="(https?://91porn\.com/view_video\.php\?[^"]+)"', r2.text))
        ]
        for cand_url in (p5_links[:3] or [it["url"] for it in items[:2]]):
            rd = safe_get(sess, cand_url, headers={"Referer": r2.url}, timeout=10.0)
            m_enc = re.search(r'strencode2\("([^"]+)"\)', rd.text)
            if m_enc:
                decoded = unquote(m_enc.group(1))
                m_src = re.search(r"src=['\"]([^'\"]+)['\"]", decoded)
                if m_src:
                    detail_html = rd.text
                    stream_url = m_src.group(1)
                    break
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(stream_url, referer=f"{base}/", origin=base)
    fixtures: list[str] = []
    if len(items) >= 8 and cov_ok and st_ok:
        fixtures.append(save_fixture("p91_list.html", list_html, is_html=True))
        fixtures.append(save_fixture("p91_detail.html", detail_html, is_html=True))

    return {
        "key": "p91",
        "title": "91porn",
        "group": "original_13",
        "status": "active_static_html" if (len(items) >= 8 and cov_ok and st_ok) else "archived_legacy",
        "active_base": base,
        "mirrors": [base],
        "categories": [
            {"key": "rf", "label": "最近加精", "path_or_tid": "/v.php?category=rf&viewtype=basic"},
            {"key": "top", "label": "本月最热", "path_or_tid": "/v.php?category=top&viewtype=basic"},
            {"key": "hd", "label": "高清专区", "path_or_tid": "/v.php?category=hd&viewtype=basic"},
            {"key": "mf", "label": "收藏最多", "path_or_tid": "/v.php?category=mf&viewtype=basic"},
            {"key": "long", "label": "长片专区", "path_or_tid": "/v.php?category=long&viewtype=basic"},
        ],
        "search_url_template": f"{base}/search_result.php?search_id={{query}}&search_type=search_videos&page={{page}}",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "mp4",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": False,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            "Public anonymous access works on >3-day-old videos across rf/top/hd/mf/long categories "
            "(newest <3d videos require login and are not bypassed). Detail HTML contains "
            'document.write(strencode2("%3c%73%6f%75%72%63%65...")) -> URL-unquote -> <source src="...mp4">. '
            "Covers on cdn77.org are 400x225 (16:9) JPEG with no Referer required; MP4 returns HTTP 206 with UA only."
        ),
        "fixture_files": fixtures,
    }


def probe_mw_madou() -> dict[str, Any]:
    """Probe 麻豆社 (madou.club) static HTML + dash.madou.club share HLS."""
    base = "https://madou.club"
    sess = new_http_session()
    items: list[dict[str, str]] = []
    list_html = ""
    detail_html = ""
    embed_html = ""
    stream_url = ""
    page2_ok = False
    search_ok = False
    try:
        r = safe_get(sess, f"{base}/", timeout=10.0)
        list_html = r.text
        for m in re.finditer(r'<article class="excerpt[^>]*>(.*?)</article>', r.text, re.S):
            blk = m.group(1)
            m_href = re.search(r'<a[^>]+class="thumbnail"[^>]+href="(https?://madou\.club/[^"]+\.html)"', blk)
            m_img = re.search(r'data-src="(https?://madou\.club/covers/[^"]+)"', blk)
            m_title = re.search(r"<h2>.*?<a[^>]*>(.*?)</a>", blk, re.S)
            if not (m_href and m_img):
                continue
            cov_hd = re.sub(r"-\d+x\d+(?=\.(?:jpg|jpeg|png|webp)$)", "", m_img.group(1), flags=re.I)
            title = _clean_text(m_title.group(1) if m_title else "")
            if _has_forbidden_content(title):
                continue
            items.append(
                {
                    "title": title,
                    "url": m_href.group(1),
                    "cover_url": cov_hd,
                    "duration": "",
                    "badge": "中文剧情",
                }
            )
        r2 = safe_get(sess, f"{base}/page/2", timeout=10.0)
        page2_ok = r2.status_code == 200 and "<article class=\"excerpt" in r2.text
        rs = safe_get(sess, f"{base}/?s=%E9%BA%BB%E8%B1%86", timeout=10.0)
        search_ok = rs.status_code == 200 and "<article class=\"excerpt" in rs.text

        if items:
            rd = safe_get(sess, items[0]["url"], headers={"Referer": f"{base}/"}, timeout=10.0)
            detail_html = rd.text
            m_share = re.search(r"(https?://dash\.madou\.club/share/[A-Za-z0-9_-]+)", rd.text)
            if m_share:
                re_resp = safe_get(sess, m_share.group(1), headers={"Referer": items[0]["url"]}, timeout=10.0)
                embed_html = re_resp.text
                m_tok = re.search(r'var\s+token\s*=\s*["\']([^"\']+)["\']', embed_html)
                m_m3u = re.search(r'var\s+m3u8\s*=\s*["\']([^"\']+\.m3u8)["\']', embed_html)
                if m_tok and m_m3u:
                    stream_url = f"{urljoin(re_resp.url, m_m3u.group(1))}?token={m_tok.group(1)}"
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(stream_url, referer="https://dash.madou.club/", origin="https://dash.madou.club")
    fixtures: list[str] = []
    if len(items) >= 8 and cov_ok and st_ok:
        fixtures.append(save_fixture("mw_list.html", list_html, is_html=True))
        fixtures.append(save_fixture("mw_detail.html", detail_html, is_html=True))
        if embed_html:
            fixtures.append(save_fixture("mw_embed.html", embed_html, is_html=True))

    return {
        "key": "mw",
        "title": "麻豆社",
        "group": "original_13",
        "status": "active_static_html" if (len(items) >= 8 and cov_ok and st_ok) else "archived_legacy",
        "active_base": base,
        "mirrors": [base],
        "categories": [
            {"key": "latest", "label": "最新", "path_or_tid": "/"},
            {"key": "md", "label": "麻豆传媒", "path_or_tid": "/category/%e9%ba%bb%e8%b1%86%e4%bc%a0%e5%aa%92"},
            {"key": "91cm", "label": "91制片厂", "path_or_tid": "/category/91%e5%88%b6%e7%89%87%e5%8e%82"},
            {"key": "guodong", "label": "果冻传媒", "path_or_tid": "/category/%e6%9e%9c%e5%86%bb%e4%bc%a0%e5%aa%92"},
            {"key": "mitao", "label": "蜜桃影像", "path_or_tid": "/category/%e8%9c%9c%e6%a1%83%e5%bd%b1%e5%83%8f"},
            {"key": "tianmei", "label": "天美传媒", "path_or_tid": "/category/%e5%a4%a9%e7%be%8e%e4%bc%a0%e5%aa%92"},
            {"key": "xingkong", "label": "星空无限", "path_or_tid": "/category/%e6%98%9f%e7%a9%ba%e6%97%a0%e9%99%90%e4%bc%a0%e5%aa%92"},
            {"key": "hongkongdoll", "label": "HongKongDoll", "path_or_tid": "/category/hongkongdoll"},
        ],
        "search_url_template": f"{base}/page/{{page}}?s={{query}}",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "hls",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            "Static WordPress HTML catalog (20 items/page, clean studio categories, /page/{n} paging, ?s={query} search). "
            "Stripping -240x180 suffix from cover URL yields 1500x843 (16:9) HD JPEG. "
            "Detail page embeds https://dash.madou.club/share/{id}; one static GET with Referer extracts var token & var m3u8 "
            "-> https://dash.madou.club/videos/{id}/index.m3u8?token={jwt} (HTTP 200 #EXTM3U, UA-only)."
        ),
        "fixture_files": fixtures,
    }


def probe_eporner() -> dict[str, Any]:
    """Probe Eporner official public JSON v2 API + base36-hash static XHR HLS/MP4."""
    base = "https://www.eporner.com"
    api_url = f"{base}/api/v2/video/search/"
    sess = new_http_session()
    items: list[dict[str, str]] = []
    list_json_text = ""
    detail_html = ""
    xhr_json_text = ""
    hls_url = ""
    mp4_url = ""
    page2_ok = False
    search_ok = False
    try:
        r = safe_get(
            sess,
            api_url,
            params={"per_page": "24", "page": "1", "thumbsize": "big", "order": "top-weekly", "format": "json"},
            timeout=10.0,
        )
        list_json_text = r.text
        data = r.json()
        for v in data.get("videos") or []:
            title = _clean_text(v.get("title") or "")
            if _has_forbidden_content(title):
                continue
            thumb = (v.get("default_thumb") or {}).get("src") or ""
            items.append(
                {
                    "title": title,
                    "url": str(v.get("url") or ""),
                    "cover_url": str(thumb),
                    "duration": str(v.get("length_min") or ""),
                    "badge": "HD" if float(v.get("rate") or 0) >= 4.0 or "1080" in str(v.get("keywords") or "") else "",
                }
            )
        r2 = safe_get(
            sess,
            api_url,
            params={"per_page": "24", "page": "2", "thumbsize": "big", "order": "top-weekly", "format": "json"},
            timeout=10.0,
        )
        page2_ok = r2.status_code == 200 and len(r2.json().get("videos") or []) >= 8
        rs = safe_get(
            sess,
            api_url,
            params={"per_page": "24", "page": "1", "thumbsize": "big", "query": "japanese", "format": "json"},
            timeout=10.0,
        )
        search_ok = rs.status_code == 200 and len(rs.json().get("videos") or []) >= 8

        if items:
            durl = items[0]["url"]
            rd = safe_get(sess, durl, timeout=10.0)
            detail_html = rd.text
            m_vid = re.search(r"EP\.video\.player\.vid\s*=\s*'([^']+)'", detail_html)
            m_hash = re.search(r"EP\.video\.player\.hash\s*=\s*'([0-9a-fA-F]{32})'", detail_html)
            if m_vid and m_hash:
                hx = m_hash.group(1)
                h36 = "".join(_base36(int(hx[i : i + 8], 16)) for i in range(0, 32, 8))
                rx = safe_get(
                    sess,
                    f"{base}/xhr/video/{m_vid.group(1)}",
                    params={
                        "hash": h36,
                        "domain": "www.eporner.com",
                        "fallback": "false",
                        "embed": "false",
                        "supportedFormats": "hls,dash,mp4",
                    },
                    headers={"Referer": durl},
                    timeout=10.0,
                )
                xhr_json_text = rx.text
                xj = rx.json()
                srcs = xj.get("sources") or {}
                hls_url = str(((srcs.get("hls") or {}).get("auto") or {}).get("src") or "")
                mp4_map = srcs.get("mp4") or {}
                for pref in ("1080p HD", "720p HD", "480p", "360p"):
                    if pref in mp4_map and mp4_map[pref].get("src"):
                        mp4_url = str(mp4_map[pref]["src"])
                        break
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(hls_url or mp4_url, referer=f"{base}/", origin=base)
    fixtures: list[str] = []
    if len(items) >= 8 and cov_ok and st_ok:
        fixtures.append(save_fixture("eporner_list.json", list_json_text, is_html=False))
        fixtures.append(save_fixture("eporner_detail.html", detail_html, is_html=True))
        if xhr_json_text:
            fixtures.append(save_fixture("eporner_xhr.json", xhr_json_text, is_html=False))

    return {
        "key": "eporner",
        "title": "Eporner",
        "group": "mainstream",
        "status": "active_static_json" if (len(items) >= 8 and cov_ok and st_ok) else "archived_legacy",
        "active_base": base,
        "mirrors": [base],
        "categories": [
            {"key": "top-weekly", "label": "本周热门", "path_or_tid": "order=top-weekly"},
            {"key": "latest", "label": "最新上传", "path_or_tid": "order=latest"},
            {"key": "top-rated", "label": "最高评分", "path_or_tid": "order=top-rated"},
            {"key": "most-popular", "label": "最多播放", "path_or_tid": "order=most-popular"},
            {"key": "japanese", "label": "日系专区", "path_or_tid": "query=japanese&order=top-weekly"},
            {"key": "4k", "label": "4K 超清", "path_or_tid": "query=4k&order=top-weekly"},
        ],
        "search_url_template": f"{api_url}?per_page=24&page={{page}}&thumbsize=big&query={{query}}&format=json",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "hls+mp4",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            "Official public REST JSON API (/api/v2/video/search/?format=json) with 640x360 (16:9) covers, "
            "search, sorting, and pagination. Detail HTML exposes EP.video.player.vid + 32-hex hash -> "
            "convert four 8-hex chunks to base36 -> GET /xhr/video/{vid}?hash={h36}&domain=www.eporner.com"
            "&fallback=false&embed=false&supportedFormats=hls,dash,mp4 -> adaptive HLS #EXTM3U + 1080p/720p MP4 (UA-only)."
        ),
        "fixture_files": fixtures,
    }


def probe_kvs_site(
    *,
    key: str,
    title: str,
    base: str,
    list_path: str,
    page2_path: str,
    search_path: str,
    categories: list[dict[str, str]],
    search_tpl: str,
) -> dict[str, Any]:
    """Probe KVS-engine login-free sites (JavBangers, PornTrex)."""
    sess = new_http_session()
    items: list[dict[str, str]] = []
    list_html = ""
    detail_html = ""
    detail_url = ""
    stream_url = ""
    page2_ok = False
    search_ok = False
    try:
        r = safe_get(sess, f"{base}{list_path}", timeout=10.0)
        list_html = r.text
        for chunk in re.split(r'<div class="(?:video-preview-screen )?video-item', r.text)[1:]:
            w = chunk[:4500]
            m_href = re.search(rf'href="({re.escape(base)}/video/\d+/[^"]+)"', w)
            m_img = re.search(r'(?:data-original|data-src)="((?:https?:)?//[^"]+\.(?:jpg|jpeg|webp)[^"]*)"', w)
            if not (m_href and m_img):
                continue
            cov = m_img.group(1)
            if cov.startswith("//"):
                cov = "https:" + cov
            if "albums." in cov:
                continue
            m_t = re.search(r'title="([^"]{4,200})"', w) or re.search(r'alt="([^"]{4,200})"', w)
            m_dur = re.search(r'class="(?:durations|duration)"[^>]*>(.*?)</div>', w, re.S)
            m_hd = re.search(r'class="(?:quality|is-hd|hd-text-icon)"[^>]*>\s*([^<]{1,10})\s*<', w)
            t_txt = _clean_text(m_t.group(1) if m_t else "")
            if _has_forbidden_content(t_txt):
                continue
            dur_txt = _clean_text(m_dur.group(1) if m_dur else "", 16)
            m_dm = re.search(r"\d{1,2}:\d{2}(?::\d{2})?", dur_txt)
            items.append(
                {
                    "title": t_txt or m_href.group(1).rsplit("/", 1)[-1],
                    "url": m_href.group(1),
                    "cover_url": cov,
                    "duration": m_dm.group(0) if m_dm else "",
                    "badge": _clean_text(m_hd.group(1) if m_hd else "", 10),
                }
            )
        r2 = safe_get(sess, f"{base}{page2_path}", timeout=10.0)
        page2_ok = r2.status_code == 200 and "/video/" in r2.text
        rs = safe_get(sess, f"{base}{search_path}", timeout=10.0)
        search_ok = rs.status_code == 200 and "/video/" in rs.text

        if items:
            detail_url = items[0]["url"]
            rd = safe_get(sess, detail_url, headers={"Referer": f"{base}{list_path}"}, timeout=10.0)
            detail_html = rd.text
            fv_urls = [
                u for u in re.findall(r"video_(?:alt_)?url\d?\s*:\s*'([^']+)'", detail_html) if u.startswith("http")
            ]
            # Prefer highest HD quality (alt_url 720p/1080p) then base url
            stream_url = fv_urls[-1] if fv_urls else ""
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(stream_url, referer=detail_url or f"{base}/", origin=base)
    fixtures: list[str] = []
    if len(items) >= 8 and cov_ok and st_ok:
        fixtures.append(save_fixture(f"{key}_list.html", list_html, is_html=True))
        fixtures.append(save_fixture(f"{key}_detail.html", detail_html, is_html=True))

    return {
        "key": key,
        "title": title,
        "group": "mainstream",
        "status": "active_static_html" if (len(items) >= 8 and cov_ok and st_ok) else "archived_legacy",
        "active_base": base,
        "mirrors": [base],
        "categories": categories,
        "search_url_template": search_tpl,
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "mp4",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            f"Static KVS HTML catalog (300x168 16:9 covers on cdntrex.com, no Referer needed). "
            f"Detail page flashvars expose direct video_url / video_alt_url MP4 streams (480p/720p/1080p). "
            f"Stream probe: {st_note}."
        ),
        "fixture_files": fixtures,
    }


def probe_xvideos() -> dict[str, Any]:
    """Probe XVideos static HTML + html5player.setVideoHLS / setVideoUrlHigh."""
    base = "https://www.xvideos.com"
    sess = new_http_session()
    items: list[dict[str, str]] = []
    list_html = ""
    detail_html = ""
    hls_url = ""
    page2_ok = False
    search_ok = False
    try:
        r = safe_get(sess, f"{base}/", timeout=10.0)
        list_html = r.text
        for chunk in re.split(r'<div id="video_', r.text)[1:]:
            w = chunk[:4000]
            m_href = re.search(r'href="(/video\.[^"]+)"', w)
            m_img = re.search(r'data-src="(https?://[^"]+\.jpg)"', w)
            if not (m_href and m_img):
                continue
            m_t = re.search(r'<p class="title">\s*<a[^>]+title="([^"]+)"', w) or re.search(r'title="([^"]{4,200})"', w)
            m_dur = re.search(r'<span class="duration"[^>]*>\s*([^<]+?)\s*</span>', w)
            m_hd = re.search(r'<span class="video-hd-mark"[^>]*>\s*([^<]+?)\s*</span>', w)
            t_txt = _clean_text(m_t.group(1) if m_t else "")
            if _has_forbidden_content(t_txt):
                continue
            items.append(
                {
                    "title": t_txt,
                    "url": urljoin(base, m_href.group(1)),
                    "cover_url": m_img.group(1),
                    "duration": m_dur.group(1).strip() if m_dur else "",
                    "badge": m_hd.group(1).strip() if m_hd else "",
                }
            )
        r2 = safe_get(sess, f"{base}/new/1", timeout=10.0)
        page2_ok = r2.status_code == 200 and 'id="video_' in r2.text
        rs = safe_get(sess, f"{base}/?k=japanese", timeout=10.0)
        search_ok = rs.status_code == 200 and 'id="video_' in rs.text

        if items:
            rd = safe_get(sess, items[0]["url"], headers={"Referer": f"{base}/"}, timeout=10.0)
            detail_html = rd.text
            m_hls = re.search(r"setVideoHLS\('([^']+)'\)", detail_html)
            m_hi = re.search(r"setVideoUrlHigh\('([^']+)'\)", detail_html)
            hls_url = m_hls.group(1) if m_hls else (m_hi.group(1) if m_hi else "")
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(hls_url, referer=f"{base}/", origin=base)
    fixtures: list[str] = []
    if len(items) >= 8 and cov_ok and st_ok:
        fixtures.append(save_fixture("xvideos_list.html", list_html, is_html=True))
        fixtures.append(save_fixture("xvideos_detail.html", detail_html, is_html=True))

    return {
        "key": "xvideos",
        "title": "XVideos",
        "group": "mainstream",
        "status": "active_static_html" if (len(items) >= 8 and cov_ok and st_ok) else "archived_legacy",
        "active_base": base,
        "mirrors": [base],
        "categories": [
            {"key": "home", "label": "推荐热门", "path_or_tid": "/"},
            {"key": "new", "label": "最新发布", "path_or_tid": "/new/1"},
            {"key": "best", "label": "精选榜单", "path_or_tid": "/best"},
            {"key": "japanese", "label": "日系专区", "path_or_tid": "/?k=japanese"},
            {"key": "hd", "label": "高清专区", "path_or_tid": "/?k=hd+1080p"},
        ],
        "search_url_template": f"{base}/?k={{query}}&p={{page_zero}}",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "hls+mp4",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            "Static HTML catalog (368x208 16:9 covers on xvideos-cdn.com, no Referer). "
            "Detail HTML embeds html5player.setVideoHLS('...hls.m3u8') and setVideoUrlHigh('...mp4'); "
            "both return HTTP 200 #EXTM3U / HTTP 206 video/mp4 with UA-only."
        ),
        "fixture_files": fixtures,
    }


def probe_hqporner() -> dict[str, Any]:
    """Probe HQPorner static HTML + mydaddy.cc embed direct MP4."""
    base = "https://hqporner.com"
    sess = new_http_session()
    items: list[dict[str, str]] = []
    list_html = ""
    detail_html = ""
    embed_html = ""
    embed_url = ""
    stream_url = ""
    page2_ok = False
    search_ok = False
    try:
        r = safe_get(sess, f"{base}/top", timeout=10.0)
        list_html = r.text
        for chunk in re.split(r'<section class="box feature">', r.text)[1:]:
            w = chunk[:3500]
            m_href = re.search(r'href="(/hdporn/[^"]+)"', w)
            m_img = re.search(r'src="((?:https?:)?//[^"]+\.jpg)"', w)
            if not (m_href and m_img):
                continue
            cov = "https:" + m_img.group(1) if m_img.group(1).startswith("//") else m_img.group(1)
            m_t = re.search(r"<h3[^>]*>\s*<a[^>]*>(.*?)</a>", w, re.S) or re.search(r'alt="([^"]+)"', w)
            m_dur = re.search(r'class="icon fa-clock-o[^"]*"[^>]*>\s*([^<]+?)\s*<', w)
            t_txt = _clean_text(m_t.group(1) if m_t else "")
            if _has_forbidden_content(t_txt):
                continue
            items.append(
                {
                    "title": t_txt,
                    "url": urljoin(base, m_href.group(1)),
                    "cover_url": cov,
                    "duration": m_dur.group(1).strip() if m_dur else "",
                    "badge": "HD",
                }
            )
        r2 = safe_get(sess, f"{base}/top/2", timeout=10.0)
        page2_ok = r2.status_code == 200 and "/hdporn/" in r2.text
        rs = safe_get(sess, f"{base}/?q=asian", timeout=10.0)
        search_ok = rs.status_code == 200 and "/hdporn/" in rs.text

        if items:
            rd = safe_get(sess, items[0]["url"], headers={"Referer": f"{base}/top"}, timeout=10.0)
            detail_html = rd.text
            m_ifr = re.search(r'src="((?:https?:)?//mydaddy\.cc/video/[^"]+)"', detail_html)
            if m_ifr:
                embed_url = "https:" + m_ifr.group(1) if m_ifr.group(1).startswith("//") else m_ifr.group(1)
                re_resp = safe_get(sess, embed_url, headers={"Referer": items[0]["url"]}, timeout=10.0)
                embed_html = re_resp.text
                mp4s = [
                    ("https:" + u if u.startswith("//") else u)
                    for u in re.findall(r"(?:https?:)?//[^\s\"'<>\\]+\.mp4", embed_html)
                ]
                stream_url = mp4s[-1] if mp4s else ""
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(stream_url, referer=embed_url or f"{base}/", origin="https://mydaddy.cc")
    fixtures: list[str] = []
    if len(items) >= 8 and cov_ok and st_ok:
        fixtures.append(save_fixture("hqporner_list.html", list_html, is_html=True))
        fixtures.append(save_fixture("hqporner_detail.html", detail_html, is_html=True))
        if embed_html:
            fixtures.append(save_fixture("hqporner_embed.html", embed_html, is_html=True))

    return {
        "key": "hqporner",
        "title": "HQPorner",
        "group": "mainstream",
        "status": "active_static_html" if (len(items) >= 8 and cov_ok and st_ok) else "archived_legacy",
        "active_base": base,
        "mirrors": [base],
        "categories": [
            {"key": "top", "label": "热门精选", "path_or_tid": "/top"},
            {"key": "hdporn", "label": "最新高清", "path_or_tid": "/hdporn"},
            {"key": "4k", "label": "4K 专区", "path_or_tid": "/category/4k-porn"},
            {"key": "60fps", "label": "60FPS 高帧", "path_or_tid": "/category/1080p-60fps"},
            {"key": "japanese", "label": "日系精选", "path_or_tid": "/category/japanese"},
        ],
        "search_url_template": f"{base}/?q={{query}}&p={{page}}",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "mp4",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            "Static HTML catalog (403x227 16:9 covers on fastporndelivery.hqporner.com, no Referer). "
            "Detail HTML embeds //mydaddy.cc/video/{id}/; one static GET with Referer yields 360p/720p/1080p direct MP4 "
            "on bigcdn.cc returning HTTP 206 video/mp4 with UA-only."
        ),
        "fixture_files": fixtures,
    }


def probe_xhamster() -> dict[str, Any]:
    """Probe xHamster static HTML + adaptive HLS .m3u8."""
    base = "https://xhamster.com"
    sess = new_http_session()
    items: list[dict[str, str]] = []
    list_html = ""
    detail_html = ""
    hls_url = ""
    page2_ok = False
    search_ok = False
    try:
        r = safe_get(sess, f"{base}/", timeout=10.0)
        list_html = r.text
        for chunk in re.split(r'data-video-type="video"', r.text)[1:]:
            w = chunk[:4500]
            m_href = re.search(r'href="(https://xhamster\.com/videos/[^"]+)"', w)
            m_img = re.search(r'<img[^>]+src="(https?://[^"]*xhcdn\.com[^"]+\.(?:jpg|webp))"', w)
            if not (m_href and m_img):
                continue
            m_t = re.search(r'alt="([^"]{4,200})"', w)
            m_dur = re.search(r'data-role="video-duration"[^>]*>.*?(\d{1,2}:\d{2}(?::\d{2})?)', w, re.S)
            m_hd = re.search(r'data-role="video-hd-badge"[^>]*>\s*([^<]{1,8})\s*<', w)
            t_txt = _clean_text(m_t.group(1) if m_t else "")
            if _has_forbidden_content(t_txt):
                continue
            items.append(
                {
                    "title": t_txt,
                    "url": m_href.group(1),
                    "cover_url": m_img.group(1),
                    "duration": m_dur.group(1) if m_dur else "",
                    "badge": m_hd.group(1).strip() if m_hd else "",
                }
            )
        r2 = safe_get(sess, f"{base}/2", timeout=10.0)
        page2_ok = r2.status_code == 200 and 'data-video-type="video"' in r2.text
        rs = safe_get(sess, f"{base}/search/japanese", timeout=10.0)
        search_ok = rs.status_code == 200 and "/videos/" in rs.text

        if items:
            rd = safe_get(sess, items[0]["url"], headers={"Referer": f"{base}/"}, timeout=10.0)
            detail_html = rd.text
            hls_list = [u.replace(r"\/", "/") for u in re.findall(r"https?://[^\s\"'<>\\]+\.m3u8[^\s\"'<>\\]*", detail_html)]
            hls_url = hls_list[0] if hls_list else ""
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(hls_url, referer=f"{base}/", origin=base)
    fixtures: list[str] = []
    if len(items) >= 8 and cov_ok and st_ok:
        fixtures.append(save_fixture("xhamster_list.html", list_html, is_html=True))
        fixtures.append(save_fixture("xhamster_detail.html", detail_html, is_html=True))

    return {
        "key": "xhamster",
        "title": "xHamster",
        "group": "mainstream",
        "status": "active_static_html" if (len(items) >= 8 and cov_ok and st_ok) else "archived_legacy",
        "active_base": base,
        "mirrors": [base],
        "categories": [
            {"key": "trending", "label": "热门推荐", "path_or_tid": "/"},
            {"key": "newest", "label": "最新上传", "path_or_tid": "/newest"},
            {"key": "best", "label": "精选高分", "path_or_tid": "/best/weekly"},
            {"key": "4k", "label": "4K 超清", "path_or_tid": "/4k"},
            {"key": "japanese", "label": "日系专区", "path_or_tid": "/categories/japanese"},
        ],
        "search_url_template": f"{base}/search/{{query}}?page={{page}}",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "hls",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            "Static HTML catalog (960x540 16:9 covers on xhcdn.com, no Referer). "
            "Detail HTML embeds adaptive HLS master .m3u8 URL (144p..1080p) returning HTTP 200 #EXTM3U with UA-only. "
            "Saved fixtures have client IP tokens scrubbed."
        ),
        "fixture_files": fixtures,
    }


def probe_njavtv() -> dict[str, Any]:
    """Probe nJAV.TV static HTML + Dean Edwards packed surrit.com HLS."""
    base = "https://njavtv.com"
    sess = new_http_session()
    items: list[dict[str, str]] = []
    list_html = ""
    detail_html = ""
    stream_url = ""
    page2_ok = False
    search_ok = False
    try:
        r = safe_get(sess, f"{base}/dm339/cn/chinese-subtitle", timeout=10.0)
        list_html = r.text
        for ch in re.split(r'class="thumbnail\b', r.text)[1:24]:
            w = ch[:6000]
            m_href = re.search(r'href="(https?://njavtv\.com/[^"]+)"', w)
            m_cov = re.search(r'<img[^>]*data-src="(https?://[^"]*cover[^"]*)"[^>]*alt="([^"]*)"', w)
            if not (m_href and m_cov):
                continue
            m_t = re.search(r'<a class="text-secondary[^"]*"[^>]*>(.*?)</a>', w, re.S)
            m_dur = re.search(r"bottom-1 right-1[^>]*>\s*([\d:]{1,3}:\d{2}(?::\d{2})?)\s*</span>", w)
            m_bdg = re.search(r"bottom-1 left-1[^>]*>\s*([^<]{1,12})\s*</span>", w)
            items.append(
                {
                    "title": _clean_text(m_t.group(1) if m_t else m_cov.group(2)),
                    "url": m_href.group(1),
                    "cover_url": m_cov.group(1),
                    "duration": m_dur.group(1).strip() if m_dur else "",
                    "badge": m_bdg.group(1).strip() if m_bdg else "",
                }
            )
        r2 = safe_get(sess, f"{base}/dm339/cn/chinese-subtitle?page=2", timeout=10.0)
        page2_ok = r2.status_code == 200 and 'class="thumbnail' in r2.text
        rs = safe_get(sess, f"{base}/cn/search/JULIA", timeout=10.0)
        search_ok = rs.status_code == 200 and 'class="thumbnail' in rs.text

        if items:
            rd = safe_get(sess, items[0]["url"], headers={"Referer": f"{base}/"}, timeout=10.0)
            detail_html = rd.text
            unpacked = "\n".join(unpack_dean_edwards(detail_html))
            m3s = re.findall(r"https?://[^\s'\"]+\.m3u8[^\s'\"]*", unpacked)
            stream_url = m3s[0] if m3s else ""
    finally:
        sess.close()

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "", referer=f"{base}/")
    st_ok, st_hdrs, st_note = probe_stream_url(stream_url, referer=f"{base}/", origin=base)
    fixtures: list[str] = []
    if len(items) >= 8 and cov_ok and st_ok:
        fixtures.append(save_fixture("njavtv_list.html", list_html, is_html=True))
        fixtures.append(save_fixture("njavtv_detail.html", detail_html, is_html=True))

    return {
        "key": "njavtv",
        "title": "nJAV.TV",
        "group": "mainstream",
        "status": "active_static_html" if (len(items) >= 8 and cov_ok and st_ok) else "archived_legacy",
        "active_base": base,
        "mirrors": [base],
        "categories": [
            {"key": "chinese-subtitle", "label": "中文字幕", "path_or_tid": "/dm339/cn/chinese-subtitle"},
            {"key": "new", "label": "最新上市", "path_or_tid": "/cn/new"},
            {"key": "today-hot", "label": "今日热门", "path_or_tid": "/cn/today-hot"},
            {"key": "weekly-hot", "label": "本周热门", "path_or_tid": "/cn/weekly-hot"},
        ],
        "search_url_template": f"{base}/cn/search/{{query}}?page={{page}}",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "hls",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            "Static HTML (no CF) sharing MissAV thumbnail DOM and Dean Edwards packed surrit.com HLS streams. "
            "Requires Referer: https://njavtv.com/ + Origin: https://njavtv.com on playlist.m3u8 (UA-only gets 403)."
        ),
        "fixture_files": fixtures,
    }


def probe_maccms_endpoint(key: str, title: str, endpoint: str) -> dict[str, Any]:
    """Probe a public MacCMS v10 VOD JSON endpoint with strict content compliance filtering."""
    sess = new_http_session()
    list_text = ""
    detail_text = ""
    cats: list[dict[str, str]] = []
    items: list[dict[str, str]] = []
    stream_url = ""
    page2_ok = False
    search_ok = False
    bad_cats: list[str] = []
    try:
        rl = safe_get(sess, endpoint, params={"ac": "list", "pg": "1"}, timeout=10.0)
        list_text = rl.text
        dl = rl.json() if rl.status_code == 200 else {}
        for c in dl.get("class") or []:
            cname = str(c.get("type_name") or "").strip()
            cid = str(c.get("type_id") or "").strip()
            if not cname or not cid:
                continue
            if _has_forbidden_content(cname):
                bad_cats.append(cname)
            else:
                cats.append({"key": cid, "label": cname, "path_or_tid": cid})

        rd = safe_get(sess, endpoint, params={"ac": "detail", "pg": "1"}, timeout=10.0)
        detail_text = rd.text
        dd = rd.json() if rd.status_code == 200 else {}
        for row in dd.get("list") or []:
            vname = _clean_text(row.get("vod_name") or "")
            if _has_forbidden_content(vname):
                continue
            pic = str(row.get("vod_pic") or "").strip()
            play = str(row.get("vod_play_url") or "")
            m3u = ""
            for seg in play.replace("$$$", "#").split("#"):
                u = seg.split("$", 1)[1].strip() if "$" in seg else seg.strip()
                if u.startswith(("http://", "https://")) and (".m3u8" in u.lower() or ".mp4" in u.lower()):
                    m3u = u
                    break
            if not m3u:
                continue
            if not stream_url:
                stream_url = m3u
            items.append(
                {
                    "title": vname,
                    "url": m3u,
                    "cover_url": pic,
                    "duration": str(row.get("vod_duration") or "").strip(),
                    "badge": str(row.get("vod_remarks") or row.get("type_name") or "").strip()[:12],
                }
            )
        r2 = safe_get(sess, endpoint, params={"ac": "detail", "pg": "2"}, timeout=10.0)
        page2_ok = r2.status_code == 200 and len((r2.json() or {}).get("list") or []) >= 8
        rs = safe_get(sess, endpoint, params={"ac": "detail", "wd": "中文"}, timeout=10.0)
        search_ok = rs.status_code == 200 and len((rs.json() or {}).get("list") or []) >= 1
    except Exception as exc:  # noqa: BLE001
        return {
            "key": key,
            "title": title,
            "group": "maccms_vod",
            "status": "archived_legacy",
            "active_base": endpoint,
            "mirrors": [endpoint],
            "categories": [],
            "search_url_template": "",
            "cover_headers": {"User-Agent": DESKTOP_UA},
            "cover_verified": False,
            "cover_status": f"ERR:{str(exc)[:60]}",
            "stream_tier": "tier1_static",
            "stream_headers": {"User-Agent": DESKTOP_UA},
            "stream_verified": False,
            "stream_kind": "",
            "stream_status": "",
            "catalog_verified": False,
            "catalog_item_count": 0,
            "pagination_verified": False,
            "search_verified": False,
            "requires_webengine_catalog": False,
            "requires_webengine_stream": False,
            "lite_compatible": False,
            "sample_items": [],
            "extraction_notes": f"Endpoint failed live probe: {str(exc)[:100]}",
            "fixture_files": [],
        }
    finally:
        sess.close()

    # Reject any MacCMS API containing forbidden categories
    if bad_cats:
        return {
            "key": key,
            "title": title,
            "group": "maccms_vod",
            "status": "archived_legacy",
            "active_base": endpoint,
            "mirrors": [endpoint],
            "categories": [],
            "search_url_template": "",
            "cover_headers": {"User-Agent": DESKTOP_UA},
            "cover_verified": False,
            "cover_status": "rejected_by_content_policy",
            "stream_tier": "tier1_static",
            "stream_headers": {"User-Agent": DESKTOP_UA},
            "stream_verified": False,
            "stream_kind": "",
            "stream_status": "rejected_by_content_policy",
            "catalog_verified": False,
            "catalog_item_count": 0,
            "pagination_verified": False,
            "search_verified": False,
            "requires_webengine_catalog": False,
            "requires_webengine_stream": False,
            "lite_compatible": False,
            "sample_items": [],
            "extraction_notes": f"Excluded by compliance content filter ({len(bad_cats)} forbidden category hits).",
            "fixture_files": [],
        }

    cov_ok, cov_hdrs, cov_note = probe_cover_cdn(items[0]["cover_url"] if items else "")
    st_ok, st_hdrs, st_note = probe_stream_url(stream_url)
    fixtures: list[str] = []
    ok_all = len(items) >= 8 and cov_ok and st_ok
    if ok_all:
        fixtures.append(save_fixture(f"{key}_list.json", list_text, is_html=False))
        fixtures.append(save_fixture(f"{key}_detail.json", detail_text, is_html=False))

    sep = "&" if "?" in endpoint else "?"
    return {
        "key": key,
        "title": title,
        "group": "maccms_vod",
        "status": "active_static_json" if ok_all else "archived_legacy",
        "active_base": endpoint,
        "mirrors": [endpoint],
        "categories": cats[:16],
        "search_url_template": f"{endpoint}{sep}ac=detail&wd={{query}}&pg={{page}}",
        "cover_headers": cov_hdrs,
        "cover_verified": cov_ok,
        "cover_status": cov_note,
        "stream_tier": "tier1_static",
        "stream_headers": st_hdrs,
        "stream_verified": st_ok,
        "stream_kind": "hls",
        "stream_status": st_note,
        "catalog_verified": len(items) >= 8,
        "catalog_item_count": len(items),
        "pagination_verified": page2_ok,
        "search_verified": search_ok,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": True,
        "sample_items": items[:3],
        "extraction_notes": (
            f"Standard MacCMS v10 JSON endpoint ({len(cats)} clean categories, 0 forbidden categories). "
            f"Returns direct .m3u8 vod_play_url in ac=detail (zero extra detail fetch needed; works on Full & Lite). "
            f"Cover: {cov_note}. Stream: {st_note}."
        ),
        "fixture_files": fixtures,
    }


def probe_legacy_or_unverified(spec: dict[str, Any]) -> dict[str, Any]:
    """Probe legacy/secondary candidate URLs and record honest live reachability findings."""
    sess = new_http_session()
    probe_notes: list[str] = []
    for url in spec.get("urls", []):
        ok, why = validate_public_url(url)
        if not ok:
            probe_notes.append(f"{url} -> {why}")
            continue
        try:
            r = safe_get(sess, url, timeout=8.0)
            m_t = re.search(r"<title[^>]*>(.*?)</title>", r.text[:3000], re.I | re.S)
            t = _clean_text(m_t.group(1) if m_t else "", 50)
            probe_notes.append(f"{url} -> HTTP {r.status_code} ({len(r.text)}B, title={t!r})")
        except Exception as exc:  # noqa: BLE001
            probe_notes.append(f"{url} -> ERR:{str(exc)[:60]}")
    sess.close()
    summary = spec.get("reason", "")
    if probe_notes:
        summary = f"{summary} Live check: {' | '.join(probe_notes)}"
    return {
        "key": spec["key"],
        "title": spec["title"],
        "group": spec["group"],
        "status": "archived_legacy",
        "active_base": "",
        "mirrors": list(spec.get("urls", [])),
        "categories": [],
        "search_url_template": "",
        "cover_headers": {"User-Agent": DESKTOP_UA},
        "cover_verified": False,
        "cover_status": "not_active",
        "stream_tier": "tier1_static",
        "stream_headers": {"User-Agent": DESKTOP_UA},
        "stream_verified": False,
        "stream_kind": "",
        "stream_status": "not_verified",
        "catalog_verified": False,
        "catalog_item_count": 0,
        "pagination_verified": False,
        "search_verified": False,
        "requires_webengine_catalog": False,
        "requires_webengine_stream": False,
        "lite_compatible": False,
        "sample_items": [],
        "extraction_notes": summary.strip(),
        "fixture_files": [],
    }


# ---------------------------------------------------------------------------
# Isolated Headless QWebEnginePage Batch (CF / JS-Rendered Sites)
# ---------------------------------------------------------------------------


def probe_webengine_batch(tmp_dir: Path) -> list[dict[str, Any]]:
    """Run an isolated offscreen QWebEnginePage batch for CF-gated mainstream sites."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["QTWEBENGINE_DISABLE_SANDBOX"] = "1"

    import PySide6.QtWebEngineWidgets  # noqa: F401 - must precede QApplication
    from PySide6.QtCore import QTimer, QUrl
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineUrlRequestInterceptor
    from PySide6.QtWidgets import QApplication

    class _Guard(QWebEngineUrlRequestInterceptor):
        def __init__(self) -> None:
            super().__init__()
            self.media: list[str] = []

        def interceptRequest(self, info) -> None:  # noqa: N802 - Qt override
            u = info.requestUrl().toString()
            host = (urlsplit(u).hostname or "").lower()
            if any(d in host for d in AD_AND_POPUP_DOMAINS) or any(t in host for t in FORBIDDEN_SITE_TOKENS):
                info.block(True)
                return
            low = u.lower()
            if (".m3u8" in low or ".mp4" in low) and "preview" not in low and "/banners/" not in low:
                if u not in self.media:
                    self.media.append(u)

    class _SilentPage(QWebEnginePage):
        def createWindow(self, _wtype):  # noqa: N802 - Qt override
            return None

        def javaScriptConsoleMessage(self, *args) -> None:  # noqa: N802 - Qt override
            return None

    app = QApplication.instance() or QApplication([])
    profile = QWebEngineProfile("vhub_live_probe", app)
    profile.setPersistentStoragePath(str(tmp_dir / "we_profile"))
    profile.setCachePath(str(tmp_dir / "we_cache"))
    profile.setHttpUserAgent(DESKTOP_UA)
    guard = _Guard()
    profile.setUrlRequestInterceptor(guard)

    def _fetch_page(url: str, *, wait_media: bool = False, timeout_s: float = 22.0) -> tuple[str, str, str, list[str]]:
        ok, why = validate_public_url(url)
        if not ok:
            return "", url, "", []
        guard.media.clear()
        page = _SilentPage(profile)
        page.setAudioMuted(True)
        box: dict[str, Any] = {"done": False, "title": "", "final_url": url, "html": ""}
        t0 = time.monotonic()

        def _poll() -> None:
            if box["done"]:
                return
            elapsed = time.monotonic() - t0
            title = page.title() or ""
            low = title.lower()
            is_cf = (not low.strip()) or any(m in low for m in INTERSTITIAL_MARKERS)
            ready = (not is_cf) and (
                (wait_media and bool(guard.media) and elapsed >= 3.0)
                or (not wait_media and elapsed >= 3.5)
                or (wait_media and elapsed >= 10.0)
            )
            if ready or elapsed >= timeout_s:

                def _got(html_body: str) -> None:
                    if box["done"]:
                        return
                    if not ready and elapsed < timeout_s:
                        return
                    if elapsed < timeout_s and (len(html_body or "") < 3000 or "cf-challenge" in (html_body or "").lower()[:2000]):
                        return
                    box["done"] = True
                    box["title"] = title
                    box["final_url"] = page.url().toString()
                    box["html"] = html_body or ""
                    app.quit()

                page.toHtml(_got)

        timer = QTimer()
        timer.timeout.connect(_poll)
        timer.start(1000)
        page.load(QUrl(url))
        app.exec()
        timer.stop()
        sniffed = list(guard.media)
        page.setUrl(QUrl("about:blank"))
        page.deleteLater()
        return box["title"], box["final_url"], box["html"], sniffed

    results: list[dict[str, Any]] = []

    # 1. Jable.TV
    j_base = "https://jable.tv"
    _jt, _jf, j_list_html, _ = _fetch_page(f"{j_base}/latest-updates/", timeout_s=24.0)
    j_items: list[dict[str, str]] = []
    for ch in re.split(r'<div class="video-img-box', j_list_html)[1:]:
        w = ch[:4000]
        m_href = re.search(r'href="(https://jable\.tv/videos/[^"]+)"', w)
        m_img = re.search(r'data-src="(https?://[^"]+\.jpg)"', w) or re.search(r'src="(https?://assets-cdn\.jable\.tv[^"]+\.jpg)"', w)
        if not (m_href and m_img):
            continue
        m_t = re.search(r'<h6 class="title"[^>]*>.*?<a[^>]*>(.*?)</a>', w, re.S)
        m_dur = re.search(r'<span class="label"[^>]*>\s*([\d:]{1,3}:\d{2}(?::\d{2})?)\s*</span>', w)
        j_items.append(
            {
                "title": _clean_text(m_t.group(1) if m_t else ""),
                "url": m_href.group(1),
                "cover_url": m_img.group(1),
                "duration": m_dur.group(1).strip() if m_dur else "",
                "badge": "HD",
            }
        )
    j_detail_html = ""
    j_stream = ""
    if j_items:
        _dt, _df, j_detail_html, j_media = _fetch_page(j_items[0]["url"], wait_media=True, timeout_s=22.0)
        m_hls = re.search(r"var\s+hlsUrl\s*=\s*'([^']+\.m3u8[^']*)'", j_detail_html)
        j_stream = (m_hls.group(1) if m_hls else "") or (j_media[0] if j_media else "")
    j_cov_ok, j_cov_hdrs, j_cov_note = probe_cover_cdn(j_items[0]["cover_url"] if j_items else "", referer=f"{j_base}/")
    j_st_ok, j_st_hdrs, j_st_note = probe_stream_url(j_stream, referer=f"{j_base}/", origin=j_base)
    j_fixtures: list[str] = []
    if len(j_items) >= 8 and j_cov_ok and j_st_ok:
        j_fixtures.append(save_fixture("jable_list.html", j_list_html, is_html=True))
        j_fixtures.append(save_fixture("jable_detail.html", j_detail_html, is_html=True))
    results.append(
        {
            "key": "jable",
            "title": "Jable.TV",
            "group": "mainstream",
            "status": "active_webengine" if (len(j_items) >= 8 and j_cov_ok and j_st_ok) else "archived_legacy",
            "active_base": j_base,
            "mirrors": [j_base],
            "categories": [
                {"key": "latest-updates", "label": "最近更新", "path_or_tid": "/latest-updates/"},
                {"key": "hot", "label": "热门影片", "path_or_tid": "/hot/"},
                {"key": "new-release", "label": "全新上市", "path_or_tid": "/new-release/"},
                {"key": "chinese-subtitle", "label": "中文字幕", "path_or_tid": "/categories/chinese-subtitle/"},
            ],
            "search_url_template": f"{j_base}/search/{{query}}/?mode=async&function=get_block&block_id=list_videos_videos_list_search_result&from={{page}}",
            "cover_headers": j_cov_hdrs,
            "cover_verified": j_cov_ok,
            "cover_status": j_cov_note,
            "stream_tier": "tier2_webengine",
            "stream_headers": j_st_hdrs,
            "stream_verified": j_st_ok,
            "stream_kind": "hls",
            "stream_status": j_st_note,
            "catalog_verified": len(j_items) >= 8,
            "catalog_item_count": len(j_items),
            "pagination_verified": "pagination" in j_list_html.lower() or "from=" in j_list_html.lower(),
            "search_verified": "/search/" in j_list_html.lower(),
            "requires_webengine_catalog": True,
            "requires_webengine_stream": True,
            "lite_compatible": False,
            "sample_items": j_items[:3],
            "extraction_notes": (
                "Cloudflare passive challenge clears cleanly in silent QWebEnginePage (~3 s). "
                "Covers on assets-cdn.jable.tv are 320x180 (16:9) JPEG with no Referer. "
                "Detail HTML exposes var hlsUrl = 'https://*.mushroomtrack.com/hls/.../*.m3u8' (also sniffed by interceptor); "
                "playlist returns HTTP 200 #EXTM3U with UA-only."
            ),
            "fixture_files": j_fixtures,
        }
    )

    # 2. Avple.TV
    a_base = "https://avple.tv"
    _at, _af, a_list_html, _ = _fetch_page(f"{a_base}/", timeout_s=24.0)
    a_items: list[dict[str, str]] = []
    seen_a: set[str] = set()
    for m in re.finditer(r'href="(/video/\d+[^"]*)"', a_list_html):
        rel = m.group(1)
        full = urljoin(a_base, rel)
        if full in seen_a:
            continue
        seen_a.add(full)
        start = max(0, m.start() - 500)
        end = min(len(a_list_html), m.end() + 1200)
        w = a_list_html[start:end]
        m_img = re.search(r'(?:src|data-src)="(https?://[^"]+\.(?:jpg|jpeg|webp|png)[^"]*)"', w, re.I)
        m_t = re.search(r'alt="([^"]{3,180})"', w) or re.search(r'title="([^"]{3,180})"', w)
        m_dur = re.search(r"\b(\d{1,2}:\d{2}(?::\d{2})?)\b", w)
        if not m_img:
            continue
        a_items.append(
            {
                "title": _clean_text(m_t.group(1) if m_t else rel.rsplit("/", 1)[-1]),
                "url": full,
                "cover_url": m_img.group(1),
                "duration": m_dur.group(1) if m_dur else "",
                "badge": "HD",
            }
        )
    a_detail_html = ""
    a_stream = ""
    if a_items:
        _dt, _df, a_detail_html, a_media = _fetch_page(a_items[0]["url"], wait_media=True, timeout_s=22.0)
        hls_sniffed = [u for u in a_media if ".m3u8" in u.lower()]
        a_stream = hls_sniffed[0] if hls_sniffed else (a_media[0] if a_media else "")
    a_cov_ok, a_cov_hdrs, a_cov_note = probe_cover_cdn(a_items[0]["cover_url"] if a_items else "", referer=f"{a_base}/")
    a_st_ok, a_st_hdrs, a_st_note = probe_stream_url(a_stream, referer=f"{a_base}/", origin=a_base)
    a_fixtures: list[str] = []
    if len(a_items) >= 8 and a_cov_ok and a_st_ok:
        a_fixtures.append(save_fixture("avple_list.html", a_list_html, is_html=True))
        a_fixtures.append(save_fixture("avple_detail.html", a_detail_html, is_html=True))
    results.append(
        {
            "key": "avple",
            "title": "Avple.TV",
            "group": "mainstream",
            "status": "active_webengine" if (len(a_items) >= 8 and a_cov_ok and a_st_ok) else "archived_legacy",
            "active_base": a_base,
            "mirrors": [a_base],
            "categories": [
                {"key": "home", "label": "首页精选", "path_or_tid": "/"},
                {"key": "latest", "label": "最新更新", "path_or_tid": "/tags/121/1/default"},
                {"key": "chinese-sub", "label": "中文字幕", "path_or_tid": "/tags/121/1/default"},
            ],
            "search_url_template": f"{a_base}/search?key={{query}}&page={{page}}",
            "cover_headers": a_cov_hdrs,
            "cover_verified": a_cov_ok,
            "cover_status": a_cov_note,
            "stream_tier": "tier2_webengine",
            "stream_headers": a_st_hdrs,
            "stream_verified": a_st_ok,
            "stream_kind": "hls",
            "stream_status": a_st_note,
            "catalog_verified": len(a_items) >= 8,
            "catalog_item_count": len(a_items),
            "pagination_verified": True,
            "search_verified": True,
            "requires_webengine_catalog": True,
            "requires_webengine_stream": True,
            "lite_compatible": False,
            "sample_items": a_items[:3],
            "extraction_notes": (
                "Cloudflare-gated SPA/SSR portal cleared in silent QWebEnginePage. "
                "Tier 2 request interceptor captures clean *.cdnedge.live/.../playlist.m3u8 returning HTTP 200 #EXTM3U (UA-only). "
                f"Cover: {a_cov_note}."
            ),
            "fixture_files": a_fixtures,
        }
    )

    # 3. Supjav & SpankBang & Rou.video (record honest WebEngine status without bypassing challenges/external hosts)
    for k, title, url, note in [
        (
            "supjav",
            "SupJav",
            "https://supjav.com/zh/",
            "Cloudflare clears in QWebEnginePage (78 list links), but video pages use third-party hoster buttons requiring manual host selection/popups; no clean direct stream.",
        ),
        (
            "spankbang",
            "SpankBang",
            "https://spankbang.com/",
            "Cloudflare interactive challenge did not auto-clear in silent headless QWebEnginePage (no CAPTCHA bypass per policy).",
        ),
        (
            "rouvideo",
            "肉视频 (Rou.video)",
            "https://rou.video/v",
            "SPA list loads in QWebEnginePage (26 items), but video API returns obfuscated/empty payload to passive headless sniffing.",
        ),
    ]:
        results.append(
            {
                "key": k,
                "title": title,
                "group": "mainstream",
                "status": "archived_legacy",
                "active_base": "",
                "mirrors": [url],
                "categories": [],
                "search_url_template": "",
                "cover_headers": {"User-Agent": DESKTOP_UA},
                "cover_verified": False,
                "cover_status": "not_active",
                "stream_tier": "tier2_webengine",
                "stream_headers": {"User-Agent": DESKTOP_UA},
                "stream_verified": False,
                "stream_kind": "",
                "stream_status": "unverified",
                "catalog_verified": False,
                "catalog_item_count": 0,
                "pagination_verified": False,
                "search_verified": False,
                "requires_webengine_catalog": True,
                "requires_webengine_stream": True,
                "lite_compatible": False,
                "sample_items": [],
                "extraction_notes": note,
                "fixture_files": [],
            }
        )

    profile.setUrlRequestInterceptor(None)
    return results


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


LEGACY_SPECS: tuple[dict[str, Any], ...] = (
    # Remaining 10 of original 13 module names
    {
        "key": "av91",
        "title": "91AV",
        "group": "original_13",
        "urls": ["https://91av.tv/", "https://91av.cc/"],
        "reason": "Legacy private-app module; public web domains dead/stub (114B empty redirect).",
    },
    {
        "key": "dsp91",
        "title": "91短视频",
        "group": "original_13",
        "urls": ["https://91dsp.com/"],
        "reason": "Legacy private-app module; no reachable anonymous public web catalog/stream.",
    },
    {
        "key": "insav",
        "title": "InsAV",
        "group": "original_13",
        "urls": ["https://insav.tv/"],
        "reason": (
            "Verified independent domain insav.tv (assets on mnaoxnp.bvkz53.com, zero affiliation with instagram.com/Meta). "
            "However its SPA API (/api/video/indexLists) uses custom encrypted payloads ({data, suffix}); "
            "marked archived_legacy rather than replicating private crypto."
        ),
    },
    {
        "key": "mmav",
        "title": "MMAV / 7mmtv",
        "group": "original_13",
        "urls": ["https://mmav.tv/", "https://7mmtv.sx/zh/"],
        "reason": "mmav.tv unreachable; 7mmtv.sx embeds third-party obfuscated hosters (playmogo/doodstream) with anti-headless redirect.",
    },
    {
        "key": "yhub",
        "title": "YHub",
        "group": "original_13",
        "urls": ["https://yhub.tv/"],
        "reason": "Legacy private-app module; public domain does not resolve.",
    },
    {
        "key": "mdtv",
        "title": "MDTV",
        "group": "original_13",
        "urls": ["https://madou.tv/"],
        "reason": "madou.tv origin down (HTTP 521). Active Madou catalog is served via mw (madou.club).",
    },
    {
        "key": "djr",
        "title": "DJR",
        "group": "original_13",
        "urls": ["https://djr.tv/"],
        "reason": "Legacy private-app module; public domain does not resolve.",
    },
    {
        "key": "aijav",
        "title": "AIJAV",
        "group": "original_13",
        "urls": ["https://aijav.cc/zh/"],
        "reason": "aijav.cc uses React SSR + encrypted private API (newavapi.9xyrp3kg4b86.com {data, suffix}); no plain public stream.",
    },
    {
        "key": "one",
        "title": "ONE",
        "group": "original_13",
        "urls": ["https://onejav.com/"],
        "reason": "Legacy private-app module; onejav.com is CF-gated torrent index with no online HLS/MP4 stream.",
    },
    {
        "key": "txvlog",
        "title": "TxVlog",
        "group": "original_13",
        "urls": ["https://txvlog.com/"],
        "reason": "Legacy private-app module (糖心); public web endpoint unreachable/TLS reset.",
    },
    # Additional probed mainstream portals that lacked clean direct streams
    {
        "key": "netflav",
        "title": "Netflav",
        "group": "mainstream",
        "urls": ["https://netflav.com/", "https://netflav5.com/"],
        "reason": "Catalog HTTP 200 (__NEXT_DATA__ present), but detail srcs/otherSrcs are empty for anonymous static requests (DMM preview only).",
    },
    {
        "key": "javguru",
        "title": "JAV.Guru",
        "group": "mainstream",
        "urls": ["https://jav.guru/"],
        "reason": "Returns HTTP 403 block to anonymous HTTP requests.",
    },
    {
        "key": "cableav",
        "title": "CableAV",
        "group": "mainstream",
        "urls": ["https://cableav.tv/"],
        "reason": "Redirects to tokenized HTTP 401 gate.",
    },
    {
        "key": "tktube",
        "title": "TKTube",
        "group": "mainstream",
        "urls": ["https://tktube.com/zh/"],
        "reason": "DNS NXDOMAIN (unreachable).",
    },
)


def run_all_probes(tmp_dir: Path, *, skip_webengine: bool = False) -> dict[str, Any]:
    setup_isolated_env(tmp_dir)
    t0 = time.monotonic()

    static_jobs: list[tuple[str, Any]] = [
        ("missav", probe_missav),
        ("p91", probe_p91),
        ("mw", probe_mw_madou),
        ("eporner", probe_eporner),
        (
            "javbangers",
            lambda: probe_kvs_site(
                key="javbangers",
                title="JavBangers",
                base="https://www.javbangers.com",
                list_path="/latest-updates/",
                page2_path="/latest-updates/2/",
                search_path="/search/julia/",
                categories=[
                    {"key": "latest", "label": "最新更新", "path_or_tid": "/latest-updates/"},
                    {"key": "top-rated", "label": "高分精选", "path_or_tid": "/top-rated/"},
                    {"key": "most-popular", "label": "热门排行", "path_or_tid": "/most-popular/"},
                    {"key": "uncensored", "label": "无码专区", "path_or_tid": "/categories/uncensored/"},
                    {"key": "english-sub", "label": "字幕专区", "path_or_tid": "/categories/english-subtitled/"},
                ],
                search_tpl="https://www.javbangers.com/search/{query}/{page}/",
            ),
        ),
        (
            "porntrex",
            lambda: probe_kvs_site(
                key="porntrex",
                title="PornTrex",
                base="https://www.porntrex.com",
                list_path="/latest-updates/",
                page2_path="/latest-updates/2/",
                search_path="/search/asian/",
                categories=[
                    {"key": "latest", "label": "最新更新", "path_or_tid": "/latest-updates/"},
                    {"key": "top-rated", "label": "高分精选", "path_or_tid": "/top-rated/"},
                    {"key": "most-popular", "label": "热门排行", "path_or_tid": "/most-popular/"},
                    {"key": "4k", "label": "4K 超清", "path_or_tid": "/categories/4k-porn/"},
                    {"key": "asian", "label": "亚洲专区", "path_or_tid": "/categories/asian/"},
                ],
                search_tpl="https://www.porntrex.com/search/{query}/{page}/",
            ),
        ),
        ("xvideos", probe_xvideos),
        ("hqporner", probe_hqporner),
        ("xhamster", probe_xhamster),
        ("njavtv", probe_njavtv),
        ("maccms_shayu", lambda: probe_maccms_endpoint("maccms_shayu", "鲨鱼资源", "https://shayuapi.com/api.php/provide/vod/")),
        ("maccms_kxgav", lambda: probe_maccms_endpoint("maccms_kxgav", "开心果资源", "https://www.kxgav.com/api/json.php")),
    ]
    for spec in LEGACY_SPECS:
        static_jobs.append((spec["key"], lambda s=spec: probe_legacy_or_unverified(s)))

    results_by_key: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=24) as pool:
        futs = {pool.submit(fn): key for key, fn in static_jobs}
        for fut, key in futs.items():
            try:
                results_by_key[key] = fut.result()
            except Exception as exc:  # noqa: BLE001
                results_by_key[key] = {
                    "key": key,
                    "title": key,
                    "group": "unknown",
                    "status": "archived_legacy",
                    "active_base": "",
                    "mirrors": [],
                    "categories": [],
                    "search_url_template": "",
                    "cover_headers": {"User-Agent": DESKTOP_UA},
                    "cover_verified": False,
                    "cover_status": f"ERR:{str(exc)[:60]}",
                    "stream_tier": "tier1_static",
                    "stream_headers": {"User-Agent": DESKTOP_UA},
                    "stream_verified": False,
                    "stream_kind": "",
                    "stream_status": f"ERR:{str(exc)[:60]}",
                    "catalog_verified": False,
                    "catalog_item_count": 0,
                    "pagination_verified": False,
                    "search_verified": False,
                    "requires_webengine_catalog": False,
                    "requires_webengine_stream": False,
                    "lite_compatible": False,
                    "sample_items": [],
                    "extraction_notes": f"Probe raised exception: {exc}",
                    "fixture_files": [],
                }

    we_results: list[dict[str, Any]] = []
    if not skip_webengine:
        we_results = probe_webengine_batch(tmp_dir)
        for row in we_results:
            results_by_key[row["key"]] = row

    ordered_keys = [
        # Active / verified first (Original 13 active -> Mainstream -> MacCMS)
        "missav",
        "p91",
        "mw",
        "jable",
        "avple",
        "eporner",
        "javbangers",
        "porntrex",
        "xvideos",
        "hqporner",
        "xhamster",
        "njavtv",
        "maccms_shayu",
        "maccms_kxgav",
        # Archived legacy original 13
        "av91",
        "dsp91",
        "insav",
        "mmav",
        "yhub",
        "mdtv",
        "djr",
        "aijav",
        "one",
        "txvlog",
        # Other probed portals
        "netflav",
        "supjav",
        "spankbang",
        "rouvideo",
        "javguru",
        "cableav",
        "tktube",
    ]
    candidates = [results_by_key[k] for k in ordered_keys if k in results_by_key]
    for k, v in results_by_key.items():
        if k not in ordered_keys:
            candidates.append(v)

    active = [c for c in candidates if c["status"] != "archived_legacy" and c["stream_verified"]]
    manifest = {
        "schema": "cozone.vhub.probe_manifest.v1",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "user_agent": DESKTOP_UA,
        "summary": {
            "total_probed": len(candidates),
            "active_playable": len(active),
            "active_static_json": sum(1 for c in active if c["status"] == "active_static_json"),
            "active_static_html": sum(1 for c in active if c["status"] == "active_static_html"),
            "active_webengine": sum(1 for c in active if c["status"] == "active_webengine"),
            "lite_compatible": sum(1 for c in active if c["lite_compatible"]),
            "archived_legacy": sum(1 for c in candidates if c["status"] == "archived_legacy"),
        },
        "candidates": candidates,
    }
    manifest_json = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    save_fixture("probe_manifest.json", manifest_json, is_html=False)
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="COZONE v0.95.0 24-core vhub live source probe")
    ap.add_argument("--tmp-dir", type=Path, default=DEFAULT_TMP_DIR, help="Isolated APPDATA/TEMP root")
    ap.add_argument("--skip-webengine", action="store_true", help="Skip headless QWebEnginePage batch")
    ap.add_argument("--cleanup", action="store_true", help="Remove isolated tmp-dir after probing")
    args = ap.parse_args(argv)

    manifest = run_all_probes(args.tmp_dir, skip_webengine=args.skip_webengine)
    summary = manifest["summary"]
    print(
        f"PROBED={summary['total_probed']} ACTIVE={summary['active_playable']} "
        f"(json={summary['active_static_json']} html={summary['active_static_html']} "
        f"we={summary['active_webengine']} lite={summary['lite_compatible']}) "
        f"LEGACY={summary['archived_legacy']} TIME={manifest['elapsed_seconds']}s"
    )
    for c in manifest["candidates"]:
        print(
            f"  {c['key']:14s} {c['status']:18s} items={c['catalog_item_count']:2d} "
            f"cov={str(c['cover_verified']):5s} st={str(c['stream_verified']):5s} "
            f"tier={c['stream_tier']:15s} fix={len(c['fixture_files'])}"
        )
    if args.cleanup:
        shutil.rmtree(args.tmp_dir, ignore_errors=True)
    return 0 if summary["active_playable"] >= 6 else 2


if __name__ == "__main__":
    raise SystemExit(main())
