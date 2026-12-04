"""Studio inspection should act on the selected task and its own result records."""
from __future__ import annotations

import pytest
from PySide6.QtWidgets import QPushButton

from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, PAUSED, QUEUED, TaskState
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_transfers import TransfersPage
from cozone.gui.task_result_dialog import TaskResultDialog
from test_studio_ui import _flush, _make_settings
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def transfers(app, tmp_path):
    host = StudioHost(_make_settings(tmp_path))
    host.set_paused(True)
    page = TransfersPage(host)
    page.show()
    shown = []
    page.inspect_requested.connect(lambda _title, panel: shown.append(panel))
    try:
        yield host, page, shown
    finally:
        page.shutdown()
        host.shutdown()
        for panel in shown:
            panel.deleteLater()
        page.deleteLater()
        _flush(app)
        qt_helpers.flush_deferred_deletes()


def test_paused_inspector_resumes_without_restarting_attempt(transfers, monkeypatch):
    host, page, shown = transfers
    task = TaskState(spec=TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili",
                                  kind="video", out_dir=host.s.out_dir), status=PAUSED)
    host.sched.restore(task)
    monkeypatch.setattr(host, "retry_tasks", lambda *args: pytest.fail("resume used retry"))
    page.open_inspector(task)
    next(b for b in shown[-1].findChildren(QPushButton) if b.text() == "继续下载").click()
    assert task.status == QUEUED
    assert host.sched.paused


def test_view_saved_result_uses_own_record_and_rejects_a_stale_inspector(app, tmp_path, transfers):
    host, page, shown = transfers
    path = tmp_path / "下载所得.mp4"
    path.write_bytes(b"file content")
    task = TaskState(spec=TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili",
                                  kind="video", out_dir=host.s.out_dir), status=DONE, ok=1)
    task.result_history = task.result_history.append_event(kind="file", status="ok", path=str(path),
                                                           message="", attempt="first", at=1)
    host.sched.restore(task)
    page.open_inspector(task)
    button = next(b for b in shown[-1].findChildren(QPushButton) if b.text() == "查看下载结果…")
    button.click()
    _flush(app)
    dialog, = [d for d in page.findChildren(TaskResultDialog) if d.isVisible()]
    assert dialog.table.item(0, 1).text() == path.name
    assert str(path) in dialog.details.toPlainText()
    assert not dialog.open_button.isEnabled()  # Explicit inspection is required before native reveal.
    dialog.close()
    host.sched.remove(task.id)
    button.click()
    _flush(app)
    assert not any(d.isVisible() for d in page.findChildren(TaskResultDialog))
