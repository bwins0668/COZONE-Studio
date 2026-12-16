"""COZONE v1.1.7 Real Live-Network 25-Song Cross-Genre Playability & Cover Hydration Gate.

Exercises ``FreeMusicHub().resolve_stream(track, "hires")`` across a 25-song cross-genre
real-world test matrix (mixing synthetic ``seed_*`` IDs from For-You / Genre Radio, empty
``rid`` tracks, and live search queries), verifying:

- Mandatory sandboxed ``APPDATA`` / ``LOCALAPPDATA`` isolation (refuses real user
  ``AppData\\Roaming\\COZONE`` and ``D:\\cz93`` before importing or creating ``FreeMusicHub``).
- HTTP ``Range: bytes=0-63`` status in ``(200, 206)``.
- Fixed-length audio payload size ``>= 1_200_000`` bytes (blocks 481 KB 30s NetEase VIP
  previews and 960 KB QQ ``RS02`` 18s clips).
- Zero ``RS02`` 18s trial URLs or known preview clip URLs (including redirect targets).
- Valid audio header magic bytes (``fLaC``, ``ID3``, ``OggS``, ``ftyp``, ``RIFF``,
  WebM/EBML ``\\x1a\\x45\\xdf\\xa3``, MPEG/ADTS sync, DSF/DSDIFF/AIFF/APE/WavPack).
- ``resolve_track_cover_fast(title, artist)`` resolving a real HTTP cover image ``> 4 KB``
  with valid image magic bytes.

CLI:
    python -B -X utf8 tools/music_live_playability_audit.py \\
        --out D:\\cozone-build\\verify-117\\live-playability-report.json \\
        --min-play-rate 0.95 --min-cover-rate 0.92
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import ssl
import statistics
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
from urllib.parse import parse_qs, urljoin, urlsplit
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Constants & Defaults
# ---------------------------------------------------------------------------
SCHEMA_VERSION = 1
DEFAULT_QUALITY = "hires"
DEFAULT_MAX_WORKERS = 5
DEFAULT_MIN_PLAY_RATE = 0.95
DEFAULT_MIN_COVER_RATE = 0.92
MIN_FULL_TRACK_BYTES = 1_200_000
MIN_COVER_IMAGE_BYTES = 4096
DEFAULT_HTTP_TIMEOUT_S = 6.0
_MAX_COVER_DOWNLOAD_BYTES = 5 * 1024 * 1024
_RANGE_PROBE_BYTES = 64

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+|\*)", re.IGNORECASE)
_CONTENT_RANGE_STAR_RE = re.compile(r"bytes\s+\*/(\d+)", re.IGNORECASE)
_NORM_TOKEN_RE = re.compile(r"[\W_]+", re.UNICODE)

_TRIAL_URL_PATH_TOKENS: tuple[str, ...] = (
    "/rs02",
    "/404",
    "/404.mp3",
    "/404.flac",
    "/mp3-preview/",
)
_TRIAL_URL_HOST_TOKENS: tuple[str, ...] = (
    "audio-ssl.itunes.apple.com",
    "cdns-preview-",
    "cdnt-preview",
    "p.scdn.co",
)
_SPAM_TITLE_MARKERS: tuple[str, ...] = (
    "伴奏",
    "铃声",
    "翻唱",
    "karaoke",
    "dj版",
    "dj舞曲",
    "慢摇",
    "循环",
    "试听：",
    "试听:",
    "高潮片段",
)


# ---------------------------------------------------------------------------
# Mandatory Sandbox Guard (runs BEFORE importing/creating FreeMusicHub)
# ---------------------------------------------------------------------------
class SandboxViolationError(RuntimeError):
    """Raised when APPDATA or LOCALAPPDATA resolves outside an isolated sandbox."""


def _norm_path(raw: str | Path) -> str:
    expanded = os.path.expandvars(os.path.expanduser(str(raw)))
    resolved = Path(expanded).resolve(strict=False)
    return os.path.normcase(os.path.normpath(str(resolved)))


def _windows_shell_folder(csidl: int) -> str | None:
    if sys.platform != "win32":
        return None
    try:
        buf = ctypes.create_unicode_buffer(260)
        rc = ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf)
        if rc == 0 and buf.value:
            return _norm_path(buf.value)
    except Exception:
        return None
    return None


def _real_user_appdata_roots(env: Mapping[str, str]) -> tuple[set[str], set[str]]:
    roaming: set[str] = set()
    local: set[str] = set()
    for candidate_home in (
        Path.home(),
        Path(env["USERPROFILE"]) if env.get("USERPROFILE") else None,
        Path(os.environ["USERPROFILE"]) if os.environ.get("USERPROFILE") else None,
    ):
        if candidate_home is None:
            continue
        roaming.add(_norm_path(candidate_home / "AppData" / "Roaming"))
        local.add(_norm_path(candidate_home / "AppData" / "Local"))

    sh_roaming = _windows_shell_folder(26)  # CSIDL_APPDATA
    sh_local = _windows_shell_folder(28)  # CSIDL_LOCAL_APPDATA
    if sh_roaming:
        roaming.add(sh_roaming)
    if sh_local:
        local.add(sh_local)
    return roaming, local


def _is_under_root(path_norm: str, root_norm: str) -> bool:
    if path_norm == root_norm:
        return True
    sep = os.sep
    prefix = root_norm if root_norm.endswith(sep) else root_norm + sep
    return path_norm.startswith(prefix)


def _has_sandbox_marker(parts_lower: Sequence[str]) -> bool:
    for part in parts_lower:
        if any(tok in part for tok in ("sandbox", "pytest", "tmp", "temp", "audit")):
            return True
    return False


def _validate_single_sandbox_dir(var_name: str, raw_val: str | None, env: Mapping[str, str]) -> str:
    val = str(raw_val or "").strip()
    if not val:
        raise SandboxViolationError(
            f"Sandbox guard refused startup: {var_name} is missing or empty."
        )

    resolved_path = Path(os.path.expandvars(os.path.expanduser(val))).resolve(strict=False)
    norm = _norm_path(resolved_path)
    parts_lower = [p.lower().rstrip("\\/") for p in resolved_path.parts]

    prod_root = _norm_path(r"D:\cz93")
    if _is_under_root(norm, prod_root):
        raise SandboxViolationError(
            f"Sandbox guard refused startup: {var_name} points inside forbidden root ({resolved_path})."
        )

    for idx in range(len(parts_lower) - 1):
        if parts_lower[idx] == "appdata" and parts_lower[idx + 1] in ("roaming", "local"):
            tail = parts_lower[idx + 2 :]
            if not tail:
                raise SandboxViolationError(
                    f"Sandbox guard refused startup: {var_name} resolves to real user AppData ({resolved_path})."
                )
            if tail[0] in ("cozone", "omnigrab", "programs"):
                raise SandboxViolationError(
                    f"Sandbox guard refused startup: {var_name} targets real application data ({resolved_path})."
                )
            if parts_lower[idx + 1] == "roaming" and not _has_sandbox_marker(tail):
                raise SandboxViolationError(
                    f"Sandbox guard refused startup: {var_name} is inside AppData\\Roaming without sandbox "
                    f"isolation ({resolved_path})."
                )
            if parts_lower[idx + 1] == "local":
                if tail[0] == "temp":
                    if len(tail) < 2:
                        raise SandboxViolationError(
                            f"Sandbox guard refused startup: {var_name} must use a subdirectory inside Temp "
                            f"({resolved_path})."
                        )
                elif not _has_sandbox_marker(tail):
                    raise SandboxViolationError(
                        f"Sandbox guard refused startup: {var_name} is inside AppData\\Local outside a "
                        f"temp/sandbox path ({resolved_path})."
                    )

    roaming_roots, local_roots = _real_user_appdata_roots(env)
    for r_root in roaming_roots:
        if _is_under_root(norm, r_root):
            rel = os.path.relpath(norm, r_root)
            rel_parts = [p.lower() for p in Path(rel).parts if p not in (".", "")]
            if not rel_parts or not _has_sandbox_marker(rel_parts):
                raise SandboxViolationError(
                    f"Sandbox guard refused startup: {var_name} resolves to real user AppData\\Roaming "
                    f"({resolved_path})."
                )

    for l_root in local_roots:
        if _is_under_root(norm, l_root):
            rel = os.path.relpath(norm, l_root)
            rel_parts = [p.lower() for p in Path(rel).parts if p not in (".", "")]
            if not rel_parts:
                raise SandboxViolationError(
                    f"Sandbox guard refused startup: {var_name} resolves to real user AppData\\Local "
                    f"({resolved_path})."
                )
            if rel_parts[0] == "temp":
                if len(rel_parts) < 2:
                    raise SandboxViolationError(
                        f"Sandbox guard refused startup: {var_name} must point inside a Temp subdirectory "
                        f"({resolved_path})."
                    )
            elif not _has_sandbox_marker(rel_parts):
                raise SandboxViolationError(
                    f"Sandbox guard refused startup: {var_name} resolves inside real user AppData\\Local "
                    f"({resolved_path})."
                )

    return str(resolved_path)


def assert_sandbox_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Enforce mandatory sandbox isolation for APPDATA and LOCALAPPDATA."""
    target_env = os.environ if env is None else env
    checked_appdata = _validate_single_sandbox_dir("APPDATA", target_env.get("APPDATA"), target_env)
    checked_local = _validate_single_sandbox_dir(
        "LOCALAPPDATA", target_env.get("LOCALAPPDATA"), target_env
    )
    return {"APPDATA": checked_appdata, "LOCALAPPDATA": checked_local}


