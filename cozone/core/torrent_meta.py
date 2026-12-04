"""BitTorrent metadata (v0.14 contract C1): bencode, magnet links, .torrent files and the state kept per torrent.

Pure standard library, written from the BitTorrent specifications (BEP 3 bencode and metainfo, BEP 9 magnet links,
BEP 12 announce-list, BEP 19 web seeds, BEP 27 private torrents, BEP 47 file attributes, BEP 52 v2 and hybrid
torrents, BEP 53 select-only).  No network, no Qt.

Identity: a torrent is named by its *ident* everywhere - ``Route.ident``, the task key ``bt:single:<ident>``, the
files under ``%APPDATA%\\COZONE\\bt`` (torrents / state / resume) and the ``.incomplete`` folder: the v1 info-hash as
40 lower-case hex digits (a base32 one converted), or - a v2-only torrent - ``m`` + the 64 hex digits of its SHA-256
info-hash.  A hybrid torrent (both hashes) goes by its v1 hash.  :func:`ident_of` / :data:`IDENT_RE`.

* :func:`bdecode` / :func:`bencode`: bounded (input at most ``MAX_TORRENT`` bytes, ``MAX_DEPTH`` levels,
  ``MAX_ITEMS`` values) and strict (integers without leading zeros or ``-0``, string lengths without leading zeros,
  byte-string dictionary keys, no duplicate key, nothing after the value): :class:`BencodeError` otherwise.
* :func:`parse_magnet` -> :class:`Magnet`: ``xt`` (urn:btih hex / base32, urn:btmh; several xt, ``xt.1`` ...), ``dn``,
  ``tr``, ``ws``, ``x.pe``, ``so``.  A magnet without a valid hash parses with ``ident == ''`` (the router refuses it).
* :func:`read_torrent` -> :class:`TorrentInfo` for v1, v2 (``meta version`` 2, ``file tree``) and hybrid torrents;
  :class:`TorrentError` (a message for the user) for a file that is no usable torrent.
* :func:`magnet_uri`; :func:`store_torrent` copies a .torrent to ``bt\\torrents\\<ident>.torrent`` and returns its
  magnet link (a task of a dropped .torrent is a task of that magnet; the engine finds the file by the ident).
* :func:`load_state` / :func:`save_state`: ``bt\\state\\<ident>.json`` (written atomically; ``STATE_FIELDS``).
* :func:`safe_layout`: the file-layout policy (engines/bt_safety.py: everything below the save folder, cleaned names,
  the 260-character budget, no symlink or pad file, at most 20 000 files).

The BT file layout (contract C5; the one place the engine, the GUI and the maintenance code take it from):

* the BT root: the ``bt_dir`` setting, or ``<下载目录>\\bt`` (``models.BT_FOLDER``) when it is '' (:func:`bt_root`); a
  torrent keeps the root it started with (``TaskOptions.bt['root']`` and its state file, ``settings.refresh_bt_spec``;
  :func:`pinned_roots`);
* finished: ``<BT 根目录>\\<torrent name>`` (the name safe_layout gives it; G2 adds 「 (2)」 when it is
  taken);
* unfinished: ``<BT 根目录>\\.incomplete\\<ident 前 16 位>`` (:func:`incomplete_dir`; no hidden attribute: the
  leading dot keeps the library and 清理 out);
* ``%APPDATA%\\COZONE\\bt``: ``torrents\\<ident>.torrent``, ``resume\\<ident>.fastresume``,
  ``state\\<ident>.json`` and ``dht_nodes.dat`` (DHT nodes only, written atomically).
"""
from __future__ import annotations

import base64
import codecs
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union
from urllib.parse import parse_qsl, quote

from .models import BT_FOLDER

