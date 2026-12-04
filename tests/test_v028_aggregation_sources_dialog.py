"""Real Qt source-dialog transactions, cancellation and destruction boundaries."""
from __future__ import annotations

import json
import html
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QTimer, Qt
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QLabel, QWidget

from cozone.core import aggregation_sources as S
from cozone.gui import aggregation_sources_dialog as D
from cozone.gui import qthreads, theme
from tests import qt_helpers


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def qing(identifier="demo", name="Fixture source"):
    return encode({"lines": [dict(id=identifier, name=name, enabled=True,
                                 searchApi="searchMusic", detailApi="musicDetail", levels=["lossless", "hires"])]})


def response(url, body):
    return SimpleNamespace(url=url, body=body, content_type="application/json")


def pump(app, predicate=lambda: True, seconds=4):
    deadline = time.monotonic() + seconds
    while True:
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if predicate():
            return
        if time.monotonic() >= deadline:
            pytest.fail("bounded Qt condition timed out")
        time.sleep(.002)


@pytest.fixture
def env(request, og_tmp):
    app = qt_helpers.qapp(request)
    owned = []

    def create(kind="music", *, store=None, fetch=None, parent=None, **kwargs):
        store = store or S.SourceStore(og_tmp / "source-store")
        dialog = D.AggregationSourcesDialog(parent, kind=kind, store=store, fetch=fetch, **kwargs)
        owned.append(dialog)
        return dialog

    result = SimpleNamespace(app=app, root=og_tmp, create=create)
    yield result
    for dialog in owned:
        if shiboken6.isValid(dialog):
            dialog.reject()
            dialog.deleteLater()
    pump(app, lambda: qthreads.orphans() == 0)


def row_index(dialog, identifier, *, preview=False):
    table = dialog.preview_table if preview else dialog.source_table
    for row in range(table.rowCount()):
        key = table.item(row, 0).data(Qt.UserRole)
        if key[1] == identifier:
            return row
    raise AssertionError("source row not found: " + identifier)


def toggle(dialog, identifier, checked):
    item = dialog.source_table.item(row_index(dialog, identifier), 0)
    item.setCheckState(Qt.Checked if checked else Qt.Unchecked)


def selected(dialog, identifier):
    dialog.source_table.selectRow(row_index(dialog, identifier))


def default_count(kind="music"):
    return len(S.builtin_sources(kind))


def preview(env, dialog, url="https://sources.example.test/config.json", *, expect_apply=True):
    dialog.url_edit.setText(url)
    dialog.fetch_button.click()
    pump(env.app, lambda: dialog._worker is None)
    assert dialog.pending_preview is not None, dialog.status_label.text()
    assert dialog.apply_preview_button.isEnabled() is expect_apply


@pytest.mark.parametrize("kind", ["music", "ebooks"])
def test_constructor_and_convenience_addresses_never_fetch_or_write(env, kind):
    calls = []
    dialog = env.create(kind, fetch=lambda *a, **k: calls.append((a, k)))
    assert dialog.source_table.rowCount() == default_count(kind)
    assert not dialog.store.root.exists() and calls == []
    assert not dialog.save_button.isEnabled()
    if kind == "music":
        dialog.primary_button.click()
        assert dialog.url_edit.text() == S.MUSIC_SOURCE_URLS[0]
        dialog.backup_button.click()
        assert dialog.url_edit.text() == S.MUSIC_SOURCE_URLS[1]
        assert calls == [] and not dialog.store.root.exists()
    dialog.reject()
    assert dialog.result() == QDialog.Rejected and not dialog.store.root.exists()


def test_qing_preview_and_draft_require_final_confirmation_to_save(env):
    calls = []

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return response(url, qing())

    dialog = env.create(fetch=fetch)
    preview(env, dialog)
    assert len(calls) == 1 and callable(calls[0][1]["cancel"])
    assert calls[0][1]["max_bytes"] == S.MAX_SOURCE_BYTES
    assert dialog.preview_table.rowCount() == 1 and dialog.source_table.rowCount() == default_count()
    assert not dialog.store.root.exists()
    assert not dialog.save_button.isEnabled()
    dialog.apply_preview_button.click()
    assert dialog.source_table.rowCount() == default_count() + 1
    assert dialog.has_unsaved_changes and dialog.save_button.isEnabled()
    imported = dialog.source_table.item(row_index(dialog, "qing_demo"), 0)
    assert imported.checkState() == Qt.Unchecked
    assert not imported.flags() & Qt.ItemIsUserCheckable
    imported.setCheckState(Qt.Checked)  # a programmatic event cannot turn a declaration into a provider
    assert imported.checkState() == Qt.Unchecked
    assert not dialog.store.root.exists()
    dialog.save_button.click()
    assert dialog.result() == QDialog.Accepted and dialog.store.path.is_file()
    saved = next(row for row in S.SourceStore(dialog.store.root).load() if row["id"] == "qing_demo")
    assert not saved["enabled"] and saved["status"] == "needs_config"
    assert saved["config"]["qualities"] == ["lossless", "hires"]
    assert not dialog.has_unsaved_changes and dialog.saved_sources


@pytest.mark.parametrize("stage", ["preview", "draft"])
def test_cancel_after_preview_or_draft_does_not_persist(env, stage):
    dialog = env.create(fetch=lambda url, **_: response(url, qing()))
    preview(env, dialog)
    if stage == "draft":
        dialog.apply_preview_button.click()
    dialog.cancel_button.click()
    assert dialog.result() == QDialog.Rejected
    assert not dialog.store.root.exists() and dialog.saved_sources == ()


def test_multiple_previews_accumulate_in_memory_without_losing_prior_draft(env):
    dialog = env.create(fetch=lambda url, **_: response(url, qing("first" if "first" in url else "second")))
    preview(env, dialog, "https://sources.example.test/first.json")
    dialog.apply_preview_button.click()
    preview(env, dialog, "https://sources.example.test/second.json")
    dialog.apply_preview_button.click()
    assert dialog.source_table.rowCount() == default_count() + 2 and not dialog.store.root.exists()
    dialog.save_button.click()
    ids = {row["id"] for row in dialog.store.load()}
    assert {"qing_first", "qing_second"} <= ids


def test_duplicate_import_keeps_user_configuration_disabled_and_deleted(env):
    store = S.SourceStore(env.root / "source-store")
    initial = S.merge_sources(store.load(), S.parse_source_preview(qing(), kind="music").sources)
    initial = list(initial)
    existing = next(row for row in initial if row["id"] == "qing_demo")
    existing["deleted"] = True
    existing["name"] = "User kept name"
    store.save(initial)
    original = store.path.read_bytes()
    dialog = env.create(store=store, fetch=lambda url, **_: response(url, qing(name="Remote replacement")))
    preview(env, dialog)
    dialog.apply_preview_button.click()
    assert not dialog.has_unsaved_changes and not dialog.save_button.isEnabled()
    row = row_index(dialog, "qing_demo")
    assert dialog.source_table.item(row, 1).text() == "User kept name"
    assert dialog.source_table.item(row, 3).text() == "已删除"
    assert "未覆盖" in dialog.status_label.text()
    dialog.reject()
    assert store.path.read_bytes() == original


