"""Local & online subtitle parser, auto-decoder, binary-search lookup & keyless HTTPS search for COZONE Cinema.

Supports:
- .srt, .ass / .ssa, and .vtt (WebVTT) subtitle formats + local sidecar directory scanning.
- Automatic character encoding detection (UTF-8 BOM, UTF-16 LE/BE, UTF-8, GB18030, Big5).
- O(log N) binary-search `SubtitleTrack.cue_at(ms, offset_ms=...)` + `shift_subtitle_cues(cues, offset_ms)` (`+-500ms` sync).
- Keyless multi-source open subtitle search (`rest.opensubtitles.org` / `sub.wyzie.ru` / `podnapisi.net` / `yts-subs.com`)
  with strict public HTTPS anti-SSRF validation, `<= 5 MB` streaming anti-bomb decompression, and atomic disk cache.
"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
import gzip
import hashlib
import html
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import quote, urljoin, urlsplit
import xml.etree.ElementTree as ET
import zipfile

import requests

from . import durable

_MAX_LOCAL_SUB_BYTES = 8 * 1024 * 1024
MAX_SUBTITLE_DECOMPRESSED_BYTES = 5 * 1024 * 1024
_MAX_REMOTE_SUB_BYTES = MAX_SUBTITLE_DECOMPRESSED_BYTES
_MAX_SEARCH_JSON_BYTES = 512 * 1024
_MAX_ZIP_MEMBERS = 64
_MAX_REDIRECT_HOPS = 3

SUPPORTED_SUBTITLE_EXTS: tuple[str, ...] = (".srt", ".ass", ".ssa", ".vtt")
OPEN_SUBTITLE_PROVIDERS: tuple[str, ...] = (
    "opensubtitles",
    "wyzie",
    "podnapisi",
    "yifysubtitles",
)

_SRT_TIME_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[,.](\d{1,3})\s*-->\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[,.](\d{1,3})"
)
_ASS_TIME_RE = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})[.:](\d{1,3})$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_OVERRIDE_RE = re.compile(r"\{[^}]*\}")
_IMDB_ID_RE = re.compile(r"\b(tt\d{5,10})\b", re.IGNORECASE)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_FORBIDDEN_HOST_NAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)
_FORBIDDEN_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
    ".localdomain",
)


@dataclass(frozen=True)
class SubtitleCue:
    """Single timed subtitle cue in milliseconds."""

    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class OnlineSubtitleHit:
    """Single result from bounded HTTPS open subtitle search."""

    title: str
    language: str
    format: str
    download_url: str
    source: str = "opensubtitles"


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_forbidden_ip(ip_obj.ipv4_mapped)
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_public_subtitle_url(
    url: str,
    *,
    require_https: bool = True,
    resolve_dns: bool = False,
) -> str:
    """Validate that a subtitle URL is a safe public HTTP(S) target (strict anti-SSRF guard)."""
    clean = str(url or "").strip()
    if not clean:
        raise ValueError("Subtitle URL cannot be empty")
    sp = urlsplit(clean)
    scheme = sp.scheme.lower()
    if require_https and scheme != "https":
        raise ValueError("Online subtitle access requires an https:// URL")
    if not require_https and scheme not in ("http", "https"):
        raise ValueError("Subtitle URL must use http:// or https://")
    if sp.username or sp.password:
        raise ValueError("Subtitle URL must not embed credentials")

    host = (sp.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Subtitle URL is missing a valid hostname")
    if host in _FORBIDDEN_HOST_NAMES or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
        raise ValueError(f"Blocked non-public subtitle host: {host}")

    # Block bare integer / hex / octal / short IPv4 obfuscations (e.g. 127.1, 0177.0.0.1, 0x7f.0.0.1, 0, 0x7f000001)
    labels = host.split(".")
    if labels and all(re.fullmatch(r"(?:0x[0-9a-f]+|0[0-7]+|[0-9]+)", lb) for lb in labels):
        is_std_ipv4 = len(labels) == 4 and all(lb == "0" or (lb.isdigit() and not lb.startswith("0")) for lb in labels)
        if not is_std_ipv4:
            raise ValueError(f"Blocked numeric IP literal in subtitle host: {host}")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and _is_forbidden_ip(ip_obj):
        raise ValueError(f"Blocked private or loopback subtitle IP: {host}")

    if "." not in host and ip_obj is None:
        raise ValueError(f"Blocked unqualified single-label subtitle host: {host}")

    if resolve_dns and ip_obj is None:
        from .live_catalog import PublicHTTPURLError, resolve_public_addresses

        try:
            port = sp.port or (443 if scheme == "https" else 80)
        except ValueError:
            raise ValueError(f"Invalid port in subtitle URL: {clean}") from None
        try:
            resolve_public_addresses(host, int(port))
        except PublicHTTPURLError as exc:
            raise ValueError(f"Blocked non-public subtitle host via DNS: {host} ({exc})") from None

    return clean


def _normalize_public_download_url(raw_url: str, *, base_url: str = "") -> str:
    """Resolve relative links, upgrade public http:// to https://, and reject any SSRF/private URL."""
    cand = str(raw_url or "").strip()
    if not cand:
        return ""
    if base_url and not cand.startswith(("http://", "https://", "//")):
        cand = urljoin(base_url, cand)
    elif cand.startswith("//"):
        cand = "https:" + cand
    if cand.startswith("http://"):
        try:
            validate_public_subtitle_url(cand, require_https=False)
        except ValueError:
            return ""
        cand = "https://" + cand[7:]
    try:
        return validate_public_subtitle_url(cand, require_https=True)
    except ValueError:
        return ""


