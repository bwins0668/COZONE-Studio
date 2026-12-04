import hashlib
import json
import threading

import pytest

from cozone.core.resource_models import FetchResponse
from cozone.core.resource_rules import load_builtin_catalog, load_legacy_builtin_catalog
from cozone.core import resource_catalog_update as update
from cozone.core.resource_transport import ResourceCancelled, ResourceFetchError

RES = ('Name\tREnable\tActing\tPage\tDivision\tNextPage\tWeb2\tEncodeType\tIsApi\tNavigationPage\tFixedRules\n'
       'column descriptions\n版本=\t42\n订阅=\thttps://secret.invalid/private\n'
       'X\tTRUE\tFALSE\thttps://example.test/?q={keyword}&p={page}\t<h2>\t下一页\tTRUE/FALSE\tUrlEncode\tFALSE\t\t\n').encode()
API = ('Name\tListPath\tTitleField\tSizeField\tHashField\tDateField\tTotalField\tCodeField\tSuccessValue\tPageSize\tIdField\tDetailUrlTemplate\tHotField\n'
       'column descriptions\n').encode()


@pytest.fixture(autouse=True)
def fixture_endpoints(monkeypatch):
    # These are fixture identifiers only, never contacted by the fake fetchers.
    monkeypatch.setattr(update, 'RESPOOL_URL', 'https://rules.example.test/ResPool.txt')
    monkeypatch.setattr(update, 'API_MAPPING_URL', 'https://rules.example.test/ApiMapping.txt')


def test_refresh_explicit_fixed_urls_preview_and_hashes():
    calls = []
    def fake(url, **kw):
        calls.append((url, kw))
        return FetchResponse(url, 200, RES if len(calls) == 1 else API)
    result = update.refresh_catalog(fetcher=fake)
    assert len(calls) == 2 and all(url.startswith('https://') for url, _ in calls)
    assert [call[0] for call in calls] == [update.RESPOOL_URL, update.API_MAPPING_URL]
    assert all(kw['proxy_url'] is None and not kw['allow_loopback'] and len(kw['allowed_origins']) == 1 for _, kw in calls)
    assert calls[0][1]['deadline'] == calls[1][1]['deadline']
    assert len(result.sources) == 1 and result.sources[0].browser_required
    assert result.metadata['respool_sha256'] == hashlib.sha256(RES).hexdigest()
    assert result.metadata['api_mapping_sha256'] == hashlib.sha256(API).hexdigest()
    assert result.metadata['online_source_availability'] == 'unknown'
    assert 'secret.invalid' not in json.dumps(result.metadata)
    assert len(load_legacy_builtin_catalog().sources) == 28
    assert len(load_builtin_catalog().sources) == 35


def test_partial_bad_and_cross_origin_are_visible():
    def bad_api(url, **kw):
        return FetchResponse(url, 200, RES if url == update.RESPOOL_URL else b'bad table')
    with pytest.raises(ResourceFetchError, match='公开规则表无效'):
        update.refresh_catalog(fetcher=bad_api)
    def failed(url, **kw):
        if url == update.RESPOOL_URL:
            raise ResourceFetchError('offline fixture')
        return FetchResponse('https://other.invalid/a', 200, API)
    with pytest.raises(ResourceFetchError, match='offline fixture'):
        update.refresh_catalog(fetcher=failed)
    def redirected(url, **kw):
        return FetchResponse('https://other.invalid/a', 200, API)
    with pytest.raises(ResourceFetchError, match='重定向'):
        update.refresh_catalog(fetcher=redirected)


def test_cancel_and_invalid_utf8():
    stop = threading.Event()
    stop.set()
    with pytest.raises(ResourceCancelled):
        update.refresh_catalog(stop=stop, fetcher=lambda *a, **kw: pytest.fail('must not fetch'))
    def invalid(url, **kw):
        return FetchResponse(url, 200, b'\xff')
    with pytest.raises(ResourceFetchError, match='UTF-8'):
        update.refresh_catalog(fetcher=invalid)


def test_partial_rows_and_missing_api_mapping():
    def partial(url, **kw):
        return FetchResponse(url, 200, (RES + b'bad\tinvalid\n') if url == update.RESPOOL_URL else API)
    candidate = update.refresh_catalog(fetcher=partial)
    assert len(candidate.sources) == 1 and candidate.warnings
    api_source = RES.replace(b'\tFALSE\t\t\n', b'\tTRUE\t\t\n')
    def missing_mapping(url, **kw):
        return FetchResponse(url, 200, api_source if url == update.RESPOOL_URL else API)
    with pytest.raises(ResourceFetchError, match='API来源缺少有效映射'):
        update.refresh_catalog(fetcher=missing_mapping)
