"""Descriptive platform/media capabilities, never routing or download authorization.

The catalog separates offline adapter matching, anonymous page observations and
actual runtime verification. Loading or looking up a row does not import a media
SDK, inspect settings, perform DNS or read credentials. Callers may keep the
immutable tuple returned by ``load_platform_capabilities`` for repeated lookups.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import ipaddress
import json
from pathlib import Path
import re
from typing import Iterable
from urllib.parse import urlsplit

MAX_CATALOG_BYTES = 262144
MAX_CAPABILITIES = 128
MODES = frozenset({'adapter', 'public_page', 'conditional_capture', 'restricted'})
MEDIA_TYPES = frozenset({'image', 'video', 'audio', 'subtitle', 'document', 'hls', 'dash', 'rss'})
VERIFICATION_LEVELS = frozenset({'not_verified', 'offline_rule_match', 'anonymous_public_metadata',
                               'anonymous_probe_blocked', 'local_fixture', 'anonymous_runtime'})
IMPLEMENTATION_STATES = frozenset({'existing_adapter', 'integration_pending', 'implemented'})
_EVIDENCE_STATUSES = {'offline': {'rule_match', 'source_reviewed', 'not_run'},
                      'anonymous': {'public_metadata', 'blocked', 'not_run'},
                      'runtime': {'fixture_verified', 'anonymous_verified', 'not_run'}}
_LEVEL_EVIDENCE = {'offline_rule_match': ('offline', {'rule_match', 'source_reviewed'}),
                   'anonymous_public_metadata': ('anonymous', {'public_metadata'}),
                   'anonymous_probe_blocked': ('anonymous', {'blocked'}),
                   'local_fixture': ('runtime', {'fixture_verified'}),
                   'anonymous_runtime': ('runtime', {'anonymous_verified'})}
_ID = re.compile(r'[a-z][a-z0-9_]{2,63}\Z')
_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+'
                   r'[a-z](?:[a-z0-9-]{0,61}[a-z0-9])\Z')


class CapabilityCatalogError(ValueError):
    """The bundled or explicitly supplied capability catalog is invalid."""


@dataclass(frozen=True)
class CapabilityEvidence:
    kind: str
    status: str
    checked_at: str
    note: str
    source_refs: tuple[str, ...]

    def to_dict(self) -> dict:
        return dict(kind=self.kind, status=self.status, checked_at=self.checked_at,
                    note=self.note, source_refs=list(self.source_refs))


@dataclass(frozen=True)
class PlatformCapability:
    id: str
    name: str
    media_types: tuple[str, ...]
    mode: str
    verification_level: str
    implementation_status: str
    constraints: tuple[str, ...]
    source_refs: tuple[str, ...]
    evidence: tuple[CapabilityEvidence, ...]
    hosts: tuple[str, ...] = ()
    include_subdomains: bool = False
    paths: tuple[str, ...] = ()
    path_prefixes: tuple[str, ...] = ()
    extensions: tuple[str, ...] = ()
    adapter: str = ''

    @property
    def ready(self) -> bool:
        """A recorded implemented workflow was verified; this is still not URL permission."""
        return self.mode != 'restricted' and self.implementation_status == 'implemented' and any(
            item.kind == 'runtime' and item.status in {'fixture_verified', 'anonymous_verified'}
            for item in self.evidence)

    def to_dict(self) -> dict:
        return dict(id=self.id, name=self.name, media_types=list(self.media_types), mode=self.mode,
                    verification_level=self.verification_level, implementation_status=self.implementation_status,
                    constraints=list(self.constraints), source_refs=list(self.source_refs),
                    evidence=[item.to_dict() for item in self.evidence], hosts=list(self.hosts),
                    include_subdomains=self.include_subdomains, paths=list(self.paths),
                    path_prefixes=list(self.path_prefixes), extensions=list(self.extensions), adapter=self.adapter)


def _need(condition, message):
    if not condition:
        raise CapabilityCatalogError(message)


def _text(value, field, *, limit=500, empty=False):
    _need(type(value) is str and (empty or bool(value)) and len(value) <= limit,
          f'Invalid {field}')
    _need(not any(ord(char) < 32 or ord(char) == 127 for char in value), f'Control character in {field}')
    return value


def _strings(value, field, *, empty=False, limit=32):
    _need(type(value) is list and (empty or bool(value)) and len(value) <= limit, f'Invalid {field}')
    result = tuple(_text(item, field) for item in value)
    _need(len(result) == len(set(result)), f'Duplicate {field}')
    return result


def _date(value, field, *, empty=False):
    value = _text(value, field, limit=10, empty=empty)
    if not value and empty:
        return value
    try:
        _need(date.fromisoformat(value).isoformat() == value, f'Invalid {field}')
    except ValueError as error:
        raise CapabilityCatalogError(f'Invalid {field}') from error
    return value


def _source_refs(value):
    result = _strings(value, 'source_refs', limit=16)
    for reference in result:
        try:
            parsed = urlsplit(reference)
            host = parsed.hostname or ''
            _need(parsed.scheme == 'https' and bool(_HOST.fullmatch(host)) and parsed.username is None
                  and parsed.password is None and parsed.port in (None, 443)
                  and not parsed.query and not parsed.fragment,
                  'Source references must be credential-free HTTPS URLs without query/fragment tokens')
        except ValueError as error:
            raise CapabilityCatalogError('Invalid source reference URL') from error
    return result


def _keys(value, required, name):
    _need(type(value) is dict and set(value) == set(required), f'Invalid {name} fields')


def _object(pairs):
    result = {}
    for key, value in pairs:
        _need(key not in result, f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def _evidence(value, as_of):
    _need(type(value) is list and len(value) == 3, 'Each row requires offline, anonymous and runtime evidence')
    result = []
    for item in value:
        _keys(item, ('kind', 'status', 'checked_at', 'note', 'source_refs'), 'evidence')
        kind, status = item['kind'], item['status']
        _need(type(kind) is str and kind in _EVIDENCE_STATUSES, 'Invalid evidence kind')
        _need(type(status) is str and status in _EVIDENCE_STATUSES[kind], 'Invalid evidence status')
        checked = _date(item['checked_at'], 'checked_at', empty=status == 'not_run')
        _need((status != 'not_run' or checked == '') and checked <= as_of, 'Invalid evidence date')
        result.append(CapabilityEvidence(kind, status, checked, _text(item['note'], 'evidence note'),
                                         _source_refs(item['source_refs'])))
    _need({item.kind for item in result} == set(_EVIDENCE_STATUSES), 'Duplicate or missing evidence kind')
    return tuple(result)


def load_platform_capabilities(path: str | Path | None = None) -> tuple[PlatformCapability, ...]:
    """Load the strict bundled catalog or an explicit test/catalog path, without network or settings."""
    target = (Path(path) if path is not None else
              Path(__file__).resolve().parents[1] / 'resources/platform-capabilities.json')
    try:
        with target.open('rb') as stream:
            raw = stream.read(MAX_CATALOG_BYTES + 1)
        _need(len(raw) <= MAX_CATALOG_BYTES, 'Capability catalog exceeds byte limit')
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CapabilityCatalogError('Cannot load capability catalog') from error
    _keys(data, ('schema', 'version', 'as_of', 'semantics', 'capabilities'), 'catalog')
    _need(type(data['schema']) is int and data['schema'] == 1, 'Unsupported capability schema')
    _need(type(data['version']) is str and bool(re.fullmatch(r'\d+\.\d+\.\d+', data['version'])),
          'Invalid catalog version')
    as_of = _date(data['as_of'], 'as_of')
    _text(data['semantics'], 'semantics', limit=2000)
    rows = data['capabilities']
    _need(type(rows) is list and 0 < len(rows) <= MAX_CAPABILITIES, 'Invalid capability count')
    result = []
    fields = tuple(PlatformCapability.__dataclass_fields__)
    for row in rows:
        _keys(row, fields, 'capability')
        ident = _text(row['id'], 'id', limit=64)
        _need(bool(_ID.fullmatch(ident)), 'Invalid capability id')
        name = _text(row['name'], 'name', limit=100)
        media = _strings(row['media_types'], 'media_types', limit=len(MEDIA_TYPES))
        _need(set(media) <= MEDIA_TYPES, 'Unknown media type')
        for field, allowed in (('mode', MODES), ('verification_level', VERIFICATION_LEVELS),
                               ('implementation_status', IMPLEMENTATION_STATES)):
            _need(type(row[field]) is str and row[field] in allowed, f'Invalid {field}')
        hosts = _strings(row['hosts'], 'hosts', empty=True, limit=16)
        _need(all(bool(_HOST.fullmatch(host)) and host == host.lower() for host in hosts), 'Invalid catalog host')
        _need(type(row['include_subdomains']) is bool, 'include_subdomains must be boolean')
        paths = _strings(row['paths'], 'paths', empty=True, limit=32)
        prefixes = _strings(row['path_prefixes'], 'path_prefixes', empty=True, limit=16)
        _need(all(item.startswith('/') and not any(char in item for char in '?#!\\') for item in paths + prefixes),
              'Invalid catalog path')
        extensions = _strings(row['extensions'], 'extensions', empty=True, limit=32)
        _need(all(bool(re.fullmatch(r'\.[a-z0-9]{1,12}', item)) for item in extensions), 'Invalid extension')
        evidence = _evidence(row['evidence'], as_of)
        expected = _LEVEL_EVIDENCE.get(row['verification_level'])
        _need(expected is None or any(item.kind == expected[0] and item.status in expected[1] for item in evidence),
              'Verification level lacks matching evidence')
        adapter = _text(row['adapter'], 'adapter', limit=150, empty=True)
        _need(bool(adapter) == (row['mode'] == 'adapter'), 'Only adapter rows have adapter identity')
        if adapter:
            _need(bool(re.fullmatch(r'(?:yt-dlp|gallery-dl):[A-Za-z0-9_:,-]+', adapter)), 'Invalid adapter identity')
        result.append(PlatformCapability(ident, name, media, row['mode'], row['verification_level'],
            row['implementation_status'], _strings(row['constraints'], 'constraints', limit=12),
            _source_refs(row['source_refs']), evidence, hosts, row['include_subdomains'], paths,
            prefixes, extensions, adapter))
    _need(len({item.id for item in result}) == len(result), 'Duplicate capability id')
    _need(sum(not (item.hosts or item.paths or item.path_prefixes or item.extensions) for item in result) <= 1,
          'More than one generic page fallback')
    return tuple(result)


def _lookup_parts(url):
    if type(url) is not str or not url or len(url) > 4096 or any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        return None
    if '\\' in url:
        return None
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').rstrip('.').encode('idna').decode('ascii').lower()
        if (parsed.scheme.lower() not in {'http', 'https'} or not host or parsed.username is not None
                or parsed.password is not None):
            return None
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            if not _HOST.fullmatch(host) or host.endswith(('.localhost', '.local')):
                return None
        return host, parsed.path or '/'
    except (ValueError, UnicodeError):
        return None


def lookup_capability(url: str, capabilities: Iterable[PlatformCapability] | None = None) -> PlatformCapability | None:
    """Return the best descriptive row; a URL match is not online verification or permission.

    Known hosts win over generic suffix/path hints. Public literal IPs may match
    generic media; DNS names are only checked syntactically, never resolved here.
    Input URLs/signature queries are not persisted or copied into the result.
    """
    parts = _lookup_parts(url)
    if parts is None:
        return None
    host, path = parts
    rows = load_platform_capabilities() if capabilities is None else tuple(capabilities)
    if not all(isinstance(item, PlatformCapability) for item in rows):
        raise TypeError('capabilities must contain PlatformCapability records')
    matches = []
    for index, item in enumerate(rows):
        domains = [domain for domain in item.hosts if host == domain or
                   (item.include_subdomains and host.endswith('.' + domain))]
        exact = path in item.paths
        prefixes = [prefix for prefix in item.path_prefixes
                    if path == prefix or path.startswith(prefix.rstrip('/') + '/')]
        extension = any(path.lower().endswith(suffix) for suffix in item.extensions)
        filtered = bool(item.paths or item.path_prefixes or item.extensions)
        if item.hosts:
            if not domains or (filtered and not (exact or prefixes or extension)):
                continue
            score = (3, int(exact), max(map(len, prefixes), default=0), max(map(len, domains)), -index)
        elif extension:
            score = (2, 0, 0, 0, -index)
        elif exact or prefixes:
            score = (1, int(exact), max(map(len, prefixes), default=0), 0, -index)
        elif not filtered:
            score = (0, 0, 0, 0, -index)
        else:
            continue
        matches.append((score, item))
    return max(matches, key=lambda pair: pair[0])[1] if matches else None