MAX_TORRENT = 10 * 1024 * 1024        # bytes: a bigger .torrent (or bencoded value) is refused
MAX_DEPTH = 128                       # nested lists / dicts (a v2 file tree takes one level per folder)
MAX_ITEMS = 2_000_000                 # values in one document
MAX_INT_DIGITS = 32
MAX_MAGNET = 64 * 1024                # characters of a magnet link that are read
MAX_LIST = 1000                       # trackers / web seeds / peers kept from one magnet or torrent
MAX_SELECT = 100_000                  # so= file indices
IDENT_RE = re.compile(r"[0-9a-f]{40}|m[0-9a-f]{64}")
_HEX40 = re.compile(r"[0-9a-fA-F]{40}")
_B32 = re.compile(r"[A-Za-z2-7]{32}")
# a hash as the first part of an xt value (shared text glues words to a link: "…btih:<hash>，大家自取"); btmh is a
# multihash: sha2-256 (0x12), 32 bytes (0x20)
_LEAD_BTIH = re.compile(r"(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})(?![0-9A-Za-z])")
_LEAD_BTMH = re.compile(r"1220[0-9a-fA-F]{64}(?![0-9A-Za-z])")
_INT = re.compile(rb"0|-?[1-9][0-9]*")
_LEN = re.compile(rb"0|[1-9][0-9]*")
_SO = re.compile(r"(\d{1,7})(?:-(\d{1,7}))?")
# what bt\state\<ident>.json holds: the save root and the .incomplete folder pinned at the first start, the file
# selection (indices into TorrentInfo.files; None = every file), name, wanted bytes, bytes done, bytes uploaded; v0.14
# G2: ``final`` = the finished torrent's file or folder below the root (its 「 (2)」 name included), set before the
# move (engines/bt_storage.py)
STATE_FIELDS = ("root", "incomplete", "files", "name", "total", "done", "uploaded", "final")
DHT_NODES_FILE = "dht_nodes.dat"
# the layout (module docstring): %APPDATA%\COZONE\<BT_APP_DIR>\<TORRENTS_DIR | RESUME_DIR | STATE_DIR>, and below a
# BT root <INCOMPLETE_DIR>\<the first INCOMPLETE_HEX characters of the ident>
BT_APP_DIR = "bt"
TORRENTS_DIR, RESUME_DIR, STATE_DIR = "torrents", "resume", "state"
INCOMPLETE_DIR = ".incomplete"
INCOMPLETE_HEX = 16

NOT_TORRENT = "不是有效的种子文件"
TOO_BIG = "种子文件超过 10 MB，不予读取"


class BencodeError(ValueError):
    """Not a valid bencoded value (or too big, too deep, too many values)."""


class TorrentError(ValueError):
    """A .torrent COZONE cannot use; the message is meant for the user."""