_COMMON_SUB_CJK: frozenset[str] = frozenset(
    "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自二理起小物现实加量都两体制机当使点从业本去把性好应开它合还因由其些然前外天政四日那社义事平形相全表间样与关各重新线内数正心反你明看原又么利比或但质气第向道命此变条只没结解问意建月公无系军很情者最立代想已通并提直题党程展五果料象员革位入常文总次品式活设及管特件长求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几九区强放决西被干做必战先回则任取据处队南给色光门即保治北造百规热领七海口东导器压志世金增争济阶油思术极交受联什认六共权收证改清己美再采转更单风切打白教速花带安场身车例真务具万每目至达走积示议声报斗完类八离华名确才科张信马节话米整空元况今集温传土许步群广石记需段研界拉林律叫且究观越织装影算低持音众书布复容儿须际商非验连断深难近矿千周委素技备半办青省列习响约支般史感劳便团往酸历市克何除消构府称太准精值号率族维划选标写存候毛亲快效斯院查江型眼王按格养易置派层片始却专状育厂京识适属圆包火住调满县局照参红细引听该铁价严句台词字幕测试體試繁測語對話電劇集說們來時國個會過後發東車馬門長開見聽親愛風雲龍鳳"
)


def _cjk_decode_quality_score(text: str) -> int:
    score = 0
    for ch in text[:4096]:
        cp = ord(ch)
        if 0xE000 <= cp <= 0xF8FF or cp == 0xFFFD or (0x80 <= cp <= 0x9F):
            score -= 60
        elif ch in _COMMON_SUB_CJK:
            score += 6
        elif 0x4E00 <= cp <= 0x9FFF:
            score += 1
        elif 0x3400 <= cp <= 0x4DBF or cp >= 0x20000:
            score -= 4
    return score


def decode_subtitle_bytes(raw: bytes) -> str:
    """Auto-decode subtitle bytes across UTF-8 BOM, UTF-16 LE/BE, UTF-8, GB18030, and Big5."""
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            return raw.decode("utf-16", errors="replace")

    # Heuristic UTF-16 without BOM: significant null-byte density in first 2 KB
    sample = raw[:2048]
    if b"\x00" in sample:
        even_nulls = sum(1 for b in sample[0::2] if b == 0)
        odd_nulls = sum(1 for b in sample[1::2] if b == 0)
        if odd_nulls > even_nulls * 2 and odd_nulls >= 4:
            try:
                return raw.decode("utf-16-le")
            except UnicodeDecodeError:
                pass
        elif even_nulls > odd_nulls * 2 and even_nulls >= 4:
            try:
                return raw.decode("utf-16-be")
            except UnicodeDecodeError:
                pass

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    gb_text: str | None = None
    big5_text: str | None = None
    try:
        gb_text = raw.decode("gb18030")
    except UnicodeDecodeError:
        gb_text = None
    try:
        big5_text = raw.decode("big5")
    except UnicodeDecodeError:
        big5_text = None

    if gb_text is not None and big5_text is not None:
        return big5_text if _cjk_decode_quality_score(big5_text) > _cjk_decode_quality_score(gb_text) else gb_text
    if gb_text is not None:
        return gb_text
    if big5_text is not None:
        return big5_text
    return raw.decode("utf-8", errors="replace")


def _hms_to_ms(h: str | None, m: str, s: str, frac: str) -> int:
    hours = int(h or 0)
    mins = int(m)
    secs = int(s)
    frac_s = (frac + "000")[:3]
    ms = int(frac_s)
    return ((hours * 3600) + (mins * 60) + secs) * 1000 + ms


def _clean_srt_vtt_text(lines: list[str]) -> str:
    cleaned: list[str] = []
    for ln in lines:
        txt = _HTML_TAG_RE.sub("", ln).strip()
        if txt:
            cleaned.append(txt)
    return "\n".join(cleaned)


def parse_srt(text: str) -> list[SubtitleCue]:
    """Parse SubRip (.srt) text into sorted SubtitleCue entries."""
    if not text:
        return []
    norm = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    blocks = re.split(r"\n{2,}", norm)
    cues: list[SubtitleCue] = []
    for blk in blocks:
        lines = [ln.strip() for ln in blk.split("\n") if ln.strip()]
        if not lines:
            continue
        ts_idx = -1
        ts_match = None
        for idx, ln in enumerate(lines[:2]):
            m = _SRT_TIME_RE.search(ln)
            if m:
                ts_idx = idx
                ts_match = m
                break
        if ts_match is None:
            continue
        start_ms = _hms_to_ms(ts_match.group(1), ts_match.group(2), ts_match.group(3), ts_match.group(4))
        end_ms = _hms_to_ms(ts_match.group(5), ts_match.group(6), ts_match.group(7), ts_match.group(8))
        if end_ms <= start_ms:
            continue
        body = _clean_srt_vtt_text(lines[ts_idx + 1 :])
        if body:
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    return cues


