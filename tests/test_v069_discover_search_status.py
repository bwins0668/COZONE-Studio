"""Four-source search states and latest-query ownership in the Studio window."""
import pytest

from tests import qt_helpers


@pytest.fixture
def app(request):
    return qt_helpers.qapp(request)


def test_search_pending_and_failed_do_not_claim_zero_results(app, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtWidgets import QLineEdit, QWidget

    from cozone.gui.studio.page_discover import DiscoverHubPage

    page = DiscoverHubPage(SimpleNamespace(toast_requested=SimpleNamespace(emit=lambda *_: None)))
    calls = []
    for key in ("magnet", "netdisk", "music", "ebooks"):
        widget = QWidget(page)
        widget.keyword = QLineEdit(widget)
        page._built[key] = True
        page._widgets[key] = widget

        def search(source=key):
            calls.append(source)
            if source == "netdisk":
                raise RuntimeError("搜索超时")

        widget.start_search = search

    try:
        page.search_all_tabs("示例")
        assert calls == ["magnet", "netdisk", "music", "ebooks"]
        assert "搜索中" in page.seg._buttons["magnet"].text()
        assert "失败" in page.seg._buttons["netdisk"].text()
        assert "(0)" not in page.seg._buttons["netdisk"].text()
        page.ensure_tab("netdisk")
        assert not page.retry_search_btn.isHidden()
        page.retry_search_btn.click()
        assert calls == ["magnet", "netdisk", "music", "ebooks", "netdisk"]
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()
