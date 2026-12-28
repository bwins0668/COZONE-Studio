"""B站 图文 (opus), v0.13: the parsers of the 图文 list / detail / page, the ``.og_opus.txt`` ledger with its backfill
position, and the daily backfill quota every B站 worker shares.  No network and no Qt here: bilibili_engine sends the
requests and queues the files.

Protocol (what the web pages use; the parsers are our own):

* the space's 图文 tab ``x/polymer/web-dynamic/v1/opus/feed/space?host_mid=<mid>&offset=<cursor>`` (WBI): 20 per page,
  newest first; ``items[].opus_id`` (a cover only, no date), ``has_more``, ``offset`` = the last id of the page.  The
  ids grow with time, so "newer than the newest one recorded" is a number comparison.  An UP主 without 图文: ``items``
  null (or left out) is an empty page like ``[]`` (not checked live; the recorded answer writes null fields out).
* one 图文 ``x/polymer/web-dynamic/v1/detail?id=<id>`` (opus style): ``item.modules.module_author`` (mid, name,
  pub_ts) and ``module_dynamic.major``: MAJOR_TYPE_OPUS (``opus.pics[]`` url / size in KB / live_url,
  ``summary.text``, ``title``), MAJOR_TYPE_DRAW (``draw.items[].src``, older answers), MAJOR_TYPE_ARCHIVE (a shared
  video), MAJOR_TYPE_BLOCKED (充电专属 / 仅粉丝可见), MAJOR_TYPE_NONE (a forwarded original that is gone);
  ``item.orig`` = the original of a forward.
* the page www.bilibili.com/opus/<id>: ``window.__INITIAL_STATE__.detail.modules`` = a list of ``module_type`` +
  ``module_*`` (author, title, the ``module_top`` album, ``module_content.paragraphs`` with text nodes and pics,
  ``module_blocked``): the whole text and every picture of a 专栏-style 图文.

``.og_opus.txt`` (in the UP主's folder, next to the videos; never ``.og_incomplete``), one line per 图文 and one
position line, the last line of an id wins:

* ``<id> <YYYYMMDD>_<id> i1.jpg i2.png v2_live.mp4`` - the files laid out (``i<n>`` = image n, ``v<n>_live`` = the
  motion part of image n; the file is ``<stem>_<name minus its letter>``).  Whether it is complete is decided from the
  files on disk; a file deleted to the recycle bin counts as there (``base.file_exists``).  No names: nothing to
  download (text only, a shared video, a forward).  v0.13 integration: ``i2.png>50`` - that file was over the size cap
  (单个文件大小上限) of 50 MB: done while a cap of at most 50 MB stays (a run without it fetches the file, as for a
  video); a last ``#<n>`` - n updates in a row ended with it incomplete (a picture that failed): given up at
  ``GIVE_UP_TRIES`` (a pasted link still downloads it).  Lines without them (every line G1 wrote) stay valid.  Only a
  failure that is the picture's own counts (the host said it is not there, an HTTP 4xx); a dropped connection, a
  refusal or a server error never does (the count stays).
* ``<id> <stem> login`` - 充电专属 / 仅粉丝可见: done for a run without the user's login, tried again by a run with one;
  ``<id> <stem> members`` - B站 said no to a run with the user's login too: done for every run.
* ``<id> ? <n>`` - its detail failed n times; tried again by id until ``GIVE_UP_TRIES`` (``? 0``: it failed in a run
  that could not tell whether B站 gives any detail at all - tried again, not counted).
* ``@ <cursor> <top> more|end <mid>`` - the backfill position of the UP主 ``mid``: older 图文 continue after
  ``cursor`` (``-``: from the top), everything from there up to ``top`` was handled, ``end``: the list's end was
  reached.  An UP主's first 图文 run records the top of his newest page at once (``cursor`` ``-``): what he posts later
  is new from then on.  One line per UP主 (v0.13 final review: two B站 accounts can share an author folder); a line
  without the mid (written before) is the folder's own account's.
* ``<id> <stem> ~`` - only the date of ``id`` is known (a run limited to a date range asked its detail, it lay outside
  the range): the next such run checks the date without a request; no record - the backfill still fetches it.

Every write of any ``.og_opus.txt`` (and every read) holds one lock file in the app folder (``LEDGER_LOCK``): two tasks
of the same UP主 - his works page and a pasted 图文 link of his - never lose each other's lines.

The quota (``%APPDATA%\\COZONE\\bili_opus_quota.json``, a lock file next to it): older 图文 (and retries) all B站
tasks together may fetch a day (``OG_BILI_OPUS_DAY``, default 150); one refusal of B站 stops it for the rest of the
day.  New 图文 never wait for it (the file only counts them: after many in a day each run asks fewer); it also keeps
the last 图文 whose detail answered, for the probe (``Quota.note``).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..core import durable
from .base import caption_exists, ext_from_url, file_exists, is_dry_run
from .common import day_str

ENV_SWITCH = "OG_BILI_OPUS"             # "0": no 图文 request at all
ENV_DAY = "OG_BILI_OPUS_DAY"            # older 图文 a day, all B站 tasks together
DAY_DEFAULT = 150
RUN_DEFAULT = 30                        # older 图文 per automatic update
LEDGER_FILE = ".og_opus.txt"
LEDGER_LOCK = "bili_opus_ledger.lock"   # (in the app folder: held around every .og_opus.txt read / write)
QUOTA_FILE = "bili_opus_quota.json"
GIVE_UP_TRIES = 3
LOGIN = "login"
MEMBERS = "members"                     # (refused to the user's login too)
DATED = "~"                             # ``<id> <stem> ~``: only its date is known (a date-range run asked it)

# kinds of a parsed 图文
PICS, TEXT, VIDEO, FORWARD, BLOCKED, GONE, ARTICLE, OTHER = (
    "pics", "text", "video", "forward", "blocked", "gone", "article", "other")

_STATE_MARK = "window.__INITIAL_STATE__="
_ID = re.compile(r"\d{1,25}")
_STEM = re.compile(r"\d{8}_\d{1,25}")
# a file of a record, ``>MB``: it was over a size cap of MB (see the module docstring)
_NAME = re.compile(r"(?:i\d{1,3}\.[A-Za-z0-9]{2,5}|v\d{1,3}_live\.mp4)(?:>[0-9]{1,6})?")
_TRIES = re.compile(r"#[0-9]{1,3}")     # the last token of a record: updates that left it incomplete
_COUNT = re.compile(r"[0-9]{1,6}")      # ``<id> ? <n>``
_BVID = re.compile(r"(BV[0-9A-Za-z]{10})")
_LINK = re.compile(r"(?:^|//)(?:(?:www|m)\.)?bilibili\.com/(?:opus|dynamic)/(\d{1,25})"
                   r"|(?:^|//)t\.bilibili\.com/(\d{1,25})")

clock = time.time                       # (tests set a fake clock)


class ParseError(ValueError):
    """An answer of B站 without the fields the parsers know (B站 changed): never a failure of the platform."""


@dataclass
class Pic:
    url: str
    live: str = ""
    size: int = 0                       # bytes (B站 tells KB), 0 = unknown


@dataclass
class Opus:
    id: str
    kind: str
    mid: str = ""
    author: str = ""
    ts: int = 0
    title: str = ""
    text: str = ""
    pics: list[Pic] = field(default_factory=list)
    bvid: str = ""                      # VIDEO: the shared video
    hint: str = ""                      # BLOCKED / GONE: B站's words
    orig: Optional["Opus"] = None       # FORWARD: the original
    dyn_type: str = ""

    @property
    def day(self) -> str:
        return day_str(self.ts)

    @property
    def stem(self) -> str:
        return f"{self.day}_{self.id}"


@dataclass
class FeedPage:
    ids: list[str]
    has_more: bool
    offset: str


# ---------------------------------------------------------------- links
def link_id(url: str) -> str:
    """The id of a single 图文 / 动态 link (www.bilibili.com/opus/<id>, t.bilibili.com/<id>,
    m.bilibili.com/opus|dynamic/<id>), '' for anything else."""
    m = _LINK.search(str(url or "").strip().lower())
    return (m.group(1) or m.group(2)) if m else ""


def switched_off() -> bool:
    """``OG_BILI_OPUS=0`` (diagnostics): no 图文 request at all, single 图文 links as in v0.12."""
    return os.environ.get(ENV_SWITCH, "").strip().lower() in ("0", "false", "no", "off")


def enabled(spec) -> bool:
    """A profile run downloads 图文: 「图片」 is checked and ``OG_BILI_OPUS`` is not off."""
    return not switched_off() and bool(getattr(getattr(spec, "options", None), "images", False))


# ---------------------------------------------------------------- parsers
def _int(v) -> int:
    """``v`` as a whole number, 0 for anything else - text, NaN, and (v0.13 light check) an infinite or too large one:
    a hand-edited ``QUOTA_FILE`` holding ``Infinity`` / ``1e999`` made every B站 task skip its 图文 for the day."""
    try:
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        return 0


def _url(u) -> str:
    s = str(u or "").strip()
    if s.startswith("//"):
        s = "https:" + s
    if s.startswith("http://"):
        s = "https://" + s[7:]
    return s if s.startswith("https://") else ""


def _pic(url, live=None, size=None) -> Optional[Pic]:
    u = _url(url)
    if not u:
        return None
    try:
        n = int(float(size) * 1024) if size not in (None, "") else 0
    except (TypeError, ValueError):
        n = 0
    return Pic(u, _url(live), max(0, n))


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _flat(modules) -> dict:
    """The page's module list (``[{module_type, module_author: {...}, module_top: None ...}]``) as one dict."""
    if isinstance(modules, dict):
        return modules
    out: dict = {}
    for m in modules if isinstance(modules, list) else ():
        for k, v in _dict(m).items():
            if k.startswith("module_") and k != "module_type" and v:
                out.setdefault(k, v)
    return out


