"""Explicit same-identity detail enrichment; fixture transport only, never a download."""
from __future__ import annotations

from dataclasses import replace
import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QItemSelectionModel
from PySide6.QtWidgets import QApplication

from cozone.core.resource_models import FetchResponse, ResourceHit, ResourceSource, SearchOptions, SearchPage
from cozone.core.torrent_meta import parse_magnet
from cozone.gui import qthreads
from cozone.gui import resource_search_controller as C
from cozone.gui.resource_search_dialog import ResourceSearchWidget

MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=Original&so=1-2&opaque=keep'
DETAIL = 'https://search.example/detail/one'
SOURCE = ResourceSource('one', 'First source', 'https://search.example/search?q={keyword}')


def pump(condition, timeout=5):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if condition():
            return True
        time.sleep(.005)
    return condition()


@pytest.fixture(scope='module', autouse=True)
def app():
    application = QApplication.instance() or QApplication([])
    yield application
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture
def workbench(monkeypatch):
    owned = []
    widgets = []
    def make(*, rows=None, candidates=None, detail_url=DETAIL, gate=None):
        old = ResourceHit(SOURCE.id, 'Original title', MAGNET, detail_url, 1234,
                          '2026-11-14', SOURCE.name, '1234 B', (SOURCE.name,), ('logical:old',))
        rows = tuple(rows or (old,))
        sources = tuple({row.source_id: replace(SOURCE, id=row.source_id, name=row.source_name or row.source_id)
                         for row in rows}.values())
        calls = []
        entered = threading.Event()
        def fetch(url, **kwargs):
            calls.append((url, kwargs))
            if '/detail/' in url:
                entered.set()
                if gate is not None:
                    assert gate.wait(5)
            return FetchResponse(url, 200, b'fixture')
        monkeypatch.setattr(C, 'build_search_url',
                            lambda source, keyword, page: source.search_url.replace('{keyword}', keyword))
        monkeypatch.setattr(C, 'parse_page', lambda source, *a, **kw: SearchPage(source.id,
            tuple(row for row in rows if row.source_id == source.id)))
        monkeypatch.setattr(C, 'parse_detail', lambda *a, **kw: tuple(candidates or ()))
        controller = C.ResourceSearchController(sources, fetcher=fetch)
        owned.append(controller)
        controller.start('Original')
        assert pump(lambda: controller.state == 'finished')
        return controller, old, calls, entered
    make.widgets = widgets
    yield make
    for widget in widgets:
        widget.shutdown()
        widget.deleteLater()
    for controller in owned:
        controller.close()
    assert pump(lambda: qthreads.orphans() == 0), 'all physical detail calls must exit'


def candidate(magnet):
    return ResourceHit(SOURCE.id, 'Detail title must not replace original', magnet, DETAIL)


def assert_search_only_controls(widget):
    # v0.44 dual contract: the explicit download_requested signal exists (gate-controlled
    # in the main-window bridge); the widget still owns no queue, scheduler or old symbols.
    for removed in ('download_button', 'request_download', '_pending_download'):
        assert not hasattr(widget, removed), removed
    assert not hasattr(widget, 'sched') and not hasattr(widget, 'scheduler')


