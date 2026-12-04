"""Four-type bulk intent survives real SQLite repair/retry and GUI ownership checks."""
from __future__ import annotations

import copy
import json
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QCheckBox

from cozone.core.bulk_control import BatchControlIntent
from cozone.core.bulk_queue import BulkQueue
from cozone.core.media_options import has_selection
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.receipt_store import ReceiptStore
from cozone.gui import mw_bulk, qthreads
from tests import qt_helpers

WEB = 'https://x.com/bulkmediafixture/status/123456789'
MAGNET = 'magnet:?xt=urn:btih:' + 'cd' * 20
FLAGS = ('images', 'videos', 'audios', 'documents')
EMPTY = dict.fromkeys(FLAGS, False)
ONLY = (dict(EMPTY, audios=True), dict(EMPTY, documents=True))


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


def template(options):
    return {'platforms': {'x': {'options': copy.deepcopy(options)}}}


class Owner(mw_bulk.BulkMixin):
    def __init__(self, choices):
        self.cb_img = SimpleNamespace(isChecked=lambda: choices['images'])
        self.cb_vid = SimpleNamespace(isChecked=lambda: choices['videos'])
        self.cb_audio = SimpleNamespace(isChecked=lambda: choices['audios'])
        self.cb_documents = SimpleNamespace(isChecked=lambda: choices['documents'])
        self.messages = []

    def notify(self, message, **kwargs):
        self.messages.append(message)


@pytest.mark.parametrize('options', ONLY)
def test_saved_audio_or_documents_are_valid_even_when_current_selection_is_empty(monkeypatch, options):
    monkeypatch.setattr(mw_bulk.QMessageBox, 'information', lambda *args: pytest.fail('valid saved selection refused'))
    owner = Owner(EMPTY)
    assert owner._bulk_approve({'platforms': {'x': 1}, 'template': template(options)})


@pytest.mark.parametrize('choices', ONLY)
def test_genuinely_empty_template_can_be_approved_by_current_audio_or_documents(monkeypatch, choices):
    monkeypatch.setattr(mw_bulk.QMessageBox, 'information', lambda *args: pytest.fail('selected audio/document refused'))
    assert Owner(choices)._bulk_approve({'platforms': {'x': 1}, 'template': template(EMPTY)})


def test_four_unselected_types_are_refused_and_legacy_missing_defaults_remain_selected(monkeypatch):
    shown = []
    monkeypatch.setattr(mw_bulk.QMessageBox, 'information', lambda *args: shown.append(args))
    owner = Owner(EMPTY)
    assert not owner._bulk_approve({'platforms': {'x': 1}, 'template': template(EMPTY)})
    assert len(shown) == 1
    assert owner._bulk_approve({'platforms': {'x': 1}, 'template': template({'images': False, 'videos': False})})


@pytest.mark.parametrize('options', (*ONLY, {'images': False, 'videos': False}))
@pytest.mark.parametrize('receipt', [False, True])
def test_saved_valid_intent_is_not_repaired_or_rewritten_across_sqlite_reopen(og_tmp, options, receipt):
    queue = BulkQueue(og_tmp / 'queue.db')
    original = dict(options, stop_on_existing=7, future_option={'kept': True})
    batch = queue.import_text(WEB, template(original), receipt=receipt)
    with queue._connection() as connection:
        before = connection.execute('SELECT template FROM bulk_batches WHERE id=?', (batch['id'],)).fetchone()[0]
    assert not queue.repair_media_selection(batch['id'], True, True)
    queue.close()
    reopened = BulkQueue(og_tmp / 'queue.db')
    with reopened._connection() as connection:
        after = connection.execute('SELECT template FROM bulk_batches WHERE id=?', (batch['id'],)).fetchone()[0]
    assert after == before
    expected = dict(template(original), _start_paused=True) if receipt else template(original)
    assert reopened.get_batch(batch['id'])['template'] == expected
    reopened.close()