# ====================================================================== bencode
class _Decoder:
    def __init__(self, data: bytes):
        self.data = data
        self.items = 0
        self.info_span: Optional[tuple[int, int]] = None      # the top-level "info" value: its raw bytes are hashed

    def decode(self) -> Any:
        value, end = self._value(0, 0)
        if end != len(self.data):
            raise BencodeError("bencode: data after the value")
        return value

    def _count(self) -> None:
        self.items += 1
        if self.items > MAX_ITEMS:
            raise BencodeError("bencode: too many values")

    def _value(self, i: int, depth: int) -> tuple[Any, int]:
        d = self.data
        if i >= len(d):
            raise BencodeError("bencode: truncated")
        self._count()
        c = d[i]
        if c == 0x69:                                   # i<digits>e
            end = d.find(b"e", i + 1, i + 3 + MAX_INT_DIGITS)
            if end < 0 or not _INT.fullmatch(d, i + 1, end):
                raise BencodeError(f"bencode: bad integer at {i}")
            return int(d[i + 1:end]), end + 1
        if 0x30 <= c <= 0x39:
            return self._bytes(i)
        if c in (0x6C, 0x64):                           # l / d
            if depth >= MAX_DEPTH:
                raise BencodeError("bencode: nested too deep")
            return self._list(i, depth) if c == 0x6C else self._dict(i, depth)
        raise BencodeError(f"bencode: unexpected byte at {i}")

    def _bytes(self, i: int) -> tuple[bytes, int]:
        d = self.data
        colon = d.find(b":", i, i + 1 + MAX_INT_DIGITS)
        if colon < 0 or not _LEN.fullmatch(d, i, colon):
            raise BencodeError(f"bencode: bad string length at {i}")
        end = colon + 1 + int(d[i:colon])
        if end > len(d):
            raise BencodeError("bencode: string runs past the end")
        return d[colon + 1:end], end

    def _list(self, i: int, depth: int) -> tuple[list, int]:
        out: list = []
        j = i + 1
        while True:
            if j >= len(self.data):
                raise BencodeError("bencode: truncated list")
            if self.data[j] == 0x65:                    # e
                return out, j + 1
            v, j = self._value(j, depth + 1)
            out.append(v)

    def _dict(self, i: int, depth: int) -> tuple[dict, int]:
        out: dict = {}
        d = self.data
        j = i + 1
        while True:
            if j >= len(d):
                raise BencodeError("bencode: truncated dictionary")
            if d[j] == 0x65:
                return out, j + 1
            if not 0x30 <= d[j] <= 0x39:
                raise BencodeError(f"bencode: dictionary key is not a string at {j}")
            self._count()
            k, j = self._bytes(j)
            if k in out:
                raise BencodeError("bencode: duplicate dictionary key")
            start = j
            v, j = self._value(j, depth + 1)
            if depth == 0 and k == b"info":
                self.info_span = (start, j)
            out[k] = v