def test_delete_and_restore_are_local_until_save(env):
    dialog = env.create()
    selected(dialog, "commons_music")
    dialog.delete_button.click()
    row = row_index(dialog, "commons_music")
    assert dialog.source_table.item(row, 3).text() == "已删除"
    assert not dialog.store.root.exists()
    selected(dialog, "commons_music")
    dialog.restore_button.click()
    assert dialog.source_table.item(row_index(dialog, "commons_music"), 3).text() == "已配置"
    assert dialog.source_table.item(row_index(dialog, "commons_music"), 0).checkState() == Qt.Unchecked
    dialog.save_button.click()
    row = next(row for row in dialog.store.load() if row["id"] == "commons_music")
    assert not row["enabled"] and not row["deleted"]


def test_latest_other_kind_changes_are_preserved_when_saving(env):
    dialog = env.create()
    toggle(dialog, "commons_music", False)
    other = S.SourceStore(dialog.store.root)
    changed = list(other.load())
    next(row for row in changed if row["id"] == "archive_books")["enabled"] = False
    other.save(changed)
    dialog.save_button.click()
    assert dialog.result() == QDialog.Accepted, dialog.status_label.text()
    saved = {row["id"]: row for row in other.load()}
    assert not saved["commons_music"]["enabled"] and not saved["archive_books"]["enabled"]


def test_same_kind_concurrent_changes_prevent_overwrite(env):
    dialog = env.create()
    toggle(dialog, "commons_music", False)
    other = S.SourceStore(dialog.store.root)
    changed = list(other.load())
    next(row for row in changed if row["id"] == "archive_music")["enabled"] = False
    other.save(changed)
    original = other.path.read_bytes()
    dialog.save_button.click()
    assert not dialog._closed and "其他窗口" in dialog.status_label.text()
    assert other.path.read_bytes() == original
    assert dialog.saved_sources == ()


def test_corrupt_existing_store_cannot_be_replaced_by_import(env):
    store = S.SourceStore(env.root / "source-store")
    store.root.mkdir()
    original = b'{"schema": "broken", "sources": [bad}'
    store.path.write_bytes(original)
    dialog = env.create(store=store, fetch=lambda url, **_: response(url, qing()))
    assert dialog.load_error_label.text() and not dialog.save_button.isEnabled()
    preview(env, dialog, expect_apply=False)
    assert not dialog.apply_preview_button.isEnabled()
    dialog.accept()
    dialog.reject()
    assert store.path.read_bytes() == original


def test_save_failure_keeps_dialog_open_and_original_file_intact(env, monkeypatch):
    dialog = env.create()
    toggle(dialog, "commons_music", False)

    def fail_save(_):
        raise OSError("owned fixture denied")

    monkeypatch.setattr(dialog.store, "save", fail_save)
    dialog.save_button.click()
    assert not dialog._closed and "未保存" in dialog.status_label.text()
    assert not dialog.store.root.exists() and dialog.saved_sources == ()


def test_programmatic_done_accepted_is_not_a_save_authorization(env):
    dialog = env.create()
    toggle(dialog, "commons_music", False)
    accepted = []
    dialog.accepted.connect(lambda: accepted.append(True))
    dialog.done(QDialog.Accepted)
    assert dialog.result() == QDialog.Rejected and accepted == []
    assert not dialog.store.root.exists()


@pytest.mark.parametrize("key", [Qt.Key_Return, Qt.Key_Enter])
def test_enter_in_empty_url_is_not_an_implicit_save_confirmation(env, key):
    dialog = env.create()
    dialog.show()
    toggle(dialog, "commons_music", False)
    assert dialog.has_unsaved_changes and dialog.save_button.isEnabled()
    dialog.url_edit.clear()
    dialog.url_edit.setFocus(Qt.OtherFocusReason)
    pump(env.app)
    QTest.keyClick(dialog.url_edit, key)
    pump(env.app)
    assert not dialog.store.root.exists(), "URL Return must not click the dialog's default Save action"
    assert not dialog._closed and dialog.has_unsaved_changes


def test_local_file_preview_is_bounded_and_requires_confirmation(env):
    file = env.root / "source-fixture.json"
    file.write_bytes(qing())
    dialog = env.create()
    dialog.load_file(file)
    pump(env.app, lambda: dialog._worker is None)
    assert dialog.pending_preview is not None and not dialog.store.root.exists()
    dialog.apply_preview_button.click()
    dialog.save_button.click()
    assert dialog.result() == QDialog.Accepted, dialog.status_label.text()
    assert next(row for row in dialog.store.load() if row["id"] == "qing_demo")["source_url"] == ""


def test_oversized_or_executable_file_is_not_imported(env):
    dialog = env.create()
    file = env.root / "source-fixture.txt"
    file.write_bytes(b"x" * (D.MAX_IMPORT_BYTES + 1))
    dialog.load_file(file)
    pump(env.app, lambda: dialog._worker is None)
    assert dialog.pending_preview is None and "512" in dialog.status_label.text()
    file.write_bytes(b"function source() { return 'code'; }")
    dialog.load_file(file)
    pump(env.app, lambda: dialog._worker is None)
    assert dialog.pending_preview is None and not dialog.store.root.exists()


def test_file_picker_return_after_parent_rejection_does_not_start_work(env, monkeypatch):
    file = env.root / "source-fixture.json"
    file.write_bytes(qing())
    dialog = env.create()

    def choose(*_):
        dialog.reject()
        return str(file), ""

    monkeypatch.setattr(D.QFileDialog, "getOpenFileName", choose)
    dialog.load_file()
    pump(env.app)
    assert dialog._closed and dialog._worker is None and dialog.physical_active_count == 0
    assert not dialog.store.root.exists()


def blocked_fetch(started, cancelled, release_event):
    def fetch(url, *, cancel, **_):
        started.set()
        while not release_event.wait(.005):
            if cancel():
                cancelled.set()
                break
        if cancel():
            cancelled.set()
        return response(url, qing())
    return fetch


def test_file_picker_return_cannot_replace_a_newly_started_preview(env, monkeypatch):
    started, cancelled, ended = threading.Event(), threading.Event(), threading.Event()
    dialog = env.create(fetch=blocked_fetch(started, cancelled, ended))
    file = env.root / "source-fixture.json"
    file.write_bytes(qing("wrong_file"))

    def choose(*_):
        dialog.url_edit.setText("https://sources.example.test/first.json")
        dialog.load_url()
        return str(file), ""

    monkeypatch.setattr(D.QFileDialog, "getOpenFileName", choose)
    dialog.load_file()
    pump(env.app, started.is_set)
    assert dialog.physical_active_count == 1
    ended.set()
    pump(env.app, lambda: dialog._worker is None)
    assert dialog.pending_preview is not None
    assert dialog.pending_preview.sources[0]["id"] == "qing_demo"
    assert not cancelled.is_set() and not dialog.store.root.exists()


def test_cancel_keeps_one_physical_worker_and_ignores_late_result(env):
    started, cancelled, ended = threading.Event(), threading.Event(), threading.Event()
    dialog = env.create(fetch=blocked_fetch(started, cancelled, ended))
    dialog.url_edit.setText("https://sources.example.test/first.json")
    dialog.load_url()
    pump(env.app, started.is_set)
    first_worker = dialog._worker
    dialog.cancel_preview()
    dialog.load_url()
    assert dialog._worker is first_worker
    pump(env.app, lambda: dialog._worker is None)
    assert cancelled.is_set() and dialog.pending_preview is None
    assert dialog.preview_table.rowCount() == 0 and not dialog.save_button.isEnabled()
    assert "已取消" in dialog.status_label.text() and not dialog.store.root.exists()


