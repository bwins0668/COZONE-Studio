"""Queue persistence helpers for StudioHost: read-only lock delta staging, deduplicated merge, and 2PC reconciliation."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ...core import durable
from ...core.scheduler import FINISHED_STATUSES, PAUSED, QUEUED, RUNNING
from ..bulk_input import link_key
from ..task_archive import archive_task_id

TASKS_DELTA_FILE = "tasks_readonly_delta.json"
_UNFINISHED_STATUSES = (QUEUED, RUNNING, PAUSED)


@dataclass(frozen=True)
class QueueRecoveryResult:
    """Outcome of a programmatic queue read-only recovery attempt.

    Evaluates truthy if and only if ``ok`` is True, while exposing structured attributes
    and dictionary-style subscripting for UI slots and callers.
    """

    ok: bool
    readonly: bool
    restored_count: int = 0
    merged_delta_count: int = 0
    total_count: int = 0
    error: str = ""
    source: str = ""

    def __bool__(self) -> bool:
        return bool(self.ok)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "readonly": self.readonly,
            "restored_count": self.restored_count,
            "merged_delta_count": self.merged_delta_count,
            "total_count": self.total_count,
            "error": self.error,
            "source": self.source,
        }

    def __getitem__(self, key: str):
        return self.to_dict()[key]


def record_task_id(d: dict) -> str:
    """Canonical task ID of a serialized task record (``''`` if missing)."""
    return archive_task_id(d)


def tasks_delta_path(main_tasks_path: Path) -> Path:
    """Sibling path for isolated delta staging while ``tasks.json`` is in read-only protection mode."""
    return Path(main_tasks_path).with_name(TASKS_DELTA_FILE)


def read_delta_records(delta_path: Path) -> list[dict]:
    """Read staged task records from ``tasks_readonly_delta.json`` (or its ``.bak``)."""
    target = Path(delta_path)
    if not target.exists() and not durable.bak_path(target).exists():
        return []
    res = durable.read_json(target, expect=list)
    data = res.data if isinstance(res.data, list) else []
    return dedupe_records_by_id([d for d in data if isinstance(d, dict)])


def dedupe_records_by_id(records: list[dict]) -> list[dict]:
    """Deduplicate task dicts by non-empty task ID while preserving first-seen order (latest dict wins)."""
    merged: list[dict] = []
    index_by_id: dict[str, int] = {}
    for d in records or ():
        if not isinstance(d, dict):
            continue
        tid = record_task_id(d)
        if tid:
            if tid in index_by_id:
                merged[index_by_id[tid]] = d
                continue
            index_by_id[tid] = len(merged)
        merged.append(d)
    return merged


def write_delta_records(delta_path: Path, records: list[dict]) -> None:
    """Atomically write staged delta records (or remove delta files if empty)."""
    target = Path(delta_path)
    clean = dedupe_records_by_id(records)
    if not clean:
        clear_delta_files(target)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(clean, ensure_ascii=False)
    durable.atomic_write_text(target, text, keep_bak=60)


def clear_delta_files(delta_path: Path) -> None:
    """Remove staged delta JSON and its backup once merged into ``tasks.json``."""
    target = Path(delta_path)
    for p in (target, durable.bak_path(target)):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _record_active_key(d: dict) -> tuple[str, str, str] | None:
    spec = d.get("spec")
    if not isinstance(spec, dict):
        return None
    raw_url = str(spec.get("url") or "").strip()
    if not raw_url:
        return None
    lkey = link_key(raw_url)
    if not lkey:
        return None
    return (
        str(spec.get("platform") or "").strip(),
        str(spec.get("kind") or "").strip(),
        lkey,
    )


def _is_untouched_queued(d: dict) -> bool:
    if d.get("status") != QUEUED or d.get("interrupted"):
        return False
    try:
        return not any(int(d.get(k) or 0) for k in ("ok", "fail", "skip", "bytes_done"))
    except (TypeError, ValueError):
        return False


def merge_base_and_delta(base_records: list[dict], delta_records: list[dict]) -> tuple[list[dict], int]:
    """Merge historical ``tasks.json`` records with isolated delta records without duplicates.

    - Deduplicates by canonical task ID (updating in place if the same ID appears in both).
    - Skips untouched ``queued`` delta tasks that duplicate an already-unfinished task for the exact
      same ``(platform, kind, link_key(url))`` in ``base_records``.
    Returns ``(merged_records, newly_appended_delta_count)``.
    """
    base = dedupe_records_by_id([d for d in (base_records or ()) if isinstance(d, dict)])
    delta = dedupe_records_by_id([d for d in (delta_records or ()) if isinstance(d, dict)])
    if not delta:
        return base, 0

    merged = list(base)
    index_by_id: dict[str, int] = {}
    for idx, d in enumerate(merged):
        tid = record_task_id(d)
        if tid:
            index_by_id[tid] = idx
    # Apply in-place updates first, so duplicate detection sees each task's latest status and URL.
    fresh: list[dict] = []
    for d in delta:
        tid = record_task_id(d)
        if tid and tid in index_by_id:
            merged[index_by_id[tid]] = d
        else:
            fresh.append(d)
    active_keys: set[tuple[str, str, str]] = set()
    for d in merged:
        if d.get("status") in _UNFINISHED_STATUSES:
            akey = _record_active_key(d)
            if akey is not None:
                active_keys.add(akey)

    added_delta = 0
    for d in fresh:
        tid = record_task_id(d)
        akey = _record_active_key(d)
        if _is_untouched_queued(d) and akey is not None and akey in active_keys:
            continue
        if tid:
            index_by_id[tid] = len(merged)
        if d.get("status") in _UNFINISHED_STATUSES and akey is not None:
            active_keys.add(akey)
        merged.append(d)
        added_delta += 1

    return merged, added_delta


def filter_already_archived(records: list[dict], archived_ids: set[str]) -> tuple[list[dict], list[str]]:
    """Drop finished records from ``tasks.json`` whose task IDs were already durably committed to ``tasks_archive.jsonl``."""
    if not archived_ids:
        return [d for d in (records or ()) if isinstance(d, dict)], []
    kept: list[dict] = []
    reconciled_ids: list[str] = []
    for d in records or ():
        if not isinstance(d, dict):
            continue
        tid = record_task_id(d)
        if tid and tid in archived_ids and d.get("status") in FINISHED_STATUSES:
            reconciled_ids.append(tid)
            continue
        kept.append(d)
    return kept, reconciled_ids
