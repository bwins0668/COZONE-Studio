"""Search-only HTTP detail work preserves identities, cancellation and source policy."""
from __future__ import annotations

import ast
from pathlib import Path
import threading
import time

import pytest
from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QApplication

from cozone.core.resource_models import FetchResponse, ResourceHit, ResourceSource, SearchPage
from cozone.core.torrent_meta import parse_magnet
from cozone.gui import qthreads
from cozone.gui import resource_search_controller as C
from cozone.gui.mw_resource_search import ResourceSearchMixin
from cozone.gui.resource_search_dialog import ResourceSearchWidget

MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=Original&so=1-2&keep=original'
SOURCE = ResourceSource('owned', 'Owned source', 'https://search.example/search?q={keyword}')


def pump(condition, timeout=5):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(.005)
    return condition()


@pytest.fixture(scope='module', autouse=True)
def app():
    value = QApplication.instance() or QApplication([])
    yield value
    QApplication.processEvents()


@pytest.fixture
def controllers(monkeypatch):
    owned = []
    def make(rows, *, gate=None):
        calls, entered = [], threading.Event()
        monkeypatch.setattr(C, 'build_search_url', lambda source, keyword, page: 'https://search.example/search')
        monkeypatch.setattr(C, 'parse_page', lambda *args, **kwargs: SearchPage(SOURCE.id, tuple(rows)))
        from cozone.core.resource_parsers import parse_detail
        monkeypatch.setattr(C, 'parse_detail', parse_detail)
        def fetch(url, **kwargs):
            calls.append(url)
            assert kwargs['allowed_origins'] == ('https://search.example',)
            if '/detail/' in url:
                entered.set()
                if gate is not None:
                    assert gate.wait(5)
            if url.endswith('/known'):
                body = f'<h1>Original known</h1><a href="{MAGNET}&tr=https%3A%2F%2Ftracker.example%2Fa">magnet</a>'
            else:
                body = ('<h1>Original detail</h1><a href="magnet:?xt=urn:btih:' + 'b' * 40 + '">Original B</a>'
                        '<a href="magnet:?xt=urn:btih:' + 'c' * 40 + '">Original C</a>')
            return FetchResponse(url, 200, body.encode())
        controller = C.ResourceSearchController((SOURCE,), fetcher=fetch)
        owned.append(controller)
        controller.start('Original')
        assert pump(lambda: controller.state == 'finished')
        return controller, calls, entered
    yield make
    for controller in owned:
        controller.close()
    assert pump(lambda: qthreads.orphans() == 0)


def test_one_explicit_source_action_reads_known_and_unknown_identities_without_queue(controllers):
    known = ResourceHit(SOURCE.id, 'Original known', MAGNET, 'https://search.example/detail/known')
    unknown = ResourceHit(SOURCE.id, 'Original unknown', detail_url='https://search.example/detail/many')
    controller, calls, _ = controllers((known, unknown))
    controller.resolve_source_links((known.key, unknown.key))
    assert pump(lambda: controller.state == 'finished')
    assert calls == ['https://search.example/search', known.detail_url, unknown.detail_url]
    result, = controller.detail_results[known.key]
    assert result.magnet.startswith(MAGNET + '&tr=')
    assert parse_magnet(result.magnet).select_only == [1, 2]
    assert len(controller.detail_results[unknown.key]) == 2
    assert {hit.info_hash for hit in controller.hits} == {'a' * 40, 'b' * 40, 'c' * 40}
    assert not hasattr(controller, 'download_requested') and not hasattr(controller, 'scheduler')


def test_source_action_keeps_origin_policy_and_original_link_on_failure(controllers):
    old = ResourceHit(SOURCE.id, 'Original known', MAGNET, 'https://other.example/detail/known')
    controller, calls, _ = controllers((old,))
    controller.resolve_source_links((old.key,))
    assert pump(lambda: controller.state == 'finished')
    assert calls == ['https://search.example/search']
    assert controller._raw == (old,) and 'origin' in controller.detail_errors[old.key]


def test_source_action_requires_a_loaded_source_detail(controllers):
    old = ResourceHit(SOURCE.id, 'Original known', MAGNET)
    controller, calls, _ = controllers((old,))
    with pytest.raises(ValueError, match='详情'):
        controller.resolve_source_links((old.key,))
    with pytest.raises(ValueError):
        controller.resolve_source_links(('not-loaded',))
    assert len(calls) == 1 and controller._raw == (old,)


