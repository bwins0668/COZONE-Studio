"""Explicit resource interchange; default exports omit link credentials and trackers.

CSV formula-looking fields receive a leading apostrophe, which is retained on
import (it is not possible to distinguish it from an original apostrophe).
"""
from __future__ import annotations

import csv
from dataclasses import fields, replace
import io
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit, urlunsplit

from . import durable
from .resource_models import MAX_RESULTS, ResourceHit
from .torrent_meta import parse_magnet

_FIELDS = tuple(f.name for f in fields(ResourceHit))
_MAX_BYTES = 64 * 1024 * 1024


class ResourceExportCancelled(Exception):
    pass


def _cancelled(stop):
    return bool(stop and (stop() if callable(stop) else stop.is_set()))


def _safe_hit(hit):
    magnet = ''
    if hit.magnet:
        try:
            parsed = parse_magnet(hit.magnet)
            xt = []
            if parsed.btih:
                xt.append('xt=urn:btih:' + parsed.btih)
            if parsed.btmh:
                xt.append('xt=urn:btmh:' + parsed.btmh)
            if xt:
                magnet = 'magnet:?' + '&'.join(xt)
        except (TypeError, ValueError):
            pass
    detail = ''
    try:
        u = urlsplit(hit.detail_url)
        if u.scheme.lower() in ('http', 'https') and u.hostname:
            host = u.hostname
            if ':' in host:
                host = '[' + host + ']'
            if u.port is not None:
                host += ':' + str(u.port)
            # A URL path can also carry credentials. Default output keeps only
            # origin, and explicitly marks the entire export as redacted.
            detail = urlunsplit((u.scheme.lower(), host, '', '', ''))
    except ValueError:
        pass
    def safe_origin(key):
        # Imported aliases are untrusted and may themselves contain credentials.
        if key.startswith('result:'):
            digest = key[7:]
            return len(digest) == 64 and all(c in '0123456789abcdef' for c in digest)
        if key.startswith('bt:'):
            digest = key[3:]
            if digest.startswith('m'):
                digest = digest[1:]
                return len(digest) == 64 and all(c in '0123456789abcdef' for c in digest)
            return len(digest) == 40 and all(c in '0123456789abcdef' for c in digest)
        return False
    return replace(hit, magnet=magnet, detail_url=detail,
                   origin_keys=tuple(k for k in hit.origin_keys if safe_origin(k)))


def _csv_safe(value):
    s = str(value)
    if s.lstrip(' \t\r\n').startswith(('=', '+', '-', '@')) or s.startswith(('\t', '\r', '\n')):
        return "'" + s
    return s


def export_hits(hits, path, format='json', *, include_sensitive=False, stop=None):
    """Export atomically; full links require include_sensitive=True explicitly.

    Cancellation raises ResourceExportCancelled before replacing the destination.
    JSON records link redaction in its envelope; CSV has a redacted column.
    Redaction also omits aliases that are not canonical result/BT keys, because
    arbitrary imported aliases may themselves contain credentials.
    """
    if format not in ('json', 'csv'):
        raise ValueError('不支持的导出格式')
    if type(include_sensitive) is not bool:
        raise TypeError('include_sensitive 必须是布尔值')
    data = []
    for hit in hits:
        if _cancelled(stop):
            raise ResourceExportCancelled()
        if len(data) >= MAX_RESULTS:
            raise ValueError('结果过多')
        if not isinstance(hit, ResourceHit):
            raise TypeError('需要 ResourceHit')
        data.append((hit if include_sensitive else _safe_hit(hit)).to_dict())
    if format == 'json':
        text = json.dumps({'version': 1, 'links_redacted': not include_sensitive, 'hits': data}, ensure_ascii=False, indent=2)
    else:
        output = io.StringIO(newline='')
        writer = csv.DictWriter(output, fieldnames=(*_FIELDS, 'links_redacted'), lineterminator='\n')
        writer.writeheader()
        for item in data:
            item['sources'] = json.dumps(item['sources'], ensure_ascii=False)
            item['origin_keys'] = json.dumps(item['origin_keys'], ensure_ascii=False)
            item['size_bytes'] = '' if item['size_bytes'] is None else str(item['size_bytes'])
            item['links_redacted'] = 'false' if include_sensitive else 'true'
            writer.writerow({k: _csv_safe(v) for k, v in item.items()})
        text = output.getvalue()
    if len(text.encode('utf-8')) > _MAX_BYTES:
        raise ValueError('导出过大')
    if _cancelled(stop):
        raise ResourceExportCancelled()
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if _cancelled(stop):
            raise ResourceExportCancelled()
        durable.fsync_replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return len(data)


def import_hits(path):
    path = Path(path)
    with path.open('rb') as file:
        content = file.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise ValueError('导入过大')
    text = content.decode('utf-8-sig')
    if path.suffix.lower() == '.csv':
        reader = csv.DictReader(io.StringIO(text, newline=''))
        # Files created before origin_keys was introduced remain readable.
        if not reader.fieldnames or not (set(_FIELDS) - {'origin_keys'}).issubset(reader.fieldnames):
            raise ValueError('CSV 字段无效')
        result = []
        for row in reader:
            if len(result) >= MAX_RESULTS:
                raise ValueError('结果过多')
            value = {k: row[k] for k in _FIELDS if k in row}
            value['size_bytes'] = int(value['size_bytes']) if value['size_bytes'] else None
            value['sources'] = json.loads(value['sources'])
            if 'origin_keys' in value:
                value['origin_keys'] = json.loads(value['origin_keys'])
            result.append(ResourceHit.from_dict(value))
        return tuple(result)
    obj = json.loads(text)
    if not isinstance(obj, dict) or type(obj.get('version')) is not int or obj['version'] != 1 or not isinstance(obj.get('hits'), list):
        raise ValueError('资源导入格式或版本无效')
    if len(obj['hits']) > MAX_RESULTS:
        raise ValueError('结果过多')
    return tuple(ResourceHit.from_dict(item) for item in obj['hits'])
