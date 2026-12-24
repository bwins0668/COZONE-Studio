"""Thread-safe SQLite WAL persistence layer for the ebook library (``ebook_library.db``)."""
from __future__ import annotations

import atexit
from collections import OrderedDict
from collections.abc import Callable, Iterable
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, TypeVar
import weakref

from . import settings as _settings
from . import sqlite_base as _sqlite_base
from .ebook_ast import (
    ANNOTATION_COLORS,
    AnnotationItem,
    BookDocument,
    BookMetadata,
    ChapterNode,
    normalize_category_key,
)

_log = logging.getLogger("cozone.ebook_store")

EBOOK_DB_FILENAME = "ebook_library.db"
SQLITE_BUSY_TIMEOUT_MS = _sqlite_base.DEFAULT_BUSY_TIMEOUT_MS
DEFAULT_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_LOCK_RETRY_TIMEOUT_SEC = _sqlite_base.DEFAULT_LOCK_RETRY_TIMEOUT_SEC
_MAX_COVER_READ_BYTES = 16 * 1024 * 1024
_MAX_SHARED_STORE_CACHE = 64

_T = TypeVar("_T")

_STORES_LOCK = threading.Lock()
_LIVE_EBOOK_STORES: weakref.WeakSet[EbookStore] = weakref.WeakSet()

_SHARED_STORES_LOCK = threading.Lock()
_SHARED_EBOOK_STORES: OrderedDict[str, EbookStore] = OrderedDict()

_SQLITE_MAGIC = _sqlite_base.SQLITE_MAGIC
_WS_RE = re.compile(r"\s+")

_norm_path_key = _sqlite_base.norm_db_path_key
_db_init_lock = _sqlite_base.get_db_init_lock
_is_locked_sqlite_error = _sqlite_base.is_locked_sqlite_error
_is_corrupt_sqlite_error = _sqlite_base.is_corrupt_sqlite_error
_exec = _sqlite_base.exec_sql
_query_one = _sqlite_base.query_one
_query_all = _sqlite_base.query_all
_has_invalid_sqlite_header = _sqlite_base.has_invalid_sqlite_header
_abort_corrupt_conn = _sqlite_base.abort_corrupt_conn
_close_healthy_conn = _sqlite_base.close_healthy_conn


def _close_all_ebook_stores() -> None:
    with _SHARED_STORES_LOCK:
        shared = list(_SHARED_EBOOK_STORES.values())
        _SHARED_EBOOK_STORES.clear()
    with _STORES_LOCK:
        live = list(_LIVE_EBOOK_STORES)
    seen: set[int] = set()
    for st in (*shared, *live):
        ident = id(st)
        if ident in seen:
            continue
        seen.add(ident)
        try:
            st.close()
        except Exception:
            pass


atexit.register(_close_all_ebook_stores)


def _retry_locked_op(conn: sqlite3.Connection, fn: Callable[[sqlite3.Connection], _T]) -> _T:
    return _sqlite_base.retry_locked_op(conn, fn, timeout_sec=_LOCK_RETRY_TIMEOUT_SEC)


def _quarantine_corrupt_ebook_db(db_path: Path) -> Path | None:
    """Move a corrupt SQLite DB (and any ``-wal``/``-shm``/``-journal`` sidecars) aside with
    a ``.corrupt-<timestamp>`` suffix, never deleting or overwriting existing files.
    """
    return _sqlite_base.quarantine_corrupt_db(db_path, style="dash", logger=_log)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_json_str_list(raw: object) -> list[str]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        val = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(val, list):
        return []
    return [str(x).strip() for x in val if x is not None and str(x).strip()]


def _parse_json_int_list(raw: object) -> list[int]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        val = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(val, list):
        return []
    out: set[int] = set()
    for item in val:
        try:
            iv = int(item)
        except (TypeError, ValueError):
            continue
        if iv >= 0:
            out.add(iv)
    return sorted(out)


def _detect_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return "image/jpeg"


def _fallback_book_id(meta: BookMetadata) -> str:
    if hasattr(meta, "stable_book_id") and callable(meta.stable_book_id):
        bid = str(meta.stable_book_id() or "").strip()
        if bid:
            return bid
    raw = "\x1f".join(
        (
            str(getattr(meta, "isbn", "") or "").strip().lower(),
            str(getattr(meta, "source_id", "") or "").strip().lower(),
            str(getattr(meta, "source_url", "") or "").strip(),
            str(getattr(meta, "title", "") or "").strip().lower(),
        )
    )
    return hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()[:24]


_JOINED_BOOKS_SELECT = """
SELECT
    b.*,
    COALESCE(rp.progress_pct, 0.0) AS progress_pct,
    COALESCE(rp.chapter_index, 0) AS chapter_index,
    COALESCE(rp.page_index, 0) AS page_index,
    COALESCE(rp.total_pages, 0) AS progress_total_pages,
    COALESCE(rp.char_offset, 0) AS char_offset,
    COALESCE(rp.scroll_ratio, 0.0) AS scroll_ratio,
    COALESCE(rp.layout_mode, 'dual') AS layout_mode,
    COALESCE(rp.zoom_factor, 1.0) AS zoom_factor,
    COALESCE(rp.reading_seconds, 0) AS reading_seconds,
    COALESCE(rp.updated_at, 0.0) AS progress_updated_at,
    COALESCE(cc.cached_cnt, 0) AS cached_chapter_count,
    COALESCE(bcs.state, '') AS cache_state,
    COALESCE(bcs.failed_json, '[]') AS cache_failed_json,
    COALESCE(bcs.total_count, 0) AS cache_total_count,
    COALESCE(bcs.last_error, '') AS cache_last_error
FROM books b
LEFT JOIN reading_progress rp ON rp.book_id = b.book_id
LEFT JOIN (
    SELECT book_id, COUNT(*) AS cached_cnt
    FROM book_chapters
    WHERE LENGTH(TRIM(content_text)) > 0 OR LENGTH(TRIM(content_html)) > 0
    GROUP BY book_id
) cc ON cc.book_id = b.book_id
LEFT JOIN book_cache_state bcs ON bcs.book_id = b.book_id
"""


def _row_to_book_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    authors = _parse_json_str_list(d.get("authors_json"))
    tags = _parse_json_str_list(d.get("tags_json"))
    cached_cnt = int(d.get("cached_chapter_count") or 0)
    provider_id = str(d.get("provider_id") or "")
    fmt = str(d.get("format") or "")
    cache_total = int(d.get("cache_total_count") or 0)
    d["authors"] = authors
    d["author"] = "、".join(authors) or "佚名"
    d["tags"] = tags
    d["source_id"] = provider_id
    d["format_name"] = fmt
    d["is_favorite"] = bool(d.get("is_favorite"))
    d["file_size"] = int(d.get("file_size") or 0)
    d["total_chapters"] = max(int(d.get("total_chapters") or 0), cache_total)
    d["total_pages"] = int(d.get("total_pages") or 0)
    d["word_count"] = int(d.get("word_count") or 0)
    d["added_at"] = float(d.get("added_at") or 0.0)
    d["last_opened_at"] = float(d.get("last_opened_at") or 0.0)
    d["progress_pct"] = float(d.get("progress_pct") or 0.0)
    d["chapter_index"] = int(d.get("chapter_index") or 0)
    d["page_index"] = int(d.get("page_index") or 0)
    d["char_offset"] = int(d.get("char_offset") or 0)
    d["scroll_ratio"] = float(d.get("scroll_ratio") or 0.0)
    d["layout_mode"] = str(d.get("layout_mode") or "dual")
    d["reading_seconds"] = int(d.get("reading_seconds") or 0)
    d["progress_updated_at"] = float(d.get("progress_updated_at") or 0.0)
    d["cached_chapter_count"] = cached_cnt
    d["cached_chapters"] = cached_cnt
    d["cache_state"] = str(d.get("cache_state") or "")
    d["cache_failed_indices"] = _parse_json_int_list(d.get("cache_failed_json"))
    d["cache_last_error"] = str(d.get("cache_last_error") or "")
    return d


