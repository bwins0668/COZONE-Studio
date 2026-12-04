"""Removed BT entry points reject while webpage input and readonly history remain usable."""
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu

from cozone.core.errors import UnsupportedError
from cozone.core.input_analysis import InputAnalysis, InputRow, InputSnapshot, candidates_from_text
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings
from cozone.gui import mw_input
from cozone.gui.main_window import MainWindow
from cozone.gui.mw_input import BT_REMOVED_HINT, InputMixin
from cozone.gui.mw_layout import LayoutMixin
from cozone.gui.mw_tasks import TasksMixin, readonly_bt_record

MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40
VIDEO = 'https://www.youtube.com/watch?v=abcdefghijk'


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: this file pins the retirement (gate-closed) UI behaviour; the default gate is open now."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


def forbidden(*args, **kwargs):
    pytest.fail('removed BT UI reached a file dialog, metadata file, or queue mutation')


def test_retired_torrent_hooks_do_not_open_or_store_files(monkeypatch):
    monkeypatch.setattr(QFileDialog, 'getOpenFileNames', forbidden)
    monkeypatch.setattr(mw_input.TM, 'read_torrent', forbidden)
    monkeypatch.setattr(mw_input.TM, 'store_torrent', forbidden)
    messages = []
    owner = SimpleNamespace(notify=lambda text, **kw: messages.append(text))
    paths = ['unread-existing.torrent', 'missing.torrent']
    added, duplicate, errors = InputMixin._import_torrents(owner, paths)
    assert (added, duplicate) == (0, 0) and len(errors) == 2
    assert all(BT_REMOVED_HINT in text for text in errors)
    assert InputMixin._open_torrent_files(owner) == 0
    assert messages == [BT_REMOVED_HINT]
    assert InputMixin._bt_links_ready(owner, [(MAGNET, None)]) is False
    assert InputMixin._bt_task_spec(owner, MAGNET, None) == (None, BT_REMOVED_HINT)
    assert InputMixin._pick_bt_files(owner, None, 'unread-root') is None


def test_torrent_drop_is_rejected_without_opening_source_file(monkeypatch):
    monkeypatch.setattr(mw_input.TM, 'read_torrent', forbidden)
    messages = []
    owner = SimpleNamespace(notify=lambda text, **kw: messages.append(text))
    InputMixin._dropped_files(owner, ['missing.torrent'])
    assert messages == [BT_REMOVED_HINT]


def test_webpage_analysis_preserved_and_magnet_or_web_torrent_refused(monkeypatch):
    monkeypatch.setattr(mw_input._sites, 'match_cached', lambda url: None)
    snapshot = InputSnapshot(1, 'fixture', MAGNET + '\n' + VIDEO + '\nhttps://example.invalid/file.torrent',
                             'options', 'settings')
    owner = SimpleNamespace(_input_queue_view=lambda: (), _input_paste_rows=())
    result = InputMixin._analyse_input_snapshot(owner, snapshot, {}, {}, {})
    rows = {row.candidate.raw_url: row for row in result.rows}
    assert rows[VIDEO].decision == 'ready'
    for url in (MAGNET, 'https://example.invalid/file.torrent'):
        assert rows[url].decision == 'refused' and rows[url].reason_code == 'bt_removed'
    assert not mw_input.is_builtin_link(MAGNET)
    assert mw_input.is_builtin_link(VIDEO)


def test_even_stale_ready_magnet_cannot_reach_queue_admission():
    snapshot = InputSnapshot(1, 'fixture', MAGNET, 'options', 'settings')
    candidate, = candidates_from_text(MAGNET, 1)
    stale = InputAnalysis(1, 'fixture', (InputRow(candidate, 'ready'),))
    control = SimpleNamespace(is_current=lambda intent: True, targets={}, resolution_errors={}, site_verdicts={})
    messages = []
    owner = SimpleNamespace(_input_controller_obj=lambda: control,
        _analyse_input_snapshot=lambda *args: stale, sched=SimpleNamespace(find_active=forbidden),
        notify=lambda text, **kw: messages.append(text))
    intent = SimpleNamespace(id='explicit-test', snapshot=snapshot)
    receipt = InputMixin._commit_input(owner, intent, stale)
    assert receipt.counts == {'refused': 1} and receipt.task_ids == ()
    assert receipt.items[0].reason == BT_REMOVED_HINT and messages


def test_bt_refresh_refuses_before_settings_access():
    spec = TaskSpec(MAGNET, 'bt', 'single', 'unread-root', options=TaskOptions())
    before = spec.to_json()
    with pytest.raises(UnsupportedError, match='移除'):
        MainWindow._refresh_spec(SimpleNamespace(), spec)
    assert spec.to_json() == before


def test_gate_open_magnet_is_ready_and_refresh_uses_bt_settings(fresh_appdata, tmp_path, monkeypatch):
    """v0.44 gate-open contract: a magnet is an ordinary ready row, a built-in link, and the refresh hook applies
    the BT root / options.bt (no proxy) instead of the retirement refusal."""
    from cozone.core import bt_policy
    from tests.native_deps import simulate_libtorrent_available

    simulate_libtorrent_available(monkeypatch)
    bt_policy.override_bt_enabled(True)
    try:
        assert mw_input.is_builtin_link(MAGNET)
        snapshot = InputSnapshot(1, 'fixture', MAGNET, 'options', 'settings')
        owner = SimpleNamespace(_input_queue_view=lambda: (), _input_paste_rows=())
        result = InputMixin._analyse_input_snapshot(owner, snapshot, {}, {}, {})
        rows = {row.candidate.raw_url: row for row in result.rows}
        assert rows[MAGNET].decision == 'ready' and rows[MAGNET].reason_code != 'bt_removed'
        settings = Settings(out_dir=str(tmp_path))
        owner = SimpleNamespace(s=settings)
        spec = TaskSpec(MAGNET, 'bt', 'single', 'old-root', options=TaskOptions())
        MainWindow._refresh_spec(owner, spec)
        assert spec.out_dir == settings.bt_root()
        assert isinstance(spec.options.bt, dict) and spec.proxy is None
    finally:
        bt_policy.override_bt_enabled(None)


