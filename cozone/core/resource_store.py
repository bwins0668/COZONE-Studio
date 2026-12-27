"""Independent, lazy SQLite store for resource favorites and source rules."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading

from . import db_pool_tuning
from .resource_models import MAX_SOURCES, ResourceHit, ResourceSource
from .resource_results import merge_hits

_APPLICATION_ID = 0x4f475253  # OGRS; never adopt another application's database
_VERSION = 1
_METADATA_TABLE = 'resource_metadata'
_CATALOG_KEY = 'confirmed_public_catalog'
_MAX_PROVENANCE_BYTES = 4 * 1024 * 1024
_PROVENANCE_FIELDS = frozenset(('schema', 'origin', 'version', 'source_ids',
    'baseline_builtin_ids', 'builtin_sha256', 'rules_sha256', 'confirmed_at'))


def _validated_sources(sources):
    sources = tuple(ResourceSource.from_dict(source.to_dict()) for source in sources)
    if len(sources) > MAX_SOURCES or len({source.id for source in sources}) != len(sources):
        raise ValueError('资源库数量过多或 ID 重复')
    return sources


def _rules_fingerprint(sources):
    rules = []
    for source in sorted(sources, key=lambda source: source.id):
        rule = source.to_dict()
        rule.pop('enabled', None)
        rules.append(rule)
    raw = json.dumps(rules, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('公开规则来源记录含重复字段')
        result[key] = value
    return result


def _provenance_ids(value):
    if (not isinstance(value, list) or len(value) > MAX_SOURCES
            or any(not isinstance(ident, str) or not ident.strip() or len(ident) > 16384
                   or '\x00' in ident for ident in value)
            or len(set(value)) != len(value)):
        raise ValueError('公开规则来源的资源库 ID 无效')
    return value


def _validated_provenance(provenance, sources):
    if not isinstance(provenance, dict) or set(provenance) != _PROVENANCE_FIELDS:
        raise ValueError('公开规则来源记录缺失或字段无效')
    if type(provenance['schema']) is not int or provenance['schema'] != 1:
        raise ValueError('不支持的公开规则来源版本')
    if provenance['origin'] != _CATALOG_KEY:
        raise ValueError('公开规则来源类型无效')
    version = provenance['version']
    if not isinstance(version, str) or len(version) > 256 or '\x00' in version:
        raise ValueError('公开规则目录版本无效')
    source_ids = _provenance_ids(provenance['source_ids'])
    _provenance_ids(provenance['baseline_builtin_ids'])
    for key in ('builtin_sha256', 'rules_sha256'):
        if not isinstance(provenance[key], str) or re.fullmatch(r'[0-9a-f]{64}', provenance[key]) is None:
            raise ValueError('公开规则来源校验值无效')
    confirmed = provenance['confirmed_at']
    if not isinstance(confirmed, str) or len(confirmed) > 64:
        raise ValueError('公开规则确认时间无效')
    try:
        stamp = datetime.fromisoformat(confirmed.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError('公开规则确认时间无效') from exc
    if stamp.utcoffset() != timedelta(0):
        raise ValueError('公开规则确认时间必须为 UTC')
    by_id = {source.id: source for source in sources}
    if any(ident not in by_id for ident in source_ids):
        raise ValueError('公开规则来源记录与已保存目录不一致')
    if _rules_fingerprint(by_id[ident] for ident in source_ids) != provenance['rules_sha256']:
        raise ValueError('公开规则来源指纹与已保存规则不一致')
    raw = _canonical_json(provenance)
    if len(raw.encode('utf-8')) > _MAX_PROVENANCE_BYTES:
        raise ValueError('公开规则来源记录过大')
    return json.loads(raw)


def make_catalog_provenance(sources, builtin_sources, metadata, *, additional_ids=()):
    """Describe an explicitly confirmed public catalog without storing private data."""
    sources = _validated_sources(sources)
    builtin_sources = _validated_sources(builtin_sources)
    additional = set(additional_ids)
    sources = tuple(source for source in sources if source.id not in additional)
    builtin_sources = tuple(source for source in builtin_sources if source.id not in additional)
    if not isinstance(metadata, dict):
        raise ValueError('公开规则目录元数据无效')
    provenance = dict(schema=1, origin=_CATALOG_KEY, version=metadata.get('version', ''),
        source_ids=[source.id for source in sources],
        baseline_builtin_ids=[source.id for source in builtin_sources],
        builtin_sha256=_rules_fingerprint(builtin_sources), rules_sha256=_rules_fingerprint(sources),
        confirmed_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
    return _validated_provenance(provenance, sources)


def reconcile_catalog_sources(current, saved, provenance=None, *, additional_ids=()):
    """Retain saved slots and switches before appending new software sources.

    Confirmed public rules and deletions retain their existing authority. Legacy
    built-ins refresh their rules while keeping the saved switch; independently
    supplied additions and custom rules keep their saved descriptors. Overflow is
    returned to the caller and never persisted or silently discarded here.
    """
    current, saved = _validated_sources(current), _validated_sources(saved)
    additional = set(additional_ids)
    public = set(provenance['source_ids']) if provenance is not None else set()
    removed = ((set(provenance['baseline_builtin_ids']) - public) - additional
               if provenance is not None else set())
    saved_by_id = {source.id: source for source in saved}
    sources, seen = [], set()
    # Existing built-ins still follow the previous rule-refresh contract, but
    # genuinely new built-ins cannot consume a saved custom source's slot.
    for source in current:
        old = saved_by_id.get(source.id)
        if old is None or source.id in removed:
            continue
        sources.append(old if source.id in public | additional else replace(source, enabled=old.enabled))
        seen.add(source.id)
    for source in saved:
        if source.id not in seen and source.id not in removed:
            sources.append(source)
            seen.add(source.id)
    for source in current:
        if source.id not in seen and source.id not in removed:
            sources.append(source)
            seen.add(source.id)
    return tuple(sources[:MAX_SOURCES]), tuple(source.id for source in sources[MAX_SOURCES:])


def stage_public_catalog_sources(current, candidate, builtins, provenance=None, *, additional_ids=()):
    """Prepare an explicit public preview while retaining independent sources.

    The caller owns confirmation and atomic persistence. An oversized candidate
    or an attempt to claim an independent built-in ID is an error, never a reason
    to drop saved custom rules, switches or supplementary source descriptors.
    """
    current = _validated_sources(current)
    candidate, builtins = _validated_sources(candidate), _validated_sources(builtins)
    additional = set(additional_ids)
    candidate_ids = {source.id for source in candidate}
    if candidate_ids & additional:
        raise ValueError('公开规则候选与独立内置资源库 ID 冲突；原目录未改写')
    old_by_id = {source.id: source for source in current}
    builtin_ids = {source.id for source in builtins}
    public = set(provenance['source_ids']) if provenance is not None else set()
    staged = tuple(replace(source, enabled=old_by_id[source.id].enabled)
                   if source.id in old_by_id else source for source in candidate)
    retained = tuple(source for source in current if source.id in additional
                     or source.id not in builtin_ids | public | candidate_ids)
    return _validated_sources(staged + retained)


def _read_sources(db):
    rows = db.execute('SELECT data FROM sources ORDER BY position LIMIT ?', (MAX_SOURCES + 1,)).fetchall()
    return _validated_sources(ResourceSource.from_dict(json.loads(row[0])) for row in rows)


def _read_provenance(db, sources):
    table = db.execute('SELECT type FROM sqlite_master WHERE name=?', (_METADATA_TABLE,)).fetchone()
    if table is None:
        return None
    if table[0] != 'table':
        raise ValueError('公开规则来源元数据表无效')
    rows = db.execute('SELECT data FROM resource_metadata WHERE key=? LIMIT 2', (_CATALOG_KEY,)).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or not isinstance(rows[0][0], str):
        raise ValueError('公开规则来源记录无效')
    raw = rows[0][0]
    if len(raw.encode('utf-8')) > _MAX_PROVENANCE_BYTES + 256:
        raise ValueError('公开规则来源记录过大')
    try:
        envelope = json.loads(raw, object_pairs_hook=_unique_json_object)
    except ValueError as exc:
        raise ValueError('公开规则来源记录损坏；原目录未改写') from exc
    if not isinstance(envelope, dict) or set(envelope) != {'provenance', 'sha256'}:
        raise ValueError('公开规则来源记录信封无效')
    raw_provenance = _canonical_json(envelope['provenance'])
    checksum = hashlib.sha256(raw_provenance.encode('utf-8')).hexdigest()
    if envelope['sha256'] != checksum:
        raise ValueError('公开规则来源记录校验失败；原目录未改写')
    return _validated_provenance(envelope['provenance'], sources)


def _write_sources(db, sources):
    db.execute('DELETE FROM sources')
    db.executemany('INSERT INTO sources(id,position,data) VALUES (?,?,?)',
                   ((source.id, i, json.dumps(source.to_dict(), ensure_ascii=False))
                    for i, source in enumerate(sources)))


class ResourceStore:
    def __init__(self, path=None):
        self._path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._closed = False

    @property
    def path(self):
        if self._path is None:
            from .settings import app_dir
            self._path = app_dir() / 'resource_results.sqlite3'
        return self._path

    @contextmanager
    def _connection(self, *, write: bool = True):
        with self._lock:
            if self._closed:
                raise RuntimeError('资源存储已关闭')
            path = self.path
            if path.name.lower() == 'library.db':
                raise ValueError('资源存储不能使用 library.db')
            path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False)
            registered = False
            try:
                db.execute('PRAGMA busy_timeout=5000')
                db.execute('PRAGMA temp_store=MEMORY')
                db.execute(f'PRAGMA cache_size=-{db_pool_tuning.DEFAULT_CACHE_KIB}')
                db.execute(f'PRAGMA mmap_size={db_pool_tuning.SECONDARY_MMAP_BYTES}')
                db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.register(
                    db, 'resource', readonly=(not write), lock=self._lock
                )
                registered = True
                try:
                    mode_row = db.execute('PRAGMA journal_mode').fetchone()
                    if not mode_row or str(mode_row[0] or '').lower() != 'wal':
                        db.execute('PRAGMA journal_mode=WAL')
                except sqlite3.DatabaseError:
                    pass
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN DEFERRED')
                appid = db.execute('PRAGMA application_id').fetchone()[0]
                version = db.execute('PRAGMA user_version').fetchone()[0]
                tables = db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view','trigger') AND name NOT LIKE 'sqlite_%'").fetchall()
                if appid != _APPLICATION_ID:
                    if appid or version or tables:
                        raise ValueError('不是资源结果数据库，拒绝修改')
                    db.execute('PRAGMA application_id=%d' % _APPLICATION_ID)
                    db.execute('CREATE TABLE favorites (key TEXT PRIMARY KEY, data TEXT NOT NULL)')
                    db.execute('CREATE TABLE sources (id TEXT PRIMARY KEY, position INTEGER NOT NULL, data TEXT NOT NULL)')
                    db.execute('PRAGMA user_version=%d' % _VERSION)
                elif version != _VERSION:
                    raise ValueError('不支持的资源数据库版本')
                # Optional provenance is read without creating its table. A damaged
                # marker must never be overwritten by a source or favorite action.
                _read_provenance(db, _read_sources(db))
                yield db
                if db.in_transaction:
                    db.commit()
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                if registered:
                    db_pool_tuning.DEFAULT_SQLITE_COORDINATOR.unregister(db)
                db_pool_tuning.close_connection_safely(db, checkpoint_truncate=False)

    def save_favorites(self, hits):
        hits = merge_hits(hits)
        with self._connection() as db:
            for hit in hits:
                row = db.execute('SELECT data FROM favorites WHERE key=?', (hit.key,)).fetchone()
                if row:
                    old = ResourceHit.from_dict(json.loads(row[0]))
                    hit = merge_hits((old, hit))[0]
                hit = ResourceHit.from_dict(hit.to_dict())
                db.execute('INSERT INTO favorites(key,data) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data',
                           (hit.key, json.dumps(hit.to_dict(), ensure_ascii=False)))
        return len(hits)

    def favorites(self, query=''):
        query = query.casefold()
        with self._connection(write=False) as db:
            rows = db.execute('SELECT data FROM favorites ORDER BY rowid').fetchall()
            hits = tuple(ResourceHit.from_dict(json.loads(row[0])) for row in rows)
        return tuple(hit for hit in hits if query in hit.title.casefold())

    def remove_favorites(self, keys):
        keys = tuple(dict.fromkeys(keys))
        with self._connection() as db:
            count = 0
            for key in keys:
                count += db.execute('DELETE FROM favorites WHERE key=?', (key,)).rowcount
        return count

    def save_sources(self, sources):
        """Save switches/custom rules while retaining a confirmed public origin."""
        sources = _validated_sources(sources)
        with self._connection() as db:
            previous = _read_sources(db)
            provenance = _read_provenance(db, previous)
            if provenance is not None:
                # enabled is excluded from the hash. Existing confirmed rules
                # may only change through an explicitly confirmed catalog save.
                _validated_provenance(provenance, sources)
            _write_sources(db, sources)

    def sources(self):
        return self.catalog_state()[0]

    def catalog_state(self):
        """Return saved sources and validated origin; old schema-1 DBs are legacy."""
        with self._connection(write=False) as db:
            sources = _read_sources(db)
            return sources, _read_provenance(db, sources)

    def save_catalog(self, sources, provenance):
        """Atomically save confirmed rules and origin, or restore a legacy state.

        ``None`` is the explicit legacy/rollback state. It removes an existing
        valid marker; it does not create a metadata table in a legacy database.
        """
        sources = _validated_sources(sources)
        if provenance is not None:
            provenance = _validated_provenance(provenance, sources)
        with self._connection() as db:
            _write_sources(db, sources)
            if provenance is None:
                table = db.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?',
                                   ('table', _METADATA_TABLE)).fetchone()
                if table:
                    db.execute('DELETE FROM resource_metadata WHERE key=?', (_CATALOG_KEY,))
            else:
                db.execute('CREATE TABLE IF NOT EXISTS resource_metadata (key TEXT PRIMARY KEY, data TEXT NOT NULL)')
                checksum = hashlib.sha256(_canonical_json(provenance).encode('utf-8')).hexdigest()
                raw = _canonical_json(dict(provenance=provenance, sha256=checksum))
                db.execute('INSERT INTO resource_metadata(key,data) VALUES (?,?) '
                           'ON CONFLICT(key) DO UPDATE SET data=excluded.data', (_CATALOG_KEY, raw))

    def close(self):
        with self._lock:
            self._closed = True
            path = self._path
            if path is None or path.name.lower() == 'library.db':
                return
            wal_path = Path(f'{path}-wal')
            try:
                if not path.is_file() or not wal_path.is_file():
                    return
            except OSError:
                return
            db = None
            try:
                db = sqlite3.connect(str(path), timeout=0.0, check_same_thread=False)
                db_pool_tuning.close_connection_safely(db, checkpoint_truncate=True)
                db = None
            except (sqlite3.Error, OSError):
                if db is not None:
                    db_pool_tuning.close_connection_safely(db, checkpoint_truncate=False)
