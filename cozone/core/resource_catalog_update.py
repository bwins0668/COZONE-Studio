"""Explicit, anonymous refresh of the two public BTSOU rule tables.

Nothing runs at import time.  The returned candidate is never persisted here.
The transport owns DNS, redirects, process lifetime and cancellation; this layer
additionally limits input, validates each response and records original byte hashes.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import math
import time

from .resource_models import Catalog, FetchResponse
from .resource_rules import parse_catalog
from .resource_transport import ResourceCancelled, ResourceFetchError, fetch, origin_of

RESPOOL_URL = 'https://www.pc936.com/u/UpData/BTSOU_Plus/ResPool.txt'
API_MAPPING_URL = 'https://www.pc936.com/u/UpData/BTSOU_Plus/ApiMapping.txt'
_MAX_TABLE_BYTES = 262144
_TOTAL_SECONDS = 15.0


def _check(stop, deadline):
    if stop is not None and (stop() if callable(stop) else stop.is_set()):
        raise ResourceCancelled('规则同步已取消')
    if time.monotonic() >= deadline:
        raise ResourceFetchError('规则同步超过总时限')


def refresh_catalog(*, stop=None, deadline=None, fetcher=None) -> Catalog:
    """Fetch a preview candidate, preserving failures and partial parser warnings.

    ``deadline`` is an absolute monotonic timestamp; the default is 15 seconds
    for the complete operation. Cancellation propagates as ResourceCancelled;
    fetch or table failures raise ResourceFetchError so callers retain old data.
    A supplied fetcher has the resource_transport.fetch signature and is solely
    intended for injected fixtures. No candidate is installed or persisted.
    """
    now = time.monotonic()
    if deadline is None:
        deadline = now + _TOTAL_SECONDS
    elif isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise ValueError('规则同步时限无效')
    else:
        deadline = min(float(deadline), now + _TOTAL_SECONDS)
    _check(stop, deadline)
    getter = fetch if fetcher is None else fetcher
    metadata = {'fetched_at_utc': datetime.now(timezone.utc).isoformat(),
                'respool_url': RESPOOL_URL, 'api_mapping_url': API_MAPPING_URL,
                'respool_sha256': '', 'api_mapping_sha256': '',
                'online_source_availability': 'unknown'}
    tables = []
    for name, url, key in (('ResPool', RESPOOL_URL, 'respool_sha256'),
                           ('ApiMapping', API_MAPPING_URL, 'api_mapping_sha256')):
        _check(stop, deadline)
        try:
            if not url or not url.startswith('https://'):
                raise ResourceFetchError('公开规则来源URL尚未确认')
            origin = origin_of(url)
            response = getter(url, stop=stop, deadline=deadline, proxy_url=None,
                              allowed_origins=(origin,), allow_loopback=False)
            _check(stop, deadline)
            if not isinstance(response, FetchResponse) or type(response.status) is not int or not 200 <= response.status < 300:
                raise ResourceFetchError('响应状态无效')
            if response.url != url:
                raise ResourceFetchError('拒绝重定向后的规则响应')
            if not isinstance(response.body, bytes) or not response.body or len(response.body) > _MAX_TABLE_BYTES:
                raise ResourceFetchError('响应内容为空、超过上限或格式无效')
            metadata[key] = hashlib.sha256(response.body).hexdigest()
            try:
                table = response.body.decode('utf-8-sig', errors='strict')
            except UnicodeDecodeError:
                raise ResourceFetchError('响应不是有效UTF-8') from None
            tables.append(table)
        except ResourceCancelled:
            raise
        except (ResourceFetchError, ValueError, TypeError) as exc:
            raise ResourceFetchError(f'{name} 获取失败: {str(exc)[:300]}') from None
    try:
        candidate = parse_catalog(tables[0], tables[1])
    except (ValueError, TypeError) as exc:
        raise ResourceFetchError(f'公开规则表无效: {str(exc)[:300]}') from None
    if not candidate.sources:
        raise ResourceFetchError('资源列表没有有效来源，已保留原有规则')
    if any(source.is_api and source.api is None for source in candidate.sources):
        raise ResourceFetchError('API来源缺少有效映射，已保留原有规则')
    metadata.update(candidate.metadata)
    return Catalog(candidate.sources, metadata, candidate.warnings)
