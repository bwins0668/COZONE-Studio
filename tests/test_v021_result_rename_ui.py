"""Filesystem and SQLite rename boundaries cannot advance result locations on a refusal/rollback."""
from pathlib import Path
import json

import pytest

from cozone.core import scheduler as S
from cozone.core.settings import tasks_file
from cozone.core.task_state import TaskState
from cozone.gui import library_dialog as LD
from tests import qt_helpers
from tests.test_v020_queue_ui import pump, seed, window as _window
from tests.test_v021_result_ui import history

window = _window


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.mark.parametrize('reason', ['conflict', 'running', 'disk_error', 'index_rollback', 'capture_error'])
def test_refused_or_rolled_back_library_rename_preserves_record_and_file(window, monkeypatch, reason):
    state = seed(window, 'rename-refused', S.DONE)
    old = Path(window.s.out_dir) / 'x/alice'
    old.mkdir(parents=True)
    file = old / '20260103_123_1.jpg'
    file.write_bytes(b'rename-byte-proof')
    history(state, [('ok', file)])
    window.library.scan(window.s.out_dir)
    row = next(row for row in window.library.search(limit=10) if Path(row['folder']) == old)
    before = state.result_history
    dialog = window._open_library()
    target = old.with_name('bob')
    if reason == 'conflict':
        target.mkdir()
    elif reason == 'running':
        dialog._running = lambda: [('x', str(old))]
    elif reason == 'disk_error':
        def fail_rename(*_a):
            raise PermissionError('owned temporary rename refused')
        monkeypatch.setattr(LD.relocate.os, 'rename', fail_rename)
    elif reason == 'index_rollback':
        def fail_index(*_a, **_kw):
            raise RuntimeError('owned index transaction refused')
        monkeypatch.setattr(window.library, 'move_folders', fail_index)
    else:
        def fail_capture(*_a):
            raise RuntimeError('capture refused')
        dialog._prepare_result_move = fail_capture
    assert not dialog.rename_folder_of(row, name='bob')
    assert state.result_history == before and file.read_bytes() == b'rename-byte-proof'
    assert not (target / file.name).exists()
    assert Path(next(r for r in window.library.search(limit=10) if r['id'] == row['id'])['folder']) == old


def test_idle_successful_rename_is_saved_on_the_ordinary_tick_without_exit_or_force(window):
    state = seed(window, 'rename-persisted', S.DONE)
    old = Path(window.s.out_dir) / 'x/alice'
    old.mkdir(parents=True)
    path = old / '20260103_123_1.jpg'
    path.write_bytes(b'periodic-save-proof')
    history(state, [('ok', path)])
    window.library.scan(window.s.out_dir)
    row = next(r for r in window.library.search(limit=10) if Path(r['folder']) == old)
    window._on_task_changed(state)
    pump()
    window._save_tasks(force=True)
    assert not window._tasks_dirty and not window._progress_dirty
    dialog = window._open_library()
    assert dialog.rename_folder_of(row, name='bob')
    pump()
    window._save_tasks()  # Same non-force path as the normal 3-second tick; no shutdown can mask a missed change.
    stored = next(d for d in json.loads(tasks_file().read_text('utf-8-sig')) if d['spec']['id'] == state.id)
    restored = TaskState.from_dict(stored)
    assert Path(restored.result_history.records[0].path) == old.with_name('bob') / path.name
    assert restored.result_history.records[0].original_path == str(path)
    assert not window._tasks_dirty and not window._progress_dirty