def test_youtube_refresh_still_uses_webpage_settings(tmp_path):
    settings = Settings(out_dir=str(tmp_path))
    owner = SimpleNamespace(s=settings, _max_height_for_spec=lambda spec: 1080,
                            _subscription_of=lambda spec: None)
    spec = TaskSpec(VIDEO, 'youtube', 'single', 'old-root', options=TaskOptions())
    MainWindow._refresh_spec(owner, spec)
    assert spec.out_dir == str(tmp_path) and spec.options.max_height == 1080
    assert spec.options.yt == settings.yt_options(None)


def test_more_menu_has_no_torrent_import_or_bt_platform_start_actions():
    _app = QApplication.instance() or QApplication([])
    menu = QMenu()
    state = SimpleNamespace(spec=SimpleNamespace(platform='bt'))
    # v0.41 A2: _fill_more_menu now re-adds the window-owned diagnostic QActions; give the
    # stub stand-ins parented to a holder (NOT the menu) so m.clear() doesn't delete them.
    holder = QObject()
    owner = SimpleNamespace(more_menu=menu, table=object(), _selected=lambda: [state],
                            clear_act=QAction('清除', holder),
                            log_act=QAction('日志', holder), health_act=QAction('状态', holder),
                            update_act=QAction('内核', holder))
    for name in ('_retry_failed', '_clear_finished', '_pause_platform', '_resume_platform', '_select_all',
                 '_open_archive', '_open_bulk', '_open_cookie_status', '_open_maintenance', '_show_input_help'):
        setattr(owner, name, lambda *args: None)
    LayoutMixin._fill_more_menu(owner)
    assert not any('种子' in action.text() or 'BT' in action.text() for action in menu.actions())
    assert not next(action for action in menu.actions() if action.text() == '继续本平台').isEnabled()
    assert next(action for action in menu.actions() if action.text() == '批量导入…').isEnabled()
    state.spec.platform = 'youtube'
    LayoutMixin._fill_more_menu(owner)
    assert next(action for action in menu.actions() if action.text().startswith('继续本平台')).isEnabled()
    menu.close()
    menu.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_legacy_bt_direct_actions_cannot_start_workers():
    state = SimpleNamespace(id='legacy-bt', status='failed', spec=SimpleNamespace(platform='bt'))
    owner = SimpleNamespace(sched=SimpleNamespace(retry=forbidden, resume=forbidden, restart=forbidden),
                            _refresh_spec=forbidden, _update_status=lambda: None)
    assert TasksMixin._retry_tasks(owner, [state]) == 0
    assert TasksMixin._resume_tasks(owner, [state]) == 0
    assert TasksMixin._resume_platform(owner, 'bt') == 0
    assert TasksMixin._pick_bt_task_files(owner, state) is False
    assert TasksMixin._pick_files_of(owner, state.id) is False
    reason, hold = TasksMixin._queue_control_retry_policy(owner, state, 'failed')
    assert '只读' in reason and hold == ''


def test_structured_queue_scopes_exclude_bt_and_empty_scope_never_submits():
    bt = SimpleNamespace(id='bt-old', spec=SimpleNamespace(platform='bt'))
    video = SimpleNamespace(id='video', spec=SimpleNamespace(platform='youtube'))
    owner = SimpleNamespace(sched=SimpleNamespace(tasks={bt.id: bt, video.id: video}),
                            _visible_tasks=lambda: (bt, video))
    assert TasksMixin._queue_control_ids(owner, 'visible') == ('video',)
    assert TasksMixin._queue_control_ids(owner, 'main_queue') == ('video',)
    owner.sched.tasks = {bt.id: bt}
    owner._queue_control_strip = SimpleNamespace(scope=SimpleNamespace(currentData=lambda: 'main_queue'))
    owner._queue_control_ids = lambda kind: TasksMixin._queue_control_ids(owner, kind)
    owner._queue_control_controller_obj = forbidden
    assert TasksMixin._submit_queue_control(owner, 'retry') is None


def test_restore_hands_core_a_detached_legacy_record_without_refresh_or_io():
    original = SimpleNamespace(id='legacy', status='running', speed=128.0, message='old runtime',
        spec=SimpleNamespace(id='legacy', platform='bt', out_dir='recorded-folder', url=MAGNET),
        downloaded=123, total=456)
    readonly = readonly_bt_record(original)
    assert original.status == 'running' and original.speed == 128.0
    assert readonly is not original and readonly.spec is not original.spec
    assert readonly.spec.__dict__ == original.spec.__dict__
    assert (readonly.downloaded, readonly.total) == (123, 456)
    assert readonly.status == 'paused' and readonly.speed == 0.0
    received = []
    owner = SimpleNamespace(sched=SimpleNamespace(restore=received.append), _refresh_spec=forbidden,
                            _sub_skip=set())
    TasksMixin._restore_states(owner, [original])
    assert len(received) == 1 and received[0] is not original
    assert received[0].spec.url == MAGNET and received[0].spec.out_dir == 'recorded-folder'
    assert original.status == 'running'