@pytest.mark.parametrize("close_path", ["reject", "close", "done", "delete_later", "delete_self", "delete_parent"])
def test_every_close_or_direct_destruction_cancels_and_reaps_worker(env, close_path):
    started, cancelled, ended = threading.Event(), threading.Event(), threading.Event()
    parent = QWidget() if close_path == "delete_parent" else None
    dialog = env.create(parent=parent, fetch=blocked_fetch(started, cancelled, ended))
    dialog.show()
    dialog.url_edit.setText("https://sources.example.test/first.json")
    dialog.load_url()
    pump(env.app, started.is_set)
    life = dialog._life
    if close_path == "reject":
        dialog.reject()
    elif close_path == "close":
        dialog.close()
    elif close_path == "done":
        dialog.done(QDialog.Rejected)
    elif close_path == "delete_later":
        dialog.deleteLater()
    elif close_path == "delete_self":
        shiboken6.delete(dialog)
    else:
        shiboken6.delete(parent)
    pump(env.app, lambda: cancelled.is_set() and life.active_count() == 0 and qthreads.orphans() == 0)
    assert life.closed and not dialog.store.root.exists()
    dialog.shutdown()  # pure lifetime guard also remains safe after C++ destruction


def test_editing_url_invalidates_an_already_completed_preview(env):
    dialog = env.create(fetch=lambda url, **_: response(url, qing()))
    preview(env, dialog)
    dialog.url_edit.setText("https://other.example.test/second.json")
    assert dialog.pending_preview is None and not dialog.apply_preview_button.isEnabled()
    dialog.apply_preview()
    assert dialog.source_table.rowCount() == default_count() and not dialog.has_unsaved_changes


def test_untrusted_source_text_is_not_rendered_as_html(env):
    name = '<img src="file:///owned-fixture-do-not-load.png"> & source'
    dialog = env.create(fetch=lambda url, **_: response(url, qing(name=name)))
    preview(env, dialog)
    assert dialog.preview_table.item(0, 1).text() == name
    assert all(label.textFormat() == Qt.PlainText for label in dialog.findChildren(QLabel))
    tooltip = dialog.preview_table.item(0, 1).toolTip()
    assert tooltip.startswith("<qt>") and "<img " not in tooltip
    assert html.escape(name) in tooltip


def test_gutenberg_contact_editor_is_an_unsaved_validated_draft(env):
    dialog = env.create("ebooks")
    selected(dialog, "gutenberg")
    assert dialog.configure_button.isEnabled()

    def fill(editor):
        editor.contact_edit.setText("https://www.gutenberg.org/about/contact_information.html")
        editor.enabled_check.setChecked(False)  # Explicit user choice, independent of evolving preset defaults.
        editor.apply_button.click()

    use_source_form(env, dialog, dialog.configure_button, fill)
    row = row_index(dialog, "gutenberg")
    assert dialog.source_table.item(row, 3).text() == "已配置"
    assert dialog.source_table.item(row, 0).checkState() == Qt.Unchecked
    assert dialog.has_unsaved_changes and not dialog.store.root.exists()
    toggle(dialog, "gutenberg", True)
    dialog.save_button.click()
    saved = next(row for row in dialog.store.load() if row["id"] == "gutenberg")
    assert saved["enabled"] and saved["config"]["contact"] == "https://www.gutenberg.org/about/contact_information.html"


@pytest.mark.parametrize("invalid", ["cancel", "bad_contact", "credential_url", "close_parent"])
def test_config_editor_cancel_invalid_or_reentrant_close_does_not_save(env, invalid):
    dialog = env.create("ebooks")
    selected(dialog, "gutenberg")

    def edit(editor):
        if invalid == "cancel":
            editor.reject()
        elif invalid == "close_parent":
            dialog.reject()
        else:
            text = "not a contact" if invalid == "bad_contact" else "https://user:secret@example.test/contact"
            editor.contact_edit.setText(text)
            editor.apply_button.click()
            assert editor.isVisible() and editor.form_candidate is None and editor.error_label.text()
            editor.reject()

    use_source_form(env, dialog, dialog.configure_button, edit)
    assert not dialog.has_unsaved_changes and not dialog.store.root.exists()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("large_font", [False, True])
def test_dialog_layout_and_actual_png_keep_confirmation_controls_reachable(env, scheme, large_font, request):
    theme.apply(scheme)
    if large_font:
        font = QFont(env.app.font())
        font.setPointSizeF(16)
        env.app.setFont(font)
    dialog = env.create(fetch=lambda url, **_: response(url, qing(name="合成来源说明 · 非在线成功")),
                        connection_presets=({"id": "fixture-account", "name": "合成账号来源"},))
    dialog.show()
    preview(env, dialog)
    dialog.apply_preview_button.click()
    pump(env.app)
    evidence_dir = request.config.getoption("og_evidence_dir", default=None)
    for page, table, widgets, suffix in (
        (dialog._source_panel, dialog.source_table,
         (dialog.configure_button, dialog.check_button, dialog.probe_query_edit), ""),
        (dialog._preview_panel, dialog.preview_table,
         (dialog.fetch_button, dialog.file_button, dialog.apply_preview_button), "-import"),
    ):
        dialog.tabs.setCurrentWidget(page)
        pump(env.app)
        for widget in (dialog.save_button, dialog.cancel_button, dialog.connect_button, table, *widgets):
            assert widget.isVisible()
            point = widget.mapTo(dialog, widget.rect().topLeft())
            assert point.x() >= 0 and point.y() >= 0
            assert point.x() + widget.width() <= dialog.width()
            assert point.y() + widget.height() <= dialog.height()
        assert table.viewport().height() >= table.rowHeight(0), "at least one complete current row must remain readable"
        following = dialog.configure_button if page is dialog._source_panel else dialog.warning_text
        assert table.mapTo(dialog, table.rect().bottomLeft()).y() < following.mapTo(
            dialog, following.rect().topLeft()).y(), "the source table must not overlap the following action or warning"
        if evidence_dir is not None:
            folder = Path(evidence_dir).parent / "source-dialog-visuals"
            folder.mkdir(exist_ok=True)
            label = scheme + ("-large-font" if large_font else "-default-font") + suffix
            image = folder / (label + ".png")
            assert dialog.grab().save(str(image))
            actual = dict(scheme=scheme, large_font=large_font, synthetic=True,
                          page="sources" if page is dialog._source_panel else "import",
                          source_rows=dialog.source_table.rowCount(), preview_rows=dialog.preview_table.rowCount(),
                          size=[dialog.width(), dialog.height()], dpr=dialog.devicePixelRatioF(),
                          no_network_payload=True, no_store_write=not dialog.store.root.exists())
            (folder / (label + ".json")).write_text(json.dumps(actual, ensure_ascii=False, indent=2), encoding="utf-8")