@pytest.mark.parametrize('choices', ONLY)
def test_four_type_repair_changes_only_genuinely_empty_web_options_and_omits_new_defaults(og_tmp, choices):
    queue = BulkQueue(og_tmp / 'queue.db')
    original = template(dict(EMPTY, future_option={'kept': True}))
    original['platforms']['bt'] = {'options': dict(EMPTY)}
    batch = queue.import_text(WEB, original)
    assert queue.repair_media_selection(batch['id'], *(choices[name] for name in FLAGS))
    fixed = queue.get_batch(batch['id'])['template']
    options = fixed['platforms']['x']['options']
    assert has_selection(options)
    assert options['images'] is options['videos'] is False
    assert {name: options.get(name, True) for name in FLAGS} == choices
    assert options['future_option'] == {'kept': True}
    assert all((name not in options) if choices[name] else options[name] is False for name in ('audios', 'documents'))
    assert fixed['platforms']['bt'] == original['platforms']['bt']
    assert not queue.repair_media_selection(batch['id'], True, True, True, True)
    queue.close()


def test_legacy_two_type_repair_does_not_enable_audio_or_documents_or_change_sparse_schema(og_tmp):
    queue = BulkQueue(og_tmp / 'queue.db')
    batch = queue.import_text(WEB, template(dict(EMPTY, stop_on_existing=4)))
    assert not queue.repair_media_selection(batch['id'], False, False)
    assert queue.repair_media_selection(batch['id'], True, False)
    assert queue.get_batch(batch['id'])['template']['platforms']['x']['options'] == dict(EMPTY, images=True, stop_on_existing=4)
    queue.close()


def failed_batch(queue, options):
    queue.ensure_v016_schema()
    queue.ensure_v017_schema()
    batch = queue.import_text(WEB, template(options))
    with queue._connection() as connection:
        connection.execute("UPDATE bulk_items SET status='failed' WHERE batch_id=?", (batch['id'],))
        connection.execute("UPDATE bulk_batches SET status='paused',failed=accepted,pending=0 WHERE id=?", (batch['id'],))
    return batch['id']


@pytest.mark.parametrize('options', (*ONLY, {'images': False, 'videos': False}))
def test_retry_preparation_preserves_valid_saved_intent_and_actual_item_counts(og_tmp, options):
    queue = BulkQueue(og_tmp / 'queue.db')
    batch = failed_batch(queue, options)
    original = queue.get_batch(batch)['template']
    operation, identity = queue.begin_control_retry(batch, None, queue._generation, (True, False))
    assert queue.get_batch(batch)['template'] == original
    assert queue.get_batch(batch)['failed'] == 1 and queue.get_batch(batch)['pending'] == 0
    assert queue.step_control_retry(operation, queue._generation, identity)
    assert queue.get_batch(batch)['template'] == original
    assert queue.get_batch(batch)['failed'] == 0 and queue.get_batch(batch)['pending'] == 1
    queue.close()


@pytest.mark.parametrize('choices', ONLY)
def test_retry_repairs_four_empty_types_atomically_to_the_selected_type(og_tmp, choices):
    queue = BulkQueue(og_tmp / 'queue.db')
    batch = failed_batch(queue, EMPTY)
    operation, identity = queue.begin_control_retry(batch, None, queue._generation, tuple(choices[name] for name in FLAGS))
    options = queue.get_batch(batch)['template']['platforms']['x']['options']
    assert {name: options.get(name, True) for name in FLAGS} == choices
    assert queue.get_batch(batch)['failed'] == 1 and queue.get_batch(batch)['pending'] == 0
    assert queue.step_control_retry(operation, queue._generation, identity)
    assert queue.get_batch(batch)['failed'] == 0 and queue.get_batch(batch)['pending'] == 1
    queue.close()


@pytest.mark.parametrize('selection', [(True, False), (False, False, True, False), (False, False, False, True)])
def test_runtime_control_accepts_legacy_and_four_type_boolean_intents(selection):
    assert BatchControlIntent('operation', 'session', 0, 'batch', 'retry', media_selection=selection).media_selection == selection


