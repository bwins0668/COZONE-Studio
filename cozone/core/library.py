"""Local index of everything downloaded (%APPDATA%\\COZONE\\library.db, SQLite).

The downloads on disk are laid out as ``<root>\\<platform>\\<author>\\<date>_<work id>_<n>.<ext>``
with an optional ``<date>_<work id>.txt`` (or ``<same stem>.txt``) caption written by
``engines.base.write_caption``.  ``Library.add_file`` derives platform / author / work id / date
from that layout, reads the sibling caption and stores one ``items`` row per post plus one
``files`` row per media file.  Full-text search uses an FTS5 *trigram* table (substring search,
works for Chinese and for ids) when this SQLite has it, otherwise plain ``LIKE``.

v0.8 (schema ``user_version`` 3): ``items.favorite`` (0 / 1) and a ``tags(item_id, tag COLLATE NOCASE)``
table (``ON DELETE CASCADE``: tags leave with their post) - ``set_favorite`` / ``add_tags`` / ``remove_tags`` /
``tags_of`` / ``all_tags`` and ``search(favorite=, tag=)`` (``#标签`` in the text works too); plus the bulk
helpers the 回收站 / 导出 operations of the dialog use (``item_ids`` / ``files_of_items`` / ``items_usage`` /
``forget_files``).  This module never deletes or copies files itself (see ``core.trash``).

v0.9 (schema ``user_version`` 4): 「新内容」 - ``items.is_new`` (0 / 1) with a partial index for the 新内容 filter
and ``items.new_src`` (the ``subscriptions.sub_key`` of the subscription whose update brought the post, for the
per-subscription unseen counts).  Only the caller decides what is new: ``add_file(new=True, src=...)`` /
``AsyncIndexer.push(new=True, ...)`` (the main window does it for files a subscription *automatic* update
downloaded); a rescan never marks anything.  ``mark_seen`` / ``mark_all_seen`` / ``count_new`` / ``new_counts``
and ``search(new=True)``.  Rows that existed before the upgrade stay not-new.

v0.11 (no schema change, two more indexes created on open): ``search(sort=...)`` - 发布时间 (default) / 下载时间
(``added_at``) / 大小 / 作者, each with keyset paging (``page_after(row, sort)`` gives the ``after`` of the next
page); filters ``src`` (``new_src``: the posts a subscription's automatic update brought, seen or not) and
``added_since`` (最近下载); ``subscription_sources`` (the 来自订阅 list), ``duplicate_groups`` (the same work in
several folders) and ``folders``.

v0.12 (no schema change) - 收藏 survive a moved folder:
* ``move_folders([(old, new)])`` rewrites the stored paths of whole folders in one transaction (a renamed author
  folder, a moved download directory; ``core.relocate`` decides what moves) and ``backup()`` copies the index first.
* 重建索引: a post whose files are all gone hands its ★ / 标签 / 「新」 / ``new_src`` / ``added_at`` to its moved copy
  - the one other post with the same platform + work id + date that still has files (Instagram / Threads: also a
  shared file name) - before it leaves the index; never between two posts that both still have files.  A cancelled
  scan drops nothing.
* ``AsyncIndexer.pause()`` / ``resume()`` (the download directory is being rewritten).

v0.27 (user_version 5, unchanged tables): audio, subtitle and document files have
explicit kinds. Existing file rows are reclassified once by their saved extension;
item identity, favorites, tags, paths and payload files are retained.

v0.13 (no schema change) - 收藏不怕丢 (``core.userdata``): ``user_data()`` (every post with a ★, a tag or 「新」,
with its file names and 下载时间), ``apply_user_data()`` (an import: only adds), ``quick_check()``;
``duplicate_groups(names=True)`` keeps each copy's file names (「重复作品」: does the copy in use have every file).

Only the GUI process writes the index (see ``AsyncIndexer`` / ``MainWindow``); workers never touch
it, so there is no cross-process contention.  Inside the process every thread gets its own
connection (WAL mode, ``timeout=``) and writes are serialised with a lock.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import queue
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional
import weakref

from . import db_pool_tuning
from . import durable
from . import settings
from .cleanup import PART_SUFFIXES, is_part_file
from .models import BT_FOLDER
from .library_scopes import (
    LibraryMember as LibraryMember, LibraryOrganizeReceipt as LibraryOrganizeReceipt,
    LibraryScope as LibraryScope, LibraryScopeCancelled as LibraryScopeCancelled,
    LibraryScopeChanged as LibraryScopeChanged, LibraryScopeError as LibraryScopeError,
    LibraryScopeUnsupported as LibraryScopeUnsupported,
    capture_scope as _capture_scope, database_file_identity,
    organize_scope as _organize_scope, scope_files as _scope_files,
)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif", ".bmp", ".avif", ".tif", ".tiff"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".flv", ".ts", ".avi", ".wmv", ".3gp"}
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".oga", ".opus", ".weba",
              ".aif", ".aiff", ".wma", ".amr", ".ac3", ".mka", ".alac"}
# Match the final marker written by media_options without importing task models.
# An unmarked container keeps its established library classification.
_AUDIO_CONTAINER_SUFFIXES = tuple(".og-audio" + ext for ext in sorted(
    VIDEO_EXTS | {".ogv", ".ogm", ".mpeg", ".mpg"}))
SUBTITLE_EXTS = {".vtt", ".srt", ".ass", ".ssa", ".ttml", ".dfxp", ".lrc", ".sub", ".sbv"}
DOCUMENT_EXTS = {".pdf", ".epub", ".rtf", ".odt", ".ods", ".odp", ".doc", ".docx", ".xls", ".xlsx",
                 ".ppt", ".pptx", ".md", ".markdown", ".rst", ".fb2", ".djvu", ".djv"}
FILE_KINDS = ("image", "video", "audio", "subtitle", "document", "other")
KIND_LABELS = {"image": "图片", "video": "视频", "audio": "音频", "subtitle": "字幕",
               "document": "文档", "other": "其他"}
# Plain .txt remains the existing caption protocol. Configuration and diagnostic
# files are not newly discovered library assets just because they contain text.
_NON_MEDIA_SUFFIXES = (".log", ".ini", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".cache")
# never indexed: the temp / resume files of ``cleanup.PART_SUFFIXES`` (one table for indexing AND cleaning,
# audit C4: .part / .part.json / DASH halves .fv.m4v .fa.m4a / .temp / .tmp / .ytdl / .part-FragN), markers,
# sidecar json and the caption ``.txt`` themselves
_SKIP_SUFFIXES = (*PART_SUFFIXES, ".json", ".og_done.txt", ".txt.tmp")
DONE_MARKER = ".og_done.txt"
SCHEMA_VERSION = 5         # PRAGMA user_version; v5 reclassifies data only, without changing table shape
CAPTION_KEYS = {"平台": "platform", "作者": "author", "发布时间": "date", "链接": "url", "标题": "title"}
MIN_FTS_QUERY = 3          # trigram FTS needs at least 3 characters; shorter terms fall back to LIKE
_BATCH = 200               # files per transaction while scanning
_CHUNK = 500               # ids per ``IN (...)`` (SQLite's default variable limit is far above, this keeps statements small)
TAG_MAX_LEN = 32           # characters per tag (longer input is cut)
_TAG_SPLIT = re.compile(r"[,，、;；\n\r\t]+")
ADDED_AT_SLACK = 0.05      # (v0.13 final review) the user-data file keeps 下载时间 to 0.1 s: closer is the same time


def site_domain(folder: str) -> str:
    """Read the site component of a sites/<domain>/<author> folder, without changing stored identity."""
    parts = str(folder or "").replace("\\", "/").rstrip("/").split("/")
    for i in range(len(parts) - 3, -1, -1):
        if parts[i].lower() == "sites":
            return parts[i + 1].lower()
    return ""


def author_label(row: dict) -> str:
    author = row.get("author") or ""
    site = site_domain(row.get("folder", "")) if row.get("platform") == "sites" else ""
    return f"{author}（{site}）" if site else author


def split_author_filter(author: str) -> tuple[str, str]:
    # The separator cannot occur in a Windows author folder name. Existing raw author keys stay valid.
    if "\x1f" in author:
        return tuple(author.split("\x1f", 1))
    return "", author


def platform_filter(platform: Optional[str]) -> tuple[list[str], list]:
    if not platform:
        return [], []
    if platform.startswith("sites:"):
        return ["i.platform = 'sites'", "og_site(i.folder) = ?"], [platform[6:].lower()]
    return ["i.platform = ?"], [platform]


def normalize_tags(tags: str | Iterable[str]) -> list[str]:
    """User input -> clean tag list.  A string is split on commas (``,`` ``，`` ``、`` ``;``); every tag is
    stripped, loses leading ``#``, inner whitespace is collapsed, cut to ``TAG_MAX_LEN``; empty ones are
    dropped and duplicates (case-insensitive, the stored column is ``COLLATE NOCASE``) removed, first wins."""
    if isinstance(tags, str):
        parts = _TAG_SPLIT.split(tags)
    else:
        parts = [p for t in tags for p in _TAG_SPLIT.split(str(t))]
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        t = " ".join(p.strip().lstrip("#＃").split())[:TAG_MAX_LEN].strip()
        if t and t.casefold() not in seen:
            seen.add(t.casefold())
            out.append(t)
    return out


def _chunks(seq: list, n: int = _CHUNK) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _norm(path) -> str:
    """A folder as ``scan``'s ``skip`` compares it (case-insensitive on Windows)."""
    return os.path.normcase(os.path.normpath(str(path)))


def library_file() -> Path:
    """``%APPDATA%\\COZONE\\library.db`` (through the settings app-dir helper, so test redirects apply)."""
    return settings.app_dir() / "library.db"


def kind_of(path: str | os.PathLike) -> str:
    if str(path).lower().endswith(_AUDIO_CONTAINER_SUFFIXES):
        return "audio"
    ext = os.path.splitext(str(path))[1].lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in SUBTITLE_EXTS:
        return "subtitle"
    if ext in DOCUMENT_EXTS:
        return "document"
    return "other"


def is_indexable(path: str | os.PathLike) -> bool:
    """Media files only: no temp / resume / marker files and no caption ``.txt``."""
    name = os.path.basename(str(path))
    if not name or name.startswith("."):
        return False
    low = name.lower()
    if low.endswith((*_SKIP_SUFFIXES, *_NON_MEDIA_SUFFIXES)) or low.endswith(".txt") or is_part_file(low):
        return False
    return "." in name


def parse_stem(stem: str) -> tuple[str, str]:
    """``'20240101_ABC123_2'`` -> ``('20240101', 'ABC123')``; a stem without a leading date gives ``('', stem)``.

    Weibo ``..._rt_1`` / live ``_live`` suffixes and Bilibili ``date_bvid_title`` all keep the id in slot 2.
    """
    parts = stem.split("_")
    if len(parts) >= 2 and len(parts[0]) == 8 and parts[0].isdigit():
        return parts[0], parts[1] or stem
    if len(parts) >= 1 and parts[0]:
        if len(parts[0]) == 8 and parts[0].isdigit():      # bare date
            return parts[0], stem
        return "", parts[0]
    return "", stem


def parse_caption(text: str) -> dict:
    """Parse a ``write_caption`` sidecar: header lines ``key: value`` up to the first blank line, then the text.

    Returns ``{"platform", "author", "date" ('YYYYMMDD'), "url", "title", "text", "caption"}`` where ``caption``
    is title + text (what gets indexed).  Unknown header keys (``extra``) are appended to the caption so they
    stay searchable (e.g. 微博 ``转发自``).
    """
    out = {"platform": "", "author": "", "date": "", "url": "", "title": "", "text": ""}
    extra: list[str] = []
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines) and lines[i].strip():
        line = lines[i]
        if ": " in line or line.endswith(":"):
            k, _, v = line.partition(":")
            k, v = k.strip(), v.strip()
            key = CAPTION_KEYS.get(k)
            if key:
                out[key] = v
            else:
                extra.append(f"{k}: {v}")
        else:
            break                      # not a header line after all: the body starts here
        i += 1
    body = "\n".join(lines[i:]).strip()
    out["text"] = body
    d = out["date"].replace("-", "")
    out["date"] = d if len(d) == 8 and d.isdigit() else ""
    cap = "\n".join(p for p in (out["title"], body, "\n".join(extra)) if p).strip()
    out["caption"] = cap
    return out


def caption_candidates(path: Path) -> list[Path]:
    """Where the caption for a media file may live: ``<stem>.txt`` and ``<date>_<id>.txt``."""
    stem = path.stem
    cands = [path.with_name(stem + ".txt")]
    date, wid = parse_stem(stem)
    post = f"{date}_{wid}" if date else wid
    if post and post != stem:
        cands.append(path.with_name(post + ".txt"))
    return cands


def read_caption(path: Path) -> Optional[dict]:
    """The parsed caption next to ``path`` (a media file), or None."""
    for c in caption_candidates(path):
        try:
            if c.is_file():
                return parse_caption(c.read_text("utf-8", errors="replace"))
        except OSError:
            continue
    return None


def derive_meta(path: str | os.PathLike, root: Optional[str | os.PathLike] = None) -> dict:
    """platform / author / work_id / date / folder from ``<...>\\<platform>\\<author>\\<stem>.<ext>``.

    ``root`` (the download dir) is optional: when given and the file is below it, the platform is
    the first path component under the root; otherwise the grandparent folder name is used.
    """
    p = Path(path)
    folder = p.parent
    author = folder.name
    platform = folder.parent.name
    if root is not None:
        try:
            rel = p.resolve().relative_to(Path(root).resolve())
            parts = rel.parts
            if len(parts) >= 3:
                platform, author = parts[0], parts[-2]
            elif len(parts) == 2:
                platform, author = parts[0], ""
        except (ValueError, OSError):
            pass
    date, wid = parse_stem(p.stem)
    return {"platform": platform.lower() if platform.isascii() else platform, "author": author,
            "work_id": wid, "date": date, "folder": str(folder)}