# These flows exercise the visible configuration form and the real provider
# protocol. Only the HTTP boundary is replaced; no registry/parser success is
# fabricated, and no file payload or live profile is accessed.
def use_source_form(env, dialog, button, fill):
    failures = []
    visited = []
    assert button.isEnabled(), "the user must be able to open the configuration action"

    def interact():
        form = dialog.findChild(D._SourceForm)
        try:
            assert form is not None, "configuration must offer a form, not require JSON editing"
            visited.append(True)
            fill(form)
            assert not shiboken6.isValid(form) or not form.isVisible(), (
                "the scripted form action did not complete; rejecting it to bound the failure: "
                + form.error_label.text()
            )
        except BaseException as error:
            failures.append(error)
            if form is not None and shiboken6.isValid(form):
                form.reject()
            else:
                dialog.reject()

    timer = QTimer(dialog)
    timer.setSingleShot(True)
    timer.timeout.connect(interact)
    timer.start(10)
    try:
        button.click()
    finally:
        timer.stop()
        timer.deleteLater()
    if failures:
        raise failures[0]
    assert visited, "the user action did not open the source form"


def fill_json_source(form, *, name="Fixture API", search_url="https://api.example.test/search?q={query}",
                     detail_url="https://api.example.test/detail/{id}"):
    index = form.type_combo.findData("json")
    assert index >= 0
    form.type_combo.setCurrentIndex(index)
    form.name_edit.setText(name)
    form.search_url_edit.setText(search_url)
    form.detail_url_edit.setText(detail_url)
    form.enabled_check.setChecked(True)


def protocol_fetch(calls, *, search=None, options=None):
    search = search if search is not None else {
        "items": [{"id": "track1", "title": "Fixture Track", "creators": ["Fixture Artist"],
                   "source_url": "https://catalog.example.test/track1"}],
    }
    options = options if options is not None else [
        {"id": "master", "url": "https://files.example.test/track1.flac", "format": "flac",
         "mime": "audio/flac", "availability": "public", "quality": {"codec": "flac", "lossless": True}},
    ]

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        if "/search?" in url:
            return response(url, encode(search))
        if "/detail/" in url:
            return response(url, encode({"options": options}))
        raise AssertionError("probe must fetch source metadata only: " + url)

    return fetch


def wait_for_source_check(env, dialog, results, *, count=1):
    pump(env.app, lambda: len(results) >= count and dialog.physical_active_count == 0 and dialog._worker is None)
    assert dialog._worker is None
    return results[-1]


def configured_row(dialog, *, name="Fixture API"):
    for row in range(dialog.source_table.rowCount()):
        if dialog.source_table.item(row, 1).text() == name:
            return dialog.source_table.item(row, 0).data(Qt.UserRole)[1]
    raise AssertionError("configured source is not shown: " + name)


def seeded_json_source(identifier, *, name=None, enabled=True):
    return S.validate_source(dict(id=identifier, name=name or identifier, kind="music", provider="json",
                                  enabled=enabled, config={
                                      "search_url": "https://api.example.test/search?q={query}",
                                      "detail_url": "https://api.example.test/detail/{id}",
                                  }))


def test_add_json_form_checks_real_search_and_detail_before_explicit_save(env):
    calls, results = [], []
    dialog = env.create(fetch=protocol_fetch(calls))
    dialog.check_finished.connect(results.append)
    dialog.probe_query_edit.setText("Fixture Artist")

    def fill(form):
        fill_json_source(form)
        assert not form.public_check.isChecked(), "public-file policy requires an explicit user declaration"
        assert not dialog.store.root.exists() and calls == []
        form.check_apply_button.click()

    use_source_form(env, dialog, dialog.add_button, fill)
    checked = wait_for_source_check(env, dialog, results)
    assert checked.search_ok and checked.search_count == 1
    assert checked.detail_count == 1 and checked.downloadable_count == 1
    assert len(calls) == 2 and "/search?" in calls[0][0] and calls[1][0].endswith("/detail/track1")
    assert "Fixture%20Artist" in calls[0][0]
    assert all(callable(kwargs["cancel"]) and 0 < kwargs["timeout"] <= 25 for _, kwargs in calls)
    assert dialog.has_unsaved_changes and dialog.save_button.isEnabled()
    assert not dialog.store.root.exists(), "successful diagnostics must not persist the user's draft"
    identifier = configured_row(dialog)
    dialog.save_button.click()
    assert dialog.result() == QDialog.Accepted
    saved = next(row for row in dialog.store.load() if row["id"] == identifier)
    assert saved["provider"] == "json" and saved["enabled"] and saved["status"] == "ready"
    assert saved["config"]["detail_url"].endswith("/{id}")


def test_add_form_local_apply_waits_for_explicit_protocol_check(env):
    calls, results = [], []
    dialog = env.create(fetch=protocol_fetch(calls))
    dialog.check_finished.connect(results.append)
    dialog.probe_query_edit.setText("Fixture")

    def fill(form):
        fill_json_source(form)
        form.apply_button.click()

    use_source_form(env, dialog, dialog.add_button, fill)
    pump(env.app)
    assert calls == [] and results == [] and dialog.physical_active_count == 0
    assert dialog.has_unsaved_changes and not dialog.store.root.exists()
    selected(dialog, configured_row(dialog))
    assert dialog.check_button.isEnabled()
    dialog.check_button.click()
    checked = wait_for_source_check(env, dialog, results)
    assert checked.search_ok and checked.downloadable_count == 1
    assert len(calls) == 2 and not dialog.store.root.exists()


def test_json_form_field_mapping_is_usable_after_save_with_source_quality_unverified(env):
    calls, results = [], []

    def fetch(url, **kwargs):
        calls.append(url)
        if "/search?" in url:
            return response(url, encode({"data": {"tracks": [
                {"key": "wire1", "label": "Fixture custom schema", "by": ["Fixture Artist"]},
            ]}}))
        if "/detail/" in url:
            return response(url, encode({"data": {"files": [
                {"key": "master", "href": "https://files.example.test/custom.flac", "ext": "flac",
                 "type": "audio/flac", "state": "public", "hd": True},
            ]}}))
        raise AssertionError("unexpected payload fetch: " + url)

    dialog = env.create(fetch=fetch)
    dialog.check_finished.connect(results.append)
    dialog.probe_query_edit.setText("Fixture")

    def fill(form):
        fill_json_source(form, name="Mapped API")
        for widget, value in (
            (form.items_path_edit, "data.tracks"), (form.options_path_edit, "data.files"),
            (form.item_id_edit, "key"), (form.title_edit, "label"), (form.creators_edit, "by"),
            (form.option_id_edit, "key"), (form.file_url_edit, "href"), (form.format_edit, "ext"),
            (form.mime_edit, "type"), (form.availability_edit, "state"), (form.lossless_edit, "hd"),
        ):
            widget.setText(value)
        form.check_apply_button.click()

    use_source_form(env, dialog, dialog.add_button, fill)
    checked = wait_for_source_check(env, dialog, results)
    assert checked.search_count == checked.detail_count == checked.downloadable_count == 1
    identifier = configured_row(dialog, name="Mapped API")
    assert not dialog.store.root.exists()
    dialog.save_button.click()
    inventory = dialog.store.load()
    saved = next(row for row in inventory if row["id"] == identifier)
    assert saved["config"]["items_path"] == "data.tracks"
    assert saved["config"]["option_fields"]["url"] == "href"
    provider, = S.SourceRegistry("music", fetch=fetch, sources=[saved]).providers()
    page = provider.search("Fixture", limit=3)
    option, = provider.detail(page.items[0])
    assert option.downloadable and option.quality.lossless is True
    assert option.quality.verified is False, "a source declaration is not payload verification"
    assert len(calls) == 4 and all("files.example.test" not in url for url in calls)