class EbookStore:
    """Thread-safe SQLite WAL persistence layer for books, chapters, reading progress,
    bookmarks, annotations, collections, cache budget entries, and reader preferences.
    """

    def __init__(self, base_dir: Path | str | None = None, *, db_path: Path | str | None = None) -> None:
        if db_path is not None:
            resolved_db = Path(db_path)
            self._dir = resolved_db.parent
            self.db_path = resolved_db
        elif base_dir is not None:
            p = Path(base_dir)
            if not p.is_dir() and (p.is_file() or p.suffix.lower() in (".db", ".sqlite", ".sqlite3")):
                self._dir = p.parent
                self.db_path = p
            else:
                self._dir = p
                self.db_path = self._dir / EBOOK_DB_FILENAME
        else:
            self._dir = Path(_settings.app_dir())
            self.db_path = self._dir / EBOOK_DB_FILENAME

        self.path = self.db_path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self.last_quarantined_path: Path | None = None
        with _STORES_LOCK:
            _LIVE_EBOOK_STORES.add(self)
        self._ensure_schema()

    def _open_raw_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _configure_and_create_schema(conn: sqlite3.Connection) -> None:
        _sqlite_base.configure_sqlite_pragmas(
            conn,
            busy_timeout_ms=SQLITE_BUSY_TIMEOUT_MS,
            foreign_keys=True,
            temp_store_memory=True,
            retry_timeout_sec=_LOCK_RETRY_TIMEOUT_SEC,
        )

        chk_rows = _retry_locked_op(conn, lambda c: _query_all(c, "PRAGMA quick_check"))
        if not chk_rows or len(chk_rows) != 1 or str(chk_rows[0][0]).strip().lower() != "ok":
            detail = "; ".join(str(r[0]) for r in chk_rows[:3]) if chk_rows else "empty quick_check"
            raise sqlite3.DatabaseError(f"database disk image is malformed (quick_check): {detail}")

        def _create_tables(c: sqlite3.Connection) -> None:
            with c:
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS books (
                        book_id          TEXT PRIMARY KEY,
                        source_type      TEXT NOT NULL DEFAULT 'online',
                        provider_id      TEXT NOT NULL DEFAULT '',
                        source_name      TEXT NOT NULL DEFAULT '',
                        remote_id        TEXT NOT NULL DEFAULT '',
                        title            TEXT NOT NULL,
                        subtitle         TEXT NOT NULL DEFAULT '',
                        authors_json     TEXT NOT NULL DEFAULT '[]',
                        isbn             TEXT NOT NULL DEFAULT '',
                        language         TEXT NOT NULL DEFAULT '',
                        publisher        TEXT NOT NULL DEFAULT '',
                        pub_year         TEXT NOT NULL DEFAULT '',
                        category         TEXT NOT NULL DEFAULT '',
                        description      TEXT NOT NULL DEFAULT '',
                        format           TEXT NOT NULL DEFAULT '',
                        file_path        TEXT NOT NULL DEFAULT '',
                        file_size        INTEGER NOT NULL DEFAULT 0,
                        content_sha256   TEXT NOT NULL DEFAULT '',
                        cover_path       TEXT NOT NULL DEFAULT '',
                        cover_url        TEXT NOT NULL DEFAULT '',
                        source_url       TEXT NOT NULL DEFAULT '',
                        total_chapters   INTEGER NOT NULL DEFAULT 0,
                        total_pages      INTEGER NOT NULL DEFAULT 0,
                        word_count       INTEGER NOT NULL DEFAULT 0,
                        status           TEXT NOT NULL DEFAULT 'ready',
                        is_favorite      INTEGER NOT NULL DEFAULT 0,
                        tags_json        TEXT NOT NULL DEFAULT '[]',
                        added_at         REAL NOT NULL,
                        last_opened_at   REAL NOT NULL DEFAULT 0.0
                    )
                    """,
                )
                book_cols = {str(r["name"]) for r in _query_all(c, "PRAGMA table_info(books)")}
                if "category" not in book_cols:
                    _exec(c, "ALTER TABLE books ADD COLUMN category TEXT NOT NULL DEFAULT ''")
                if "source_name" not in book_cols:
                    _exec(c, "ALTER TABLE books ADD COLUMN source_name TEXT NOT NULL DEFAULT ''")

                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS book_chapters (
                        book_id          TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                        chapter_index    INTEGER NOT NULL,
                        chapter_id       TEXT NOT NULL DEFAULT '',
                        title            TEXT NOT NULL,
                        level            INTEGER NOT NULL DEFAULT 1,
                        href             TEXT NOT NULL DEFAULT '',
                        content_html     TEXT NOT NULL DEFAULT '',
                        content_text     TEXT NOT NULL DEFAULT '',
                        word_count       INTEGER NOT NULL DEFAULT 0,
                        char_offset      INTEGER NOT NULL DEFAULT 0,
                        source_url       TEXT NOT NULL DEFAULT '',
                        cached_at        REAL NOT NULL DEFAULT 0.0,
                        PRIMARY KEY (book_id, chapter_index)
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS reading_progress (
                        book_id          TEXT PRIMARY KEY REFERENCES books(book_id) ON DELETE CASCADE,
                        chapter_index    INTEGER NOT NULL DEFAULT 0,
                        page_index       INTEGER NOT NULL DEFAULT 0,
                        total_pages      INTEGER NOT NULL DEFAULT 0,
                        char_offset      INTEGER NOT NULL DEFAULT 0,
                        scroll_ratio     REAL NOT NULL DEFAULT 0.0,
                        progress_pct     REAL NOT NULL DEFAULT 0.0,
                        layout_mode      TEXT NOT NULL DEFAULT 'dual',
                        zoom_factor      REAL NOT NULL DEFAULT 1.0,
                        reading_seconds  INTEGER NOT NULL DEFAULT 0,
                        updated_at       REAL NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS bookmarks (
                        bookmark_id      TEXT PRIMARY KEY,
                        book_id          TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                        chapter_index    INTEGER NOT NULL DEFAULT 0,
                        page_index       INTEGER NOT NULL DEFAULT 0,
                        char_offset      INTEGER NOT NULL DEFAULT 0,
                        title            TEXT NOT NULL DEFAULT '',
                        excerpt          TEXT NOT NULL DEFAULT '',
                        created_at       REAL NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS annotations (
                        annotation_id    TEXT PRIMARY KEY,
                        book_id          TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                        chapter_index    INTEGER NOT NULL DEFAULT 0,
                        chapter_title    TEXT NOT NULL DEFAULT '',
                        page_index       INTEGER NOT NULL DEFAULT 0,
                        start_offset     INTEGER NOT NULL DEFAULT 0,
                        end_offset       INTEGER NOT NULL DEFAULT 0,
                        quote_text       TEXT NOT NULL DEFAULT '',
                        note_text        TEXT NOT NULL DEFAULT '',
                        color_key        TEXT NOT NULL DEFAULT 'sand',
                        created_at       REAL NOT NULL,
                        updated_at       REAL NOT NULL
                    )
                    """,
                )
                ann_cols = {str(r["name"]) for r in _query_all(c, "PRAGMA table_info(annotations)")}
                if "chapter_title" not in ann_cols:
                    _exec(c, "ALTER TABLE annotations ADD COLUMN chapter_title TEXT NOT NULL DEFAULT ''")

                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS collections (
                        collection_id    TEXT PRIMARY KEY,
                        name             TEXT NOT NULL UNIQUE,
                        icon             TEXT NOT NULL DEFAULT 'folder',
                        sort_order       INTEGER NOT NULL DEFAULT 0,
                        created_at       REAL NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS book_collection_map (
                        collection_id    TEXT NOT NULL REFERENCES collections(collection_id) ON DELETE CASCADE,
                        book_id          TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                        added_at         REAL NOT NULL,
                        PRIMARY KEY (collection_id, book_id)
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS cache_entries (
                        cache_key        TEXT PRIMARY KEY,
                        book_id          TEXT NOT NULL DEFAULT '',
                        file_path        TEXT NOT NULL,
                        size_bytes       INTEGER NOT NULL DEFAULT 0,
                        pinned           INTEGER NOT NULL DEFAULT 0,
                        last_accessed_at REAL NOT NULL
                    )
                    """,
                )
                cache_cols = {str(r["name"]) for r in _query_all(c, "PRAGMA table_info(cache_entries)")}
                if "pinned" not in cache_cols:
                    _exec(c, "ALTER TABLE cache_entries ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")

                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS reader_prefs (
                        key              TEXT PRIMARY KEY,
                        value            TEXT NOT NULL
                    )
                    """,
                )
                _exec(
                    c,
                    """
                    CREATE TABLE IF NOT EXISTS book_cache_state (
                        book_id          TEXT PRIMARY KEY REFERENCES books(book_id) ON DELETE CASCADE,
                        state            TEXT NOT NULL DEFAULT 'idle',
                        cached_count     INTEGER NOT NULL DEFAULT 0,
                        total_count      INTEGER NOT NULL DEFAULT 0,
                        failed_json      TEXT NOT NULL DEFAULT '[]',
                        last_error       TEXT NOT NULL DEFAULT '',
                        updated_at       REAL NOT NULL DEFAULT 0.0
                    )
                    """,
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_books_sha256 ON books(content_sha256) "
                    "WHERE content_sha256 != ''",
                )
                _exec(c, "CREATE INDEX IF NOT EXISTS idx_books_status ON books(status)")
                _exec(c, "CREATE INDEX IF NOT EXISTS idx_books_category ON books(category)")
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_books_opened ON books(last_opened_at DESC, added_at DESC)",
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_bookmarks_book "
                    "ON bookmarks(book_id, chapter_index, char_offset)",
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_annotations_book "
                    "ON annotations(book_id, chapter_index, start_offset)",
                )
                _exec(
                    c,
                    "CREATE INDEX IF NOT EXISTS idx_cache_entries_lru "
                    "ON cache_entries(pinned, last_accessed_at ASC)",
                )

        _retry_locked_op(conn, _create_tables)

    def _quarantine_and_log_locked(self, exc: BaseException) -> Path | None:
        quarantined = _quarantine_corrupt_ebook_db(self.db_path)
        self.last_quarantined_path = quarantined
        if quarantined is not None:
            _log.warning(
                "电子书数据库 %s 已损坏（%s），已隔离备份至 %s 并重建新库",
                self.db_path.name,
                exc,
                quarantined.name,
            )
        return quarantined

    def _ensure_conn_locked(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        init_lock = _db_init_lock(self.db_path)
        with init_lock:
            if self._conn is not None:
                return self._conn
            self._dir.mkdir(parents=True, exist_ok=True)
            for attempt in range(2):
                conn: sqlite3.Connection | None = None
                try:
                    bad_hdr = _has_invalid_sqlite_header(self.db_path)
                    if bad_hdr is not None:
                        raise sqlite3.DatabaseError(bad_hdr)
                    conn = self._open_raw_connection()
                    self._configure_and_create_schema(conn)
                    self._conn = conn
                    self._closed = False
                    return conn
                except sqlite3.DatabaseError as exc:
                    _abort_corrupt_conn(conn, self.db_path)
                    conn = None
                    if attempt == 0 and not _is_locked_sqlite_error(exc):
                        if self._quarantine_and_log_locked(exc) is not None:
                            continue
                    raise
                except BaseException:
                    _abort_corrupt_conn(conn, self.db_path)
                    raise
            raise sqlite3.DatabaseError(f"Failed to initialize SQLite database: {self.db_path.name}")

    def _heal_corrupt_locked(self, exc: BaseException) -> None:
        init_lock = _db_init_lock(self.db_path)
        with init_lock:
            conn = self._conn
            self._conn = None
            _abort_corrupt_conn(conn, self.db_path)
            if self._quarantine_and_log_locked(exc) is None and os.path.lexists(self.db_path):
                raise exc
            self._ensure_conn_locked()

    def _reset_conn_locked(self) -> None:
        self._conn = None

    def _run_locked(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        return _sqlite_base.run_with_lock_retry(
            self._lock,
            self._ensure_conn_locked,
            fn,
            is_closed=lambda: self._closed,
            reset_conn=self._reset_conn_locked,
            heal_corrupt=self._heal_corrupt_locked,
            timeout_sec=_LOCK_RETRY_TIMEOUT_SEC,
        )

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            return self._ensure_conn_locked()

    def _ensure_schema(self) -> None:
        with self._lock:
            self._ensure_conn_locked()

    # ------------------------------------------------------------------ books

    def upsert_book(
        self,
        meta: BookMetadata,
        *,
        source_type: str = "online",
        format_name: str = "stream",
        file_path: str = "",
        file_size: int = 0,
        content_sha256: str = "",
        cover_path: str = "",
        total_chapters: int = 0,
        total_pages: int = 0,
        status: str = "ready",
        is_favorite: bool | None = None,
    ) -> str:
        book_id = str(getattr(meta, "book_id", "") or "").strip() or _fallback_book_id(meta)
        title = str(getattr(meta, "title", "") or "").strip() or "未命名书籍"
        raw_authors = getattr(meta, "authors", ()) or ()
        if isinstance(raw_authors, str):
            authors_list = [raw_authors.strip()] if raw_authors.strip() else []
        else:
            authors_list = [str(a).strip() for a in raw_authors if a and str(a).strip()]
        authors_json = json.dumps(authors_list, ensure_ascii=False)

        provider_id = str(getattr(meta, "source_id", "") or getattr(meta, "provider_id", "") or "").strip()
        source_name = str(getattr(meta, "source_name", "") or "").strip()
        remote_id = str(getattr(meta, "remote_id", "") or "").strip()
        subtitle = str(getattr(meta, "subtitle", "") or "").strip()
        isbn = str(getattr(meta, "isbn", "") or "").strip()
        language = str(getattr(meta, "language", "") or "zh").strip()
        publisher = str(getattr(meta, "publisher", "") or "").strip()
        pub_year = str(getattr(meta, "pub_year", "") or "").strip()
        category = str(getattr(meta, "category", "") or "").strip()
        description = str(getattr(meta, "description", "") or "").strip()
        cover_url = str(getattr(meta, "cover_url", "") or "").strip()
        source_url = str(getattr(meta, "source_url", "") or "").strip()

        fmt_clean = str(format_name or getattr(meta, "format_hint", "") or "stream").strip().lower().lstrip(".")
        src_type = str(source_type or "online").strip() or "online"
        fp_str = str(file_path or "").strip()
        fsize = max(0, int(file_size or 0))
        if fsize <= 0 and fp_str:
            try:
                p = Path(fp_str)
                if p.is_file():
                    fsize = int(p.stat().st_size)
            except OSError:
                fsize = 0
        sha_clean = str(content_sha256 or "").strip().lower()
        cov_path = str(cover_path or "").strip()
        tot_ch = max(0, int(total_chapters or 0))
        tot_pg = max(0, int(total_pages or 0))
        st_clean = str(status or "ready").strip() or "ready"
        fav_insert = 1 if bool(is_favorite) else 0
        fav_param: int | None = None if is_favorite is None else (1 if is_favorite else 0)
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    """
                    INSERT INTO books (
                        book_id, source_type, provider_id, source_name, remote_id,
                        title, subtitle, authors_json, isbn, language,
                        publisher, pub_year, category, description, format,
                        file_path, file_size, content_sha256, cover_path, cover_url,
                        source_url, total_chapters, total_pages, word_count, status,
                        is_favorite, tags_json, added_at, last_opened_at
                    ) VALUES (
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, 0, ?,
                        ?, '[]', ?, ?
                    )
                    ON CONFLICT(book_id) DO UPDATE SET
                        source_type = excluded.source_type,
                        provider_id = CASE WHEN excluded.provider_id != ''
                                           THEN excluded.provider_id ELSE books.provider_id END,
                        source_name = CASE WHEN excluded.source_name != ''
                                           THEN excluded.source_name ELSE books.source_name END,
                        remote_id = CASE WHEN excluded.remote_id != ''
                                         THEN excluded.remote_id ELSE books.remote_id END,
                        title = excluded.title,
                        subtitle = CASE WHEN excluded.subtitle != ''
                                        THEN excluded.subtitle ELSE books.subtitle END,
                        authors_json = CASE WHEN excluded.authors_json != '[]'
                                            THEN excluded.authors_json ELSE books.authors_json END,
                        isbn = CASE WHEN excluded.isbn != ''
                                    THEN excluded.isbn ELSE books.isbn END,
                        language = CASE WHEN excluded.language != ''
                                        THEN excluded.language ELSE books.language END,
                        publisher = CASE WHEN excluded.publisher != ''
                                         THEN excluded.publisher ELSE books.publisher END,
                        pub_year = CASE WHEN excluded.pub_year != ''
                                        THEN excluded.pub_year ELSE books.pub_year END,
                        category = CASE WHEN excluded.category != ''
                                        THEN excluded.category ELSE books.category END,
                        description = CASE WHEN excluded.description != ''
                                           THEN excluded.description ELSE books.description END,
                        format = CASE WHEN excluded.format != ''
                                      THEN excluded.format ELSE books.format END,
                        file_path = CASE WHEN excluded.file_path != ''
                                         THEN excluded.file_path ELSE books.file_path END,
                        file_size = CASE WHEN excluded.file_size > 0
                                         THEN excluded.file_size ELSE books.file_size END,
                        content_sha256 = CASE WHEN excluded.content_sha256 != ''
                                              THEN excluded.content_sha256 ELSE books.content_sha256 END,
                        cover_path = CASE WHEN excluded.cover_path != ''
                                          THEN excluded.cover_path ELSE books.cover_path END,
                        cover_url = CASE WHEN excluded.cover_url != ''
                                         THEN excluded.cover_url ELSE books.cover_url END,
                        source_url = CASE WHEN excluded.source_url != ''
                                          THEN excluded.source_url ELSE books.source_url END,
                        total_chapters = CASE WHEN excluded.total_chapters > 0
                                              THEN excluded.total_chapters ELSE books.total_chapters END,
                        total_pages = CASE WHEN excluded.total_pages > 0
                                           THEN excluded.total_pages ELSE books.total_pages END,
                        status = excluded.status,
                        is_favorite = COALESCE(?, books.is_favorite),
                        last_opened_at = excluded.last_opened_at
                    """,
                    (
                        book_id,
                        src_type,
                        provider_id,
                        source_name,
                        remote_id,
                        title,
                        subtitle,
                        authors_json,
                        isbn,
                        language,
                        publisher,
                        pub_year,
                        category,
                        description,
                        fmt_clean,
                        fp_str,
                        fsize,
                        sha_clean,
                        cov_path,
                        cover_url,
                        source_url,
                        tot_ch,
                        tot_pg,
                        st_clean,
                        fav_insert,
                        now,
                        now,
                        fav_param,
                    ),
                )

        self._run_locked(_op)
        return book_id

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        bid = str(book_id or "").strip()
        if not bid:
            return None
        row = self._run_locked(
            lambda conn: _query_one(conn, f"{_JOINED_BOOKS_SELECT} WHERE b.book_id = ?", (bid,))
        )
        return _row_to_book_dict(row) if row is not None else None

    def find_book_by_sha256(self, sha256: str) -> dict[str, Any] | None:
        digest = str(sha256 or "").strip().lower()
        if not digest:
            return None
        row = self._run_locked(
            lambda conn: _query_one(
                conn,
                f"{_JOINED_BOOKS_SELECT} WHERE LOWER(b.content_sha256) = ? "
                "ORDER BY b.last_opened_at DESC, b.added_at DESC LIMIT 1",
                (digest,),
            )
        )
        return _row_to_book_dict(row) if row is not None else None

    def list_books(
        self,
        *,
        status: str | None = None,
        format_filter: str = "",
        category: str = "",
        query: str = "",
        favorites_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if status is not None:
            st = str(status).strip().lower()
            if st and st != "all":
                clauses.append("LOWER(b.status) = ?")
                params.append(st)

        fmt = str(format_filter or "").strip().lower().lstrip(".")
        if fmt and fmt != "all":
            clauses.append("LOWER(b.format) = ?")
            params.append(fmt)

        cat = str(category or "").strip()
        if cat and cat.lower() != "all":
            norm_cat = normalize_category_key(cat)
            clauses.append("(LOWER(b.category) = ? OR LOWER(b.category) = ?)")
            params.extend([cat.lower(), norm_cat.lower()])

        if favorites_only:
            clauses.append("b.is_favorite = 1")

        kw = str(query or "").strip()
        if kw:
            pat = f"%{_escape_like(kw)}%"
            clauses.append(
                "("
                "b.title LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                "b.subtitle LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                "b.authors_json LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                "b.isbn LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                "b.publisher LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                "b.description LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                "b.source_name LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                "b.tags_json LIKE ? ESCAPE '\\' COLLATE NOCASE"
                ")"
            )
            params.extend([pat] * 8)

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"{_JOINED_BOOKS_SELECT}{where_sql} "
            "ORDER BY COALESCE(rp.updated_at, 0.0) DESC, b.last_opened_at DESC, b.added_at DESC"
        )
        rows = self._run_locked(lambda conn: _query_all(conn, sql, params))
        return [_row_to_book_dict(r) for r in rows]

    def set_book_status(
        self,
        book_id: str,
        status: str,
        *,
        file_path: str | None = None,
        total_chapters: int | None = None,
    ) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return
        sets: list[str] = ["status = ?"]
        params: list[Any] = [str(status or "ready").strip() or "ready"]
        if file_path is not None:
            fp_str = str(file_path).strip()
            sets.append("file_path = ?")
            params.append(fp_str)
            if fp_str:
                try:
                    p = Path(fp_str)
                    if p.is_file():
                        sets.append("file_size = ?")
                        params.append(int(p.stat().st_size))
                except OSError:
                    pass
        if total_chapters is not None:
            sets.append("total_chapters = ?")
            params.append(max(0, int(total_chapters)))
        params.append(bid)
        sql = f"UPDATE books SET {', '.join(sets)} WHERE book_id = ?"

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, sql, params)

        self._run_locked(_op)

    def set_book_cover_path(self, book_id: str, cover_path: str) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return
        cov = str(cover_path or "").strip()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "UPDATE books SET cover_path = ? WHERE book_id = ?", (cov, bid))

        self._run_locked(_op)

    def set_favorite(self, book_id: str, fav: bool) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return
        val = 1 if fav else 0

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "UPDATE books SET is_favorite = ? WHERE book_id = ?", (val, bid))

        self._run_locked(_op)

    def delete_book(self, book_id: str) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "UPDATE cache_entries SET book_id = '' WHERE book_id = ?", (bid,))
                _exec(conn, "DELETE FROM books WHERE book_id = ?", (bid,))

        self._run_locked(_op)

    # ------------------------------------------------------------------ chapters

    @staticmethod
    def _normalize_chapter_row(chapter: ChapterNode, char_offset: int, now: float) -> tuple[Any, ...]:
        idx = max(0, int(chapter.index))
        title = str(chapter.title or "").strip() or f"第 {idx + 1} 章"
        level = max(1, int(chapter.level or 1))
        href = str(chapter.href or "")
        html_str = str(chapter.content_html or "")
        text_str = str(chapter.content_text or "")
        if not text_str and not html_str and getattr(chapter, "blocks", None):
            text_str = "\n\n".join(chapter.plain_paragraphs())
        wcount = int(chapter.word_count or 0)
        if wcount <= 0 and (text_str or html_str):
            wcount = len(_WS_RE.sub("", text_str)) if text_str else chapter._compute_word_count()
        source_url = str(chapter.source_url or "")
        has_body = bool(text_str.strip() or html_str.strip())
        cached_at = now if has_body else 0.0
        chapter_id = f"ch_{idx:04d}"
        return (
            idx,
            chapter_id,
            title,
            level,
            href,
            html_str,
            text_str,
            max(0, wcount),
            max(0, char_offset),
            source_url,
            cached_at,
        )

    def save_chapters(self, book_id: str, chapters: Iterable[ChapterNode]) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return
        chapter_list = list(chapters)
        if not chapter_list:
            return
        now = time.time()
        offset = 0
        rows_params: list[tuple[Any, ...]] = []
        max_idx = 0
        for ch in chapter_list:
            norm = self._normalize_chapter_row(ch, offset, now)
            rows_params.append((bid, *norm))
            offset += int(norm[7])
            if int(norm[0]) + 1 > max_idx:
                max_idx = int(norm[0]) + 1

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                if _query_one(conn, "SELECT 1 FROM books WHERE book_id = ?", (bid,)) is None:
                    return
                conn.executemany(
                    """
                    INSERT INTO book_chapters (
                        book_id, chapter_index, chapter_id, title, level, href,
                        content_html, content_text, word_count, char_offset, source_url, cached_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id, chapter_index) DO UPDATE SET
                        chapter_id = excluded.chapter_id,
                        title = excluded.title,
                        level = excluded.level,
                        href = CASE WHEN excluded.href != ''
                                    THEN excluded.href ELSE book_chapters.href END,
                        content_html = CASE WHEN excluded.content_html != ''
                                            THEN excluded.content_html ELSE book_chapters.content_html END,
                        content_text = CASE WHEN excluded.content_text != ''
                                            THEN excluded.content_text ELSE book_chapters.content_text END,
                        word_count = CASE WHEN excluded.word_count > 0
                                          THEN excluded.word_count ELSE book_chapters.word_count END,
                        char_offset = excluded.char_offset,
                        source_url = CASE WHEN excluded.source_url != ''
                                          THEN excluded.source_url ELSE book_chapters.source_url END,
                        cached_at = CASE WHEN excluded.cached_at > 0
                                         THEN excluded.cached_at ELSE book_chapters.cached_at END
                    """,
                    rows_params,
                )
                sum_row = _query_one(
                    conn,
                    "SELECT COALESCE(SUM(word_count), 0) AS total_w, COUNT(*) AS cnt "
                    "FROM book_chapters WHERE book_id = ?",
                    (bid,),
                )
                total_words = int(sum_row["total_w"] or 0) if sum_row else 0
                row_cnt = int(sum_row["cnt"] or 0) if sum_row else 0
                best_total = max(max_idx, row_cnt)
                _exec(
                    conn,
                    "UPDATE books SET word_count = ?, "
                    "total_chapters = CASE WHEN total_chapters < ? THEN ? ELSE total_chapters END "
                    "WHERE book_id = ?",
                    (total_words, best_total, best_total, bid),
                )

        self._run_locked(_op)

    def save_single_chapter(self, book_id: str, chapter: ChapterNode) -> None:
        self.save_chapters(book_id, (chapter,))

    def save_chapter_atomic(self, book_id: str, chapter: ChapterNode) -> bool:
        """Atomically persist a single verified non-empty chapter inside a SQLite WAL transaction.

        Returns True iff ``book_id`` exists and ``chapter`` holds non-empty body content.
        Empty or whitespace-only chapters are rejected without mutating existing cached data.
        """
        bid = str(book_id or "").strip()
        if not bid or chapter is None:
            return False
        now = time.time()
        norm = self._normalize_chapter_row(chapter, 0, now)
        text_body = str(norm[6] or "").strip()
        html_body = str(norm[5] or "").strip()
        if not text_body and not html_body:
            return False
        max_idx = int(norm[0]) + 1

        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                if _query_one(conn, "SELECT 1 FROM books WHERE book_id = ?", (bid,)) is None:
                    return False
                _exec(
                    conn,
                    """
                    INSERT INTO book_chapters (
                        book_id, chapter_index, chapter_id, title, level, href,
                        content_html, content_text, word_count, char_offset, source_url, cached_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id, chapter_index) DO UPDATE SET
                        chapter_id = excluded.chapter_id,
                        title = excluded.title,
                        level = excluded.level,
                        href = CASE WHEN excluded.href != ''
                                    THEN excluded.href ELSE book_chapters.href END,
                        content_html = CASE WHEN excluded.content_html != ''
                                            THEN excluded.content_html ELSE book_chapters.content_html END,
                        content_text = CASE WHEN excluded.content_text != ''
                                            THEN excluded.content_text ELSE book_chapters.content_text END,
                        word_count = CASE WHEN excluded.word_count > 0
                                          THEN excluded.word_count ELSE book_chapters.word_count END,
                        char_offset = excluded.char_offset,
                        source_url = CASE WHEN excluded.source_url != ''
                                          THEN excluded.source_url ELSE book_chapters.source_url END,
                        cached_at = CASE WHEN excluded.cached_at > 0
                                         THEN excluded.cached_at ELSE book_chapters.cached_at END
                    """,
                    (bid, *norm),
                )
                sum_row = _query_one(
                    conn,
                    "SELECT COALESCE(SUM(word_count), 0) AS total_w, COUNT(*) AS cnt "
                    "FROM book_chapters WHERE book_id = ?",
                    (bid,),
                )
                total_words = int(sum_row["total_w"] or 0) if sum_row else 0
                row_cnt = int(sum_row["cnt"] or 0) if sum_row else 0
                best_total = max(max_idx, row_cnt)
                _exec(
                    conn,
                    "UPDATE books SET word_count = ?, "
                    "total_chapters = CASE WHEN total_chapters < ? THEN ? ELSE total_chapters END "
                    "WHERE book_id = ?",
                    (total_words, best_total, best_total, bid),
                )
            return True

        return self._run_locked(_op)

    def save_book_cache_state(
        self,
        book_id: str,
        *,
        state: str,
        cached_count: int | None = None,
        total_count: int = 0,
        failed_indices: Iterable[int] = (),
        last_error: str = "",
    ) -> dict[str, Any]:
        """Persist incremental full-book offline cache progress for resume across restarts."""
        bid = str(book_id or "").strip()
        if not bid:
            return {
                "book_id": "",
                "state": "idle",
                "cached_count": 0,
                "total_count": 0,
                "failed_indices": [],
                "last_error": "",
                "updated_at": 0.0,
            }
        clean_state = str(state or "idle").strip().lower() or "idle"
        failed_sorted = sorted({int(i) for i in (failed_indices or ()) if int(i) >= 0})
        failed_json = json.dumps(failed_sorted, ensure_ascii=False)
        err_text = str(last_error or "").strip()[:500]
        now = time.time()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            with conn:
                book_row = _query_one(
                    conn,
                    "SELECT status, total_chapters FROM books WHERE book_id = ?",
                    (bid,),
                )
                if book_row is None:
                    return {
                        "book_id": bid,
                        "state": clean_state,
                        "cached_count": max(0, int(cached_count or 0)),
                        "total_count": max(0, int(total_count or 0)),
                        "failed_indices": failed_sorted,
                        "last_error": err_text,
                        "updated_at": now,
                    }
                live_row = _query_one(
                    conn,
                    "SELECT COUNT(*) AS cnt FROM book_chapters "
                    "WHERE book_id = ? AND (LENGTH(TRIM(content_text)) > 0 OR LENGTH(TRIM(content_html)) > 0)",
                    (bid,),
                )
                live_cached = int(live_row["cnt"] or 0) if live_row is not None else 0
                eff_cached = live_cached if cached_count is None else max(live_cached, max(0, int(cached_count)))
                eff_total = max(int(book_row["total_chapters"] or 0), max(0, int(total_count or 0)), eff_cached)
                if eff_total > int(book_row["total_chapters"] or 0):
                    _exec(
                        conn,
                        "UPDATE books SET total_chapters = ? WHERE book_id = ?",
                        (eff_total, bid),
                    )
                if (
                    clean_state == "completed"
                    and eff_total > 0
                    and eff_cached >= eff_total
                    and not failed_sorted
                    and str(book_row["status"] or "").strip().lower() != "local"
                ):
                    _exec(conn, "UPDATE books SET status = 'offline' WHERE book_id = ?", (bid,))
                _exec(
                    conn,
                    """
                    INSERT INTO book_cache_state (
                        book_id, state, cached_count, total_count, failed_json, last_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id) DO UPDATE SET
                        state = excluded.state,
                        cached_count = excluded.cached_count,
                        total_count = excluded.total_count,
                        failed_json = excluded.failed_json,
                        last_error = excluded.last_error,
                        updated_at = excluded.updated_at
                    """,
                    (bid, clean_state, eff_cached, eff_total, failed_json, err_text, now),
                )
                return {
                    "book_id": bid,
                    "state": clean_state,
                    "cached_count": eff_cached,
                    "total_count": eff_total,
                    "failed_indices": failed_sorted,
                    "last_error": err_text,
                    "updated_at": now,
                }

        return self._run_locked(_op)

    def get_book_cache_state(self, book_id: str) -> dict[str, Any]:
        """Return merged live SQLite chapter counts and persisted full-book cache state."""
        bid = str(book_id or "").strip()
        if not bid:
            return {
                "book_id": "",
                "state": "idle",
                "cached_count": 0,
                "total_count": 0,
                "failed_indices": [],
                "last_error": "",
                "updated_at": 0.0,
            }

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            book_row = _query_one(
                conn,
                "SELECT status, source_type, file_path, total_chapters FROM books WHERE book_id = ?",
                (bid,),
            )
            bcs_row = _query_one(conn, "SELECT * FROM book_cache_state WHERE book_id = ?", (bid,))
            ch_rows = _query_all(
                conn,
                "SELECT chapter_index FROM book_chapters "
                "WHERE book_id = ? AND (LENGTH(TRIM(content_text)) > 0 OR LENGTH(TRIM(content_html)) > 0)",
                (bid,),
            )
            cached_set = {int(r["chapter_index"]) for r in ch_rows}
            cached_cnt = len(cached_set)
            book_total = int(book_row["total_chapters"] or 0) if book_row is not None else 0
            bcs_total = int(bcs_row["total_count"] or 0) if bcs_row is not None else 0
            total_cnt = max(book_total, bcs_total, cached_cnt)

            saved_failed = _parse_json_int_list(bcs_row["failed_json"]) if bcs_row is not None else []
            failed_list = [idx for idx in saved_failed if idx not in cached_set]
            stored_state = str(bcs_row["state"] or "").strip().lower() if bcs_row is not None else ""
            last_error = str(bcs_row["last_error"] or "") if bcs_row is not None else ""
            updated_at = float(bcs_row["updated_at"] or 0.0) if bcs_row is not None else 0.0

            status_low = str(book_row["status"] or "").strip().lower() if book_row is not None else ""
            if total_cnt > 0 and cached_cnt >= total_cnt and not failed_list:
                eff_state = "completed"
            elif status_low == "local":
                eff_state = "completed"
            elif stored_state:
                eff_state = stored_state
            elif cached_cnt > 0 and total_cnt > cached_cnt:
                eff_state = "paused"
            else:
                eff_state = "idle"

            return {
                "book_id": bid,
                "state": eff_state,
                "cached_count": cached_cnt,
                "total_count": total_cnt,
                "failed_indices": failed_list,
                "last_error": last_error,
                "updated_at": updated_at,
            }

        return self._run_locked(_op)

    def get_cached_chapter_counts(self, book_id: str) -> tuple[int, int]:
        """Return ``(cached_count, total_count)`` for ``book_id`` from SQLite."""
        st = self.get_book_cache_state(book_id)
        return (int(st["cached_count"]), int(st["total_count"]))

    def is_book_fully_cached(self, book_id: str) -> bool:
        """Return True iff ``book_id`` is completely available offline without network access."""
        bid = str(book_id or "").strip()
        if not bid:
            return False
        book = self.get_book(bid)
        if book is None:
            return False
        fp = str(book.get("file_path") or "").strip()
        if fp:
            try:
                if Path(fp).is_file():
                    return True
            except OSError:
                pass
        cached_cnt, total_cnt = self.get_cached_chapter_counts(bid)
        return total_cnt > 0 and cached_cnt >= total_cnt

    def get_chapter(self, book_id: str, chapter_index: int) -> ChapterNode | None:
        bid = str(book_id or "").strip()
        if not bid:
            return None
        idx = int(chapter_index)
        row = self._run_locked(
            lambda conn: _query_one(
                conn,
                "SELECT chapter_index, title, content_text, content_html, level, source_url, href, word_count "
                "FROM book_chapters WHERE book_id = ? AND chapter_index = ?",
                (bid, idx),
            )
        )
        if row is None:
            return None
        return ChapterNode(
            index=int(row["chapter_index"]),
            title=str(row["title"] or ""),
            content_text=str(row["content_text"] or ""),
            content_html=str(row["content_html"] or ""),
            level=max(1, int(row["level"] or 1)),
            source_url=str(row["source_url"] or ""),
            href=str(row["href"] or ""),
            word_count=max(0, int(row["word_count"] or 0)),
        )

    def list_chapters(self, book_id: str, *, include_content: bool = True) -> list[ChapterNode]:
        bid = str(book_id or "").strip()
        if not bid:
            return []
        if include_content:
            sql = (
                "SELECT chapter_index, title, content_text, content_html, level, source_url, href, word_count "
                "FROM book_chapters WHERE book_id = ? ORDER BY chapter_index ASC"
            )
        else:
            sql = (
                "SELECT chapter_index, title, '' AS content_text, '' AS content_html, "
                "level, source_url, href, word_count "
                "FROM book_chapters WHERE book_id = ? ORDER BY chapter_index ASC"
            )
        rows = self._run_locked(lambda conn: _query_all(conn, sql, (bid,)))
        return [
            ChapterNode(
                index=int(r["chapter_index"]),
                title=str(r["title"] or ""),
                content_text=str(r["content_text"] or ""),
                content_html=str(r["content_html"] or ""),
                level=max(1, int(r["level"] or 1)),
                source_url=str(r["source_url"] or ""),
                href=str(r["href"] or ""),
                word_count=max(0, int(r["word_count"] or 0)),
            )
            for r in rows
        ]

    def cached_chapter_indices(self, book_id: str) -> set[int]:
        bid = str(book_id or "").strip()
        if not bid:
            return set()
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                "SELECT chapter_index FROM book_chapters "
                "WHERE book_id = ? AND (LENGTH(TRIM(content_text)) > 0 OR LENGTH(TRIM(content_html)) > 0)",
                (bid,),
            )
        )
        return {int(r["chapter_index"]) for r in rows}

    # ------------------------------------------------------------------ reading progress

    def save_progress(
        self,
        book_id: str,
        *,
        chapter_index: int = 0,
        page_index: int = 0,
        total_pages: int = 0,
        char_offset: int = 0,
        scroll_ratio: float = 0.0,
        progress_pct: float = 0.0,
        layout_mode: str = "dual",
        zoom_factor: float = 1.0,
        add_reading_seconds: int = 0,
    ) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return
        ch_idx = max(0, int(chapter_index))
        pg_idx = max(0, int(page_index))
        tot_pg = max(0, int(total_pages))
        c_off = max(0, int(char_offset))
        s_ratio = max(0.0, min(1.0, float(scroll_ratio)))
        pct = max(0.0, min(100.0, float(progress_pct)))
        mode = str(layout_mode or "dual").strip() or "dual"
        zoom = max(0.1, min(10.0, float(zoom_factor)))
        add_sec = max(0, int(add_reading_seconds))
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                if _query_one(conn, "SELECT 1 FROM books WHERE book_id = ?", (bid,)) is None:
                    return
                _exec(
                    conn,
                    """
                    INSERT INTO reading_progress (
                        book_id, chapter_index, page_index, total_pages, char_offset,
                        scroll_ratio, progress_pct, layout_mode, zoom_factor, reading_seconds, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id) DO UPDATE SET
                        chapter_index = excluded.chapter_index,
                        page_index = excluded.page_index,
                        total_pages = excluded.total_pages,
                        char_offset = excluded.char_offset,
                        scroll_ratio = excluded.scroll_ratio,
                        progress_pct = excluded.progress_pct,
                        layout_mode = excluded.layout_mode,
                        zoom_factor = excluded.zoom_factor,
                        reading_seconds = reading_progress.reading_seconds + excluded.reading_seconds,
                        updated_at = excluded.updated_at
                    """,
                    (bid, ch_idx, pg_idx, tot_pg, c_off, s_ratio, pct, mode, zoom, add_sec, now),
                )
                _exec(conn, "UPDATE books SET last_opened_at = ? WHERE book_id = ?", (now, bid))

        self._run_locked(_op)

    def get_progress(self, book_id: str) -> dict[str, Any] | None:
        bid = str(book_id or "").strip()
        if not bid:
            return None
        row = self._run_locked(
            lambda conn: _query_one(conn, "SELECT * FROM reading_progress WHERE book_id = ?", (bid,))
        )
        if row is None:
            return None
        return {
            "book_id": str(row["book_id"]),
            "chapter_index": int(row["chapter_index"] or 0),
            "page_index": int(row["page_index"] or 0),
            "total_pages": int(row["total_pages"] or 0),
            "char_offset": int(row["char_offset"] or 0),
            "scroll_ratio": float(row["scroll_ratio"] or 0.0),
            "progress_pct": float(row["progress_pct"] or 0.0),
            "layout_mode": str(row["layout_mode"] or "dual"),
            "zoom_factor": float(row["zoom_factor"] or 1.0),
            "reading_seconds": int(row["reading_seconds"] or 0),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    # ------------------------------------------------------------------ bookmarks

    def add_bookmark(
        self,
        book_id: str,
        *,
        chapter_index: int = 0,
        page_index: int = 0,
        char_offset: int = 0,
        title: str = "",
        excerpt: str = "",
    ) -> str:
        bid = str(book_id or "").strip()
        if not bid:
            raise ValueError("book_id must not be empty")
        bm_id = f"bm_{secrets.token_hex(8)}"
        ch_idx = max(0, int(chapter_index))
        pg_idx = max(0, int(page_index))
        c_off = max(0, int(char_offset))
        t_clean = str(title or "").strip()
        ex_clean = str(excerpt or "").strip()
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    """
                    INSERT INTO bookmarks (
                        bookmark_id, book_id, chapter_index, page_index, char_offset, title, excerpt, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (bm_id, bid, ch_idx, pg_idx, c_off, t_clean, ex_clean, now),
                )

        self._run_locked(_op)
        return bm_id

    def list_bookmarks(self, book_id: str) -> list[dict[str, Any]]:
        bid = str(book_id or "").strip()
        if not bid:
            return []
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                "SELECT * FROM bookmarks WHERE book_id = ? "
                "ORDER BY chapter_index ASC, char_offset ASC, page_index ASC, created_at ASC",
                (bid,),
            )
        )
        return [
            {
                "bookmark_id": str(r["bookmark_id"]),
                "book_id": str(r["book_id"]),
                "chapter_index": int(r["chapter_index"] or 0),
                "page_index": int(r["page_index"] or 0),
                "char_offset": int(r["char_offset"] or 0),
                "title": str(r["title"] or ""),
                "excerpt": str(r["excerpt"] or ""),
                "created_at": float(r["created_at"] or 0.0),
            }
            for r in rows
        ]

    def delete_bookmark(self, bookmark_id: str) -> None:
        bmid = str(bookmark_id or "").strip()
        if not bmid:
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM bookmarks WHERE bookmark_id = ?", (bmid,))

        self._run_locked(_op)

    # ------------------------------------------------------------------ annotations

    def add_annotation(self, item: AnnotationItem) -> str:
        bid = str(item.book_id or "").strip()
        if not bid:
            raise ValueError("AnnotationItem.book_id must not be empty")
        ann_id = str(item.annotation_id or "").strip() or f"an_{secrets.token_hex(8)}"
        ch_idx = max(0, int(item.chapter_index))
        ch_title = str(item.chapter_title or "").strip()
        pg_idx = max(0, int(item.page_index))
        s_off = max(0, int(item.start_offset))
        e_off = max(s_off, int(item.end_offset))
        quote = str(item.quote_text or "")
        note = str(item.note_text or "")
        ckey = str(item.color_key or "sand").strip().lower()
        if ckey not in ANNOTATION_COLORS:
            ckey = "sand"
        now = time.time()
        c_at = float(item.created_at) if float(item.created_at or 0.0) > 0.0 else now
        u_at = float(item.updated_at) if float(item.updated_at or 0.0) > 0.0 else now

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    """
                    INSERT INTO annotations (
                        annotation_id, book_id, chapter_index, chapter_title, page_index,
                        start_offset, end_offset, quote_text, note_text, color_key, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(annotation_id) DO UPDATE SET
                        chapter_index = excluded.chapter_index,
                        chapter_title = CASE WHEN excluded.chapter_title != ''
                                             THEN excluded.chapter_title ELSE annotations.chapter_title END,
                        page_index = excluded.page_index,
                        start_offset = excluded.start_offset,
                        end_offset = excluded.end_offset,
                        quote_text = excluded.quote_text,
                        note_text = excluded.note_text,
                        color_key = excluded.color_key,
                        updated_at = excluded.updated_at
                    """,
                    (ann_id, bid, ch_idx, ch_title, pg_idx, s_off, e_off, quote, note, ckey, c_at, u_at),
                )

        self._run_locked(_op)
        return ann_id

    def list_annotations(self, book_id: str) -> list[AnnotationItem]:
        bid = str(book_id or "").strip()
        if not bid:
            return []
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                """
                SELECT
                    a.*,
                    COALESCE(NULLIF(a.chapter_title, ''), bc.title, '') AS resolved_chapter_title
                FROM annotations a
                LEFT JOIN book_chapters bc
                    ON bc.book_id = a.book_id AND bc.chapter_index = a.chapter_index
                WHERE a.book_id = ?
                ORDER BY a.chapter_index ASC, a.page_index ASC, a.start_offset ASC, a.created_at ASC
                """,
                (bid,),
            )
        )
        return [
            AnnotationItem(
                annotation_id=str(r["annotation_id"]),
                book_id=str(r["book_id"]),
                chapter_index=int(r["chapter_index"] or 0),
                chapter_title=str(r["resolved_chapter_title"] or ""),
                page_index=int(r["page_index"] or 0),
                start_offset=int(r["start_offset"] or 0),
                end_offset=int(r["end_offset"] or 0),
                quote_text=str(r["quote_text"] or ""),
                note_text=str(r["note_text"] or ""),
                color_key=str(r["color_key"] or "sand"),
                created_at=float(r["created_at"] or 0.0),
                updated_at=float(r["updated_at"] or 0.0),
            )
            for r in rows
        ]

    def delete_annotation(self, annotation_id: str) -> None:
        aid = str(annotation_id or "").strip()
        if not aid:
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM annotations WHERE annotation_id = ?", (aid,))

        self._run_locked(_op)

    # ------------------------------------------------------------------ collections

    def create_collection(self, name: str, *, icon: str = "folder", sort_order: int = 0) -> str:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Collection name must not be empty")
        col_id = f"col_{secrets.token_hex(6)}"
        ic = str(icon or "folder").strip() or "folder"
        s_ord = int(sort_order or 0)
        now = time.time()

        def _op(conn: sqlite3.Connection) -> str:
            with conn:
                existing = _query_one(
                    conn, "SELECT collection_id FROM collections WHERE name = ?", (clean_name,)
                )
                if existing is not None:
                    return str(existing["collection_id"])
                _exec(
                    conn,
                    "INSERT INTO collections (collection_id, name, icon, sort_order, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (col_id, clean_name, ic, s_ord, now),
                )
                return col_id

        return self._run_locked(_op)

    def list_collections(self) -> list[dict[str, Any]]:
        rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                """
                SELECT c.*, COUNT(m.book_id) AS book_count
                FROM collections c
                LEFT JOIN book_collection_map m ON m.collection_id = c.collection_id
                GROUP BY c.collection_id
                ORDER BY c.sort_order ASC, c.created_at ASC
                """,
            )
        )
        return [
            {
                "collection_id": str(r["collection_id"]),
                "name": str(r["name"]),
                "icon": str(r["icon"] or "folder"),
                "sort_order": int(r["sort_order"] or 0),
                "created_at": float(r["created_at"] or 0.0),
                "book_count": int(r["book_count"] or 0),
            }
            for r in rows
        ]

    def add_book_to_collection(self, collection_id: str, book_id: str) -> None:
        cid = str(collection_id or "").strip()
        bid = str(book_id or "").strip()
        if not cid or not bid:
            return
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    "INSERT OR IGNORE INTO book_collection_map (collection_id, book_id, added_at) "
                    "VALUES (?, ?, ?)",
                    (cid, bid, now),
                )

        self._run_locked(_op)

    def remove_book_from_collection(self, collection_id: str, book_id: str) -> None:
        cid = str(collection_id or "").strip()
        bid = str(book_id or "").strip()
        if not cid or not bid:
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    "DELETE FROM book_collection_map WHERE collection_id = ? AND book_id = ?",
                    (cid, bid),
                )

        self._run_locked(_op)

    def delete_collection(self, collection_id: str) -> None:
        cid = str(collection_id or "").strip()
        if not cid:
            return

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "DELETE FROM collections WHERE collection_id = ?", (cid,))

        self._run_locked(_op)

    # ------------------------------------------------------------------ cache entries & LRU budget

    def record_cache_entry(
        self,
        cache_key: str,
        file_path: str,
        size_bytes: int,
        *,
        book_id: str = "",
        pinned: bool = False,
    ) -> None:
        ckey = str(cache_key or "").strip()
        fp_str = str(file_path or "").strip()
        if not ckey or not fp_str:
            return
        sz = max(0, int(size_bytes or 0))
        if sz <= 0:
            try:
                p = Path(fp_str)
                if p.is_file():
                    sz = int(p.stat().st_size)
            except OSError:
                sz = 0
        bid = str(book_id or "").strip()
        pin_int = 1 if pinned else 0
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    """
                    INSERT INTO cache_entries (
                        cache_key, book_id, file_path, size_bytes, pinned, last_accessed_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        book_id = CASE WHEN excluded.book_id != ''
                                       THEN excluded.book_id ELSE cache_entries.book_id END,
                        file_path = excluded.file_path,
                        size_bytes = excluded.size_bytes,
                        pinned = excluded.pinned,
                        last_accessed_at = excluded.last_accessed_at
                    """,
                    (ckey, bid, fp_str, sz, pin_int, now),
                )

        self._run_locked(_op)

    def enforce_cache_budget(self, max_bytes: int = DEFAULT_CACHE_MAX_BYTES) -> int:
        """Evict oldest unpinned temp cache files on disk and remove their DB rows until
        the remaining cache footprint is within ``max_bytes``. Returns freed bytes.
        """
        budget = max(0, int(max_bytes))

        def _op(conn: sqlite3.Connection) -> int:
            rows = _query_all(
                conn,
                """
                SELECT
                    c.cache_key,
                    c.book_id,
                    c.file_path,
                    c.size_bytes,
                    c.pinned,
                    c.last_accessed_at,
                    COALESCE(b.is_favorite, 0) AS book_fav,
                    COALESCE(b.status, '') AS book_status,
                    COALESCE(b.file_path, '') AS book_file_path
                FROM cache_entries c
                LEFT JOIN books b ON b.book_id = c.book_id
                ORDER BY c.last_accessed_at ASC, c.rowid ASC
                """,
            )
            if not rows:
                return 0

            stale_keys: list[str] = []
            live_entries: list[tuple[str, Path, int, bool, str, str]] = []
            total_bytes = 0

            for r in rows:
                ckey = str(r["cache_key"])
                fp = Path(str(r["file_path"]))
                try:
                    exists = fp.is_file()
                    disk_sz = int(fp.stat().st_size) if exists else 0
                except OSError:
                    exists = False
                    disk_sz = 0
                if not exists:
                    stale_keys.append(ckey)
                    continue

                recorded_sz = max(0, int(r["size_bytes"] or 0))
                eff_sz = max(recorded_sz, disk_sz)
                is_pinned = bool(r["pinned"])
                book_status = str(r["book_status"] or "").lower()
                book_fp = str(r["book_file_path"] or "").strip()
                if not is_pinned and book_fp and _norm_path_key(book_fp) == _norm_path_key(fp):
                    if bool(r["book_fav"]) or book_status in ("offline", "local"):
                        is_pinned = True

                total_bytes += eff_sz
                live_entries.append((ckey, fp, eff_sz, is_pinned, str(r["book_id"] or ""), book_status))

            evicted_keys: list[str] = list(stale_keys)
            cleared_cached_books: list[str] = []
            freed_bytes = 0

            if total_bytes > budget:
                for ckey, fp, eff_sz, is_pinned, bid, book_status in live_entries:
                    if total_bytes <= budget:
                        break
                    if is_pinned:
                        continue
                    try:
                        fp.unlink(missing_ok=True)
                    except OSError:
                        continue
                    evicted_keys.append(ckey)
                    if bid and book_status == "cached":
                        cleared_cached_books.append(bid)
                    total_bytes = max(0, total_bytes - eff_sz)
                    freed_bytes += eff_sz

            if evicted_keys or cleared_cached_books:
                with conn:
                    for ckey in evicted_keys:
                        _exec(conn, "DELETE FROM cache_entries WHERE cache_key = ?", (ckey,))
                    for bid in cleared_cached_books:
                        _exec(
                            conn,
                            "UPDATE books SET file_path = '', status = 'ready' "
                            "WHERE book_id = ? AND status = 'cached'",
                            (bid,),
                        )
            return freed_bytes

        return self._run_locked(_op)

    # ------------------------------------------------------------------ reader preferences

    def set_pref(self, key: str, value: str) -> None:
        k = str(key or "").strip()
        if not k:
            return
        v = str(value if value is not None else "")

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    "INSERT INTO reader_prefs (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, v),
                )

        self._run_locked(_op)

    def get_pref(self, key: str, default: str = "") -> str:
        k = str(key or "").strip()
        if not k:
            return default
        row = self._run_locked(
            lambda conn: _query_one(conn, "SELECT value FROM reader_prefs WHERE key = ?", (k,))
        )
        return str(row["value"]) if row is not None else default

    # ------------------------------------------------------------------ BookDocument loader

    def _metadata_from_book_dict(self, book: dict[str, Any]) -> BookMetadata:
        cover_bytes = b""
        cover_mime = "image/jpeg"
        cov_path_str = str(book.get("cover_path") or "").strip()
        if cov_path_str:
            try:
                cov_p = Path(cov_path_str)
                if cov_p.is_file() and cov_p.stat().st_size <= _MAX_COVER_READ_BYTES:
                    cover_bytes = cov_p.read_bytes()
                    if cover_bytes:
                        cover_mime = _detect_image_mime(cover_bytes)
            except OSError:
                cover_bytes = b""

        return BookMetadata(
            title=str(book.get("title") or ""),
            authors=tuple(book.get("authors") or ()),
            book_id=str(book.get("book_id") or ""),
            subtitle=str(book.get("subtitle") or ""),
            isbn=str(book.get("isbn") or ""),
            language=str(book.get("language") or "zh"),
            publisher=str(book.get("publisher") or ""),
            pub_year=str(book.get("pub_year") or ""),
            category=str(book.get("category") or ""),
            description=str(book.get("description") or ""),
            source_id=str(book.get("provider_id") or ""),
            source_name=str(book.get("source_name") or ""),
            source_url=str(book.get("source_url") or ""),
            cover_url=str(book.get("cover_url") or ""),
            cover_bytes=cover_bytes,
            cover_mime=cover_mime,
            format_hint=str(book.get("format") or "epub"),
        )

    def _touch_last_opened(self, book_id: str) -> None:
        now = time.time()

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(conn, "UPDATE books SET last_opened_at = ? WHERE book_id = ?", (now, book_id))

        self._run_locked(_op)

    def load_book_document(self, book_id: str) -> BookDocument | None:
        """Build a ``BookDocument`` from ``books`` + ``book_chapters`` when chapters are stored
        in SQLite; otherwise, if ``file_path`` exists on disk, parse it via ``ebook_parser``.
        """
        bid = str(book_id or "").strip()
        if not bid:
            return None
        book = self.get_book(bid)
        if book is None:
            return None

        db_meta = self._metadata_from_book_dict(book)
        chapters = self.list_chapters(bid, include_content=True)
        if chapters and any((ch.content_text.strip() or ch.content_html.strip()) for ch in chapters):
            self._touch_last_opened(bid)
            return BookDocument(metadata=db_meta, chapters=chapters)

        fp_str = str(book.get("file_path") or "").strip()
        if fp_str:
            fp = Path(fp_str)
            if fp.is_file():
                from .ebook_parser import parse_ebook_file

                doc = parse_ebook_file(fp)
                pm = doc.metadata
                pm.book_id = bid
                if db_meta.title:
                    pm.title = db_meta.title
                if db_meta.authors:
                    pm.authors = db_meta.authors
                if not pm.subtitle and db_meta.subtitle:
                    pm.subtitle = db_meta.subtitle
                if not pm.isbn and db_meta.isbn:
                    pm.isbn = db_meta.isbn
                if not pm.publisher and db_meta.publisher:
                    pm.publisher = db_meta.publisher
                if not pm.pub_year and db_meta.pub_year:
                    pm.pub_year = db_meta.pub_year
                if not pm.category and db_meta.category:
                    pm.category = db_meta.category
                if not pm.description and db_meta.description:
                    pm.description = db_meta.description
                if not pm.source_id and db_meta.source_id:
                    pm.source_id = db_meta.source_id
                if not pm.source_name and db_meta.source_name:
                    pm.source_name = db_meta.source_name
                if not pm.source_url and db_meta.source_url:
                    pm.source_url = db_meta.source_url
                if not pm.cover_url and db_meta.cover_url:
                    pm.cover_url = db_meta.cover_url
                if not pm.cover_bytes and db_meta.cover_bytes:
                    pm.cover_bytes = db_meta.cover_bytes
                    pm.cover_mime = db_meta.cover_mime
                self._touch_last_opened(bid)
                return doc

        return None

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        """Flush SQLite WAL and close the persistent connection deterministically."""
        with self._lock:
            conn = self._conn
            self._conn = None
            self._closed = True
            if conn is None:
                return
            _close_healthy_conn(conn)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def shared_ebook_store() -> EbookStore:
    """Return the shared ``EbookStore`` keyed by ``settings.app_dir()``, so isolated test
    profiles automatically receive their own independent store instance.
    """
    cur_dir = Path(_settings.app_dir())
    key = _norm_path_key(cur_dir)
    with _SHARED_STORES_LOCK:
        store = _SHARED_EBOOK_STORES.get(key)
        if store is not None and not store._closed:
            _SHARED_EBOOK_STORES.move_to_end(key)
            return store
        store = EbookStore(base_dir=cur_dir)
        _SHARED_EBOOK_STORES[key] = store
        _SHARED_EBOOK_STORES.move_to_end(key)
        while len(_SHARED_EBOOK_STORES) > _MAX_SHARED_STORE_CACHE:
            _SHARED_EBOOK_STORES.popitem(last=False)
        return store


__all__ = [
    "DEFAULT_CACHE_MAX_BYTES",
    "EBOOK_DB_FILENAME",
    "EbookStore",
    "SQLITE_BUSY_TIMEOUT_MS",
    "shared_ebook_store",
]
