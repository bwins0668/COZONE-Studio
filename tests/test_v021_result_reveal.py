"""All successful reveal operations use FakeAPI; no test opens Explorer or a downloaded file."""
from dataclasses import replace
import json
import stat
from types import SimpleNamespace

import pytest

from cozone.core.result_reveal import MAX_PATH_BYTES, MAX_WIRE_BYTES, RevealRequest, RevealResponse, STATES
from cozone.core import result_reveal_worker as RW


def request(path=r'C:\recorded\saved.exe', *, kind='file', active=True):
    return RevealRequest('reveal-test', 7, str(path), kind, active)


def metadata(kind='file'):
    return SimpleNamespace(st_mode=stat.S_IFREG if kind == 'file' else stat.S_IFDIR, st_size=5, st_mtime=1.0)


def forbidden(*args, **kwargs):
    pytest.fail('unrequested/invalid request crossed the stat or Shell boundary')


class FakeAPI:
    def __init__(self, *, init=0, parse=0, pidl=0x100001234, attrs=RW.SFGAO_FILESYSTEM, opened=0, fail=None):
        self.events = []
        self.init, self.parse_code, self.pidl, self.attrs, self.opened, self.fail = init, parse, pidl, attrs, opened, fail

    def _event(self, name, *args):
        self.events.append((name, *args))
        if self.fail == name:
            raise RuntimeError('synthetic ' + name + ' failure')

    def initialize(self):
        self._event('initialize')
        return self.init

    def parse(self, path):
        self._event('parse', path)
        return self.parse_code, self.pidl, self.attrs

    def select(self, pidl):
        self._event('select', pidl)
        return self.opened

    def free(self, pidl):
        self._event('free', pidl)

    def uninitialize(self):
        self._event('uninitialize')


def perform(req, api, *, stat_path=None):
    return RW.reveal(req, platform='nt', stat_path=stat_path or (lambda path: metadata(req.kind)),
                     api_factory=lambda: api)


def test_default_never_stats_checks_path_or_loads_shell(monkeypatch):
    monkeypatch.setattr(RW, 'absolute_result_path', forbidden)
    monkeypatch.setattr(RW, '_WindowsShellAPI', forbidden)
    for path in (r'C:\recorded\x', r'\\synthetic-server\share\x', 'relative', '\0'):
        response = RW.reveal(request(path, active=False), stat_path=forbidden, api_factory=forbidden)
        assert response.state == 'unchecked' and response.reason == 'not_requested'


def test_non_windows_and_unsupported_paths_never_stat_or_initialize():
    assert RW.reveal(request(), platform='posix', stat_path=forbidden,
                     api_factory=forbidden).state == 'unsupported'
    for path in ('relative', 'C:relative', r'\\?\GLOBALROOT\x', r'C:\x:stream', 'C:\\bad\0name'):
        response = RW.reveal(request(path), platform='nt', stat_path=forbidden, api_factory=forbidden)
        assert response.state == 'unsupported' and response.reason == 'unsupported_path'


@pytest.mark.parametrize('kind', ['file', 'folder'])
@pytest.mark.parametrize('init', [0, 1])
def test_fake_api_selects_original_item_not_parent_and_balances_com(kind, init):
    api = FakeAPI(init=init, attrs=RW.SFGAO_FILESYSTEM | (RW.SFGAO_FOLDER if kind == 'folder' else 0))
    req = request(r'C:\目录 & ,\folder.exe', kind=kind)
    response = perform(req, api)
    assert response.matches(req) and response.state == 'requested'
    assert response.reason == 'explorer_request_submitted'
    assert api.events == [('initialize',), ('parse', req.path), ('select', api.pidl),
                          ('free', api.pidl), ('uninitialize',)]


@pytest.mark.parametrize('error,state', [(FileNotFoundError(), 'missing'), (PermissionError(), 'unreadable'),
                                        (OSError(), 'unreadable'), (RuntimeError(), 'error')])
def test_metadata_failures_never_initialize_shell(error, state):
    def backend(path):
        raise error
    response = RW.reveal(request(), platform='nt', stat_path=backend, api_factory=forbidden)
    assert response.state == state


@pytest.mark.parametrize('kind,actual', [('file', 'folder'), ('folder', 'file')])
def test_current_metadata_type_changes_never_initialize_shell(kind, actual):
    response = RW.reveal(request(kind=kind), platform='nt', stat_path=lambda path: metadata(actual),
                         api_factory=forbidden)
    assert response.state == 'kind_changed'