def test_qing_row_can_be_configured_to_real_json_provider_without_duplicate_id(env):
    store = S.SourceStore(env.root / "qing-conversion")
    qing_rows = S.parse_source_preview(qing("dog", "小狗源"), kind="music",
                                       source_url="https://config.example.test/music.json").sources
    store.save(S.merge_sources(store.load(), qing_rows))
    original = store.path.read_bytes()
    calls, results = [], []
    dialog = env.create(store=store, fetch=protocol_fetch(calls))
    dialog.check_finished.connect(results.append)
    selected(dialog, "qing_dog")
    assert dialog.configure_button.isEnabled(), "an imported declaration must have a visible path to real configuration"
    assert "青听线路" in dialog.selection_help_label.text()
    assert "下载接口" in dialog.selection_help_label.text()
    dialog.probe_query_edit.setText("Fixture")

    def fill(form):
        fill_json_source(form, name="小狗源 · 实际接口")
        form.check_apply_button.click()

    use_source_form(env, dialog, dialog.configure_button, fill)
    checked = wait_for_source_check(env, dialog, results)
    assert checked.search_ok and checked.downloadable_count == 1
    assert configured_row(dialog, name="小狗源 · 实际接口") == "qing_dog"
    assert dialog.source_table.item(row_index(dialog, "qing_dog"), 3).text() == "已配置"
    site = dialog.source_table.item(row_index(dialog, "qing_dog"), 4)
    assert site.text() == "https://api.example.test"
    assert "配置来自：https://config.example.test" in site.toolTip()
    assert store.path.read_bytes() == original
    dialog.save_button.click()
    converted = [row for row in store.load() if row["id"] == "qing_dog"]
    assert len(converted) == 1
    assert converted[0]["provider"] == "json" and converted[0]["enabled"]
    assert converted[0]["source_url"] == "https://config.example.test/music.json"
    assert "search_function" not in converted[0]["config"]


@pytest.mark.parametrize("search_url", ["", "https://api.example.test/search"])
def test_json_form_missing_search_template_stays_open_with_inline_validation(env, search_url):
    calls = []
    dialog = env.create(fetch=protocol_fetch(calls))

    def fill(form):
        fill_json_source(form, search_url=search_url)
        prior_labels = [(label, label.text()) for label in form.findChildren(QLabel)]
        form.apply_button.click()
        assert form.isVisible() and form.result() != QDialog.Accepted
        assert form.form_candidate is None
        assert any(label.isVisible() and label.text().strip() and label.text() != previous
                   for label, previous in prior_labels), "invalid configuration needs visible inline feedback"
        assert not dialog.has_unsaved_changes and not dialog.store.root.exists()
        assert all(label.textFormat() == Qt.PlainText for label in form.findChildren(QLabel))
        form.cancel_button.click()

    use_source_form(env, dialog, dialog.add_button, fill)
    assert calls == [] and dialog.source_table.rowCount() == default_count()
    assert not dialog.has_unsaved_changes and not dialog.save_button.isEnabled()


@pytest.mark.parametrize("document,protocol_ok", [({"ok": True}, False), ({"items": []}, True)])
def test_source_probe_distinguishes_bad_json200_from_valid_empty_search(env, document, protocol_ok):
    calls, results = [], []
    dialog = env.create(fetch=protocol_fetch(calls, search=document))
    dialog.check_finished.connect(results.append)
    dialog.probe_query_edit.setText("Fixture")

    def fill(form):
        fill_json_source(form)
        form.check_apply_button.click()

    use_source_form(env, dialog, dialog.add_button, fill)
    checked = wait_for_source_check(env, dialog, results)
    assert checked.search_ok is protocol_ok
    assert checked.search_count == checked.detail_count == checked.downloadable_count == 0
    assert len(calls) == 1, "bad or empty search must not fabricate a detail request"
    assert not dialog.store.root.exists()
    assert checked.messages, "the user needs an actionable diagnostic, not a bare HTTP status"


def test_source_probe_counts_authorization_and_protection_without_claiming_downloadability(env):
    calls, results = [], []
    options = [
        {"id": "public", "url": "https://files.example.test/public.flac", "format": "flac",
         "mime": "audio/flac", "availability": "public"},
        {"id": "login", "url": "https://files.example.test/login/private.flac", "format": "flac",
         "mime": "audio/flac", "availability": "needs_auth"},
        {"id": "locked", "url": "https://files.example.test/protected.flac", "format": "flac",
         "mime": "audio/flac", "availability": "protected", "drm": True},
        {"id": "sample", "url": "https://files.example.test/preview.flac", "format": "flac",
         "mime": "audio/flac", "availability": "preview"},
    ]
    dialog = env.create(fetch=protocol_fetch(calls, options=options))
    dialog.check_finished.connect(results.append)
    dialog.probe_query_edit.setText("Fixture")

    def fill(form):
        fill_json_source(form)
        form.public_check.setChecked(True)
        form.check_apply_button.click()

    use_source_form(env, dialog, dialog.add_button, fill)
    checked = wait_for_source_check(env, dialog, results)
    assert checked.search_ok and checked.detail_count == 1
    assert checked.downloadable_count == 1 and checked.authorization_count == 1 and checked.protected_count == 1
    assert len(calls) == 2 and all("files.example.test" not in url for url, _ in calls)
    assert not dialog.store.root.exists()


def test_add_opds_form_runs_real_feed_search_and_cached_file_detail(env):
    calls, results = [], []
    feed = b'''<feed xmlns="http://www.w3.org/2005/Atom">
      <id>urn:fixture:catalog</id><title>Fixture Catalog</title>
      <entry><id>urn:fixture:book1</id><title>Fixture Book</title>
        <author><name>Fixture Author</name></author>
        <link rel="http://opds-spec.org/acquisition/open-access"
              type="application/epub+zip" href="https://files.example.test/book.epub"/>
      </entry></feed>'''

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        assert url == "https://books.example.test/catalog.opds"
        return SimpleNamespace(url=url, body=feed, content_type="application/atom+xml")

    dialog = env.create("ebooks", fetch=fetch)
    dialog.check_finished.connect(results.append)
    dialog.probe_query_edit.setText("Fixture")

    def fill(form):
        index = form.type_combo.findData("opds")
        assert index >= 0
        form.type_combo.setCurrentIndex(index)
        form.name_edit.setText("Fixture OPDS")
        form.feed_url_edit.setText("https://books.example.test/catalog.opds")
        form.contact_edit.setText("https://contact.example.test/fixture")
        form.enabled_check.setChecked(True)
        assert not form.public_check.isChecked()
        form.check_apply_button.click()

    use_source_form(env, dialog, dialog.add_button, fill)
    checked = wait_for_source_check(env, dialog, results)
    assert checked.search_ok and checked.search_count == checked.detail_count == checked.downloadable_count == 1
    assert len(calls) == 1, "OPDS detail must use the actual provider's retained search cache"
    identifier = configured_row(dialog, name="Fixture OPDS")
    assert not dialog.store.root.exists()
    dialog.save_button.click()
    saved = next(row for row in dialog.store.load() if row["id"] == identifier)
    assert saved["provider"] == "opds" and saved["enabled"]
    assert saved["config"]["feed_url"] == "https://books.example.test/catalog.opds"


