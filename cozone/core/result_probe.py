"""Wire-only protocol for explicitly inspecting one recorded path. No settings, Qt or filesystem I/O."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import re

MAX_WIRE_BYTES = 65536
MAX_PATH_CHARS = 8192
STATES = frozenset({'unchecked', 'present', 'missing', 'unreadable', 'kind_changed',
                    'unsupported', 'timeout', 'cancelled', 'error'})


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError('text')
    value.encode('utf-8')


def _identity(request_id, generation):
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}', request_id):
        raise ValueError('request id')
    if type(generation) is not int or not 0 <= generation <= (1 << 63) - 1:
        raise ValueError('generation')


def _decode(data, fields):
    if not isinstance(data, bytes) or len(data) > MAX_WIRE_BYTES:
        raise ValueError('wire size')
    value = json.loads(data.decode('utf-8'))
    if (not isinstance(value, dict) or type(value.get('version')) is not int or value.pop('version', None) != 1
            or set(value) != set(fields)):
        raise ValueError('wire fields/version')
    return value


def _wire(value):
    raw = json.dumps({'version': 1, **value}, ensure_ascii=False, allow_nan=False,
                     separators=(',', ':')).encode('utf-8')
    if len(raw) > MAX_WIRE_BYTES:
        raise ValueError('wire size')
    return raw


@dataclass(frozen=True)
class ResultProbeRequest:
    request_id: str
    generation: int
    path: str
    kind: str
    inspect_path: bool = False

    def to_bytes(self):
        raw = _wire(asdict(self))
        self.from_bytes(raw)
        return raw

    @classmethod
    def from_bytes(cls, data):
        value = _decode(data, cls.__dataclass_fields__)
        _identity(value['request_id'], value['generation'])
        _text(value['path'], MAX_PATH_CHARS)
        if value['kind'] not in ('file', 'folder') or type(value['inspect_path']) is not bool:
            raise ValueError('request kind/inspection')
        return cls(**value)


@dataclass(frozen=True)
class ResultProbeResponse:
    request_id: str
    generation: int
    path: str
    kind: str
    state: str = 'unchecked'
    reason: str = 'not_requested'
    actual_kind: str = ''
    checked_at: float | None = None
    size: int | None = None
    mtime: float | None = None

    @property
    def exists(self):
        return True if self.state in {'present', 'kind_changed'} else False if self.state == 'missing' else None

    def matches(self, request):
        return (self.request_id, self.generation, self.path, self.kind) == (
            request.request_id, request.generation, request.path, request.kind)

    def to_bytes(self):
        raw = _wire(asdict(self))
        self.from_bytes(raw)
        return raw

    @classmethod
    def failure(cls, request, state, reason):
        return cls(request.request_id, request.generation, request.path, request.kind, state=state, reason=reason)

    @classmethod
    def from_bytes(cls, data):
        value = _decode(data, cls.__dataclass_fields__)
        _identity(value['request_id'], value['generation'])
        _text(value['path'], MAX_PATH_CHARS)
        if value['kind'] not in ('file', 'folder') or not isinstance(value['state'], str) or value['state'] not in STATES:
            raise ValueError('response kind/state')
        if not isinstance(value['reason'], str) or not re.fullmatch(r'[a-z_]{0,80}', value['reason']):
            raise ValueError('response reason')
        if value['actual_kind'] not in ('', 'file', 'folder', 'other'):
            raise ValueError('actual kind')
        for name in ('checked_at', 'mtime'):
            number = value[name]
            if number is not None and (type(number) not in (int, float)
                                      or not -253402300799 <= number <= 253402300799 or not math.isfinite(number)):
                raise ValueError(name)
        size = value['size']
        if size is not None and (type(size) is not int or not 0 <= size <= (1 << 63) - 1):
            raise ValueError('size')
        observed = value['state'] in {'present', 'kind_changed', 'missing', 'unreadable'}
        if observed != (value['checked_at'] is not None) or value['checked_at'] is not None and value['checked_at'] < 0:
            raise ValueError('observation time')
        exists = value['state'] in {'present', 'kind_changed'}
        if exists:
            if value['actual_kind'] not in ('file', 'folder', 'other') or value['mtime'] is None:
                raise ValueError('observed metadata')
            if (value['actual_kind'] == 'file') != (size is not None):
                raise ValueError('file size')
            if (value['actual_kind'] == value['kind']) != (value['state'] == 'present'):
                raise ValueError('kind mismatch')
        elif value['actual_kind'] or size is not None or value['mtime'] is not None:
            raise ValueError('unobserved metadata')
        return cls(**value)