def bdecode(data: Union[bytes, bytearray, memoryview]) -> Any:
    """The value of a bencoded document (byte strings as ``bytes``, dict keys as ``bytes``)."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("bdecode needs bytes")
    data = bytes(data)
    if len(data) > MAX_TORRENT:
        raise BencodeError("bencode: input larger than 10 MB")
    return _Decoder(data).decode()


def bencode(obj: Any) -> bytes:
    """``obj`` (int, bytes, str (UTF-8), list / tuple, dict with str / bytes keys, written sorted) bencoded."""
    out: list[bytes] = []
    _enc(obj, out, 0)
    return b"".join(out)


def _enc(x: Any, out: list, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise BencodeError("bencode: nested too deep")
    if isinstance(x, bool):
        raise TypeError("bencode: bool is not an integer here")
    if isinstance(x, int):
        out.append(b"i%de" % x)
    elif isinstance(x, (bytes, bytearray, str)):
        b = x.encode("utf-8") if isinstance(x, str) else bytes(x)
        out += [b"%d:" % len(b), b]
    elif isinstance(x, (list, tuple)):
        out.append(b"l")
        for y in x:
            _enc(y, out, depth + 1)
        out.append(b"e")
    elif isinstance(x, dict):
        items: dict[bytes, Any] = {}
        for k, v in x.items():
            if not isinstance(k, (str, bytes, bytearray)):
                raise TypeError(f"bencode: dictionary key {k!r} is not a string")
            kb = k.encode("utf-8") if isinstance(k, str) else bytes(k)
            if kb in items:
                raise BencodeError("bencode: duplicate dictionary key")
            items[kb] = v
        out.append(b"d")
        for kb in sorted(items):
            out += [b"%d:" % len(kb), kb]
            _enc(items[kb], out, depth + 1)
        out.append(b"e")
    else:
        raise TypeError(f"bencode: cannot encode {type(x).__name__}")


# ====================================================================== identity
def ident_of(btih: str = "", btmh: str = "") -> str:
    """The ident of a torrent with v1 info-hash ``btih`` (40 hex) and / or v2 multihash ``btmh`` ('1220' + 64 hex):
    the v1 hash when there is one, else ``m`` + the SHA-256 digest; '' without either."""
    if btih:
        return str(btih).lower()
    return "m" + str(btmh)[4:].lower() if btmh else ""


def is_ident(value) -> bool:
    return bool(IDENT_RE.fullmatch(str(value or "")))


def btih_hex(value: str) -> str:
    """A v1 info-hash as 40 lower-case hex digits, from 40 hex or 32 base32 characters; '' for anything else."""
    v = str(value or "").strip()
    if _HEX40.fullmatch(v):
        return v.lower()
    if _B32.fullmatch(v):
        return base64.b32decode(v.upper()).hex()
    return ""


# ====================================================================== magnet links
@dataclass
class Magnet:
    btih: str = ""                    # 40 lower-case hex ('' = none)
    btmh: str = ""                    # '1220' + 64 lower-case hex ('' = none)
    name: str = ""                    # dn
    trackers: list = field(default_factory=list)      # tr, in order, no duplicates
    web_seeds: list = field(default_factory=list)     # ws
    peers: list = field(default_factory=list)         # x.pe (host:port)
    select_only: list = field(default_factory=list)   # so: file indices, sorted

    @property
    def ident(self) -> str:
        return ident_of(self.btih, self.btmh)


def is_magnet(text) -> bool:
    return str(text or "").strip()[:8].lower() == "magnet:?"


def parse_magnet(uri: str) -> Magnet:
    """The parts of a magnet link (ValueError when ``uri`` is none).  Only the first ``MAX_MAGNET`` characters are
    read; the first valid btih and the first valid btmh count (a hash is read up to the first character that cannot
    belong to it); ``dn`` is the first one."""
    s = str(uri or "").strip()
    if not is_magnet(s):
        raise ValueError("not a magnet link")
    m = Magnet()
    for key, value in parse_qsl(s[8:MAX_MAGNET], keep_blank_values=True):
        k = key.strip().lower()
        # (tr / ws as libtorrent reads them: any number after the dot, none included - every tracker and web seed it
        # would use is in the lists the loopback rule checks)
        base = k.split(".", 1)[0] if re.fullmatch(r"(?:xt|dn)\.\d{1,4}|(?:tr|ws)\.\d*", k) else k
        if base == "xt":
            _xt(m, value)
        elif base == "dn":
            m.name = m.name or value.strip()
        elif base == "tr":
            _add(m.trackers, value)
        elif base == "ws":
            _add(m.web_seeds, value)
        elif k == "x.pe":
            _add(m.peers, value)
        elif k == "so":
            m.select_only = _select(value, m.select_only)
    return m


def merge_magnet_endpoints(first: str, later: str, *, max_length: int = MAX_MAGNET) -> str:
    """Append reported connection endpoints without replacing the first link's intent.

    The complete parsed hash claims must match: a shared v1 key alone does not prove
    that two different hybrid claims belong together. Preserve the original URI,
    including its hashes, display name, file selection and unknown parameters.
    Endpoints retain parse_magnet's parsing and per-kind limits; the native
    session still applies its existing endpoint checks before any connection.
    """
    if not first:
        return later
    try:
        old, new = parse_magnet(first), parse_magnet(later)
    except (TypeError, ValueError):
        return first
    if not old.ident or (old.btih, old.btmh) != (new.btih, new.btmh):
        return first
    limit = min(max_length, MAX_MAGNET)
    result = first
    for key, present, extra in (("tr", old.trackers, new.trackers),
                                ("ws", old.web_seeds, new.web_seeds),
                                ("x.pe", old.peers, new.peers)):
        for endpoint in extra:
            if endpoint in present or len(present) >= MAX_LIST:
                continue
            suffix = ("" if result.endswith("&") else "&") + key + "=" + quote(endpoint, safe="")
            if len(result) + len(suffix) <= limit:
                result += suffix
                present.append(endpoint)
    return result


def _xt(m: Magnet, value: str) -> None:
    v = value.strip()
    low = v.lower()
    if low.startswith("urn:btih:"):
        lead = _LEAD_BTIH.match(v, 9)
        if lead and not m.btih:
            m.btih = btih_hex(lead.group(0))
    elif low.startswith("urn:btmh:"):
        lead = _LEAD_BTMH.match(v, 9)
        if lead and not m.btmh:
            m.btmh = lead.group(0).lower()


def _add(lst: list, value) -> None:
    v = str(value or "").strip()
    if v and v not in lst and len(lst) < MAX_LIST:
        lst.append(v)


def _select(value: str, have: list) -> list:
    out = set(have)
    for part in str(value or "").split(","):
        mm = _SO.fullmatch(part.strip())
        if not mm:
            continue
        a = int(mm.group(1))
        b = int(mm.group(2)) if mm.group(2) else a
        if b < a or len(out) + (b - a + 1) > MAX_SELECT:
            continue
        out.update(range(a, b + 1))
    return sorted(out)


# ====================================================================== .torrent files
@dataclass
class TorrentFile:
    path: tuple                       # path components below the save root (a multi-file torrent: its name first)
    size: int
    attr: str = ""                    # BEP 47: 'p' pad file, 'l' symlink, 'x' executable, 'h' hidden

    @property
    def pad(self) -> bool:
        return "p" in self.attr


@dataclass
class TorrentInfo:
    name: str
    total: int                        # bytes of every file except pad files
    files: list                       # [TorrentFile]: the v1 file list (pad files included) or, v2 only, the file tree
    piece_length: int
    private: bool
    trackers: list                    # announce-list in tier order (else announce), no duplicates
    btih: str                         # sha1 of the info dict (v1 and hybrid), '' for v2 only
    btmh: str                         # '1220' + sha256 of the info dict (v2 and hybrid), '' for v1 only
    web_seeds: list = field(default_factory=list)     # url-list

    @property
    def ident(self) -> str:
        return ident_of(self.btih, self.btmh)

    @property
    def version(self) -> str:
        """'v1', 'v2' or 'hybrid'."""
        return "hybrid" if self.btih and self.btmh else ("v2" if self.btmh else "v1")


def _read_source(src) -> bytes:
    if isinstance(src, (bytes, bytearray, memoryview)):
        data = bytes(src)
    else:
        try:
            if Path(src).stat().st_size > MAX_TORRENT:
                raise TorrentError(TOO_BIG)
            with open(src, "rb") as f:
                data = f.read(MAX_TORRENT + 1)
        except OSError as e:
            raise TorrentError(f"无法读取种子文件（{e.strerror or type(e).__name__}）") from e
    if len(data) > MAX_TORRENT:
        raise TorrentError(TOO_BIG)
    return data


def _codec(value) -> Optional[str]:
    """The codec a torrent's ``encoding`` key names (old torrents: GBK, Shift_JIS ...), None when unusable."""
    if not isinstance(value, bytes):
        return None
    try:
        return codecs.lookup(value.decode("ascii").strip()).name
    except (UnicodeDecodeError, LookupError):
        return None


