"""Safe, bounded local archive extraction for downloaded green software packages (.zip / .7z / .rar / split volumes)."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import hashlib
import hmac
import inspect
import io
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
from typing import Iterable
import zipfile
import zlib

_WIN32_CREATE_NO_WINDOW = 0x08000000


def _win32_creationflags(existing_flags: int = 0) -> int:
    """Bitwise-merge CREATE_NO_WINDOW into *existing_flags* on win32 without clobbering existing flags."""
    flags = int(existing_flags or 0)
    if sys.platform == "win32":
        flags |= int(getattr(subprocess, "CREATE_NO_WINDOW", _WIN32_CREATE_NO_WINDOW))
    return flags


def _accepts_creationflags(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "creationflags":
            return True
    return False


def _subprocess_nowindow_kwargs(kwargs: dict | None = None, *, existing_flags: int = 0, target_fn=None) -> dict:
    """Return subprocess kwargs with CREATE_NO_WINDOW merged on win32 while remaining compatible with narrow mocks."""
    out = dict(kwargs or {})
    merged = int(out.pop("creationflags", 0) or 0) | int(existing_flags or 0)
    if sys.platform == "win32":
        merged = _win32_creationflags(merged)
        if target_fn is None or _accepts_creationflags(target_fn):
            out["creationflags"] = merged
    elif merged and (target_fn is None or _accepts_creationflags(target_fn)):
        out["creationflags"] = merged
    return out


def _run_no_window(cmd, *args, **kwargs):
    fn = subprocess.run
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _popen_no_window(cmd, *args, **kwargs):
    fn = subprocess.Popen
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _check_output_no_window(cmd, *args, **kwargs):
    fn = subprocess.check_output
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))

MAX_EXTRACT_FILES = 2000
MAX_EXTRACT_BYTES = 4 * 1024 ** 3
ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar")
# 7z has no switch that reads the password from stdin, so every candidate is passed as -p<password> on the command
# line (visible to other local processes while 7z runs). Keep the exposure bounded instead of letting an unbounded
# vault/sidecar list drive hundreds of subprocesses; the password vault itself is capped at 250 entries.
MAX_UNPACK_PASSWORD_CANDIDATES = 32
# A failed extraction cleans up only what this run created; the pre-scan is bounded so a huge pre-existing folder
# is never walked in full.
_MAX_CLEANUP_SCAN = 5000

_PART_EXT_RE = re.compile(r"^(?P<stem>.+)\.part(?P<raw_num>\d+)\.(?P<ext>rar|7z|zip)$", re.I)
_EXT_NUM_RE = re.compile(r"^(?P<stem>.+)\.(?P<ext>7z|zip|rar)\.(?P<num>\d{3,})$", re.I)
_ZIP_SPLIT_RE = re.compile(r"^(?P<stem>.+)\.z(?P<num>\d{2,})$", re.I)
_RAR_OLD_SPLIT_RE = re.compile(r"^(?P<stem>.+)\.r(?P<num>\d{2,})$", re.I)
_PARTIAL_DOWNLOAD_SUFFIXES = (".part", ".crdownload", ".download", ".tmp", ".ytdl")


def _strip_partial_download_suffix(name: str) -> str | None:
    lower = name.lower()
    for suf in _PARTIAL_DOWNLOAD_SUFFIXES:
        if lower.endswith(suf) and len(name) > len(suf):
            return name[: -len(suf)]
    return None


def default_extract_dir(archive_path: str | Path) -> Path:
    """Derive a clean extraction folder name (stripping split-volume suffixes like .7z.001 / .part1.rar)."""
    p = Path(archive_path)
    for pat in (_PART_EXT_RE, _EXT_NUM_RE, _ZIP_SPLIT_RE, _RAR_OLD_SPLIT_RE):
        m = pat.match(p.name)
        if m:
            stem = m.group("stem").strip()
            if stem:
                return p.parent / stem
    return p.with_suffix("")


class SplitArchiveIncompleteError(ValueError):
    """Raised before extraction when one or more split archive volumes are missing."""

    def __init__(self, missing_volumes: Iterable[str]):
        self.missing_volumes = tuple(missing_volumes)
        super().__init__(f"分卷压缩包不完整，缺失分卷：{', '.join(self.missing_volumes)}")


@dataclass(frozen=True)
class SplitArchiveGroup:
    entry_volume: Path
    volumes: tuple[Path, ...]
    missing_volumes: tuple[str, ...]
    kind: str  # "part_ext" | "ext_num" | "zip_split" | "rar_old"


def _classify_split_name(name: str) -> tuple[str, str, str, int, int] | None:
    """Return ``(kind, group_key, ext, part_num, pad_width)`` or ``None``."""
    m = _PART_EXT_RE.match(name)
    if m:
        raw_num = m.group("raw_num")
        return ("part_ext", f"{m.group('stem').lower()}|{m.group('ext').lower()}", m.group("ext").lower(), int(raw_num), len(raw_num))
    m = _EXT_NUM_RE.match(name)
    if m:
        return ("ext_num", f"{m.group('stem').lower()}|{m.group('ext').lower()}", m.group("ext").lower(), int(m.group("num")), len(m.group("num")))
    m = _ZIP_SPLIT_RE.match(name)
    if m:
        return ("zip_split", f"{m.group('stem').lower()}|zip", "zip", int(m.group("num")), len(m.group("num")))
    m = _RAR_OLD_SPLIT_RE.match(name)
    if m:
        return ("rar_old", f"{m.group('stem').lower()}|rar", "rar", int(m.group("num")), len(m.group("num")))
    return None


def detect_split_archive_group(path_or_dir: str | Path) -> SplitArchiveGroup | None:
    """Detect a split archive series (.part1.rar, .part00.rar, .7z.001, .z01+.zip, .rar+.r00) and validate volume continuity."""
    p = Path(path_or_dir)
    target_key: tuple[str, str] | None = None
    if not p.is_dir():
        info = _classify_split_name(p.name)
        if info is not None:
            parent = p.parent
            target_key = (info[0], info[1])
        elif p.suffix.lower() == ".zip":
            parent = p.parent
            target_key = ("zip_split", f"{p.stem.lower()}|zip")
        elif p.suffix.lower() == ".rar":
            parent = p.parent
            target_key = ("rar_old", f"{p.stem.lower()}|rar")
        else:
            return None
    else:
        parent = p

    if not parent.is_dir():
        return None

    groups: dict[tuple[str, str], dict[int, Path]] = {}
    partial_nums: dict[tuple[str, str], set[int]] = {}
    stems: dict[tuple[str, str], tuple[str, str, int]] = {}
    for entry in sorted(parent.iterdir(), key=lambda x: x.name.lower()):
        if not entry.is_file():
            continue
        cand_name = entry.name
        is_partial = False
        info = _classify_split_name(cand_name)
        if info is None:
            stripped = _strip_partial_download_suffix(cand_name)
            if stripped is not None:
                info = _classify_split_name(stripped)
                if info is not None:
                    cand_name = stripped
                    is_partial = True
        if info is None:
            continue
        kind, gkey, ext, num, width = info
        gk = (kind, gkey)
        if is_partial:
            partial_nums.setdefault(gk, set()).add(num)
        else:
            groups.setdefault(gk, {})[num] = entry
        if kind == "part_ext":
            raw_stem = _PART_EXT_RE.match(cand_name).group("stem")
        elif kind == "ext_num":
            raw_stem = _EXT_NUM_RE.match(cand_name).group("stem")
        elif kind == "zip_split":
            raw_stem = _ZIP_SPLIT_RE.match(cand_name).group("stem")
        else:
            raw_stem = _RAR_OLD_SPLIT_RE.match(cand_name).group("stem")
        prev_s, prev_e, prev_w = stems.get(gk, (raw_stem, ext, width))
        stems[gk] = (prev_s, prev_e, max(prev_w, width))

    if target_key is not None:
        vols_map = groups.get(target_key)
        if not vols_map:
            return None
        chosen_gk = target_key
    else:
        if len(groups) != 1:
            return None
        chosen_gk = next(iter(groups))
        vols_map = groups[chosen_gk]

    kind, _ = chosen_gk
    stem, ext, width = stems[chosen_gk]
    max_num = max([*vols_map.keys(), *partial_nums.get(chosen_gk, ())])
    if kind == "rar_old":
        min_num = 0
    elif kind == "part_ext" and 0 in vols_map:
        min_num = 0
    else:
        min_num = 1
    missing: list[str] = []
    for n in range(min_num, max_num + 1):
        if n not in vols_map:
            if kind == "part_ext":
                missing.append(f"{stem}.part{n:0{width}d}.{ext}")
            elif kind == "ext_num":
                missing.append(f"{stem}.{ext}.{n:0{width}d}")
            elif kind == "zip_split":
                missing.append(f"{stem}.z{n:0{width}d}")
            elif kind == "rar_old":
                missing.append(f"{stem}.r{n:0{width}d}")

    ordered = [vols_map[k] for k in sorted(vols_map)]
    if kind == "zip_split":
        zip_pair = next((e for e in parent.iterdir() if e.is_file() and e.name.lower() == f"{stem.lower()}.zip"), None)
        if zip_pair is None:
            missing.append(f"{stem}.zip")
            entry_vol = ordered[0]
        else:
            ordered.append(zip_pair)
            entry_vol = zip_pair
    elif kind == "rar_old":
        rar_pair = next((e for e in parent.iterdir() if e.is_file() and e.name.lower() == f"{stem.lower()}.rar"), None)
        if rar_pair is None:
            missing.insert(0, f"{stem}.rar")
            entry_vol = ordered[0]
        else:
            ordered.insert(0, rar_pair)
            entry_vol = rar_pair
    else:
        entry_vol = vols_map.get(min_num) or ordered[0]

    return SplitArchiveGroup(
        entry_volume=entry_vol,
        volumes=tuple(ordered),
        missing_volumes=tuple(missing),
        kind=kind,
    )


def detect_7z_binary() -> str:
    """Locate a local 7-Zip CLI binary if installed on Windows/POSIX; '' when unavailable."""
    found = shutil.which("7z") or shutil.which("7za") or shutil.which("7zz")
    if found:
        return found
    for cand in (
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\7-Zip\7z.exe"),
    ):
        if cand and os.path.isfile(cand):
            return cand
    return ""


_BSDTAR_CACHE: str | None = None
_WINZIP_AES_MODES: dict[int, tuple[int, int]] = {
    1: (16, 8),   # AES-128: key=16B, salt=8B
    2: (24, 12),  # AES-192: key=24B, salt=12B
    3: (32, 16),  # AES-256: key=32B, salt=16B
}


def detect_bsdtar_binary() -> str:
    """Locate a system libarchive bsdtar binary (built into Windows 10/11 & macOS); '' when unavailable."""
    global _BSDTAR_CACHE
    if _BSDTAR_CACHE is not None:
        return _BSDTAR_CACHE
    candidates: list[str] = []
    if sys.platform == "win32":
        sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
        win_tar = os.path.join(sys_root, "System32", "tar.exe")
        if os.path.isfile(win_tar):
            candidates.append(win_tar)
    for name in ("bsdtar", "tar"):
        found = shutil.which(name)
        if found and found not in candidates:
            candidates.append(found)
    for cand in candidates:
        try:
            proc = _run_no_window(
                [cand, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode == 0 and "libarchive" in out.lower():
                _BSDTAR_CACHE = cand
                return cand
        except (OSError, subprocess.SubprocessError):
            continue
    _BSDTAR_CACHE = ""
    return ""


def _parse_winzip_aes_extra(extra: bytes) -> tuple[int, int, int] | None:
    """Parse WinZip AE-1/AE-2 extra field (0x9901) -> (vendor_version, aes_mode, actual_method)."""
    pos = 0
    total = len(extra)
    while pos + 4 <= total:
        hdr_id, data_size = struct.unpack_from("<HH", extra, pos)
        pos += 4
        if pos + data_size > total:
            break
        if hdr_id == 0x9901 and data_size >= 7:
            vendor_ver, vendor_id, aes_mode, actual_method = struct.unpack_from("<H2sBH", extra, pos)
            if vendor_ver in (1, 2) and vendor_id == b"AE" and aes_mode in _WINZIP_AES_MODES and actual_method in (0, 8):
                return (vendor_ver, aes_mode, actual_method)
        pos += data_size
    return None


def _aes_expand_key_py(key: bytes) -> tuple[int, list[list[int]]]:
    """FIPS-197 key expansion for AES-128/192/256 reusing aes_pure tables."""
    from ..engines.aes_pure import _MUL, _SBOX

    nk = len(key) // 4
    nr = nk + 6
    words = [list(key[i : i + 4]) for i in range(0, len(key), 4)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = [_SBOX[b] for b in temp[1:] + temp[:1]]
            temp[0] ^= rcon
            rcon = _MUL[2][rcon]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - nk][j] ^ temp[j] for j in range(4)])
    return nr, words


def _aes_encrypt_block_py(block: bytes, nr: int, words: list[list[int]]) -> bytes:
    from ..engines.aes_pure import _MUL, _SBOX

    state = [block[r + 4 * c] ^ words[c][r] for c in range(4) for r in range(4)]
    for rnd in range(1, nr + 1):
        state = [_SBOX[b] for b in state]
        state = [state[4 * ((c + r) % 4) + r] for c in range(4) for r in range(4)]
        if rnd != nr:
            mixed = []
            for c in range(4):
                a = state[4 * c : 4 * c + 4]
                mixed += [
                    _MUL[2][a[0]] ^ _MUL[3][a[1]] ^ a[2] ^ a[3],
                    a[0] ^ _MUL[2][a[1]] ^ _MUL[3][a[2]] ^ a[3],
                    a[0] ^ a[1] ^ _MUL[2][a[2]] ^ _MUL[3][a[3]],
                    _MUL[3][a[0]] ^ a[1] ^ a[2] ^ _MUL[2][a[3]],
                ]
            state = mixed
        for c in range(4):
            for r in range(4):
                state[4 * c + r] ^= words[rnd * 4 + c][r]
    return bytes(state[r + 4 * c] for c in range(4) for r in range(4))


class _AesEcbCipher:
    """Fast AES-128/192/256 ECB block encryptor (Windows CNG bcrypt.dll with pure-Python fallback)."""

    def __init__(self, key: bytes):
        self._key = key
        self._bcrypt = None
        self._h_alg = ctypes.c_void_p(0)
        self._h_key = ctypes.c_void_p(0)
        self._py_state: tuple[int, list[list[int]]] | None = None
        if sys.platform == "win32":
            try:
                bc = ctypes.WinDLL("bcrypt")
                c_vp = ctypes.c_void_p
                c_u32 = ctypes.c_uint32
                c_wp = ctypes.c_wchar_p
                bc.BCryptOpenAlgorithmProvider.argtypes = [ctypes.POINTER(c_vp), c_wp, c_wp, c_u32]
                bc.BCryptOpenAlgorithmProvider.restype = c_u32
                bc.BCryptSetProperty.argtypes = [c_vp, c_wp, c_vp, c_u32, c_u32]
                bc.BCryptSetProperty.restype = c_u32
                bc.BCryptGenerateSymmetricKey.argtypes = [
                    c_vp, ctypes.POINTER(c_vp), c_vp, c_u32, ctypes.c_char_p, c_u32, c_u32,
                ]
                bc.BCryptGenerateSymmetricKey.restype = c_u32
                bc.BCryptEncrypt.argtypes = [
                    c_vp, ctypes.c_char_p, c_u32, c_vp, c_vp, c_u32, ctypes.c_char_p, c_u32,
                    ctypes.POINTER(c_u32), c_u32,
                ]
                bc.BCryptEncrypt.restype = c_u32
                bc.BCryptDestroyKey.argtypes = [c_vp]
                bc.BCryptDestroyKey.restype = c_u32
                bc.BCryptCloseAlgorithmProvider.argtypes = [c_vp, c_u32]
                bc.BCryptCloseAlgorithmProvider.restype = c_u32

                h_alg = c_vp(0)
                if bc.BCryptOpenAlgorithmProvider(ctypes.byref(h_alg), "AES", None, 0) == 0:
                    mode_buf = ctypes.create_unicode_buffer("ChainingModeECB")
                    st_prop = bc.BCryptSetProperty(
                        h_alg, "ChainingMode", ctypes.cast(mode_buf, c_vp), ctypes.sizeof(mode_buf), 0,
                    )
                    h_key = c_vp(0)
                    st_key = (
                        bc.BCryptGenerateSymmetricKey(
                            h_alg, ctypes.byref(h_key), None, 0, key, len(key), 0,
                        )
                        if st_prop == 0
                        else 1
                    )
                    if st_prop == 0 and st_key == 0:
                        self._bcrypt = bc
                        self._h_alg = h_alg
                        self._h_key = h_key
                        return
                    if h_key.value:
                        bc.BCryptDestroyKey(h_key)
                    bc.BCryptCloseAlgorithmProvider(h_alg, 0)
            except (OSError, AttributeError):
                pass
        self._py_state = _aes_expand_key_py(key)

    def encrypt_ecb(self, blocks: bytes) -> bytes:
        n = len(blocks)
        if n == 0:
            return b""
        if self._bcrypt is not None:
            out_buf = ctypes.create_string_buffer(n)
            out_len = ctypes.c_uint32(0)
            st = self._bcrypt.BCryptEncrypt(
                self._h_key, blocks, n, None, None, 0, out_buf, n, ctypes.byref(out_len), 0,
            )
            if st != 0 or out_len.value != n:
                raise RuntimeError(f"BCrypt AES encryption failed (status={st})")
            return out_buf.raw
        assert self._py_state is not None
        nr, words = self._py_state
        return b"".join(_aes_encrypt_block_py(blocks[i : i + 16], nr, words) for i in range(0, n, 16))

    def close(self) -> None:
        if self._bcrypt is not None:
            try:
                if self._h_key.value:
                    self._bcrypt.BCryptDestroyKey(self._h_key)
                    self._h_key = ctypes.c_void_p(0)
                if self._h_alg.value:
                    self._bcrypt.BCryptCloseAlgorithmProvider(self._h_alg, 0)
                    self._h_alg = ctypes.c_void_p(0)
            except OSError:
                pass
            self._bcrypt = None

    def __enter__(self) -> "_AesEcbCipher":
        return self

    def __exit__(self, *_args) -> None:
        self.close()


class _ConcatVolumeReader(io.RawIOBase):
    """Read-only seekable view over byte-split archive volumes (.zip.001, .zip.002, ...)."""

    def __init__(self, volumes: tuple[Path, ...]):
        super().__init__()
        self._volumes = tuple(volumes)
        self._offsets: list[int] = []
        total = 0
        for v in self._volumes:
            self._offsets.append(total)
            total += v.stat().st_size
        self._total = total
        self._pos = 0
        self._cur_idx: int | None = None
        self._cur_fp = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            target = offset
        elif whence == os.SEEK_CUR:
            target = self._pos + offset
        elif whence == os.SEEK_END:
            target = self._total + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if target < 0:
            raise OSError("Negative seek offset")
        self._pos = target
        return self._pos

    def _open_vol(self, idx: int):
        if self._cur_idx != idx or self._cur_fp is None:
            if self._cur_fp is not None:
                self._cur_fp.close()
            self._cur_fp = open(self._volumes[idx], "rb")
            self._cur_idx = idx
        return self._cur_fp

    def readinto(self, b) -> int:
        if self.closed or self._pos >= self._total:
            return 0
        mv = memoryview(b)
        want = min(len(mv), self._total - self._pos)
        done = 0
        while done < want and self._pos < self._total:
            idx = 0
            for i in range(len(self._volumes) - 1, -1, -1):
                if self._pos >= self._offsets[i]:
                    idx = i
                    break
            vol_start = self._offsets[idx]
            vol_end = self._offsets[idx + 1] if idx + 1 < len(self._offsets) else self._total
            fp = self._open_vol(idx)
            fp.seek(self._pos - vol_start)
            chunk = fp.read(min(want - done, vol_end - self._pos))
            if not chunk:
                break
            mv[done : done + len(chunk)] = chunk
            done += len(chunk)
            self._pos += len(chunk)
        return done

    def close(self) -> None:
        if self._cur_fp is not None:
            try:
                self._cur_fp.close()
            finally:
                self._cur_fp = None
                self._cur_idx = None
        super().close()


def _open_zip_binary_source(src_path: Path, volumes: tuple[Path, ...] | None = None):
    if volumes and len(volumes) > 1:
        return io.BufferedReader(_ConcatVolumeReader(volumes))
    return open(src_path, "rb")


def _extract_winzip_aes_member(
    src_path: Path,
    info: zipfile.ZipInfo,
    pwd_candidates: list[bytes],
    dst_fp,
    max_remaining_bytes: int,
    *,
    volumes: tuple[Path, ...] | None = None,
) -> int:
    """Stream-decrypt and decompress a WinZip AE-1/AE-2 (compress_type=99) member directly into *dst_fp*."""
    with _open_zip_binary_source(src_path, volumes) as raw_fp:
        raw_fp.seek(info.header_offset)
        lfh = raw_fp.read(30)
        if len(lfh) < 30 or lfh[:4] != b"PK\x03\x04":
            raise ValueError("ZIP 本地文件头损坏，无法解压")
        fname_len, lfh_extra_len = struct.unpack_from("<HH", lfh, 26)
        raw_fp.seek(fname_len, os.SEEK_CUR)
        lfh_extra = raw_fp.read(lfh_extra_len)
        aes_meta = _parse_winzip_aes_extra(lfh_extra) or _parse_winzip_aes_extra(info.extra)
        if aes_meta is None:
            raise NotImplementedError("Unsupported ZIP compression method 99 without WinZip AE extra field")
        vendor_ver, aes_mode, actual_method = aes_meta
        key_len, salt_len = _WINZIP_AES_MODES[aes_mode]

        if not pwd_candidates:
            raise ValueError("该 ZIP 压缩包受密码保护，请输入解压密码后重试")

        overhead = salt_len + 2 + 10
        if info.compress_size < overhead:
            raise ValueError("加密 ZIP 条目数据不完整")
        ct_len = info.compress_size - overhead
        salt = raw_fp.read(salt_len)
        pwd_verify = raw_fp.read(2)
        ct_offset = raw_fp.tell()
        raw_fp.seek(ct_offset + ct_len)
        auth_code = raw_fp.read(10)
        if len(salt) != salt_len or len(pwd_verify) != 2 or len(auth_code) != 10:
            raise ValueError("加密 ZIP 条目数据截断")

        matched_aes_key: bytes | None = None
        hmac_failed_after_verify = False
        for pwd_bytes in pwd_candidates:
            dk = hashlib.pbkdf2_hmac("sha1", pwd_bytes, salt, 1000, 2 * key_len + 2)
            if not hmac.compare_digest(dk[2 * key_len : 2 * key_len + 2], pwd_verify):
                continue
            hmac_key = dk[key_len : 2 * key_len]
            mac = hmac.new(hmac_key, digestmod=hashlib.sha1)
            raw_fp.seek(ct_offset)
            rem = ct_len
            while rem > 0:
                buf = raw_fp.read(min(65536, rem))
                if not buf:
                    raise ValueError("加密 ZIP 条目数据截断")
                mac.update(buf)
                rem -= len(buf)
            if hmac.compare_digest(mac.digest()[:10], auth_code):
                matched_aes_key = dk[:key_len]
                break
            hmac_failed_after_verify = True

        if matched_aes_key is None:
            if hmac_failed_after_verify:
                raise ValueError("压缩包数据已损坏（AES HMAC 校验失败）")
            raise ValueError("ZIP 解压密码错误，请核对后重试")

        decomp = zlib.decompressobj(-zlib.MAX_WBITS) if actual_method == 8 else None
        written = 0
        crc = 0
        counter = 1  # WinZip AES-CTR uses 128-bit little-endian counter starting at 1
        raw_fp.seek(ct_offset)
        rem = ct_len
        with _AesEcbCipher(matched_aes_key) as cipher:
            while rem > 0:
                ct_chunk = raw_fp.read(min(65536, rem))
                if not ct_chunk:
                    raise ValueError("加密 ZIP 条目数据截断")
                rem -= len(ct_chunk)
                n_blocks = (len(ct_chunk) + 15) // 16
                ctr_stream = b"".join(
                    (counter + i).to_bytes(16, "little") for i in range(n_blocks)
                )
                counter += n_blocks
                keystream = cipher.encrypt_ecb(ctr_stream)[: len(ct_chunk)]
                dec_chunk = (
                    int.from_bytes(ct_chunk, "little") ^ int.from_bytes(keystream, "little")
                ).to_bytes(len(ct_chunk), "little")
                plain = decomp.decompress(dec_chunk) if decomp is not None else dec_chunk
                if plain:
                    written += len(plain)
                    if written > max_remaining_bytes:
                        raise ValueError("压缩包解压体积超过 4 GB 安全上限，已中止")
                    if vendor_ver == 1:
                        crc = zlib.crc32(plain, crc)
                    dst_fp.write(plain)
        if decomp is not None:
            tail = decomp.flush()
            if tail:
                written += len(tail)
                if written > max_remaining_bytes:
                    raise ValueError("压缩包解压体积超过 4 GB 安全上限，已中止")
                if vendor_ver == 1:
                    crc = zlib.crc32(tail, crc)
                dst_fp.write(tail)
        if vendor_ver == 1 and (crc & 0xFFFFFFFF) != (info.CRC & 0xFFFFFFFF):
            raise ValueError("ZIP 解压密码错误或文件校验失败，请核对后重试")
        return written


def _extract_with_bsdtar(
    tar_bin: str,
    src: Path,
    dest_dir: Path | None,
    *,
    password: str,
    max_files: int,
    max_total_bytes: int,
) -> tuple[Path, int]:
    """Safely pre-check and extract unencrypted .rar/.7z/.zip via system libarchive bsdtar when 7-Zip is absent."""
    if detect_split_archive_group(src) is not None:
        raise ValueError(f"分卷压缩包 {src.name} 解压需要本机安装 7-Zip（系统内置 tar 不支持分卷）")
    suf = src.suffix.lower()
    if suf in (".7z", ".rar") and password:
        raise ValueError(f"加密的 {suf} 压缩包解压需要本机安装 7-Zip（系统内置 tar 不支持带口令解压 .7z/.rar）")
    pass_args = ["--passphrase", password] if password else []
    proc_t = _run_no_window(
        [tar_bin, *pass_args, "-tf", str(src)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc_t.returncode != 0:
        err_out = (proc_t.stderr or proc_t.stdout or "").lower()
        if any(tok in err_out for tok in ("passphrase", "password", "encrypted", "decrypt")):
            if suf in (".7z", ".rar"):
                raise ValueError(f"该 {suf} 压缩包受密码保护，解压需要本机安装 7-Zip（系统内置 tar 不支持加密 .7z/.rar）")
            raise ValueError("无法读取压缩包目录（可能解压密码错误或缺失密码）")
        raise ValueError("无法读取压缩包目录（可能密码错误或文件损坏）")

    members = [ln.strip().replace("\\", "/") for ln in proc_t.stdout.splitlines() if ln.strip()]
    if len(members) > max_files:
        raise ValueError(f"压缩包条目超过安全上限（{max_files} 个）")
    for rel in members:
        if rel.startswith("/") or ".." in rel.split("/") or (len(rel) >= 2 and rel[1] == ":"):
            raise ValueError(f"压缩包包含不安全路径（Zip-Slip 已拦截）：{rel}")

    proc_v = _run_no_window(
        [tar_bin, *pass_args, "-tvf", str(src)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc_v.returncode == 0:
        for ln in proc_v.stdout.splitlines():
            if ln.startswith("l"):
                raise ValueError(f"压缩包包含符号链接条目（已拒绝解压）：{ln[:120]}")

    target_root = Path(dest_dir) if dest_dir is not None else default_extract_dir(src)
    created_root = not target_root.exists()
    before_entries: set[Path] | None = set()
    if not created_root:
        try:
            for idx, entry in enumerate(target_root.rglob("*")):
                if idx >= _MAX_CLEANUP_SCAN:
                    before_entries = None
                    break
                before_entries.add(entry)
        except OSError:
            before_entries = None
    target_root.mkdir(parents=True, exist_ok=True)
    try:
        proc_x = _run_no_window(
            [tar_bin, *pass_args, "-xf", str(src), "-C", str(target_root)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
        raise ValueError("压缩包解压超时，已中止并清理本次产生的文件") from None
    except OSError:
        _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
        raise
    if proc_x.returncode != 0:
        _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
        err_x = (proc_x.stderr or proc_x.stdout or "").lower()
        if any(tok in err_x for tok in ("passphrase", "password", "encrypted", "decrypt")):
            if suf in (".7z", ".rar"):
                raise ValueError(f"该 {suf} 压缩包受密码保护，解压需要本机安装 7-Zip（系统内置 tar 不支持加密 .7z/.rar）")
            raise ValueError("解压失败：解压密码错误或缺失密码")
        raise ValueError("解压失败，请检查解压密码、压缩格式或磁盘空间")

    total_written = 0
    resolved_root = target_root.resolve()
    try:
        for entry in target_root.rglob("*"):
            if before_entries is not None and entry in before_entries:
                continue
            if entry.is_symlink():
                _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
                raise ValueError(f"压缩包包含符号链接条目（已拒绝解压）：{entry.name}")
            if entry.is_file():
                if not entry.resolve().is_relative_to(resolved_root):
                    _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
                    raise ValueError(f"压缩包目标越界（Zip-Slip 已拦截）：{entry.name}")
                total_written += entry.stat().st_size
                if total_written > max_total_bytes:
                    _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
                    raise ValueError("压缩包解压体积超过 4 GB 安全上限，已中止")
    except OSError:
        pass
    return resolved_root, max(1, len(members))


def _decode_zip_name(info: zipfile.ZipInfo) -> str:
    """Fix CP437-garbled GBK/UTF-8 Chinese filenames common in domestic Lanzou/CtFile ZIPs."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def _is_symlink_info(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def extract_zip_safely(
    archive_path: str | Path,
    dest_dir: str | Path | None = None,
    *,
    password: str = "",
    max_files: int = MAX_EXTRACT_FILES,
    max_total_bytes: int = MAX_EXTRACT_BYTES,
    _volumes: tuple[Path, ...] | None = None,
) -> tuple[Path, int]:
    """Extract a .zip archive (including standard ZipCrypto encrypted entries) with Zip-Slip & symlink protection.

    Returns ``(destination_folder, extracted_file_count)``.
    """
    src = Path(archive_path)
    if not src.is_file():
        raise FileNotFoundError(f"压缩包不存在：{src}")
    with _open_zip_binary_source(src, _volumes) as probe_fp:
        if not zipfile.is_zipfile(probe_fp):
            raise ValueError("仅支持解压标准 .zip 压缩包")

    target_root = Path(dest_dir) if dest_dir is not None else default_extract_dir(src)
    created_root = not target_root.exists()
    before_entries: set[Path] | None = set()
    if not created_root:
        try:
            for idx, entry in enumerate(target_root.rglob("*")):
                if idx >= _MAX_CLEANUP_SCAN:
                    before_entries = None
                    break
                before_entries.add(entry)
        except OSError:
            before_entries = None
    target_root.mkdir(parents=True, exist_ok=True)
    resolved_root = target_root.resolve()

    pwd_candidates: list[bytes] = []
    if password:
        for enc in ("utf-8", "gb18030", "latin-1"):
            try:
                b = password.encode(enc)
                if b not in pwd_candidates:
                    pwd_candidates.append(b)
            except UnicodeEncodeError:
                continue

    def _stream_zip_member(zf_obj: zipfile.ZipFile, info_obj: zipfile.ZipInfo, dst_path: Path, remaining_bytes: int) -> int:
        is_enc = bool(info_obj.flag_bits & 0x1)
        if not is_enc:
            with zf_obj.open(info_obj, "r") as src_fp, open(dst_path, "wb") as dst_fp:
                written = 0
                while True:
                    chunk = src_fp.read(64 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > remaining_bytes:
                        raise ValueError("压缩包解压体积超过 4 GB 安全上限，已中止")
                    dst_fp.write(chunk)
                return written

        if not pwd_candidates:
            try:
                zf_obj.open(info_obj, "r").close()
            except RuntimeError as exc:
                low_e = str(exc).lower()
                if "bad password" in low_e:
                    raise ValueError("ZIP 解压密码错误，请核对后重试") from None
                if "encrypted" in low_e or "password" in low_e:
                    raise ValueError("该 ZIP 压缩包受密码保护，请输入解压密码后重试") from None
                raise
            raise ValueError("该 ZIP 压缩包受密码保护，请输入解压密码后重试")

        last_exc: Exception | None = None
        for b in pwd_candidates:
            try:
                with zf_obj.open(info_obj, "r", pwd=b) as src_fp, open(dst_path, "wb") as dst_fp:
                    written = 0
                    while True:
                        chunk = src_fp.read(64 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > remaining_bytes:
                            raise ValueError("压缩包解压体积超过 4 GB 安全上限，已中止")
                        dst_fp.write(chunk)
                    return written
            except (RuntimeError, zlib.error, zipfile.BadZipFile) as exc:
                # ZipCrypto has a 1-in-256 check-byte collision rate: a wrong password or wrong
                # encoding may pass zf.open() and fail with zlib.error / BadZipFile on read.
                dst_path.unlink(missing_ok=True)
                last_exc = exc
                continue
        if isinstance(last_exc, RuntimeError):
            low_e = str(last_exc).lower()
            if "bad password" in low_e:
                raise ValueError("ZIP 解压密码错误，请核对后重试") from None
            if "encrypted" in low_e or "password" in low_e:
                raise ValueError("该 ZIP 压缩包受密码保护，请输入解压密码后重试") from None
        raise ValueError("ZIP 解压密码错误，请核对后重试") from None

    extracted = 0
    total_written = 0
    try:
        with _open_zip_binary_source(src, _volumes) as zip_src_fp, zipfile.ZipFile(zip_src_fp, "r") as zf:
            infos = zf.infolist()
            if len(infos) > max_files:
                raise ValueError(f"压缩包内条目超过安全上限（{max_files} 个），请改用系统解压工具")
            for info in infos:
                if _is_symlink_info(info):
                    continue
                member_name = _decode_zip_name(info).replace("\\", "/").lstrip("/")
                if not member_name or member_name.endswith("/"):
                    continue
                parts = [p for p in member_name.split("/") if p and p != "."]
                if not parts or any(p == ".." or ":" in p for p in parts):
                    raise ValueError(f"压缩包包含不安全路径（Zip-Slip 已拦截）：{member_name}")
                out_path = (resolved_root / Path(*parts)).resolve()
                if not out_path.is_relative_to(resolved_root):
                    raise ValueError(f"压缩包目标越界（Zip-Slip 已拦截）：{member_name}")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    if info.compress_type == 99 or _parse_winzip_aes_extra(info.extra) is not None:
                        with open(out_path, "wb") as dst_fp:
                            written = _extract_winzip_aes_member(
                                src, info, pwd_candidates, dst_fp, max_total_bytes - total_written, volumes=_volumes,
                            )
                    else:
                        written = _stream_zip_member(zf, info, out_path, max_total_bytes - total_written)
                except NotImplementedError:
                    if info.compress_type == 99 or _parse_winzip_aes_extra(info.extra) is not None:
                        try:
                            with open(out_path, "wb") as dst_fp:
                                written = _extract_winzip_aes_member(
                                    src, info, pwd_candidates, dst_fp, max_total_bytes - total_written, volumes=_volumes,
                                )
                        except Exception:
                            out_path.unlink(missing_ok=True)
                            raise
                    else:
                        out_path.unlink(missing_ok=True)
                        raise
                except Exception:
                    out_path.unlink(missing_ok=True)
                    raise
                total_written += written
                extracted += 1
    except Exception:
        _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
        raise
    return resolved_root, extracted


def _split_group_format_ext(split_grp: SplitArchiveGroup) -> str:
    if split_grp.kind == "zip_split":
        return ".zip"
    if split_grp.kind == "rar_old":
        return ".rar"
    if split_grp.volumes:
        info = _classify_split_name(split_grp.volumes[0].name)
        if info is not None:
            return f".{info[2].lower()}"
    return f".{split_grp.entry_volume.suffix.lstrip('.').lower()}"


def find_extractable_zip(folder: str | Path, cur_name: str = "") -> Path | None:
    """Locate a downloaded .zip file inside a completed task's output folder without guessing unrelated files."""
    return find_extractable_archive(folder, cur_name, suffixes=(".zip",))


def find_extractable_archive(
    folder: str | Path,
    cur_name: str = "",
    *,
    suffixes: tuple[str, ...] = ARCHIVE_SUFFIXES,
    strict: bool = False,
) -> Path | None:
    """Locate a downloaded archive (.zip / .7z / .rar / split series) without guessing newest unrelated files."""
    if not folder:
        return None
    norm_suffixes = tuple(s.lower() for s in suffixes)
    p = Path(folder)
    if p.is_file():
        grp = detect_split_archive_group(p)
        if grp is not None:
            return grp.entry_volume if _split_group_format_ext(grp) in norm_suffixes else None
        if p.suffix.lower() in norm_suffixes:
            return p
        return None
    if not p.is_dir():
        return None
    if cur_name:
        cand = p / os.path.basename(cur_name)
        if cand.is_file():
            grp = detect_split_archive_group(cand)
            if grp is not None:
                return grp.entry_volume if _split_group_format_ext(grp) in norm_suffixes else None
            if cand.suffix.lower() in norm_suffixes:
                return cand
        return None
    if strict:
        return None
    all_files = [entry for entry in p.iterdir() if entry.is_file()]
    if not all_files:
        return None
    if len(all_files) == 1:
        only = all_files[0]
        grp = detect_split_archive_group(only)
        if grp is not None:
            return grp.entry_volume if _split_group_format_ext(grp) in norm_suffixes else None
        return only if only.suffix.lower() in norm_suffixes else None
    split_grp = detect_split_archive_group(p)
    if (
        split_grp is not None
        and _split_group_format_ext(split_grp) in norm_suffixes
        and split_grp.entry_volume.is_file()
        and set(all_files) == set(split_grp.volumes)
    ):
        return split_grp.entry_volume
    return None


def resolve_owned_archive_targets(
    owned_files: Iterable[str | Path],
    *,
    batch_owned_pool: Iterable[str | Path] | None = None,
    suffixes: tuple[str, ...] = ARCHIVE_SUFFIXES,
) -> tuple[list[tuple[Path, tuple[Path, ...]]], list[str]]:
    """Resolve extractable archives strictly from confirmed owned artifact paths, verifying every split volume."""
    norm_suffixes = tuple(s.lower() for s in suffixes)
    owned_list: list[Path] = []
    seen_owned: set[Path] = set()
    for raw in owned_files:
        if not raw:
            continue
        fp = Path(raw)
        if not fp.is_file():
            continue
        rp = fp.resolve()
        if rp not in seen_owned:
            seen_owned.add(rp)
            owned_list.append(fp)

    if batch_owned_pool is None:
        pool_resolved = set(seen_owned)
    else:
        pool_resolved = set(seen_owned)
        for raw in batch_owned_pool:
            if not raw:
                continue
            fp = Path(raw)
            if fp.is_file():
                pool_resolved.add(fp.resolve())

    targets: list[tuple[Path, tuple[Path, ...]]] = []
    notes: list[str] = []
    seen_entries: set[Path] = set()

    for fp in owned_list:
        grp = detect_split_archive_group(fp)
        if grp is not None:
            if _split_group_format_ext(grp) not in norm_suffixes:
                continue
            entry_key = grp.entry_volume.resolve() if grp.entry_volume.exists() else fp.resolve()
            if entry_key in seen_entries:
                continue
            seen_entries.add(entry_key)
            if grp.missing_volumes:
                notes.append(f"{grp.entry_volume.name}: {', '.join(grp.missing_volumes)}")
                continue
            if not grp.entry_volume.is_file():
                notes.append(f"{grp.entry_volume.name}: 缺少入口分卷")
                continue
            resolved_vols: list[Path] = []
            unowned_vols: list[str] = []
            for vol in grp.volumes:
                if not vol.is_file():
                    unowned_vols.append(vol.name)
                    continue
                rv = vol.resolve()
                if rv not in pool_resolved:
                    unowned_vols.append(vol.name)
                else:
                    resolved_vols.append(rv)
            if unowned_vols:
                notes.append(f"{grp.entry_volume.name}: 分卷归属未确认 ({', '.join(unowned_vols)})")
                continue
            targets.append((grp.entry_volume, tuple(resolved_vols)))
            continue

        if fp.suffix.lower() in norm_suffixes:
            rp = fp.resolve()
            if rp in seen_entries:
                continue
            seen_entries.add(rp)
            targets.append((fp, (rp,)))

    return targets, notes


def _cleanup_partial_extract(root: Path, before_entries: set[Path] | None, *, remove_root: bool) -> None:
    """Remove what a failed/aborted 7-Zip run created under *root*; pre-existing entries are never touched.

    ``remove_root``: the destination folder itself was created by this call, so the whole tree goes.
    ``before_entries``: snapshot of what existed in a pre-existing destination (None when it could not be scanned:
    then partial files stay, as deleting unverified paths would be worse than leftover files).
    """
    if remove_root:
        shutil.rmtree(root, ignore_errors=True)
        return
    if before_entries is None:
        return
    try:
        entries = sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    except OSError:
        return
    for entry in entries:
        if entry in before_entries:
            continue
        try:
            if entry.is_symlink() or entry.is_file():
                entry.unlink(missing_ok=True)
            elif entry.is_dir():
                entry.rmdir()  # only removes a now-empty directory
        except OSError:
            continue


def extract_archive_safely(
    archive_path: str | Path,
    dest_dir: str | Path | None = None,
    *,
    password: str = "",
    seven_zip: str | None = None,
    max_files: int = MAX_EXTRACT_FILES,
    max_total_bytes: int = MAX_EXTRACT_BYTES,
) -> tuple[Path, int]:
    """Safely extract .zip (pure Python w/ ZipCrypto) or .7z/.rar/split/AES archives via 7-Zip."""
    src = Path(archive_path)
    if not src.is_file():
        raise FileNotFoundError(f"压缩包不存在：{src}")
    grp = detect_split_archive_group(src)
    if grp is not None:
        if grp.missing_volumes:
            raise SplitArchiveIncompleteError(grp.missing_volumes)
        src = grp.entry_volume

    suf = src.suffix.lower()
    is_concat_split_zip = grp is not None and grp.kind == "ext_num" and _split_group_format_ext(grp) == ".zip"
    is_split_7z = grp is not None and grp.kind in ("ext_num", "zip_split", "rar_old")
    if (suf == ".zip" and not is_split_7z) or (is_concat_split_zip and seven_zip is None):
        try:
            return extract_zip_safely(
                src,
                dest_dir,
                password=password,
                max_files=max_files,
                max_total_bytes=max_total_bytes,
                _volumes=grp.volumes if is_concat_split_zip and grp is not None else None,
            )
        except NotImplementedError:
            pass  # Fall through to 7-Zip for AES-256 or Deflate64 ZIPs

    bin_7z = seven_zip if seven_zip is not None else detect_7z_binary()
    if not bin_7z or not os.path.isfile(bin_7z):
        if grp is not None:
            raise ValueError(f"分卷压缩包 {src.name} 解压需要本机安装 7-Zip（未检测到 7z.exe）")
        if seven_zip is None:
            if suf in (".7z", ".rar") and password:
                raise ValueError(f"加密的 {suf} 压缩包解压需要本机安装 7-Zip（未检测到 7z.exe）")
            tar_bin = detect_bsdtar_binary()
            if tar_bin:
                return _extract_with_bsdtar(
                    tar_bin, src, dest_dir, password=password,
                    max_files=max_files, max_total_bytes=max_total_bytes,
                )
        if suf == ".zip" and password:
            raise ValueError("加密 ZIP 解压需要本机安装 7-Zip（未检测到 7z.exe）")
        raise ValueError(f"解压 {src.name} 格式需要本机安装 7-Zip（未检测到 7z.exe）")

    # Pre-check archive member paths, total uncompressed bytes, and link entries via `7z l -slt` before extracting:
    # path traversal, zip bombs, and symbolic-link members are rejected up front.
    # Always pass -p<password> (even -p with empty password) plus stdin=DEVNULL so 7z never prompts interactively.
    list_cmd = [bin_7z, "l", "-slt", "-y", f"-p{password}", str(src)]
    proc_l = _run_no_window(
        list_cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc_l.returncode != 0:
        err_out = (proc_l.stderr or proc_l.stdout or "").lower()
        if "wrong password" in err_out or "encrypted" in err_out or "password" in err_out:
            raise ValueError("无法读取压缩包目录（可能解压密码错误或缺失密码）")
        raise ValueError("无法读取压缩包目录（可能密码错误或文件损坏）")
    member_count = 0
    total_size = 0
    in_members = False
    current_rel = ""
    current_attrs = ""
    current_link = ""
    current_size = 0

    def _check_listed_member(rel: str, attributes: str, link_target: str, size_val: int) -> None:
        nonlocal member_count, total_size
        if not rel:
            return
        member_count += 1
        if member_count > max_files:
            raise ValueError(f"压缩包条目超过安全上限（{max_files} 个）")
        if rel.startswith("/") or ".." in rel.split("/") or (len(rel) >= 2 and rel[1] == ":"):
            raise ValueError(f"压缩包包含不安全路径（Zip-Slip 已拦截）：{rel}")
        attrs = attributes.strip().lower()
        if "l" in attrs or link_target.strip():
            raise ValueError(f"压缩包包含符号链接条目（已拒绝解压）：{rel}")
        total_size += max(0, int(size_val or 0))
        if total_size > max_total_bytes:
            raise ValueError("压缩包解压体积超过 4 GB 安全上限，已中止")

    for line in proc_l.stdout.splitlines():
        if not in_members:
            if line.strip() == "----------":
                in_members = True
            continue
        if line.startswith("Path = "):
            _check_listed_member(current_rel, current_attrs, current_link, current_size)
            current_rel = line[7:].strip().replace("\\", "/")
            current_attrs = ""
            current_link = ""
            current_size = 0
        elif line.startswith("Attributes = "):
            current_attrs = line[len("Attributes = "):].strip()
        elif line.startswith("Symbolic Link = "):
            current_link = line[len("Symbolic Link = "):].strip()
        elif line.startswith("Size = "):
            raw_sz = line[len("Size = "):].strip()
            if raw_sz.isdigit():
                current_size = int(raw_sz)
    _check_listed_member(current_rel, current_attrs, current_link, current_size)

    target_root = Path(dest_dir) if dest_dir is not None else default_extract_dir(src)
    created_root = not target_root.exists()
    before_entries: set[Path] | None = set()
    if not created_root:
        try:
            for idx, entry in enumerate(target_root.rglob("*")):
                if idx >= _MAX_CLEANUP_SCAN:
                    before_entries = None
                    break
                before_entries.add(entry)
        except OSError:
            before_entries = None
    target_root.mkdir(parents=True, exist_ok=True)
    ext_cmd = [bin_7z, "x", "-y", f"-p{password}", f"-o{target_root}", str(src)]
    try:
        proc_x = _run_no_window(
            ext_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
        raise ValueError("7-Zip 解压超时，已中止并清理本次产生的文件") from None
    except OSError:
        _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
        raise
    if proc_x.returncode != 0:
        _cleanup_partial_extract(target_root, before_entries, remove_root=created_root)
        err_x = (proc_x.stderr or proc_x.stdout or "").lower()
        if "wrong password" in err_x or "encrypted" in err_x or "password" in err_x:
            raise ValueError("7-Zip 解压失败：解压密码错误")
        raise ValueError("7-Zip 解压失败，请检查解压密码或磁盘空间")
    return target_root.resolve(), max(1, member_count)


def collect_candidate_passwords(
    folder: str | Path | None = None,
    extra_passwords: Iterable[str] = (),
    vault_passwords: Iterable[str] = (),
) -> list[str]:
    """Gather deduplicated unpack passwords from task metadata, vault, and nearby .txt/.nfo caption sidecars."""
    seen: list[str] = []

    def _push(val: str) -> None:
        v = str(val or "").strip()
        if v and v not in seen:
            seen.append(v)

    for p in extra_passwords:
        _push(p)

    for vp in vault_passwords:
        _push(vp)

    if folder:
        root = Path(folder)
        if root.is_file():
            root = root.parent
        if root.is_dir():
            from .share_extract import text_pwd, text_unpack_pwd

            try:
                sidecars = sorted(root.iterdir(), key=lambda x: x.name.lower())
            except OSError:
                sidecars = []
            for entry in sidecars:
                if not entry.is_file() or entry.suffix.lower() not in (".txt", ".nfo", ".md"):
                    continue
                try:
                    if entry.stat().st_size > 128 * 1024:
                        continue
                    raw_bytes = entry.read_bytes()
                except OSError:
                    continue
                txt = ""
                for enc in ("utf-8-sig", "gb18030"):
                    try:
                        txt = raw_bytes.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                if not txt:
                    txt = raw_bytes.decode("utf-8", errors="ignore")
                _push(text_unpack_pwd(txt))
                _push(text_pwd(txt))
    return seen


def extract_archive_with_passwords(
    archive_path: str | Path,
    dest_dir: str | Path | None = None,
    *,
    passwords: Iterable[str] = (),
    seven_zip: str | None = None,
    max_files: int = MAX_EXTRACT_FILES,
    max_total_bytes: int = MAX_EXTRACT_BYTES,
) -> tuple[Path, int, str]:
    """Attempt extraction without password first, then try candidate passwords cleanly.

    Returns ``(destination_folder, extracted_count, used_password)``.
    """
    candidates = [str(p or "").strip() for p in passwords if str(p or "").strip()]
    # Bound how many password candidates reach the 7z command line (see MAX_UNPACK_PASSWORD_CANDIDATES).
    uniq_pwds: list[str] = []
    for p in candidates:
        if p not in uniq_pwds:
            uniq_pwds.append(p)
            if len(uniq_pwds) >= MAX_UNPACK_PASSWORD_CANDIDATES:
                break

    try:
        dest, count = extract_archive_safely(
            archive_path, dest_dir, password="", seven_zip=seven_zip,
            max_files=max_files, max_total_bytes=max_total_bytes,
        )
        return dest, count, ""
    except SplitArchiveIncompleteError:
        raise
    except ValueError as exc:
        msg = str(exc)
        if "需要本机安装 7-Zip" in msg or "密码" not in msg or not uniq_pwds:
            raise
        last_err = exc
        for pwd in uniq_pwds:
            try:
                dest, count = extract_archive_safely(
                    archive_path, dest_dir, password=pwd, seven_zip=seven_zip,
                    max_files=max_files, max_total_bytes=max_total_bytes,
                )
                return dest, count, pwd
            except SplitArchiveIncompleteError:
                raise
            except ValueError as exc2:
                if "需要本机安装 7-Zip" in str(exc2):
                    raise
                last_err = exc2
                continue
        raise last_err


def find_local_duplicates(out_dir: str | Path, names: Iterable[str], *, max_scan: int = 1500) -> list[Path]:
    """Fast bounded check (depth <= 2) for already-downloaded matching filenames inside ``out_dir``."""
    root = Path(out_dir)
    if not root.is_dir():
        return []
    targets = {os.path.basename(str(n or "")).strip().lower() for n in names if str(n or "").strip()}
    targets = {t for t in targets if len(t) >= 3}
    if not targets:
        return []
    matches: list[Path] = []
    scanned = 0
    try:
        for entry in root.iterdir():
            if scanned >= max_scan:
                break
            if entry.is_file():
                scanned += 1
                if entry.name.lower() in targets:
                    matches.append(entry)
            elif entry.is_dir():
                try:
                    for sub in entry.iterdir():
                        if scanned >= max_scan:
                            break
                        if sub.is_file():
                            scanned += 1
                            if sub.name.lower() in targets:
                                matches.append(sub)
                        elif sub.is_dir():
                            try:
                                for leaf in sub.iterdir():
                                    if scanned >= max_scan:
                                        break
                                    if leaf.is_file():
                                        scanned += 1
                                        if leaf.name.lower() in targets:
                                            matches.append(leaf)
                            except OSError:
                                continue
                except OSError:
                    continue
    except OSError:
        return matches
    return matches