def parse_vtt(text: str) -> list[SubtitleCue]:
    """Parse WebVTT (.vtt) text into sorted SubtitleCue entries."""
    if not text:
        return []
    norm = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    blocks = re.split(r"\n{2,}", norm)
    cues: list[SubtitleCue] = []
    for blk in blocks:
        lines = [ln.strip() for ln in blk.split("\n") if ln.strip()]
        if not lines:
            continue
        head = lines[0].upper()
        if head.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        ts_idx = -1
        ts_match = None
        for idx, ln in enumerate(lines[:2]):
            m = _SRT_TIME_RE.search(ln)
            if m:
                ts_idx = idx
                ts_match = m
                break
        if ts_match is None:
            continue
        start_ms = _hms_to_ms(ts_match.group(1), ts_match.group(2), ts_match.group(3), ts_match.group(4))
        end_ms = _hms_to_ms(ts_match.group(5), ts_match.group(6), ts_match.group(7), ts_match.group(8))
        if end_ms <= start_ms:
            continue
        body = _clean_srt_vtt_text(lines[ts_idx + 1 :])
        if body:
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    return cues


def _parse_ass_timestamp(raw: str) -> int | None:
    m = _ASS_TIME_RE.match(raw.strip())
    if not m:
        return None
    hours = int(m.group(1))
    mins = int(m.group(2))
    secs = int(m.group(3))
    frac = m.group(4)
    if len(frac) == 1:
        ms = int(frac) * 100
    elif len(frac) == 2:
        ms = int(frac) * 10
    else:
        ms = int(frac[:3])
    return ((hours * 3600) + (mins * 60) + secs) * 1000 + ms


def parse_ass(text: str) -> list[SubtitleCue]:
    """Parse SubStation Alpha (.ass / .ssa) text into sorted SubtitleCue entries."""
    if not text:
        return []
    norm = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    in_events = False
    start_idx = 1
    end_idx = 2
    text_idx = 9
    cues: list[SubtitleCue] = []

    for raw_ln in norm.split("\n"):
        ln = raw_ln.strip()
        if not ln or ln.startswith(";"):
            continue
        if ln.startswith("[") and ln.endswith("]"):
            in_events = ln.lower() == "[events]"
            continue
        if ln.lower().startswith("format:"):
            if in_events or "start" in ln.lower():
                cols = [c.strip().lower() for c in ln.split(":", 1)[1].split(",")]
                if "start" in cols:
                    start_idx = cols.index("start")
                if "end" in cols:
                    end_idx = cols.index("end")
                if "text" in cols:
                    text_idx = cols.index("text")
            continue
        if ln.lower().startswith("dialogue:"):
            payload = ln.split(":", 1)[1].lstrip()
            parts = payload.split(",", text_idx)
            if len(parts) <= max(start_idx, end_idx, text_idx):
                continue
            s_ms = _parse_ass_timestamp(parts[start_idx])
            e_ms = _parse_ass_timestamp(parts[end_idx])
            if s_ms is None or e_ms is None or e_ms <= s_ms:
                continue
            raw_txt = parts[text_idx]
            cleaned = _ASS_OVERRIDE_RE.sub("", raw_txt)
            cleaned = cleaned.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
            lines = [x.strip() for x in cleaned.split("\n") if x.strip()]
            body = "\n".join(lines)
            if body:
                cues.append(SubtitleCue(start_ms=s_ms, end_ms=e_ms, text=body))
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    return cues


def parse_subtitle_text(text: str, fmt: str = "") -> list[SubtitleCue]:
    """Auto-detect subtitle format (.srt / .ass / .vtt) and parse cues."""
    if not text:
        return []
    hint = str(fmt or "").strip().lower().lstrip(".")
    head = text.lstrip("\ufeff \t\r\n")[:256]
    if hint in ("ass", "ssa") or "[script info]" in head.lower() or "dialogue:" in text[:4096].lower():
        return parse_ass(text)
    if hint in ("vtt", "webvtt") or head.upper().startswith("WEBVTT"):
        return parse_vtt(text)
    return parse_srt(text)


def shift_subtitle_cues(cues: Sequence[SubtitleCue], offset_ms: int) -> list[SubtitleCue]:
    """Shift subtitle cue timestamps by ``offset_ms`` (e.g. ``+500`` or ``-500`` ms) safely.

    Cues shifted completely prior to ``0 ms`` (``end_ms + offset_ms <= 0``) are dropped;
    partially negative start timestamps are clamped to ``0 ms`` while preserving sorted order.
    """
    if not cues:
        return []
    delta = int(offset_ms or 0)
    shifted: list[SubtitleCue] = []
    for cue in cues:
        if not cue.text:
            continue
        raw_start = int(cue.start_ms) + delta
        raw_end = int(cue.end_ms) + delta
        if raw_end <= 0:
            continue
        new_start = max(0, raw_start)
        new_end = max(new_start + 1, raw_end)
        shifted.append(SubtitleCue(start_ms=new_start, end_ms=new_end, text=cue.text))
    shifted.sort(key=lambda c: (c.start_ms, c.end_ms))
    return shifted


