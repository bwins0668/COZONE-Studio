"""Controlled labels through genuine Manager/Main consent and task storage.

The source browser is a QWidget double: no WebEngine, profile, account, worker
or network is opened. The real Main confirmation, Scheduler and durable
tasks.json writer remain in use. Every locator/canary is synthetic.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from cozone.core.settings import tasks_file
from cozone.gui import collection_connection_dialog as connection_module
from tests.test_v0281_collection_connection_manager import Browser, manager, offered, presets, spin
from tests.test_v028_main_collections import app, pump, window, workspace


CANARY = "OG_SYNTHETIC_LABEL_QUERY_4b112e"
FILE_URL = "https://example.test/download.pdf?token=" + CANARY


@pytest.mark.parametrize("label,expected", [
    (FILE_URL, "合成原书.pdf"),
    ("下载 " + FILE_URL, "合成原书.pdf"),
    ("download.pdf?token=" + CANARY, "合成原书.pdf"),
    ("中文书名——公开许可测试", "中文书名——公开许可测试"),
], ids=("bare_url", "prefixed_url", "relative_url", "ordinary_chinese"))
def test_selected_label_is_safe_in_real_confirmation_and_persisted_task(
        window, monkeypatch, fresh_appdata, request, caplog, label, expected):
    caplog.set_level(logging.INFO, logger="cozone.gui")
    original_manager = connection_module.CollectionConnectionManager
    Browser.instances.clear()
    Browser.delay_close = False
    managers = []

    def construct(parent=None):
        value = original_manager(parent, browser_factory=Browser, _preset_provider=presets)
        managers.append(value)
        return value

    monkeypatch.setattr(connection_module, "CollectionConnectionManager", construct)
    monkeypatch.setattr(type(window), "_collection_connection_presets", staticmethod(presets))
    workspace(window, "ebooks")
    assert window._open_collection_connection("ebooks", "controlled-books")
    manager = window._collection_connection_manager
    assert isinstance(manager, original_manager) and managers == [manager]
    spin(lambda: bool(Browser.instances))
    browser = Browser.instances[0]
    request_id = window._collection_connection_request.request_id
    dialog = manager._dialogs[request_id]
    browser.collect_links()
    dialog._links[0] = dict(dialog._links[0], text=label, url=FILE_URL,
                            suggestedname="合成原书.pdf")
    selections, confirmations = [], []
    manager.selection_ready.connect(selections.append)
    timer = QTimer(window)
    timer.setInterval(0)

    def confirm():
        box = QApplication.activeModalWidget()
        if isinstance(box, QMessageBox):
            confirmations.append(dict(text=box.text(), plain=box.textFormat() == Qt.TextFormat.PlainText,
                                      default_no=box.defaultButton() is box.button(QMessageBox.StandardButton.No)))
            timer.stop()
            box.button(QMessageBox.StandardButton.Yes).click()

    timer.timeout.connect(confirm)
    timer.start()
    try:
        dialog._offer()
    finally:
        timer.stop()
        timer.deleteLater()
    assert len(confirmations) == 1 and confirmations[0]["plain"] and confirmations[0]["default_no"]
    assert len(selections) == 1 and len(window.sched.tasks) == 1
    state = next(iter(window.sched.tasks.values()))
    assert state.spec.id == selections[0].spec_id
    assert manager._offers[selections[0].grant_id].url == FILE_URL
    assert selections[0].option_id == hashlib.sha256((FILE_URL + "\0pdf").encode()).hexdigest()
    window._save_tasks(force=True)
    task_path = tasks_file()
    assert task_path.is_file() and task_path.resolve().is_relative_to(fresh_appdata.resolve())
    stored = task_path.read_bytes()
    rows = json.loads(stored)
    saved = next(row for row in rows if row["spec"]["id"] == state.spec.id)
    assert "已加入所选授权文件下载" in caplog.text, "observe the actual Main INFO notice log, not an empty capture"
    dto = selections[0].to_dict()
    spec = state.spec.to_dict()
    texts = dict(dto=json.dumps(dto, ensure_ascii=False), spec=json.dumps(spec, ensure_ascii=False),
                 tasks_json=stored.decode("utf-8"), memory_logs=json.dumps(state.logs, ensure_ascii=False),
                 captured_app_log=caplog.text)
    observation = dict(case=request.node.callspec.id, synthetic_only=True,
        manager_original_class=True, actual_confirmation=True, actual_task_store_write=True,
        task_id=state.spec.id, saved_task_id=saved["spec"]["id"],
        title_matches_expected=dto["title"] == expected,
        saved_title_matches_expected=saved["spec"]["options"]["media"]["connection"]["title"] == expected,
        raw_url_in={key: FILE_URL in value for key, value in texts.items()},
        query_canary_in={key: CANARY in value for key, value in texts.items()},
        ram_locator_exact=True, option_identity_unchanged=True,
        tasks_bytes=len(stored), tasks_sha256=hashlib.sha256(stored).hexdigest(),
        worker_started=bool(browser.starts), channels=len(manager._channels))
    evidence = request.config.getoption("og_evidence_dir")
    if evidence is not None:
        directory = Path(evidence) / "connection-label-persistence" / request.node.callspec.id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "observation.json").write_text(json.dumps(observation, ensure_ascii=False, indent=2), encoding="utf-8")
        (directory / "synthetic-tasks.json").write_bytes(stored)
        (directory / "synthetic-spec.json").write_text(texts["spec"], encoding="utf-8")
    assert dto["title"] == expected
    assert saved["spec"]["options"]["media"]["connection"]["title"] == expected
    assert not any(observation["raw_url_in"].values())
    assert not any(observation["query_canary_in"].values())
    assert not browser.starts and not manager._channels and not manager._jobs
    assert not Path(state.spec.out_dir).exists()
    pump()


@pytest.mark.parametrize("label,suggested,expected", [
    (FILE_URL, FILE_URL, "来源文件"),
    (FILE_URL, "书.pdf?token=" + CANARY, "来源文件"),
    (FILE_URL, "书.pdf#" + CANARY, "来源文件"),
    (FILE_URL, "../书.pdf", "来源文件"),
    (FILE_URL, r"C:\private\书.pdf", "来源文件"),
    (FILE_URL, "书\n.pdf", "来源文件"),
    (FILE_URL, quote(FILE_URL, safe=""), "来源文件"),
    (FILE_URL, "书.pdf%3Ftoken%3D" + CANARY, "来源文件"),
    (FILE_URL, "书.pdf%253Ftoken%253D" + CANARY, "来源文件"),
    (quote(FILE_URL, safe=""), "安全书名.pdf", "安全书名.pdf"),
    ("下载 " + urlsplit(FILE_URL).path + "?" + urlsplit(FILE_URL).query, "安全书名.pdf", "安全书名.pdf"),
    (FILE_URL.replace("://", ":\x00//"), "安全书名.pdf", "安全书名.pdf"),
    (FILE_URL, "100%.pdf", "100%.pdf"),
    ("普通中文书名", FILE_URL, "普通中文书名"),
    (FILE_URL + "&pad=" + "x" * 5000, "安全书名.pdf", "安全书名.pdf"),
], ids=("both_url", "filename_query", "filename_fragment", "parent_path", "drive_path", "control",
        "encoded_filename_url", "encoded_filename_query", "double_encoded_filename_query", "encoded_label_url",
        "relative_label_url", "split_scheme", "literal_percent_filename", "friendly_title", "long_url_label"))
def test_title_fallback_never_extracts_a_name_from_a_private_locator(manager, og_tmp, label, suggested, expected):
    initial, dialog, browser = offered(manager)
    manager.discard_selection(initial)
    choices = []
    manager.selection_ready.connect(choices.append)
    dialog._links[0] = dict(dialog._links[0], text=label, url=FILE_URL, suggestedname=suggested)
    dialog._offer()
    assert len(choices) == 1
    chosen = choices[0]
    assert chosen.title == expected
    assert manager._offers[chosen.grant_id].url == FILE_URL
    assert chosen.option_id == hashlib.sha256((FILE_URL + "\0pdf").encode()).hexdigest()
    spec = manager.create_spec(chosen, str(og_tmp), selected=True)
    serialized = json.dumps(spec.to_dict(), ensure_ascii=False)
    assert FILE_URL not in serialized and CANARY not in serialized
    assert not browser.starts and not manager._jobs and not manager._channels and not list(og_tmp.iterdir())


@pytest.mark.parametrize("file_url,label,suggested,expected", [
    ("https://example.test/files/part/book.pdf?token=" + CANARY,
     "book.pdf?token=" + CANARY, "安全书名.pdf", "安全书名.pdf"),
    ("https://example.test/files/书.pdf", "书.pdf", "书.pdf", "书.pdf"),
], ids=("nested_query_leaf", "plain_filename_without_query"))
def test_only_query_locator_forms_are_removed_from_plain_filename_labels(
        manager, og_tmp, file_url, label, suggested, expected):
    initial, dialog, browser = offered(manager)
    manager.discard_selection(initial)
    choices = []
    manager.selection_ready.connect(choices.append)
    dialog._links[0] = dict(dialog._links[0], text=label, url=file_url, suggestedname=suggested)
    dialog._offer()
    assert len(choices) == 1 and choices[0].title == expected
    spec = manager.create_spec(choices[0], str(og_tmp), selected=True)
    assert CANARY not in json.dumps(spec.to_dict(), ensure_ascii=False)
    assert manager._offers[choices[0].grant_id].url == file_url
    assert not browser.starts and not manager._jobs and not manager._channels
