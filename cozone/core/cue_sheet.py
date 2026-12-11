"""Pure-Python stdlib CUE sheet parser, virtual chapter resolver & FFmpeg lossless track splitter.

Supports UTF-8 / UTF-8-SIG / GB18030 / UTF-16 ``.cue`` sheets, converts
``INDEX 01 MM:SS:FF`` (75 frames/second) into milliseconds, resolves paired
single-image lossless audio files (``.flac`` / ``.wav`` / ``.ape`` / ``.dsf`` /
``.dff`` / ``.wv`` / ``.alac``), and extracts individual chapters losslessly
via bundled FFmpeg.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Iterable

from .live_ffmpeg_bridge import resolve_ffmpeg_exe

CUE_AUDIO_EXTS: tuple[str, ...] = (
    ".flac",
    ".wav",
    ".ape",
    ".wv",
    ".dsf",
    ".dff",
    ".alac",
    ".aiff",
    ".aif",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
)

_FILE_RE = re.compile(r'^\s*FILE\s+(?:"([^"]+)"|(\S+))\s+.*$', re.I)
_TRACK_RE = re.compile(r"^\s*TRACK\s+(\d{1,3})\s+([A-Z0-9/_-]+)\s*$", re.I)
_TITLE_RE = re.compile(r'^\s*TITLE\s+(?:"([^"]*)"|(.+?))\s*$', re.I)
_PERFORMER_RE = re.compile(r'^\s*PERFORMER\s+(?:"([^"]*)"|(.+?))\s*$', re.I)
_INDEX_RE = re.compile(r"^\s*INDEX\s+(\d{1,2})\s+(\d{1,4}):(\d{1,2}):(\d{1,2})\s*$", re.I)
_REM_RE = re.compile(r'^\s*REM\s+([A-Z0-9_-]+)\s+(?:"([^"]*)"|(.+?))\s*$', re.I)
_BAD_FS_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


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


def cue_timestamp_to_ms(mm: int | str, ss: int | str | None = None, ff: int | str | None = None) -> int:
    """Convert CUE ``MM:SS:FF`` (75 CD frames/sec) into integer milliseconds.

    Accepts either ``cue_timestamp_to_ms("03:45:30")`` or
    ``cue_timestamp_to_ms(3, 45, 30)``.
    """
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
    return int(round((m_i * 60 + s_i) * 1000 + (f_i * 1000.0) / 75.0))


def decode_cue_bytes(raw: bytes) -> str:
    """Decode raw ``.cue`` bytes supporting UTF-16 BOM, UTF-8-SIG, UTF-8, and GB18030."""
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    # Detect BOM-less UTF-16LE/BE by NUL byte pattern in first 256 bytes
    sample = raw[:256]
    if b"\x00" in sample:
        even_zeros = sum(1 for b in sample[0::2] if b == 0)
        odd_zeros = sum(1 for b in sample[1::2] if b == 0)
        for enc in (("utf-16-le", "utf-16-be") if odd_zeros >= even_zeros else ("utf-16-be", "utf-16-le")):
            try:
                decoded = raw.decode(enc)
                if "TRACK" in decoded.upper() or "FILE" in decoded.upper():
                    return decoded
            except UnicodeDecodeError:
                continue
    for enc in ("utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def resolve_cue_audio_file(cue_path: Path | str | None, file_directive: str) -> Path | None:
    """Resolve a CUE ``FILE`` directive to an existing audio file next to ``cue_path``."""
    if cue_path is None:
        return None
    cp = Path(cue_path)
    parent = cp.parent
    if not parent.is_dir():
        return None

    directive = str(file_directive or "").strip().strip('"').strip("'")
    candidates: list[Path] = []
    if directive:
        # Guard against directory traversal outside parent while allowing simple relative names
        base_name = Path(directive.replace("\\", "/")).name
        direct = parent / directive
        try:
            direct_res = direct.resolve()
            if direct_res.is_file() and parent.resolve() in direct_res.parents:
                return direct_res
        except OSError:
            pass
        if base_name:
            cand_base = parent / base_name
            if cand_base.is_file():
                return cand_base.resolve()
            candidates.append(cand_base)

    try:
        siblings = [p for p in parent.iterdir() if p.is_file()]
    except OSError:
        return None

    by_lower = {p.name.casefold(): p for p in siblings}
    if directive:
        base_name = Path(directive.replace("\\", "/")).name
        exact_ci = by_lower.get(base_name.casefold())
        if exact_ci is not None:
            return exact_ci.resolve()
        # Same stem with a lossless/audio extension (e.g. CUE declares .wav while file is .flac/.ape)
        want_stem = Path(base_name).stem.casefold()
        for ext in CUE_AUDIO_EXTS:
            hit = by_lower.get(f"{want_stem}{ext}")
            if hit is not None:
                return hit.resolve()

    # Same stem as the .cue file itself
    cue_stem = cp.stem.casefold()
    for ext in CUE_AUDIO_EXTS:
        hit = by_lower.get(f"{cue_stem}{ext}")
        if hit is not None:
            return hit.resolve()

    # Fallback: single audio image file sitting in the same folder
    audio_siblings = [p for p in siblings if p.suffix.lower() in CUE_AUDIO_EXTS]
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

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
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

        m_file = _FILE_RE.match(line)
        if m_file:
            current_file = _strip_quotes(m_file.group(1) or m_file.group(2))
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
            ms = cue_timestamp_to_ms(int(m_idx.group(2)), int(m_idx.group(3)), int(m_idx.group(4)))
            if idx_no == 0 and cur["index_00"] is None:
                cur["index_00"] = ms
            elif idx_no == 1 and cur["index_01"] is None:
                cur["index_01"] = ms

    audio_entries = [t for t in raw_tracks if t.get("is_audio") and (t.get("index_01") is not None or t.get("index_00") is not None)]
    resolved_cache: dict[str, Path | None] = {}

    def _resolve_file(fname: str) -> Path | None:
        if fname not in resolved_cache:
            resolved_cache[fname] = resolve_cue_audio_file(cp, fname)
        return resolved_cache[fname]

    tracks: list[CueTrack] = []
    for pos, item in enumerate(audio_entries):
        f_ref = str(item.get("file") or "")
        audio_p = _resolve_file(f_ref)
        if first_audio_path is None and audio_p is not None:
            first_audio_path = audio_p

        start_ms = int(item["index_01"] if item["index_01"] is not None else item["index_00"])
        pregap_ms = 0
        if item["index_00"] is not None and item["index_01"] is not None:
            pregap_ms = max(0, int(item["index_01"]) - int(item["index_00"]))

        end_ms: int | None = None
        if pos + 1 < len(audio_entries):
            nxt = audio_entries[pos + 1]
            nxt_file = str(nxt.get("file") or "")
            same_file = (nxt_file.casefold() == f_ref.casefold()) or (
                audio_p is not None and _resolve_file(nxt_file) == audio_p
            )
            if same_file:
                cand_end = nxt.get("index_00") if nxt.get("index_00") is not None else nxt.get("index_01")
                if cand_end is not None and int(cand_end) > start_ms:
                    end_ms = int(cand_end)
                elif nxt.get("index_01") is not None and int(nxt["index_01"]) > start_ms:
                    end_ms = int(nxt["index_01"])

        if end_ms is None and total_duration_ms is not None and int(total_duration_ms) > start_ms:
            end_ms = int(total_duration_ms)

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
    for entry in sorted(base.rglob("*.cue"), key=lambda p: str(p).casefold()):
        if not entry.is_file():
            continue
        try:
            sheet = parse_cue_file(entry)
        except (OSError, ValueError):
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
        os.replace(tmp_path, target)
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
    "cue_timestamp_to_ms",
    "decode_cue_bytes",
    "discover_cue_sheets",
    "parse_cue_file",
    "parse_cue_text",
    "resolve_cue_audio_file",
    "split_cue_sheet_ffmpeg",
    "split_cue_track_ffmpeg",
]