def parse_feed(data) -> FeedPage:
    """``opus/feed/space`` data -> the 图文 ids of the page (newest first), ``has_more`` and the next cursor.  An UP主
    without any 图文: ``items`` null (an empty list as B站's servers often write it), or no ``items`` beside the feed's
    other fields (``has_more`` / ``offset``) - an empty page, exactly like ``[]``.  Not a feed (not an object, none of
    its fields, ``items`` of another type): ``ParseError``."""
    if not isinstance(data, dict):
        raise ParseError("图文列表没有 items")
    items = data.get("items")
    if items is None and any(k in data for k in ("items", "has_more", "offset")):
        items = []
    if not isinstance(items, list):
        raise ParseError("图文列表没有 items")
    ids = []
    for it in items:
        oid = str(_dict(it).get("opus_id") or "").strip()
        if _ID.fullmatch(oid) and oid not in ids:
            ids.append(oid)
    offset = str(data.get("offset") or (ids[-1] if ids else "")).strip()
    return FeedPage(ids, bool(data.get("has_more")) and bool(ids), offset if _ID.fullmatch(offset) else "")


def _blocked_hint(*parts) -> str:
    for p in parts:
        p = _dict(p)
        if p:
            return str(p.get("hint_message") or p.get("title") or "充电专属 / 仅粉丝可见").strip()
    return ""