def _text(b, enc: Optional[str] = None) -> str:
    if not isinstance(b, bytes):
        return ""
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        if enc:
            try:
                return b.decode(enc)
            except UnicodeDecodeError:
                pass
        return b.decode("utf-8", "replace")


def _size(n) -> int:
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise TorrentError(NOT_TORRENT + "（文件大小不对）")
    return n


def _attr(value) -> str:
    return "".join(ch for ch in value.decode("ascii", "replace") if ch.isalpha()) if isinstance(value, bytes) else ""


def _v1_files(info: dict, name: str, enc: Optional[str]) -> list:
    if b"files" not in info:
        return [TorrentFile((name,), _size(info.get(b"length")), _attr(info.get(b"attr")))]
    lst = info[b"files"]
    if not isinstance(lst, list) or not lst:
        raise TorrentError(NOT_TORRENT + "（文件列表为空）")
    out = []
    for f in lst:
        path = (f.get(b"path.utf-8") or f.get(b"path")) if isinstance(f, dict) else None
        if not isinstance(path, list) or not path or not all(isinstance(p, bytes) for p in path):
            raise TorrentError(NOT_TORRENT + "（文件路径不对）")
        out.append(TorrentFile((name, *(_text(p, enc) for p in path)), _size(f.get(b"length")), _attr(f.get(b"attr"))))
    return out


