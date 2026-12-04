"""Paste identity preserves account sub-pages without changing frozen task/route identity."""
import pytest

from cozone.core.router import classify
from cozone.gui.bulk_input import LinkInput
from tests import qt_helpers
from test_bulk_input_integration import app, window  # noqa: F401


@pytest.fixture(scope="module")
def qapp(request):
    return qt_helpers.qapp(request)


PAIRS = [
    ("https://x.com/nasa/likes", "https://x.com/nasa"),
    ("https://www.youtube.com/@nasa/videos", "https://www.youtube.com/@nasa/shorts"),
    ("https://www.instagram.com/nasa/reels/", "https://www.instagram.com/nasa/"),
    ("https://www.instagram.com/nasa/tagged/", "https://www.instagram.com/nasa/"),
]


@pytest.mark.parametrize("first,second", PAIRS)
def test_two_account_pages_survive_two_pastes(qapp, first, second):
    box = LinkInput()
    try:
        keys = classify(first).key(), classify(second).key()
        assert box.paste_at_end(first).links == 1
        result = box.paste_at_end(second)
        assert result.links == 1 and result.dup == 0
        assert box.toPlainText().splitlines() == [first, second]
        assert (classify(first).key(), classify(second).key()) == keys
        assert box.paste_at_end(second).dup == 1
    finally:
        box.close()


def test_a_refused_tab_cannot_consume_the_actual_profile(window, monkeypatch):  # noqa: F811
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: QMessageBox.Ok)
    window.input.setPlainText("https://x.com/nasa/likes\nhttps://x.com/nasa")
    window._add_tasks()
    assert [st.spec.url for st in window.sched.tasks.values()] == ["https://x.com/nasa"]
    assert window.input.toPlainText().strip() == "https://x.com/nasa/likes"


def test_a_different_instagram_page_stays_in_the_box_when_the_account_is_busy(window, monkeypatch):  # noqa: F811
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: QMessageBox.Ok)
    window.input.setPlainText("https://www.instagram.com/nasa/tagged/\nhttps://www.instagram.com/nasa/")
    window._add_tasks()
    assert len(window.sched.tasks) == 1
    assert "https://www.instagram.com/nasa/" in window.input.toPlainText().splitlines()


@pytest.mark.parametrize("first,second", [PAIRS[1], PAIRS[2]])
def test_completed_other_page_uses_the_requested_url(window, monkeypatch, first, second):  # noqa: F811
    import time
    from PySide6.QtWidgets import QMessageBox
    from cozone.core.models import TaskSpec
    from cozone.core.task_state import DONE

    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: QMessageBox.Ok)
    route = classify(first)
    previous = window.sched.add(TaskSpec(first, route.platform.value, route.kind.value, window.s.out_dir))
    previous.status, previous.ended = DONE, time.time()
    window.input.setPlainText(second)
    window._add_tasks()
    active = [st for st in window.sched.tasks.values() if st.status != DONE]
    assert len(active) == 1 and active[0].spec.url == second
    assert previous.status == DONE and previous.spec.url == first