def _item(item: dict, depth: int = 0) -> Opus:
    oid = str(item.get("id_str") or item.get("id") or "").strip()
    mods = _flat(item.get("modules"))
    au = _dict(mods.get("module_author"))
    dyn = _dict(mods.get("module_dynamic"))
    major = _dict(dyn.get("major"))
    mtype = str(major.get("type") or "")
    dtype = str(item.get("type") or "")
    op = Opus(id=oid, kind=TEXT, mid=str(au.get("mid") or "").strip(), author=str(au.get("name") or "").strip(),
              ts=_int(au.get("pub_ts")), dyn_type=dtype)
    desc = str(_dict(dyn.get("desc")).get("text") or "")
    if (dtype == "DYNAMIC_TYPE_FORWARD" or isinstance(item.get("orig"), dict)) and depth == 0:
        op.kind, op.text = FORWARD, desc
        orig = item.get("orig")
        op.orig = _item(orig, 1) if isinstance(orig, dict) else None
        return op
    hint = _blocked_hint(major.get("blocked"), mods.get("module_blocked"))
    if mtype == "MAJOR_TYPE_OPUS":
        o = _dict(major.get("opus"))
        op.pics = [p for p in (_pic(x.get("url"), x.get("live_url"), x.get("size")) for x in
                               (_dict(x) for x in o.get("pics") or ())) if p]
        op.title = str(o.get("title") or "")
        op.text = str(_dict(o.get("summary")).get("text") or desc)
    elif mtype == "MAJOR_TYPE_DRAW":
        d = _dict(major.get("draw"))
        op.pics = [p for p in (_pic(x.get("src"), None, x.get("size")) for x in
                               (_dict(x) for x in d.get("items") or ())) if p]
        op.text = desc
    elif mtype == "MAJOR_TYPE_ARCHIVE":
        a = _dict(major.get("archive"))
        m = _BVID.search(str(a.get("bvid") or "") + " " + str(a.get("jump_url") or ""))
        op.kind, op.bvid, op.title, op.text = VIDEO, (m.group(1) if m else ""), str(a.get("title") or ""), desc
        if not op.bvid:
            op.kind = OTHER
        return op
    elif mtype == "MAJOR_TYPE_NONE":
        op.kind, op.hint = GONE, str(_dict(major.get("none")).get("tips") or "原作已被删除")
        return op
    elif mtype == "MAJOR_TYPE_ARTICLE":
        a = _dict(major.get("article"))
        op.kind, op.title, op.text = ARTICLE, str(a.get("title") or ""), str(a.get("desc") or desc)
        return op
    elif mtype == "MAJOR_TYPE_BLOCKED" or (hint and not mtype):
        op.kind, op.hint = BLOCKED, hint
        return op
    elif mtype:
        op.kind, op.text = OTHER, desc
        return op
    else:
        op.text = desc
    if hint and not op.pics:
        op.kind, op.hint = BLOCKED, hint
    elif dtype == "DYNAMIC_TYPE_ARTICLE":
        op.kind = ARTICLE               # (a 专栏-style 图文: the page has every picture and the whole text)
    elif op.pics:
        op.kind = PICS
    return op


