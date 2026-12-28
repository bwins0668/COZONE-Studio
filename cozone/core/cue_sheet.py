"""Pure-Python stdlib CUE sheet parser, virtual chapter resolver & FFmpeg lossless track splitter.

Supports UTF-8-SIG / UTF-8 / GB18030 / Big5 / Shift-JIS / CP1252 / UTF-16 ``.cue`` sheets,
converts ``INDEX 01 MM:SS:FF`` (75 frames/second) into milliseconds and exact sample frames,
resolves paired single-image lossless audio files (``.flac`` / ``.wav`` / ``.ape`` / ``.wv`` /
``.tta`` / ``.tak`` / ``.aiff`` / ``.dsf`` / ``.dff`` / ``.alac``) with fuzzy sibling stem
matching, and extracts individual chapters losslessly via bundled FFmpeg.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import unicodedata

from . import durable
from .live_ffmpeg_bridge import resolve_ffmpeg_exe

CUE_AUDIO_EXTS: tuple[str, ...] = (
    ".flac",
    ".wav",
    ".ape",
    ".wv",
    ".tta",
    ".tak",
    ".aiff",
    ".aif",
    ".dsf",
    ".dff",
    ".alac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".aac",
)

_FILE_RE = re.compile(r'^\s*FILE\s+(?:"([^"]+)"|\'([^\']+)\'|(\S+))(?:\s+.*)?$', re.I)
_FILE_LINE_RE = re.compile(r"^\s*FILE\s+(.*)$", re.I)
_FILE_TYPE_TAIL_RE = re.compile(r"\s+(?:WAVE|BINARY|MOTOROLA|AIFF|MP3|FLAC|APE|WV)\s*$", re.I)
_TRACK_RE = re.compile(r"^\s*TRACK\s+(\d{1,3})\s+([A-Z0-9/_-]+)\s*$", re.I)
_TITLE_RE = re.compile(r'^\s*TITLE\s+(?:"([^"]*)"|(.+?))\s*$', re.I)
_PERFORMER_RE = re.compile(r'^\s*PERFORMER\s+(?:"([^"]*)"|(.+?))\s*$', re.I)
_INDEX_RE = re.compile(r"^\s*INDEX\s+(\d{1,2})\s+(-?\d{1,6}):(-?\d{1,3}):(-?\d{1,3})(?:\s+.*)?$", re.I)
_REM_RE = re.compile(r'^\s*REM\s+([A-Z0-9_-]+)\s+(?:"([^"]*)"|(.+?))\s*$', re.I)
_BAD_FS_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_STEM_SEP_RE = re.compile(r"[\s_\-.\u3000–—－·・]+")
_STEM_BRACKET_TAG_RE = re.compile(r"\s*[\[\(（【][^\]\)）】]{1,40}[\]\)）】]")
_DISC_NUM_RE = re.compile(r"(?:cd|disc|disk)\s*0*(\d+)", re.I)
_MAX_CUE_MINUTES = 59_999

_SIMPLIFIED_CUE_CHARS = frozenset(
    "发烧专辑国语华选乐风爱时梦东声听见这们会个来过说还让给从对开问间现后经典录试遗忘陈奕迅张学友浮夸"
    "伦叶邓丽愿长红蓝鱼无损带钢协旧万与云亲双变场头实宝岛广归恋总戏战换断欢泪温满灯灵点独画电离节莲诗语读调谢车轻远连郑铁银错镜门阳阴难飞马鸟龙"
)
_TRADITIONAL_CUE_CHARS = frozenset(
    "發燒專輯國語華選樂風愛時夢東聲聽見這們會個來過說還讓給從對開問間現後臺灣粵遺錄試讀經典溫柔陳奕迅張學友"
    "倫葉鄧麗願長紅藍魚無損帶鋼協舊萬與雲親雙變場頭實寶島廣歸戀總戲戰換斷歡淚滿燈靈點獨畫電離節蓮詩語調謝車輕遠連鄭鐵銀錯鏡門陽陰難飛馬鳥龍"
)
_CP1252_COMMON_CHARS = frozenset(
    "ÀÁÂÃÄÅÆÇÈÉÊËÌÍÎÏÐÑÒÓÔÕÖØÙÚÛÜÝÞßàáâãäåæçèéêëìíîïðñòóôõöøùúûüýþÿŒœŠšŽžŸ–—‘’“”•…€"
)


@dataclass(frozen=True)
class CueTrack:
    """Single virtual chapter defined inside a ``.cue`` sheet."""

    index: int
    title: str
    performer: str
    start_ms: int
    end_ms: int | None
    audio_path: Path | None
    album: str = ""
    cue_path: Path | None = None
    pregap_ms: int = 0
    start_cd_frame: int | None = None
    end_cd_frame: int | None = None
    index_00_ms: int | None = None
    index_00_cd_frame: int | None = None

    @property
    def duration_ms(self) -> int:
        if self.end_ms is not None and self.end_ms > self.start_ms:
            return int(self.end_ms - self.start_ms)
        return 0

    @property
    def duration_sec(self) -> float:
        return round(self.duration_ms / 1000.0, 3) if self.duration_ms > 0 else 0.0


@dataclass(frozen=True)
class CueSheet:
    """Parsed ``.cue`` sheet metadata and ordered virtual chapters."""

    cue_path: Path | None
    title: str
    performer: str
    audio_path: Path | None
    tracks: tuple[CueTrack, ...]
    genre: str = ""
    date: str = ""


def _parse_cue_timecode_parts(
    mm: int | str,
    ss: int | str | None = None,
    ff: int | str | None = None,
) -> tuple[int, int, int]:
    if ss is None and ff is None:
        raw = str(mm or "").strip()
        parts = raw.split(":")
        if len(parts) != 3:
            raise ValueError(f"无效的 CUE 时间码：{raw!r}")
        m_i, s_i, f_i = int(parts[0]), int(parts[1]), int(parts[2])
    else:
        m_i = int(mm)
        s_i = int(ss or 0)
        f_i = int(ff or 0)
    if m_i < 0 or s_i < 0 or f_i < 0:
        raise ValueError("CUE 时间码不能为负数")
    return m_i, s_i, f_i


def cue_timestamp_to_cd_frames(
    mm: int | str,
    ss: int | str | None = None,
    ff: int | str | None = None,
) -> int:
    """Convert CUE ``MM:SS:FF`` (75 CD frames/sec) into exact integer CD frames."""
    m_i, s_i, f_i = _parse_cue_timecode_parts(mm, ss, ff)
    return (m_i * 60 + s_i) * 75 + f_i


def cue_timestamp_to_ms(mm: int | str, ss: int | str | None = None, ff: int | str | None = None) -> int:
    """Convert CUE ``MM:SS:FF`` (75 CD frames/sec) into integer milliseconds.

    Accepts either ``cue_timestamp_to_ms("03:45:30")`` or
    ``cue_timestamp_to_ms(3, 45, 30)``.
    """
    m_i, s_i, f_i = _parse_cue_timecode_parts(mm, ss, ff)
    return int(round((m_i * 60 + s_i) * 1000 + (f_i * 1000.0) / 75.0))


def _cd_frames_to_sample_frame(cd_frames: int, sample_rate: int) -> int:
    num = int(cd_frames) * int(sample_rate)
    if num % 75 == 0:
        return num // 75
    return int(round(num / 75.0))


def _ms_to_sample_frame(ms: int, sample_rate: int) -> int:
    num = int(ms) * int(sample_rate)
    if num % 1000 == 0:
        return num // 1000
    return int(round(num / 1000.0))


def _clamp_cue_timecode_parts(mm: int, ss: int, ff: int) -> tuple[int, int, int]:
    """Clamp negative or absurdly huge CUE timecode components without crashing."""
    if mm < 0:
        return 0, 0, 0
    return min(int(mm), _MAX_CUE_MINUTES), max(0, int(ss)), max(0, int(ff))


def _safe_parse_timecode_string(raw: str) -> tuple[int, int] | None:
    """Safely parse ``MM:SS:FF`` (clamping out-of-range negatives/extremes) into ``(ms, cd_frames)``."""
    stripped = str(raw or "").strip()
    parts = stripped.split(":")
    if len(parts) != 3:
        return None
    try:
        m_i, s_i, f_i = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if stripped.startswith("-") or m_i < 0:
        return 0, 0
    m_c, s_c, f_c = _clamp_cue_timecode_parts(m_i, s_i, f_i)
    return cue_timestamp_to_ms(m_c, s_c, f_c), cue_timestamp_to_cd_frames(m_c, s_c, f_c)


def _parse_file_directive_line(line: str) -> str | None:
    """Extract the audio filename from a CUE ``FILE`` line (quoted, single-quoted, or unquoted)."""
    m = _FILE_LINE_RE.match(line)
    if not m:
        return None
    rest = m.group(1).strip()
    if not rest:
        return None
    if rest[0] in ('"', "'"):
        q = rest[0]
        end = rest.find(q, 1)
        extracted = rest[1:end] if end > 0 else rest[1:]
        return extracted.strip()
    cleaned = _FILE_TYPE_TAIL_RE.sub("", rest).strip()
    return cleaned or rest.split(None, 1)[0]


def _has_consecutive_high_bytes(raw: bytes) -> bool:
    prev = False
    for b in raw:
        hi = b >= 0x80
        if hi and prev:
            return True
        prev = hi
    return False


def _score_legacy_cue_candidates(
    raw: bytes,
    *,
    gb_text: str | None,
    big5_text: str | None,
    big5_strict: bool,
    sjis_text: str | None,
    cp1252_text: str | None,
) -> tuple[str, str]:
    """Select the highest-confidence legacy encoding among GB18030, Big5, Shift-JIS, and CP1252."""
    n = len(raw)

    def _char_plausibility(txt: str, kind: str) -> int:
        sc = 0
        tlen = len(txt)
        for idx, ch in enumerate(txt):
            cp = ord(ch)
            if cp < 0x20 and ch not in ("\r", "\n", "\t"):
                sc -= 25
            elif cp == 0xFFFD or (0xE000 <= cp <= 0xF8FF) or (0x80 <= cp <= 0x9F):
                sc -= 25
            elif 0xFF61 <= cp <= 0xFF9F:
                sc -= 14
            elif (0x0370 <= cp <= 0x04FF) or (0x2500 <= cp <= 0x259F):
                sc -= 8
            elif (0x3041 <= cp <= 0x3096) or (0x30A1 <= cp <= 0x30FA) or cp == 0x30FC:
                sc += 8 if kind == "shift_jis" else -3
            elif 0x3400 <= cp <= 0x4DBF:
                sc -= 5
            elif 0x4E00 <= cp <= 0x9FFF:
                sc += 1
                if kind == "gb18030" and ch in _SIMPLIFIED_CUE_CHARS and ch not in _TRADITIONAL_CUE_CHARS:
                    sc += 6
                elif kind == "big5" and ch in _TRADITIONAL_CUE_CHARS and ch not in _SIMPLIFIED_CUE_CHARS:
                    sc += 6
                # Penalize isolated CJK glyphs sandwiched between ASCII lowercase letters (typical CP1252 misdecode)
                prev_ch = txt[idx - 1] if idx > 0 else ""
                next_ch = txt[idx + 1] if idx + 1 < tlen else ""
                if prev_ch.isascii() and prev_ch.isalpha() and next_ch.isascii() and next_ch.isalpha():
                    sc -= 14
            elif kind == "cp1252" and ch in _CP1252_COMMON_CHARS:
                prev_ch = txt[idx - 1] if idx > 0 else ""
                next_ch = txt[idx + 1] if idx + 1 < tlen else ""
                if (prev_ch.isascii() and prev_ch.isalpha()) or (next_ch.isascii() and next_ch.isalpha()):
                    sc += 8
                else:
                    sc += 3
        return sc

    candidates: list[tuple[int, int, str, str]] = []

    if gb_text is not None:
        g_bytes = 0
        i = 0
        while i < n:
            b0 = raw[i]
            if b0 < 0x80:
                i += 1
            elif i + 1 < n and 0x81 <= b0 <= 0xFE:
                b1 = raw[i + 1]
                if 0x30 <= b1 <= 0x39 and i + 3 < n:
                    g_bytes -= 16
                    i += 4
                    continue
                if 0xA1 <= b0 <= 0xA3 and 0xA1 <= b1 <= 0xFE:
                    g_bytes += 5
                elif 0xB0 <= b0 <= 0xD7 and 0xA1 <= b1 <= 0xFE:
                    g_bytes += 9 if b0 >= 0xC7 else 6
                elif 0xD8 <= b0 <= 0xF7 and 0xA1 <= b1 <= 0xFE:
                    g_bytes += 3
                elif 0xA4 <= b0 <= 0xAF and 0xA1 <= b1 <= 0xFE:
                    g_bytes -= 8
                else:
                    g_bytes -= 4
                i += 2
            else:
                i += 1
        candidates.append((g_bytes + _char_plausibility(gb_text, "gb18030"), 4, gb_text, "gb18030"))

    if big5_text is not None:
        b_bytes = 8 if big5_strict else 0
        i = 0
        while i < n:
            b0 = raw[i]
            if b0 < 0x80:
                i += 1
            elif i + 1 < n and 0x81 <= b0 <= 0xFE:
                b1 = raw[i + 1]
                if 0xA1 <= b0 <= 0xA3 and ((0x40 <= b1 <= 0x7E) or (0xA1 <= b1 <= 0xFE)):
                    b_bytes += 5
                elif 0xA4 <= b0 <= 0xC6:
                    if 0x40 <= b1 <= 0x7E:
                        b_bytes += 12
                    elif b0 <= 0xAF:
                        b_bytes += 7
                    else:
                        b_bytes += 4
                elif 0xC9 <= b0 <= 0xF9:
                    b_bytes -= 5
                else:
                    b_bytes -= 6
                i += 2
            else:
                i += 1
        candidates.append((b_bytes + _char_plausibility(big5_text, "big5"), 3, big5_text, "big5"))

    if sjis_text is not None:
        s_bytes = 0
        i = 0
        while i < n:
            b0 = raw[i]
            if b0 < 0x80:
                i += 1
            elif 0xA1 <= b0 <= 0xDF:
                s_bytes -= 10
                i += 1
            elif i + 1 < n and ((0x81 <= b0 <= 0x9F) or (0xE0 <= b0 <= 0xFC)):
                b1 = raw[i + 1]
                if b0 in (0x82, 0x83):
                    s_bytes += 14
                elif b0 == 0x81 and 0x40 <= b1 <= 0xAC:
                    s_bytes += 8
                elif 0x88 <= b0 <= 0x9F:
                    s_bytes += 6
                else:
                    s_bytes += 1
                i += 2
            else:
                i += 1
        candidates.append((s_bytes + _char_plausibility(sjis_text, "shift_jis"), 2, sjis_text, "shift_jis"))

    if cp1252_text is not None:
        # CP1252 scores positively only for genuine single-byte Western Latin / typography runs;
        # consecutive high bytes (typical of CJK multi-byte pairs) are penalized.
        w_bytes = 0
        i = 0
        while i < n:
            b0 = raw[i]
            if b0 < 0x80:
                i += 1
                continue
            prev_hi = i > 0 and raw[i - 1] >= 0x80
            next_hi = i + 1 < n and raw[i + 1] >= 0x80
            if prev_hi or next_hi:
                w_bytes -= 4
            elif 0xC0 <= b0 <= 0xFF or b0 in (0x80, 0x85, 0x91, 0x92, 0x93, 0x94, 0x96, 0x97):
                w_bytes += 4
            else:
                w_bytes -= 6
            i += 1
        candidates.append((w_bytes + _char_plausibility(cp1252_text, "cp1252"), 1, cp1252_text, "cp1252"))

    candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
    best = candidates[0]
    return best[2], best[3]


def decode_cue_bytes_with_encoding(raw: bytes) -> tuple[str, str]:
    """Decode raw ``.cue`` bytes and return ``(text, detected_encoding)``.

    Supports UTF-16 (BOM & BOM-less), UTF-8-SIG, UTF-8, GB18030, Big5, Shift-JIS (CP932),
    and CP1252 fallback without garbling Chinese/Japanese SACD/HiFi sheets.
    """
    if not raw:
        return "", "utf-8"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16").lstrip("\ufeff"), "utf-16"
        except UnicodeDecodeError:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig").lstrip("\ufeff"), "utf-8-sig"
        except UnicodeDecodeError:
            pass
    # Detect BOM-less UTF-16LE/BE by NUL byte pattern in first 256 bytes
    sample = raw[:256]
    if b"\x00" in sample:
        even_zeros = sum(1 for b in sample[0::2] if b == 0)
        odd_zeros = sum(1 for b in sample[1::2] if b == 0)
        for enc in (("utf-16-le", "utf-16-be") if odd_zeros >= even_zeros else ("utf-16-be", "utf-16-le")):
            try:
                decoded = raw.decode(enc).lstrip("\ufeff")
                if "TRACK" in decoded.upper() or "FILE" in decoded.upper():
                    return decoded, enc
            except UnicodeDecodeError:
                continue

    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    gb_text: str | None = None
    big5_text: str | None = None
    big5_strict = False
    sjis_text: str | None = None
    cp1252_text: str | None = None

    try:
        gb_text = raw.decode("gb18030")
    except UnicodeDecodeError:
        gb_text = None

    try:
        big5_text = raw.decode("big5")
        big5_strict = True
    except UnicodeDecodeError:
        try:
            big5_text = raw.decode("big5hkscs")
        except UnicodeDecodeError:
            big5_text = None

    for sjis_enc in ("cp932", "shift_jis"):
        try:
            sjis_text = raw.decode(sjis_enc)
            break
        except UnicodeDecodeError:
            continue

    try:
        cp1252_text = raw.decode("cp1252")
    except UnicodeDecodeError:
        cp1252_text = None

    # Lossy recovery when stray/corrupt bytes (common in Baidu Netdisk CUE comments) break strict decoding
    if gb_text is None and big5_text is None and sjis_text is None:
        if _has_consecutive_high_bytes(raw) or cp1252_text is None:
            gb_text = raw.decode("gb18030", errors="replace")
            big5_text = raw.decode("big5hkscs", errors="replace")
            big5_strict = False
            sjis_text = raw.decode("cp932", errors="replace")
            if cp1252_text is None:
                cp1252_text = raw.decode("cp1252", errors="replace")

    if any(t is not None for t in (gb_text, big5_text, sjis_text, cp1252_text)):
        return _score_legacy_cue_candidates(
            raw,
            gb_text=gb_text,
            big5_text=big5_text,
            big5_strict=big5_strict,
            sjis_text=sjis_text,
            cp1252_text=cp1252_text,
        )

    return raw.decode("utf-8", errors="replace"), "utf-8"


def decode_cue_bytes(raw: bytes) -> str:
    """Decode raw ``.cue`` bytes supporting UTF-16, UTF-8-SIG, UTF-8, GB18030, Big5, Shift-JIS, and CP1252."""
    text, _enc = decode_cue_bytes_with_encoding(raw)
    return text


def _strip_audio_ext_from_stem(stem: str) -> str:
    low = stem.casefold()
    for ext in CUE_AUDIO_EXTS:
        if low.endswith(ext):
            return stem[: -len(ext)]
    return stem


def _normalize_fuzzy_stem(stem: str) -> str:
    base = unicodedata.normalize("NFKC", _strip_audio_ext_from_stem(str(stem or "").strip()))
    return _STEM_SEP_RE.sub("", base.casefold())


def _normalize_core_stem(stem: str) -> str:
    base = unicodedata.normalize("NFKC", _strip_audio_ext_from_stem(str(stem or "").strip()))
    stripped = _STEM_BRACKET_TAG_RE.sub("", base).strip()
    return _STEM_SEP_RE.sub("", (stripped or base).casefold())


def _disc_number_hint(stem: str) -> str | None:
    m = _DISC_NUM_RE.search(stem)
    return m.group(1) if m else None


def _fuzzy_match_audio_sibling(want_stems: Sequence[str], audio_siblings: Sequence[Path]) -> Path | None:
    if not audio_siblings:
        return None
    ext_rank = {ext: idx for idx, ext in enumerate(CUE_AUDIO_EXTS)}

    def _sort_key(p: Path) -> tuple[int, str]:
        return (ext_rank.get(p.suffix.lower(), 999), p.name.casefold())

    ordered = sorted(audio_siblings, key=_sort_key)

    # 1. Exact separator-insensitive normalized stem match (e.g. "Album_CD1" <-> "Album - CD1")
    for raw_stem in want_stems:
        norm = _normalize_fuzzy_stem(raw_stem)
        if not norm:
            continue
        for sib in ordered:
            if _normalize_fuzzy_stem(sib.stem) == norm:
                return sib.resolve()

    # 2. Tag-stripped core stem match (e.g. "Album" <-> "Album [24bit-96kHz]")
    for raw_stem in want_stems:
        core = _normalize_core_stem(raw_stem)
        if len(core) < 2:
            continue
        want_disc = _disc_number_hint(raw_stem)
        matches: list[Path] = []
        for sib in ordered:
            sib_disc = _disc_number_hint(sib.stem)
            if want_disc is not None and sib_disc is not None and want_disc != sib_disc:
                continue
            sib_core = _normalize_core_stem(sib.stem)
            if sib_core == core:
                matches.append(sib)
        if matches:
            return matches[0].resolve()

    # 3. Prefix/containment match when unambiguous (respecting disc numbers)
    for raw_stem in want_stems:
        core = _normalize_core_stem(raw_stem)
        if len(core) < 4:
            continue
        want_disc = _disc_number_hint(raw_stem)
        scored: list[tuple[int, int, Path]] = []
        for sib in ordered:
            sib_disc = _disc_number_hint(sib.stem)
            if want_disc is not None and sib_disc is not None and want_disc != sib_disc:
                continue
            sib_core = _normalize_core_stem(sib.stem)
            if len(sib_core) < 4:
                continue
            if sib_core.startswith(core) or core.startswith(sib_core):
                overlap = min(len(core), len(sib_core))
                longest = max(len(core), len(sib_core))
                if overlap * 2 >= longest:
                    scored.append((overlap, -ext_rank.get(sib.suffix.lower(), 999), sib))
        if len(scored) == 1:
            return scored[0][2].resolve()
        if len(scored) > 1:
            scored.sort(key=lambda r: (r[0], r[1]), reverse=True)
            if scored[0][0] > scored[1][0]:
                return scored[0][2].resolve()
    return None


def _resolve_relative_subdir_ci(parent_res: Path, rel_parts: Sequence[str]) -> Path | None:
    cur = parent_res
    for part in rel_parts:
        if not part or part == ".":
            continue
        if part == "..":
            return None
        direct = cur / part
        if direct.is_dir():
            cur = direct
            continue
        try:
            want = part.casefold()
            hit = next((p for p in cur.iterdir() if p.is_dir() and p.name.casefold() == want), None)
        except OSError:
            return None
        if hit is None:
            return None
        cur = hit
    try:
        resolved = cur.resolve()
    except OSError:
        return None
    if resolved == parent_res or parent_res in resolved.parents:
        return resolved
    return None


def resolve_cue_audio_file(cue_path: Path | str | None, file_directive: str) -> Path | None:
    """Resolve a CUE ``FILE`` directive to an existing audio file next to ``cue_path``."""
    if cue_path is None:
        return None
    cp = Path(cue_path)
    parent = cp.parent
    if not parent.is_dir():
        return None

    directive = str(file_directive or "").strip().strip('"').strip("'")
    base_name = ""
    if directive:
        # Guard against directory traversal outside parent while allowing simple relative names
        norm_dir = directive.replace("\\", "/")
        posix_parts = PurePosixPath(norm_dir).parts
        if ".." in posix_parts:
            return None
        base_name = Path(norm_dir).name
        direct = parent / norm_dir
        try:
            parent_res = parent.resolve()
            direct_res = direct.resolve()
            if direct_res.is_file() and parent_res in direct_res.parents:
                return direct_res
            # Also try case-insensitive relative subfolder resolution (excluding absolute paths)
            is_abs_hint = norm_dir.startswith("/") or (len(norm_dir) >= 2 and norm_dir[1] == ":")
            if "/" in norm_dir and not is_abs_hint:
                rel_dir_parts = posix_parts[:-1]
                sub_parent = _resolve_relative_subdir_ci(parent_res, rel_dir_parts)
                if sub_parent is not None and parent_res in sub_parent.parents:
                    sub_sibs = {p.name.casefold(): p for p in sub_parent.iterdir() if p.is_file()}
                    hit_exact = sub_sibs.get(base_name.casefold())
                    if hit_exact is not None:
                        return hit_exact.resolve()
                    sub_stem_raw = Path(base_name).stem
                    for sc in (sub_stem_raw.casefold(), _strip_audio_ext_from_stem(sub_stem_raw).casefold()):
                        for ext in CUE_AUDIO_EXTS:
                            hit = sub_sibs.get(f"{sc}{ext}")
                            if hit is not None:
                                return hit.resolve()
        except OSError:
            pass
        if base_name:
            cand_base = parent / base_name
            if cand_base.is_file():
                return cand_base.resolve()

    try:
        siblings = [p for p in parent.iterdir() if p.is_file()]
    except OSError:
        return None

    by_lower = {p.name.casefold(): p for p in siblings}
    want_stems: list[str] = []
    if base_name:
        exact_ci = by_lower.get(base_name.casefold())
        if exact_ci is not None:
            return exact_ci.resolve()
        # Same stem with a lossless/audio extension (e.g. CUE declares .WAV while disk has .FLAC/.APE/.WV/.DSF)
        want_stem_raw = Path(base_name).stem
        want_clean_stem = _strip_audio_ext_from_stem(want_stem_raw)
        want_stems.append(want_stem_raw)
        if want_clean_stem != want_stem_raw:
            want_stems.append(want_clean_stem)
        for want_stem in (want_stem_raw.casefold(), want_clean_stem.casefold()):
            for ext in CUE_AUDIO_EXTS:
                hit = by_lower.get(f"{want_stem}{ext}")
                if hit is not None:
                    return hit.resolve()

    # Handle double-extension CUE names (e.g. "album.flac.cue" -> "album.flac" or "album.wav.cue" -> "album.flac")
    cue_stem_exact = by_lower.get(cp.stem.casefold())
    if cue_stem_exact is not None and cue_stem_exact.suffix.lower() in CUE_AUDIO_EXTS:
        return cue_stem_exact.resolve()

    cue_clean_stem = _strip_audio_ext_from_stem(cp.stem)
    want_stems.append(cp.stem)
    if cue_clean_stem != cp.stem:
        want_stems.append(cue_clean_stem)
    for stem_cand in (cp.stem.casefold(), cue_clean_stem.casefold()):
        for ext in CUE_AUDIO_EXTS:
            hit = by_lower.get(f"{stem_cand}{ext}")
            if hit is not None:
                return hit.resolve()

    audio_siblings = [p for p in siblings if p.suffix.lower() in CUE_AUDIO_EXTS]

    # Fuzzy sibling stem match (handles punctuation/spacing/tag differences like "Album_CD1" vs "Album - CD1.flac")
    fuzzy_hit = _fuzzy_match_audio_sibling(want_stems, audio_siblings)
    if fuzzy_hit is not None:
        return fuzzy_hit

    # Fallback: single audio image file sitting in the same folder
    if len(audio_siblings) == 1:
        return audio_siblings[0].resolve()
    return None


def _strip_quotes(val: str | None) -> str:
    return str(val or "").strip().strip('"').strip()


def parse_cue_text(
    text: str,
    *,
    cue_path: Path | str | None = None,
    total_duration_ms: int | None = None,
) -> CueSheet:
    """Parse decoded ``.cue`` sheet text into a structured :class:`CueSheet`."""
    cp = Path(cue_path).resolve() if cue_path is not None else None
    album_title = ""
    album_performer = ""
    album_genre = ""
    album_date = ""
    current_file = ""
    first_audio_path: Path | None = None

    raw_tracks: list[dict[str, object]] = []
    cur: dict[str, object] | None = None

    cleaned_text = str(text or "").lstrip("\ufeff")
    for raw_line in cleaned_text.splitlines():
        line = raw_line.strip().lstrip("\ufeff")
        if not line:
            continue

        m_rem = _REM_RE.match(line)
        if m_rem and cur is None:
            rem_key = m_rem.group(1).upper()
            rem_val = _strip_quotes(m_rem.group(2) if m_rem.group(2) is not None else m_rem.group(3))
            if rem_key == "GENRE" and not album_genre:
                album_genre = rem_val
            elif rem_key == "DATE" and not album_date:
                album_date = rem_val
            continue

        parsed_file = _parse_file_directive_line(line)
        if parsed_file is not None:
            current_file = _strip_quotes(parsed_file)
            if first_audio_path is None:
                first_audio_path = resolve_cue_audio_file(cp, current_file)
            continue

        m_track = _TRACK_RE.match(line)
        if m_track:
            idx = int(m_track.group(1))
            t_type = m_track.group(2).upper()
            cur = {
                "index": idx,
                "is_audio": t_type == "AUDIO",
                "title": "",
                "performer": "",
                "file": current_file,
                "index_00": None,
                "index_01": None,
                "index_00_cd": None,
                "index_01_cd": None,
            }
            raw_tracks.append(cur)
            continue

        m_title = _TITLE_RE.match(line)
        if m_title:
            val = _strip_quotes(m_title.group(1) if m_title.group(1) is not None else m_title.group(2))
            if cur is None:
                album_title = val
            else:
                cur["title"] = val
            continue

        m_perf = _PERFORMER_RE.match(line)
        if m_perf:
            val = _strip_quotes(m_perf.group(1) if m_perf.group(1) is not None else m_perf.group(2))
            if cur is None:
                album_performer = val
            else:
                cur["performer"] = val
            continue

        m_idx = _INDEX_RE.match(line)
        if m_idx and cur is not None:
            idx_no = int(m_idx.group(1))
            if m_idx.group(2).startswith("-"):
                mm_i, ss_i, ff_i = 0, 0, 0
            else:
                mm_i, ss_i, ff_i = _clamp_cue_timecode_parts(
                    int(m_idx.group(2)),
                    int(m_idx.group(3)),
                    int(m_idx.group(4)),
                )
            ms = cue_timestamp_to_ms(mm_i, ss_i, ff_i)
            cd_f = cue_timestamp_to_cd_frames(mm_i, ss_i, ff_i)
            if idx_no == 0 and cur["index_00"] is None:
                cur["index_00"] = ms
                cur["index_00_cd"] = cd_f
            elif idx_no == 1 and cur["index_01"] is None:
                cur["index_01"] = ms
                cur["index_01_cd"] = cd_f

    audio_entries = [t for t in raw_tracks if t.get("is_audio") and (t.get("index_01") is not None or t.get("index_00") is not None)]
    resolved_cache: dict[str, Path | None] = {}

    def _resolve_file(fname: str) -> Path | None:
        if fname not in resolved_cache:
            resolved_cache[fname] = resolve_cue_audio_file(cp, fname)
        return resolved_cache[fname]

    tot_limit_ms: int | None = (
        int(total_duration_ms) if (total_duration_ms is not None and int(total_duration_ms) > 0) else None
    )

    tracks: list[CueTrack] = []
    for pos, item in enumerate(audio_entries):
        f_ref = str(item.get("file") or "")
        audio_p = _resolve_file(f_ref)
        if first_audio_path is None and audio_p is not None:
            first_audio_path = audio_p

        start_ms = max(0, int(item["index_01"] if item["index_01"] is not None else item["index_00"]))
        start_cd: int | None = max(0, int(item["index_01_cd"] if item["index_01_cd"] is not None else item["index_00_cd"]))
        idx00_ms = max(0, int(item["index_00"])) if item["index_00"] is not None else None
        idx00_cd = max(0, int(item["index_00_cd"])) if item["index_00_cd"] is not None else None
        if idx00_ms is not None and idx00_ms > start_ms:
            idx00_ms = start_ms
            idx00_cd = start_cd
        pregap_ms = max(0, start_ms - idx00_ms) if idx00_ms is not None else 0

        end_ms: int | None = None
        end_cd: int | None = None
        is_last_in_file = True
        if pos + 1 < len(audio_entries):
            nxt = audio_entries[pos + 1]
            nxt_file = str(nxt.get("file") or "")
            same_file = (nxt_file.casefold() == f_ref.casefold()) or (
                audio_p is not None and _resolve_file(nxt_file) == audio_p
            )
            if same_file:
                is_last_in_file = False
                nxt_start = max(0, int(nxt["index_01"] if nxt["index_01"] is not None else nxt["index_00"]))
                nxt_start_cd = nxt.get("index_01_cd") if nxt.get("index_01") is not None else nxt.get("index_00_cd")
                nxt_idx00 = max(0, int(nxt["index_00"])) if nxt.get("index_00") is not None else None
                if nxt_idx00 is not None and start_ms < nxt_idx00 <= nxt_start:
                    end_ms = nxt_idx00
                    end_cd = int(nxt["index_00_cd"]) if nxt.get("index_00_cd") is not None else None
                elif nxt_start > start_ms:
                    end_ms = nxt_start
                    end_cd = int(nxt_start_cd) if nxt_start_cd is not None else None
                else:
                    # Non-monotonic/corrupt next track timestamp: clamp cleanly to zero-length boundary
                    end_ms = start_ms
                    end_cd = start_cd

        if tot_limit_ms is not None:
            if start_ms > tot_limit_ms:
                start_ms = tot_limit_ms
                start_cd = None
                if idx00_ms is not None and idx00_ms > tot_limit_ms:
                    idx00_ms = tot_limit_ms
                    idx00_cd = None
                pregap_ms = max(0, start_ms - idx00_ms) if idx00_ms is not None else 0
            if end_ms is None:
                if is_last_in_file:
                    end_ms = tot_limit_ms
                    end_cd = None
            else:
                if end_ms > tot_limit_ms:
                    end_ms = tot_limit_ms
                    end_cd = None
                if end_ms < start_ms:
                    end_ms = start_ms
                    end_cd = start_cd

        t_index = int(item["index"])
        t_title = str(item.get("title") or "").strip() or f"Track {t_index:02d}"
        t_perf = str(item.get("performer") or "").strip() or album_performer
        tracks.append(
            CueTrack(
                index=t_index,
                title=t_title,
                performer=t_perf,
                start_ms=start_ms,
                end_ms=end_ms,
                audio_path=audio_p,
                album=album_title or (cp.stem if cp is not None else ""),
                cue_path=cp,
                pregap_ms=pregap_ms,
                start_cd_frame=start_cd,
                end_cd_frame=end_cd,
                index_00_ms=idx00_ms,
                index_00_cd_frame=idx00_cd,
            )
        )

    return CueSheet(
        cue_path=cp,
        title=album_title or (cp.stem if cp is not None else ""),
        performer=album_performer,
        audio_path=first_audio_path,
        tracks=tuple(tracks),
        genre=album_genre,
        date=album_date,
    )


def _extract_window_spec(item: CueTrack | Mapping[str, object], default_index: int) -> dict[str, object]:
    if isinstance(item, CueTrack):
        start_ms = max(0, int(item.start_ms))
        idx00_ms = max(0, int(item.index_00_ms)) if item.index_00_ms is not None else None
        idx00_cd = item.index_00_cd_frame
        if idx00_ms is not None and idx00_ms > start_ms:
            idx00_ms = start_ms
            idx00_cd = item.start_cd_frame
        end_ms = max(0, int(item.end_ms)) if item.end_ms is not None else None
        return {
            "index": int(item.index),
            "title": str(item.title or ""),
            "performer": str(item.performer or ""),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "pregap_ms": max(0, int(item.pregap_ms or 0)),
            "start_cd_frame": item.start_cd_frame,
            "end_cd_frame": item.end_cd_frame,
            "index_00_ms": idx00_ms,
            "index_00_cd_frame": idx00_cd,
            "file_key": str(item.audio_path).casefold() if item.audio_path is not None else "",
        }
    if isinstance(item, Mapping):
        idx = int(item.get("index") or item.get("track_no") or item.get("track") or default_index)
        idx00_raw = item.get("index_00")
        idx01_raw = item.get("index_01")
        idx00_ms: int | None = None
        idx00_cd: int | None = None
        start_ms: int | None = None
        start_cd: int | None = None

        if isinstance(idx00_raw, str) and ":" in idx00_raw:
            parsed00 = _safe_parse_timecode_string(idx00_raw)
            if parsed00 is not None:
                idx00_ms, idx00_cd = parsed00
        elif idx00_raw is not None:
            try:
                idx00_ms = max(0, int(idx00_raw))
            except (TypeError, ValueError):
                idx00_ms = None
        elif item.get("index_00_ms") is not None:
            try:
                idx00_ms = max(0, int(item["index_00_ms"]))
            except (TypeError, ValueError):
                idx00_ms = None

        if isinstance(idx01_raw, str) and ":" in idx01_raw:
            parsed01 = _safe_parse_timecode_string(idx01_raw)
            if parsed01 is not None:
                start_ms, start_cd = parsed01
        elif idx01_raw is not None:
            try:
                start_ms = max(0, int(idx01_raw))
            except (TypeError, ValueError):
                start_ms = None

        if start_ms is None:
            raw_start = item.get("start_ms")
            if isinstance(raw_start, str) and ":" in raw_start:
                parsed_st = _safe_parse_timecode_string(raw_start)
                if parsed_st is not None:
                    start_ms, start_cd = parsed_st
            elif raw_start is not None:
                try:
                    start_ms = max(0, int(raw_start))
                except (TypeError, ValueError):
                    start_ms = 0
            elif idx00_ms is not None:
                start_ms = idx00_ms
                start_cd = idx00_cd
            else:
                start_ms = 0

        if item.get("start_cd_frame") is not None:
            try:
                start_cd = max(0, int(item["start_cd_frame"]))
            except (TypeError, ValueError):
                pass
        if item.get("index_00_cd_frame") is not None:
            try:
                idx00_cd = max(0, int(item["index_00_cd_frame"]))
            except (TypeError, ValueError):
                pass

        end_ms_raw = item.get("end_ms")
        end_ms: int | None = None
        end_cd: int | None = None
        if item.get("end_cd_frame") is not None:
            try:
                end_cd = max(0, int(item["end_cd_frame"]))
            except (TypeError, ValueError):
                end_cd = None
        if isinstance(end_ms_raw, str) and ":" in end_ms_raw:
            parsed_end = _safe_parse_timecode_string(end_ms_raw)
            if parsed_end is not None:
                end_ms, parsed_end_cd = parsed_end
                if end_cd is None:
                    end_cd = parsed_end_cd
        elif end_ms_raw is not None:
            try:
                val_end = int(end_ms_raw)
                if val_end > 0:
                    end_ms = val_end
            except (TypeError, ValueError):
                end_ms = None

        if idx00_ms is not None and idx00_ms > start_ms:
            idx00_ms = start_ms
            idx00_cd = start_cd

        pregap_ms = max(0, int(item.get("pregap_ms") or 0))
        if pregap_ms == 0 and idx00_ms is not None and start_ms > idx00_ms:
            pregap_ms = int(start_ms - idx00_ms)
        if idx00_ms is None and pregap_ms > 0 and start_ms >= pregap_ms:
            idx00_ms = int(start_ms - pregap_ms)

        fk = item.get("audio_path") or item.get("file") or ""
        return {
            "index": idx,
            "title": str(item.get("title") or ""),
            "performer": str(item.get("performer") or item.get("artist") or ""),
            "start_ms": int(start_ms),
            "end_ms": end_ms,
            "pregap_ms": pregap_ms,
            "start_cd_frame": start_cd,
            "end_cd_frame": end_cd,
            "index_00_ms": idx00_ms,
            "index_00_cd_frame": idx00_cd,
            "file_key": str(fk).casefold() if fk else "",
        }
    raise TypeError(f"不支持的 CUE 音轨类型：{type(item).__name__}")


def compute_cue_track_windows(
    tracks: CueSheet | Sequence[CueTrack | Mapping[str, object]],
    total_duration_ms: int = 0,
    sample_rate: int = 44100,
) -> list[dict[str, object]]:
    """Compute sample-accurate ``[start_ms, end_ms]`` and ``[start_frame, end_frame]`` per CUE track.

    Respects ``INDEX 01`` start points, ``INDEX 00`` pregap boundaries before the following
    track, closes the final track at ``total_duration_ms`` when supplied, and clamps any
    out-of-range track boundaries cleanly within ``[0, total_duration_ms]``.
    """
    raw_items = tracks.tracks if isinstance(tracks, CueSheet) else list(tracks or ())
    if not raw_items:
        return []

    sr = int(sample_rate) if int(sample_rate or 0) > 0 else 44100
    tot_ms = max(0, int(total_duration_ms or 0))
    max_frame = _ms_to_sample_frame(tot_ms, sr) if tot_ms > 0 else 0
    specs = [_extract_window_spec(item, idx + 1) for idx, item in enumerate(raw_items)]

    windows: list[dict[str, object]] = []
    count = len(specs)
    for pos, cur in enumerate(specs):
        start_ms = max(0, int(cur["start_ms"]))
        start_cd = cur["start_cd_frame"]
        pregap_ms = max(0, int(cur["pregap_ms"]))
        file_key = str(cur["file_key"])

        end_ms: int | None = cur["end_ms"] if (cur["end_ms"] is not None and int(cur["end_ms"]) >= start_ms) else None
        end_cd: int | None = cur["end_cd_frame"] if end_ms is not None else None

        is_last_in_file = True
        if pos + 1 < count:
            nxt = specs[pos + 1]
            nxt_file = str(nxt["file_key"])
            same_file = (not file_key and not nxt_file) or (file_key == nxt_file)
            if same_file:
                is_last_in_file = False
                if end_ms is None:
                    nxt_idx00 = nxt["index_00_ms"]
                    nxt_pregap = int(nxt["pregap_ms"])
                    nxt_start = max(0, int(nxt["start_ms"]))
                    if nxt_idx00 is None and nxt_pregap > 0 and nxt_start >= nxt_pregap:
                        nxt_idx00 = nxt_start - nxt_pregap
                    if nxt_idx00 is not None and start_ms < int(nxt_idx00) <= nxt_start:
                        end_ms = int(nxt_idx00)
                        end_cd = nxt["index_00_cd_frame"]
                    elif nxt_start > start_ms:
                        end_ms = nxt_start
                        end_cd = nxt["start_cd_frame"]
                    else:
                        end_ms = start_ms
                        end_cd = start_cd

        if tot_ms > 0:
            if start_ms > tot_ms:
                start_ms = tot_ms
                start_cd = None
            if is_last_in_file and end_ms is None:
                end_ms = tot_ms
                end_cd = None
            if end_ms is not None:
                if end_ms > tot_ms:
                    end_ms = tot_ms
                    end_cd = None
                if end_ms < start_ms:
                    end_ms = start_ms
                    end_cd = start_cd

        start_frame = (
            _cd_frames_to_sample_frame(int(start_cd), sr)
            if start_cd is not None
            else _ms_to_sample_frame(start_ms, sr)
        )
        if tot_ms > 0:
            start_frame = min(max(0, start_frame), max_frame)

        if end_ms is not None and (end_ms > 0 or (tot_ms > 0 and end_ms >= start_ms)):
            end_ms_int = int(end_ms)
            end_frame = (
                _cd_frames_to_sample_frame(int(end_cd), sr)
                if end_cd is not None
                else _ms_to_sample_frame(end_ms_int, sr)
            )
            if tot_ms > 0:
                end_frame = min(max(start_frame, end_frame), max_frame)
            else:
                end_frame = max(start_frame, end_frame)
            dur_ms = max(0, end_ms_int - start_ms)
            frame_count = max(0, end_frame - start_frame)
        else:
            end_ms_int = 0
            end_frame = 0
            dur_ms = 0
            frame_count = 0

        windows.append(
            {
                "index": int(cur["index"]),
                "track_no": int(cur["index"]),
                "title": str(cur["title"]),
                "performer": str(cur["performer"]),
                "start_ms": start_ms,
                "end_ms": end_ms_int,
                "duration_ms": dur_ms,
                "pregap_ms": pregap_ms,
                "start_frame": start_frame,
                "end_frame": end_frame,
                "frame_count": frame_count,
                "sample_rate": sr,
            }
        )
    return windows


def parse_cue_file(cue_path: Path | str, *, total_duration_ms: int | None = None) -> CueSheet:
    """Read and parse a ``.cue`` sheet from disk (UTF-8 / UTF-8-SIG / GB18030 / UTF-16)."""
    cp = Path(cue_path).resolve()
    raw = cp.read_bytes()[: 2 * 1024 * 1024]
    text = decode_cue_bytes(raw)
    return parse_cue_text(text, cue_path=cp, total_duration_ms=total_duration_ms)


def discover_cue_sheets(root: Path | str) -> list[CueSheet]:
    """Discover and parse all valid ``.cue`` sheets under ``root`` whose paired audio exists."""
    base = Path(root)
    if not base.is_dir():
        return []
    sheets: list[CueSheet] = []
    try:
        entries = sorted(
            (p for p in base.rglob("*") if p.is_file() and p.suffix.lower() == ".cue"),
            key=lambda p: str(p).casefold(),
        )
    except OSError:
        return []
    for entry in entries:
        try:
            sheet = parse_cue_file(entry)
        except (OSError, ValueError, UnicodeError):
            continue
        if sheet.tracks and any(t.audio_path is not None and t.audio_path.is_file() for t in sheet.tracks):
            sheets.append(sheet)
    return sheets


def _sanitize_filename(name: str, fallback: str = "track") -> str:
    clean = _BAD_FS_CHARS_RE.sub("_", str(name or "").strip())
    clean = re.sub(r"\s+", " ", clean).strip(" ._")
    return clean[:140] or fallback


def _fmt_ffmpeg_seconds(ms: int) -> str:
    val = max(0, int(ms))
    return f"{val / 1000.0:.3f}"


def _unique_target_path(out_dir: Path, stem: str, ext: str, *, overwrite: bool = False) -> Path:
    cand = out_dir / f"{stem}{ext}"
    if overwrite or not cand.exists():
        return cand
    for idx in range(2, 1000):
        alt = out_dir / f"{stem} ({idx}){ext}"
        if not alt.exists():
            return alt
    return out_dir / f"{stem}_{os.getpid()}{ext}"


def split_cue_track_ffmpeg(
    audio_path: Path | str,
    track: CueTrack,
    out_dir: Path | str,
    *,
    ffmpeg_bin: str | None = None,
    overwrite: bool = False,
    timeout: float = 300.0,
) -> Path:
    """Losslessly split one :class:`CueTrack` from a single-image audio file via FFmpeg.

    Uses ``-c:a copy`` for ``.wav`` images (exact PCM copy) and ``-c:a flac``
    for ``.flac`` / ``.ape`` / ``.wv`` / ``.dsf`` / other lossless images to
    preserve sample-accurate boundaries and clean seek tables/metadata.
    """
    src = Path(audio_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"未找到 CUE 关联音频文件：{src}")

    exe = str(ffmpeg_bin or "").strip() or resolve_ffmpeg_exe()
    if not exe:
        raise RuntimeError("未找到可用的 FFmpeg 可执行文件，无法执行无损分轨导出")

    dest_dir = Path(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    src_ext = src.suffix.lower()
    use_wav_copy = src_ext == ".wav"
    out_ext = ".wav" if use_wav_copy else ".flac"
    stem = _sanitize_filename(f"{int(track.index):02d} - {track.title}", fallback=f"track_{int(track.index):02d}")
    target = _unique_target_path(dest_dir, stem, out_ext, overwrite=overwrite)

    # Write into a sibling temp file first so interrupted exports never leave corrupted targets
    fd, tmp_name = tempfile.mkstemp(prefix=f".{stem[:24]}.", suffix=out_ext, dir=str(dest_dir))
    os.close(fd)
    tmp_path = Path(tmp_name)

    cmd: list[str] = [exe, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src)]
    if int(track.start_ms) > 0:
        cmd.extend(["-ss", _fmt_ffmpeg_seconds(int(track.start_ms))])
    if track.end_ms is not None and int(track.end_ms) > int(track.start_ms):
        cmd.extend(["-to", _fmt_ffmpeg_seconds(int(track.end_ms))])
    cmd.extend(["-vn", "-sn", "-dn"])
    if use_wav_copy:
        cmd.extend(["-c:a", "copy"])
    else:
        cmd.extend(["-c:a", "flac"])
    if track.title:
        cmd.extend(["-metadata", f"title={track.title}"])
    if track.performer:
        cmd.extend(["-metadata", f"artist={track.performer}"])
    if track.album:
        cmd.extend(["-metadata", f"album={track.album}"])
    if track.index > 0:
        cmd.extend(["-metadata", f"track={int(track.index)}"])
    cmd.append(str(tmp_path))

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=max(5.0, float(timeout or 300.0)),
            creationflags=flags,
            check=False,
        )
        if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
            err_txt = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"FFmpeg 无损分轨失败（退出码 {proc.returncode}）：{err_txt[:240]}")
        durable._replace(
            tmp_path,
            target,
            retries=durable.BACKGROUND_RETRIES,
            max_wait=durable.BACKGROUND_MAX_WAIT,
        )
        return target
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def split_cue_sheet_ffmpeg(
    sheet: CueSheet,
    out_dir: Path | str,
    *,
    ffmpeg_bin: str | None = None,
    overwrite: bool = False,
    tracks: Iterable[CueTrack] | None = None,
) -> list[Path]:
    """Split all (or selected) chapters from a :class:`CueSheet` into ``out_dir``."""
    selected = list(tracks if tracks is not None else sheet.tracks)
    outputs: list[Path] = []
    for tr in selected:
        src = tr.audio_path or sheet.audio_path
        if src is None or not Path(src).is_file():
            continue
        outputs.append(
            split_cue_track_ffmpeg(
                src,
                tr,
                out_dir,
                ffmpeg_bin=ffmpeg_bin,
                overwrite=overwrite,
            )
        )
    return outputs


__all__ = [
    "CUE_AUDIO_EXTS",
    "CueSheet",
    "CueTrack",
    "compute_cue_track_windows",
    "cue_timestamp_to_cd_frames",
    "cue_timestamp_to_ms",
    "decode_cue_bytes",
    "decode_cue_bytes_with_encoding",
    "discover_cue_sheets",
    "parse_cue_file",
    "parse_cue_text",
    "resolve_cue_audio_file",
    "split_cue_sheet_ffmpeg",
    "split_cue_track_ffmpeg",
]