def _v2_files(tree: dict, name: str) -> list:
    out: list = []

    def leaf(node) -> Optional[dict]:
        props = node.get(b"") if isinstance(node, dict) else None
        return props if isinstance(props, dict) and len(node) == 1 else None

    def walk(node: dict, prefix: tuple) -> None:
        for k in sorted(node):
            v = node[k]
            if not k or not isinstance(v, dict):
                raise TorrentError(NOT_TORRENT + "（文件树不对）")
            props = leaf(v)
            if props is not None:
                out.append(TorrentFile(prefix + (_text(k),), _size(props.get(b"length")), _attr(props.get(b"attr"))))
            else:
                walk(v, prefix + (_text(k),))

    only = len(tree) == 1 and leaf(next(iter(tree.values()))) is not None
    walk(tree, () if only else (name,))
    if not out:
        raise TorrentError(NOT_TORRENT + "（文件树为空）")
    return out


def _urls(value) -> list:
    out: list = []
    for v in value if isinstance(value, list) else [value]:
        for x in v if isinstance(v, list) else [v]:
            if isinstance(x, bytes):
                _add(out, _text(x))
    return out


def read_torrent(src) -> TorrentInfo:
    """A .torrent (a path or its bytes, at most ``MAX_TORRENT`` bytes) -> :class:`TorrentInfo`; :class:`TorrentError`
    otherwise.  Names come from ``name.utf-8`` / ``path.utf-8`` when present, else UTF-8, else the torrent's own
    ``encoding``.  The info-hashes are taken over the info dict's bytes exactly as they are in the file."""
    data = _read_source(src)
    dec = _Decoder(data)
    try:
        root = dec.decode()
    except BencodeError as e:
        raise TorrentError(NOT_TORRENT + "（文件已损坏或格式不对）") from e
    info = root.get(b"info") if isinstance(root, dict) else None
    if not isinstance(info, dict) or dec.info_span is None:
        raise TorrentError(NOT_TORRENT + "（缺少 info 部分）")
    raw = data[dec.info_span[0]:dec.info_span[1]]
    enc = _codec(root.get(b"encoding"))
    v1 = isinstance(info.get(b"pieces"), bytes) and (b"files" in info or b"length" in info)
    v2 = info.get(b"meta version") == 2 and isinstance(info.get(b"file tree"), dict)
    if not (v1 or v2):
        raise TorrentError(NOT_TORRENT + "（缺少文件或分块信息）")
    plen = info.get(b"piece length")
    if isinstance(plen, bool) or not isinstance(plen, int) or plen <= 0:
        raise TorrentError(NOT_TORRENT + "（分块大小不对）")
    if v1 and len(info[b"pieces"]) % 20:
        raise TorrentError(NOT_TORRENT + "（分块校验值长度不对）")
    name = _text(info.get(b"name.utf-8") or info.get(b"name"), enc)
    files = _v1_files(info, name, enc) if v1 else _v2_files(info[b"file tree"], name)
    v1_size = sum(f.size for f in files) if v1 else 0           # (pad files included: they hold piece space)
    if v1_size and len(info[b"pieces"]) // 20 != -(-v1_size // plen):
        raise TorrentError(NOT_TORRENT + "（分块校验值的数量和文件大小对不上）")
    trackers = _urls(root.get(b"announce-list")) or _urls(root.get(b"announce"))
    return TorrentInfo(name=name, total=sum(f.size for f in files if not f.pad), files=files, piece_length=plen,
                       private=info.get(b"private") == 1, trackers=trackers,
                       btih=hashlib.sha1(raw).hexdigest() if v1 else "",
                       btmh="1220" + hashlib.sha256(raw).hexdigest() if v2 else "",
                       web_seeds=_urls(root.get(b"url-list")))


