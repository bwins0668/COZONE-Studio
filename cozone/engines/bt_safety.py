"""What a torrent may do to this computer (v0.14 BT): the file layout policy behind ``torrent_meta.safe_layout`` and the
「来自网络」 mark of finished files.  No network, no libtorrent, nothing is written except the Zone.Identifier streams.

:func:`layout` (``torrent_meta.safe_layout``'s policy) decides where every file of a torrent goes, relative to the save
folder (the same relative path below ``<BT 根目录>\\.incomplete\\<ident 前 16 位>`` while it downloads and below the BT
root once it is finished):

* every path stays inside the save folder: each path component is one name (no separator, no drive, no '..'), cleaned
  by ``engines.base.safe_name``'s rules (characters Windows refuses, control, zero-width and bidi characters, leading /
  trailing dots and spaces, reserved device names such as ``con.txt``), plus the bidi isolates (U+2066 - U+2069,
  U+061C), DEL / C1 controls and the superscript COM / LPT names those rules do not cover;
* names that are the same once cleaned or that differ in case only (one NTFS folder holds one of them) become
  「名字 (2)」; a folder never merges with a file of the same name;
* every full path below the longer ``.incomplete`` folder fits Windows' 260 characters: the file name is shortened
  first (its extension kept), then its folders, deepest first; a save folder too long for any name refuses the torrent;
* pad files (BEP 47 ``p``) and symlinks (``l``) are never created (``None``);
* more than :data:`MAX_FILES` files refuse the torrent (``Layout.problem``, a Chinese reason).

:func:`mark_zone` gives a finished executable, script, archive or Office file the Zone.Identifier stream Windows
writes for downloads (ZoneId=3, 「来自 Internet」): SmartScreen and Office's Protected View then treat it as
downloaded.  Nothing here ever runs a downloaded file.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from .base import safe_name

MAX_FILES = 20_000                    # files of one torrent (pad files and symlinks not counted)
PATH_MAX = 259                        # characters of a full path the plain Win32 calls take (MAX_PATH 260 with its NUL)
NAME_MAX = 255                        # characters of one path component (NTFS)
MIN_FILE_NAME = 12                    # a file name is never shortened below this (its extension included)
MIN_DIR_NAME = 8                      # a folder name likewise
NOTES_MAX = 20                        # renamed / skipped files listed in Layout.notes (then a count)

TOO_MANY = "种子里有 {n} 个文件，超过 {max} 个，不予下载（防止拖垮磁盘和界面）"
TOO_LONG = ("BT 保存位置的路径太长（连同下载时用的 .incomplete 文件夹 {n} 个字符）：种子里的文件放不下（Windows 的路径"
            "最长 260 个字符），请在 BT 设置里换一个路径更短的保存位置")
NOTE_RENAMED = "已改名：{old} → {new}"
NOTE_SKIPPED_LINK = "不创建符号链接：{path}"
NOTE_MORE = "……另有 {n} 处改动"

# beyond engines.base.safe_name: the bidi isolates and the Arabic letter mark (invisible, they reorder what is shown),
# DEL and the C1 controls
_EXTRA_INVISIBLE = re.compile("[\u061c\u2066-\u2069]")
_EXTRA_BAD = re.compile("[\x7f-\x9f]")
# device names safe_name does not know: COM / LPT with a superscript digit, CONIN$ / CONOUT$
_EXTRA_RESERVED = re.compile(r"^(com[\u00b9\u00b2\u00b3]|lpt[\u00b9\u00b2\u00b3]|conin\$|conout\$)(\..*)?$", re.I)
_EXT_RE = re.compile(r"\.[0-9A-Za-z]{1,16}$")
# what the notes write as \uXXXX: control, zero-width and bidi characters (they would hide or reorder the log line)
_UNSEEN = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def visible(s: str) -> str:
    """A torrent's original name for the task log (``Layout.notes``): ``_UNSEEN`` characters as ``\\u202e``."""
    return _UNSEEN.sub(lambda m: f"\\u{ord(m.group(0)):04x}", str(s))


def shown(s) -> str:
    """v0.14 review bt-1: a torrent's own name as the task row, the notices, 维护 and the engine's log show it -
    ``_UNSEEN`` characters as 「�」 (they can neither reorder nor hide anything there, and the mark tells they were
    there), ZWNJ / ZWJ kept; the diagnostics scrubber knows this spelling too."""
    return _UNSEEN.sub("�", str(s or "")).strip()


def stripped(s) -> str:
    """The same name without those characters (how v0.14 before the review showed it: the scrubber still knows it)."""
    return _UNSEEN.sub("", str(s or "")).strip()


def u16len(s: str) -> int:
    """Length of ``s`` in UTF-16 code units (what Windows' path limits count)."""
    return len(s.encode("utf-16-le")) // 2


