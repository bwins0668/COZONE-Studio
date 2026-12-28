"""Comic shelf, reading progress and downloaded chapters: ``comic_state.db`` (v0.93).  Pictures are never stored."""
from __future__ import annotations

import atexit
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import threading
import time
import weakref

from . import db_pool_tuning
from . import settings as _settings
from .comic_models import ComicItem

DB_NAME = "comic_state.db"
VERSION = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS prefs(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shelf(source TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, cover TEXT NOT NULL,
  subtitle TEXT NOT NULL, added REAL NOT NULL, PRIMARY KEY(source, id));
CREATE TABLE IF NOT EXISTS progress(source TEXT NOT NULL, id TEXT NOT NULL, chapter TEXT NOT NULL,
  chapter_title TEXT NOT NULL, page INTEGER NOT NULL, pages INTEGER NOT NULL, mode TEXT NOT NULL,
  rtl INTEGER NOT NULL, at REAL NOT NULL, PRIMARY KEY(source, id));
CREATE TABLE IF NOT EXISTS downloads(chapter TEXT PRIMARY KEY, comic TEXT NOT NULL, title TEXT NOT NULL,
  pages INTEGER NOT NULL, root TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_comic_downloads_comic_at ON downloads(comic, at);
"""

_COMIC_STORES_LOCK = threading.Lock()
_LIVE_COMIC_STORES: weakref.WeakSet[ComicStore] = weakref.WeakSet()


def _norm_comic_path_key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _close_all_comic_stores() -> None:
    with _COMIC_STORES_LOCK:
        stores = list(_LIVE_COMIC_STORES)
    for st in stores:
        try:
            st.close()
        except Exception:
            pass


def detach_live_comic_stores_for_path(db_path: Path | str | None = None) -> int:
    """Detach live ``ComicStore`` instances matching ``db_path`` (or all if None) for hot DB replacement."""
    target_key: str | None = None
    target_dir_db_key: str | None = None
    if db_path is not None:
        p = Path(db_path)
        target_key = _norm_comic_path_key(p)
        if p.name.lower() != DB_NAME.lower():
            target_dir_db_key = _norm_comic_path_key(p / DB_NAME)

    with _COMIC_STORES_LOCK:
        stores = list(_LIVE_COMIC_STORES)
    detached = 0
    for st in stores:
        if target_key is not None:
            st_db_key = st._db_key
            st_dir_key = _norm_comic_path_key(st.path.parent)
            if (
                st_db_key != target_key
                and st_dir_key != target_key
                and (target_dir_db_key is None or st_db_key != target_dir_db_key)
            ):
                continue
        try:
            if st.detach_for_hot_replace():
                detached += 1
        except Exception:
            pass
    return detached


atexit.register(_close_all_comic_stores)


@dataclass(frozen=True)
class Progress:
    chapter: str
    chapter_title: str
    page: int
    pages: int
    mode: str
    rtl: bool
    at: float


@dataclass(frozen=True)
class Download:
    chapter: str
    comic: str
    title: str
    pages: int
    root: str


@dataclass(frozen=True)
class ShelfEntry:
    item: ComicItem
    added: float
    last_read: float


_SIDECARS = ("", "-wal", "-shm", "-journal")


def _set_aside(path: Path) -> None:
    """A damaged file is renamed, never deleted (an own name: 'library-damaged-' is the library's restore list)."""
    stamp, n = time.strftime("%Y%m%d-%H%M%S"), 1
    while True:
        dest = path.with_name(f"comic-damaged-{stamp}{'' if n == 1 else f'-{n}'}.db")
        if not any(Path(f"{dest}{s}").exists() for s in _SIDECARS):
            break
        n += 1
    renamed: list[tuple[str, str]] = []
    try:
        src_main, dst_main = str(path), str(dest)
        os.rename(src_main, dst_main)
        renamed.append((src_main, dst_main))
        for s in _SIDECARS[1:]:
            src = f"{path}{s}"
            if Path(src).exists():
                dst = f"{dest}{s}"
                os.rename(src, dst)
                renamed.append((src, dst))
    except OSError:
        for src, dst in reversed(renamed):
            try:
                os.rename(dst, src)
            except OSError:
                pass
        raise


class ComicStore:
    """Every call opens and closes its own connection.  ``problem`` != '': nothing is saved, the reader still works."""

    def __init__(self, base: Path | None = None):
        self._lock = threading.RLock()
        self.path = Path(base if base is not None else _settings.app_dir()) / DB_NAME
        self._db_key = _norm_comic_path_key(self.path)
        self.problem = ""
        with _COMIC_STORES_LOCK:
            _LIVE_COMIC_STORES.add(self)
        try:
            with self._lock:
                self._prepare()
        except sqlite3.DatabaseError as e:
            if isinstance(e, sqlite3.OperationalError) and "malformed" not in str(e):
                self.problem = "漫画记录暂时打不开，这次不保存进度"
                return
            try:
                with self._lock:
                    _set_aside(self.path)
                    self._prepare()
            except (OSError, sqlite3.Error):
                self.problem = "漫画记录已损坏，这次不保存进度"
        except OSError:
            self.problem = "漫画记录暂时打不开，这次不保存进度"

    @contextmanager
    def _db(self):
        with self._lock:
            c = sqlite3.connect(self.path, timeout=3, check_same_thread=False)
            registered = False
            try:
                c.execute("PRAGMA busy_timeout=3000")
                c.execute("PRAGMA temp_store=MEMORY")
                c.execute(f"PRAGMA cache_size=-{db_pool_tuning.DEFAULT_CACHE_KIB}")
                c.execute(f"PRAGMA mmap_size={db_pool_tuning.SECONDARY_MMAP_BYTES}")
                db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.register(c, "comic", lock=self._lock)
                registered = True
                with c:
                    yield c
            finally:
                if registered:
                    db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.unregister(c)
                db_pool_tuning.close_connection_safely(c, checkpoint_truncate=False)

    def detach_for_hot_replace(self) -> bool:
        """Wait for active operations, drain/truncate WAL sidecars, and prepare for hot DB replacement."""
        with self._lock:
            wal_path = Path(f"{self.path}-wal")
            try:
                has_db = self.path.is_file()
                has_wal = wal_path.is_file()
            except OSError:
                return False
            if not has_db and not has_wal:
                return False
            if has_db and has_wal:
                c: sqlite3.Connection | None = None
                try:
                    c = sqlite3.connect(self.path, timeout=0.0, check_same_thread=False)
                    db_pool_tuning.close_connection_safely(c, checkpoint_truncate=True)
                    c = None
                except (sqlite3.Error, OSError):
                    if c is not None:
                        db_pool_tuning.close_connection_safely(c, checkpoint_truncate=False)
            self.problem = ""
            return True

    def close(self) -> None:
        """Best-effort non-blocking WAL truncation on close (gracefully degrades on readonly/busy)."""
        with self._lock:
            wal_path = Path(f"{self.path}-wal")
            try:
                if not self.path.is_file() or not wal_path.is_file():
                    return
            except OSError:
                return
            c: sqlite3.Connection | None = None
            try:
                c = sqlite3.connect(self.path, timeout=0.0, check_same_thread=False)
                db_pool_tuning.close_connection_safely(c, checkpoint_truncate=True)
                c = None
            except (sqlite3.Error, OSError):
                if c is not None:
                    db_pool_tuning.close_connection_safely(c, checkpoint_truncate=False)

    def _prepare(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as c:
            version = c.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                self.problem = "漫画记录由更新的版本写入，这次不保存进度"
                return
            c.execute("PRAGMA journal_mode=WAL")
            if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("malformed")
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    c.execute(statement)
            if version != VERSION:
                c.execute(f"PRAGMA user_version={VERSION}")

    def _write(self, sql: str, values: tuple) -> bool:
        if self.problem:
            return False
        try:
            with self._db() as c:
                c.execute(sql, values)
            return True
        except sqlite3.Error:
            return False

    def _read(self, sql: str, values: tuple = ()) -> list[tuple]:
        if self.problem:
            return []
        try:
            with self._db() as c:
                return c.execute(sql, values).fetchall()
        except sqlite3.Error:
            return []

    def pref(self, key: str, default: str = "") -> str:
        rows = self._read("SELECT value FROM prefs WHERE key=?", (key,))
        return rows[0][0] if rows else default

    def set_pref(self, key: str, value: str) -> bool:
        return self._write("INSERT OR REPLACE INTO prefs VALUES(?,?)", (key, value))

    def add(self, item: ComicItem) -> bool:
        return self._write("INSERT INTO shelf VALUES(?,?,?,?,?,?) ON CONFLICT(source, id) DO UPDATE SET "
                           "title=excluded.title, cover=excluded.cover, subtitle=excluded.subtitle",
                           (item.source, item.id, item.title, item.cover, item.subtitle, time.time()))

    def remove(self, source: str, comic_id: str) -> bool:
        """Off the shelf; files and progress stay."""
        return self._write("DELETE FROM shelf WHERE source=? AND id=?", (source, comic_id))

    def on_shelf(self, source: str, comic_id: str) -> bool:
        return bool(self._read("SELECT 1 FROM shelf WHERE source=? AND id=?", (source, comic_id)))

    def shelf_entries(self) -> list[ShelfEntry]:
        rows = self._read(
            "SELECT s.source, s.id, s.title, s.cover, s.subtitle, p.chapter_title, p.page, p.pages, s.added, p.at "
            "FROM shelf s LEFT JOIN progress p ON p.source=s.source AND p.id=s.id "
            "ORDER BY COALESCE(p.at, s.added) DESC LIMIT 2000"
        )
        return [
            ShelfEntry(
                ComicItem(r[0], r[1], r[2], r[3], f"{r[5]}  {r[6] + 1}/{r[7]}" if r[5] is not None else r[4]),
                float(r[8] or 0.0),
                float(r[9]) if r[9] is not None else 0.0,
            )
            for r in rows
        ]

    def shelf(self) -> list[ComicItem]:
        return [e.item for e in self.shelf_entries()]

    def spread_offset(self, source: str, comic_id: str) -> bool:
        return self.pref(f"spread_offset:{source}:{comic_id}", "0") == "1"

    def set_spread_offset(self, source: str, comic_id: str, enabled: bool) -> bool:
        return self.set_pref(f"spread_offset:{source}:{comic_id}", "1" if enabled else "0")

    def latest_marker(self, source: str, comic_id: str) -> str:
        return self.pref(f"latest_chapter:{source}:{comic_id}", "")

    def set_latest_marker(self, source: str, comic_id: str, marker: str) -> bool:
        return self.set_pref(f"latest_chapter:{source}:{comic_id}", marker)

    def has_update(self, source: str, comic_id: str) -> bool:
        return self.pref(f"has_update:{source}:{comic_id}", "0") == "1"

    def set_has_update(self, source: str, comic_id: str, updated: bool) -> bool:
        return self.set_pref(f"has_update:{source}:{comic_id}", "1" if updated else "0")

    def save_progress(self, source: str, comic_id: str, chapter: str, chapter_title: str, page: int, pages: int,
                      mode: str, rtl: bool) -> bool:
        return self._write("INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?,?,?,?)",
                           (source, comic_id, chapter, chapter_title, page, pages, mode, int(rtl), time.time()))

    def progress(self, source: str, comic_id: str) -> Progress | None:
        rows = self._read("SELECT chapter, chapter_title, page, pages, mode, rtl, at FROM progress WHERE source=? AND id=?",
                          (source, comic_id))
        return Progress(*rows[0][:5], bool(rows[0][5]), rows[0][6]) if rows else None

    def add_download(self, d: Download) -> bool:
        return self._write("INSERT OR REPLACE INTO downloads VALUES(?,?,?,?,?,?)",
                           (d.chapter, d.comic, d.title, d.pages, d.root, time.time()))

    def drop_download(self, chapter: str) -> bool:
        return self._write("DELETE FROM downloads WHERE chapter=?", (chapter,))

    def downloads(self, comic: str) -> list[Download]:
        return [Download(*r) for r in self._read(
            "SELECT chapter, comic, title, pages, root FROM downloads WHERE comic=? ORDER BY at", (comic,))]

    def download(self, chapter: str) -> Download | None:
        rows = self._read("SELECT chapter, comic, title, pages, root FROM downloads WHERE chapter=?", (chapter,))
        return Download(*rows[0]) if rows else None