def magnet_uri(info) -> str:
    """The magnet link of a :class:`TorrentInfo` or :class:`Magnet`: its hashes, name, trackers and web seeds."""
    parts = [f"xt=urn:btih:{info.btih}"] if info.btih else []
    if info.btmh:
        parts.append(f"xt=urn:btmh:{info.btmh}")
    if not parts:
        raise ValueError("no info-hash")
    if info.name:
        parts.append("dn=" + quote(info.name, safe=""))
    parts += ["tr=" + quote(t, safe="") for t in info.trackers]
    parts += ["ws=" + quote(w, safe="") for w in getattr(info, "web_seeds", ())]
    return "magnet:?" + "&".join(parts)


# ====================================================================== %APPDATA%\COZONE\bt
def _app_bt(sub: str = "") -> Path:
    from .settings import app_dir

    return app_dir() / BT_APP_DIR / sub if sub else app_dir() / BT_APP_DIR


def bt_app_dir(sub: str = "") -> Path:
    """``%APPDATA%\\COZONE\\bt`` (``sub``: torrents / state / resume), created."""
    p = _app_bt(sub)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _checked(ident) -> str:
    s = str(ident or "")
    if not IDENT_RE.fullmatch(s):
        raise ValueError(f"not a torrent ident: {s[:80]!r}")
    return s


def torrent_path(ident: str) -> Path:
    return bt_app_dir(TORRENTS_DIR) / f"{_checked(ident)}.torrent"


def state_path(ident: str) -> Path:
    return bt_app_dir(STATE_DIR) / f"{_checked(ident)}.json"


def resume_path(ident: str) -> Path:
    return bt_app_dir(RESUME_DIR) / f"{_checked(ident)}.fastresume"


def dht_nodes_path() -> Path:
    return bt_app_dir() / DHT_NODES_FILE


# ====================================================================== the BT root (contract C5)
def bt_root(out_dir, bt_dir: str = "") -> str:
    """The BT root for the settings ``out_dir`` / ``bt_dir``: ``bt_dir`` when it is set, else <out_dir>\\bt (the
    caller checks ``bt_dir``: ``Settings.bt_root``)."""
    d = bt_dir.strip() if isinstance(bt_dir, str) else ""
    return d or os.path.join(str(out_dir or ""), BT_FOLDER)


def incomplete_dir(root, ident: str) -> str:
    """Where the torrent ``ident`` downloads below the BT root ``root``: ``<root>\\.incomplete\\<ident[:16]>``."""
    return os.path.join(str(root), INCOMPLETE_DIR, _checked(ident)[:INCOMPLETE_HEX])


def keeps_root(ident: str, root, incomplete: str = "", final: str = "") -> bool:
    """v0.14 review known (a): whether the torrent ``ident`` stays with the save ``root`` it was pinned to - its drive
    is not connected (that cannot be told: the task waits for the drive), or it still has data there: its .incomplete
    folder (``incomplete``, else ``incomplete_dir``) holds something, or its finished files are there (``final``, the
    state's name below the root).  A torrent with nothing there - its data went to the recycle bin with its task, it was
    moved away, it never wrote any (a magnet refused right after its metadata) - takes the BT root as it is set now."""
    from .task_state import root_available

    root = str(root or "")
    if not root:
        return False
    try:
        if not root_available(root):
            return True
        name = str(final or "")
        if name and name not in (".", "..") and ":" not in name and os.path.basename(name) == name \
                and os.path.lexists(os.path.join(root, name)):
            return True
        with os.scandir(incomplete or incomplete_dir(root, ident)) as it:
            return next(it, None) is not None
    except (OSError, ValueError):
        return False


def magnet_ident(url) -> str:
    """The ident of a magnet link ('' for anything else, or a magnet without a valid hash)."""
    try:
        return parse_magnet(str(url or "")).ident
    except ValueError:
        return ""