@pytest.mark.parametrize('kind', ['file', 'folder'])
def test_stale_directory_replaced_with_exe_is_not_sent_to_a_default_opener(og_tmp, kind):
    parent = og_tmp / 'folder.exe'
    parent.mkdir()
    path = parent if kind == 'folder' else parent / 'saved.bin'
    if kind == 'file':
        path.write_bytes(b'disposable')
        path.unlink()
    parent.rmdir()
    parent.write_bytes(b'disposable, not an executable image')
    response = RW.reveal(request(path, kind=kind), platform='nt', api_factory=forbidden)
    assert response.state in ({'kind_changed'} if kind == 'folder' else {'missing', 'unreadable'})
    assert parent.read_bytes() == b'disposable, not an executable image'


@pytest.mark.parametrize('init', [RW.RPC_E_CHANGED_MODE, -2147417850, 0x80004005])
def test_failed_com_initialization_does_not_uninitialize_someone_elses_com(init):
    api = FakeAPI(init=init)
    response = perform(request(), api)
    assert response.state == 'error' and api.events == [('initialize',)]


@pytest.mark.parametrize('kwargs,state', [
    ({'parse': 0x80004005}, 'unreadable'), ({'pidl': None}, 'unreadable'),
    ({'attrs': 0}, 'unsupported'), ({'attrs': RW.SFGAO_FILESYSTEM | RW.SFGAO_FOLDER}, 'kind_changed'),
    ({'opened': -2147467259}, 'error')])
def test_shell_failures_free_nonnull_pidl_and_always_uninitialize(kwargs, state):
    api = FakeAPI(**kwargs)
    response = perform(request(), api)
    assert response.state == state
    assert api.events[-1] == ('uninitialize',)
    freed = [event for event in api.events if event[0] == 'free']
    assert freed == ([('free', api.pidl)] if api.pidl else [])
    if 'opened' not in kwargs:
        assert all(event[0] != 'select' for event in api.events)


@pytest.mark.parametrize('failure', ['initialize', 'parse', 'select', 'free', 'uninitialize'])
def test_exceptions_never_trigger_a_fallback_and_preserve_cleanup_order(failure):
    api = FakeAPI(fail=failure)
    response = perform(request(), api)
    assert response.state == 'error'
    if failure != 'initialize':
        assert api.events[-1] == ('uninitialize',)
    if failure in ('select', 'free', 'uninitialize'):
        assert ('free', api.pidl) in api.events


def test_folder_changed_after_stat_is_rejected_by_returned_shell_attributes():
    api = FakeAPI(attrs=RW.SFGAO_FILESYSTEM)
    response = perform(request(kind='folder'), api)
    assert response.state == 'kind_changed'
    assert not any(event[0] == 'select' for event in api.events)


def test_zip_file_shell_folder_is_only_selected_with_fake_api():
    api = FakeAPI(attrs=RW.SFGAO_FILESYSTEM | RW.SFGAO_FOLDER | RW.SFGAO_STREAM)
    assert perform(request(r'C:\recorded\saved.zip'), api).state == 'requested'


def test_native_api_abi_and_system_only_dll_search_are_fake(monkeypatch):
    import ctypes

    events = []
    class Function:
        def __init__(self, name):
            self.name = name
        def __call__(self, *args):
            events.append((self.name, args))
            if self.name == 'SHParseDisplayName':
                args[2]._obj.value = 0x100001234 if ctypes.sizeof(ctypes.c_void_p) == 8 else 0x1234
                args[4]._obj.value = RW.SFGAO_FILESYSTEM
            return 0
    dlls = {}
    def load(name, *, winmode):
        assert name in ('ole32.dll', 'shell32.dll') and winmode == 0x800
        names = ('CoInitializeEx', 'CoUninitialize', 'CoTaskMemFree') if name == 'ole32.dll' else (
            'SHParseDisplayName', 'SHOpenFolderAndSelectItems')
        dlls[name] = SimpleNamespace(**{item: Function(item) for item in names})
        return dlls[name]
    monkeypatch.setattr(ctypes, 'WinDLL', load, raising=False)
    api = RW._WindowsShellAPI()
    assert perform(request(), api).state == 'requested'
    shell = dlls['shell32.dll']
    assert ctypes.sizeof(shell.SHParseDisplayName.restype) == 4
    assert shell.SHParseDisplayName.restype(-2147467259).value < 0
    assert shell.SHOpenFolderAndSelectItems.argtypes[0] is ctypes.c_void_p
    selected = next(args for name, args in events if name == 'SHOpenFolderAndSelectItems')
    assert selected == (0x100001234 if ctypes.sizeof(ctypes.c_void_p) == 8 else 0x1234, 0, None, 0)
    events.clear()
    assert RW.native_api_check(platform='nt')['ok'] is True
    assert events == []  # Bound native functions were never invoked by the packaging probe.


