"""Bounded event facts; no filesystem lookup or promise that a recorded file still exists."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import math
import ntpath
import os
import re

from .task_control import task_scope_identity

MAX_RESULT_RECORDS = 32
MAX_RESULT_BYTES = 8192
MAX_RESULT_PATH = 8192
MAX_RESULT_MESSAGE = 256
MAX_SNAPSHOT_RESULT_BYTES = 1024 * 1024
MAX_OMITTED = (1 << 63) - 1


@dataclass(frozen=True)
class ResultOwnerRef:
    """Runtime binding only; never serialized with result history or sent to a helper."""
    state: object = field(repr=False, compare=False)
    spec: object = field(repr=False, compare=False)
    task_id: str
    scope: tuple
    url: str = field(repr=False)
    platform: str
    intent: object

    @classmethod
    def capture(cls, state):
        return cls(state, state.spec, state.id, task_scope_identity(state), state.spec.url, state.spec.platform,
                   getattr(state, '_input_intent_id', None))

    def matches(self, state):
        return (bool(self.scope[0]) and state is self.state and state.spec is self.spec and state.id == self.task_id
                and task_scope_identity(state) == self.scope and state.spec.url == self.url
                and state.spec.platform == self.platform and getattr(state, '_input_intent_id', None) == self.intent)


def absolute_result_path(value) -> bool:
    if not isinstance(value, str) or not value or len(value) > MAX_RESULT_PATH:
        return False
    if any(ord(c) < 32 for c in value):
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    spelling = value.replace('/', '\\')
    if spelling.startswith(('\\\\?\\', '\\\\.\\', '\\??\\')):
        return False
    drive, tail = ntpath.splitdrive(spelling)
    if re.fullmatch('[A-Za-z]:', drive) and tail.startswith('\\'):
        return ':' not in tail
    if drive.startswith('\\\\'):
        return len(drive[2:].split('\\')) == 2 and all(drive[2:].split('\\')) and ':' not in drive + tail
    return os.name != 'nt' and value.startswith('/')


@dataclass(frozen=True)
class ResultRecord:
    kind: str
    status: str
    path: str
    message: str
    attempt: str
    at: float
    message_clipped: bool = False
    original_path: str = ''

    def to_value(self) -> dict:
        value = dict(kind=self.kind, status=self.status, path=self.path, message=self.message,
                     attempt=self.attempt, at=self.at)
        if self.message_clipped:
            value['message_clipped'] = True
        if self.original_path:
            value['original_path'] = self.original_path
        return value

    @classmethod
    def from_value(cls, value):
        required = {'kind', 'status', 'path', 'message', 'attempt', 'at'}
        if (not isinstance(value, dict) or not required <= value.keys()
                or value.keys() - required - {'message_clipped', 'original_path'}):
            return None
        kind, status, path = value['kind'], value['status'], value['path']
        if not (kind == 'file' and status in ('ok', 'skip', 'fail') or kind == 'folder' and status == 'reported'):
            return None
        if not absolute_result_path(path):
            return None
        original_path = value.get('original_path', '')
        if original_path != '' and not absolute_result_path(original_path):
            return None
        attempt, at, message = value['attempt'], value['at'], value['message']
        if (not isinstance(attempt, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}', attempt)
                or type(at) not in (int, float) or not 0 <= at <= 253402300799 or not math.isfinite(at)
                or not isinstance(message, str) or type(value.get('message_clipped', False)) is not bool):
            return None
        try:
            message.encode('utf-8')
        except UnicodeError:
            return None
        clipped = bool(value.get('message_clipped')) or len(message) > MAX_RESULT_MESSAGE or '\0' in message
        return cls(kind, status, path, message[:MAX_RESULT_MESSAGE].replace('\0', '\ufffd'), attempt, float(at), clipped,
                   original_path)


@dataclass(frozen=True)
class ResultHistory:
    records: tuple[ResultRecord, ...] = ()
    omitted: int = 0
    unavailable: bool = False

    def to_value(self) -> dict:
        value = {'version': 1, 'omitted': self.omitted, 'records': [r.to_value() for r in self.records]}
        if self.unavailable:
            value['unavailable'] = True
        return value

    def _bounded(self):
        records, omitted = self.records, self.omitted
        while records:
            candidate = ResultHistory(records, omitted, self.unavailable)
            if len(records) <= MAX_RESULT_RECORDS and len(json.dumps(
                    candidate.to_value(), ensure_ascii=False, separators=(',', ':')).encode('utf-8')) <= MAX_RESULT_BYTES:
                return candidate
            records, omitted = records[1:], min(MAX_OMITTED, omitted + 1)
        return ResultHistory((), omitted, self.unavailable)

    def append_event(self, *, kind, status, path, message, attempt, at):
        record = ResultRecord.from_value(dict(kind=kind, status=status, path=path, message=message, attempt=attempt, at=at))
        if record is None:
            return ResultHistory(self.records, min(MAX_OMITTED, self.omitted + 1), True)._bounded()
        if (record.kind == 'folder' and self.records and self.records[-1].kind == 'folder'
                and (record.path, record.attempt) == (self.records[-1].path, self.records[-1].attempt)):
            return self  # transfer heartbeats are not additional output files
        return ResultHistory(self.records + (record,), self.omitted, self.unavailable)._bounded()

    def bounded_persistence(self, byte_budget: int) -> tuple[dict | None, int]:
        """Return a persistence copy and its default-JSON byte size, without trimming live history."""
        if byte_budget <= 0:
            return None, 0
        history = self
        while True:
            value = history.to_value()
            size = len(json.dumps(value, ensure_ascii=False).encode('utf-8'))
            if size <= byte_budget:
                return value, size
            if not history.records:
                return None, 0
            history = ResultHistory(history.records[1:], min(MAX_OMITTED, history.omitted + 1), history.unavailable)

    @classmethod
    def from_value(cls, value):
        if value is None:
            return cls()
        if (not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1
                or not isinstance(value.get('records'), list) or type(value.get('omitted')) is not int
                or not 0 <= value['omitted'] <= MAX_OMITTED or type(value.get('unavailable', False)) is not bool):
            return cls(unavailable=True)
        raw = value['records']
        dropped = max(0, len(raw) - MAX_RESULT_RECORDS)
        omitted = min(MAX_OMITTED, value['omitted'] + dropped)
        history = cls(omitted=omitted, unavailable=value.get('unavailable', False))
        for row in raw[-MAX_RESULT_RECORDS:]:
            record = ResultRecord.from_value(row)
            if record is None:
                history = cls(history.records, min(MAX_OMITTED, history.omitted + 1), True)
            else:
                history = cls(history.records + (record,), history.omitted, history.unavailable)
        return history._bounded()


@dataclass(frozen=True)
class ResultRelocation:
    """A pre-rename capture of exact event objects; apply only after a confirmed filesystem/index commit."""
    captured: tuple

    @classmethod
    def capture(cls, states, old, new):
        if not absolute_result_path(old) or not absolute_result_path(new):
            raise ValueError('absolute folder paths required')
        old, new = os.path.normpath(old), os.path.normpath(new)
        captured = []
        for state in states:
            moves = []
            for record in state.result_history.records:
                try:
                    relative = os.path.relpath(record.path, old)
                except ValueError:  # a different volume
                    continue
                if relative == os.pardir or relative.startswith(os.pardir + os.sep):
                    continue
                target = os.path.normpath(os.path.join(new, relative))
                if absolute_result_path(target):
                    moves.append((record, target))
            if moves:
                captured.append((ResultOwnerRef.capture(state), tuple(moves)))
        return cls(tuple(captured))

    def apply(self, tasks, *, changed_states=None):
        changed = 0
        for owner, moves in self.captured:
            state = tasks.get(owner.task_id)
            if state is None or not owner.matches(state):
                continue
            by_identity = {id(record): (record, target) for record, target in moves}
            records = []
            state_changed = False
            for record in state.result_history.records:
                move = by_identity.get(id(record))
                if move is not None and move[0] is record:
                    record = replace(record, path=move[1], original_path=record.original_path or record.path)
                    changed += 1
                    state_changed = True
                records.append(record)
            if state_changed:
                state.result_history = ResultHistory(tuple(records), state.result_history.omitted,
                                                     state.result_history.unavailable)._bounded()
                if changed_states is not None:
                    changed_states.append(state)
        return changed
