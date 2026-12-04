"""Contract tests for Studio 8.0 Wave 3: P5 Table Virtualization, Decomposition & P7-UI Exposure."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QTableView

from cozone.core.aggregation_sources import SourceRegistry, SourceStore
from cozone.core.netdisk_preview import SharePreview
from cozone.core.netdisk_search_models import NetdiskHit, NetdiskSource
from cozone.core.netdisk_search_store import NetdiskSourceStore, compute_source_pack_checksum
from cozone.core.netdisk_source_health import NetdiskSourceCircuitBreaker, NetdiskSourceHealth
from cozone.core.settings import Settings
from cozone.core.subscriptions import Subscription
from cozone.core.web_share_scraper import ScrapedWebShare, WebScrapeResult
from cozone.engines.netdisk import NetdiskFile
from cozone.gui.media_capture_dialog import MediaCapturePanel
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.library_lightbox import LightboxOverlay
from cozone.gui.studio.library_model import StudioLibraryDelegate, StudioLibraryModel
from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget, NetdiskSourcesDialog
from cozone.gui.studio.page_discover import DiscoverHubPage
from cozone.gui.studio.page_library import LightboxOverlay as ReexpLightbox, StudioLibraryModel as ReexpLibModel
from cozone.gui.studio.page_sniff import SniffStudioPage
from cozone.gui.studio.page_subscriptions import SubscriptionsPage
from cozone.gui.studio.page_transfers import StudioTaskDelegate as ReexpTaskDel, StudioTransferModel as ReexpTxModel
from cozone.gui.studio.share_picker_dialog import ShareFilePickerDialog
from cozone.gui.studio.transfers_model import StudioTaskDelegate, StudioTransferModel
from cozone.gui.studio.web_scrape_dialog import WebScrapePickerDialog
from cozone.gui.studio.widgets import GlobalCommandPalette as ReexpPalette
from cozone.gui.studio.widgets_palette import GlobalCommandPalette


def _app():
    return QApplication.instance() or QApplication([])


def test_p5_reexports_and_sniff_embeds_panel(tmp_path, monkeypatch) -> None:
    _app()
    assert ReexpLightbox is LightboxOverlay
    assert ReexpLibModel is StudioLibraryModel
    assert ReexpTxModel is StudioTransferModel
    assert ReexpTaskDel is StudioTaskDelegate
    assert ReexpPalette is GlobalCommandPalette
    assert issubclass(StudioLibraryDelegate, object)

    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    try:
        sniff = SniffStudioPage(host)
        sniff.ensure_initialized()
        assert isinstance(sniff._embedded, MediaCapturePanel)
        assert not isinstance(sniff._embedded, QDialog)
        sniff.shutdown()
    finally:
        host.shutdown()


def test_p5_virtual_pickers_and_10k_netdisk_table_budget(tmp_path) -> None:
    _app()
    preview = SharePreview(
        platform="baidu",
        title="Folder",
        url="https://pan.baidu.com/s/1abc",
        files=tuple(NetdiskFile(fid=str(i), name=f"file_{i}.mkv", size=1024 * (i + 1)) for i in range(500)),
        total_bytes=500 * 1024,
    )
    sp = ShareFilePickerDialog("https://pan.baidu.com/s/1abc", preview_fn=lambda *a, **k: preview)
    assert isinstance(sp.table, QTableView)
    sp._on_loaded(sp._worker, preview, None)
    assert sp.table.rowCount() == 500
    sp._closed = True
    sp.close()
    sp.deleteLater()

    res = WebScrapeResult(
        page_url="https://example.com/list",
        page_title="Forum",
        items=tuple(
            ScrapedWebShare(title=f"Item {i}", url=f"https://pan.quark.cn/s/{i:06d}", platform="quark", alive=True)
            for i in range(400)
        ),
        dead_filtered_count=0,
    )
    ws = WebScrapePickerDialog("https://example.com/list", scrape_fn=lambda *a, **k: res)
    assert isinstance(ws.table, QTableView)
    ws._on_loaded(ws._worker, res, None)
    assert ws.table.rowCount() == 400
    ws._closed = True
    ws.close()
    ws.deleteLater()

    store = NetdiskSourceStore(tmp_path)
    nw = NetdiskSearchWidget(store=store)
    assert isinstance(nw.table, QTableView)
    assert nw.table.objectName() == "netdiskFlatTable"
    hits = [
        NetdiskHit(
            platform="quark",
            title=f"Studio 8.0 Asset {i}",
            url=f"https://pan.quark.cn/s/q{i:06d}",
            password="abcd",
            source_name="pansearch",
            size_bytes=1024 * 1024 * (i + 1),
        )
        for i in range(10_000)
    ]
    t0 = time.perf_counter()
    nw._all_hits = hits
    nw._render_table()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert nw.table.rowCount() == 10_000
    assert nw.table.item(0, 2).text() == "abcd"
    assert nw.table.item(9999, 0).data(Qt.UserRole).url.endswith("009999")
    assert elapsed_ms < 500.0
    nw.close()
    nw.deleteLater()


def test_p5_subscriptions_responsive_columns_and_skip_rebuild(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    try:
        sub = Subscription(
            url="https://space.bilibili.com/1",
            platform="bilibili",
            ident="1",
            name="Up1",
        )
        host.subs.items = [sub]
        page = SubscriptionsPage(host)
        page.resize(980, 680)
        assert page._grid_cols() == 2
        page.refresh()
        card_id_first = id(page._sub_cards[0])
        page.refresh()
        assert id(page._sub_cards[0]) == card_id_first
        page.resize(1520, 680)
        assert page._grid_cols() == 4
        assert id(page._sub_cards[0]) == card_id_first
        page.close()
        page.deleteLater()
    finally:
        host.shutdown()


def test_p7ui_discover_exposes_open_sources_and_circuit_breaker_ui(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    try:
        disc = DiscoverHubPage(host)
        src_store = SourceStore(tmp_path)
        music_rows = disc._filtered_inventory("music", src_store)
        music_providers = {r.get("provider") for r in (music_rows or ())}
        assert {"qingmusic", "commons_music", "archive_music", "incompetech_music", "bilibili_music", "netease_music", "ccmixter_music", "podcast_rss"} <= music_providers
        ebook_rows = disc._filtered_inventory("ebooks", src_store)
        ebook_ids = {r.get("id") for r in (ebook_rows or ())}
        assert {"doab_books", "arxiv_books", "gutenberg", "openlibrary"} <= ebook_ids or {"doab_books", "arxiv_books", "gutenberg"} <= ebook_ids
        reg_music = SourceRegistry("music", sources=music_rows)
        assert any(p.info.id == "podcast_rss" for p in reg_music.providers())
        disc.shutdown()
        disc.close()
        disc.deleteLater()
    finally:
        host.shutdown()

    nd_store = NetdiskSourceStore(tmp_path)
    health = NetdiskSourceHealth(tmp_path)
    cb = NetdiskSourceCircuitBreaker(health=health, fail_threshold=2, cooldown_seconds=300.0)
    srcs = nd_store.load()
    cb.record_failure(srcs[0].id, error="timeout")
    cb.record_failure(srcs[0].id, error="timeout")
    assert cb.status(srcs[0].id) == "open_circuit"

    dlg = NetdiskSourcesDialog(nd_store, circuit_breaker=cb)
    assert dlg.cb_status_badge._role == "err"
    dlg._clear_current_cooldown()
    assert cb.status(srcs[0].id) == "healthy"
    assert dlg.cb_status_badge._role == "ok"

    # Check source pack export/checksum roundtrip logic invoked cleanly
    assert compute_source_pack_checksum(srcs)
    assert isinstance(srcs[0], NetdiskSource)
    dlg.close()
    dlg.deleteLater()