def test_source_action_cancellation_keeps_physical_owner_until_actual_completion(controllers):
    gate = threading.Event()
    old = ResourceHit(SOURCE.id, 'Original unknown', detail_url='https://search.example/detail/many')
    controller, _, entered = controllers((old,), gate=gate)
    controller.resolve_source_links((old.key,))
    assert pump(entered.is_set)
    controller.cancel()
    assert controller._workers, 'cancellation does not release a live physical request slot'
    gate.set()
    assert pump(lambda: not controller._workers)
    assert controller._raw == (old,) and controller.state == 'cancelled'


def test_main_resource_mixin_bridge_delegates_admission_out_of_the_mixin():
    # v0.44 dual contract: the user re-authorized built-in BT, so the bridge exists,
    # but the mixin itself still must not inline admission/native-transfer symbols.
    assert hasattr(ResourceSearchMixin, '_resource_search_download')
    assert not hasattr(ResourceSearchMixin, '_resource_import_batch')
    source = Path(C.__file__).with_name('mw_resource_search.py').read_text('utf8')
    tree = ast.parse(source)
    forbidden = {'admit_prepared', 'TaskSpec', 'ResourceAdmission', 'safe_classify', 'run_worker', 'open_session'}
    assert not any(isinstance(node, ast.Name) and node.id in forbidden for node in ast.walk(tree))


def test_widget_consumes_mixed_known_and_detail_only_source_results(controllers):
    known = ResourceHit(SOURCE.id, 'Original known', MAGNET, 'https://search.example/detail/known')
    unknown = ResourceHit(SOURCE.id, 'Original unknown', detail_url='https://search.example/detail/many')
    controller, _, _ = controllers((known, unknown))
    class Store:
        def sources(self):
            return (SOURCE,)
    widget = ResourceSearchWidget(store=Store(), controller=controller)
    try:
        widget._on_changed({'state': 'finished', 'generation': controller.generation, 'keyword': 'Original',
                            'hits': controller.hits, 'total_loaded': 2, 'sources': {}})
        widget._flush_hits()
        for row in range(2):
            widget.table.selectionModel().select(widget.model.index(row, 0),
                QItemSelectionModel.Select | QItemSelectionModel.Rows)
        widget.read_source_links()
        assert pump(lambda: widget._pending_details is None and controller.state == 'finished')
        assert {hit.info_hash for hit in widget.model.hits} == {'a' * 40, 'b' * 40, 'c' * 40}
        assert '已读取 3 条来源磁链' in widget.status.text()
        # v0.44 dual contract: the explicit download signal exists; with the gate
        # closed it must refuse without emitting, with the gate open it emits the cap.
        from cozone.core import bt_policy
        assert hasattr(widget, 'download_requested')
        emitted = []
        widget.download_requested.connect(lambda hits, cap: emitted.append((hits, cap)))
        bt_policy.override_bt_enabled(False)
        try:
            widget.queue_selected()
            assert not emitted and bt_policy.BT_REMOVED_MESSAGE in widget.status.text()
        finally:
            bt_policy.override_bt_enabled(None)
        bt_policy.override_bt_enabled(True)
        try:
            widget.queue_selected()
            assert emitted and emitted[0][1] == 256 and len(emitted[0][0]) >= 1
        finally:
            bt_policy.override_bt_enabled(None)
    finally:
        widget.shutdown()
        assert controller.shutdown(2000)
        widget.deleteLater()


def test_widget_clears_detail_owner_when_a_result_envelope_is_invalid(controllers):
    known = ResourceHit(SOURCE.id, 'Original known', MAGNET, 'https://search.example/detail/known')
    controller, _, _ = controllers((known,))
    class Store:
        def sources(self):
            return (SOURCE,)
    widget = ResourceSearchWidget(store=Store(), controller=controller)
    try:
        widget._generation = controller.generation
        intent = {'keys': (known.key,), 'generation': controller.generation, 'titles': {known.key: known.title},
                  'original': {known.key: MAGNET}, 'completed': False}
        widget._pending_details = intent
        widget._consume_details(intent, {known.key: None}, {})
        assert widget._pending_details is None and intent['completed']
        assert '失败' in widget.status.text() and '原结果保留' in widget.status.text()
        assert widget.model.hits[0].magnet == MAGNET
    finally:
        widget.shutdown()
        assert controller.shutdown(2000)
        widget.deleteLater()
