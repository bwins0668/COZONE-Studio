"""Real Qt selection/export/confirmation behavior, with explicit UI boundary doubles."""
from __future__ import annotations

import csv
from dataclasses import replace
import json
from types import SimpleNamespace
import time

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
import pytest
import shiboken6

from cozone.core.media_discovery import DiscoveryResult, MediaCandidate
from cozone.gui import media_capture_dialog as D
from cozone.gui import media_capture_controller as C
from cozone.gui.media_capture_controller import MediaCaptureController


class Controller(QObject):
    candidates_changed = Signal(object)
    status_changed = Signal(str)
    busy_changed = Signal(bool)
    error = Signal(str)

    def __init__(self):
        super().__init__()
        self.started, self.expanded, self.added, self.resets = [], [], [], []
        self.generation, self.cancelled, self.close_count = 0, 0, 0

    def start(self, url):
        self.started.append(url)
        self.generation += 1
        self.candidates_changed.emit(())
        self.busy_changed.emit(True)

    def reset(self, url=''):
        self.resets.append(url)
        self.generation += 1
        self.candidates_changed.emit(())
        self.busy_changed.emit(False)
        return self.generation

    def cancel(self):
        self.cancelled += 1
        self.generation += 1
        self.busy_changed.emit(False)

    def close(self):
        self.close_count += 1

    def expand(self, candidate):
        self.expanded.append(candidate)

    def add_candidates(self, candidates, *, generation=None):
        self.added.append((tuple(candidates), generation))
        self.candidates_changed.emit(tuple(candidates))


class Browser(QWidget):
    candidates_found = Signal(object)
    warning = Signal(str)
    page_changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.available = True
        self.navigated, self.stopped, self.closed_count, self.refreshed = [], 0, 0, 0

    def navigate(self, url):
        self.navigated.append(url)
        self.page_changed.emit(url)

    def stop(self):
        self.stopped += 1

    def close_capture(self):
        self.closed_count += 1

    def refresh_capture(self):
        self.refreshed += 1


def candidate(name, kind='audio', **kwargs):
    return MediaCandidate(f'https://media.example/{name}.m4a?token=private-{name}', kind,
        title=f'{name} 媒体', source_url='https://page.example/private-path?session=page-secret',
        evidence=('dom:audio',), **kwargs)