def test_native_bindings_check_only_constructs_fake_api_and_performs_no_operations(monkeypatch):
    import struct

    events = []
    class BindingsOnly:
        def __init__(self):
            events.append('bindings')
        initialize = parse = select = free = uninitialize = forbidden
    monkeypatch.setattr(RW, 'inspect', forbidden)
    monkeypatch.setattr(RW, 'absolute_result_path', forbidden)
    monkeypatch.setattr(RW, 'os', SimpleNamespace(name='nt', stat=forbidden))
    result = RW.native_api_check(platform='nt', api_factory=BindingsOnly)
    assert result == {'ok': True, 'scope': 'bindings_only', 'pointer_bits': struct.calcsize('P') * 8,
                      'hresult_bits': 32, 'action_requested': False}
    assert events == ['bindings']


def test_native_bindings_check_non_windows_does_not_construct_api(monkeypatch):
    monkeypatch.setattr(RW, '_WindowsShellAPI', forbidden)
    result = RW.native_api_check(platform='posix', api_factory=forbidden)
    assert result['ok'] is False and result['reason'] == 'unsupported_platform'
    assert result['scope'] == 'bindings_only' and result['action_requested'] is False


@pytest.mark.parametrize('error', [OSError('private path C:\\secret\\module.dll'),
                                  AttributeError('private export detail'), RuntimeError('private stack detail')])
def test_native_bindings_check_failures_return_only_stable_reason(error):
    def fail_bindings():
        raise error
    result = RW.native_api_check(platform='nt', api_factory=fail_bindings)
    assert result['ok'] is False and result['reason'] == 'native_bindings_failed'
    assert result['action_requested'] is False
    assert 'private' not in json.dumps(result) and 'traceback' not in json.dumps(result)


@pytest.mark.parametrize('patch', [{'generation': True}, {'generation': -1}, {'generation': 1 << 63},
    {'request_id': ''}, {'request_id': 'not valid'}, {'kind': 'application'}, {'reveal': 1},
    {'version': True}, {'version': 2}, {'extra': None}, {'path': 3}, {'path': '\ud800'},
    {'path': 'x' * (MAX_PATH_BYTES + 1)}, {'path': '路' * (MAX_PATH_BYTES // 3 + 1)}])
def test_request_wire_rejects_ambiguous_values_and_utf8_byte_overflow(patch):
    value = json.loads(request().to_bytes())
    value.update(patch)
    with pytest.raises((ValueError, UnicodeError)):
        RevealRequest.from_bytes(json.dumps(value).encode())


@pytest.mark.parametrize('patch', [{'state': 'opened'}, {'state': []}, {'reason': 'private error details!'},
                                  {'kind': 'exec'}, {'generation': False}, {'extra': 'ignored?'}])
def test_response_wire_rejects_unknown_state_and_extra_data(patch):
    value = json.loads(RevealResponse.failure(request(), 'requested', 'explorer_request_submitted').to_bytes())
    value.update(patch)
    with pytest.raises(ValueError):
        RevealResponse.from_bytes(json.dumps(value).encode())


def test_wire_is_bounded_exact_and_all_states_preserve_identity():
    req = request()
    assert RevealRequest.from_bytes(req.to_bytes()) == req
    assert RevealRequest('default', 0, 'x', 'file').reveal is False
    assert RevealResponse('default', 0, 'x', 'file').state == 'unchecked'
    for state in STATES:
        response = RevealResponse.failure(req, state, 'synthetic')
        assert RevealResponse.from_bytes(response.to_bytes()) == response and response.matches(req)
        for change in ({'request_id': 'other'}, {'generation': 8}, {'path': r'C:\other'}, {'kind': 'folder'}):
            assert not response.matches(replace(req, **change))
    for data in (b' ' * (MAX_WIRE_BYTES + 1), b'[]', b'{}', b'null', b'\xff', req.to_bytes() + b'{}',
                 req.to_bytes().replace(b'"version":1', b'"version":1,"version":1')):
        with pytest.raises((ValueError, UnicodeError)):
            RevealRequest.from_bytes(data)