def root_has_files(root: str | os.PathLike, depth: int = 3) -> bool:
    """True when at least one indexable file exists below ``root`` (cheap: stops at the first).  v0.14: not counting
    ``root\\bt`` (BT downloads are never indexed)."""
    def walk(d: Path, lvl: int) -> bool:
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_file() and is_indexable(e.name):
                            return True
                        if lvl == depth and e.name.lower() == BT_FOLDER:
                            continue
                        if e.is_dir() and lvl > 0 and walk(Path(e.path), lvl - 1):
                            return True
                    except OSError:
                        continue
        except OSError:
            return False
        return False

    try:
        return Path(root).is_dir() and walk(Path(root), depth)
    except OSError:
        return False


# ======================================================================= schema
_SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
    id        INTEGER PRIMARY KEY,
    platform  TEXT NOT NULL,
    author    TEXT NOT NULL DEFAULT '',
    work_id   TEXT NOT NULL DEFAULT '',
    date      TEXT NOT NULL DEFAULT '',
    url       TEXT NOT NULL DEFAULT '',
    caption   TEXT NOT NULL DEFAULT '',
    folder    TEXT NOT NULL,
    added_at  REAL NOT NULL,
    favorite  INTEGER NOT NULL DEFAULT 0,
    is_new    INTEGER NOT NULL DEFAULT 0,
    new_src   TEXT NOT NULL DEFAULT '',
    UNIQUE(platform, work_id, folder)
);
CREATE TABLE IF NOT EXISTS tags(
    item_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    tag      TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY(item_id, tag)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag, item_id);