def parse_detail(data) -> Opus:
    """``web-dynamic/v1/detail`` data -> the 图文 (``orig`` for a forward)."""
    item = _dict(data).get("item")
    if not isinstance(item, dict) or not (item.get("id_str") or item.get("id")):
        raise ParseError("图文详情没有 item")
    return _item(item)


def page_state(html: str) -> Optional[dict]:
    """``window.__INITIAL_STATE__`` of a www.bilibili.com/opus/<id> page, None when the page has none."""
    text = html or ""
    i = text.find(_STATE_MARK)
    if i < 0:
        return None
    try:
        state, _ = json.JSONDecoder().raw_decode(text, i + len(_STATE_MARK))
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


def _words(nodes) -> str:
    out = []
    for n in nodes if isinstance(nodes, list) else ():
        n = _dict(n)
        w = _dict(n.get("word")).get("words")
        r = _dict(n.get("rich"))
        out.append(str(w if w is not None else (r.get("orig_text") or r.get("text") or "")))
    return "".join(out)


def parse_page(state) -> Opus:
    """The page's ``__INITIAL_STATE__`` -> the 图文 with every picture (the album on top, then the paragraphs) and its
    whole text."""
    d = _dict(_dict(state).get("detail"))
    mods = _flat(d.get("modules"))
    oid = str(d.get("id_str") or "").strip()
    if not oid or not mods:
        raise ParseError("图文页面没有 detail")
    au = _dict(mods.get("module_author"))
    op = Opus(id=oid, kind=TEXT, mid=str(au.get("mid") or "").strip(), author=str(au.get("name") or "").strip(),
              ts=_int(au.get("pub_ts")), title=str(_dict(mods.get("module_title")).get("text") or ""),
              dyn_type=str(d.get("type") or ""))
    raw = list(_dict(_dict(_dict(mods.get("module_top")).get("display")).get("album")).get("pics") or [])
    texts = []
    for para in _dict(mods.get("module_content")).get("paragraphs") or ():
        para = _dict(para)
        raw += list(_dict(para.get("pic")).get("pics") or [])
        t = _words(_dict(para.get("text")).get("nodes"))
        if t:
            texts.append(t)
    seen = set()
    for x in raw:
        p = _pic(_dict(x).get("url"), _dict(x).get("live_url"), _dict(x).get("size"))
        if p and p.url not in seen:
            seen.add(p.url)
            op.pics.append(p)
    op.text = "\n".join(texts)
    hint = _blocked_hint(mods.get("module_blocked"))
    if hint and not op.pics:
        op.kind, op.hint = BLOCKED, hint
    elif op.pics:
        op.kind = PICS
    return op


def file_names(op: Opus) -> list[tuple[str, str, Pic]]:
    """``(ledger name, file name, pic)`` of every file of a 图文 with pictures, in order: image n
    (``<stem>_<n>.<ext>``) and, for a live photo, its motion part (``<stem>_<n>_live.mp4``)."""
    out = []
    for n, p in enumerate(op.pics, 1):
        ext = ext_from_url(p.url, ".jpg")
        if ext in (".mp4", ".mov", ".m4a", ".mp3", ".webm"):
            ext = ".jpg"
        out.append((f"i{n}{ext}", f"{op.stem}_{n}{ext}", p))
        if p.live:
            out.append((f"v{n}_live.mp4", f"{op.stem}_{n}_live.mp4", p))
    return out