def test_recommended_sources_enable_explicitly_without_overwriting_custom_or_qing(env):
    store = S.SourceStore(env.root / "recommendation-draft")
    rows = list(store.load())
    for row in rows:
        if row["kind"] == "music":
            row["enabled"] = False
    custom = seeded_json_source("custom_api", name="User custom", enabled=False)
    qing_row, = S.parse_source_preview(qing("kept", "Kept description"), kind="music").sources
    rows.extend([custom, qing_row])
    store.save(rows)
    original = store.path.read_bytes()
    calls = []
    dialog = env.create(store=store, fetch=protocol_fetch(calls))
    assert not dialog.has_unsaved_changes and calls == []
    dialog.recommended_button.click()
    assert calls == [], "recommendations require no automatic network contact"
    assert dialog.has_unsaved_changes and store.path.read_bytes() == original
    for identifier in ("commons_music", "archive_music"):
        assert dialog.source_table.item(row_index(dialog, identifier), 0).checkState() == Qt.Checked
    assert dialog.source_table.item(row_index(dialog, "custom_api"), 0).checkState() == Qt.Unchecked
    assert dialog.source_table.item(row_index(dialog, "qing_kept"), 0).checkState() == Qt.Unchecked
    assert dialog.source_table.item(row_index(dialog, "qing_kept"), 3).text() != "已配置"
    dialog.save_button.click()
    saved = {row["id"]: row for row in store.load()}
    assert saved["custom_api"] == custom and saved["qing_kept"] == qing_row


@pytest.mark.parametrize("close_form", ["cancel", "close_parent"])
def test_cancel_source_form_never_creates_draft_or_starts_diagnostics(env, close_form):
    calls, results = [], []
    dialog = env.create(fetch=protocol_fetch(calls))
    dialog.check_finished.connect(results.append)

    def fill(form):
        fill_json_source(form)
        if close_form == "cancel":
            form.cancel_button.click()
        else:
            dialog.reject()

    use_source_form(env, dialog, dialog.add_button, fill)
    pump(env.app)
    assert not dialog.has_unsaved_changes and not dialog.store.root.exists()
    assert dialog.source_table.rowCount() == default_count() and calls == [] and results == []
    assert dialog.physical_active_count == 0


@pytest.mark.parametrize("invalidate", ["stop", "select_other", "change_query"])
def test_probe_cancel_or_context_change_discards_late_protocol_result(env, invalidate):
    store = S.SourceStore(env.root / ("probe-" + invalidate))
    store.save(S.merge_sources(store.load(), [seeded_json_source("probe_first"), seeded_json_source("probe_other")]))
    original = store.path.read_bytes()
    started, released, observed_cancel = threading.Event(), threading.Event(), threading.Event()
    calls, results = [], []

    def fetch(url, *, cancel, **kwargs):
        calls.append(url)
        started.set()
        # Intentionally return valid metadata after cancellation: the UI must
        # invalidate by context/generation, not trust a cooperative endpoint.
        while not released.wait(.005):
            if cancel():
                observed_cancel.set()
        if cancel():
            observed_cancel.set()
        return response(url, encode({"items": [{"id": "late", "title": "Late source result"}]}))

    dialog = env.create(store=store, fetch=fetch)
    dialog.check_finished.connect(results.append)
    selected(dialog, "probe_first")
    dialog.probe_query_edit.setText("Fixture")
    assert dialog.check_button.isEnabled()
    try:
        dialog.check_button.click()
        pump(env.app, started.is_set)
        assert dialog.physical_active_count == 1
        worker = dialog._worker
        if invalidate == "stop":
            dialog.stop_button.click()
        elif invalidate == "select_other":
            selected(dialog, "probe_other")
        else:
            dialog.probe_query_edit.setText("Different query")
        dialog.check_button.click()
        assert dialog._worker is worker and dialog.physical_active_count <= 1
    finally:
        released.set()
    pump(env.app, lambda: dialog.physical_active_count == 0 and dialog._worker is None)
    assert results == [], "a late check must not publish a result for an obsolete row/query"
    assert observed_cancel.is_set() and len(calls) == 1
    assert "Late source result" not in dialog.selection_help_label.text()
    assert store.path.read_bytes() == original and not dialog.has_unsaved_changes


@pytest.mark.parametrize("invalidate", ["select_other", "change_query"])
def test_completed_probe_queued_before_context_change_does_not_publish_stale_success(env, invalidate):
    store = S.SourceStore(env.root / ("queued-probe-" + invalidate))
    store.save(S.merge_sources(store.load(), [seeded_json_source("queued_first"), seeded_json_source("queued_other")]))
    original = store.path.read_bytes()
    calls, results = [], []
    dialog = env.create(store=store, fetch=protocol_fetch(calls))
    dialog.check_finished.connect(results.append)
    selected(dialog, "queued_first")
    dialog.probe_query_edit.setText("Fixture")
    dialog.check_button.click()
    worker = dialog._worker
    assert worker is not None
    # No event pumping here: the actual provider completes both network
    # metadata stages, but its queued Qt completion has not reached the UI.
    assert worker.wait(2000), "the finite metadata fixture must finish within the bounded test wait"
    assert len(calls) == 2 and results == []
    if invalidate == "select_other":
        selected(dialog, "queued_other")
    else:
        dialog.probe_query_edit.setText("Newer query")
    pump(env.app, lambda: dialog._worker is None and dialog.physical_active_count == 0)
    assert results == [], "a completed but obsolete check must not publish success in the new context"
    assert store.path.read_bytes() == original and not dialog.has_unsaved_changes


def test_clean_account_connection_entry_rejects_then_emits_without_fetch_or_save(env):
    calls, events = [], []
    dialog = env.create(fetch=protocol_fetch(calls), connection_presets=({"id": "fixture", "name": "Fixture"},))
    dialog.rejected.connect(lambda: events.append(("rejected",)))
    dialog.connect_source_requested.connect(lambda identifier: events.append(("connection", identifier)))
    dialog.sources_saved.connect(lambda _: events.append(("saved",)))
    dialog.show()
    pump(env.app)
    assert dialog.connect_button.isVisible() and dialog.connect_button.isEnabled()
    dialog.connect_button.click()
    assert dialog.result() == QDialog.Rejected and dialog._closed
    assert events == [("rejected",), ("connection", "")]
    assert calls == [] and not dialog.store.root.exists() and dialog.saved_sources == ()


def test_dirty_account_connection_entry_keeps_unsaved_draft_without_emitting(env):
    calls, events = [], []
    dialog = env.create(fetch=protocol_fetch(calls), connection_presets=({"id": "fixture", "name": "Fixture"},))
    dialog.connect_source_requested.connect(events.append)
    toggle(dialog, "commons_music", False)
    dialog.connect_button.click()
    assert not dialog._closed and dialog.has_unsaved_changes
    assert dialog.source_table.item(row_index(dialog, "commons_music"), 0).checkState() == Qt.Unchecked
    assert dialog.save_button.isEnabled() and "保存" in dialog.status_label.text()
    assert events == [] and calls == [] and not dialog.store.root.exists()