CREATE TABLE IF NOT EXISTS files(
    id       INTEGER PRIMARY KEY,
    item_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    path     TEXT NOT NULL UNIQUE,
    size     INTEGER NOT NULL DEFAULT 0,
    ext      TEXT NOT NULL DEFAULT '',
    kind     TEXT NOT NULL DEFAULT 'other',
    mtime    REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_files_item ON files(item_id);
CREATE INDEX IF NOT EXISTS idx_items_date ON items(date DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_items_plat_author ON items(platform, author);
CREATE INDEX IF NOT EXISTS idx_items_plat_date ON items(platform, date DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_items_author_date ON items(author, date DESC, id DESC);
"""
# v0.7: the two composite indexes make "one platform" / "one author" pages a straight index walk
# (CREATE INDEX IF NOT EXISTS on an existing v0.6 database is that part of the migration).
# v0.7.1 (user_version 2): rows of temp files that older versions indexed are dropped once (``_migrate``).
# v0.8 (user_version 3): ``items.favorite`` (ALTER TABLE on older databases) + its partial index, the ``tags``
# table (created above for every database), and the FTS update trigger narrowed to the indexed columns so
# starring a post does not rewrite its full-text row.
# v0.9 (user_version 4): ``items.is_new`` / ``items.new_src`` (ALTER TABLE on older databases, default "not new")
# + the partial index ``idx_items_new`` (the 新内容 list and its count walk only the new posts).

USAGE_GROUPS = ("platform", "author", "kind")

_FTS_AU = """
CREATE TRIGGER items_au AFTER UPDATE OF caption, author, work_id, url ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, caption, author, work_id, url)
    VALUES ('delete', old.id, old.caption, old.author, old.work_id, old.url);
    INSERT INTO items_fts(rowid, caption, author, work_id, url)
    VALUES (new.id, new.caption, new.author, new.work_id, new.url);
END;
"""

_FTS = """
CREATE VIRTUAL TABLE items_fts USING fts5(
    caption, author, work_id, url,
    content='items', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, caption, author, work_id, url)
    VALUES (new.id, new.caption, new.author, new.work_id, new.url);
END;
CREATE TRIGGER items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, caption, author, work_id, url)
    VALUES ('delete', old.id, old.caption, old.author, old.work_id, old.url);
END;
""" + _FTS_AU

_FAV_INDEX = "CREATE INDEX IF NOT EXISTS idx_items_fav ON items(date DESC, id DESC) WHERE favorite = 1"
_NEW_INDEX = "CREATE INDEX IF NOT EXISTS idx_items_new ON items(date DESC, id DESC) WHERE is_new = 1"
_TAGS_COL = "(SELECT GROUP_CONCAT(t.tag, ',') FROM tags t WHERE t.item_id = i.id) AS tags"
# v0.11: 下载时间 order, the 来自订阅 filter and the 大小 order's per-post byte sums (a covering index: the
# aggregate never reads the wide files rows) - created on open, see Library._ensure_indexes
_ADDED_INDEX = "CREATE INDEX IF NOT EXISTS idx_items_added ON items(added_at DESC, id DESC)"
_SRC_INDEX = "CREATE INDEX IF NOT EXISTS idx_items_src ON items(new_src, date DESC, id DESC)"
_SIZE_INDEX = "CREATE INDEX IF NOT EXISTS idx_files_item_kind_size ON files(item_id, kind, size)"

# v0.11 sort orders of search(): key -> ORDER BY of the inner page query (alias i; "size" sorts by s.bytes)
SORT_DATE, SORT_ADDED, SORT_SIZE, SORT_AUTHOR = "date", "added", "size", "author"
SORTS = (SORT_DATE, SORT_ADDED, SORT_SIZE, SORT_AUTHOR)
_ORDER = {SORT_DATE: "i.date DESC, i.id DESC", SORT_ADDED: "i.added_at DESC, i.id DESC",
          SORT_SIZE: "s.bytes DESC, i.id DESC", SORT_AUTHOR: "i.author, i.date DESC, i.id DESC"}
_OUTER_ORDER = dict(_ORDER, **{SORT_SIZE: "i.sort_bytes DESC, i.id DESC"})


def page_after(row: dict, sort: Optional[str] = None) -> tuple:
    """The ``after`` key of the page that follows ``row`` (a :meth:`Library.search` row) for ``sort``."""
    sort = sort if sort in SORTS else SORT_DATE
    rid = int(row["id"])
    if sort == SORT_ADDED:
        return (float(row.get("added_at") or 0.0), rid)
    if sort == SORT_SIZE:
        return (int(row.get("size") or 0), rid)
    if sort == SORT_AUTHOR:
        return (str(row.get("author") or ""), str(row.get("date") or ""), rid)
    return (str(row.get("date") or ""), rid)


# 重复作品: platforms whose work ids (shortcodes) may contain "_" - parse_stem keeps the part before it only
_SPLIT_ID_PLATFORMS = ("instagram", "threads")


def _moved_to(folder: str, by_old: dict[str, str]) -> Optional[str]:
    """Where ``folder`` lives after the moves ``{old: new}`` (the nearest moved folder above it, or itself); None when
    none of them contains it."""
    p = folder
    while p:
        new = by_old.get(p)
        if new is not None:
            return new + folder[len(p):]
        head = p.rpartition(os.sep)[0]
        if head == p:
            break
        p = head
    return None


def _one_per_folder(copies: list[dict]) -> list[dict]:
    """(v0.13 final integration) Copies whose folders differ only in case (an index written before
    ``Library._item_row``: ``x\\photob`` and ``x\\PhotoB``) are one folder on Windows, the same files: one copy - the
    one with the most file rows, holding the file names of both - never two that 「移到回收站」 could bin one of."""
    by: dict[str, dict] = {}
    for d in copies:
        k = os.path.normcase(os.path.normpath(str(d.get("folder") or "")))
        have = by.get(k)
        if have is None:
            by[k] = d
            continue
        keep, other = (have, d) if (int(have["n_files"]), -int(have["id"])) >= (int(d["n_files"]), -int(d["id"])) \
            else (d, have)
        keep["names"] = set(keep.get("names") or ()) | set(other.get("names") or ())
        keep["n_files"] = max(int(keep["n_files"]), len(keep["names"]))
        keep["size"] = max(int(keep["size"] or 0), int(other["size"] or 0))
        by[k] = keep
    return list(by.values())


def _linked_by_names(copies: list[dict]) -> list[list[dict]]:
    """Split ``copies`` (each with a ``names`` set) into groups linked by an identical file name."""
    parent = list(range(len(copies)))

    def root(k: int) -> int:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    owner: dict[str, int] = {}
    for k, c in enumerate(copies):
        for n in c.get("names") or ():
            j = owner.setdefault(n, k)
            if j != k:
                parent[root(k)] = root(j)
    linked: dict[int, list[dict]] = {}
    for k, c in enumerate(copies):
        linked.setdefault(root(k), []).append(c)
    return list(linked.values())


class _ThreadConnSentinel:
    """Weakref-able per-thread TLS marker destroyed deterministically on OS/QThread exit."""


class Library:
    """SQLite index of downloaded posts and files; safe to use from several threads."""

    def __init__(self, path: str | os.PathLike | None = None, fts: Optional[bool] = None, timeout: float = 10.0):
        self.path = str(path) if path is not None else str(library_file())
        self.timeout = timeout
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._connections: set[sqlite3.Connection] = set()
        self._thread_conns: dict[
            int,
            tuple[weakref.ReferenceType[threading.Thread], sqlite3.Connection, threading.RLock],
        ] = {}
        self._thread_sentinels: dict[int, weakref.ReferenceType[_ThreadConnSentinel]] = {}
        self._conn_gen = 0
        self._wlock = threading.RLock()
        self.revision = 0            # bumped on every write; the GUI polls it to refresh
        self.fts = False
        self.has_favorite = True     # False only when the v3 migration could not add the column (read-only db)
        self.has_new = True          # False only when the v4 migration could not add is_new / new_src
        self._cache: dict[tuple, tuple[int, object]] = {}   # summary queries, keyed by revision (see _cached)
        self._scope_owner = object()       # selections are owned by this Library instance, never only by row ids
        try:
            self._init_schema(fts)
            self._scope_file_id = database_file_identity(self.path)
        except BaseException:
            self.close_all()                 # (v0.13: no connection left open on a file that is no index, see _conn)
            raise

    def _cached(self, key: tuple, compute: Callable[[], object]):
        """Memoise a summary query (stats / platforms / authors / total_bytes) until the next write.

        The dialog re-runs these on every keystroke; at 50k posts they cost ~45 ms per round trip,
        which is most of the per-keystroke budget.  Only this process writes the index, so the
        in-process ``revision`` is a sound cache key.  The lock-free read is fine: a stale entry is at
        worst recomputed once more."""
        rev = self.revision
        hit = self._cache.get(key)
        if hit is not None and hit[0] == rev:
            return hit[1]
        val = compute()
        self._cache[key] = (rev, val)
        if len(self._cache) > 64:
            self._cache = {k: v for k, v in self._cache.items() if v[0] == rev}
        return val

    def _item_cols(self) -> str:
        fav = "i.favorite" if self.has_favorite else "0 AS favorite"
        new = "i.is_new" if self.has_new else "0 AS is_new"
        return ("i.id, i.platform, i.author, i.work_id, i.date, i.url, i.caption, i.folder, i.added_at, "
                f"{fav}, {new}, {_TAGS_COL}")

    # ------------------------------------------------------------------ connections
    def _ensure_thread_lock(self) -> threading.RLock:
        lock = getattr(self._local, "conn_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._local.conn_lock = lock
        return lock

    def _is_thread_entry_dead(
        self,
        cid: int,
        t_ref: weakref.ReferenceType[threading.Thread],
    ) -> bool:
        s_ref = self._thread_sentinels.get(cid)
        if s_ref is not None and s_ref() is None:
            return True
        t = t_ref()
        if t is None:
            return True
        dummy_cls = getattr(threading, "_DummyThread", None)
        if dummy_cls is not None and isinstance(t, dummy_cls):
            return False
        return not t.is_alive()

    def _reap_dead_connections(self, *, truncate_if_empty: bool = False) -> int:
        dead: list[tuple[sqlite3.Connection, threading.RLock]] = []
        is_empty = False
        with self._conn_lock:
            if not self._thread_conns:
                return 0
            for cid, (t_ref, conn, conn_lock) in list(self._thread_conns.items()):
                if self._is_thread_entry_dead(cid, t_ref):
                    self._thread_conns.pop(cid, None)
                    self._thread_sentinels.pop(cid, None)
                    self._connections.discard(conn)
                    dead.append((conn, conn_lock))
            is_empty = not self._connections
        if not dead:
            return 0
        last_idx = len(dead) - 1
        for idx, (dead_c, dead_lock) in enumerate(dead):
            do_trunc = bool(truncate_if_empty and is_empty and idx == last_idx and self.path != ":memory:")
            acquired = db_pool_tuning._acquire_optional_lock(dead_lock, 0.5)
            try:
                db_pool_tuning.close_connection_safely(dead_c, checkpoint_truncate=do_trunc)
            finally:
                if acquired:
                    db_pool_tuning._release_optional_lock(dead_lock)
        return len(dead)

    def _conn(self) -> sqlite3.Connection:
        if len(self._thread_conns) > 1:
            self._reap_dead_connections(truncate_if_empty=False)
        c = getattr(self._local, "conn", None)
        if c is not None and getattr(self._local, "conn_gen", -1) != self._conn_gen:
            c = None
            self._local.conn = None
            self._local.conn_sentinel = None
        if c is None:
            self._reap_dead_connections(truncate_if_empty=False)
            conn_lock = self._ensure_thread_lock()
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(self.path, timeout=self.timeout, check_same_thread=False)
            try:
                c.row_factory = sqlite3.Row
                c.create_function("og_site", 1, site_domain, deterministic=True)
                c.execute("PRAGMA busy_timeout=5000")
                try:
                    c.execute("PRAGMA journal_mode=WAL")
                except sqlite3.DatabaseError:
                    pass
                c.execute("PRAGMA foreign_keys=ON")
                c.execute("PRAGMA synchronous=NORMAL")
                if self.path != ":memory:":
                    db_pool_tuning.apply_studio_sqlite_pragmas(
                        c,
                        mmap_bytes=db_pool_tuning.DEFAULT_MMAP_BYTES,
                        busy_timeout_ms=5000,
                    )
            except BaseException:
                # (v0.13: e.g. 'file is not a database'.  Dropped unclosed, the connection keeps the file open until a
                # garbage collection runs - 一键恢复 then cannot rename library.db)
                db_pool_tuning.close_connection_safely(c, checkpoint_truncate=False)
                raise
            cur_thread = threading.current_thread()
            sentinel = _ThreadConnSentinel()
            self._local.conn = c
            self._local.conn_sentinel = sentinel
            cid = id(c)
            with self._conn_lock:
                self._connections.add(c)
                self._thread_conns[cid] = (weakref.ref(cur_thread), c, conn_lock)
                self._thread_sentinels[cid] = weakref.ref(sentinel)
                gen = self._conn_gen
            self._local.conn_gen = gen
            db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.register(c, "library", lock=conn_lock)
        return c

    @contextmanager
    def _locked_conn(self) -> Iterator[sqlite3.Connection]:
        lock = self._ensure_thread_lock()
        with lock:
            yield self._conn()

    def close(self) -> None:
        """Close the calling thread's connection only (preserves v0.23 per-thread worker cleanup & :memory: scopes)."""
        c = getattr(self._local, "conn", None)
        conn_lock = getattr(self._local, "conn_lock", None)
        self._local.conn = None
        self._local.conn_sentinel = None
        if c is None:
            self._reap_dead_connections(truncate_if_empty=True)
            return
        cid = id(c)
        with self._conn_lock:
            entry = self._thread_conns.pop(cid, None)
            self._thread_sentinels.pop(cid, None)
            self._connections.discard(c)
        if conn_lock is None and entry is not None:
            conn_lock = entry[2]
        self._reap_dead_connections(truncate_if_empty=False)
        with self._conn_lock:
            is_last = not self._connections
        acquired = db_pool_tuning._acquire_optional_lock(conn_lock, 0.5)
        try:
            db_pool_tuning.close_connection_safely(
                c,
                checkpoint_truncate=(is_last and self.path != ":memory:"),
            )
        finally:
            if acquired:
                db_pool_tuning._release_optional_lock(conn_lock)

    def close_all(self) -> None:
        """Close every thread-local SQLite connection opened on this Library instance."""
        with self._conn_lock:
            entries: list[tuple[sqlite3.Connection, threading.RLock | None]] = [
                (c, lk) for (_tref, c, lk) in self._thread_conns.values()
            ]
            seen_ids = {id(c) for c, _lk in entries}
            for c in self._connections:
                if id(c) not in seen_ids:
                    entries.append((c, None))
                    seen_ids.add(id(c))
            self._connections.clear()
            self._thread_conns.clear()
            self._thread_sentinels.clear()
            self._conn_gen += 1
        local_c = getattr(self._local, "conn", None)
        local_lk = getattr(self._local, "conn_lock", None)
        if local_c is not None and id(local_c) not in seen_ids:
            entries.append((local_c, local_lk))
        self._local.__dict__.clear()
        if not entries:
            return
        last_c, last_lk = entries.pop()
        for c, lk in entries:
            acq = db_pool_tuning._acquire_optional_lock(lk, 0.5)
            try:
                db_pool_tuning.close_connection_safely(c, checkpoint_truncate=False)
            finally:
                if acq:
                    db_pool_tuning._release_optional_lock(lk)
        acq_last = db_pool_tuning._acquire_optional_lock(last_lk, 0.5)
        try:
            db_pool_tuning.close_connection_safely(
                last_c,
                checkpoint_truncate=(self.path != ":memory:"),
            )
        finally:
            if acq_last:
                db_pool_tuning._release_optional_lock(last_lk)

    def _init_schema(self, fts: Optional[bool]) -> None:
        with self._wlock, self._locked_conn() as c:
            with c:
                c.executescript(_SCHEMA)
            self._migrate(c)
            self.has_favorite = self._has_column(c, "items", "favorite")
            self.has_new = self._has_column(c, "items", "is_new") and self._has_column(c, "items", "new_src")
            self._ensure_indexes(c)
            has = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='items_fts'").fetchone()
            if has:
                try:
                    c.execute("SELECT rowid FROM items_fts LIMIT 0")
                    self.fts = fts is not False
                except sqlite3.OperationalError:    # built by a SQLite with FTS5, opened by one without
                    self.fts = False
                if fts is False:
                    self.fts = False
                return
            if fts is False:
                return
            try:
                with c:
                    c.executescript(_FTS)
                    c.execute("INSERT INTO items_fts(items_fts) VALUES('rebuild')")
                self.fts = True
            except sqlite3.OperationalError:
                self.fts = False

    def _migrate(self, c: sqlite3.Connection) -> None:
        """One-time data migrations keyed by ``PRAGMA user_version`` (0 = any database before v0.7.1).

        < 2 (audit L1): v0.5 / v0.6 indexed the DASH halves ``.fv.m4v`` / ``.fa.m4a`` (and could index any
        other ``PART_SUFFIXES`` file) before ``is_indexable`` learnt to skip them; the files themselves were
        deleted by ``download_dash`` right after merging, so the rows are ghosts that inflate 存储占用 /
        文件数 and show up in search until the user happens to click 重新扫描.  Drop them (and the items left
        without files) once.  A failing migration leaves the version untouched and is retried next open.

        < 3 (v0.8 收藏与标签): ``items.favorite`` is added (``ALTER TABLE``, default 0) with a partial index
        for 「只看收藏」, and the FTS ``items_au`` trigger is narrowed to ``UPDATE OF caption, author, work_id,
        url`` (a star toggle must not rewrite the full-text row).  The ``tags`` table itself is part of
        ``_SCHEMA`` (``CREATE TABLE IF NOT EXISTS``).  No data changes: ``revision`` is not bumped.  Every step
        is idempotent, so a half-applied run is simply repeated.

        < 4 (v0.9 新内容): ``items.is_new`` (default 0: every post indexed before the upgrade is "seen", no flood
        of 「新」 in a 50 000-post library) and ``items.new_src`` (default '') plus the partial index
        ``idx_items_new``.  Again no data change and no revision bump.

        < 5 (v0.27): classify the new audio/subtitle/document extensions in the
        existing files.kind column. No filesystem traversal, new table or user
        metadata rewrite; a failed transaction keeps its previous version."""
        try:
            ver = int(c.execute("PRAGMA user_version").fetchone()[0])
        except (sqlite3.Error, TypeError, ValueError):
            return
        if ver >= SCHEMA_VERSION:
            return
        try:
            with c:
                if ver < 2:
                    conds = " OR ".join("lower(path) LIKE ? ESCAPE '\\'" for _ in _SKIP_SUFFIXES)
                    params = ["%" + s.replace("_", "\\_").replace("%", "\\%") for s in _SKIP_SUFFIXES]
                    n = c.execute(f"DELETE FROM files WHERE {conds} OR lower(path) LIKE '%.part-frag%'", params).rowcount
                    n += c.execute("DELETE FROM items WHERE NOT EXISTS (SELECT 1 FROM files f WHERE f.item_id=items.id)"
                                   ).rowcount
                    if n > 0:
                        self.revision += 1
                if ver < 3:
                    if not self._has_column(c, "items", "favorite"):
                        c.execute("ALTER TABLE items ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0")
                    c.execute(_FAV_INDEX)
                    self._narrow_fts_trigger(c)
                if ver < 4:
                    if not self._has_column(c, "items", "is_new"):
                        c.execute("ALTER TABLE items ADD COLUMN is_new INTEGER NOT NULL DEFAULT 0")
                    if not self._has_column(c, "items", "new_src"):
                        c.execute("ALTER TABLE items ADD COLUMN new_src TEXT NOT NULL DEFAULT ''")
                    c.execute(_NEW_INDEX)
                if ver < 5:
                    changed = 0
                    for kind, extensions in (("audio", AUDIO_EXTS), ("subtitle", SUBTITLE_EXTS),
                                             ("document", DOCUMENT_EXTS)):
                        values = sorted(extensions)
                        placeholders = ",".join("?" for _ in values)
                        changed += c.execute(
                            f"UPDATE files SET kind=? WHERE lower(ext) IN ({placeholders}) AND kind != ?",
                            (kind, *values, kind)).rowcount
                    if changed:
                        self.revision += 1
                c.execute(f"PRAGMA user_version={int(SCHEMA_VERSION)}")
        except sqlite3.Error:
            pass                          # read-only / locked / FTS trigger of a foreign build: retry next time

    def _ensure_indexes(self, c: sqlite3.Connection) -> None:
        """v0.11: the 下载时间 / 来自订阅 / 大小 indexes (``CREATE INDEX IF NOT EXISTS``: a no-op once they exist; no
        version bump, no data change).  A read-only database simply goes without them."""
        stmts = [_ADDED_INDEX, _SIZE_INDEX] + ([_SRC_INDEX] if self.has_new else [])
        for sql in stmts:
            try:
                with c:
                    c.execute(sql)
            except sqlite3.Error:
                pass

    @staticmethod
    def _has_column(c: sqlite3.Connection, table: str, col: str) -> bool:
        try:
            return any(r[1] == col for r in c.execute(f"PRAGMA table_info({table})"))
        except sqlite3.Error:
            return False

    @staticmethod
    def _narrow_fts_trigger(c: sqlite3.Connection) -> None:
        """Replace a v0.5-v0.7 ``AFTER UPDATE ON items`` FTS trigger by the ``UPDATE OF <indexed columns>``
        one (inside a savepoint: the old trigger is never dropped without the new one in place)."""
        row = c.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='items_au'").fetchone()
        if row is None or "UPDATE OF" in " ".join(str(row[0] or "").upper().split()):
            return
        c.execute("SAVEPOINT og_items_au")
        try:
            c.execute("DROP TRIGGER items_au")
            c.execute(_FTS_AU)
            c.execute("RELEASE og_items_au")
        except sqlite3.Error:
            c.execute("ROLLBACK TO og_items_au")
            c.execute("RELEASE og_items_au")

    # ------------------------------------------------------------------ writing
    @staticmethod
    def _other_case(c: sqlite3.Connection, sql: str, args: tuple, col: str, want: str):
        """(v0.13) The first row of ``sql`` whose ``col`` is the path ``want`` spelt in another case (None: none)."""
        want = os.path.normcase(str(want))
        for r in c.execute(sql, args):
            if os.path.normcase(str(r[col])) == want:
                return r
        return None

    def _item_row(self, c: sqlite3.Connection, m: dict, cols: str):
        """The post of ``m`` (platform, work id, folder; ``cols`` must include ``folder``).  v0.13: Windows folder names
        have no case, the index keys them as written - a link may spell an @name otherwise than the platform does
        (x.com/nasa, NASA), and one folder reached both ways must stay one post (重复作品 would show the same files as
        two copies)."""
        row = c.execute(f"SELECT {cols} FROM items WHERE platform=? AND work_id=? AND folder=?",
                        (m["platform"], m["work_id"], m["folder"])).fetchone()
        if row is None:
            row = self._other_case(c, f"SELECT {cols} FROM items WHERE platform=? AND work_id=?",
                                   (m["platform"], m["work_id"]), "folder", m["folder"])
        return row

    def add_file(self, path: str | os.PathLike, meta: Optional[dict] = None,
                 root: Optional[str | os.PathLike] = None, commit: bool = True, new: bool = False,
                 src: str = "") -> Optional[dict]:
        """Index one file.  Returns ``{"item_id", "file_id", "new_item", "new_file", "caption": bool,
        "marked": bool}`` or None when the path is not indexable (temp file, marker, ...) or does not exist.

        A caption ``.txt`` given as ``path`` is attached to the item it belongs to (nothing is created
        for it, and it never marks anything new).  Idempotent: an existing file row is refreshed (size /
        mtime), an item's caption is filled in when the sidecar appeared later.  ``meta`` may override any of
        platform / author / work_id / date / url / caption.

        v0.9: ``new=True`` marks the post 「新」 (``is_new = 1``, ``new_src = src`` when given) - also when the
        file row existed already (a 重建索引 may have indexed the freshly downloaded file first); the caller
        passes it only for a file that was just downloaded (see ``AsyncIndexer.push``).
        """
        p = Path(path)
        if p.suffix.lower() == ".txt" and not p.name.lower().endswith(DONE_MARKER):
            return self._attach_caption(p, root)
        if not is_indexable(p):
            return None
        try:
            stt = p.stat()
        except OSError:
            return None
        if stt.st_size <= 0:
            return None
        m = derive_meta(p, root)
        cap = read_caption(p)
        if cap:
            m["caption"] = cap["caption"]
            m["url"] = cap["url"]
            if not m["date"] and cap["date"]:
                m["date"] = cap["date"]
            if not m["author"] and cap["author"]:
                m["author"] = cap["author"].lstrip("@")
        for k, v in (meta or {}).items():
            if v not in (None, ""):
                m[k] = str(v)
        m.setdefault("caption", "")
        m.setdefault("url", "")
        with self._wlock, self._locked_conn() as c:
            row = self._item_row(c, m, "id, caption, url, date, folder")
            new_item = row is None
            # (v0.13) a folder the index spells in another case is the same folder: the file row takes its spelling
            fpath = str(p) if new_item or row["folder"] == m["folder"] else os.path.join(row["folder"], p.name)
            if new_item:
                cur = c.execute("INSERT INTO items(platform, author, work_id, date, url, caption, folder, added_at) "
                                "VALUES (?,?,?,?,?,?,?,?)",
                                (m["platform"], m["author"], m["work_id"], m["date"], m["url"], m["caption"],
                                 m["folder"], time.time()))
                item_id = cur.lastrowid
            else:
                item_id = row["id"]
                upd = {}
                if m["caption"] and m["caption"] != row["caption"]:
                    upd["caption"] = m["caption"]
                if m["url"] and m["url"] != row["url"]:
                    upd["url"] = m["url"]
                if m["date"] and not row["date"]:
                    upd["date"] = m["date"]
                if upd:
                    c.execute(f"UPDATE items SET {', '.join(k + '=?' for k in upd)} WHERE id=?",
                              (*upd.values(), item_id))
            frow = c.execute("SELECT id FROM files WHERE path=?", (fpath,)).fetchone()
            if frow is None and fpath != str(p):
                frow = c.execute("SELECT id FROM files WHERE path=?", (str(p),)).fetchone()
            if frow is None and not new_item:
                frow = self._other_case(c, "SELECT id, path FROM files WHERE item_id=?", (item_id,), "path", fpath)
            new_file = frow is None
            if new_file:
                cur = c.execute("INSERT INTO files(item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?)",
                                (item_id, fpath, stt.st_size, p.suffix.lower(), kind_of(p), stt.st_mtime))
                file_id = cur.lastrowid
            else:
                file_id = frow["id"]
                c.execute("UPDATE files SET item_id=?, size=?, mtime=?, ext=?, kind=? WHERE id=?",
                          (item_id, stt.st_size, stt.st_mtime, p.suffix.lower(), kind_of(p), file_id))
            marked = bool(new) and self.has_new
            if marked:
                if src:
                    c.execute("UPDATE items SET is_new=1, new_src=? WHERE id=?", (str(src), item_id))
                else:
                    c.execute("UPDATE items SET is_new=1 WHERE id=?", (item_id,))
            if commit:
                c.commit()
            self.revision += 1
        return {"item_id": item_id, "file_id": file_id, "new_item": new_item, "new_file": new_file,
                "caption": bool(cap), "marked": marked}

    def _attach_caption(self, txt: Path, root) -> Optional[dict]:
        """A caption sidecar arrived: update the matching item (if it was indexed already)."""
        try:
            cap = parse_caption(txt.read_text("utf-8", errors="replace"))
        except OSError:
            return None
        m = derive_meta(txt, root)
        with self._wlock, self._locked_conn() as c:
            row = self._item_row(c, m, "id, folder")
            if row is None:
                return None
            c.execute("UPDATE items SET caption=?, url=CASE WHEN ?='' THEN url ELSE ? END, "
                      "date=CASE WHEN date='' THEN ? ELSE date END WHERE id=?",
                      (cap["caption"], cap["url"], cap["url"], cap["date"], row["id"]))
            c.commit()
            self.revision += 1
        return {"item_id": row["id"], "file_id": None, "new_item": False, "new_file": False, "caption": True,
                "marked": False}

    def remove_missing(self) -> int:
        """Drop file rows whose file is gone, then items left without files (v0.12: their ★ / 标签 / 「新」 go to
        their moved copy first, see :meth:`drop_files`).  Returns rows removed."""
        return self._remove_missing()["removed"]

    def _remove_missing(self) -> dict:
        with self._wlock, self._locked_conn() as c:
            gone = [(r["id"], r["item_id"], r["path"]) for r in c.execute("SELECT id, item_id, path FROM files")
                    if not os.path.isfile(r["path"])]
            return self.drop_files(gone)

    def _drop_bt_rows(self, root: Path, skip) -> dict:
        """v0.14: forget the file rows below the BT folders a full scan never walks: <root>\\bt and the folders of
        ``skip`` that lie inside ``root`` (a BT folder that holds the download dir is not one of them).  Only v0.13's
        重建索引 after a rollback puts rows there (platform 「bt」); their files are still there, so
        ``_remove_missing`` keeps them."""
        top = _norm(root).rstrip("\\/") + os.sep
        bases = [_norm(root / BT_FOLDER)] + [n for n in (_norm(s) for s in skip or ()) if n.startswith(top)]
        prefixes = tuple(b.rstrip("\\/") + os.sep for b in bases)
        with self._wlock, self._locked_conn() as c:
            gone = [(r["id"], r["item_id"], r["path"]) for r in c.execute("SELECT id, item_id, path FROM files")
                    if _norm(r["path"]).startswith(prefixes)]
            return self.drop_files(gone) if gone else {"removed": 0, "reattached": 0, "kept": 0}

    def drop_files(self, gone: list[tuple[int, int, str]]) -> dict:
        """Forget the file rows ``(file id, item id, path)`` of files that are gone and every post left without
        files, in one transaction.  A post that goes hands its ★ / 标签 / 「新」 / ``new_src`` / ``added_at`` to its
        moved copy (``_moved_copies``).  Returns ``{"removed": rows, "reattached": posts matched to a copy, "kept":
        those of them that had a ★, a tag or 「新」}``."""
        out = {"removed": 0, "reattached": 0, "kept": 0}
        fav = "favorite" if self.has_favorite else "0 AS favorite"
        new = "is_new, new_src" if self.has_new else "0 AS is_new, '' AS new_src"
        names: dict[int, set[str]] = {}
        for _fid, iid, path in gone:
            names.setdefault(int(iid), set()).add(os.path.basename(str(path)).casefold())
        with self._wlock, self._locked_conn() as c:
            with c:
                ids = [int(g[0]) for g in gone]
                for chunk in _chunks(ids):
                    c.execute(f"DELETE FROM files WHERE id IN ({','.join('?' * len(chunk))})", chunk)
                orphans = []                         # the posts these files leave without any file
                for chunk in _chunks(sorted(names)):
                    orphans += c.execute(
                        f"SELECT id, platform, work_id, date, {fav}, {new}, added_at FROM items i WHERE id IN "
                        f"({','.join('?' * len(chunk))}) AND NOT EXISTS (SELECT 1 FROM files f WHERE f.item_id = i.id)",
                        chunk).fetchall()
                out["reattached"], out["kept"] = self._reattach(c, orphans, names)
                n_items = c.execute(
                    "DELETE FROM items WHERE NOT EXISTS (SELECT 1 FROM files f WHERE f.item_id=items.id)").rowcount
            out["removed"] = len(ids) + max(0, n_items)
            if ids or n_items:
                self.revision += 1
        return out

    def _reattach(self, c: sqlite3.Connection, orphans: list, names: dict[int, set[str]]) -> tuple[int, int]:
        """The posts in ``orphans`` hand their user data to their moved copies.  Returns (posts matched, those of
        them that had a ★, a tag or 「新」)."""
        n = kept = 0
        for g, cid in self._moved_copies(c, orphans, names):
            n += 1
            kept += int(self._hand_over(c, g, cid))
        return n, kept

    @staticmethod
    def _moved_copies(c: sqlite3.Connection, orphans: list, names: dict[int, set[str]]) -> list[tuple]:
        """``(orphan row, copy id)`` for every post that lost all its files and has exactly one copy elsewhere: same
        platform + work id (3 characters or more) + date, with files on record (Instagram / Threads: sharing a file
        name too, their ids may be cut at an ``_``)."""
        want = {int(o["id"]): o for o in orphans if len(o["work_id"] or "") >= 3}
        cands: dict[int, list[int]] = {}
        rows = list(want.values())
        for i in range(0, len(rows), 400):                  # one join per 400 posts (on the platform + work id index)
            chunk = rows[i:i + 400]
            sql = (f"WITH o(id, platform, work_id, date) AS (VALUES {','.join(['(?,?,?,?)'] * len(chunk))}) "
                   "SELECT o.id, i.id FROM o JOIN items i ON i.platform = o.platform AND i.work_id = o.work_id "
                   "AND i.date = o.date AND i.id <> o.id WHERE EXISTS (SELECT 1 FROM files f WHERE f.item_id = i.id)")
            for oid, iid in c.execute(sql, [x for o in chunk for x in (o["id"], o["platform"], o["work_id"],
                                                                         o["date"])]):
                cands.setdefault(int(oid), []).append(int(iid))
        pairs = []
        for oid, ids in cands.items():
            if want[oid]["platform"] in _SPLIT_ID_PLATFORMS:
                mine = names.get(oid, set())
                ids = [k for k in ids if mine & {os.path.basename(str(r[0])).casefold() for r in c.execute(
                    "SELECT path FROM files WHERE item_id = ?", (k,))}]
            if len(ids) == 1:
                pairs.append((want[oid], ids[0]))
        return pairs

    def _hand_over(self, c: sqlite3.Connection, g, cid: int) -> bool:
        """The going post ``g`` passes ★ / 标签 / 「新」 / ``new_src`` / the earlier ``added_at`` on to post ``cid``.
        True when it had a ★, a tag or 「新」."""
        gid = int(g["id"])
        tagged = c.execute("SELECT 1 FROM tags WHERE item_id = ? LIMIT 1", (gid,)).fetchone() is not None
        if tagged:
            c.execute("INSERT OR IGNORE INTO tags(item_id, tag) SELECT ?, tag FROM tags WHERE item_id = ?", (cid, gid))
        sets, params = [], []
        if float(g["added_at"] or 0) > 0:                  # the download time of the original, not of the move
            sets.append("added_at = MIN(added_at, ?)")
            params.append(float(g["added_at"]))
        if self.has_favorite and g["favorite"]:
            sets.append("favorite = 1")
        if self.has_new and g["is_new"]:
            sets.append("is_new = 1")
        if self.has_new and g["new_src"]:
            sets.append("new_src = CASE WHEN new_src = '' THEN ? ELSE new_src END")
            params.append(str(g["new_src"]))
        if sets:
            c.execute(f"UPDATE items SET {', '.join(sets)} WHERE id = ?", (*params, cid))
        return bool(g["favorite"] or g["is_new"] or tagged)

    def hand_over(self, pairs: Iterable[tuple[int, int]]) -> int:
        """v0.13 final review (「重复作品」): for every ``(extra copy, kept copy)`` pair the kept copy takes over
        the ★ / 标签 / 「新」 / ``new_src`` / earlier ``added_at`` of the extra one (``_hand_over``) - before the extra
        copies go to the recycle bin, so the clean-up never drops them.  Only adds; one transaction.  Returns how many
        extra copies had a ★, a tag or 「新」."""
        pairs = [(int(a), int(b)) for a, b in pairs if int(a) != int(b)]
        if not pairs:
            return 0
        fav = "favorite" if self.has_favorite else "0 AS favorite"
        new = "is_new, new_src" if self.has_new else "0 AS is_new, '' AS new_src"
        kept = 0
        with self._wlock, self._locked_conn() as c:
            with c:
                rows: dict[int, sqlite3.Row] = {}
                for chunk in _chunks(sorted({a for a, _b in pairs})):
                    for r in c.execute(f"SELECT id, {fav}, {new}, added_at FROM items WHERE id IN "
                                       f"({','.join('?' * len(chunk))})", chunk):
                        rows[int(r["id"])] = r
                for a, b in pairs:
                    if a in rows:
                        kept += int(self._hand_over(c, rows[a], b))
            self.revision += 1
        return kept

    def scan(self, download_root: str | os.PathLike, progress_cb: Optional[Callable[[int, str], None]] = None,
             stop: Optional[Callable[[], bool]] = None, tops: Optional[set] = None, skip=()) -> dict:
        """Full rescan of ``<root>\\<platform>\\<author>\\*``.  Idempotent; afterwards ``remove_missing()`` (not after
        a cancelled scan: a moved copy it did not reach yet would cost the post its ★).

        ``progress_cb(n_seen, current_path)`` is called every few files (from the calling thread).
        Returns ``{"files": seen, "added": new file rows, "items": new items, "removed": n, "reattached": posts
        found again elsewhere, "kept": those with a ★ / 标签 / 「新」}``.
        v0.13 regression check (一键恢复's earlier download folders): ``tops`` - only the first-level folders of these
        names (lower case: the platforms), never the rest of a drive or a shared folder; ``skip`` - folders not walked
        (another download folder: scanned with its own root).
        v0.14: ``root\\bt`` is never walked; the callers put the other BT folders (the bt_dir setting, the roots
        torrents are pinned to: ``Settings.bt_skip_dirs``) into ``skip``.  A full scan (``tops`` None: 重建索引,
        一键恢复's first scan, where ``skip`` holds only the BT folders) that was not cancelled also forgets the rows
        below them (:meth:`_drop_bt_rows`), counted in ``removed``.
        """
        root = Path(download_root)
        seen = added = items = 0
        cancelled = False
        if root.is_dir():
            batch = 0
            for path in self._walk(root, tops, {_norm(s) for s in skip or ()}):
                if stop is not None and stop():
                    cancelled = True
                    break
                r = self.add_file(path, root=root, commit=False)
                seen += 1
                if r:
                    added += int(r["new_file"])
                    items += int(r["new_item"])
                batch += 1
                if batch >= _BATCH:
                    with self._wlock, self._locked_conn() as c:
                        c.commit()
                        self.revision += 1          # readers may have cached a summary before this commit
                    batch = 0
                if progress_cb is not None and seen % 20 == 0:
                    progress_cb(seen, str(path))
            with self._wlock, self._locked_conn() as c:
                c.commit()
                self.revision += 1
        gone = {"removed": 0, "reattached": 0, "kept": 0} if cancelled else self._remove_missing()
        if not cancelled and tops is None and root.is_dir():
            more = self._drop_bt_rows(root, skip)
            gone = {k: v + more[k] for k, v in gone.items()}
        if progress_cb is not None:
            progress_cb(seen, "")
        return {"files": seen, "added": added, "items": items, **gone}

    @staticmethod
    def _walk(root: Path, tops: Optional[set] = None, skip: frozenset | set = frozenset()) -> Iterable[Path]:
        """Indexable files below root/<platform>/<author>/ (deeper sub-folders included); ``tops`` / ``skip``: see
        ``scan``.  v0.14: never root/bt (BT downloads, also when the BT folder setting points elsewhere now)."""
        for dirpath, dirnames, filenames in os.walk(root):
            rel_depth = len(Path(dirpath).relative_to(root).parts)
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")
                                 and not (rel_depth == 0 and d.lower() == BT_FOLDER)
                                 and (tops is None or rel_depth > 0 or d.lower() in tops)
                                 and not (skip and _norm(os.path.join(dirpath, d)) in skip))
            if rel_depth < 2:
                continue                       # files directly in the root or the platform folder are not posts
            for name in sorted(filenames):
                if is_indexable(name):
                    yield Path(dirpath) / name

    def count_files(self) -> int:
        with self._locked_conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM files").fetchone()[0])

    # ------------------------------------------------------------------ reading
    def _where(self, text: str, platform, author, date_from, date_to, kind,
               after: Optional[tuple] = None, favorite: Optional[bool] = None,
               tag: Optional[str] = None, new: Optional[bool] = None, src: Optional[str] = None,
               added_since: Optional[float] = None, sort: Optional[str] = None,
               author_contains: bool = False) -> tuple[str, list, str]:
        """(WHERE clause for alias ``i``, params, extra JOIN condition on ``f``).

        Every post must have at least one file (of ``kind`` when given): an EXISTS probe on
        ``idx_files_item``, so the page can be picked from ``items`` alone and only the chosen rows
        are joined with ``files`` (``search``).  ``after`` = ``(date, id)`` of the last row already
        shown: keyset pagination, a straight walk of the ``(date DESC, id DESC)`` indexes however deep
        the user scrolled (``OFFSET 40000`` costs ~0.5 s at 50k posts, this costs the same as page 1).

        v0.8: ``favorite`` True / False keeps only starred / unstarred posts (the True case walks the partial
        index ``idx_items_fav``); ``tag`` keeps posts carrying that tag (case-insensitive, exact); a search
        term ``#xxx`` keeps posts tagged ``xxx`` *or* whose caption / author / id / link contains ``#xxx``
        (so Instagram-style hashtags in captions are still found).

        v0.9: ``new`` True / False keeps only 「新」 / not-new posts (True walks the partial index
        ``idx_items_new``).

        v0.11: ``src`` keeps the posts whose ``new_src`` is that subscription key, ``added_since`` (unix time) the
        posts indexed since then; ``after`` follows ``sort`` (see :func:`page_after`; "size" needs the ``s``
        aggregate of :meth:`search`).
        """
        conds, params = [], []
        sort = sort if sort in SORTS else SORT_DATE
        if sort == SORT_SIZE:
            pass                       # the byte-sum join of search() already keeps only posts with such files
        elif kind in FILE_KINDS:
            conds.append("EXISTS (SELECT 1 FROM files f WHERE f.item_id = i.id AND f.kind = ?)")
            params.append(kind)
        else:
            conds.append("EXISTS (SELECT 1 FROM files f WHERE f.item_id = i.id)")
        if after is not None:
            if sort == SORT_ADDED:
                conds.append("(i.added_at, i.id) < (?, ?)")
                params += [float(after[0]), int(after[1])]
            elif sort == SORT_SIZE:
                conds.append("(s.bytes, i.id) < (?, ?)")
                params += [int(after[0]), int(after[1])]
            elif sort == SORT_AUTHOR:
                conds.append("(i.author > ? OR (i.author = ? AND (i.date, i.id) < (?, ?)))")
                params += [str(after[0]), str(after[0]), str(after[1]), int(after[2])]
            else:
                conds.append("(i.date, i.id) < (?, ?)")
                params += [str(after[0]), int(after[1])]
        if src:
            if not self.has_new:
                conds.append("0")
            else:
                conds.append("i.new_src = ?")
                params.append(str(src))
        if added_since is not None:
            conds.append("i.added_at >= ?")
            params.append(float(added_since))
        pc, pp = platform_filter(platform)
        conds.extend(pc)
        params.extend(pp)
        if author:
            site, author = split_author_filter(author)
            if site:
                conds.extend(["i.platform = 'sites'", "og_site(i.folder) = ?"])
                params.append(site)
            if author_contains:
                conds.append("instr(lower(i.author), lower(?)) > 0")
            else:
                conds.append("i.author = ?")
            params.append(author)
        if date_from:
            conds.append("i.date >= ?")
            params.append(str(date_from).replace("-", ""))
        if date_to:
            conds.append("i.date <= ?")
            params.append(str(date_to).replace("-", ""))
        if favorite is not None:
            if not self.has_favorite:
                conds.append("0" if favorite else "1")
            else:
                conds.append("i.favorite = 1" if favorite else "i.favorite = 0")   # literal: the partial index
        if new is not None:
            if not self.has_new:
                conds.append("0" if new else "1")
            else:
                conds.append("i.is_new = 1" if new else "i.is_new = 0")           # literal: the partial index
        if tag:
            conds.append("i.id IN (SELECT item_id FROM tags WHERE tag = ?)")
            params.append(str(tag))
        terms = [t for t in (text or "").split() if t]
        hash_terms = [t for t in terms if len(t) > 1 and t[0] in "#＃" and normalize_tags(t)]
        plain = [t for t in terms if t not in hash_terms]
        fts_terms = [t for t in plain if self.fts and len(t) >= MIN_FTS_QUERY]
        like_terms = [t for t in plain if t not in fts_terms]
        if fts_terms:
            q = " AND ".join('"' + t.replace('"', '""') + '"' for t in fts_terms)
            conds.append("i.id IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ?)")
            params.append(q)
        for t in like_terms:
            cond, ps = self._like(t)
            conds.append(cond)
            params += ps
        for t in hash_terms:
            cond, ps = self._text_match(t)
            conds.append(f"(i.id IN (SELECT item_id FROM tags WHERE tag = ?) OR {cond})")
            params += [normalize_tags(t)[0], *ps]
        join = ""
        if kind in FILE_KINDS:
            join = " AND f.kind = ?"
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        return where, params, join

    @staticmethod
    def _like(t: str) -> tuple[str, list]:
        pat = "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return ("(i.caption LIKE ? ESCAPE '\\' OR i.author LIKE ? ESCAPE '\\' "
                "OR i.work_id LIKE ? ESCAPE '\\' OR i.url LIKE ? ESCAPE '\\')"), [pat, pat, pat, pat]

    def _text_match(self, t: str) -> tuple[str, list]:
        """One search term as a condition: the FTS trigram table when possible, else LIKE."""
        if self.fts and len(t) >= MIN_FTS_QUERY:
            return "i.id IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ?)", ['"' + t.replace('"', '""') + '"']
        return self._like(t)

    def search(self, text: str = "", platform: Optional[str] = None, author: Optional[str] = None,
               date_from: Optional[str] = None, date_to: Optional[str] = None, kind: Optional[str] = None,
               limit: int = 200, offset: int = 0, after: Optional[tuple] = None,
               favorite: Optional[bool] = None, tag: Optional[str] = None,
               new: Optional[bool] = None, sort: Optional[str] = None, src: Optional[str] = None,
               added_since: Optional[float] = None, author_contains: bool = False) -> list[dict]:
        """Posts matching the filters, newest first.  Each row: the item columns plus ``n_files``,
        ``size`` (bytes), ``first_file`` (path), ``first_image`` (path of the first image file or None:
        the cheapest thumbnail source for the grid view) and ``kinds`` ("image,video").  With ``kind``
        set, only files of that kind are counted and only posts having one are returned.

        Paging: ``after=(date, id)`` of the last row of the previous page (keyset, O(page)); ``offset``
        still works but costs O(offset).  The page is selected from ``items`` first and only those rows
        are aggregated with ``files``, so the cost is independent of how many posts match.

        v0.8: every row also has ``favorite`` (0 / 1) and ``tags`` (the post's tags joined with ``,``, sorted
        case-insensitively, or None); ``favorite`` / ``tag`` filter as in :meth:`_where`.

        v0.9: every row also has ``is_new`` (0 / 1); ``new`` filters as in :meth:`_where`.

        v0.11: ``sort`` = "date" (default: newest post first) / "added" (newest download first) / "size" (biggest
        first: the bytes of the files counted in ``size``, i.e. of ``kind`` when given) / "author" (A-Z, then
        newest first); ``after`` is then :func:`page_after` of the last row.  ``src`` / ``added_since`` filter as
        in :meth:`_where`."""
        sort = sort if sort in SORTS else SORT_DATE
        where, params, join = self._where(text, platform, author, date_from, date_to, kind, after, favorite, tag,
                                          new, src, added_since, sort, author_contains)
        page = [int(limit), int(offset)]
        if sort == SORT_SIZE:
            # the per-post byte count as a sortable column (aggregated over the files of the kind shown)
            kw = " WHERE kind = ?" if join else ""
            inner = (f"SELECT i.*, s.bytes AS sort_bytes FROM items i JOIN (SELECT item_id, SUM(size) AS bytes "
                     f"FROM files{kw} GROUP BY item_id) s ON s.item_id = i.id{where} "
                     f"ORDER BY {_ORDER[sort]} LIMIT ? OFFSET ?")
            params = ([kind] if join else []) + [*params, *page]
        else:
            inner = f"SELECT * FROM items i{where} ORDER BY {_ORDER[sort]} LIMIT ? OFFSET ?"
            params = [*params, *page]
        if join:                       # the kind parameter sits in the JOIN, i.e. after the page params
            params.append(kind)
        sql = (f"SELECT {self._item_cols()}, COUNT(f.id) AS n_files, COALESCE(SUM(f.size), 0) AS size, "
               f"MIN(f.path) AS first_file, MIN(CASE WHEN f.kind = 'image' THEN f.path END) AS first_image, "
               f"MIN(CASE WHEN f.kind = 'video' THEN f.path END) AS first_video, "
               f"GROUP_CONCAT(DISTINCT f.kind) AS kinds "
               f"FROM ({inner}) AS i "
               f"JOIN files f ON f.item_id = i.id{join} "
               f"GROUP BY i.id ORDER BY {_OUTER_ORDER[sort]}")
        with self._locked_conn() as c:
            rows = c.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count(self, text: str = "", platform: Optional[str] = None, author: Optional[str] = None,
              date_from: Optional[str] = None, date_to: Optional[str] = None, kind: Optional[str] = None,
              favorite: Optional[bool] = None, tag: Optional[str] = None, new: Optional[bool] = None,
              sort: Optional[str] = None, src: Optional[str] = None, added_since: Optional[float] = None,
              author_contains: bool = False) -> int:
        """Number of posts ``search`` would return without the limit (``sort`` does not matter)."""
        where, params, _join = self._where(text, platform, author, date_from, date_to, kind, None, favorite, tag,
                                           new, src, added_since, author_contains=author_contains)
        sql = f"SELECT COUNT(*) FROM items i{where}"
        with self._locked_conn() as c:
            return int(c.execute(sql, params).fetchone()[0])

    def files_of(self, item_id: int) -> list[dict]:
        with self._locked_conn() as c:
            rows = c.execute("SELECT id, item_id, path, size, ext, kind, mtime FROM files WHERE item_id=? "
                             "ORDER BY path", (int(item_id),)).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        """Post/file/byte totals and counts for each media kind (cached per revision)."""
        return dict(self._cached(("stats",), self._stats))

    def _stats(self) -> dict:
        with self._locked_conn() as c:
            items = int(c.execute("SELECT COUNT(*) FROM items").fetchone()[0])
            files, size = c.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files").fetchone()
            kinds = {r[0]: r[1] for r in c.execute("SELECT kind, COUNT(*) FROM files GROUP BY kind")}
            plats = {r[0]: r[1] for r in c.execute("SELECT platform, COUNT(*) FROM items GROUP BY platform ORDER BY 2 DESC")}
        return {"items": items, "files": int(files), "size": int(size), "images": kinds.get("image", 0),
                "videos": kinds.get("video", 0), "audios": kinds.get("audio", 0),
                "subtitles": kinds.get("subtitle", 0), "documents": kinds.get("document", 0),
                "other": kinds.get("other", 0), "platforms": plats}

    def platforms(self) -> list[str]:
        def compute() -> list[str]:
            with self._locked_conn() as c:
                return [r[0] for r in c.execute("SELECT DISTINCT platform FROM items ORDER BY platform")]
        return list(self._cached(("platforms",), compute))

    def platform_options(self) -> list[tuple[str, int]]:
        """Registry order, with per-domain children of sites. Counts are posts with indexed files."""
        def compute():
            from . import platforms

            with self._locked_conn() as c:
                rows = c.execute(
                    "SELECT platform, COUNT(*) FROM items i WHERE EXISTS "
                    "(SELECT 1 FROM files f WHERE f.item_id=i.id) GROUP BY platform")
                counts = dict(rows)
                order = [p.key for p in platforms.REGISTRY if p.key in counts]
                order += sorted(set(counts) - set(order))
                out = []
                for p in order:
                    out.append((p, counts[p]))
                    if p == "sites":
                        out.extend(("sites:" + r[0], r[1]) for r in c.execute(
                            "SELECT og_site(folder) site, COUNT(*) FROM items i WHERE platform='sites' AND EXISTS "
                            "(SELECT 1 FROM files f WHERE f.item_id=i.id) GROUP BY site ORDER BY site") if r[0])
                return out
        return list(self._cached(("platform_options",), compute))

    def author_options(self, platform: Optional[str] = None, limit: int = 300) -> list[dict]:
        """Counted author choices; same-name authors on different sites remain separate filters."""
        def compute():
            conds, params = platform_filter(platform)
            conds += ["i.author<>''", "EXISTS (SELECT 1 FROM files f WHERE f.item_id=i.id)"]
            site = "CASE WHEN i.platform='sites' THEN og_site(i.folder) ELSE '' END"
            with self._locked_conn() as c:
                rows = c.execute(
                    f"SELECT i.author, {site} site, COUNT(*) n FROM items i WHERE {' AND '.join(conds)} "
                    f"GROUP BY i.author, {site} ORDER BY n DESC, i.author, site LIMIT ?", (*params, int(limit)))
                return [{"key": f"{r[1]}\x1f{r[0]}" if r[1] else r[0],
                         "label": f"{r[0]}（{r[1]}）" if r[1] else r[0], "count": r[2]} for r in rows]
        return [dict(r) for r in self._cached(("author_options", platform or "", limit), compute)]

    def authors(self, platform: Optional[str] = None, limit: Optional[int] = None) -> list[str]:
        """Distinct author folder names (optionally for one platform), most posts first; at most ``limit``
        (the dialog's combo shows the top N - ``has_author`` tells whether a name beyond them exists)."""
        return list(self._cached(("authors", platform or "", limit), lambda: self._authors(platform, limit)))

    def _authors(self, platform: Optional[str], limit: Optional[int]) -> list[str]:
        tail = " LIMIT ?" if limit is not None else ""
        lim: tuple = (int(limit),) if limit is not None else ()
        conds, params = platform_filter(platform)
        conds.append("author<>''")
        with self._locked_conn() as c:
            rows = c.execute(f"SELECT author, COUNT(*) n FROM items i WHERE {' AND '.join(conds)} "
                             f"GROUP BY author ORDER BY n DESC, author{tail}", (*params, *lim))
            return [r[0] for r in rows]

    def has_author(self, author: str, platform: Optional[str] = None) -> bool:
        """True when at least one post has exactly this author folder name (one index probe)."""
        if not author:
            return False
        conds, params = platform_filter(platform)
        site, raw = split_author_filter(author)
        if site:
            conds.extend(["i.platform='sites'", "og_site(i.folder)=?"])
            params.append(site)
        conds.append("i.author=?")
        with self._locked_conn() as c:
            r = c.execute(f"SELECT 1 FROM items i WHERE {' AND '.join(conds)} LIMIT 1", (*params, raw)).fetchone()
        return r is not None

    # ------------------------------------------------------------------ favorites / tags (v0.8)
    def capture_scope(self, query: dict | None = None, rows: Iterable[dict] | None = None,
                      cancelled: Callable[[], bool] | None = None) -> LibraryScope:
        """Capture original matching identities (all matches, or the given original displayed rows)."""
        with self._wlock, self._ensure_thread_lock():
            return _capture_scope(self, query=query, rows=rows, cancelled=cancelled)

    def organize_scope(self, scope: LibraryScope, *, add_tags=(), remove_tags=(),
                       favorite: bool | None = None, mark_seen: bool = False,
                       cancelled=None) -> LibraryOrganizeReceipt:
        """Atomically organize a fixed scope; cancellation and errors never leave a partial edit."""
        with self._wlock, self._ensure_thread_lock():
            return _organize_scope(self, scope, add_tags=add_tags, remove_tags=remove_tags,
                                   favorite=favorite, mark_seen=mark_seen, cancelled=cancelled)

    def scope_files(self, scope: LibraryScope, cancelled=None) -> tuple[dict, ...]:
        """Read a validated SQL snapshot only; callers inspect media outside the library lock."""
        with self._wlock, self._ensure_thread_lock():
            return _scope_files(self, scope, cancelled=cancelled)

    @staticmethod
    def _ids(item_ids: Iterable[int] | int) -> list[int]:
        if isinstance(item_ids, int):
            return [item_ids]
        return list(dict.fromkeys(int(i) for i in item_ids))

    def set_favorite(self, item_ids: Iterable[int] | int, on: bool = True) -> int:
        """Star (``on``) or unstar posts.  Returns how many rows actually changed (0 = nothing to do, no
        revision bump)."""
        ids = self._ids(item_ids)
        if not ids or not self.has_favorite:
            return 0
        val = 1 if on else 0
        n = 0
        with self._wlock, self._locked_conn() as c:
            with c:
                for chunk in _chunks(ids):
                    n += c.execute(f"UPDATE items SET favorite=? WHERE favorite<>? AND id IN "
                                   f"({','.join('?' * len(chunk))})", (val, val, *chunk)).rowcount
            if n:
                self.revision += 1
        return max(0, n)

    def add_tags(self, item_ids: Iterable[int] | int, tags: str | Iterable[str]) -> int:
        """Attach ``tags`` (see :func:`normalize_tags`) to every existing post of ``item_ids``.
        Returns the number of (post, tag) pairs added (a tag the post already has is not counted)."""
        ids, tl = self._ids(item_ids), normalize_tags(tags)
        if not ids or not tl:
            return 0
        n = 0
        with self._wlock, self._locked_conn() as c:
            with c:
                for chunk in _chunks(ids):
                    marks = ",".join("?" * len(chunk))
                    for t in tl:
                        n += c.execute(f"INSERT OR IGNORE INTO tags(item_id, tag) SELECT id, ? FROM items "
                                       f"WHERE id IN ({marks})", (t, *chunk)).rowcount
            if n:
                self.revision += 1
        return max(0, n)

    def remove_tags(self, item_ids: Iterable[int] | int, tags: str | Iterable[str]) -> int:
        """Detach ``tags`` from the posts (case-insensitive).  Returns the number of pairs removed."""
        ids, tl = self._ids(item_ids), normalize_tags(tags)
        if not ids or not tl:
            return 0
        n = 0
        with self._wlock, self._locked_conn() as c:
            with c:
                for chunk in _chunks(ids):
                    n += c.execute(f"DELETE FROM tags WHERE tag IN ({','.join('?' * len(tl))}) AND item_id IN "
                                   f"({','.join('?' * len(chunk))})", (*tl, *chunk)).rowcount
            if n:
                self.revision += 1
        return max(0, n)

    def tags_of(self, item_id: int) -> list[str]:
        """The tags of one post, sorted case-insensitively."""
        with self._locked_conn() as c:
            return [r[0] for r in c.execute("SELECT tag FROM tags WHERE item_id=? ORDER BY tag",
                                            (int(item_id),))]

    def all_tags(self, limit: Optional[int] = 200) -> list[tuple[str, int]]:
        """``[(tag, posts), ...]``: every tag in use, most used first, then by name (cached per revision)."""
        def compute() -> list[tuple[str, int]]:
            tail = " LIMIT ?" if limit is not None else ""
            lim: tuple = (int(limit),) if limit is not None else ()
            with self._locked_conn() as c:
                return [(r[0], int(r[1])) for r in c.execute(
                    f"SELECT tag, COUNT(*) n FROM tags GROUP BY tag ORDER BY n DESC, tag{tail}", lim)]
        return list(self._cached(("all_tags", limit), compute))

    # ------------------------------------------------------------------ 新内容 (v0.9)
    def mark_new(self, item_ids: Iterable[int] | int, src: str = "") -> int:
        """Mark posts 「新」 (``new_src = src`` when given).  Returns how many were not new before."""
        ids = self._ids(item_ids)
        if not ids or not self.has_new:
            return 0
        n = 0
        with self._wlock, self._locked_conn() as c:
            with c:
                for chunk in _chunks(ids):
                    marks = ",".join("?" * len(chunk))
                    if src:
                        n += c.execute(f"UPDATE items SET is_new=1, new_src=? WHERE is_new=0 AND id IN ({marks})",
                                       (str(src), *chunk)).rowcount
                    else:
                        n += c.execute(f"UPDATE items SET is_new=1 WHERE is_new=0 AND id IN ({marks})", chunk).rowcount
            if n:
                self.revision += 1
        return max(0, n)

    def mark_seen(self, item_ids: Iterable[int] | int) -> int:
        """The user looked at these posts: they stop being 「新」.  Returns how many were new (0 = nothing
        changed, no revision bump)."""
        ids = self._ids(item_ids)
        if not ids or not self.has_new:
            return 0
        n = 0
        with self._wlock, self._locked_conn() as c:
            with c:
                for chunk in _chunks(ids):
                    n += c.execute(f"UPDATE items SET is_new=0 WHERE is_new=1 AND id IN "
                                   f"({','.join('?' * len(chunk))})", chunk).rowcount
            if n:
                self.revision += 1
        return max(0, n)

    def mark_all_seen(self) -> int:
        """「全部标为已看」: no post is new any more.  Returns how many were."""
        if not self.has_new:
            return 0
        with self._wlock, self._locked_conn() as c:
            with c:
                n = c.execute("UPDATE items SET is_new=0 WHERE is_new=1").rowcount
            if n:
                self.revision += 1
        return max(0, n)

    def count_new(self) -> int:
        """Number of 「新」 posts (a count over the partial index ``idx_items_new``: cheap at any library size,
        so it is not cached)."""
        if not self.has_new:
            return 0
        with self._locked_conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM items WHERE is_new = 1").fetchone()[0])

    def new_counts(self) -> dict[str, int]:
        """``{new_src: 「新」 posts}`` - per subscription (``subscriptions.sub_key``) whose update brought them;
        posts marked without a source count under ``""``."""
        if not self.has_new:
            return {}
        with self._locked_conn() as c:
            return {str(r[0] or ""): int(r[1]) for r in c.execute(
                "SELECT new_src, COUNT(*) FROM items WHERE is_new = 1 GROUP BY new_src")}

    def rename_src(self, old: str, new: str) -> int:
        """v0.12: a subscription's key changed (B站 list keys, 修改链接): every post whose ``new_src`` is ``old`` gets
        ``new`` - seen or not, in one transaction.  Returns the number of rows changed (0 for an empty ``old`` or
        ``old == new``)."""
        old, new = str(old or ""), str(new or "")
        if not self.has_new or not old or old == new:
            return 0
        with self._wlock, self._locked_conn() as c:
            with c:
                n = c.execute("UPDATE items SET new_src=? WHERE new_src=?", (new, old)).rowcount
            if n:
                self.revision += 1
        return max(0, n)

    # ------------------------------------------------------------------ moved folders (v0.12)
    @staticmethod
    def _below(folder: str) -> tuple[str, str]:
        """The ``[lo, hi)`` range of every stored path inside ``folder`` (exact prefix ``folder + os.sep``)."""
        folder = str(folder).rstrip("\\/")
        return folder + os.sep, folder + chr(ord(os.sep) + 1)

    def folder_posts(self) -> dict[str, int]:
        """``{folder as stored: posts}`` (cached per revision)."""
        def compute() -> dict[str, int]:
            with self._locked_conn() as c:
                return {str(r[0]): int(r[1]) for r in c.execute("SELECT folder, COUNT(*) FROM items GROUP BY folder")}
        return dict(self._cached(("folder_posts",), compute))

    def paths_under(self, folder: str) -> list[str]:
        """The stored paths of every file inside ``folder`` (as stored, sub-folders included)."""
        lo, hi = self._below(folder)
        with self._locked_conn() as c:
            return [r[0] for r in c.execute("SELECT path FROM files WHERE path >= ? AND path < ?", (lo, hi))]

    def items_in(self, folder: str) -> list[int]:
        """Ids of the posts with files inside ``folder`` (as stored, sub-folders included)."""
        lo, hi = self._below(folder)
        with self._locked_conn() as c:
            return [int(r[0]) for r in c.execute(
                "SELECT DISTINCT item_id FROM files WHERE path >= ? AND path < ?", (lo, hi))]

    def sources_in(self, folder: str) -> list[str]:
        """The ``new_src`` of the posts directly in ``folder`` (as stored): the subscriptions whose automatic updates
        brought them, seen or not ('' left out; v0.12 「文件夹改名…」 of a folder without an account record)."""
        if not self.has_new:
            return []
        with self._locked_conn() as c:
            return [str(r[0]) for r in c.execute(
                "SELECT DISTINCT new_src FROM items WHERE folder = ? AND new_src <> ''", (str(folder).rstrip("\\/"),))]

    def sources_by_folder(self) -> dict[str, list[str]]:
        """``{folder as stored: its sources_in() list}`` of every folder, from one read (v0.13 「重复作品」 asks about
        thousands of folders; ``items.folder`` has no index, so one ``sources_in`` costs a scan).  Read only."""
        if not self.has_new:
            return {}
        out: dict[str, list[str]] = {}
        with self._locked_conn() as c:
            for r in c.execute(
                    "SELECT DISTINCT folder, new_src FROM items WHERE new_src <> '' ORDER BY folder, new_src"):
                out.setdefault(str(r[0]), []).append(str(r[1]))
        return out

    def folders_of_src(self, src: str) -> list[str]:
        """The folders (as stored) of the posts whose ``new_src`` is ``src``, seen or not (v0.12 修改链接… to another
        account: the old account's folders record its id first)."""
        if not self.has_new or not src:
            return []
        with self._locked_conn() as c:
            return [str(r[0]) for r in c.execute(
                "SELECT DISTINCT folder FROM items WHERE new_src = ?", (str(src),))]

    def longest_path_under(self, folder: str) -> int:
        """The length of the longest stored file path inside ``folder`` (0 = none)."""
        lo, hi = self._below(folder)
        with self._locked_conn() as c:
            r = c.execute("SELECT MAX(length(path)) FROM files WHERE path >= ? AND path < ?",
                          (lo, hi)).fetchone()
        return int(r[0] or 0)

    def move_folders(self, moves: Iterable[tuple[str, str]], rename_author: bool = False) -> dict:
        """The folders ``old`` now live at ``new`` (``[(old, new)]``, ``old`` exactly as stored): every file below
        ``old`` and every post of ``old`` or one of its sub-folders gets the new path - ★ / 标签 / 「新」 / 下载时间
        stay with the rows.  ``rename_author``: posts directly in ``old`` whose author was its name take the new
        name.  All in one transaction: an error (e.g. a path the index already has) changes nothing and is raised.
        Returns ``{"posts", "files"}``."""
        by_old = {str(o).rstrip("\\/"): str(n).rstrip("\\/") for o, n in moves}
        by_old = {o: n for o, n in by_old.items() if o and n and o != n}
        n_files = 0
        if not by_old:
            return {"posts": 0, "files": 0}
        few = len(by_old) <= 20
        with self._wlock, self._locked_conn() as c:
            cache = int(c.execute("PRAGMA cache_size").fetchone()[0])
            auto = int(c.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
            c.execute("PRAGMA cache_size = -65536")       # 64 MB while the path index is rewritten (half the time)
            if few:
                c.execute("PRAGMA wal_autocheckpoint = 0")    # a rename returns at once, the next write checkpoints
            try:
                with c:
                    # posts (the folder column has no index of its own): a few folders through their files' paths,
                    # many in one pass over every post; updated by id
                    if few:
                        ids = sorted({r[0] for old in by_old for r in c.execute(
                            "SELECT DISTINCT item_id FROM files WHERE path >= ? AND path < ?", self._below(old))})
                        rows = [r for chunk in _chunks(ids) for r in c.execute(
                            f"SELECT id, folder FROM items WHERE id IN ({','.join('?' * len(chunk))})", chunk)]
                    else:
                        rows = c.execute("SELECT id, folder FROM items").fetchall()
                    posts, authors = [], []
                    for iid, folder in rows:
                        new = _moved_to(str(folder), by_old)
                        if new is None:
                            continue
                        posts.append((new, iid))
                        if rename_author and folder in by_old:          # directly in a renamed folder
                            authors.append((os.path.basename(new), iid, os.path.basename(folder)))
                    c.executemany("UPDATE items SET folder = ? WHERE id = ?", posts)
                    c.executemany("UPDATE items SET author = ? WHERE id = ? AND author = ?", authors)
                    for old, new in by_old.items():
                        lo, hi = self._below(old)
                        n_files += c.execute("UPDATE files SET path = ? || substr(path, ?) WHERE path >= ? AND "
                                             "path < ?", (new, len(old) + 1, lo, hi)).rowcount
            finally:
                c.execute(f"PRAGMA cache_size = {cache}")
                c.execute(f"PRAGMA wal_autocheckpoint = {auto}")
            if posts or n_files:
                self.revision += 1
        return {"posts": len(posts), "files": max(0, n_files)}

    def backup(self, dest: str | os.PathLike | None = None, keep: int = 3) -> Path:
        """A consistent copy of the index (SQLite online backup), by default ``library-backup-<time>.db`` next to
        it; only the newest ``keep`` such copies are kept.  Raises ``sqlite3.Error`` / ``OSError`` when it cannot be
        written."""
        if self.path == ":memory:":
            raise sqlite3.OperationalError("an in-memory index has no file to back up")
        src = Path(self.path)
        auto = dest is None
        out = Path(dest) if dest is not None else src.with_name(
            f"{src.stem}-backup-{time.strftime('%Y%m%d-%H%M%S')}{src.suffix or '.db'}")
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = durable.tmp_path(out)
        try:
            with self._wlock, self._locked_conn() as c:
                target = sqlite3.connect(str(tmp), timeout=10.0)
                try:
                    target.execute("PRAGMA busy_timeout=5000")
                    c.backup(target)
                finally:
                    target.close()
            durable._replace(tmp, out, durable.BACKGROUND_RETRIES, durable.BACKGROUND_MAX_WAIT)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        if auto and keep > 0:
            old = sorted(src.parent.glob(f"{src.stem}-backup-*{src.suffix or '.db'}"))
            for p in old[:-keep]:
                try:
                    p.unlink()                      # (our own copies of the index, nothing of the user's)
                except OSError:
                    pass
        return out

    # ------------------------------------------------------------------ 收藏不怕丢 (v0.13, core.userdata)
    def quick_check(self) -> str:
        """``PRAGMA quick_check``: "ok", or the first problem SQLite reports (a damaged page).  Raises
        ``sqlite3.DatabaseError`` when the file is no database at all (about 0.3 s for a 76 MB index)."""
        with self._locked_conn() as c:
            r = c.execute("PRAGMA quick_check(1)").fetchone()
        return str(r[0]) if r is not None else "ok"

    def user_data(self) -> list[dict]:
        """Every post with a ★, a tag or 「新」 - what an index rebuilt from the disk does not know: ``{"id",
        "platform", "work_id", "date", "folder", "favorite", "is_new", "new_src", "added_at", "tags", "names"}``
        (``tags`` sorted, ``names`` = the file names of the post, sorted)."""
        fav = "i.favorite" if self.has_favorite else "0"
        new = "i.is_new" if self.has_new else "0"
        src = "i.new_src" if self.has_new else "''"
        conds = ["EXISTS (SELECT 1 FROM tags t WHERE t.item_id = i.id)"]
        conds += ["i.favorite = 1"] if self.has_favorite else []
        conds += ["i.is_new = 1"] if self.has_new else []
        with self._locked_conn() as c:
            rows = c.execute(
                f"SELECT i.id, i.platform, i.work_id, i.date, i.folder, {fav} AS favorite, {new} AS is_new, "
                f"{src} AS new_src, i.added_at, (SELECT GROUP_CONCAT(t.tag, char(10)) FROM tags t WHERE t.item_id = i.id) "
                f"AS tags FROM items i WHERE {' OR '.join(conds)} ORDER BY i.id").fetchall()
        out = [dict(r) for r in rows]
        files = self.files_of_items([d["id"] for d in out])
        for d in out:
            d["tags"] = sorted((d["tags"] or "").split("\n"), key=str.casefold) if d["tags"] else []
            d["names"] = sorted({os.path.basename(str(f["path"])) for f in files.get(int(d["id"]), ())})
        return out

    def apply_user_data(self, posts: list[dict], needs_name: Callable[[dict], bool]) -> dict:
        """Import (only adds): every entry ``{"platform", "work_id", "date", "folder", "names", "favorite", "tags",
        "is_new", "new_src", "added_at"}`` gives the posts of the same platform + work id + date its ★ (on), its tags
        (added), 「新」 (on, ``new_src`` when the post has none) and the earlier 下载时间; an entry ``needs_name`` says
        so also has to share a file name with the post.  When the work is in several folders, only the copy whose folder
        ends with the entry's ``folder`` (relative to the download folder) gets it - all of them when none does (the
        author folder was renamed).  Nothing is taken away.  One transaction.  Returns ``{"entries", "matched": entries
        that found a post, "posts": posts that got a ★, a tag or 「新」 back (an earlier 下载时间 alone is taken
        quietly), "missed": entries without one}``."""
        entries = [p for p in posts if p.get("platform") and p.get("work_id") is not None]
        out = {"entries": len(entries), "matched": 0, "posts": 0, "missed": 0}
        if not entries:
            return out
        with self._wlock, self._locked_conn() as c:
            with c:
                hits: dict[int, list[tuple[int, str]]] = {}
                for i in range(0, len(entries), 300):           # one join per 300 entries (platform + work id index)
                    chunk = list(enumerate(entries[i:i + 300], i))
                    sql = (f"WITH e(k, platform, work_id, date) AS (VALUES {','.join(['(?,?,?,?)'] * len(chunk))}) "
                           "SELECT e.k, i.id, i.folder FROM e JOIN items i ON i.platform = e.platform "
                           "AND i.work_id = e.work_id AND i.date = e.date")
                    params = [x for k, p in chunk for x in (k, str(p["platform"]), str(p["work_id"]),
                                                            str(p.get("date") or ""))]
                    for k, iid, folder in c.execute(sql, params):
                        hits.setdefault(int(k), []).append((int(iid), str(folder)))
                checks = [k for k in hits if needs_name(entries[k])]
                names = self._names_of({i for k in checks for i, _f in hits[k]}) if checks else {}
                for k in checks:
                    want = {str(n).casefold() for n in entries[k].get("names") or ()}
                    hits[k] = [(i, f) for i, f in hits[k] if want & names.get(i, set())]
                for k, found in hits.items():
                    rel = os.path.normcase(os.path.normpath(str(entries[k].get("folder") or "")))
                    if len(found) > 1 and rel not in ("", "."):
                        def here(f: str, rel=rel) -> bool:
                            f = os.path.normcase(os.path.normpath(f))
                            return f == rel if os.path.isabs(rel) else (f + os.sep).endswith(os.sep + rel + os.sep)
                        hits[k] = [(i, f) for i, f in found if here(f)] or found
                hits = {k: [i for i, _f in v] for k, v in hits.items()}
                changed: set[int] = set()
                for k, ids in hits.items():
                    if not ids:
                        continue
                    out["matched"] += 1
                    p = entries[k]
                    for iid in ids:
                        n = 0
                        if p.get("favorite") and self.has_favorite:
                            n += c.execute("UPDATE items SET favorite = 1 WHERE id = ? AND favorite = 0",
                                           (iid,)).rowcount
                        for t in normalize_tags(p.get("tags") or ()):
                            n += c.execute("INSERT OR IGNORE INTO tags(item_id, tag) VALUES (?, ?)", (iid, t)).rowcount
                        if p.get("is_new") and self.has_new:
                            n += c.execute("UPDATE items SET is_new = 1 WHERE id = ? AND is_new = 0", (iid,)).rowcount
                        if p.get("new_src") and self.has_new:
                            n += c.execute("UPDATE items SET new_src = ? WHERE id = ? AND new_src = ''",
                                           (str(p["new_src"]), iid)).rowcount
                        at = float(p.get("added_at") or 0)
                        if at > 0:
                            # (v0.13 final review) only an earlier time than the file's 0.1 s rounding says, and not
                            # counted: an import of what is there already brings nothing back and changes nothing
                            c.execute("UPDATE items SET added_at = ? WHERE id = ? AND added_at > ?",
                                      (at, iid, at + ADDED_AT_SLACK))
                        if n > 0:
                            changed.add(iid)
                out["missed"] = len(entries) - out["matched"]
                out["posts"] = len(changed)
            if changed:
                self.revision += 1
        return out

    def _names_of(self, item_ids: set[int]) -> dict[int, set[str]]:
        """``{item id: its file names, lower case}``."""
        out: dict[int, set[str]] = {}
        for iid, fl in self.files_of_items(sorted(item_ids)).items():
            out[iid] = {os.path.basename(str(f["path"])).casefold() for f in fl}
        return out

    # ------------------------------------------------------------------ 来自订阅 / 重复作品 (v0.11)
    def subscription_sources(self) -> list[dict]:
        """The subscriptions whose automatic updates brought posts (``new_src``), most posts first:
        ``[{"src", "posts", "new", "author", "platform"}]`` - ``author`` / ``platform`` of the author folder with
        the most of those posts (a readable label).  Cached per revision."""
        if not self.has_new:
            return []

        def compute() -> list[dict]:
            agg: dict[str, dict] = {}
            with self._locked_conn() as c:
                for r in c.execute(
                        "SELECT new_src, platform, author, COUNT(*) AS n, SUM(is_new) AS nn FROM items "
                        "WHERE new_src <> '' GROUP BY new_src, platform, author"):
                    a = agg.setdefault(r["new_src"], {"src": r["new_src"], "posts": 0, "new": 0, "author": "",
                                                      "platform": "", "top": -1})
                    a["posts"] += int(r["n"])
                    a["new"] += int(r["nn"] or 0)
                    if int(r["n"]) > a["top"]:
                        a["top"], a["author"], a["platform"] = int(r["n"]), r["author"], r["platform"]
            out = sorted(agg.values(), key=lambda a: (-a["posts"], a["src"]))
            for a in out:
                del a["top"]
            return out

        return [dict(x) for x in self._cached(("sources",), compute)]

    def folders(self) -> list[str]:
        """Every distinct post folder of the index (cached per revision)."""
        def compute() -> list[str]:
            with self._locked_conn() as c:
                return [r[0] for r in c.execute("SELECT DISTINCT folder FROM items")]
        return list(self._cached(("folders",), compute))

    def duplicate_groups(self, limit: int = 2000, names: bool = False) -> list[list[dict]]:
        """The same work (platform + work id + date) in more than one folder - an author renamed, another
        download folder, a manual copy: ``[[copy, copy, ...], ...]``, the group with the latest download first,
        copies newest download first.  A copy: ``{"id", "platform", "work_id", "author", "folder", "date",
        "added_at", "n_files", "size", "first_file"}``.  Only posts with an engine-style name (a date) and a work
        id of at least 3 characters count; Instagram / Threads copies must also share a file name (a shortcode
        with its own "_" is cut short by ``parse_stem``, so different posts can share that id).
        v0.13 ``names``: every copy keeps ``"names"``, the set of its file names (lower case) - 「重复作品」 checks
        whether the copy in use has every file of the others - and ``"paths"`` (its files as stored: the window looks
        which of them are on disk now, v0.13 final review)."""
        with self._locked_conn() as c:
            # (platform, work id) walks the UNIQUE(platform, work_id, folder) index; the date is compared below
            keys = [(r[0], r[1]) for r in c.execute(
                "SELECT platform, work_id FROM items WHERE length(work_id) >= 3 GROUP BY platform, work_id "
                "HAVING COUNT(*) > 1 LIMIT ?", (int(limit),))]
            if not keys:
                return []
            wanted = set(keys)
            groups: dict[tuple, list[dict]] = {}
            for chunk in _chunks(sorted({w for _p, w in keys})):
                for r in c.execute(
                        f"SELECT i.id, i.platform, i.work_id, i.author, i.folder, i.date, i.added_at, "
                        f"COUNT(f.id) AS n_files, COALESCE(SUM(f.size), 0) AS size, MIN(f.path) AS first_file, "
                        f"GROUP_CONCAT(f.path, char(10)) AS paths "
                        f"FROM items i JOIN files f ON f.item_id = i.id "
                        f"WHERE i.work_id IN ({','.join('?' * len(chunk))}) AND i.date <> '' GROUP BY i.id", chunk):
                    if (r["platform"], r["work_id"]) in wanted:
                        d = dict(r)
                        d["paths"] = [p for p in str(d.pop("paths") or "").split("\n") if p]
                        d["names"] = {p.replace("\\", "/").rsplit("/", 1)[-1].casefold() for p in d["paths"]}
                        groups.setdefault((d["platform"], d["work_id"], d["date"]), []).append(d)
        out = []
        for (platform, _w, _d), copies in groups.items():
            for g in (_linked_by_names(copies) if platform in _SPLIT_ID_PLATFORMS else [copies]):
                g = _one_per_folder(g)
                if len(g) > 1:
                    g.sort(key=lambda d: (-float(d["added_at"] or 0), -int(d["id"])))
                    out.append(g)
        for g in out if not names else ():
            for d in g:
                d.pop("names", None)
                d.pop("paths", None)
        out.sort(key=lambda g: (-float(g[0]["added_at"] or 0), g[0]["platform"], g[0]["work_id"]))
        return out

    def row(self, item_id: int) -> Optional[dict]:
        """One post with the same columns as a :meth:`search` row (all its files counted), or None."""
        sql = (f"SELECT {self._item_cols()}, COUNT(f.id) AS n_files, COALESCE(SUM(f.size), 0) AS size, "
               f"MIN(f.path) AS first_file, MIN(CASE WHEN f.kind = 'image' THEN f.path END) AS first_image, "
               f"MIN(CASE WHEN f.kind = 'video' THEN f.path END) AS first_video, "
               f"GROUP_CONCAT(DISTINCT f.kind) AS kinds "
               f"FROM items i JOIN files f ON f.item_id = i.id WHERE i.id = ? GROUP BY i.id")
        with self._locked_conn() as c:
            r = c.execute(sql, (int(item_id),)).fetchone()
        return dict(r) if r is not None else None

    # ------------------------------------------------------------------ bulk file operations (v0.8: 回收站 / 导出)
    def item_ids(self, platform: Optional[str] = None, author: Optional[str] = None) -> list[int]:
        """Ids of every post (of one platform / one author folder), newest first."""
        conds, params = platform_filter(platform)
        if author is not None:
            site, author = split_author_filter(author)
            if site:
                conds.extend(["i.platform='sites'", "og_site(i.folder)=?"])
                params.append(site)
            conds.append("i.author = ?")
            params.append(author)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        with self._locked_conn() as c:
            return [int(r[0]) for r in c.execute(
                f"SELECT id FROM items i{where} ORDER BY date DESC, id DESC", params)]

    def items_by_id(self, item_ids: Iterable[int]) -> list[dict]:
        """The item columns of the given posts (no file aggregation), in the order given; unknown ids skipped."""
        ids = self._ids(item_ids)
        found: dict[int, dict] = {}
        with self._locked_conn() as c:
            for chunk in _chunks(ids):
                for r in c.execute(f"SELECT id, platform, author, work_id, date, url, caption, folder FROM items "
                                   f"WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                    found[int(r["id"])] = dict(r)
        return [found[i] for i in ids if i in found]

    def files_of_items(self, item_ids: Iterable[int]) -> dict[int, list[dict]]:
        """``{item_id: [file rows sorted by path]}`` for many posts at once (chunked ``IN`` queries)."""
        ids = self._ids(item_ids)
        out: dict[int, list[dict]] = {i: [] for i in ids}
        with self._locked_conn() as c:
            for chunk in _chunks(ids):
                for r in c.execute(f"SELECT id, item_id, path, size, ext, kind, mtime FROM files WHERE item_id IN "
                                   f"({','.join('?' * len(chunk))}) ORDER BY item_id, path", chunk):
                    out[int(r["item_id"])].append(dict(r))
        return out

    def items_usage(self, item_ids: Iterable[int]) -> dict:
        """``{"posts", "files", "bytes"}`` over *all* files of the given posts (whatever the kind filter)."""
        ids = self._ids(item_ids)
        posts = files = size = 0
        with self._locked_conn() as c:
            for chunk in _chunks(ids):
                p, f, b = c.execute(f"SELECT COUNT(DISTINCT item_id), COUNT(*), COALESCE(SUM(COALESCE(size, 0)), 0) "
                                    f"FROM files WHERE item_id IN ({','.join('?' * len(chunk))})", chunk).fetchone()
                posts, files, size = posts + int(p), files + int(f), size + int(b)
        return {"posts": posts, "files": files, "bytes": size}

    def forget_files(self, paths: Iterable[str]) -> dict:
        """Drop the file rows of ``paths`` (they were moved to the recycle bin / are gone) and every post left
        without files (its tags go with it: ``ON DELETE CASCADE``).  Returns ``{"files", "items"}`` removed."""
        plist = list(dict.fromkeys(str(p) for p in paths))
        if not plist:
            return {"files": 0, "items": 0}
        n_files = n_items = 0
        with self._wlock, self._locked_conn() as c:
            with c:
                touched: set[int] = set()
                for chunk in _chunks(plist):
                    marks = ",".join("?" * len(chunk))
                    touched.update(int(r[0]) for r in c.execute(
                        f"SELECT DISTINCT item_id FROM files WHERE path IN ({marks})", chunk))
                    n_files += c.execute(f"DELETE FROM files WHERE path IN ({marks})", chunk).rowcount
                for chunk in _chunks(sorted(touched)):
                    n_items += c.execute(
                        f"DELETE FROM items WHERE id IN ({','.join('?' * len(chunk))}) AND NOT EXISTS "
                        f"(SELECT 1 FROM files f WHERE f.item_id = items.id)", chunk).rowcount
            if n_files or n_items:
                self.revision += 1
        return {"files": max(0, n_files), "items": max(0, n_items)}

    # ------------------------------------------------------------------ storage usage (maintenance dialog)
    def total_bytes(self) -> int:
        """Sum of all indexed file sizes in bytes (cached per revision)."""
        def compute() -> int:
            with self._locked_conn() as c:
                return int(c.execute("SELECT COALESCE(SUM(size), 0) FROM files").fetchone()[0])
        return int(self._cached(("total_bytes",), compute))

    def usage(self, group_by: str = "platform", platform: Optional[str] = None, limit: int = 200,
              author: Optional[str] = None) -> list[dict]:
        """Storage usage grouped by ``"platform"`` / ``"author"`` / ``"kind"`` (FILE_KINDS).

        Rows ``{"name", "files", "bytes", "posts", "last"}`` sorted by bytes desc (``last`` = newest post
        date ``YYYYMMDD`` or ``""``); ``platform`` narrows author / kind rows to one platform, ``author``
        (v0.8, 按作者删除) narrows them to one author folder (then ``usage("author", p, author=a)`` is one
        row, whatever its rank).  A NULL / missing size counts as 0 bytes."""
        if group_by not in USAGE_GROUPS:
            raise ValueError(f"group_by must be one of {USAGE_GROUPS}, not {group_by!r}")
        return [dict(r) for r in self._cached(("usage", group_by, platform or "", int(limit), author),
                                              lambda: self._usage(group_by, platform, limit, author))]

    def _usage(self, group_by: str, platform: Optional[str], limit: int, author: Optional[str] = None) -> list[dict]:
        col = "f.kind" if group_by == "kind" else f"i.{group_by}"
        conds, params = platform_filter(platform) if group_by != "platform" else ([], [])
        if author is not None and group_by != "platform":
            site, author = split_author_filter(author)
            if site:
                conds.extend(["i.platform='sites'", "og_site(i.folder)=?"])
                params.append(site)
            conds.append("i.author = ?")
            params.append(author)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        sql = (f"SELECT {col} AS name, COUNT(f.id) AS files, COALESCE(SUM(COALESCE(f.size, 0)), 0) AS bytes, "
               f"COUNT(DISTINCT i.id) AS posts, COALESCE(MAX(i.date), '') AS last "
               f"FROM files f JOIN items i ON i.id = f.item_id{where} "
               f"GROUP BY {col} ORDER BY bytes DESC, name LIMIT ?")
        with self._locked_conn() as c:
            rows = c.execute(sql, (*params, int(limit))).fetchall()
        return [{"name": r["name"] or "", "files": int(r["files"]), "bytes": int(r["bytes"]),
                 "posts": int(r["posts"]), "last": r["last"] or ""} for r in rows]


# ======================================================================= background indexer
class AsyncIndexer:
    """Feeds paths from the scheduler's ``on_file`` callback to ``Library.add_file`` on one background thread.

    A media file whose caption ``.txt`` is not there yet (the worker writes it independently) is indexed
    at once and re-indexed once after ``retry_after`` seconds so the caption gets attached.

    v0.9: ``push(path, new=True, src=key)`` marks the post 「新」 (``Library.add_file(new=True)``); only the
    first attempt carries the mark - the caption retry must not make a post new again that the user opened
    in between.
    """

    def __init__(self, lib: Library, root: Optional[Callable[[], str]] = None, retry_after: float = 1.0):
        self.lib = lib
        self.root = root
        self.retry_after = retry_after
        self._q: "queue.Queue[tuple[str, int, bool, str]]" = queue.Queue()
        self._stop = threading.Event()
        self._go = threading.Event()        # v0.12: cleared while the index is being rewritten (pause / resume)
        self._go.set()
        self._timers: set[threading.Timer] = set()
        self._timer_lock = threading.Lock()
        self.processed = 0
        self.errors = 0
        self.marked = 0                     # files whose post was marked 「新」 (tests / diagnostics)
        self._thread = threading.Thread(target=self._loop, daemon=True, name="og-library-index")
        self._thread.start()

    def push(self, path: str, attempt: int = 0, new: bool = False, src: str = "") -> None:
        if path and not self._stop.is_set():
            self._q.put((str(path), attempt, bool(new) and attempt == 0, str(src or "")))

    def stop(self) -> None:
        self._stop.set()
        self._go.set()
        with self._timer_lock:
            timers = tuple(self._timers)
            self._timers.clear()
        for t in timers:
            t.cancel()
        self._q.put(("", -1, False, ""))
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)

    def pause(self) -> None:
        """Hold every queued file until :meth:`resume` (nothing is lost; the one being indexed finishes)."""
        self._go.clear()

    def resume(self) -> None:
        self._go.set()

    @property
    def paused(self) -> bool:
        return not self._go.is_set()

    def idle(self) -> bool:
        return self._q.empty()

    def _schedule_retry(self, path: str) -> None:
        holder: list[threading.Timer] = []

        def _fire() -> None:
            with self._timer_lock:
                for item in holder:
                    self._timers.discard(item)
            self.push(path, 1)

        t = threading.Timer(self.retry_after, _fire)
        t.daemon = True
        holder.append(t)
        with self._timer_lock:
            if self._stop.is_set():
                return
            self._timers.add(t)
        t.start()

    def _loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    path, attempt, new, src = self._q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if attempt < 0 or not path:
                    continue
                self._go.wait()
                if self._stop.is_set():
                    break
                try:
                    root = self.root() if self.root else None
                    r = self.lib.add_file(path, root=root, new=new, src=src)
                    self.processed += 1
                    if r and r.get("marked"):
                        self.marked += 1
                    if r and attempt == 0 and not r["caption"] and not path.lower().endswith(".txt"):
                        self._schedule_retry(path)
                except Exception:  # noqa: BLE001 - indexing must never disturb downloads
                    self.errors += 1
        finally:
            self.lib.close()
