"""Real Qt drops retain webpage URLs present only in MIME's URI list."""
import pytest
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent

from cozone.core.input_analysis import InputSnapshot
from test_v019_input_old_review import app, win  # noqa: F401

A = 'https://www.youtube.com/watch?v=abcdefghijk'
B = 'https://www.bilibili.com/video/BV1234567890'
MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40
TORRENT = 'https://example.invalid/retired.torrent'


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: the BT refusal asserted here is the gate-closed behaviour; the default gate is open now."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


@pytest.mark.parametrize('include_bt', [False, True])
def test_real_qt_mime_drop_combines_web_text_and_uri_list_without_reenabling_bt(win, include_bt):  # noqa: F811
    mime = QMimeData()
    mime.setText(A)
    mime.setUrls([QUrl(A), QUrl(B), *([QUrl(MAGNET), QUrl(TORRENT)] if include_bt else [])])
    event = QDropEvent(QPointF(0, 0), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    win.dropEvent(event)
    links = win.input.toPlainText().splitlines()
    assert links.count(A) == 1 and links.count(B) == 1
    assert event.isAccepted()
    snapshot = InputSnapshot(1, 'owned-mime', win.input.toPlainText(), 'options', 'settings')
    analysis = win._analyse_input_snapshot(snapshot, {}, {}, {})
    rows = {row.candidate.raw_url: row for row in analysis.rows}
    assert rows[A].decision == rows[B].decision == 'ready'
    if include_bt:
        assert rows[MAGNET].reason_code == rows[TORRENT].reason_code == 'bt_removed'
        assert rows[MAGNET].decision == rows[TORRENT].decision == 'refused'
    assert win.sched.tasks == {}
