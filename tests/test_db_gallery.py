"""db_gallery: callback-driven in-memory big-image overlay (offline, abstract pixmaps)."""
from __future__ import annotations

import os

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QPixmap, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from cozone.gui.studio.db_gallery import DbGalleryOverlay
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request):
    return qt_helpers.qapp(request)


def _pix(w=800, h=600, color="#446688"):
    pm = QPixmap(w, h)
    pm.fill(QColor(color))
    return pm


class Source:
    def __init__(self, n=3, loaded=()):
        self.urls = [f"mem://{i}" for i in range(n)]
        self.pix = {self.urls[i]: _pix() for i in loaded}
        self.asked: list[str] = []

    def get(self, url):
        return self.pix.get(url)

    def ask(self, url):
        self.asked.append(url)


@pytest.fixture
def make(qapp):
    hosts = []

    def _make(src, index=0, size=(900, 640)):
        host = QWidget()
        host.resize(*size)
        host.focus_btn = QPushButton("x", host)
        host.show()
        host.activateWindow()
        host.focus_btn.setFocus()
        qapp.processEvents()
        hosts.append(host)
        g = DbGalleryOverlay(host)
        g.ok = g.open(src.urls, index, src.get, src.ask)
        qapp.processEvents()
        return host, g

    yield _make
    for host in hosts:
        if shiboken6.isValid(host):
            for g in host.findChildren(DbGalleryOverlay):
                g.shutdown()
            host.close()
            host.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_opens_loaded_image_and_prefetches_neighbours(qapp, make):
    src = Source(3, loaded=(1,))
    host, g = make(src, 1)
    assert g.ok and g.is_open and g.isVisible()
    assert g.geometry() == host.rect()
    assert g.stage.has_image and g.counter_lbl.text() == "2 / 3"
    assert sorted(src.asked) == [src.urls[0], src.urls[2]]


def test_loading_then_lands(qapp, make):
    src = Source(2)
    _host, g = make(src)
    assert "正在加载" in g.stage.text() and src.asked[0] == src.urls[0]
    src.pix[src.urls[1]] = _pix()
    g.notify_loaded(src.urls[1])
    assert not g.stage.has_image  # a neighbour must not replace the clicked one
    src.pix[src.urls[0]] = _pix()
    g.notify_loaded(src.urls[0])
    assert g.stage.has_image


def test_failure_retry_and_recovery(qapp, make):
    src = Source(1)
    _host, g = make(src)
    g.notify_failed(src.urls[0])
    assert g.stage.text() == "图片加载失败" and g.retry_btn.isVisible()
    QTest.mouseClick(g.retry_btn, Qt.LeftButton)
    assert src.asked == [src.urls[0]] * 2 and not g.retry_btn.isVisible()
    src.pix[src.urls[0]] = _pix()
    g.notify_loaded(src.urls[0])
    assert g.stage.has_image and not g.retry_btn.isVisible()


def test_all_failed_stays_navigable(qapp, make):
    src = Source(3)
    _host, g = make(src)
    for url in src.urls:
        g.notify_failed(url)
    for _ in range(3):
        assert g.retry_btn.isVisible()
        g.step(1)
    assert g.counter_lbl.text() == "3 / 3" and not g.next_btn.isEnabled()


def test_late_failure_does_not_replace_a_shown_image(qapp, make):
    src = Source(1, loaded=(0,))
    _host, g = make(src)
    g.notify_failed(src.urls[0])
    assert g.stage.has_image and not g.retry_btn.isVisible()


@pytest.mark.parametrize("index, shown", [(-5, "1 / 3"), (99, "3 / 3"), (None, "1 / 3")])
def test_index_out_of_range(qapp, make, index, shown):
    _host, g = make(Source(3), index)
    assert g.counter_lbl.text() == shown


def test_empty_urls(qapp, make):
    src = Source(0)
    _host, g = make(src)
    assert not g.ok and not g.is_open and not g.isVisible()
    assert g.open(["", None, "  "], 0, src.get, src.ask) is False
    g.step(1)
    g.retry()
    g.notify_loaded("x")
    g.notify_failed("x")
    g.close_gallery()


def test_keys_step_and_escape_is_consumed(qapp, make):
    src = Source(3, loaded=(0, 1, 2))
    host, g = make(src)
    leaked = []
    host.keyPressEvent = lambda e: leaked.append(e.key())
    closed = []
    g.closed.connect(lambda: closed.append(1))
    QTest.keyClick(g, Qt.Key_Right)
    QTest.keyClick(g.next_btn, Qt.Key_Right)  # arrows work while a button has focus
    QTest.keyClick(g, Qt.Key_Right)
    assert g.counter_lbl.text() == "3 / 3"
    QTest.keyClick(g, Qt.Key_Left)
    assert g.counter_lbl.text() == "2 / 3"
    QTest.keyClick(g.close_btn, Qt.Key_Escape)
    assert not g.is_open and closed == [1] and leaked == []
    g.close_gallery()
    assert closed == [1]


def test_focus_is_restored(qapp, make):
    host, g = make(Source(1, loaded=(0,)))
    assert qapp.focusWidget() is g
    g.close_gallery()
    assert qapp.focusWidget() is host.focus_btn


def test_focus_restore_survives_a_deleted_widget(qapp, make):
    host, g = make(Source(1, loaded=(0,)))
    shiboken6.delete(host.focus_btn)
    g.close_gallery()
    assert not g.is_open