def _cut16(s: str, n: int) -> str:
    """``s`` cut to at most ``n`` UTF-16 code units (never in the middle of a surrogate pair)."""
    if u16len(s) <= n:
        return s
    out, used = [], 0
    for ch in s:
        w = 2 if ord(ch) > 0xFFFF else 1
        if used + w > n:
            break
        out.append(ch)
        used += w
    return "".join(out)


def clean_name(name, max_len: int = NAME_MAX) -> str:
    """One path component as Windows can hold it (module docstring): ``engines.base.safe_name``'s rules and the few
    it lacks, at most ``max_len`` UTF-16 code units (the extension kept when it is shortened); never empty, never
    '.' / '..'."""
    s = _EXTRA_BAD.sub("_", _EXTRA_INVISIBLE.sub("", str(name or "")))
    s = safe_name(s, max_len=10 ** 6)
    if _EXTRA_RESERVED.match(s):
        s = "_" + s
    return _fit(s, max_len)


def _split_ext(name: str) -> tuple[str, str]:
    m = _EXT_RE.search(name)
    if m and m.start() > 0:
        return name[:m.start()], m.group(0)
    return name, ""


def _fit(name: str, max_len: int, suffix: str = "", is_file: bool = True) -> str:
    """``name`` with ``suffix`` (「 (2)」) before its extension, shortened to ``max_len`` UTF-16 code units: the stem
    is cut, the extension stays (a file's); trailing dots / spaces of the cut stem go."""
    stem, ext = _split_ext(name) if is_file else (name, "")
    room = max_len - u16len(ext) - u16len(suffix)
    if room < 1:                        # (an extension longer than the room: cut everything)
        stem, ext = name, ""
        room = max(1, max_len - u16len(suffix))
    cut = _cut16(stem, room).rstrip(" .") or "_"
    return cut + suffix + ext


class _Node:
    """A folder or file of the layout tree; a folder's ``kids`` map the case-folded final names below it, its
    ``dirs`` the torrent's own folder paths (``orig_key``) to the folders made for them."""

    __slots__ = ("name", "parent", "kids", "dirs", "seq", "orig_key", "is_file")

    def __init__(self, name: str, parent: Optional["_Node"], is_file: bool, orig_key=None):
        self.name = name
        self.parent = parent
        self.kids: dict[str, _Node] = {}
        self.dirs: dict = {}
        self.seq: dict[str, int] = {}           # the last 「 (n)」 tried per wanted name (many duplicates stay linear)
        self.orig_key = orig_key
        self.is_file = is_file

    def chain(self) -> list["_Node"]:
        out, n = [], self
        while n is not None and n.parent is not None:
            out.append(n)
            n = n.parent
        return out[::-1]

    def rel(self) -> str:
        return os.path.join(*[n.name for n in self.chain()])

    def u16(self) -> int:
        return sum(u16len(n.name) + 1 for n in self.chain()) - 1

    def unique(self, want: str, is_file: bool, max_len: int = NAME_MAX) -> str:
        """``want`` or 「want (2)」, 「want (3)」 ... - the first one no kid of this folder has (case-insensitively)."""
        name = _fit(want, max_len, "", is_file)
        if name.lower() not in self.kids:
            return name
        key = f"{max_len}:{want.lower()}"
        n = self.seq.get(key, 1)
        while name.lower() in self.kids:
            n += 1
            name = _fit(want, max_len, f" ({n})", is_file)
        self.seq[key] = n
        return name

    def add(self, want: str, is_file: bool, orig_key=None) -> "_Node":
        if not is_file and orig_key in self.dirs:
            return self.dirs[orig_key]          # the same folder of the torrent (another file in it)
        node = _Node(self.unique(want, is_file), self, is_file, orig_key)
        self.kids[node.name.lower()] = node
        if not is_file:
            self.dirs[orig_key] = node
        return node

    def rename(self, max_len: int) -> None:
        """Shorten this node's name to ``max_len`` (unique among its siblings)."""
        parent = self.parent
        parent.kids.pop(self.name.lower(), None)
        self.name = parent.unique(self.name, self.is_file, max_len)
        parent.kids[self.name.lower()] = self