def test_explicit_enrichment_preserves_all_raw_sources_and_original_uri(workbench):
    other = ResourceHit('two', 'Second original', MAGNET + '&second=keep', DETAIL,
                        source_name='Second source', sources=('Second source',))
    first = ResourceHit('one', 'Original title', MAGNET, DETAIL, source_name=SOURCE.name)
    same = (MAGNET.split('&dn=')[0] + '&tr=https%3A%2F%2Ftracker.example%2Fa'
            '&ws=https%3A%2F%2Fseed.example%2Ffile&x.pe=127.0.0.1%3A9999')
    unrelated = 'magnet:?xt=urn:btih:' + 'b' * 40 + '&tr=https%3A%2F%2Fevil.example%2Fa'
    controller, _, calls, _ = workbench(rows=(first, other), candidates=(candidate(same), candidate(unrelated)))
    before = controller._raw
    assert len(calls) == 2  # explicit enrichment never happens during search
    controller.enrich_details((first.key,))
    assert pump(lambda: controller.state == 'finished')
    assert len(calls) == 3
    assert all(row[1]['allowed_origins'] == ('https://search.example',) for row in calls)
    assert len(controller._raw) == len(before) == 2
    for old, enriched in zip(before, controller._raw, strict=True):
        assert replace(enriched, magnet=old.magnet) == old
        assert enriched.magnet.startswith(old.magnet + '&')
        parsed = parse_magnet(enriched.magnet)
        assert parsed.trackers == ['https://tracker.example/a']
        assert parsed.web_seeds == ['https://seed.example/file'] and parsed.peers == ['127.0.0.1:9999']
    assert controller.hits[0].sources == ('First source', 'Second source')
    assert {row.key for row in controller.detail_results[first.key]} == {first.key}


@pytest.mark.parametrize('magnet', [
    'magnet:?xt=urn:btih:' + 'b' * 40 + '&tr=https%3A%2F%2Fother.example%2Fa',
    MAGNET + '&xt=urn:btmh:1220' + 'b' * 64 + '&tr=https%3A%2F%2Fother.example%2Fa',
])
def test_enrichment_rejects_different_complete_hash_claims_without_mutation(workbench, magnet):
    controller, old, _, _ = workbench(candidates=(candidate(magnet),))
    before = controller._raw
    controller.enrich_details((old.key,))
    assert pump(lambda: controller.state == 'finished')
    assert controller._raw == before and controller.hits[0].magnet == MAGNET
    assert old.key in controller.detail_errors and not controller.detail_results


def test_enrichment_origin_guard_and_missing_detail_preserve_existing_link(workbench):
    controller, old, calls, _ = workbench(detail_url='https://outside.example/detail/one')
    controller.enrich_details((old.key,))
    assert pump(lambda: controller.state == 'finished')
    assert len(calls) == 1 and controller.hits[0].magnet == MAGNET
    assert 'origin' in controller.detail_errors[old.key]
    with pytest.raises(ValueError):
        controller.enrich_details(('result:not-loaded',))


def test_cancelled_enrichment_never_replaces_rows(workbench):
    gate = threading.Event()
    same = MAGNET + '&tr=https%3A%2F%2Ftracker.example%2Fa'
    controller, old, _, entered = workbench(candidates=(candidate(same),), gate=gate)
    controller.enrich_details((old.key,))
    assert pump(entered.is_set)
    before = controller._raw
    controller.cancel()
    gate.set()
    assert pump(lambda: not controller._workers)
    assert controller._raw == before and controller.state == 'cancelled'


def test_default_resolution_keeps_existing_downloadable_fast_path(workbench):
    controller, old, calls, _ = workbench()
    controller.resolve_details((old.key,))
    assert pump(lambda: controller.state == 'finished')
    assert len(calls) == 1 and controller.detail_results[old.key][0].magnet == MAGNET


def test_widget_explicit_menu_reads_source_links_without_tasks_or_selection_change(workbench):
    same = MAGNET + '&tr=https%3A%2F%2Ftracker.example%2Fa'
    controller, old, _, _ = workbench(candidates=(candidate(same),))
    class Store:
        def sources(self):
            return (SOURCE,)
    widget = ResourceSearchWidget(store=Store(), controller=controller)
    workbench.widgets.append(widget)
    widget.keyword.setText('Original')
    widget._on_changed({'state': 'finished', 'generation': controller.generation, 'keyword': 'Original',
                         'hits': controller.hits, 'total_loaded': 1, 'sources': {}})
    widget._flush_hits()
    widget.table.selectionModel().select(widget.model.index(0, 0),
                                         QItemSelectionModel.Select | QItemSelectionModel.Rows)
    selected = widget.selected_keys()
    assert_search_only_controls(widget)
    from cozone.core import bt_policy
    bt_policy.override_bt_enabled(False)
    try:
        menu = widget.build_context_menu()
        # gate closed: the retirement-era surface has no download entries at all
        assert not any(any(word in action.text() for word in ('下载', '限速', '种子', '元数据'))
                       for action in menu.actions())
    finally:
        bt_policy.override_bt_enabled(None)
    action = next(a for a in menu.actions() if a.text() == '补全来源磁链')
    assert action.isEnabled()
    action.trigger()
    assert pump(lambda: widget._pending_details is None and '已读取' in widget.status.text())
    assert widget.selected_keys() == selected
    assert parse_magnet(widget.selected_hits()[0].magnet).trackers == ['https://tracker.example/a']
    assert_search_only_controls(widget)
    bt_policy.override_bt_enabled(True)
    try:
        menu_on = widget.build_context_menu()
        assert any(a.isEnabled() and '限速下载' in a.text() for a in menu_on.actions())
        menu_on.deleteLater()
    finally:
        bt_policy.override_bt_enabled(None)
    menu.deleteLater()