def test_buttons(qapp, make):
    _host, g = make(Source(2, loaded=(0, 1)))
    assert not g.prev_btn.isEnabled()
    QTest.mouseClick(g.next_btn, Qt.LeftButton)
    assert g.counter_lbl.text() == "2 / 2" and g.prev_btn.isEnabled()
    assert all(b.accessibleName() for b in g.findChildren(QPushButton))
    assert all(not b.icon().isNull() for b in (g.prev_btn, g.next_btn, g.close_btn))
    QTest.mouseClick(g.close_btn, Qt.LeftButton)
    assert not g.is_open


def test_wheel_zoom_double_click_and_pan(qapp, make):
    src = Source(1)
    src.pix[src.urls[0]] = _pix(2400, 1600)
    _host, g = make(src)
    st = g.stage
    c = st.rect().center()
    qapp.sendEvent(st, QWheelEvent(QPointF(c), QPointF(st.mapToGlobal(c)), QPoint(), QPoint(0, 120),
                                   Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False))
    assert st.zoom_factor > 1.0
    QTest.mouseDClick(st, Qt.LeftButton, Qt.NoModifier, c)
    assert st.zoom_factor == pytest.approx(1.0)
    QTest.mouseDClick(st, Qt.LeftButton, Qt.NoModifier, c)
    assert st.zoom_factor == pytest.approx(st.fit_1to1_factor()) and st.zoom_factor > 1.5
    before = QPointF(st._pan)
    QTest.mousePress(st, Qt.LeftButton, Qt.NoModifier, c)
    QTest.mouseMove(st, c + QPoint(60, 30))
    QTest.mouseRelease(st, Qt.LeftButton, Qt.NoModifier, c + QPoint(60, 30))
    assert st._pan != before
    g.step(0)
    assert st.zoom_factor == pytest.approx(1.0)  # a fresh image starts fitted


def test_narrow_short_parent_and_resize(qapp, make):
    host, g = make(Source(2, loaded=(0, 1)), 0, size=(420, 260))
    assert g.geometry() == host.rect()
    for w in (g.prev_btn, g.next_btn, g.close_btn, g.stage):
        assert g.rect().contains(w.geometry())
    host.resize(700, 500)
    qapp.processEvents()
    assert g.geometry() == host.rect()


def test_theme_change_keeps_icons(qapp, make):
    _host, g = make(Source(1, loaded=(0,)))
    studio_theme.theme_changed.emit("x")
    assert not g.close_btn.icon().isNull() and not g.grab().isNull()


def test_raising_callbacks_are_visible_failures(qapp, make):
    src = Source(2)

    def boom(_url):
        raise RuntimeError("boom")

    src.get = boom
    _host, g = make(src)
    assert g.retry_btn.isVisible() and g.stage.text() == "图片加载失败"
    src2 = Source(1)
    src2.ask = boom
    _host2, g2 = make(src2)
    assert g2.retry_btn.isVisible()


def test_synchronous_request(qapp, make):
    src = Source(3)

    def ask(url):
        src.pix[url] = _pix()
        g_ref[0].notify_loaded(url)

    host = make(Source(1, loaded=(0,)))[0]
    g_ref = [DbGalleryOverlay(host)]
    assert g_ref[0].open(src.urls, 0, src.get, ask)
    qapp.processEvents()
    assert g_ref[0].stage.has_image and len(src.pix) == 2


def test_parent_deleted_while_open(qapp, make):
    host, g = make(Source(3, loaded=(0,)))
    shiboken6.delete(host)
    assert not shiboken6.isValid(g)
    qapp.processEvents()
    studio_theme.theme_changed.emit("x")  # no slot of the deleted overlay may run


def test_shutdown_is_idempotent_and_releases_images(qapp, make):
    src = Source(1, loaded=(0,))
    _host, g = make(src)
    closed = []
    g.closed.connect(lambda: closed.append(1))
    g.shutdown()
    g.shutdown()
    assert closed == [1] and not g.is_open and not g.stage.has_image and g._pixmap_for is None
    assert g.open(src.urls, 0, src.get, src.ask) is False


def test_writes_no_files(qapp, make, tmp_path, monkeypatch):
    for var in ("APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(QPixmap, "save", lambda *_a, **_k: pytest.fail("saved to disk"))
    src = Source(4, loaded=(0, 1, 2, 3))
    _host, g = make(src)
    for _ in range(4):
        g.step(1)
        qapp.processEvents()
    g.close_gallery()
    assert os.listdir(tmp_path) == []


def test_no_top_level_window_is_created(qapp, make):
    before = len(QApplication.topLevelWidgets())
    _host, g = make(Source(1, loaded=(0,)))
    assert not g.isWindow() and len(QApplication.topLevelWidgets()) == before + 1


@pytest.mark.parametrize("size", [(420, 700), (1280, 800)])
def test_image_gets_the_space(qapp, size):
    """Regression: a label's equal claim on spare height squeezed the picture into a dot."""
    from PySide6.QtWidgets import QWidget

    host = QWidget()
    host.resize(*size)
    host.setStyleSheet("QLabel { font-size: 13px; }")
    host.show()
    pix = QPixmap(800, 538)
    pix.fill(Qt.darkCyan)
    overlay = DbGalleryOverlay(host)
    try:
        assert overlay.open(["https://x/1", "https://x/2"], 0, lambda _u: pix, lambda _u: None)
        qapp.processEvents()
        assert overlay.stage.height() >= size[1] * 0.8
        assert overlay.stage._fit_rect().width() >= (size[0] - 100) * 0.8
    finally:
        overlay.shutdown()
        host.deleteLater()
