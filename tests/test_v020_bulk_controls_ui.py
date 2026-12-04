"""Real temporary windows and SQLite; operations run on an owned background executor."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from cozone.core import bulk_dispatch as D, bulk_queue as B, scheduler as S
from cozone.core.bulk_control import BatchControlIntent
from tests.test_v020_queue_ui import app, window as _window, pump, seed  # noqa: F401 - shared isolated fixtures

window = _window


@contextmanager
def no_gui_database(monkeypatch, store):
    gui_thread = threading.get_ident()
    original = store._connection
    @contextmanager
    def checked():
        assert threading.get_ident() != gui_thread, 'control UI accessed SQLite'
        with original() as conn:
            yield conn
    with monkeypatch.context() as patch:
        patch.setattr(store, '_connection', checked)
        yield


@pytest.fixture
def bulk(window, monkeypatch):
    d, q = window._bulk_dispatcher, window._bulk_store
    d.stop()
    assert d._thread is None or not d._thread.is_alive()
    # The real application dispatcher is stopped for deterministic ownership; no download can start.
    d._stop.clear()
    monkeypatch.setattr(B, 'OP_CHUNK_ROWS', 2)
    monkeypatch.setattr(D, 'OP_SLICE_SECONDS', 0)
    with ThreadPoolExecutor(max_workers=1) as owner:
        yield window, q, d, lambda fn, *args: owner.submit(fn, *args).result(timeout=5)


def select(dialog, batch, platform=''):
    assert dialog.wait_idle()
    dialog._batch_id = batch
    dialog.platform_model.set_selection({platform} if platform else set())
    dialog.refresh()
    assert pump(lambda: dialog._query_worker is None and dialog._batch_id == batch)
    dialog.show_controls()


def test_platform_button_covers_all_pages_without_touching_other_domains_or_running_task(bulk, monkeypatch):
    w, q, d, backend = bulk
    a = q.import_text('\n'.join([*(f'https://x.com/a/status/{i}' for i in range(210)),
                                'https://www.pinterest.com/pin/123/']))['id']
    b = q.import_text('https://x.com/b/status/999')['id']
    ordinary = seed(w, 'ordinary-platform-control', S.RUNNING)
    dialog = w._open_bulk()
    select(dialog, a, 'x')
    assert len(dialog._items) < 210 and dialog.scope_pause.isEnabled()
    with no_gui_database(monkeypatch, q):
        dialog.scope_pause.click()
        backend(d._apply_actions)
        assert pump(lambda: d.operation_snapshot() and d.operation_snapshot()[-1].finished)
    assert q.platform_holds(a)[a]['x'] == ['user']
    assert q.platform_holds(b) == {}
    assert ordinary.status == S.RUNNING and not ordinary.pausing
    with sqlite3.connect(q.path) as conn:
        assert conn.execute("SELECT count(*) FROM bulk_items WHERE batch_id=? AND platform='x'", (a,)).fetchone()[0] == 210
        assert conn.execute('SELECT count(*) FROM bulk_platform_holds').fetchone()[0] == 1
    q.hold_platform(a, 'x', 'need_verify')
    select(dialog, a, 'x')
    dialog.scope_continue.click()
    backend(d._apply_actions)
    assert q.platform_holds(a)[a]['x'] == ['need_verify']
    assert (a, 'x') in d._held_pairs
    ordinary.status = S.DONE  # no native worker was created; fixture shutdown stays synchronous


def test_switching_batches_keeps_old_retry_card_and_stop_token_bound_to_its_batch(bulk):
    w, q, d, backend = bulk
    a = q.import_text('\n'.join(f'https://x.com/a/status/{i}' for i in range(8)))['id']
    b = q.import_text('https://www.pinterest.com/pin/124/')['id']
    with sqlite3.connect(q.path) as conn:
        conn.execute("UPDATE bulk_items SET status='failed' WHERE batch_id=?", (a,))
        conn.execute("UPDATE bulk_batches SET status='paused',failed=accepted,pending=0 WHERE id=?", (a,))
    command = BatchControlIntent('fixed-a', d.session_epoch, q._generation, a, 'retry', 'x')
    d.submit_control(command)
    backend(d._apply_actions)
    dialog = w._open_bulk()
    select(dialog, a, 'x')
    assert dialog._control_stop_token == command.operation_id and '2/8' in dialog.control_label.text()
    select(dialog, b)
    assert not dialog._control_stop_token and not dialog.stop_retry_btn.isVisible()
    assert '其他批次' in dialog.control_label.text()
    backend(d._run_ops)
    dialog.show_controls()
    assert dialog._batch_id == b and not dialog._control_stop_token
    select(dialog, a, 'x')
    assert '4/8' in dialog.control_label.text()
    dialog.stop_retry_btn.click()
    backend(d._apply_actions)
    dialog.show_controls()
    assert not dialog._control_stop_token
    assert q.get_batch(a)['pending'] == 4 and q.get_batch(a)['status'] == 'paused'
    assert q.get_batch(b)['pending'] == 1
    assert d.operation_snapshot()[0].phase == 'stopped'


def test_media_change_while_retry_approval_is_reading_cancels_that_old_request(bulk, monkeypatch):
    w, q, d, backend = bulk
    batch = q.import_text('https://x.com/a/status/123')['id']
    entered, release = threading.Event(), threading.Event()
    original = q.get_batch
    def read(batch_id):
        entered.set()
        assert release.wait(3)
        return original(batch_id)
    monkeypatch.setattr(q, 'get_batch', read)
    with no_gui_database(monkeypatch, q):
        w._bulk_control(batch, 'retry', 'x')
        try:
            assert entered.wait(2)
            w.cb_img.setChecked(not w.cb_img.isChecked())
        finally:
            release.set()
        assert pump(lambda: w._bulk_approval_worker is None)
    assert d.operation_snapshot() == () and d._actions.empty()


@pytest.mark.parametrize('change', ['media', 'later_hold'])
def test_retry_approval_rechecks_after_nested_dialog_events(bulk, monkeypatch, change):
    w, q, d, backend = bulk
    batch = q.import_text('https://x.com/a/status/123')['id']
    def approve(value):
        # A modal BT notice runs a nested Qt event loop; later user actions are still authoritative.
        if change == 'media':
            w.cb_img.setChecked(not w.cb_img.isChecked())
        else:
            w._bulk_control(batch, 'hold_user', 'x')
        return True
    monkeypatch.setattr(w, '_bulk_approve', approve)
    w._bulk_control(batch, 'retry', 'x')
    assert pump(lambda: w._bulk_approval_worker is None)
    assert not any(value.intent.action == 'retry' for value in d.operation_snapshot())
    if change == 'later_hold':
        backend(d._apply_actions)
        assert q.platform_holds(batch)[batch]['x'] == ['user']