@pytest.mark.parametrize('selection', [(True, False, True), (False, False, 1, False), [True, False]])
def test_runtime_control_keeps_rejecting_malformed_intents(selection):
    with pytest.raises(ValueError, match='媒体选择'):
        BatchControlIntent('operation', 'session', 0, 'batch', 'retry', media_selection=selection)


@pytest.mark.parametrize('choices', ONLY)
def test_legacy_dispatch_transports_four_current_choices_without_editing_them(choices):
    owner = Owner(choices)
    calls = []
    owner._bulk_dispatcher = SimpleNamespace(action=lambda *args, **kwargs: calls.append((args, kwargs)))
    owner._bulk_dispatch_action('batch', 'retry')
    assert calls == [(('batch', 'retry'), {'media_selection': tuple(choices[name] for name in FLAGS), 'platform': None})]


@pytest.mark.parametrize('changed_flag', ['audios', 'documents'])
def test_actual_read_worker_rejects_a_late_audio_or_document_change(app, og_tmp, monkeypatch, changed_flag):
    queue = BulkQueue(og_tmp / 'queue.db')
    batch = queue.import_text(WEB)['id']
    owner = Owner(dict.fromkeys(FLAGS, True))
    widgets = [QCheckBox() for _ in FLAGS]
    for widget in widgets:
        widget.setChecked(True)
    owner.cb_img, owner.cb_vid, owner.cb_audio, owner.cb_documents = widgets
    submitted = []
    owner._bulk_store = queue
    owner._bulk_dispatcher = SimpleNamespace(control_context=lambda: ('owned-session', queue._generation),
                                             submit_control=lambda intent: submitted.append(intent))
    owner._bulk_approval_worker = None
    owner._bulk_approve = lambda value: True
    owner._bulk_control_feedback = lambda value: None
    entered, release = threading.Event(), threading.Event()
    original = queue.get_batch

    def delayed_read(batch_id):
        entered.set()
        assert release.wait(4)
        return original(batch_id)

    monkeypatch.setattr(queue, 'get_batch', delayed_read)
    try:
        owner._bulk_control(batch, 'retry', 'x')
        assert entered.wait(2)
        widgets[FLAGS.index(changed_flag)].setChecked(False)
    finally:
        release.set()
    try:
        assert pump(app, lambda: owner._bulk_approval_worker is None)
        assert submitted == []
        assert owner.messages and '选项已变化' in owner.messages[-1]
        assert pump(app, lambda: qthreads.orphans() == 0)
    finally:
        for widget in widgets:
            widget.deleteLater()
        qt_helpers.flush_deferred_deletes()
        queue.close()


def test_receipt_repair_and_correction_keep_audio_only_template_without_readmitting_bt(og_tmp):
    from cozone.core.receipt_import import submit_corrections

    queue = BulkQueue(og_tmp / 'queue.db')
    parent = queue.import_text('https://x.com/fixture/likes', template(ONLY[0]), receipt=True)
    problem = ReceiptStore(queue).page_problems(parent['id'])['rows'][0]
    corrected = submit_corrections(queue, parent['id'], [problem['id']], WEB + ' ' + MAGNET, 'audio-only-correction')
    assert corrected['accepted'] == 1 and corrected['platforms'] == {'x': 1}
    assert corrected['template'] == dict(template(ONLY[0]), _start_paused=True)
    assert ReceiptStore(queue).summary(corrected['id'])['rejected'] == 1
    spec = TaskSpec.from_dict({'url': WEB, 'platform': 'x', 'out_dir': str(og_tmp / 'downloads'), 'kind': 'single',
                              'options': corrected['template']['platforms']['x']['options']})
    assert spec.options == TaskOptions(images=False, videos=False, audios=True, documents=False)
    assert json.loads(spec.to_json())['options']['documents'] is False
    assert 'audios' not in spec.to_dict()['options']
    queue.close()
