"""Explicit historical-Flow producer scope; not a production persistence change.

Only the one v0.21 result_history extension is projected away. All other JSON
fields, values and types remain visible to the unchanged historical oracle.
Use only on a current-side scheduler instance of the v0.14/v0.16 Flow. This
does not test or promise that an old reader preserves v0.21 history on rollback.
No filesystem work occurs until install_legacy_task_snapshot is explicitly called.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

from cozone.core.task_results import (
    MAX_OMITTED, MAX_RESULT_BYTES, MAX_RESULT_RECORDS, ResultHistory,
)

HISTORY_FIELD = 'result_history'
_HISTORY_REQUIRED = {'version', 'omitted', 'records'}
_HISTORY_OPTIONAL = {'unavailable'}
_RECORD_REQUIRED = {'kind', 'status', 'path', 'message', 'attempt', 'at'}
_RECORD_OPTIONAL = {'message_clipped', 'original_path'}


def _same(left, right):
    """Structural equality without bool/int or int/float coercion."""
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return left.keys() == right.keys() and all(_same(left[key], right[key]) for key in left)
    if type(left) is list:
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return left == right


def _json_bytes(value, *, pretty=False):
    options = {'ensure_ascii': False, 'allow_nan': False}
    options.update({'indent': 2} if pretty else {'separators': (',', ':')})
    return (json.dumps(value, **options) + ('\n' if pretty else '')).encode('utf-8')


def _require_json(value):
    """Never normalize unsupported core values or key types while capturing evidence."""
    raw = _json_bytes(value)
    if not _same(value, json.loads(raw)):
        raise ValueError('snapshot is not an exact JSON value; no producer projection made')


def _validate_history(value):
    if type(value) is not dict:
        raise ValueError('result_history must be an object')
    if not _HISTORY_REQUIRED <= value.keys() or value.keys() - _HISTORY_REQUIRED - _HISTORY_OPTIONAL:
        raise ValueError('unknown or missing result_history field')
    if type(value['version']) is not int or value['version'] != 1:
        raise ValueError('result_history version')
    if type(value['omitted']) is not int or not 0 <= value['omitted'] <= MAX_OMITTED:
        raise ValueError('result_history omitted count')
    if 'unavailable' in value and type(value['unavailable']) is not bool:
        raise ValueError('result_history unavailable flag')
    records = value['records']
    if type(records) is not list or len(records) > MAX_RESULT_RECORDS:
        raise ValueError('result_history record count exceeds the declared bound')
    for record in records:
        if (type(record) is not dict or not _RECORD_REQUIRED <= record.keys()
                or record.keys() - _RECORD_REQUIRED - _RECORD_OPTIONAL):
            raise ValueError('unknown or missing result record field')
    if len(_json_bytes(value)) > MAX_RESULT_BYTES:
        raise ValueError('result_history exceeds the compact UTF-8 byte budget')
    restored = ResultHistory.from_value(value).to_value()
    if not _same(value, restored):
        raise ValueError('result_history does not exactly roundtrip; no field may be silently repaired')


def project_legacy_task_snapshot(raw):
    """Copy a real current snapshot, dropping only a validated result_history per task.

    Core changes (including unknown task keys, bool counts, URLs and options) are
    deliberately preserved for the original equality oracle to reject. Without
    an original baseline this adapter cannot declare those changed values valid.
    """
    if type(raw) is not list or any(type(row) is not dict for row in raw):
        raise ValueError('expected the original list of task objects')
    _require_json(raw)
    for row in raw:
        if HISTORY_FIELD in row:
            _validate_history(row[HISTORY_FIELD])
    projected = copy.deepcopy(raw)
    for row in projected:
        row.pop(HISTORY_FIELD, None)
    return projected


def _write_new(path, payload):
    with path.open('xb') as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def install_legacy_task_snapshot(scheduler, capture_dir):
    """Wrap only this scheduler instance and capture each raw/projected pair.

    capture_dir must be a fresh directory under the process's temporary root;
    its parent must already exist. Evidence is never overwritten. A manifest is
    written last, so a partial pair cannot masquerade as a completed capture.
    Capture/projection failure propagates rather than returning unrecorded data.
    The returned wrapper exposes original_snapshot and capture_dir for review.
    """
    original = scheduler.snapshot
    if getattr(original, '_v021_legacy_task_producer', False):
        raise ValueError('this scheduler instance already has a legacy producer projection')
    target = Path(capture_dir)
    for ancestor in (target, *target.parents):
        if ancestor.is_symlink() or (hasattr(ancestor, 'is_junction') and ancestor.is_junction()):
            raise ValueError('capture path may not use symlinks or junctions')
    root, temporary = target.resolve(), Path(tempfile.gettempdir()).resolve()
    if root == temporary or not root.is_relative_to(temporary):
        raise ValueError('capture directory must be owned fresh temporary evidence')
    root.mkdir(exist_ok=False)
    lock = threading.Lock()
    sequence = 0

    def snapshot(*args, **kwargs):
        # Do not hold an evidence lock while acquiring the scheduler lock: snapshot may also be called by
        # code already holding that RLock. Only serialize the independent evidence writes below.
        raw = original(*args, **kwargs)
        projected = project_legacy_task_snapshot(raw)
        raw_bytes, projected_bytes = _json_bytes(raw, pretty=True), _json_bytes(projected, pretty=True)
        removed = [index for index, row in enumerate(raw) if HISTORY_FIELD in row]
        with lock:
            nonlocal sequence
            sequence += 1
            stem = f'snapshot-{sequence:06d}'
            raw_path, projected_path = root / (stem + '.raw.json'), root / (stem + '.legacy.json')
            _write_new(raw_path, raw_bytes)
            _write_new(projected_path, projected_bytes)
            evidence = {
                'schema': 1, 'status': 'captured_exact_optional_history_projection', 'sequence': sequence,
                'scope': 'historical Flow producer only; unchanged original oracle and reader',
                'removed_field': HISTORY_FIELD, 'removed_from_row_indexes': removed, 'task_count': len(raw),
                'encoding': 'UTF-8 pretty JSON; compact UTF-8 used separately for history budget validation',
                'raw': {'path': str(raw_path), 'bytes': len(raw_bytes),
                        'sha256': hashlib.sha256(raw_bytes).hexdigest()},
                'projected': {'path': str(projected_path), 'bytes': len(projected_bytes),
                              'sha256': hashlib.sha256(projected_bytes).hexdigest()},
                'real_rollback_executed_by_adapter': False,
            }
            _write_new(root / (stem + '.manifest.json'), _json_bytes(evidence, pretty=True))
        return projected

    snapshot._v021_legacy_task_producer = True
    snapshot.original_snapshot = original
    snapshot.capture_dir = root
    scheduler.snapshot = snapshot
    return snapshot