# ---------------------------------------------------------------------------
# 25-Song Cross-Genre Real-World Test Matrix
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class AuditSongSpec:
    index: int
    title: str
    artist: str
    genre: str
    mode: str  # "seed_id" | "empty_rid" | "search_query"
    source: str
    seed_rid: str
    duration_hint_s: int = 210


LIVE_PLAYABILITY_MATRIX: tuple[AuditSongSpec, ...] = (
    AuditSongSpec(1, "Ditto", "NewJeans", "K-Pop", "seed_id", "wy", "seed_kpop_01", 185),
    AuditSongSpec(2, "大鱼", "周深", "C-Pop", "seed_id", "wy", "seed_cpop_02", 313),
    AuditSongSpec(3, "红豆", "王菲", "C-Pop", "empty_rid", "qq", "", 255),
    AuditSongSpec(4, "晴天", "周杰伦", "Mandopop VIP", "search_query", "qq", "", 269),
    AuditSongSpec(5, "Hotel California", "Eagles", "Classic Rock", "seed_id", "wy", "seed_rock_05", 391),
    AuditSongSpec(6, "My Jinji", "落日飞车", "Indie", "seed_id", "wy", "seed_indie_06", 398),
    AuditSongSpec(7, "Weird Fishes/Arpeggi", "Radiohead", "Alt Rock", "empty_rid", "wy", "", 318),
    AuditSongSpec(8, "Time", "Hans Zimmer", "OST Score", "seed_id", "wy", "seed_ost_08", 275),
    AuditSongSpec(9, "杀死那个石家庄人", "万能青年旅店", "Chinese Rock", "seed_id", "wy", "seed_cnrock_09", 344),
    AuditSongSpec(10, "大风吹", "草东没有派对", "Indie Rock", "empty_rid", "wy", "", 236),
    AuditSongSpec(11, "渡口", "蔡琴", "Audiophile Vocal", "search_query", "wy", "", 210),
    AuditSongSpec(12, "Symphony No. 5", "Gustav Mahler", "Classical", "seed_id", "wy", "seed_classical_12", 720),
    AuditSongSpec(13, "First Love", "宇多田ヒカル", "J-Pop", "empty_rid", "wy", "", 257),
    AuditSongSpec(14, "Plastic Love", "竹内まりや", "City Pop", "seed_id", "wy", "seed_citypop_14", 293),
    AuditSongSpec(15, "青花瓷", "周杰伦", "Guofeng", "search_query", "qq", "", 239),
    AuditSongSpec(16, "富士山下", "陈奕迅", "Cantopop", "empty_rid", "qq", "", 259),
    AuditSongSpec(17, "Take Five", "Dave Brubeck", "Jazz", "seed_id", "wy", "seed_jazz_17", 324),
    AuditSongSpec(18, "红莲华", "LiSA", "ACG", "empty_rid", "wy", "", 237),
    AuditSongSpec(19, "Bohemian Rhapsody", "Queen", "Rock", "search_query", "wy", "", 354),
    AuditSongSpec(20, "Instant Crush", "Daft Punk", "Electronic", "seed_id", "wy", "seed_electronic_20", 337),
    AuditSongSpec(21, "Blinding Lights", "The Weeknd", "R&B/Pop", "search_query", "wy", "", 200),
    AuditSongSpec(22, "成都", "赵雷", "Folk", "empty_rid", "wy", "", 328),
    AuditSongSpec(23, "七里香", "周杰伦", "Mandopop", "search_query", "qq", "", 299),
    AuditSongSpec(24, "Super Shy", "NewJeans", "K-Pop", "empty_rid", "wy", "", 155),
    AuditSongSpec(25, "夜曲", "周杰伦", "Mandopop", "seed_id", "qq", "seed_mandopop_25", 226),
)