def layout(info, root: str, incomplete: str):
    """The layout of ``info`` (a ``torrent_meta.TorrentInfo``) below the save root ``root``, budgeted against the longer
    ``incomplete`` folder: a ``torrent_meta.Layout`` (module docstring)."""
    from ..core.torrent_meta import Layout

    files = list(getattr(info, "files", None) or [])
    paths: list = [None] * len(files)
    real = [i for i, f in enumerate(files) if not f.pad and "l" not in (f.attr or "")]
    notes: list[str] = []
    changed = 0

    def note(text: str) -> None:
        nonlocal changed
        changed += 1
        if len(notes) < NOTES_MAX:
            notes.append(text)

    for f in files:
        if "l" in (f.attr or "") and not f.pad:
            note(NOTE_SKIPPED_LINK.format(path=visible("/".join(str(p) for p in f.path))))
    if len(real) > MAX_FILES:
        return Layout(paths, TOO_MANY.format(n=len(real), max=MAX_FILES), [])
    base = u16len(os.path.abspath(str(incomplete or root or "."))) + 1          # "<incomplete>\"
    if base + MIN_FILE_NAME > PATH_MAX:
        return Layout(paths, TOO_LONG.format(n=base - 1), [])
    tree = _Node("", None, False)
    leaves: dict[int, _Node] = {}
    for i in real:
        comps = [str(c) for c in (files[i].path or ("_",))]
        node = tree
        for depth, comp in enumerate(comps[:-1]):
            node = node.add(clean_name(comp), False, orig_key=tuple(comps[:depth + 1]))
        leaves[i] = node.add(clean_name(comps[-1]), True)
    for i in real:                      # the 260-character budget, file name first, then its folders deepest first
        leaf = leaves[i]
        over = base + leaf.u16() - PATH_MAX
        if over <= 0:
            continue
        for node in [leaf] + leaf.chain()[:-1][::-1]:
            low = MIN_FILE_NAME if node.is_file else MIN_DIR_NAME
            want = max(low, u16len(node.name) - over)
            if want < u16len(node.name):
                node.rename(want)
            over = base + leaf.u16() - PATH_MAX
            if over <= 0:
                break
        if over > 0:
            return Layout([None] * len(files), TOO_LONG.format(n=base - 1), [])
    for i in real:
        rel = leaves[i].rel()
        paths[i] = rel
        orig = os.path.join(*[str(c) for c in files[i].path]) if files[i].path else ""
        if rel != orig:
            note(NOTE_RENAMED.format(old=visible("/".join(str(c) for c in files[i].path)),
                                     new=rel.replace(os.sep, "/")))
    if changed > len(notes):
        notes.append(NOTE_MORE.format(n=changed - len(notes)))
    return Layout(paths, "", notes)


# ====================================================================== Zone.Identifier (「来自网络」)
ZONE_STREAM = "Zone.Identifier"
ZONE_TEXT = "[ZoneTransfer]\r\nZoneId=3\r\n"
# executables, scripts (web pages and SVG run them in a browser), certificates, archives and disk images (they unpack
# files that would lose the mark), Office documents
RISKY_EXTS = frozenset("""
exe com scr pif cpl msi msp mst msu msc msix msixbundle appx appxbundle appinstaller application appref-ms xbap gadget
dll ocx sys drv efi diagcab
bat cmd ps1 psm1 psd1 ps1xml psc1 vb vbs vbe js jse ws wsf wsh wsc sct hta jar jnlp py pyw pyc pyz pl rb sh bash lnk url
website scf reg inf cer crt der chm hlp mht mhtml htm html xht xhtml svg settingcontent-ms
zip rar 7z tar gz tgz bz2 tbz2 xz txz zst lz lzma lzh lha arj cab ace z iso img vhd vhdx wim dmg 001
doc docx docm dot dotx dotm rtf xls xlsx xlsm xlsb xlt xltx xltm xla xlam xll ppt pptx pptm pot potx potm pps ppsx ppsm
ppa ppam sldm sldx one onepkg pub vsd vsdx vsdm accdb accde mdb mde odt ods odp
""".split())


def is_risky(path) -> bool:
    """``path`` is a file type that gets the 「来自网络」 mark (``RISKY_EXTS``)."""
    name = os.path.basename(str(path or "")).lower()
    return "." in name and name.rsplit(".", 1)[1] in RISKY_EXTS


def long_path(path) -> str:
    """``path`` as an extended-length path (``\\\\?\\C:\\…``), for files deeper than 260 characters."""
    p = os.path.abspath(str(path))
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def mark_zone(path) -> bool:
    """Give a finished file the Zone.Identifier stream ZoneId=3 when it is a risky type (``is_risky``); True when it
    was written.  A volume without alternate data streams (FAT32 / exFAT) or any error: False, nothing else happens."""
    if os.name != "nt" or not is_risky(path) or not os.path.isfile(long_path(path)):
        return False                    # (opening the stream of a missing file would create the file)
    try:
        with open(long_path(path) + ":" + ZONE_STREAM, "w", encoding="ascii", newline="") as f:
            f.write(ZONE_TEXT)
        return True
    except OSError:
        return False


def read_zone(path) -> Optional[int]:
    """The ZoneId of ``path``'s Zone.Identifier stream, None when it has none (or it cannot be read)."""
    try:
        with open(long_path(path) + ":" + ZONE_STREAM, encoding="ascii", errors="replace") as f:
            text = f.read(4096)
    except OSError:
        return None
    m = re.search(r"^ZoneId=(\d+)\s*$", text, re.M)
    return int(m.group(1)) if m else None