def test_editing_json_id_to_existing_source_preserves_both_original_configurations(env):
    store = S.SourceStore(env.root / "edit-id-collision")
    first = seeded_json_source("edit_first", name="First kept source")
    second = seeded_json_source("edit_second", name="Second kept source")
    first["config"]["search_url"] = "https://first.example.test/search?q={query}"
    second["config"]["search_url"] = "https://second.example.test/search?q={query}"
    store.save(S.merge_sources(store.load(), [first, second]))
    original = store.path.read_bytes()
    calls = []
    dialog = env.create(store=store, fetch=protocol_fetch(calls))
    selected(dialog, first["id"])

    def collide(form):
        fill_json_source(form, name="Must not replace either source", search_url="https://new.example.test/search?q={query}")
        form.mapping_button.setChecked(True)
        assert not form.id_edit.isReadOnly()
        form.id_edit.setText(second["id"])
        form.apply_button.click()

    use_source_form(env, dialog, dialog.configure_button, collide)
    assert "标识" in dialog.status_label.text()
    assert dialog.source_table.rowCount() == default_count() + 2 and not dialog.has_unsaved_changes
    assert not dialog.save_button.isEnabled() and store.path.read_bytes() == original and calls == []
    for expected in (first, second):
        pump(env.app)
        selected(dialog, expected["id"])

        def inspect(form, expected=expected):
            assert form.name_edit.text() == expected["name"]
            assert form.id_edit.text() == expected["id"]
            assert form.search_url_edit.text() == expected["config"]["search_url"]
            assert form.detail_url_edit.text() == expected["config"]["detail_url"]
            form.cancel_button.click()

        use_source_form(env, dialog, dialog.configure_button, inspect)
    assert calls == [] and store.path.read_bytes() == original and not dialog.has_unsaved_changes


@pytest.mark.parametrize("field", ["name_edit", "search_url_edit"])
def test_form_line_edit_return_and_enter_do_not_apply_or_start_network(env, field):
    calls, results = [], []
    dialog = env.create(fetch=protocol_fetch(calls))
    dialog.check_finished.connect(results.append)

    def fill(form):
        fill_json_source(form)
        edit = getattr(form, field)
        for key in (Qt.Key_Return, Qt.Key_Enter):
            edit.setFocus(Qt.OtherFocusReason)
            pump(env.app)
            QTest.keyClick(edit, key)
            pump(env.app)
            assert form.isVisible() and form.form_candidate is None
            assert not form.check_requested and not dialog.has_unsaved_changes
            assert calls == [] and results == [] and not dialog.store.root.exists()
        form.cancel_button.click()

    use_source_form(env, dialog, dialog.add_button, fill)
    assert not dialog.has_unsaved_changes and dialog.physical_active_count == 0


def test_default_recommended_check_uses_actual_builtin_search_and_detail_protocols(env):
    from urllib.parse import parse_qs, urlsplit

    calls, results = [], []
    commons = {"pageid": 123, "ns": 6, "title": "File:Fixture music.flac", "imageinfo": [{
        "mime": "audio/flac", "mediatype": "AUDIO", "size": 12345,
        "url": "https://upload.wikimedia.org/wikipedia/commons/a/ab/Fixture_music.flac",
        "extmetadata": {"Artist": {"value": "Fixture Artist"}, "LicenseShortName": {"value": "CC0"}},
    }]}

    def fetch(url, **kwargs):
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if parts.hostname == "commons.wikimedia.org" and parts.path == "/w/api.php":
            if "generator" in query:
                assert query["generator"] == ["search"] and query["gsrlimit"] == ["3"]
                calls.append("commons-search")
            else:
                assert query["pageids"] == ["123"]
                calls.append("commons-detail")
            return response(url, encode({"batchcomplete": True, "query": {"pages": [commons]}}))
        if parts.hostname == "archive.org" and parts.path == "/advancedsearch.php":
            assert query["rows"] == ["3"]
            calls.append("archive-search")
            return response(url, encode({"response": {"numFound": 1, "docs": [{
                "identifier": "fixture-album", "title": "Fixture Album", "creator": "Fixture Artist",
            }]}}))
        if parts.hostname == "archive.org" and parts.path == "/metadata/fixture-album":
            calls.append("archive-detail")
            return response(url, encode({"metadata": {"identifier": "fixture-album"}, "files": [{
                "name": "fixture.flac", "format": "Flac", "size": "12345", "source": "original",
            }]}))
        if parts.hostname == "incompetech.com" and parts.path == "/music/royalty-free/pieces.json":
            calls.append("incompetech-catalog")
            return response(url, encode([{"isrc": "USUAN1100001", "title": "Fixture Piece",
                                          "filename": "Fixture.mp3", "length": "00:02:00"}]))
        if parts.hostname == "music.163.com" and parts.path == "/api/cloudsearch/pc":
            calls.append("netease-search")
            return response(url, encode({"result": {"songs": [{
                "id": 123, "name": "Fixture Song", "dt": 120000, "fee": 0,
                "ar": [{"name": "Fixture Artist"}], "al": {"name": "Fixture Album", "picUrl": ""},
            }]}}))
        if parts.hostname == "songsearch.kugou.com" and parts.path == "/song_search_v2":
            calls.append("kugou-search")
            return response(url, encode({"data": {"lists": [{
                "SongName": "Fixture Song", "FileHash": "a" * 32, "Duration": 120,
                "SingerName": "Fixture Artist", "AlbumName": "Fixture Album",
            }]}}))
        if parts.hostname == "u.y.qq.com" and parts.path == "/cgi-bin/musicu.fcg":
            calls.append("qq-search")
            return response(url, encode({"req_0": {"code": 0, "data": {"body": {"song": {"list": [{
                "name": "Fixture Song", "mid": "0039MnYb0qxYhV", "interval": 120,
                "singer": [{"name": "Fixture Artist"}],
                "album": {"name": "Fixture Album", "mid": "000MkMni19ClKG"},
            }]}}}}}))
        if parts.hostname == "search.kuwo.cn":
            calls.append("kuwo-search")
            return response(url, encode({"abslist": [{
                "SONGNAME": "Fixture Song", "ARTIST": "Fixture Artist", "ALBUM": "Fixture Album",
                "DURATION": "120", "MUSICRID": "MUSIC_123",
            }]}))
        if parts.hostname == "music-api.gdstudio.xyz" and parts.path == "/api.php":
            calls.append("gd-url")
            return response(url, encode({"url": "https://m801.music.126.net/fixture.flac",
                                         "br": 1000, "size": 12345, "from": "fixture"}))
        raise AssertionError("the recommended check may request metadata only: " + url)

    dialog = env.create(fetch=fetch)
    dialog.check_finished.connect(results.append)
    assert calls == [] and not dialog.store.root.exists()
    dialog.probe_query_edit.setText("Fixture")
    dialog.check_recommended_button.click()
    expected_count = min(8, sum(row["enabled"] and row["status"] == "ready" for row in S.builtin_sources("music")))
    wait_for_source_check(env, dialog, results, count=expected_count)
    known = {"commons_music", "archive_music", "incompetech_music"}
    qing_lines = {"qing_kg", "qing_tx", "qing_wy", "qing_kw"}
    assert known | qing_lines <= {checked.provider_id for checked in results}
    for checked in results:
        if checked.provider_id in known:
            assert checked.search_ok and checked.search_count == checked.detail_count == checked.downloadable_count == 1
        elif checked.provider_id in qing_lines:
            assert checked.search_ok and checked.downloadable_count == 1
        else:
            assert not checked.search_ok and checked.downloadable_count == 0
    counted = {name: calls.count(name) for name in
               ("archive-detail", "archive-search", "commons-detail", "commons-search", "incompetech-catalog",
                "netease-search", "kugou-search", "qq-search", "kuwo-search", "gd-url")}
    assert counted["archive-detail"] == counted["archive-search"] == 1
    assert counted["commons-detail"] == counted["commons-search"] == 1
    assert counted["incompetech-catalog"] == 1
    assert counted["netease-search"] == 4 and counted["kugou-search"] == 1
    assert counted["qq-search"] == 1 and counted["kuwo-search"] == 1
    assert counted["gd-url"] == 20
    assert not dialog.has_unsaved_changes and not dialog.store.root.exists()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("large_font", [False, True])
