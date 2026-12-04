"""Wire-only protocol for an explicit Explorer reveal; no Qt, settings or filesystem I/O."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import re

MAX_WIRE_BYTES = 65536
MAX_PATH_BYTES = 8192
STATES = frozenset({'unchecked', 'requested', 'unsupported', 'missing', 'kind_changed',
                    'unreadable', 'error', 'timeout', 'cancelled'})


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('duplicate field')
        value[key] = item
    return value


def _decode(data, fields):
    if not isinstance(data, bytes) or len(data) > MAX_WIRE_BYTES:
        raise ValueError('wire size')
    value = json.loads(data.decode('utf-8'), object_pairs_hook=_pairs)
    if (not isinstance(value, dict) or type(value.get('version')) is not int
            or value.pop('version', None) != 1 or set(value) != set(fields)):
        raise ValueError('wire fields/version')
    if not isinstance(value['request_id'], str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}', value['request_id']):
        raise ValueError('request id')
    if type(value['generation']) is not int or not 0 <= value['generation'] <= (1 << 63) - 1:
        raise ValueError('generation')
    if not isinstance(value['path'], str) or len(value['path'].encode('utf-8')) > MAX_PATH_BYTES:
        raise ValueError('path')
    if value['kind'] not in ('file', 'folder'):
        raise ValueError('kind')
    return value


def _wire(value):
    raw = json.dumps({'version': 1, **value}, ensure_ascii=False, allow_nan=False,
                     separators=(',', ':')).encode('utf-8')
    if len(raw) > MAX_WIRE_BYTES:
        raise ValueError('wire size')
    return raw


@dataclass(frozen=True)
class RevealRequest:
    request_id: str
    generation: int
    path: str
    kind: str
    reveal: bool = False

    def to_bytes(self):
        raw = _wire(asdict(self))
        self.from_bytes(raw)
        return raw

    @classmethod
    def from_bytes(cls, data):
        value = _decode(data, cls.__dataclass_fields__)
        if type(value['reveal']) is not bool:
            raise ValueError('reveal')
        return cls(**value)


@dataclass(frozen=True)
class RevealResponse:
    request_id: str
    generation: int
    path: str
    kind: str
    state: str = 'unchecked'
    reason: str = 'not_requested'

    def to_bytes(self):
        raw = _wire(asdict(self))
        self.from_bytes(raw)
        return raw

    @classmethod
    def from_bytes(cls, data):
        value = _decode(data, cls.__dataclass_fields__)
        if not isinstance(value['state'], str) or value['state'] not in STATES:
            raise ValueError('state')
        if not isinstance(value['reason'], str) or not re.fullmatch(r'[a-z_]{0,80}', value['reason']):
            raise ValueError('reason')
        return cls(**value)

    def matches(self, request):
        return (self.request_id, self.generation, self.path, self.kind) == (
            request.request_id, request.generation, request.path, request.kind)

    @classmethod
    def failure(cls, request, state, reason):
        return cls(request.request_id, request.generation, request.path, request.kind, state, reason)