def state_idents() -> list[str]:
    """The idents that have a state file (``bt\\state\\<ident>.json``), sorted; read only (no folder is created)."""
    folder = _app_bt(STATE_DIR)
    try:
        names = [p.stem for p in folder.glob("*.json")] if folder.is_dir() else []
    except OSError:
        return []
    return sorted(n for n in names if IDENT_RE.fullmatch(n))


def pinned_roots() -> list[str]:
    """The save roots of the torrents that started (the ``root`` of every state file), sorted; read only."""
    return sorted({r for r in (load_state(n).get("root") for n in state_idents()) if r})


def _write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        from .durable import fsync_replace
        fsync_replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def store_torrent(src) -> str:
    """Copy a .torrent (a path or its bytes) to ``bt\\torrents\\<ident>.torrent`` and return its magnet link
    (:class:`TorrentError` for a file that is no usable torrent; OSError when it cannot be written)."""
    data = _read_source(src)
    info = read_torrent(data)
    dest = torrent_path(info.ident)
    try:
        same = dest.is_file() and dest.read_bytes() == data
    except OSError:
        same = False
    if not same:
        _write_bytes(dest, data)
    return magnet_uri(info)


def _clean_state(d: dict) -> dict:
    out: dict = {}
    for k in ("root", "incomplete", "name", "final"):
        if isinstance(d.get(k), str):
            out[k] = d[k]
    for k in ("total", "done", "uploaded"):
        v = d.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[k] = v
    if "files" in d:
        f = d["files"]
        if f is None:
            out["files"] = None
        elif isinstance(f, list) and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in f):
            out["files"] = sorted(set(f))
    return out


def load_state(ident: str) -> dict:
    """The saved state of a torrent (``STATE_FIELDS``; fields that are missing or junk are left out), {} when none."""
    try:
        raw = json.loads((_app_bt(STATE_DIR) / f"{_checked(ident)}.json").read_text("utf-8"))   # (creates nothing)
    except (OSError, ValueError):
        return {}
    return _clean_state(raw) if isinstance(raw, dict) else {}


def save_state(ident: str, state: Optional[dict] = None, **fields) -> dict:
    """Merge ``state`` and ``fields`` (``STATE_FIELDS`` only, junk values dropped) over the saved state and write it
    atomically; returns what was written.  ``files=None`` = every file."""
    from .settings import atomic_write_text

    cur = load_state(ident)
    cur.update(_clean_state({**(state or {}), **fields}))
    atomic_write_text(state_path(ident), json.dumps(cur, ensure_ascii=False, indent=1, sort_keys=True))
    return cur


# ====================================================================== file layout
@dataclass
class Layout:
    paths: list                       # per TorrentInfo.files entry: its path below the save root, None = not created
    problem: str = ""                 # non-empty: the torrent is refused, the reason for the user
    notes: list = field(default_factory=list)          # what was changed, for the task log


def safe_layout(info: TorrentInfo, root: str, incomplete: str) -> Layout:
    """Where each file of ``info`` goes below the save root ``root`` (and, unfinished, below ``incomplete``, the
    ``<BT 根目录>\\.incomplete\\<ident 前 16 位>`` folder), or why the torrent is refused.

    The policy is engines/bt_safety.py's (``layout``): every path stays below the root, names are cleaned by
    ``engines.base.safe_name``'s rules (reserved device names, control / zero-width / bidi characters), names that are
    the same once cleaned or that differ in case only get 「 (2)」, every path fits Windows' 260 characters below the
    longer ``incomplete`` folder (shortened, the extension kept), pad files and symlinks are never created (None), and
    a torrent of more than 20 000 files or whose save folder is too long is refused (``Layout.problem``).  The same
    relative path holds below ``incomplete`` while the torrent downloads and below ``root`` once it is finished (its
    first component may then get 「 (2)」 when that name is taken)."""
    from ..engines.bt_safety import layout

    return layout(info, root, incomplete)
