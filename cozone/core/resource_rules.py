"""Offline import of the public tab-separated resource rule format.

Raw catalog rows and API extension columns are retained in Catalog.metadata as
JSON strings because the frozen interchange models have no extension fields.
No source or metadata URL is fetched by this module.
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
from urllib.parse import quote

from .resource_models import ApiMapping, Catalog, MAX_SOURCES, ResourceSource, source_id

_COLUMNS = ('Name', 'REnable', 'Acting', 'Page', 'Division', 'NextPage', 'Web2',
            'EncodeType', 'IsApi', 'NavigationPage', 'FixedRules')
_API_COLUMNS = ('Name', 'ListPath', 'TitleField', 'SizeField', 'HashField', 'DateField',
                'TotalField', 'CodeField', 'SuccessValue', 'PageSize', 'IdField',
                'DetailUrlTemplate', 'HotField')
_API_FIELDS = ('name', 'list_path', 'title_field', 'size_field', 'hash_field', 'date_field',
               'total_field', 'code_field', 'success_value', 'page_size', 'id_field',
               'detail_url_template', 'hot_field')
_MAX_CATALOG = 1024 * 1024


def _bool(value: str, *, optional: bool = False) -> bool | None:
    if not value and optional:
        return None
    if value.casefold() == 'true':
        return True
    if value.casefold() == 'false':
        return False
    raise ValueError('invalid boolean: ' + value[:80])


def _rows(text: str, header: tuple[str, ...]):
    if not isinstance(text, str) or len(text) > _MAX_CATALOG:
        raise ValueError('catalog input too large or not text')
    lines = text.lstrip('﻿').splitlines()
    if not lines or tuple(lines[0].split('\t')[:len(header)]) != header:
        raise ValueError('unrecognized catalog header')
    columns = lines[0].split('\t')
    # The second row is the format's human-readable column descriptions.
    for number, line in enumerate(lines[2:], 3):
        if line.strip():
            cells = line.split('\t')
            yield number, cells + [''] * max(0, len(columns) - len(cells))


def parse_catalog(text: str, api_text: str = '') -> Catalog:
    warnings = []
    mappings = {}
    raw_api = {}
    if api_text:
        for number, cells in _rows(api_text, _API_COLUMNS):
            name = cells[0].strip()
            if not name:
                continue
            if name in mappings:
                raise ValueError(f'duplicate API mapping: {name}')
            try:
                values = dict(zip(_API_FIELDS, cells[:len(_API_FIELDS)]))
                values['page_size'] = int(values['page_size'] or '20')
                mappings[name] = ApiMapping.from_dict(values)
                raw_api[name] = cells
            except (ValueError, TypeError) as exc:
                warnings.append(f'API mapping line {number}: {exc}')
    sources = []
    raw_sources = {}
    seen = set()
    version = ''
    for number, cells in _rows(text, _COLUMNS):
        name = cells[0].strip()
        if name.endswith('='):
            # Only version is imported: subscriptions, reporting endpoints, word
            # lists and other unrelated upstream metadata are deliberately omitted.
            if name == '版本=':
                version = cells[1]
            continue
        if not name:
            continue
        if len(sources) >= MAX_SOURCES:
            warnings.append('source limit exceeded; remaining rows omitted')
            break
        ident = source_id(name)
        if ident in seen:
            warnings.append(f'duplicate source at line {number}: {name}')
            continue
        try:
            web2 = cells[6]
            flags = web2.split('/')
            if not flags or len(flags) > 2 or any(x.strip().casefold() not in ('true', 'false') for x in flags):
                raise ValueError('invalid Web2 flags')
            fixed = _bool(cells[10].strip(), optional=True)
            source = ResourceSource(id=ident, name=name, enabled=_bool(cells[1].strip()),
                needs_proxy=_bool(cells[2].strip()), search_url=cells[3], division=cells[4],
                next_page=cells[5], web2=web2, encoding=cells[7],
                is_api=_bool(cells[8].strip()), navigation_url=cells[9], fixed_rules=fixed,
                api=mappings.get(name),
                note='动态网页资源，需要隔离浏览器；在线可用性未验证' if flags[0].strip().casefold() == 'true' else '')
            # Validate strings and fields with the public DTO's validation contract.
            source = ResourceSource.from_dict(source.to_dict())
            if source.is_api and source.api is None:
                warnings.append(f'{name}: API mapping missing')
            if source.encoding not in ('UrlEncode', 'Base64UrlSafe', 'Hex'):
                warnings.append(f'{name}: unknown encoding {source.encoding!r}')
            sources.append(source)
            seen.add(ident)
            raw_sources[name] = cells
        except (ValueError, TypeError) as exc:
            warnings.append(f'source line {number}: {exc}')
    for name in mappings.keys() - raw_sources.keys():
        warnings.append(f'{name}: API mapping has no source')
    return Catalog(tuple(sources), {'version': version,
        'source_rows_json': json.dumps(raw_sources, ensure_ascii=False),
        'api_rows_json': json.dumps(raw_api, ensure_ascii=False)}, tuple(warnings))


def load_legacy_builtin_catalog() -> Catalog:
    """The unchanged 28-source BTSOU seed, with its original provenance."""
    path = Path(__file__).resolve().parent.parent / 'resources' / 'resource-catalog.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    catalog = parse_catalog(data['respool'], data['api_mapping'])
    metadata = dict(catalog.metadata)
    metadata.update({k: str(v) for k, v in data['provenance'].items()})
    return Catalog(catalog.sources, metadata, catalog.warnings)


def load_additional_catalog() -> Catalog:
    """Read independently verified supplementary rules; perform no requests."""
    path = Path(__file__).resolve().parent.parent / 'resources' / 'resource-catalog-extra.json'
    if path.stat().st_size > _MAX_CATALOG:
        raise ValueError('additional resource catalog too large')
    data = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(data, dict) or set(data) != {'schema', 'version', 'sources', 'provenance'}
            or type(data['schema']) is not int or data['schema'] != 1):
        raise ValueError('invalid additional resource catalog')
    if (not isinstance(data['version'], str) or not 1 <= len(data['version']) <= 256
            or not isinstance(data['sources'], list) or not isinstance(data['provenance'], dict)):
        raise ValueError('invalid additional resource catalog fields')
    sources = tuple(ResourceSource.from_dict(row) for row in data['sources'])
    if len(sources) > MAX_SOURCES or len({source.id for source in sources}) != len(sources):
        raise ValueError('additional resource source limit or duplicate ID')
    legacy_ids = {source.id for source in load_legacy_builtin_catalog().sources}
    if any(source.id in legacy_ids for source in sources):
        raise ValueError('additional catalog must not replace the original source IDs')
    if set(data['provenance']) != {source.id for source in sources}:
        raise ValueError('additional catalog provenance IDs do not match sources')
    for source in sources:
        evidence = data['provenance'][source.id]
        if not isinstance(evidence, dict) or evidence.get('availability') not in ('verified', 'unverified', 'unavailable'):
            raise ValueError('invalid additional source availability')
        if source.enabled and evidence['availability'] != 'verified':
            raise ValueError('unverified additional source cannot be enabled by default')
        if evidence['availability'] == 'verified':
            if (type(evidence.get('http_status')) is not int or not 200 <= evidence['http_status'] < 300
                    or re.fullmatch(r'[0-9a-f]{64}', str(evidence.get('response_sha256', ''))) is None
                    or any(not isinstance(evidence.get(key), str) or not evidence[key].startswith('https://')
                           for key in ('request_url', 'response_url', 'documentation_url'))):
                raise ValueError('verified additional source lacks HTTP provenance')
            try:
                stamp = datetime.fromisoformat(evidence.get('checked_at_utc', '').replace('Z', '+00:00'))
                if stamp.utcoffset() != timedelta(0):
                    raise ValueError('verification timestamp must be UTC')
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError('invalid additional source verification timestamp') from exc
    metadata = {'additional_catalog_version': data['version'],
                'additional_source_ids_json': json.dumps([source.id for source in sources]),
                'additional_provenance_json': json.dumps(data['provenance'], ensure_ascii=False)}
    return Catalog(sources, metadata)


def additional_source_ids() -> tuple[str, ...]:
    return tuple(source.id for source in load_additional_catalog().sources)


def load_builtin_catalog() -> Catalog:
    legacy, extra = load_legacy_builtin_catalog(), load_additional_catalog()
    sources = legacy.sources + extra.sources
    if len(sources) > MAX_SOURCES:
        raise ValueError('combined built-in resource source limit exceeded')
    return Catalog(sources, dict(legacy.metadata, **extra.metadata), legacy.warnings + extra.warnings)


def build_search_url(source: ResourceSource, keyword: str, page: int) -> str:
    if not isinstance(keyword, str) or len(keyword) > 4096 or '\x00' in keyword:
        raise ValueError('invalid search keyword')
    if type(page) is not int or page < 1 or page > 1000000:
        raise ValueError('invalid page')
    if source.encoding == 'UrlEncode':
        encoded = quote(keyword, safe='')
    elif source.encoding == 'Base64UrlSafe':
        encoded = base64.urlsafe_b64encode(keyword.encode('utf-8')).decode('ascii')
    elif source.encoding == 'Hex':
        encoded = keyword.encode('utf-8').hex()
    else:
        raise ValueError('unknown keyword encoding: ' + source.encoding)
    template = source.search_url
    if '{keyword}' not in template or ('{page}' not in template and page != 1):
        raise ValueError('search template does not support requested keyword/page')
    result = template.replace('{keyword}', encoded).replace('{page}', str(page))
    if '{' in result or '}' in result:
        raise ValueError('unknown search template placeholder')
    return result
