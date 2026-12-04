"""Explicit inspection proves only current metadata, never download completeness or write permission."""
from dataclasses import replace
import json
import stat
from types import SimpleNamespace

import pytest

from cozone.core.result_probe import MAX_WIRE_BYTES, ResultProbeRequest, ResultProbeResponse
from cozone.core.result_probe_worker import inspect


def request(path, *, active=True, kind='file'):
    return ResultProbeRequest('one-request', 7, str(path), kind, active)


def test_unrequested_and_unsupported_paths_never_reach_the_filesystem():
    def forbidden(path):
        pytest.fail('metadata-only request reached filesystem')
    for path in ('C:\\recorded\\x', '\\\\server\\share\\x', 'relative', '\\\\?\\GLOBALROOT\\x'):
        response = inspect(request(path, active=False), stat_path=forbidden)
        assert response.state == 'unchecked' and response.exists is None and response.checked_at is None
    for path in ('relative', 'C:relative', '\\\\?\\GLOBALROOT\\x', 'C:\\x:stream', 'C:\\bad\0name'):
        response = inspect(request(path), stat_path=forbidden)
        assert response.state == 'unsupported' and response.exists is None and response.checked_at is None


def test_real_metadata_distinguishes_zero_bytes_kind_changes_and_missing_without_creation(og_tmp):
    path = og_tmp / 'empty.bin'
    path.write_bytes(b'')
    present = inspect(request(path))
    assert present.state == 'present' and present.exists is True and present.size == 0
    assert present.actual_kind == 'file' and present.checked_at and present.matches(request(path))
    assert ResultProbeResponse.from_bytes(present.to_bytes()) == present
    wrong_kind = inspect(request(og_tmp))
    assert wrong_kind.state == 'kind_changed' and wrong_kind.exists is True and wrong_kind.actual_kind == 'folder'
    absent = inspect(request(og_tmp / 'not-created/file.bin'))
    assert absent.state == 'missing' and absent.exists is False and absent.checked_at
    assert not (og_tmp / 'not-created').exists()


@pytest.mark.parametrize('error,state,reason', [
    (PermissionError('synthetic permission'), 'unreadable', 'permission_denied'),
    (OSError('synthetic inaccessible storage'), 'unreadable', 'os_error'),
    (RuntimeError('synthetic backend problem'), 'error', 'probe_failed')])
def test_errors_remain_unknown_not_a_false_missing_file(error, state, reason):
    seen = []
    def backend(path):
        seen.append(path)
        raise error
    req = request('C:\\recorded\\one.bin')
    response = inspect(req, stat_path=backend)
    assert seen == [req.path] and response.state == state and response.reason == reason
    assert response.exists is None and response.size is None
    assert ResultProbeResponse.from_bytes(response.to_bytes()) == response


def test_explicit_unc_inspection_uses_only_the_injected_backend_no_real_share_access():
    seen = []
    def backend(path):
        seen.append(path)
        return SimpleNamespace(st_mode=stat.S_IFREG, st_size=5, st_mtime=100.0)
    req = request('\\\\synthetic-server\\synthetic-share\\one.bin')
    response = inspect(req, stat_path=backend)
    assert seen == [req.path] and response.matches(req) and response.state == 'present' and response.size == 5


@pytest.mark.parametrize('metadata', [
    SimpleNamespace(st_mode=stat.S_IFREG, st_size=True, st_mtime=1.0),
    SimpleNamespace(st_mode=stat.S_IFREG, st_size=-1, st_mtime=1.0),
    SimpleNamespace(st_mode=stat.S_IFREG, st_size=5, st_mtime=10 ** 400),
    SimpleNamespace(st_mode=stat.S_IFREG, st_size=5, st_mtime=float('nan')),
    None])
def test_invalid_backend_data_cannot_confirm_a_file(metadata):
    response = inspect(request('C:\\recorded\\x'), stat_path=lambda path: metadata)
    assert response.state == 'error' and response.reason == 'invalid_metadata' and response.exists is None


@pytest.mark.parametrize('patch', [{'generation': True}, {'inspect_path': 1}, {'kind': 'application'},
                                  {'version': True}, {'extra': 'ignored?'}, {'path': 'x' * 8193}])
def test_request_wire_rejects_ambiguous_or_oversized_values(patch):
    raw = json.loads(request('C:\\x').to_bytes())
    raw.update(patch)
    with pytest.raises((ValueError, UnicodeError)):
        ResultProbeRequest.from_bytes(json.dumps(raw).encode())


@pytest.mark.parametrize('patch', [{'actual_kind': 'folder'}, {'size': True}, {'checked_at': None},
                                  {'state': 'missing'}, {'mtime': 10 ** 400}, {'generation': True}])
def test_response_wire_rejects_forged_metadata_and_bad_identity(patch):
    response = ResultProbeResponse('one-request', 7, 'C:\\x', 'file', state='present',
                                   reason='path_metadata', actual_kind='file', checked_at=100.0, size=5, mtime=90.0)
    raw = json.loads(response.to_bytes())
    raw.update(patch)
    with pytest.raises((ValueError, UnicodeError)):
        ResultProbeResponse.from_bytes(json.dumps(raw).encode())


def test_timeout_and_identity_mismatch_never_claim_a_checked_path():
    req = request('C:\\recorded\\one.bin')
    response = ResultProbeResponse.failure(req, 'timeout', 'deadline')
    assert response.exists is None and response.checked_at is None and response.matches(req)
    assert not response.matches(replace(req, path='C:\\different\\one.bin'))
    assert not response.matches(replace(req, generation=8))
    assert not response.matches(replace(req, kind='folder'))
    with pytest.raises(ValueError):
        ResultProbeRequest.from_bytes(b' ' * (MAX_WIRE_BYTES + 1))