# ---------------------------------------------------------------------------
# Trial-Clip Detection & Audio / Image Magic Byte Verifiers
# ---------------------------------------------------------------------------
def is_trial_clip_url(url: str) -> tuple[bool, str]:
    """Return ``(is_trial, reason)`` if ``url`` matches a known trial/preview pattern."""
    raw = str(url or "").strip()
    if not raw:
        return False, ""
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    query_params = parse_qs(parsed.query or "", keep_blank_values=False)

    # QQ Music RS02 18-second trial clip pattern (host/path or fname/filename query param)
    if "/rs02" in path or path.startswith("rs02"):
        return True, "qq_rs02_trial_path"
    if host.endswith("stream.qqmusic.qq.com") and "rs02" in path:
        return True, "qq_rs02_trial_stream"
    for key in ("fname", "filename", "file", "song"):
        for val in query_params.get(key, ()):
            if str(val).strip().lower().startswith("rs02"):
                return True, f"qq_rs02_query_{key}"

    for token in _TRIAL_URL_PATH_TOKENS:
        if token in path:
            return True, f"trial_path_{token.strip('/')}"

    for htok in _TRIAL_URL_HOST_TOKENS:
        if htok in host:
            return True, f"preview_host_{htok}"

    if "mzstatic.com" in host and path.endswith((".m4a", ".mp3", ".aac")):
        return True, "itunes_preview_mzstatic"

    return False, ""


def _is_mpeg_or_adts_sync(data: bytes) -> tuple[bool, str]:
    """Check raw MPEG Layer I/II/III or AAC ADTS frame sync header."""
    if len(data) < 2:
        return False, ""
    # Skip up to 32 leading NUL padding bytes occasionally present before first MP3 sync frame
    idx = 0
    limit = min(len(data) - 2, 32)
    while idx < limit and data[idx] == 0x00:
        idx += 1
    if idx + 1 >= len(data):
        return False, ""

    b0 = data[idx]
    b1 = data[idx + 1]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return False, ""

    # AAC ADTS sync: 12-bit 0xFFF sync + layer == 00 -> b1 in {0xF0, 0xF1, 0xF8, 0xF9}
    if (b1 & 0xF6) == 0xF0:
        if idx + 2 < len(data):
            b2 = data[idx + 2]
            sf_idx = (b2 >> 2) & 0x0F
            if sf_idx == 0x0F:
                return False, ""
        return True, "aac"

    # MPEG Audio frame header: version != 01 (reserved), layer != 00 (reserved)
    version_bits = (b1 >> 3) & 0x03
    layer_bits = (b1 >> 1) & 0x03
    if version_bits == 0x01 or layer_bits == 0x00:
        return False, ""
    if idx + 2 < len(data):
        b2 = data[idx + 2]
        bitrate_idx = (b2 >> 4) & 0x0F
        sample_rate_idx = (b2 >> 2) & 0x03
        if bitrate_idx == 0x0F or sample_rate_idx == 0x03:
            return False, ""
    return True, "mp3"