def format_cues_as_srt(cues: Sequence[SubtitleCue]) -> str:
    """Serialize sorted SubtitleCue entries as clean UTF-8 LF SubRip (.srt) text."""
    blocks: list[str] = []
    for idx, cue in enumerate(cues, 1):
        s = max(0, int(cue.start_ms))
        e = max(s + 1, int(cue.end_ms))
        sh, srem = divmod(s, 3_600_000)
        sm, ssec_ms = divmod(srem, 60_000)
        ss, sms = divmod(ssec_ms, 1000)
        eh, erem = divmod(e, 3_600_000)
        em, esec_ms = divmod(erem, 60_000)
        es, ems = divmod(esec_ms, 1000)
        blocks.append(
            f"{idx}\n{sh:02d}:{sm:02d}:{ss:02d},{sms:03d} --> {eh:02d}:{em:02d}:{es:02d},{ems:03d}\n{cue.text}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


class SubtitleTrack:
    """Sorted subtitle cue collection with O(log N) binary-search `cue_at`."""

    def __init__(
        self,
        cues: Sequence[SubtitleCue],
        *,
        source_name: str = "",
        offset_ms: int = 0,
    ) -> None:
        ordered = sorted(cues, key=lambda c: (c.start_ms, c.end_ms))
        self.cues: list[SubtitleCue] = ordered
        self._starts: list[int] = [c.start_ms for c in ordered]
        self._max_dur_ms: int = max((c.end_ms - c.start_ms for c in ordered), default=0)
        self.source_name: str = str(source_name or "")
        self.offset_ms: int = int(offset_ms or 0)

    def __len__(self) -> int:
        return len(self.cues)

    def __bool__(self) -> bool:
        return bool(self.cues)

    def shifted(self, offset_ms: int) -> SubtitleTrack:
        """Return a new ``SubtitleTrack`` with all cue timestamps permanently shifted by ``offset_ms``."""
        return SubtitleTrack(
            shift_subtitle_cues(self.cues, offset_ms),
            source_name=self.source_name,
            offset_ms=0,
        )

    def cue_at(self, ms: int, offset_ms: int | None = None) -> str:
        """Return active subtitle text at `ms + offset_ms` using binary search."""
        if not self.cues:
            return ""
        eff_offset = self.offset_ms if offset_ms is None else int(offset_ms)
        target = int(ms) + eff_offset
        if target < 0:
            return ""
        idx = bisect_right(self._starts, target)
        if idx <= 0:
            return ""
        active: list[str] = []
        i = idx - 1
        max_span = self._max_dur_ms
        while i >= 0:
            cue = self.cues[i]
            if target - cue.start_ms > max_span:
                break
            if cue.start_ms <= target < cue.end_ms:
                active.append(cue.text)
            i -= 1
        if not active:
            return ""
        active.reverse()
        return "\n".join(active)


def load_subtitle_file(path: str | Path) -> SubtitleTrack:
    """Load and parse a local .srt / .ass / .ssa / .vtt subtitle file with encoding auto-detection."""
    fp = Path(path)
    if not fp.is_file():
        raise FileNotFoundError(f"Subtitle file not found: {fp}")
    raw = fp.read_bytes()[:_MAX_LOCAL_SUB_BYTES]
    text = decode_subtitle_bytes(raw)
    cues = parse_subtitle_text(text, fmt=fp.suffix)
    return SubtitleTrack(cues, source_name=fp.name)


def scan_local_subtitles(media_or_dir: str | Path, *, title_hint: str = "") -> list[Path]:
    """Scan local sidecar `.srt / .ass / .ssa / .vtt` subtitle files matching a video file or directory."""
    target = Path(media_or_dir)
    if target.is_file():
        base_dir = target.parent
        stem = target.stem.lower()
    elif target.is_dir():
        base_dir = target
        stem = str(title_hint or "").strip().lower()
    else:
        return []

    hint_norm = re.sub(r"[\W_]+", "", str(title_hint or stem).lower())
    search_dirs = [base_dir]
    for sub_name in ("Subs", "subs", "Subtitles", "subtitles"):
        sub_dir = base_dir / sub_name
        if sub_dir.is_dir():
            search_dirs.append(sub_dir)

    candidates: list[tuple[tuple[int, int, str], Path]] = []
    seen_paths: set[Path] = set()
    for folder in search_dirs:
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file() or entry.suffix.lower() not in SUPPORTED_SUBTITLE_EXTS:
                continue
            resolved = entry.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            low_stem = entry.stem.lower()
            compact_stem = re.sub(r"[\W_]+", "", low_stem)
            if stem and (low_stem == stem or low_stem.startswith(stem + ".")):
                match_rank = 0
            elif hint_norm and len(hint_norm) >= 2 and hint_norm in compact_stem:
                match_rank = 1
            elif not stem and not hint_norm:
                match_rank = 2
            else:
                continue

            if any(tag in low_stem for tag in ("zh", "chs", "chi", "zho", "cn", "sc", "简", "中")):
                lang_rank = 0
            elif any(tag in low_stem for tag in ("cht", "tc", "tw", "hk", "繁")):
                lang_rank = 1
            elif any(tag in low_stem for tag in ("en", "eng")):
                lang_rank = 2
            else:
                lang_rank = 3
            candidates.append(((match_rank, lang_rank, entry.name.lower()), entry))

    candidates.sort(key=lambda item: item[0])
    return [entry for _rank, entry in candidates]


def save_subtitle_cache_atomic(
    cache_dir: str | Path,
    cache_key: str,
    content: bytes | str,
    *,
    suffix: str = ".srt",
) -> Path:
    """Atomically write subtitle content (`<= 5 MB`) into ``cache_dir`` using same-dir temp + fsync + replace."""
    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    if not raw:
        raise ValueError("Cannot cache empty subtitle payload")
    if len(raw) > MAX_SUBTITLE_DECOMPRESSED_BYTES:
        raise ValueError("Subtitle cache payload exceeds 5 MB limit")

    ext = str(suffix or ".srt").strip().lower()
    if not ext.startswith("."):
        ext = "." + ext
    if ext not in SUPPORTED_SUBTITLE_EXTS:
        ext = ".srt"
    digest = hashlib.sha256(str(cache_key).encode("utf-8", errors="ignore")).hexdigest()[:32]
    dest = cdir / f"sub_{digest}{ext}"

    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(cdir))
    tmp_path = Path(tmp_name)
    fd_owned = True
    try:
        with os.fdopen(fd, "wb") as fh:
            fd_owned = False
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        if tmp_path.stat().st_size != len(raw):
            raise OSError("Subtitle cache temp size mismatch")
        durable._replace(
            tmp_path,
            dest,
            retries=durable.BACKGROUND_RETRIES,
            max_wait=durable.BACKGROUND_MAX_WAIT,
        )
        return dest
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _https_session(proxy: str | None = None) -> requests.Session:
    sess = requests.Session()
    sess.trust_env = False
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    else:
        from .cinema_proxy import _PublicHTTPAdapter

        adapter = _PublicHTTPAdapter()
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
    return sess