def test_human_source_form_actual_png_keeps_primary_controls_reachable(env, scheme, large_font, request):
    theme.apply(scheme)
    if large_font:
        font = QFont(env.app.font())
        font.setPointSizeF(16)
        env.app.setFont(font)
    calls = []
    dialog = env.create(fetch=protocol_fetch(calls))

    def inspect(form):
        fill_json_source(form, name="合成公开 API · 未提交配置")
        pump(env.app)
        assert all(label.textFormat() == Qt.PlainText for label in form.findChildren(QLabel))
        geometry = {}
        for name, widget in (("apply", form.apply_button), ("check_apply", form.check_apply_button),
                             ("cancel", form.cancel_button)):
            assert widget.isVisible()
            point = widget.mapTo(form, widget.rect().topLeft())
            assert point.x() >= 0 and point.y() >= 0
            assert point.x() + widget.width() <= form.width()
            assert point.y() + widget.height() <= form.height()
            geometry[name] = [point.x(), point.y(), widget.width(), widget.height()]
        available = form.screen().availableGeometry()
        assert form.frameGeometry().width() <= available.width()
        assert form.frameGeometry().height() <= available.height()
        evidence_dir = request.config.getoption("og_evidence_dir", default=None)
        if evidence_dir is not None:
            folder = Path(evidence_dir).parent / "source-form-visuals"
            folder.mkdir(parents=True, exist_ok=True)
            label = scheme + ("-large-font" if large_font else "-default-font")
            assert form.grab().save(str(folder / (label + ".png")))
            actual = dict(scheme=scheme, large_font=large_font, synthetic=True,
                          size=[form.width(), form.height()], controls=geometry,
                          available_size=[available.width(), available.height()], dpr=form.devicePixelRatioF(),
                          no_network_payload=True, no_store_write=not dialog.store.root.exists())
            (folder / (label + ".json")).write_text(json.dumps(actual, ensure_ascii=False, indent=2), encoding="utf-8")
        assert calls == [] and form.form_candidate is None and not dialog.store.root.exists()
        form.cancel_button.click()

    use_source_form(env, dialog, dialog.add_button, inspect)
    assert calls == [] and not dialog.has_unsaved_changes and not dialog.store.root.exists()


def test_sources_saved_consumer_can_destroy_dialog_after_real_atomic_save(env):
    dialog = env.create()
    store = dialog.store
    received = []

    def destroy_after_save(rows):
        received.append(tuple(rows))
        shiboken6.delete(dialog)

    dialog.sources_saved.connect(destroy_after_save)
    toggle(dialog, "commons_music", False)
    dialog.save_button.click()
    assert not shiboken6.isValid(dialog) and len(received) == 1
    assert store.path.is_file()
    saved = next(row for row in S.SourceStore(store.root).load() if row["id"] == "commons_music")
    assert not saved["enabled"]
    pump(env.app, lambda: qthreads.orphans() == 0)


def test_rejected_consumer_can_destroy_dialog_before_connection_signal(env):
    calls, emitted = [], []
    dialog = env.create(fetch=protocol_fetch(calls), connection_presets=({"id": "fixture", "name": "Fixture"},))
    store = dialog.store
    dialog.connect_source_requested.connect(emitted.append)
    dialog.rejected.connect(lambda: shiboken6.delete(dialog))
    dialog.connect_button.click()
    assert not shiboken6.isValid(dialog) and emitted == [] and calls == []
    assert not store.root.exists()
    pump(env.app, lambda: qthreads.orphans() == 0)


def test_multi_source_check_consumer_destruction_stops_remaining_success_signals(env):
    store = S.SourceStore(env.root / "multi-check-destructive-consumer")
    first, second = seeded_json_source("multi_first"), seeded_json_source("multi_second")
    store.save(S.merge_sources(store.load(), [first, second]))
    original = store.path.read_bytes()
    calls, received = [], []
    dialog = env.create(store=store, fetch=protocol_fetch(calls))
    life = dialog._life
    dialog.probe_query_edit.setText("Fixture")

    def destroy_after_first(checked):
        received.append(checked)
        dialog.reject()
        shiboken6.delete(dialog)

    dialog.check_finished.connect(destroy_after_first)
    dialog._start_checks((first, second), selected_key=None)
    pump(env.app, lambda: len(received) == 1 and life.active_count() == 0 and qthreads.orphans() == 0)
    assert not shiboken6.isValid(dialog) and life.closed
    assert len(received) == 1 and received[0].provider_id == first["id"]
    assert len(calls) == 4 and all("files.example.test" not in url for url, _ in calls)
    assert store.path.read_bytes() == original


@pytest.mark.parametrize("has_valid_item", [False, True])
def test_probe_preserves_real_parser_warnings_instead_of_claiming_a_clean_empty_search(env, has_valid_item):
    calls = []
    rows = [None]
    if has_valid_item:
        rows.append({"id": "track1", "title": "Fixture Track"})
    checked = D._probe_source(seeded_json_source("warning_probe"), "Fixture",
                              fetch=protocol_fetch(calls, search={"items": rows}))
    assert any("已省略" in message for message in checked.messages)
    assert checked.search_ok is has_valid_item
    assert checked.stage == ("files" if has_valid_item else "limited")
    assert checked.downloadable_count == int(has_valid_item)
    assert len(calls) == (2 if has_valid_item else 1)


def test_probe_rejects_entire_corrupt_detail_without_leaking_partial_success_counts(env, monkeypatch):
    from dataclasses import replace
    from cozone.core.aggregation_json_provider import JsonApiProvider

    original = JsonApiProvider.detail

    def corrupt_detail(provider, item, **kwargs):
        # Keep actual registry construction, network boundary and parsing. This
        # injects a defective adapter return after the real metadata pipeline.
        option, = original(provider, item, **kwargs)
        return option, replace(option, item_id="foreign-item")

    monkeypatch.setattr(JsonApiProvider, "detail", corrupt_detail)
    calls = []
    checked = D._probe_source(seeded_json_source("corrupt_probe"), "Fixture", fetch=protocol_fetch(calls))
    assert checked.search_ok and checked.search_count == 1 and len(calls) == 2
    assert (checked.detail_count == checked.downloadable_count
            == checked.authorization_count == checked.protected_count == 0)
    assert checked.stage == "detail" and any("不匹配" in message for message in checked.messages)


def test_recommended_button_on_fresh_defaults_explains_that_no_save_is_required(env):
    calls = []
    dialog = env.create(fetch=protocol_fetch(calls))
    dialog.recommended_button.click()
    assert "已启用" in dialog.status_label.text() and "无需保存" in dialog.status_label.text()
    assert dialog.check_recommended_button.isEnabled() and not dialog.save_button.isEnabled()
    assert not dialog.has_unsaved_changes and not dialog.store.root.exists() and calls == []