def detect_audio_magic(head: bytes) -> tuple[bool, str]:
    """Verify leading bytes match a real audio container/codec header magic."""
    if not head or len(head) < 4:
        return False, ""

    # Reject obvious text/markup/image payloads immediately
    stripped = head.lstrip()
    if stripped.startswith((b"<!DOCTYPE", b"<!doctype", b"<html", b"<HTML", b"<?xml", b"{", b"[")):
        return False, ""
    if head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")):
        return False, ""

    if head.startswith(b"fLaC"):
        return True, "flac"
    if head.startswith(b"ID3"):
        return True, "mp3"
    if head.startswith(b"OggS"):
        return True, "ogg"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        # Reject HEIF/AVIF images disguised as ISO BMFF
        brand_window = head[8:16].lower()
        if any(img_brand in brand_window for img_brand in (b"avif", b"avis", b"heic", b"heix", b"mif1")):
            return False, ""
        return True, "m4a"
    if head.startswith(b"RIFF"):
        if len(head) >= 12 and head[8:12] == b"WEBP":
            return False, ""
        if len(head) < 12 or head[8:12] in (b"WAVE", b"RMID", b"CDDA"):
            return True, "wav"
        return False, ""
    if head.startswith(b"RF64"):
        return True, "wav"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return True, "webm"
    if head.startswith(b"DSD "):
        return True, "dsf"
    if head.startswith(b"FRM8"):
        return True, "dff"
    if head.startswith(b"FORM") and (len(head) < 12 or head[8:12] in (b"AIFF", b"AIFC")):
        return True, "aiff"
    if head.startswith(b"MAC "):
        return True, "ape"
    if head.startswith(b"wvpk"):
        return True, "wv"

    ok_sync, sync_codec = _is_mpeg_or_adts_sync(head)
    if ok_sync:
        return True, sync_codec
    return False, ""


def detect_image_magic(data: bytes) -> tuple[bool, str]:
    """Verify binary bytes match a real raster image header."""
    if not data or len(data) < 12:
        return False, ""
    if data.startswith(b"\xff\xd8\xff"):
        return True, "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True, "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True, "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True, "gif"
    if data[4:8] == b"ftyp" and any(
        tok in data[8:16].lower() for tok in (b"avif", b"avis", b"heic", b"mif1")
    ):
        return True, "avif"
    if data.startswith(b"BM"):
        return True, "bmp"
    return False, ""


# ---------------------------------------------------------------------------
# HTTP Range Audio Stream & Cover Image Probers
# ---------------------------------------------------------------------------
def _parse_total_bytes(status: int, headers: Mapping[str, str]) -> tuple[int | None, bool]:
    """Extract ``(total_bytes, fixed_length)`` from HTTP 200/206/416 response headers."""
    lower_hdrs = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    cr = lower_hdrs.get("content-range", "")
    if cr:
        m = _CONTENT_RANGE_TOTAL_RE.search(cr)
        if m:
            raw_tot = m.group(1)
            if raw_tot != "*" and raw_tot.isdigit():
                return int(raw_tot), True
            return None, False
        m_star = _CONTENT_RANGE_STAR_RE.search(cr)
        if m_star and m_star.group(1).isdigit():
            return int(m_star.group(1)), True

    if status == 200:
        cl = lower_hdrs.get("content-length", "")
        if cl.isdigit():
            return int(cl), True
    return None, False


class _RedirectToTrialClipError(RuntimeError):
    """Raised when an HTTP redirect targets a trial/preview URL."""

    def __init__(self, target_url: str, reason: str, status: int) -> None:
        super().__init__(f"redirect_trial_clip:{reason}")
        self.target_url = target_url
        self.reason = reason
        self.status = status


