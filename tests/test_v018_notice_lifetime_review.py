"""A posted initial layout belongs to the notice widget's lifetime."""
import pytest
import shiboken6
from PySide6.QtWidgets import QApplication

from cozone.gui.notice_bar import NoticeBar
from tests import qt_helpers


@pytest.mark.parametrize("destroy_before_delivery", [True, False])
def test_initial_notice_layout_never_outlives_its_widget(request, monkeypatch, capsys, destroy_before_delivery):
    qt_helpers.qapp(request)
    bar = NoticeBar()
    bar.resize(420, 32)
    original = bar._relayout
    deliveries = []

    def observe():
        deliveries.append(shiboken6.isValid(bar))
        original()

    monkeypatch.setattr(bar, "_relayout", observe)
    try:
        bar.push("这是一条需要初次布局的通知，长文本仍应按可用宽度显示", timeout_ms=12000)
        assert bar.isVisible()
        deliveries.clear()  # synchronous layout already ran; inspect the posted showEvent callback
        if destroy_before_delivery:
            bar.hide()
            bar.deleteLater()
            qt_helpers.flush_deferred_deletes()
            assert not shiboken6.isValid(bar)
        QApplication.processEvents()
        if destroy_before_delivery:
            assert deliveries == [], "a destroyed notice still received the posted layout callback"
        else:
            assert deliveries and all(deliveries), "a live notice must still receive its initial layout"
            assert bar.label.text()
        assert "already deleted" not in capsys.readouterr().err
    finally:
        if shiboken6.isValid(bar):
            bar.hide()
            bar.deleteLater()
            qt_helpers.flush_deferred_deletes()