# ---------------------------------------------------------------- the ledger
def _split(names: list[str]) -> tuple[list[str], int]:
    """A record's file names and the updates that left it incomplete (its last token ``#n``, else 0)."""
    if names and _TRIES.fullmatch(names[-1]):
        return list(names[:-1]), int(names[-1][1:])
    return list(names), 0


@contextlib.contextmanager
def _ledger_lock():
    """``LEDGER_LOCK`` (app folder) held around a read or write of an ``.og_opus.txt``; a lock that cannot be had
    (10 s, or no app folder) never stops the read or write.  Not re-entrant: never nested."""
    lock = None
    try:
        from ..core.settings import app_dir

        lock = _Lock(Path(app_dir()) / LEDGER_LOCK, timeout=10.0)
        lock.__enter__()
    except Exception:  # noqa: BLE001
        lock = None
    try:
        yield
    finally:
        if lock is not None:
            lock.__exit__(None, None, None)


class Ledger:
    """``<folder>/.og_opus.txt`` (see the module docstring).  Nothing is written in a dry run (``dry``, or the worker's
    process-wide flag) or without the folder.  ``cursor`` / ``top`` / ``end``: the position of the UP主 ``mid`` (v0.13
    final review: one line per UP主 - two B站 accounts can share an author folder); a position line without a mid
    (written before) is his when ``legacy`` (the folder's own account), else nobody's.  A ledger without ``mid`` reads
    the folder's only position."""

    def __init__(self, folder, dry: bool = False, mid: str = "", legacy: bool = True):
        self.folder = Path(folder) if folder is not None else None
        self.dry = bool(dry)
        self.mid = str(mid or "") if _ID.fullmatch(str(mid or "")) else ""
        self.legacy = bool(legacy)
        self.entries: dict[str, tuple[str, list[str]]] = {}
        self.dated: dict[str, str] = {}                 # id -> stem: only its date is known (``date``)
        self.positions: dict[str, tuple[str, str, bool]] = {}      # mid ('' = a line without one) -> its position
        self.cursor = self.top = ""
        self.end = False
        if self.folder is not None:
            with _ledger_lock():                # (a rewrite of another task is never half seen)
                self._read()

    @property
    def path(self) -> Optional[Path]:
        return self.folder / LEDGER_FILE if self.folder is not None else None

    def _read(self) -> None:
        self.entries, self.dated, self.positions = {}, {}, {}
        try:
            text = self.path.read_text("utf-8", errors="replace") if self.path is not None else ""
        except OSError:
            text = ""
        for line in text.splitlines():
            parts = line.split()
            if len(parts) in (4, 5) and parts[0] == "@" and parts[3] in ("more", "end") \
                    and all(p == "-" or _ID.fullmatch(p) for p in parts[1:3]) \
                    and (len(parts) == 4 or _ID.fullmatch(parts[4])):
                cursor, top = ("" if p == "-" else p for p in parts[1:3])
                self.positions[parts[4] if len(parts) == 5 else ""] = (cursor, top, parts[3] == "end")
            elif len(parts) >= 2 and _ID.fullmatch(parts[0]):
                # strict shapes only: a hand-edited line can never point outside the folder
                oid, stem, names = parts[0], parts[1], parts[2:]
                if stem == "?" and len(names) == 1 and _COUNT.fullmatch(names[0]):
                    self.entries[oid] = (stem, names)
                elif _STEM.fullmatch(stem) and stem.endswith("_" + oid) and names == [DATED]:
                    self.dated[oid] = stem
                elif _STEM.fullmatch(stem) and stem.endswith("_" + oid) and (
                        names in ([LOGIN], [MEMBERS]) or all(_NAME.fullmatch(n) for n in _split(names)[0])):
                    self.entries[oid] = (stem, names)
        self.cursor, self.top, self.end = self._mine()

    def _key(self) -> str:
        """The position line this ledger writes: its mid's (none: the line without a mid, or the folder's only one)."""
        if self.mid:
            return self.mid
        return "" if ("" in self.positions or not self.positions) else next(iter(self.positions))

    def _mine(self) -> tuple[str, str, bool]:
        pos = self.positions
        if self.mid and self.mid not in pos:
            return pos[""] if (self.legacy and "" in pos) else ("", "", False)
        return pos.get(self._key(), ("", "", False))

    def _writable(self) -> bool:
        return self.path is not None and not (self.dry or is_dry_run()) and self.folder.is_dir()

    def _append(self, oid: str, stem: str, names: list[str]) -> None:
        if self.entries.get(oid) == (stem, names):
            return
        self.entries[oid] = (stem, list(names))
        if not self._writable():
            return
        try:
            with _ledger_lock(), open(self.path, "a", encoding="utf-8") as f:
                f.write(" ".join([oid, stem, *names]) + "\n")
        except OSError:
            pass

    def add(self, oid: str, stem: str, names: list[str]) -> None:
        """The files of ``oid`` were laid out (``names`` as in the module docstring; none: nothing to download).  How
        many updates left them incomplete before (``#n``) stays; what the size cap kept out is learned again
        (``tried``)."""
        if _ID.fullmatch(oid) and _STEM.fullmatch(stem) and all(_NAME.fullmatch(n) for n in names):
            old = self.entries.get(oid)
            tries = _split(old[1])[1] if names and old is not None and old[0] == stem else 0
            self._append(oid, stem, [n.partition(">")[0] for n in names] + ([f"#{tries}"] if tries else []))

    def hold(self, oid: str) -> None:
        """The detail of ``oid`` failed in a run that cannot tell yet whether B站 gives any detail at all: tried again
        by id like a failed one, nothing counted (``<id> ? 0``; a record it has stays as it is)."""
        if _ID.fullmatch(oid) and oid not in self.entries:
            self._append(oid, "?", ["0"])

    def date(self, oid: str, stem: str) -> None:
        """v0.13 final review: a run limited to a date range asked the detail of ``oid`` and it lies outside the range
        (nothing laid out): ``<id> <stem> ~``, so the next such run checks its date without a request.  No record - the
        backfill still fetches it (``complete`` / ``pending`` never see it)."""
        if oid in self.entries or self.dated.get(oid) == stem or not _ID.fullmatch(oid) \
                or not _STEM.fullmatch(stem) or not stem.endswith("_" + oid):
            return
        self.dated[oid] = stem
        if not self._writable():
            return
        try:
            with _ledger_lock(), open(self.path, "a", encoding="utf-8") as f:
                f.write(f"{oid} {stem} {DATED}\n")
        except OSError:
            pass

    def need_login(self, oid: str, stem: str, logged_in: bool = False) -> None:
        """充电专属 / 仅粉丝可见: ``login`` (a run with the user's login tries again), or ``members`` when this run had
        the login already (not asked again)."""
        if _ID.fullmatch(oid) and _STEM.fullmatch(stem):
            self._append(oid, stem, [MEMBERS if logged_in else LOGIN])

    def failed(self, oid: str) -> int:
        """The detail of ``oid`` failed once more: how often in a row now."""
        stem, names = self.entries.get(oid, ("", []))
        n = (int(names[0]) if stem == "?" and names else 0) + 1
        if _ID.fullmatch(oid):
            self._append(oid, "?", [str(n)])
        return n

    def complete(self, oid: str, images: bool = True, videos: bool = True, captions: bool = False,
                 logged_in: bool = False, cap: int = 0) -> bool:
        """Nothing of ``oid`` is left to fetch: every wanted file of its record is on disk (or deleted to the recycle
        bin, or over a size cap that the run's ``cap`` MB still keeps out), its caption too when captions are on; a
        图文 that needs a login: done for a run without one (one that B站 refused to the login too: done); a detail
        that kept failing, or files that ``GIVE_UP_TRIES`` updates in a row left incomplete: given up."""
        rec = self.entries.get(oid)
        if rec is None or self.folder is None:
            return False
        stem, names = rec
        if stem == "?":
            return int(names[0]) >= GIVE_UP_TRIES
        if names == [LOGIN]:
            return not logged_in
        if names == [MEMBERS]:
            return True
        files, tries = _split(names)
        return tries >= GIVE_UP_TRIES or self._files_done(stem, files, images, videos, captions, cap)

    def _files_done(self, stem: str, files: list[str], images: bool, videos: bool, captions: bool, cap) -> bool:
        wanted = 0
        for n in files:
            name, _, over = n.partition(">")
            if not ((name[0] == "i" and images) or (name[0] == "v" and videos)):
                continue
            wanted += 1
            if not file_exists(self.folder / f"{stem}_{name[1:]}") and not (over and 0 < int(cap or 0) <= int(over)):
                return False
        if captions and wanted and not caption_exists(self.folder / f"{stem}.txt"):
            return False
        return True

    def pending(self, images: bool = True, videos: bool = True, captions: bool = False,
                logged_in: bool = False, cap: int = 0) -> list[str]:
        """The recorded 图文 that are not complete (newest first): tried again by id."""
        ids = [oid for oid in self.entries if not self.complete(oid, images, videos, captions, logged_in, cap)]
        return sorted(ids, key=int, reverse=True)

    def tried(self, oid: str, capped=(), cap: int = 0, images: bool = True, videos: bool = True,
              captions: bool = False, count: bool = True) -> int:
        """The downloads of a run that laid ``oid`` out have ended (a task stopped by this machine, cancelled, paused
        or ended by the watchdog never gets here): ``capped`` (its ledger names) were skipped by the size cap of
        ``cap`` MB - recorded so.  Still incomplete: one more update left it so -> how many in a row now
        (``GIVE_UP_TRIES``: given up) - unless ``count`` is off (what failed was not the picture's fault: the count
        stays); complete: 0 (the count starts over)."""
        rec = self.entries.get(oid)
        if rec is None or rec[0] == "?" or rec[1] in ([LOGIN], [MEMBERS]) or self.folder is None:
            return 0
        stem, names = rec
        files, tries = _split(names)
        if int(cap or 0) > 0:
            files = [f"{n.partition('>')[0]}>{int(cap)}" if n.partition(">")[0] in capped else n for n in files]
        if self._files_done(stem, files, images, videos, captions, cap):
            self._append(oid, stem, files)
            return 0
        if not count:
            self._append(oid, stem, files + ([f"#{tries}"] if tries else []))
            return tries
        self._append(oid, stem, files + [f"#{min(tries + 1, 999)}"])
        return tries + 1

    def answered(self, skip=()) -> str:
        """The newest 图文 whose detail B站 gave before (any record but a failed detail; not one of ``skip``), '' when
        none: asked again, it tells whether B站 gives details at all."""
        return max((oid for oid, (stem, _) in self.entries.items() if stem != "?" and oid not in skip),
                   key=int, default="")

    def save_position(self, cursor: str, top: str, end: bool) -> None:
        """Rewrite the file with this UP主's position line (the entries and the other UP主's lines as they are on disk
        now, plus this run's)."""
        cursor, top = (str(x or "") for x in (cursor, top))
        if (cursor, top, bool(end)) == (self.cursor, self.top, self.end):
            return
        mine, dated = dict(self.entries), dict(self.dated)
        self.cursor, self.top, self.end = cursor, top, bool(end)
        keep = (self.cursor, self.top, self.end)
        if not self._writable():
            self.positions[self._key()] = keep
            return
        tmp = ""
        fd = -1
        fd_owned = False
        try:
            with _ledger_lock():
                self._read()                    # (what another task appended meanwhile stays)
                for oid, rec in mine.items():
                    self.entries.setdefault(oid, rec)
                for oid, stem in dated.items():
                    self.dated.setdefault(oid, stem)
                if self.mid and self.legacy:
                    self.positions.pop("", None)    # (the line without a mid was this account's: it gets the mid now)
                self.positions[self._key()] = keep
                self.cursor, self.top, self.end = keep
                lines = [" ".join([oid, stem, *names]) for oid, (stem, names) in self.entries.items()]
                lines += [f"{oid} {stem} {DATED}" for oid, stem in self.dated.items() if oid not in self.entries]
                lines += [f"@ {c or '-'} {t or '-'} {'end' if e else 'more'}" + (f" {m}" if m else "")
                          for m, (c, t, e) in self.positions.items()]
                fd, tmp = tempfile.mkstemp(prefix=".og_opus_", suffix=".tmp", dir=str(self.folder))
                fd_owned = True
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    fd_owned = False
                    f.write("\n".join(lines) + "\n")
                    f.flush()
                    durable._sync(f.fileno())
                durable._replace(tmp, self.path, durable.GUI_RETRIES, durable.GUI_MAX_WAIT)
                tmp = ""
        except OSError:
            pass
        finally:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