def pump(condition=lambda: True, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if condition():
            return
        time.sleep(.005)
    assert condition(), 'Qt condition did not settle within its original bounded deadline'


@pytest.fixture(scope='module')
def app(request):
    from tests import qt_helpers
    return qt_helpers.qapp(request)


@pytest.fixture
def dialog(app):
    controller = Controller()
    result = D.MediaCaptureDialog(initial_url='https://page.example/article', controller=controller,
                                  browser_supported=False)
    yield result, controller
    if shiboken6.isValid(result):
        result.close()
    pump()
    controller.deleteLater()
    pump()


def check(dialog, row=0):
    assert dialog.model.setData(dialog.model.index(row, 0), Qt.Checked, Qt.CheckStateRole)


def test_construction_is_idle_static_and_exposes_no_task_owner(dialog):
    widget, controller = dialog
    assert controller.started == controller.resets == controller.added == []
    assert widget.model.rowCount() == 0 and not widget.model.selected()
    assert not widget.download_button.isEnabled() and not widget.browser_toggle.isEnabled()
    assert not widget.closed and not widget.busy
    assert '静态' in widget.status_label.text()
    assert not any(hasattr(widget, name) for name in ('sched', 'settings', '_create_task'))
    controller.candidates_changed.emit((candidate('one'),))
    assert widget.model.rowCount() == 1 and not widget.model.selected()
    assert widget.model.data(widget.model.index(0, 6)) == '可提交保存 · 下载未验证'


def test_selection_tracks_keys_through_append_reorder_and_protection_changes(dialog):
    widget, controller = dialog
    first, second = candidate('first'), candidate('second', 'video')
    controller.candidates_changed.emit((first, second))
    check(widget)
    controller.candidates_changed.emit((second, replace(first, title='更新标题'), candidate('third')))
    assert [row.key for row in widget.model.selected()] == [first.key]
    assert widget.model.selected()[0].title == '更新标题'
    assert widget.download_button.isEnabled()
    controller.candidates_changed.emit((second, replace(first, drm=True)))
    assert not widget.model.selected() and not widget.download_button.isEnabled()
    check(widget, 1)
    assert widget.copy_button.isEnabled() and widget.export_button.isEnabled()
    assert not widget.download_button.isEnabled()


def test_filters_never_preserve_hidden_download_choices(dialog):
    widget, controller = dialog
    audio, video = candidate('audio'), candidate('video', 'video')
    controller.candidates_changed.emit((audio, video))
    check(widget)
    widget.kind_filter.setCurrentIndex(widget.kind_filter.findData('video'))
    assert widget.model.visible == (video,) and not widget.model.selected()
    assert not widget.download_button.isEnabled()
    check(widget)
    widget.search_edit.setText('not present')
    assert widget.model.rowCount() == 0 and not widget.model.selected()
    assert widget.result_stack.currentWidget() is widget.empty_label
    assert '筛选' in widget.empty_label.text()
    widget.search_edit.clear()
    assert widget.model.visible == (video,) and not widget.model.selected()


def test_copy_preserves_originals_while_json_and_csv_exports_are_redacted(dialog, og_tmp):
    widget, controller = dialog
    original = replace(candidate('sample'), title='  =HYPERLINK("https://hidden.example/secret?p=token")',
                       note='source https://note.example/private?token=hidden')
    controller.candidates_changed.emit((original,))
    check(widget)
    assert widget.copy_selected() == 1
    assert QApplication.clipboard().text() == original.url
    json_path, csv_path = og_tmp / 'media.json', og_tmp / 'media.csv'
    assert widget.export_selected(json_path)
    data = json.loads(json_path.read_text('utf-8'))
    assert data['links_redacted'] is True and data['scope'] == 'observed_candidates_not_download_verification'
    assert data['candidates'][0]['redacted'] is True
    serialized = json_path.read_text('utf-8')
    assert all(secret not in serialized for secret in ('private-sample', 'page-secret', 'private-path', 'p=token'))
    assert data['candidates'][0]['url'] == 'https://media.example/[redacted]'
    assert widget.export_selected(csv_path)
    rows = list(csv.reader(io_text(csv_path)))
    assert rows[1][1].startswith("'  =")
    assert 'private-sample' not in csv_path.read_text('utf-8-sig')
    assert QApplication.clipboard().text() == original.url


def test_tooltips_do_not_interpret_page_markup_or_expose_signed_urls(dialog):
    widget, controller = dialog
    original = replace(candidate('tooltip'), title='<img src="file:///private.png"><b>title</b>',
        note='note <img src="https://remote.example/private?token=secret">')
    controller.candidates_changed.emit((original,))
    tooltip = widget.model.data(widget.model.index(0, 2), Qt.ToolTipRole)
    assert tooltip.startswith('<qt>') and '&lt;img' in tooltip and '&lt;b&gt;title&lt;/b&gt;' in tooltip
    assert '<img' not in tooltip and 'token=secret' not in tooltip and 'private-tooltip' not in tooltip
    assert '<br/>' in tooltip


def io_text(path):
    return path.read_text('utf-8-sig').splitlines()


def test_download_requires_confirmation_then_emits_only_current_explicit_values(dialog, monkeypatch):
    widget, controller = dialog
    audio = candidate('sample')
    controller.candidates_changed.emit((audio, candidate('locked', drm=True)))
    received = []
    widget.download_requested.connect(received.append)
    monkeypatch.setattr(widget, '_ask_download', lambda count: pytest.fail('unselected action asked for confirmation'))
    assert not widget.request_download() and not received
    check(widget)
    asked = []
    monkeypatch.setattr(widget, '_ask_download', lambda count: (asked.append(count), False)[1])
    assert not widget.request_download() and widget.model.selected() == (audio,)
    monkeypatch.setattr(widget, '_ask_download', lambda count: (asked.append(count), True)[1])
    assert widget.request_download() and received == [(audio,)]
    assert asked == [1, 1] and not widget.model.selected()
    assert not widget.request_download() and received == [(audio,)]


@pytest.mark.parametrize('change', ['protected', 'cancel', 'new', 'filter', 'uncheck', 'busy', 'close'])
def test_confirmation_reentry_cannot_emit_a_stale_selection(dialog, monkeypatch, change):
    widget, controller = dialog
    original = candidate('sample')
    controller.candidates_changed.emit((original,))
    check(widget)
    received = []
    widget.download_requested.connect(received.append)

    def confirm(_count):
        if change == 'protected':
            controller.candidates_changed.emit((replace(original, drm=True),))
        elif change == 'cancel':
            widget.cancel_capture()
        elif change == 'new':
            controller.candidates_changed.emit((candidate('other'),))
        elif change == 'filter':
            widget.kind_filter.setCurrentIndex(widget.kind_filter.findData('video'))
        elif change == 'uncheck':
            widget.model.clear_checked()
        elif change == 'busy':
            controller.busy_changed.emit(True)
        else:
            widget.close()
        return True

    monkeypatch.setattr(widget, '_ask_download', confirm)
    assert widget.request_download() is False
    assert received == []


def test_confirmed_receiver_may_destroy_dialog_synchronously(dialog, monkeypatch):
    widget, controller = dialog
    original = candidate('sample')
    controller.candidates_changed.emit((original,))
    check(widget)
    monkeypatch.setattr(widget, '_ask_download', lambda _: True)
    received = []

    def destroy(rows):
        received.append(rows)
        widget.close()
        pump()

    widget.download_requested.connect(destroy)
    assert widget.request_download() is True and received == [(original,)]
    assert not shiboken6.isValid(widget)


def test_export_dialog_reentry_does_not_write_a_stale_selection(dialog, monkeypatch, og_tmp):
    widget, controller = dialog
    controller.candidates_changed.emit((candidate('old'),))
    check(widget)
    target = og_tmp / 'must-not-write.json'

    def choose(*_args):
        controller.candidates_changed.emit((candidate('new'),))
        return str(target), 'JSON (*.json)'

    monkeypatch.setattr(D.QFileDialog, 'getSaveFileName', choose)
    assert widget.export_selected() is False and not target.exists()
    assert '未写入' in widget.status_label.text()


def test_lazy_browser_sessions_and_cancellation_are_owner_bound(app):
    controller, created = Controller(), []

    def factory(parent=None):
        result = Browser(parent)
        created.append(result)
        return result

    widget = D.MediaCaptureDialog(initial_url='https://page.example/first', controller=controller,
                                  browser_factory=factory)
    try:
        widget.browser_toggle.setChecked(True)
        assert created == [] and controller.started == controller.resets == []
        widget.open_in_browser()
        browser, = created
        assert browser.navigated == ['https://page.example/first']
        assert controller.started == [] and controller.resets == ['https://page.example/first']
        original = candidate('browser')
        browser.candidates_found.emit((original,))
        assert controller.added == [((original,), controller.generation)]
        browser.page_changed.emit('https://page.example/next')
        assert controller.resets[-1] == 'https://page.example/next' and not widget.model.selected()
        widget.cancel_capture()
        browser.candidates_found.emit((candidate('late'),))
        assert len(controller.added) == 1 and browser.stopped == 1
        widget.close()
        assert browser.closed_count == 1 and controller.close_count == 1
        controller.candidates_changed.emit((candidate('late-controller'),))
    finally:
        if shiboken6.isValid(widget):
            widget.close()
        pump()
        controller.deleteLater()
        pump()


def test_error_is_plain_text_and_invalid_links_never_start_discovery(dialog):
    widget, controller = dialog
    controller.error.emit('<img src="https://never.example/tracker">failure')
    assert widget.status_label.textFormat() == Qt.PlainText
    assert widget.status_label.text().startswith('<img')
    for url in ('javascript:alert(1)', 'file:///private', 'https://user:password@example.test/', 'https://x.test/ a'):
        widget.url_edit.setText(url)
        widget.start_analysis()
    assert controller.started == []


def test_controller_refusal_never_starts_browser_navigation(app, monkeypatch):
    controller, created = Controller(), []

    def factory(parent=None):
        browser = Browser(parent)
        created.append(browser)
        return browser

    monkeypatch.setattr(controller, 'reset', lambda _url: None)
    widget = D.MediaCaptureDialog(initial_url='https://page.example/article', controller=controller,
                                  browser_factory=factory)
    try:
        widget.open_in_browser()
        browser, = created
        assert browser.navigated == [] and browser.stopped == 1
        assert widget._browser_owner is None and '未启动' in widget.status_label.text()
    finally:
        widget.close()
        pump()
        controller.deleteLater()
        pump()


def test_expand_is_explicit_manifest_only_and_available_selection_omits_restricted(dialog):
    widget, controller = dialog
    manifest = replace(candidate('manifest', 'hls'), url='https://media.example/master.m3u8',
                       requires_resolution=True)
    audio, locked = candidate('audio'), candidate('locked', drm=True)
    controller.candidates_changed.emit((audio, locked, manifest))
    widget.table.setCurrentIndex(widget.model.index(2, 2))
    widget.expand_selected()
    assert controller.expanded == [manifest]
    assert not widget.model.selected()
    widget.select_available_button.click()
    assert widget.model.selected() == (audio,)
    assert widget.download_button.isEnabled()
    widget.expand_selected()
    assert controller.expanded == [manifest]


def test_start_busy_cancel_and_close_keep_owner_and_empty_state_consistent(dialog):
    widget, controller = dialog
    generation = widget.generation
    widget.start_analysis()
    assert controller.started == ['https://page.example/article']
    assert widget.busy and widget.generation > generation and not widget.analyze_button.isEnabled()
    assert widget.cancel_button.isEnabled() and '正在分析' in widget.empty_label.text()
    widget.cancel_capture()
    assert not widget.busy and not widget.model.selected()
    widget.close()
    assert widget.closed and controller.close_count == 1
    before = widget.status_label.text()
    controller.status_changed.emit('late callback')
    controller.candidates_changed.emit((candidate('late'),))
    assert widget.status_label.text() == before


def test_keyboard_checkbox_and_focus_use_real_controls(dialog):
    widget, controller = dialog
    controller.candidates_changed.emit((candidate('keyboard'),))
    widget.show()
    pump()
    widget.table.setCurrentIndex(widget.model.index(0, 0))
    widget.table.setFocus()
    QTest.keyClick(widget.table, Qt.Key_Space)
    assert len(widget.model.selected()) == 1
    QTest.keyClick(widget.table, Qt.Key_C, Qt.ControlModifier)
    assert QApplication.clipboard().text() == candidate('keyboard').url
    QTest.keyClick(widget, Qt.Key_L, Qt.ControlModifier)
    assert widget.url_edit.hasFocus() and widget.url_edit.selectedText() == widget.url_edit.text()


def test_narrow_view_keeps_restriction_status_visible_and_restores_detail_columns(dialog):
    widget, controller = dialog
    controller.candidates_changed.emit((candidate('protected', drm=True), candidate('audio')))
    widget.resize(720, 620)
    widget.show()
    pump()
    assert widget.table.isColumnHidden(4) and widget.table.isColumnHidden(5)
    assert not widget.table.isColumnHidden(6)
    assert widget.table.columnViewportPosition(6) + widget.table.columnWidth(6) <= widget.table.viewport().width()
    assert '不支持保存' in widget.model.data(widget.model.index(0, 6))
    widget.resize(1080, 740)
    pump()
    assert not widget.table.isColumnHidden(4) and not widget.table.isColumnHidden(5)


def test_real_controller_worker_delivers_values_without_a_scheduler(app):
    original = candidate('threaded')
    fetched = []

    def fetch(url, **_kwargs):
        fetched.append(url)
        return SimpleNamespace(url=url, body=b'<audio src="sample.m4a"></audio>', content_type='text/html')

    controller = MediaCaptureController(fetcher=fetch,
        document_parser=lambda body, url, *_args, **_kwargs: DiscoveryResult((original,)))
    widget = D.MediaCaptureDialog(initial_url='https://page.example/article', controller=controller,
                                  browser_supported=False)
    try:
        widget.start_analysis()
        pump(lambda: widget.model.rowCount() == 1 and not widget.busy)
        assert fetched == ['https://page.example/article']
        assert widget.model.visible == (original,) and not widget.model.selected()
        assert controller.physical_active == 0
    finally:
        widget.close()
        assert controller.shutdown(3000)
        pump()
        controller.deleteLater()
        pump()


def test_proxy_is_forwarded_only_when_constructing_the_default_controller(app, monkeypatch):
    calls, created = [], []

    def factory(parent=None, **kwargs):
        controller = Controller()
        calls.append(kwargs)
        created.append(controller)
        return controller

    monkeypatch.setattr(C, 'MediaCaptureController', factory)
    proxy = 'http://explicit-proxy.example:8080'
    for supplied in (None, '', proxy):
        widget = D.MediaCaptureDialog(proxy=supplied, browser_supported=False)
        assert calls[-1] == ({'proxy': proxy} if supplied else {})
        assert widget.browser_toggle.text() == '浏览器嗅探（系统网络）'
        assert widget.network_label.text() == '静态分析和保存遵循应用代理，浏览器使用系统网络。'
        assert proxy not in widget.network_label.text()
        widget.close()
        pump()
    injected = Controller()
    injected.proxy = 'original-injected-context'
    before = len(calls)
    widget = D.MediaCaptureDialog(controller=injected, proxy=proxy, browser_supported=False)
    assert len(calls) == before and injected.proxy == 'original-injected-context'
    widget.close()
    pump()
    for controller in (*created, injected):
        controller.deleteLater()
    pump()


def test_platform_parse_requires_explicit_selection_confirmation_and_never_downloads(dialog, monkeypatch):
    widget, controller = dialog
    vqq = replace(candidate('tencent', 'video'), url='https://v.qq.com/x/page/A1234567890.html',
                  mime='text/html', evidence=('embed:tencent',), requires_resolution=True)
    controller.candidates_changed.emit((vqq,))
    widget.table.setCurrentIndex(widget.model.index(0, 2))
    assert not widget.platform_button.isEnabled() and not widget.download_button.isEnabled()
    check(widget)
    assert widget.platform_button.isEnabled() and not widget.download_button.isEnabled()
    received, downloads = [], []
    widget.download_requested.connect(downloads.append)
    widget.platform_requested.connect(received.append)
    monkeypatch.setattr(widget, '_ask_platform_parse', lambda: False)
    assert not widget.request_platform_parse() and not received and widget.model.selected() == (vqq,)
    monkeypatch.setattr(widget, '_ask_platform_parse', lambda: True)
    states = []

    def destroy(_url):
        states.append((widget.closed, widget.generation))
        widget.close()
        pump()

    widget.platform_requested.connect(destroy)
    assert widget.request_platform_parse() is True
    assert received == [vqq.url] and not downloads and states[0][0] is False
    assert not shiboken6.isValid(widget)


def test_platform_parse_rejects_noncanonical_or_restricted_candidates(dialog, monkeypatch):
    widget, controller = dialog
    base = replace(candidate('tencent', 'video'), url='https://v.qq.com/x/page/A1234567890.html',
                   requires_resolution=True)
    rejected = (
        replace(base, url='http://v.qq.com/x/page/A1234567890.html'),
        replace(base, url='https://v.qq.com.evil.example/x/page/A1234567890.html'),
        replace(base, url='https://v.qq.com:443/x/page/A1234567890.html'),
        replace(base, url=base.url + '?vid=other'), replace(base, url=base.url + '#fragment'),
        replace(base, url=base.url + '?'), replace(base, url=base.url + '#'),
        replace(base, url='https://v.qq.com/x/page/short.html'),
        replace(base, url='https://v.qq.com/x/cover/A1234567890.html'),
        replace(base, drm=True), replace(base, live=True), replace(base, redacted=True),
        replace(base, kind='hls'), replace(base, kind='audio'), replace(base, requires_resolution=False))
    monkeypatch.setattr(widget, '_ask_platform_parse', lambda: pytest.fail('rejected row prompted'))
    received = []
    widget.platform_requested.connect(received.append)
    for rejected_candidate in rejected:
        controller.candidates_changed.emit((rejected_candidate,))
        check(widget)
        assert not widget.platform_button.isEnabled() and not widget.request_platform_parse()
    assert received == []


def test_platform_confirmation_reentry_cannot_delegate_a_changed_or_closed_owner(app, monkeypatch):
    base = replace(candidate('tencent', 'video'), url='https://v.qq.com/x/page/A1234567890.html',
                   requires_resolution=True)
    for change in ('changed', 'cancel', 'filter', 'closed'):
        controller = Controller()
        widget = D.MediaCaptureDialog(controller=controller, browser_supported=False)
        received = []
        widget.platform_requested.connect(received.append)
        controller.candidates_changed.emit((base,))
        check(widget)

        def confirm(change=change, controller=controller, widget=widget):
            if change == 'changed':
                controller.candidates_changed.emit((replace(base, drm=True),))
            elif change == 'cancel':
                widget.cancel_capture()
            elif change == 'filter':
                widget.kind_filter.setCurrentIndex(widget.kind_filter.findData('audio'))
            else:
                widget.close()
            return True

        monkeypatch.setattr(widget, '_ask_platform_parse', confirm)
        assert not widget.request_platform_parse() and not received
        if shiboken6.isValid(widget):
            widget.close()
        pump()
        controller.deleteLater()
        pump()


def test_real_default_controller_receives_proxy_for_static_analysis_and_manifest_expansion(app, monkeypatch):
    proxy = 'http://explicit-proxy.example:8080'
    manifest = MediaCandidate('https://cdn.example/master.m3u8', 'hls', requires_resolution=True,
                              evidence=('dom:source',))
    audio = candidate('expanded')
    calls = []

    def fetch(url, **kwargs):
        calls.append((url, kwargs.get('proxy')))
        return SimpleNamespace(url=url, body=b'#EXTM3U\n' if url == manifest.url else b'<html></html>',
            content_type='application/vnd.apple.mpegurl' if url == manifest.url else 'text/html')

    monkeypatch.setattr(C, 'fetch_metadata', fetch)
    monkeypatch.setattr(C, 'discover_document', lambda *_args, **_kwargs: DiscoveryResult((manifest,)))
    monkeypatch.setattr(C, 'discover_manifest', lambda *_args, **_kwargs: DiscoveryResult((audio,)))
    widget = D.MediaCaptureDialog(initial_url='https://page.example/article', proxy=proxy,
                                  browser_supported=False)
    controller = widget.controller
    try:
        widget.start_analysis()
        pump(lambda: widget.model.candidates == (manifest,) and not widget.busy)
        check(widget)
        widget.expand_selected()
        pump(lambda: audio in widget.model.candidates and not widget.busy)
        assert calls == [('https://page.example/article', proxy), (manifest.url, proxy)]
    finally:
        widget.close()
        assert controller.shutdown(3000)
        pump()
