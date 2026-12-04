"""Real Library/QThread regressions for query revision and bounded refresh ownership.

Events hold a real query at an exact boundary; no fake rows, timer sleeps or external IO.
"""
import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer, Qt
from PySide6.QtGui import QImage

from cozone.core.library import Library
from cozone.gui import library_dialog as LD
from cozone.gui import qthreads
from tests import qt_helpers


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def until(predicate, timeout_ms=10000):
    """A condition-driven Qt event loop with one deadline, not a guessed sleep."""
    if predicate():
        return True
    loop = QEventLoop()
    tick, deadline = QTimer(), QTimer()
    tick.setInterval(2)
    deadline.setSingleShot(True)
    tick.timeout.connect(lambda: loop.quit() if predicate() else None)
    deadline.timeout.connect(loop.quit)
    tick.start()
    deadline.start(timeout_ms)
    try:
        loop.exec()
    finally:
        tick.stop()
        deadline.stop()
    return bool(predicate())


def alive(thread):
    try:
        return thread.isRunning()
    except RuntimeError:  # A finished QThread may already have been released with deleteLater.
        return False


@pytest.fixture
def query_world(app, fresh_appdata, og_tmp, monkeypatch):
    root = og_tmp / 'downloads'
    lib = Library(og_tmp / 'library.db')
    dialogs, threads, gates = [], [], []
    real_thread = LD._QueryThread

    def add(work, caption):
        path = root / 'instagram/owned' / f'20261113_{work}_1.png'
        path.parent.mkdir(parents=True, exist_ok=True)
        image = QImage(2, 2, QImage.Format_RGB32)
        image.fill(Qt.red)
        assert image.save(str(path))
        result = lib.add_file(path, root=root, meta=dict(platform='instagram', author='owned',
            work_id=work, date='20261113', caption=caption,
            url=f'https://www.instagram.com/p/{work}/'))
        assert result and result['new_item']

    def factory(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        # Close each SQLite connection in its actual owning worker thread after the real run.
        thread.finished.connect(lib.close, Qt.DirectConnection)
        threads.append(thread)
        return thread

    def dialog():
        widget = LD.LibraryDialog(lib, str(root))
        dialogs.append(widget)
        widget._poll.stop()
        widget._search_timer.stop()
        widget.show()
        return widget

    monkeypatch.setattr(LD, '_QueryThread', factory)
    for work in ('ALPHA', 'BETA', 'OMEGA'):
        add(work, work.lower())
    try:
        yield SimpleNamespace(lib=lib, root=root, add=add, dialog=dialog, threads=threads, gates=gates)
    finally:
        # Even a red assertion releases every old implementation's concurrently blocked query.
        for gate in gates:
            gate.set()
        try:
            for widget in dialogs:
                widget.shutdown()
                widget.hide()
            assert until(lambda: not any(alive(t) for t in threads)), 'owned query threads did not finish'
            for thread in threads:
                try:
                    assert thread.wait(5000), 'original QThread did not join'
                except RuntimeError:
                    pass
            assert qthreads.wait_orphans(5000), 'query/thumbnail orphan did not finish'
        finally:
            for widget in dialogs:
                widget.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            lib.close()


def test_real_write_after_search_cannot_label_old_rows_with_the_new_revision_or_suppress_poll(
        query_world, monkeypatch):
    world = query_world
    rows_read, release = threading.Event(), threading.Event()
    world.gates.append(release)
    real_search = world.lib.search
    captured = {}

    def search(*args, **kwargs):
        rows = real_search(*args, **kwargs)
        if not rows_read.is_set():
            captured.update(work_ids={r['work_id'] for r in rows}, revision=world.lib.revision)
            rows_read.set()
            if not release.wait(10):
                raise RuntimeError('test did not release the real search-return barrier')
        return rows

    monkeypatch.setattr(world.lib, 'search', search)
    widget = world.dialog()
    assert rows_read.wait(5), 'initial real SQLite search never returned'
    assert captured['work_ids'] == {'ALPHA', 'BETA', 'OMEGA'}
    world.add('NEW', 'new committed while the original query held its old rows')
    assert world.lib.revision > captured['revision']
    release.set()
    assert until(lambda: not widget.busy), 'query did not settle after the write'
    first_view = dict(work_ids={r['work_id'] for r in widget.rows}, seen_revision=widget._seen_rev,
                      actual_revision=world.lib.revision)
    widget._poll_changes()  # Exercise the production poll condition after the old query applied.
    assert until(lambda: not widget.busy), 'poll query did not settle'
    assert {r['work_id'] for r in widget.rows} == {'ALPHA', 'BETA', 'OMEGA', 'NEW'}, first_view


def test_refresh_burst_starts_one_real_query_and_only_the_latest_pending_search(query_world, monkeypatch):
    world = query_world
    entered, release = threading.Event(), threading.Event()
    world.gates.append(release)
    real_search = world.lib.search
    calls, lock = [], threading.Lock()

    def search(*args, **kwargs):
        with lock:
            calls.append(kwargs.get('text', ''))
        entered.set()
        if not release.wait(10):
            raise RuntimeError('test did not release the real search-entry barrier')
        return real_search(*args, **kwargs)

    monkeypatch.setattr(world.lib, 'search', search)
    widget = world.dialog()
    assert entered.wait(5), 'initial QThread never entered real search'
    for text in ['alpha', 'beta'] * 5 + ['omega']:
        widget.search.blockSignals(True)
        widget.search.setText(text)
        widget.search.blockSignals(False)
        widget.refresh()
    held = dict(actual_threads=len(widget._queries), created_threads=len(world.threads))
    assert widget.busy
    release.set()
    assert until(lambda: not widget.busy), 'query ownership did not drain'
    with lock:
        actual_searches = list(calls)
    assert held == dict(actual_threads=1, created_threads=1), (held, actual_searches)
    assert actual_searches == ['', 'omega'], actual_searches
    assert {r['work_id'] for r in widget.rows} == {'OMEGA'}