# ---------------------------------------------------------------- the daily quota
def day_limit() -> int:
    try:
        return max(0, int(os.environ.get(ENV_DAY, "").strip()))
    except ValueError:
        return DAY_DEFAULT


class _Lock:
    """An exclusive lock on ``path`` between processes (released when the process ends, whatever happens)."""

    def __init__(self, path: Path, timeout: float = 10.0):
        self.path, self.timeout, self.f = path, timeout, None

    def __enter__(self):
        self.f = open(self.path, "a+b")
        end = time.monotonic() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    self.f.seek(0)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() > end:
                    self.f.close()
                    self.f = None
                    raise
                time.sleep(0.02)

    def __exit__(self, *a):
        if self.f is None:
            return False
        try:
            if os.name == "nt":
                import msvcrt

                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.f.close()
            self.f = None
        return False


class Quota:
    """The older 图文 every B站 task together may still fetch today (``QUOTA_FILE`` in ``folder``, default the app
    folder): ``take`` one, ``stop`` after a refusal.  The day is Asia/Shanghai's.  Anything that cannot be read is a
    fresh day; a file that cannot be written refuses nothing.  v0.13 regression check: the same file counts the new
    图文 every B站 task asked today (``count_new``: never limited by the quota, only bounded per run - see
    bilibili_engine ``NEW_DAY``) and keeps the last 图文 whose detail B站 gave any task (``note`` / ``answered``,
    kept across days: the probe of an UP主 none of whose own 图文 answers asks it)."""

    def __init__(self, folder=None, limit: Optional[int] = None):
        if folder is None:
            from ..core.settings import app_dir

            folder = app_dir()
        self.dir = Path(folder)
        self.limit = day_limit() if limit is None else max(0, int(limit))

    @property
    def path(self) -> Path:
        return self.dir / QUOTA_FILE

    def _load(self, today: str) -> dict:
        try:
            st = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            st = {}
        st = st if isinstance(st, dict) else {}
        ans = str(st.get("answered") or "")
        keep = {"answered": ans} if _ID.fullmatch(ans) else {}      # (kept across days)
        if st.get("day") != today:
            return {"day": today, "used": 0, "stopped": False, **keep}
        out = {"day": today, "used": max(0, _int(st.get("used"))), "stopped": bool(st.get("stopped")), **keep}
        if _int(st.get("new")) > 0:
            out["new"] = _int(st.get("new"))
        return out

    def _save(self, st: dict) -> None:
        fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.path.parent))
        fd_owned = True
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                fd_owned = False
                f.write(json.dumps(st))
                f.flush()
                durable._sync(f.fileno())
            durable._replace(tmp, self.path, durable.GUI_RETRIES, durable.GUI_MAX_WAIT)
            tmp = ""
        finally:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _update(self, fn) -> dict:
        today = day_str(clock())
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with _Lock(self.dir / (QUOTA_FILE + ".lock")):
                st = self._load(today)
                new = fn(dict(st))
                if new is not None and new != st:
                    self._save(new)
                return new if new is not None else st
        except OSError:
            st = {"day": today, "used": 0, "stopped": False}
            new = fn(dict(st))
            return new if new is not None else st

    def take(self) -> bool:
        """One more older 图文 today?  False when the day's quota is used up or a refusal stopped it."""
        got = []

        def fn(st):
            if st["stopped"] or st["used"] >= self.limit:
                return None
            got.append(True)
            st["used"] += 1
            return st
        self._update(fn)
        return bool(got)

    def stop(self) -> None:
        """B站 refused a 图文 request: no older 图文 for the rest of the day."""
        def fn(st):
            st["stopped"] = True
            return st
        self._update(fn)

    def count_new(self) -> int:
        """One more new 图文 asked today (any B站 task): how many now."""
        def fn(st):
            st["new"] = _int(st.get("new")) + 1
            return st
        return _int(self._update(fn).get("new"))

    def new_today(self) -> int:
        """The new 图文 every B站 task together asked today."""
        return _int(self._update(lambda st: None).get("new"))

    def note(self, oid: str) -> None:
        """B站 gave the detail of ``oid`` (any task): the probe's target outside an UP主 whose own 图文 all fail."""
        oid = str(oid or "")
        if _ID.fullmatch(oid):
            self._update(lambda st: None if st.get("answered") == oid else {**st, "answered": oid})

    def answered(self) -> str:
        """The last 图文 whose detail B站 gave any task ('' when none yet)."""
        return str(self._update(lambda st: None).get("answered") or "")

    def status(self) -> dict:
        """``{"day", "used", "stopped"}`` of today."""
        st = self._update(lambda st: None)
        return {k: st[k] for k in ("day", "used", "stopped")}
