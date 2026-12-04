"""Local & online subtitle parser, auto-decoder, binary-search lookup & HTTPS search for COZONE Cinema.

Supports:
- .srt, .ass / .ssa, and .vtt (WebVTT) subtitle formats.
- Automatic character encoding detection (UTF-8 BOM, UTF-16 LE/BE, UTF-8, GB18030, Big5).
- O(log N) binary-search `SubtitleTrack.cue_at(ms, offset_ms=...)` with overlapping-cue support.
- Bounded HTTPS open subtitle search & download with graceful offline fallback.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import gzip
import io
from pathlib import Path
import re
from urllib.parse import quote, urlsplit
import zipfile

import requests

_MAX_LOCAL_SUB_BYTES = 8 * 1024 * 1024
_MAX_REMOTE_SUB_BYTES = 2 * 1024 * 1024
_MAX_SEARCH_JSON_BYTES = 512 * 1024

_SRT_TIME_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[,.](\d{1,3})\s*-->\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[,.](\d{1,3})"
)
_ASS_TIME_RE = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})[.:](\d{1,3})$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_OVERRIDE_RE = re.compile(r"\{[^}]*\}")

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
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

    for enc in ("utf-8", "gb18030", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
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


class SubtitleTrack:
    """Sorted subtitle cue collection with O(log N) binary-search `cue_at`."""

    def __init__(
        self,
        cues: list[SubtitleCue],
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


def _https_session(proxy: str | None = None) -> requests.Session:
    sess = requests.Session()
    sess.trust_env = False
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    return sess


def search_online_subtitles(
    query: str,
    *,
    language: str = "zho",
    timeout: float = 6.0,
    limit: int = 10,
    proxy: str | None = None,
) -> list[OnlineSubtitleHit]:
    """Bounded HTTPS open subtitle lookup; returns [] gracefully when offline or rate-limited."""
    q = str(query or "").strip()
    if not q:
        return []
    lang = str(language or "zho").strip().lower()
    if lang in ("zh", "zh-cn", "chs", "cn"):
        lang = "zho"
    elif lang in ("en", "eng"):
        lang = "eng"
    url = f"https://rest.opensubtitles.org/search/query-{quote(q, safe='')}/sublanguageid-{quote(lang, safe='')}"
    sess = _https_session(proxy)
    hits: list[OnlineSubtitleHit] = []
    try:
        resp = sess.get(
            url,
            headers={"User-Agent": "TemporaryUserAgent", "Accept": "application/json"},
            timeout=(min(3.0, timeout), max(1.0, float(timeout))),
            stream=True,
        )
        try:
            if resp.status_code != 200:
                return []
            buf = bytearray()
            for ch in resp.iter_content(chunk_size=16384):
                if ch:
                    buf.extend(ch)
                    if len(buf) >= _MAX_SEARCH_JSON_BYTES:
                        break
            import json

            data = json.loads(buf.decode("utf-8", errors="replace"))
        finally:
            resp.close()
        if not isinstance(data, list):
            return []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            dl = str(entry.get("SubDownloadLink") or "").strip()
            if dl.startswith("http://"):
                dl = "https://" + dl[7:]
            if not dl.startswith("https://"):
                continue
            fmt = str(entry.get("SubFormat") or "srt").strip().lower()
            if fmt not in ("srt", "ass", "ssa", "vtt"):
                continue
            title = str(
                entry.get("SubFileName")
                or entry.get("MovieReleaseName")
                or entry.get("MovieName")
                or q
            ).strip()
            lang_name = str(entry.get("LanguageName") or lang).strip()
            hits.append(
                OnlineSubtitleHit(
                    title=title,
                    language=lang_name,
                    format=fmt,
                    download_url=dl,
                    source="opensubtitles",
                )
            )
            if len(hits) >= max(1, int(limit)):
                break
    except Exception:
        return []
    finally:
        try:
            sess.close()
        except Exception:
            pass
    return hits


def download_online_subtitle(
    url: str,
    *,
    fmt: str = "",
    source_name: str = "",
    timeout: float = 8.0,
    proxy: str | None = None,
) -> SubtitleTrack:
    """Download a subtitle over strictly HTTPS (supports raw, .gz, and .zip payloads)."""
    clean_url = str(url or "").strip()
    sp = urlsplit(clean_url)
    if sp.scheme.lower() != "https":
        raise ValueError("Online subtitle download requires an https:// URL")
    sess = _https_session(proxy)
    try:
        resp = sess.get(
            clean_url,
            headers={"User-Agent": _DEFAULT_UA},
            timeout=(min(3.5, timeout), max(1.0, float(timeout))),
            stream=True,
        )
        try:
            if resp.status_code != 200:
                raise RuntimeError(f"Subtitle download failed: HTTP {resp.status_code}")
            buf = bytearray()
            for ch in resp.iter_content(chunk_size=32768):
                if ch:
                    buf.extend(ch)
                    if len(buf) > _MAX_REMOTE_SUB_BYTES:
                        raise ValueError("Subtitle file exceeds 2 MB limit")
        finally:
            resp.close()
    finally:
        try:
            sess.close()
        except Exception:
            pass

    raw = bytes(buf)
    eff_fmt = str(fmt or "").strip().lower()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)[:_MAX_REMOTE_SUB_BYTES]
    elif raw[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for member in zf.namelist():
                low = member.lower()
                if low.endswith((".srt", ".ass", ".ssa", ".vtt")):
                    raw = zf.read(member)[:_MAX_REMOTE_SUB_BYTES]
                    eff_fmt = Path(member).suffix
                    if not source_name:
                        source_name = Path(member).name
                    break
    text = decode_subtitle_bytes(raw)
    cues = parse_subtitle_text(text, fmt=eff_fmt)
    return SubtitleTrack(cues, source_name=source_name or Path(sp.path).name or "online.srt")