def _fetch_public_https_bytes(
    sess: requests.Session,
    url: str,
    *,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int,
    exceed_error_label: str = "Subtitle file",
) -> tuple[int, bytes]:
    """Perform a public-only HTTPS GET with manual redirect SSRF validation and hard byte cap."""
    do_dns = isinstance(sess, requests.Session)
    cur_url = validate_public_subtitle_url(url, require_https=True, resolve_dns=do_dns)
    req_timeout = (min(3.5, max(0.2, float(timeout))), max(0.5, float(timeout)))

    for _hop in range(_MAX_REDIRECT_HOPS + 1):
        try:
            resp = sess.get(
                cur_url,
                headers=headers,
                timeout=req_timeout,
                stream=True,
                allow_redirects=False,
            )
        except TypeError:
            resp = sess.get(
                cur_url,
                headers=headers,
                timeout=req_timeout,
                stream=True,
            )
        try:
            final_url = str(getattr(resp, "url", "") or "").strip()
            if final_url:
                validate_public_subtitle_url(final_url, require_https=True, resolve_dns=do_dns)

            status = int(getattr(resp, "status_code", 0) or 0)
            if status in (301, 302, 303, 307, 308):
                resp_headers = getattr(resp, "headers", None) or {}
                loc = str(resp_headers.get("Location") or resp_headers.get("location") or "").strip()
                if not loc:
                    return status, b""
                next_url = urljoin(cur_url, loc)
                cur_url = validate_public_subtitle_url(next_url, require_https=True, resolve_dns=do_dns)
                continue

            if status != 200:
                return status, b""

            buf = bytearray()
            for ch in resp.iter_content(chunk_size=32768):
                if ch:
                    buf.extend(ch)
                    if len(buf) > max_bytes:
                        limit_mb = max(1, max_bytes // (1024 * 1024))
                        raise ValueError(f"{exceed_error_label} exceeds {limit_mb} MB limit")
            return 200, bytes(buf)
        finally:
            try:
                resp.close()
            except Exception:
                pass
    raise ValueError("Subtitle URL exceeded maximum redirect hops")


def _normalize_lang_codes(language: str) -> tuple[tuple[str, ...], str]:
    """Return ``(opensubtitles_3letter_codes, iso_2letter_code)`` for a language hint."""
    lang = str(language or "zho").strip().lower()
    if lang in ("zh", "zh-cn", "chs", "cn", "zho", "zh-hans"):
        return (("zho", "chi"), "zh")
    if lang in ("chi", "zh-tw", "zh-hk", "cht", "zht", "zh-hant"):
        return (("chi", "zho"), "zh")
    if lang in ("en", "eng", "en-us", "en-gb"):
        return (("eng",), "en")
    if lang in ("ja", "jpn", "jp"):
        return (("jpn",), "ja")
    if lang in ("ko", "kor", "kr"):
        return (("kor",), "ko")
    code3 = re.sub(r"[^a-z]", "", lang)[:3] or "zho"
    code2 = code3[:2]
    return ((code3,), code2)


def _search_opensubtitles_rest(
    sess: requests.Session,
    query: str,
    *,
    os_langs: Sequence[str],
    timeout: float,
    limit: int,
) -> list[OnlineSubtitleHit]:
    hits: list[OnlineSubtitleHit] = []
    seen_urls: set[str] = set()
    for lang_code in os_langs:
        url = (
            f"https://rest.opensubtitles.org/search/"
            f"query-{quote(query, safe='')}/sublanguageid-{quote(lang_code, safe='')}"
        )
        try:
            status, raw = _fetch_public_https_bytes(
                sess,
                url,
                headers={"User-Agent": "TemporaryUserAgent", "Accept": "application/json"},
                timeout=timeout,
                max_bytes=_MAX_SEARCH_JSON_BYTES,
                exceed_error_label="Subtitle search response",
            )
            if status != 200 or not raw:
                continue
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        for entry in data:
            if not isinstance(entry, dict):
                continue
            dl = _normalize_public_download_url(str(entry.get("SubDownloadLink") or ""))
            if not dl or dl in seen_urls:
                continue
            fmt = str(entry.get("SubFormat") or "srt").strip().lower().lstrip(".")
            if fmt not in ("srt", "ass", "ssa", "vtt"):
                continue
            title = str(
                entry.get("SubFileName")
                or entry.get("MovieReleaseName")
                or entry.get("MovieName")
                or query
            ).strip()
            lang_name = str(entry.get("LanguageName") or lang_code).strip()
            seen_urls.add(dl)
            hits.append(
                OnlineSubtitleHit(
                    title=title,
                    language=lang_name,
                    format=fmt,
                    download_url=dl,
                    source="opensubtitles",
                )
            )
            if len(hits) >= limit:
                return hits
        if hits:
            break
    return hits


def _search_wyzie_subs(
    sess: requests.Session,
    query: str,
    *,
    iso2_lang: str,
    imdb_id: str,
    timeout: float,
    limit: int,
) -> list[OnlineSubtitleHit]:
    eff_imdb = str(imdb_id or "").strip().lower()
    if not eff_imdb:
        m_id = _IMDB_ID_RE.search(query)
        if m_id:
            eff_imdb = m_id.group(1).lower()
    if eff_imdb:
        url = f"https://sub.wyzie.ru/search?id={quote(eff_imdb, safe='')}&language={quote(iso2_lang, safe='')}"
    else:
        url = f"https://sub.wyzie.ru/search?query={quote(query, safe='')}&language={quote(iso2_lang, safe='')}"

    try:
        status, raw = _fetch_public_https_bytes(
            sess,
            url,
            headers={"User-Agent": _DEFAULT_UA, "Accept": "application/json"},
            timeout=timeout,
            max_bytes=_MAX_SEARCH_JSON_BYTES,
            exceed_error_label="Wyzie search response",
        )
        if status != 200 or not raw:
            return []
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return []

    rows: list[object] = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for key in ("subtitles", "data", "results"):
            cand = data.get(key)
            if isinstance(cand, list):
                rows = cand
                break

    hits: list[OnlineSubtitleHit] = []
    seen_urls: set[str] = set()
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        dl = _normalize_public_download_url(
            str(entry.get("url") or entry.get("download_url") or entry.get("SubDownloadLink") or ""),
            base_url="https://sub.wyzie.ru",
        )
        if not dl or dl in seen_urls:
            continue
        fmt = str(entry.get("format") or entry.get("SubFormat") or "").strip().lower().lstrip(".")
        if not fmt:
            ext = Path(urlsplit(dl).path).suffix.lower().lstrip(".")
            fmt = ext if ext in ("srt", "ass", "ssa", "vtt") else "srt"
        if fmt not in ("srt", "ass", "ssa", "vtt"):
            continue
        title = str(
            entry.get("release")
            or entry.get("fileName")
            or entry.get("title")
            or entry.get("display")
            or query
        ).strip()
        lang_name = str(entry.get("display") or entry.get("language") or entry.get("lang") or iso2_lang).strip()
        seen_urls.add(dl)
        hits.append(
            OnlineSubtitleHit(
                title=title,
                language=lang_name,
                format=fmt,
                download_url=dl,
                source="wyzie",
            )
        )
        if len(hits) >= limit:
            break
    return hits


def _search_podnapisi_open(
    sess: requests.Session,
    query: str,
    *,
    iso2_lang: str,
    timeout: float,
    limit: int,
) -> list[OnlineSubtitleHit]:
    url = f"https://www.podnapisi.net/subtitles/search/old?sXML=1&sK={quote(query, safe='')}"
    try:
        status, raw = _fetch_public_https_bytes(
            sess,
            url,
            headers={"User-Agent": _DEFAULT_UA, "Accept": "application/xml, application/json, text/xml"},
            timeout=timeout,
            max_bytes=_MAX_SEARCH_JSON_BYTES,
            exceed_error_label="Podnapisi search response",
        )
        if status != 200 or not raw:
            return []
        text = raw.decode("utf-8", errors="replace").lstrip()
    except Exception:
        return []

    hits: list[OnlineSubtitleHit] = []
    seen_urls: set[str] = set()
    if text.startswith("{") or text.startswith("["):
        try:
            payload = json.loads(text)
            rows = payload.get("data", []) if isinstance(payload, dict) else payload
        except Exception:
            rows = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                dl = _normalize_public_download_url(
                    str(row.get("download") or row.get("url") or ""),
                    base_url="https://www.podnapisi.net",
                )
                if not dl or dl in seen_urls:
                    continue
                seen_urls.add(dl)
                hits.append(
                    OnlineSubtitleHit(
                        title=str(row.get("title") or row.get("release") or query).strip(),
                        language=str(row.get("language") or iso2_lang).strip(),
                        format="srt",
                        download_url=dl,
                        source="podnapisi",
                    )
                )
                if len(hits) >= limit:
                    break
        return hits

    if not text.startswith("<"):
        return []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    for sub_el in root.findall(".//subtitle"):
        raw_dl = (sub_el.findtext("url") or "").strip()
        if raw_dl and not raw_dl.endswith("/download"):
            raw_dl = raw_dl.rstrip("/") + "/download"
        dl = _normalize_public_download_url(raw_dl, base_url="https://www.podnapisi.net")
        if not dl or dl in seen_urls:
            continue
        title = (sub_el.findtext("release") or sub_el.findtext("title") or query).strip()
        lang_name = (sub_el.findtext("languageName") or sub_el.findtext("language") or iso2_lang).strip()
        seen_urls.add(dl)
        hits.append(
            OnlineSubtitleHit(
                title=title,
                language=lang_name,
                format="srt",
                download_url=dl,
                source="podnapisi",
            )
        )
        if len(hits) >= limit:
            break
    return hits


def _search_yifysubtitles_open(
    sess: requests.Session,
    query: str,
    *,
    iso2_lang: str,
    timeout: float,
    limit: int,
) -> list[OnlineSubtitleHit]:
    url = f"https://yts-subs.com/search/ajax?mov={quote(query, safe='')}"
    try:
        status, raw = _fetch_public_https_bytes(
            sess,
            url,
            headers={"User-Agent": _DEFAULT_UA, "Accept": "application/json, text/html"},
            timeout=timeout,
            max_bytes=_MAX_SEARCH_JSON_BYTES,
            exceed_error_label="YIFY subtitle search response",
        )
        if status != 200 or not raw:
            return []
        text = raw.decode("utf-8", errors="replace").strip()
    except Exception:
        return []

    hits: list[OnlineSubtitleHit] = []
    seen_urls: set[str] = set()
    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
        except Exception:
            data = []
        rows = data if isinstance(data, list) else (data.get("subs") or data.get("results") or []) if isinstance(data, dict) else []
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            raw_dl = str(entry.get("download_url") or entry.get("zip") or entry.get("sub_url") or "")
            if not raw_dl:
                continue
            dl = _normalize_public_download_url(raw_dl, base_url="https://yts-subs.com")
            if not dl or dl in seen_urls:
                continue
            seen_urls.add(dl)
            hits.append(
                OnlineSubtitleHit(
                    title=str(entry.get("mov") or entry.get("title") or query).strip(),
                    language=str(entry.get("lang") or entry.get("language") or iso2_lang).strip(),
                    format="srt",
                    download_url=dl,
                    source="yifysubtitles",
                )
            )
            if len(hits) >= limit:
                return hits
        return hits

    # Direct `.zip` / `.srt` links embedded in HTML search responses
    for m in re.finditer(r'href=["\']([^"\']+\.(?:zip|srt|ass|vtt))["\']', text, re.IGNORECASE):
        dl = _normalize_public_download_url(html.unescape(m.group(1)), base_url="https://yts-subs.com")
        if not dl or dl in seen_urls:
            continue
        ext = Path(urlsplit(dl).path).suffix.lower().lstrip(".")
        fmt = ext if ext in ("srt", "ass", "ssa", "vtt") else "srt"
        seen_urls.add(dl)
        hits.append(
            OnlineSubtitleHit(
                title=Path(urlsplit(dl).path).stem or query,
                language=iso2_lang,
                format=fmt,
                download_url=dl,
                source="yifysubtitles",
            )
        )
        if len(hits) >= limit:
            break
    return hits


def search_online_subtitles(
    query: str,
    *,
    language: str = "zho",
    imdb_id: str = "",
    providers: Sequence[str] | None = None,
    merge_all_providers: bool = False,
    timeout: float = 6.0,
    limit: int = 10,
    proxy: str | None = None,
    session: requests.Session | None = None,
) -> list[OnlineSubtitleHit]:
    """Keyless multi-source HTTPS open subtitle lookup with automatic fallback; returns [] when offline."""
    q = str(query or "").strip()
    if not q and not imdb_id:
        return []
    cap = max(1, int(limit))
    os_langs, iso2_lang = _normalize_lang_codes(language)
    active_providers = tuple(str(p).strip().lower() for p in (providers or OPEN_SUBTITLE_PROVIDERS) if str(p).strip())

    owns_session = session is None
    sess = session if session is not None else _https_session(proxy)
    collected: list[OnlineSubtitleHit] = []
    seen_urls: set[str] = set()
    try:
        for provider in active_providers:
            rem = cap - len(collected)
            if rem <= 0:
                break
            batch: list[OnlineSubtitleHit] = []
            if provider == "opensubtitles":
                batch = _search_opensubtitles_rest(sess, q or imdb_id, os_langs=os_langs, timeout=timeout, limit=rem)
            elif provider in ("wyzie", "wyzie_subs"):
                batch = _search_wyzie_subs(
                    sess,
                    q,
                    iso2_lang=iso2_lang,
                    imdb_id=imdb_id,
                    timeout=timeout,
                    limit=rem,
                )
            elif provider in ("podnapisi", "podnapisi_xml"):
                batch = _search_podnapisi_open(sess, q or imdb_id, iso2_lang=iso2_lang, timeout=timeout, limit=rem)
            elif provider in ("yifysubtitles", "yts"):
                batch = _search_yifysubtitles_open(sess, q or imdb_id, iso2_lang=iso2_lang, timeout=timeout, limit=rem)

            for hit in batch:
                if hit.download_url not in seen_urls:
                    seen_urls.add(hit.download_url)
                    collected.append(hit)
                    if len(collected) >= cap:
                        break

            # Fallback mode: once a prioritized provider succeeds, return immediately unless merge_all_providers=True
            if collected and not merge_all_providers:
                break
    except Exception:
        return collected
    finally:
        if owns_session:
            try:
                sess.close()
            except Exception:
                pass
    return collected


def _decompress_subtitle_payload(
    raw: bytes,
    *,
    fmt: str = "",
    source_name: str = "",
    max_bytes: int = MAX_SUBTITLE_DECOMPRESSED_BYTES,
) -> tuple[bytes, str, str]:
    """Safely decompress raw / `.gz` / `.zip` subtitle bytes enforcing `<= max_bytes` streaming anti-bomb cap."""
    cap = max(1024, int(max_bytes))
    if len(raw) > cap:
        raise ValueError(f"Subtitle file exceeds {cap // (1024 * 1024)} MB limit")

    eff_fmt = str(fmt or "").strip().lower()
    eff_name = str(source_name or "").strip()

    if raw[:2] == b"\x1f\x8b":
        out = bytearray()
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            while True:
                chunk = gz.read(65536)
                if not chunk:
                    break
                out.extend(chunk)
                if len(out) > cap:
                    raise ValueError(f"Subtitle decompressed size exceeds {cap // (1024 * 1024)} MB limit")
        return bytes(out), eff_fmt, eff_name

    if raw[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_ZIP_MEMBERS:
                raise ValueError("Subtitle archive contains too many entries")
            for zinfo in infos:
                member = zinfo.filename
                if zinfo.is_dir():
                    continue
                norm_parts = Path(member).parts
                if ".." in norm_parts:
                    continue
                low = member.lower()
                if low.endswith(SUPPORTED_SUBTITLE_EXTS):
                    if zinfo.file_size > cap:
                        raise ValueError(f"Subtitle decompressed size exceeds {cap // (1024 * 1024)} MB limit")
                    out = bytearray()
                    with zf.open(zinfo, "r") as zf_member:
                        while True:
                            chunk = zf_member.read(65536)
                            if not chunk:
                                break
                            out.extend(chunk)
                            if len(out) > cap:
                                raise ValueError(
                                    f"Subtitle decompressed size exceeds {cap // (1024 * 1024)} MB limit"
                                )
                    eff_fmt = Path(member).suffix
                    if not eff_name:
                        eff_name = Path(member).name
                    return bytes(out), eff_fmt, eff_name
            raise ValueError("Subtitle archive contains no supported .srt/.ass/.vtt file")

    return raw, eff_fmt, eff_name


def download_online_subtitle(
    url: str,
    *,
    fmt: str = "",
    source_name: str = "",
    timeout: float = 8.0,
    proxy: str | None = None,
    session: requests.Session | None = None,
    cache_dir: str | Path | None = None,
    max_decompressed_bytes: int = MAX_SUBTITLE_DECOMPRESSED_BYTES,
) -> SubtitleTrack:
    """Download a subtitle over strictly public HTTPS (supports raw, `.gz`, and `.zip` `<= 5 MB` + atomic cache)."""
    clean_url = validate_public_subtitle_url(url, require_https=True)
    sp = urlsplit(clean_url)
    cap = max(1024, int(max_decompressed_bytes))

    # Fast warm cache lookup when cache_dir is provided
    if cache_dir is not None:
        cdir = Path(cache_dir)
        digest = hashlib.sha256(clean_url.encode("utf-8", errors="ignore")).hexdigest()[:32]
        for ext in SUPPORTED_SUBTITLE_EXTS:
            cached_fp = cdir / f"sub_{digest}{ext}"
            if cached_fp.is_file():
                try:
                    cached_track = load_subtitle_file(cached_fp)
                    if cached_track:
                        if source_name:
                            cached_track.source_name = str(source_name)
                        return cached_track
                except Exception:
                    pass

    owns_session = session is None
    sess = session if session is not None else _https_session(proxy)
    try:
        status, payload = _fetch_public_https_bytes(
            sess,
            clean_url,
            headers={"User-Agent": _DEFAULT_UA},
            timeout=timeout,
            max_bytes=cap,
            exceed_error_label="Subtitle file",
        )
        if status != 200:
            raise RuntimeError(f"Subtitle download failed: HTTP {status}")
    finally:
        if owns_session:
            try:
                sess.close()
            except Exception:
                pass

    raw, eff_fmt, eff_name = _decompress_subtitle_payload(
        payload,
        fmt=fmt,
        source_name=source_name,
        max_bytes=cap,
    )
    text = decode_subtitle_bytes(raw)
    cues = parse_subtitle_text(text, fmt=eff_fmt)
    final_name = eff_name or Path(sp.path).name or "online.srt"

    if cache_dir is not None and text.strip():
        norm_ext = str(eff_fmt or Path(final_name).suffix or ".srt").strip().lower()
        if not norm_ext.startswith("."):
            norm_ext = "." + norm_ext
        if norm_ext not in SUPPORTED_SUBTITLE_EXTS:
            norm_ext = ".srt"
        normalized_utf8 = text.replace("\r\n", "\n").replace("\r", "\n")
        save_subtitle_cache_atomic(cache_dir, clean_url, normalized_utf8, suffix=norm_ext)

    return SubtitleTrack(cues, source_name=final_name)
