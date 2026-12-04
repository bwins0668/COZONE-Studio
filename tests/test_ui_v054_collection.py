"""v0.54 P4: SimpleCollectionWorkspace gains a V01+ page header in gray mode only (classic unchanged)."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QLabel

from cozone.gui.simple_collection import SimpleCollectionWorkspace
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


class _FakeController(QObject):
    search_finished = Signal(object)
    detail_finished = Signal(object)
    failed = Signal(object)

    def close(self):
        pass


class _TestCollection(SimpleCollectionWorkspace):
    KIND = "music"
    OBJECT_NAME = "testCollection"
    PLACEHOLDER = "搜索"
    COLUMNS = ("歌曲",)
    V3_TITLE = "音乐"
    V3_DESC = "搜索歌曲、歌手或专辑"


def _labels(w):
    return [lab.text() for lab in w.findChildren(QLabel)]


def test_v3_header_present_in_gray_mode(app, monkeypatch):
    monkeypatch.setenv("OG_UI_V3", "1")
    w = _TestCollection(controller=_FakeController())
    assert "音乐" in _labels(w)
    assert "搜索歌曲、歌手或专辑" in _labels(w)
    w.close_workspace()


def test_classic_has_no_v3_header(app, monkeypatch):
    monkeypatch.delenv("OG_UI_V3", raising=False)
    w = _TestCollection(controller=_FakeController())
    assert "音乐" not in _labels(w)
    w.close_workspace()