class _TrialAwareRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Abort redirects immediately if the redirect target is a trial/preview URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, str(newurl or ""))
        is_trial, reason = is_trial_clip_url(target)
        if is_trial:
            raise _RedirectToTrialClipError(target, reason, int(code or 302))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_url_opener(url: str, *, block_trial_redirects: bool = False) -> urllib.request.OpenerDirector:
    host = (urlsplit(url).hostname or "").lower()
    ctx = ssl.create_default_context()
    handlers: list[Any] = [urllib.request.HTTPSHandler(context=ctx)]
    if block_trial_redirects:
        handlers.append(_TrialAwareRedirectHandler())
    if host in ("127.0.0.1", "localhost", "::1"):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _cover_request_headers(url: str) -> dict[str, str]:
    host = (urlsplit(url).hostname or "").lower()
    hdrs: dict[str, str] = {
        "User-Agent": _BROWSER_UA,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if host.endswith("gtimg.cn") or host.endswith("y.qq.com"):
        hdrs["Referer"] = "https://y.qq.com/"
    elif host.endswith("music.126.net") or host.endswith("163.com"):
        hdrs["Referer"] = "https://music.163.com/"
    elif host.endswith("kuwo.cn"):
        hdrs["Referer"] = "https://www.kuwo.cn/"
    elif "cnhifi" in host or "cnhires" in host:
        hdrs["Referer"] = "https://www.cnhifi.com/"
    return hdrs


def probe_audio_stream_range(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    min_bytes: int = MIN_FULL_TRACK_BYTES,
) -> dict[str, Any]:
    """Perform HTTP ``Range: bytes=0-63`` probe validating status, size, and audio magic."""
    raw_url = str(url or "").strip()
    parsed = urlsplit(raw_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return {
            "ok": False,
            "status": 0,
            "final_url": raw_url,
            "url_host": parsed.hostname or "",
            "total_bytes": None,
            "fixed_length": False,
            "audio_magic_ok": False,
            "magic_codec": "",
            "head_bytes_len": 0,
            "error": "invalid_stream_url",
        }

    req_headers: dict[str, str] = {
        "User-Agent": _BROWSER_UA,
        "Accept": "*/*",
    }
    if headers:
        for k, v in headers.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if ks and vs and ks.lower() != "range":
                req_headers[ks] = vs
    req_headers["Range"] = f"bytes=0-{_RANGE_PROBE_BYTES - 1}"

    opener = _build_url_opener(raw_url, block_trial_redirects=True)
    req = urllib.request.Request(raw_url, headers=req_headers, method="GET")

    status = 0
    final_url = raw_url
    resp_headers: dict[str, str] = {}
    head = b""
    net_err = ""

    try:
        with opener.open(req, timeout=max(1.0, float(timeout))) as resp:
            status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
            final_url = str(resp.geturl() or raw_url)
            resp_headers = dict(resp.headers.items()) if resp.headers else {}
            head = resp.read(_RANGE_PROBE_BYTES)
    except _RedirectToTrialClipError as exc:
        status = exc.status
        final_url = exc.target_url
        net_err = f"redirect_trial_clip:{exc.reason}"
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        final_url = str(getattr(exc, "url", None) or raw_url)
        resp_headers = dict(exc.headers.items()) if exc.headers else {}
        net_err = f"http_status_{status}"
    except Exception as exc:
        net_err = f"probe_error:{type(exc).__name__}"

    total_bytes, fixed_length = _parse_total_bytes(status, resp_headers)
    audio_magic_ok, magic_codec = detect_audio_magic(head)
    final_host = urlsplit(final_url).hostname or parsed.hostname or ""

    ok = (
        not net_err
        and status in (200, 206)
        and audio_magic_ok
        and (not fixed_length or (total_bytes is not None and total_bytes >= min_bytes))
    )
    err = net_err
    if not err:
        if status not in (200, 206):
            err = f"http_status_{status}"
        elif not audio_magic_ok:
            err = "invalid_audio_magic"
        elif fixed_length and total_bytes is not None and total_bytes < min_bytes:
            err = f"undersized_audio:{total_bytes}<{min_bytes}"

    return {
        "ok": ok,
        "status": status,
        "final_url": final_url,
        "url_host": final_host,
        "total_bytes": total_bytes,
        "fixed_length": fixed_length,
        "audio_magic_ok": audio_magic_ok,
        "magic_codec": magic_codec,
        "head_bytes_len": len(head),
        "error": err,
    }


def probe_cover_image(
    url: str,
    *,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    min_bytes: int = MIN_COVER_IMAGE_BYTES,
) -> dict[str, Any]:
    """Fetch cover URL over HTTP(S) and verify valid raster image strictly ``> min_bytes``."""
    raw_url = str(url or "").strip()
    parsed = urlsplit(raw_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return {
            "ok": False,
            "status": 0,
            "url_host": parsed.hostname or "",
            "bytes": 0,
            "format": "",
            "error": "invalid_cover_url",
        }

    opener = _build_url_opener(raw_url)
    req = urllib.request.Request(raw_url, headers=_cover_request_headers(raw_url), method="GET")
    status = 0
    final_url = raw_url
    body = b""
    net_err = ""

    try:
        with opener.open(req, timeout=max(1.0, float(timeout))) as resp:
            status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
            final_url = str(resp.geturl() or raw_url)
            body = resp.read(_MAX_COVER_DOWNLOAD_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        final_url = str(getattr(exc, "url", None) or raw_url)
        net_err = f"cover_http_{status}"
    except Exception as exc:
        net_err = f"cover_error:{type(exc).__name__}"

    img_ok, img_fmt = detect_image_magic(body)
    size_ok = len(body) > int(min_bytes)
    ok = not net_err and status == 200 and img_ok and size_ok
    err = net_err
    if not err:
        if status != 200:
            err = f"cover_http_{status}"
        elif not img_ok:
            err = "invalid_cover_image_magic"
        elif not size_ok:
            err = f"cover_too_small:{len(body)}<={min_bytes}"

    return {
        "ok": ok,
        "status": status,
        "url_host": urlsplit(final_url).hostname or parsed.hostname or "",
        "bytes": len(body),
        "format": img_fmt,
        "error": err,
    }


# ---------------------------------------------------------------------------
# Search Matching & Default Cover Resolver Integration
# ---------------------------------------------------------------------------
def _norm_text(text: str) -> str:
    return _NORM_TOKEN_RE.sub("", str(text or "").strip().lower())


def _pick_search_match(spec: AuditSongSpec, candidates: Sequence[Any]) -> Any | None:
    """Pick the strongest non-preview, non-spam candidate matching ``spec``."""
    want_title = _norm_text(spec.title)
    want_artist = _norm_text(spec.artist)
    best_item = None
    best_score = (-1, -1, -1, -1)

    for cand in candidates:
        c_title = str(getattr(cand, "title", "") or "")
        c_artist = str(getattr(cand, "artist", "") or "")
        c_source = str(getattr(cand, "source", "") or "").lower()
        c_rid = str(getattr(cand, "rid", "") or "").strip()
        if not c_rid or c_source in ("deezer", "itunes"):
            continue

        nt = _norm_text(c_title)
        na = _norm_text(c_artist)
        if not nt:
            continue

        title_score = 2 if nt == want_title else (1 if want_title and want_title in nt else 0)
        if title_score == 0:
            continue
        artist_score = 2 if (want_artist and (want_artist in na or na in want_artist)) else 0
        low_title = c_title.lower()
        clean_score = 0 if any(tok in low_title for tok in _SPAM_TITLE_MARKERS) else 1
        src_score = 1 if c_source in ("wy", "qq", "kw", "kg", "mg") else 0
        score = (clean_score, title_score, artist_score, src_score)
        if score > best_score:
            best_score = score
            best_item = cand

    return best_item


def default_cover_resolver(title: str, artist: str) -> str:
    """Call ``cozone.core.music_artwork.resolve_track_cover_fast(title, artist)`` (with safe fallback)."""
    from cozone.core import music_artwork

    fast_fn = getattr(music_artwork, "resolve_track_cover_fast", None)
    if callable(fast_fn):
        return str(fast_fn(title, artist) or "").strip()
    fallback_fn = getattr(music_artwork, "resolve_track_cover_url", None)
    if callable(fallback_fn):
        return str(fallback_fn(title=title, artist=artist) or "").strip()
    return ""


def _build_track_for_spec(hub: Any, spec: AuditSongSpec, FreeMusicTrackCls: Any) -> tuple[Any, bool]:
    """Build the ``FreeMusicTrack`` input for ``spec`` according to its matrix mode."""
    slug = re.sub(r"[^a-z0-9]+", "_", spec.genre.lower()).strip("_") or "track"
    if spec.mode == "seed_id":
        track = FreeMusicTrackCls(
            track_id=f"seed:{slug}:{spec.index:02d}",
            source=spec.source,
            rid=spec.seed_rid,
            title=spec.title,
            artist=spec.artist,
            duration_s=spec.duration_hint_s,
        )
        return track, False

    if spec.mode == "search_query" and hasattr(hub, "search_tracks"):
        query = f"{spec.title} {spec.artist}".strip()
        try:
            candidates = hub.search_tracks(
                query,
                limit=6,
                federated_timeout_s=2.5,
                first_wave_grace_s=0.35,
            )
        except TypeError:
            try:
                candidates = hub.search_tracks(query, limit=6)
            except Exception:
                candidates = []
        except Exception:
            candidates = []

        matched = _pick_search_match(spec, candidates or ())
        if matched is not None:
            return matched, True

    track = FreeMusicTrackCls(
        track_id=f"live:{slug}:{spec.index:02d}",
        source=spec.source,
        rid="",
        title=spec.title,
        artist=spec.artist,
        duration_s=spec.duration_hint_s,
    )
    return track, False


# ---------------------------------------------------------------------------
# Per-Track & Full Matrix Audit Execution
# ---------------------------------------------------------------------------
def audit_single_song(
    spec: AuditSongSpec,
    *,
    hub: Any,
    track_cls: Any,
    quality: str = DEFAULT_QUALITY,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    min_bytes: int = MIN_FULL_TRACK_BYTES,
    min_cover_bytes: int = MIN_COVER_IMAGE_BYTES,
    cover_resolver: Callable[[str, str], str] = default_cover_resolver,
    stream_prober: Callable[..., dict[str, Any]] = probe_audio_stream_range,
    cover_fetcher: Callable[..., dict[str, Any]] = probe_cover_image,
) -> dict[str, Any]:
    """Audit playability and HD cover hydration for a single ``AuditSongSpec``."""
    t0 = time.perf_counter()
    track, search_matched = _build_track_for_spec(hub, spec, track_cls)

    playable = False
    url_host = ""
    stream_source = ""
    source_label = ""
    actual_quality = ""
    badge_text = ""
    codec = ""
    magic_codec = ""
    audio_magic_ok = False
    http_status = 0
    total_bytes: int | None = None
    fixed_length = False
    trial_clip_detected = False
    trial_clip_reason = ""
    error = ""

    try:
        stream = hub.resolve_stream(track, quality)
    except Exception as exc:
        stream = None
        error = f"resolve_error:{type(exc).__name__}:{exc}"

    if stream is not None:
        raw_url = str(getattr(stream, "url", "") or "").strip()
        stream_source = str(getattr(stream, "source", "") or "").strip()
        source_label = str(getattr(stream, "source_label", "") or "").strip()
        actual_quality = str(getattr(stream, "actual_quality", "") or "").strip()
        badge_text = str(getattr(stream, "badge_text", "") or "").strip()
        codec = str(getattr(stream, "codec", "") or "").strip().lower()
        stream_headers = getattr(stream, "headers", None)
        if not isinstance(stream_headers, Mapping):
            stream_headers = None
        url_host = urlsplit(raw_url).hostname or ""

        url_trial, url_trial_reason = is_trial_clip_url(raw_url)
        badge_trial = "试听" in badge_text
        if url_trial or badge_trial:
            trial_clip_detected = True
            trial_clip_reason = url_trial_reason if url_trial else "preview_badge"
            playable = False
            error = f"trial_clip:{trial_clip_reason}"
        else:
            probe = stream_prober(
                raw_url,
                headers=stream_headers,
                timeout=timeout,
                min_bytes=min_bytes,
            )
            http_status = int(probe.get("status") or 0)
            final_url = str(probe.get("final_url") or raw_url)
            url_host = str(probe.get("url_host") or urlsplit(final_url).hostname or url_host)
            total_bytes = probe.get("total_bytes")
            fixed_length = bool(probe.get("fixed_length"))
            audio_magic_ok = bool(probe.get("audio_magic_ok"))
            magic_codec = str(probe.get("magic_codec") or "").strip().lower()
            if not codec and magic_codec:
                codec = magic_codec

            final_trial, final_trial_reason = is_trial_clip_url(final_url)
            if final_trial:
                trial_clip_detected = True
                trial_clip_reason = f"redirect_{final_trial_reason}"
                playable = False
                error = f"trial_clip:{trial_clip_reason}"
            elif (
                http_status in (200, 206)
                and audio_magic_ok
                and fixed_length
                and total_bytes is not None
                and 0 < total_bytes < min_bytes
            ):
                trial_clip_detected = True
                trial_clip_reason = f"undersized_audio:{total_bytes}<{min_bytes}"
                playable = False
                error = f"trial_clip_undersized:{total_bytes}<{min_bytes}"
            elif http_status not in (200, 206):
                playable = False
                error = str(probe.get("error") or f"http_status_{http_status}")
            elif not audio_magic_ok:
                playable = False
                error = str(probe.get("error") or "invalid_audio_magic")
            elif fixed_length and total_bytes is not None and total_bytes < min_bytes:
                playable = False
                error = str(probe.get("error") or f"too_small:{total_bytes}<{min_bytes}")
            else:
                playable = True
                error = ""

    latency_s = round(time.perf_counter() - t0, 3)

    # Cover hydration check via resolve_track_cover_fast(title, artist)
    c_t0 = time.perf_counter()
    cover_ok = False
    cover_url_host = ""
    cover_bytes = 0
    cover_format = ""
    cover_status = 0
    cover_error = ""
    try:
        cover_url = str(cover_resolver(spec.title, spec.artist) or "").strip()
    except Exception as exc:
        cover_url = ""
        cover_error = f"cover_resolve_error:{type(exc).__name__}"

    if not cover_url:
        if not cover_error:
            cover_error = "empty_cover_url"
    else:
        c_probe = cover_fetcher(cover_url, timeout=timeout, min_bytes=min_cover_bytes)
        cover_ok = bool(c_probe.get("ok"))
        cover_url_host = str(c_probe.get("url_host") or urlsplit(cover_url).hostname or "")
        cover_bytes = int(c_probe.get("bytes") or 0)
        cover_format = str(c_probe.get("format") or "")
        cover_status = int(c_probe.get("status") or 0)
        cover_error = str(c_probe.get("error") or "")

    cover_latency_s = round(time.perf_counter() - c_t0, 3)

    return {
        "index": spec.index,
        "title": spec.title,
        "artist": spec.artist,
        "genre": spec.genre,
        "mode": spec.mode,
        "search_matched": search_matched,
        "track_id": str(getattr(track, "track_id", "")),
        "input_source": str(getattr(track, "source", "")),
        "input_rid": str(getattr(track, "rid", "")),
        "playable": playable,
        "url_host": url_host,
        "source": stream_source,
        "source_label": source_label,
        "actual_quality": actual_quality,
        "badge_text": badge_text,
        "codec": codec,
        "magic_codec": magic_codec,
        "audio_magic_ok": audio_magic_ok,
        "http_status": http_status,
        "total_bytes": total_bytes,
        "fixed_length": fixed_length,
        "latency_s": latency_s,
        "trial_clip_detected": trial_clip_detected,
        "trial_clip_reason": trial_clip_reason,
        "cover_ok": cover_ok,
        "cover_url_host": cover_url_host,
        "cover_bytes": cover_bytes,
        "cover_format": cover_format,
        "cover_status": cover_status,
        "cover_latency_s": cover_latency_s,
        "cover_error": cover_error,
        "error": error,
    }


def evaluate_gate(
    track_results: Sequence[Mapping[str, Any]],
    *,
    min_play_rate: float = DEFAULT_MIN_PLAY_RATE,
    min_cover_rate: float = DEFAULT_MIN_COVER_RATE,
    elapsed_s: float = 0.0,
) -> dict[str, Any]:
    """Compute summary metrics and pass/fail decision for the playability gate."""
    total = len(track_results)
    playable_count = sum(1 for item in track_results if bool(item.get("playable")))
    trial_clips = sum(1 for item in track_results if bool(item.get("trial_clip_detected")))
    cover_ok_count = sum(1 for item in track_results if bool(item.get("cover_ok")))
    play_rate = round(playable_count / total, 4) if total > 0 else 0.0
    cover_rate = round(cover_ok_count / total, 4) if total > 0 else 0.0

    latencies = [float(item.get("latency_s") or 0.0) for item in track_results]
    median_latency = round(statistics.median(latencies), 3) if latencies else 0.0
    max_latency = round(max(latencies), 3) if latencies else 0.0

    failures: list[str] = []
    if total == 0:
        failures.append("empty_matrix")
    if play_rate < min_play_rate:
        failures.append(f"play_rate {play_rate:.4f} < {min_play_rate:.4f}")
    if trial_clips != 0:
        failures.append(f"trial_clips {trial_clips} != 0")
    if cover_rate < min_cover_rate:
        failures.append(f"cover_rate {cover_rate:.4f} < {min_cover_rate:.4f}")

    return {
        "total_tracks": total,
        "playable_tracks": playable_count,
        "failed_tracks": total - playable_count,
        "play_rate": play_rate,
        "trial_clips": trial_clips,
        "cover_ok_tracks": cover_ok_count,
        "cover_rate": cover_rate,
        "elapsed_s": round(float(elapsed_s), 3),
        "median_latency_s": median_latency,
        "max_latency_s": max_latency,
        "gate_passed": len(failures) == 0,
        "gate_failures": failures,
    }


def _shutdown_local_proxies() -> None:
    try:
        from cozone.core import bilibili_music_provider

        shutdown_fn = getattr(bilibili_music_provider, "shutdown_bili_header_proxy", None)
        if callable(shutdown_fn):
            shutdown_fn()
    except Exception:
        pass


def run_live_playability_audit(
    *,
    songs: Sequence[AuditSongSpec] = LIVE_PLAYABILITY_MATRIX,
    quality: str = DEFAULT_QUALITY,
    max_workers: int = DEFAULT_MAX_WORKERS,
    min_play_rate: float = DEFAULT_MIN_PLAY_RATE,
    min_cover_rate: float = DEFAULT_MIN_COVER_RATE,
    min_bytes: int = MIN_FULL_TRACK_BYTES,
    min_cover_bytes: int = MIN_COVER_IMAGE_BYTES,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    env: Mapping[str, str] | None = None,
    hub_factory: Callable[[], Any] | None = None,
    track_cls: Any | None = None,
    cover_resolver: Callable[[str, str], str] = default_cover_resolver,
    stream_prober: Callable[..., dict[str, Any]] = probe_audio_stream_range,
    cover_fetcher: Callable[..., dict[str, Any]] = probe_cover_image,
) -> dict[str, Any]:
    """Run the bounded-parallel live playability & cover hydration audit and return the report dict."""
    sandbox_info = assert_sandbox_env(env)
    workers = max(1, min(int(max_workers or DEFAULT_MAX_WORKERS), 16))

    if hub_factory is None or track_cls is None:
        from cozone.core.free_music_hub import FreeMusicHub, FreeMusicTrack

        if hub_factory is None:
            hub_factory = FreeMusicHub
        if track_cls is None:
            track_cls = FreeMusicTrack

    hub = hub_factory()
    t_start = time.perf_counter()
    results: list[dict[str, Any]] = []

    try:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="livegate") as pool:
            futures = {
                pool.submit(
                    audit_single_song,
                    spec,
                    hub=hub,
                    track_cls=track_cls,
                    quality=quality,
                    timeout=timeout,
                    min_bytes=min_bytes,
                    min_cover_bytes=min_cover_bytes,
                    cover_resolver=cover_resolver,
                    stream_prober=stream_prober,
                    cover_fetcher=cover_fetcher,
                ): spec
                for spec in songs
            }
            for fut in as_completed(futures):
                results.append(fut.result())
    finally:
        _shutdown_local_proxies()

    results.sort(key=lambda item: int(item["index"]))
    elapsed_s = time.perf_counter() - t_start
    summary = evaluate_gate(
        results,
        min_play_rate=min_play_rate,
        min_cover_rate=min_cover_rate,
        elapsed_s=elapsed_s,
    )

    return {
        "schema": SCHEMA_VERSION,
        "audited_at": datetime.now(timezone.utc).isoformat(),
        "sandbox": sandbox_info,
        "config": {
            "quality": quality,
            "max_workers": workers,
            "min_play_rate": float(min_play_rate),
            "min_cover_rate": float(min_cover_rate),
            "min_bytes": int(min_bytes),
            "min_cover_bytes": int(min_cover_bytes),
            "timeout_s": float(timeout),
        },
        "summary": summary,
        "tracks": results,
    }


def _write_json_atomic(out_path: Path, payload: Mapping[str, Any]) -> Path:
    target = out_path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="COZONE 25-song live-network cross-genre playability & HD cover hydration gate"
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Output JSON report path",
    )
    parser.add_argument(
        "--min-play-rate",
        type=float,
        default=DEFAULT_MIN_PLAY_RATE,
        help=f"Minimum required playability rate (default: {DEFAULT_MIN_PLAY_RATE})",
    )
    parser.add_argument(
        "--min-cover-rate",
        type=float,
        default=DEFAULT_MIN_COVER_RATE,
        help=f"Minimum required cover hydration rate (default: {DEFAULT_MIN_COVER_RATE})",
    )
    parser.add_argument(
        "--quality",
        type=str,
        default=DEFAULT_QUALITY,
        help=f"Requested stream quality tier (default: {DEFAULT_QUALITY})",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=DEFAULT_MAX_WORKERS,
        help=f"Bounded ThreadPoolExecutor worker count (default: {DEFAULT_MAX_WORKERS})",
    )
    parser.add_argument(
        "--min-bytes",
        type=int,
        default=MIN_FULL_TRACK_BYTES,
        help=f"Minimum fixed-length full-track byte threshold (default: {MIN_FULL_TRACK_BYTES})",
    )
    parser.add_argument(
        "--min-cover-bytes",
        type=int,
        default=MIN_COVER_IMAGE_BYTES,
        help=f"Minimum cover image byte threshold (strictly greater, default: {MIN_COVER_IMAGE_BYTES})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=f"Per-probe HTTP timeout in seconds (default: {DEFAULT_HTTP_TIMEOUT_S})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not (0.0 <= args.min_play_rate <= 1.0) or not (0.0 <= args.min_cover_rate <= 1.0):
        print("LIVE_PLAYABILITY_AUDIT_ERROR: rates must be within [0.0, 1.0]", file=sys.stderr)
        return 2

    try:
        report = run_live_playability_audit(
            quality=args.quality,
            max_workers=args.max_workers,
            min_play_rate=args.min_play_rate,
            min_cover_rate=args.min_cover_rate,
            min_bytes=args.min_bytes,
            min_cover_bytes=args.min_cover_bytes,
            timeout=args.timeout,
        )
    except SandboxViolationError as exc:
        print(f"SANDBOX_VIOLATION: {exc}", file=sys.stderr)
        return 2

    out_resolved = _write_json_atomic(args.out, report)
    summary = dict(report["summary"])
    summary["out"] = str(out_resolved)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if report["summary"]["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