def test_enrichment_never_uses_conflicting_hybrid_raw_detail(workbench):
    first_uri = MAGNET + '&xt=urn:btmh:1220' + '1' * 64
    second_uri = MAGNET + '&xt=urn:btmh:1220' + '2' * 64
    first = ResourceHit('one', 'Original title', first_uri, source_name=SOURCE.name)
    second = ResourceHit('two', 'Second title', second_uri, DETAIL, source_name='Second source')
    controller, _, calls, _ = workbench(rows=(first, second), candidates=(candidate(second_uri),))
    assert controller.hits[0].magnet == first_uri and controller.hits[0].detail_url == DETAIL
    before = controller._raw
    with pytest.raises(ValueError, match='详情'):
        controller.enrich_details((first.key,))
    assert controller._raw == before and len(calls) == 2


def test_widget_source_link_read_keeps_merged_endpoint_sets(workbench):
    first = ResourceHit('one', 'Original title', MAGNET + '&tr=https%3A%2F%2Ffirst.example%2Fa', DETAIL,
                        source_name=SOURCE.name)
    second = ResourceHit('two', 'Second title', MAGNET + '&tr=https%3A%2F%2Fsecond.example%2Fa', DETAIL,
                         source_name='Second source')
    controller, _, _, _ = workbench(rows=(first, second), candidates=(candidate(first.magnet),))
    class Store:
        def sources(self):
            return (SOURCE,)
    widget = ResourceSearchWidget(store=Store(), controller=controller)
    workbench.widgets.append(widget)
    widget._on_changed({'state': 'finished', 'generation': controller.generation, 'keyword': 'Original',
                        'hits': controller.hits, 'total_loaded': 2, 'sources': {}})
    widget._flush_hits()
    widget.table.selectionModel().select(widget.model.index(0, 0),
                                         QItemSelectionModel.Select | QItemSelectionModel.Rows)
    selected = widget.selected_keys()
    assert_search_only_controls(widget)
    widget.read_source_links()
    assert pump(lambda: widget._pending_details is None)
    assert '已读取 1 条来源磁链' in widget.status.text(), widget.status.text()
    assert widget.selected_keys() == selected and len(controller._raw) == 2
    assert parse_magnet(widget.model.hits[0].magnet).trackers == ['https://first.example/a', 'https://second.example/a']


@pytest.mark.parametrize('phase', ['matching', 'raw'])
def test_enrichment_checks_cancellation_inside_bounded_merge_loops(workbench, monkeypatch, phase):
    from cozone.core import torrent_meta

    old = ResourceHit('one', 'Original title', MAGNET, DETAIL, source_name=SOURCE.name)
    count = 128
    rows = (old,) * (count if phase == 'raw' else 1)
    candidates = (candidate(MAGNET),) * (count if phase == 'matching' else 1)
    controller, _, _, _ = workbench(rows=rows, candidates=candidates)
    before = controller._raw
    controller.enrich_details((old.key,))
    native_parse = torrent_meta.parse_magnet
    calls = []
    trigger = 2 if phase == 'matching' else 3
    def cancel_during_parse(uri):
        calls.append(uri)
        if len(calls) == trigger:
            for worker in controller._workers:
                worker.cancel()
        return native_parse(uri)
    monkeypatch.setattr(torrent_meta, 'parse_magnet', cancel_during_parse)
    assert pump(lambda: controller.state == 'finished')
    assert len(calls) <= trigger + 1, 'cancelled enrichment must not parse the rest of its candidates/raw rows'
    assert controller._raw == before and old.key in controller.detail_errors


