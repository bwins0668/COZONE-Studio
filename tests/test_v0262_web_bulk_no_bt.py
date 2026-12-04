"""Web bulk imports survive BT retirement, without restoring a native BT path."""
from types import SimpleNamespace
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent

from cozone.core.bulk_queue import BulkQueue
from cozone.core.models import TaskOptions
from cozone.core.settings import Settings
from cozone.gui import mw_bulk, qthreads
from cozone.gui.bulk_dialog import BulkDialog
from cozone.gui.main_window import MainWindow
from cozone.gui.mw_bulk import BulkMixin
from tests import qt_helpers

MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40
WEB = ('https://x.com/fixture/status/101', 'https://www.youtube.com/watch?v=abcdefghijk')


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: this file pins the retirement (gate-closed) bulk behaviour; the default gate is open now."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


def forbidden(*args, **kwargs):
    pytest.fail('web-only bulk path reached a removed BT notice, settings page, or import bridge')


class WebOwner(BulkMixin):
    # Exercise the real unsupported-BT guard. Never replace it with a permissive stub.
    _refresh_spec = MainWindow._refresh_spec

    def __init__(self, root, *, media=True):
        self.s = Settings(out_dir=str(root), use_system_proxy=False)
        self.cb_incr = SimpleNamespace(isChecked=lambda: True)
        self.cb_img = SimpleNamespace(isChecked=lambda: media)
        self.cb_vid = SimpleNamespace(isChecked=lambda: media)
        self.messages = []
        self._open_settings_tab = forbidden

    def _task_options(self, platform, stop):
        return TaskOptions(images=True, videos=True, stop_on_existing=stop)

    def notify(self, text, **kwargs):
        self.messages.append(text)


@pytest.fixture(scope='module')
def app(request):
    return qt_helpers.qapp(request)


def pump(app, condition, timeout=5):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if condition():
            return True
        time.sleep(.005)
    return condition()


def test_web_bulk_defaults_do_not_construct_or_refresh_bt(og_tmp):
    defaults = WebOwner(og_tmp / 'downloads')._bulk_defaults()
    assert defaults['_start_paused'] is True
    assert 'bt' not in defaults['platforms']
    assert {'x', 'youtube'} <= set(defaults['platforms'])
    assert all(value['out_dir'] == str(og_tmp / 'downloads') for value in defaults['platforms'].values())
    assert not (og_tmp / 'downloads').exists()


@pytest.mark.parametrize('source_kind', ['text', 'txt', 'csv'])
def test_actual_bulk_dialog_imports_web_with_real_defaults_and_stays_paused(app, fresh_appdata, og_tmp, source_kind):
    owner = WebOwner(og_tmp / 'downloads')
    store = BulkQueue(og_tmp / 'web-only.sqlite3')
    dialog = BulkDialog(store, task_defaults=owner._bulk_defaults)
    receipts = []
    dialog.receipt_ready.connect(receipts.append)
    try:
        assert dialog.wait_idle()
        if source_kind == 'text':
            received = dialog.import_text('\n'.join(WEB), intent_id='web-fixture')
        else:
            path = og_tmp / ('links.' + source_kind)
            text = '\n'.join(WEB) if source_kind == 'txt' else 'url,note\n' + '\n'.join(url + ',fixture' for url in WEB)
            path.write_text(text, encoding='utf-8')
            received = dialog.import_file(path, intent_id='web-fixture')
        assert received, dialog.progress_label.text()
        assert dialog.wait_idle(8)
        batches = store.list_batches()
        assert len(batches) == 1 and batches[0]['accepted'] == 2
        batch = batches[0]
        assert batch['status'] == 'paused' and 'bt' not in batch['template']['platforms']
        assert set(batch['platforms']) == {'x', 'youtube'}
        assert len(store.page_items(batch['id'])) == 2 and store.claim(10) == []
        assert receipts and receipts[-1]['accepted'] == 2 and receipts[-1]['start_requested'] is False
        assert not (og_tmp / 'downloads').exists()
    finally:
        dialog.shutdown()
        dialog.close()
        dialog.deleteLater()
        assert pump(app, lambda: qthreads.orphans() == 0)
        qt_helpers.flush_deferred_deletes()


@pytest.mark.parametrize('platforms', [{'bt': 1}, {'x': 1, 'bt': 1}])
def test_legacy_bt_batch_approval_is_refused_without_notice_or_settings(monkeypatch, og_tmp, platforms):
    old_notice = getattr(mw_bulk, 'bt_notice', None)
    if old_notice is not None:
        monkeypatch.setattr(old_notice, 'ask_notice', forbidden)
    owner = WebOwner(og_tmp / 'downloads')
    assert owner._bulk_approve({'platforms': platforms, 'template': {'platforms': {}}}) is False
    assert owner.messages and 'BT' in owner.messages[-1]


def test_retired_resource_import_bridge_never_starts_or_creates_batch():
    messages = []
    owner = SimpleNamespace(_set_progress=messages.append, _start_import=forbidden)
    template = {'platforms': {'bt': {'options': {'bt': {'resource_down_kb': 256}}}}}
    assert BulkDialog.import_resource_text(owner, MAGNET, template, intent_id='legacy-resource') is False
    assert messages and 'BT' in messages[-1]


@pytest.mark.parametrize('media', [False, True])
def test_web_approval_keeps_media_confirmation(monkeypatch, og_tmp, media):
    notices = []
    monkeypatch.setattr(mw_bulk.QMessageBox, 'information', lambda *args: notices.append(args))
    owner = WebOwner(og_tmp / 'downloads', media=media)
    owner.cb_audio = owner.cb_documents = SimpleNamespace(isChecked=lambda: False)
    batch = {'platforms': {'x': 1, 'youtube': 1}, 'template': {'platforms': {
        p: {'options': {'images': False, 'videos': False, 'audios': False, 'documents': False}}
        for p in ('x', 'youtube')}}}
    assert owner._bulk_approve(batch) is media
    assert bool(notices) is (not media)