def test_filtered_same_key_hybrid_row_cannot_replace_enrichment_result(workbench):
    conflicting = ResourceHit('one', 'Other title', MAGNET + '&xt=urn:btmh:1220' + 'b' * 64,
                              DETAIL, source_name=SOURCE.name)
    selected = ResourceHit('one', 'Original title', MAGNET, DETAIL, source_name=SOURCE.name)
    enriched = MAGNET + '&tr=https%3A%2F%2Ftracker.example%2Fa'
    controller, _, _, _ = workbench(rows=(conflicting, selected), candidates=(candidate(enriched),))
    controller.refilter(SearchOptions(deduplicate=False))
    assert pump(lambda: controller.state == 'finished')
    assert len(controller.hits) == 1 and controller.hits[0].magnet == selected.magnet
    controller.enrich_details((selected.key,))
    assert pump(lambda: controller.state == 'finished')
    result, = controller.detail_results[selected.key]
    assert parse_magnet(result.magnet).btmh == ''
    assert parse_magnet(result.magnet).trackers == ['https://tracker.example/a']
    assert controller._raw[0] == conflicting


def test_widget_rejects_source_link_dto_with_different_complete_claims(workbench):
    controller, old, _, _ = workbench()
    class Store:
        def sources(self):
            return (SOURCE,)
    widget = ResourceSearchWidget(store=Store(), controller=controller)
    workbench.widgets.append(widget)
    widget._on_changed({'state': 'finished', 'generation': controller.generation, 'keyword': 'Original',
                        'hits': controller.hits, 'total_loaded': 1, 'sources': {}})
    widget._flush_hits()
    intent = {'keys': (old.key,), 'generation': controller.generation,
              'titles': {old.key: old.title}, 'original': {old.key: MAGNET}, 'completed': False}
    widget._pending_details = intent
    wrong = candidate(MAGNET + '&xt=urn:btmh:1220' + 'b' * 64 + '&tr=https%3A%2F%2Fother.example%2Fa')
    assert_search_only_controls(widget)
    widget._consume_details(intent, {old.key: (wrong,)}, {})
    assert '失败' in widget.status.text() and '原结果保留' in widget.status.text()
    assert widget.model.hits[0].magnet == MAGNET and widget._pending_details is None


def test_widget_cancel_detail_reading_preserves_original_rows_and_selection(workbench):
    gate = threading.Event()
    same = MAGNET + '&tr=https%3A%2F%2Ftracker.example%2Fa'
    controller, _, _, entered = workbench(candidates=(candidate(same),), gate=gate)
    class Store:
        def sources(self):
            return (SOURCE,)
    widget = ResourceSearchWidget(store=Store(), controller=controller)
    workbench.widgets.append(widget)
    widget._on_changed({'state': 'finished', 'generation': controller.generation, 'keyword': 'Original',
                        'hits': controller.hits, 'total_loaded': 1, 'sources': {}})
    widget._flush_hits()
    widget.table.selectionModel().select(widget.model.index(0, 0),
                                         QItemSelectionModel.Select | QItemSelectionModel.Rows)
    selected, before = widget.selected_keys(), controller._raw
    assert_search_only_controls(widget)
    try:
        widget.read_source_links()
        assert pump(entered.is_set)
        assert widget._pending_details is not None
        widget.cancel_detail_reading()
        assert widget._pending_details is None and '已取消来源磁链读取' in widget.status.text()
    finally:
        gate.set()
    assert pump(lambda: not controller._workers)
    assert controller.state == 'cancelled' and controller._raw == before
    assert widget.selected_keys() == selected and widget.model.hits[0].magnet == MAGNET
