"""Comprehensive offline regression suite for COZONE v0.86.0 PM Overhaul:
- Clean OmniBar & COZONE-free workspace labels, Ctrl+F search focus, non-blocking network recovery
- CapturePage 2-Column Bento Studio Workbench (no 860px cap, live queue & recent done cards, legacy widgets intact)
- Music real binary artwork engine, Lossless FLAC default migration, anti-spam dedup, inline lyrics, mode toggle, Hi-Res fallback
- CNHiFi auto-browse on logged-in state, real cover rendering, word-boundary English title wrapping
- Live TV default Japan region dropdown, 10 standard categories, expanded regional pools, full-catalog search
- Cinema 20+ VOD sources, 4 dynamic vertical feeds, zero-cyan static audit & AST FnWorker audit
"""
from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from types import SimpleNamespace

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_studio_window(qapp, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    from cozone.core import settings as S
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.check_updates = False
    win = StudioWindow(s)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.resize(1360, 860)
    win.show()
    qapp.processEvents()
    return win


# ---------------------------------------------------------------------------
# 0. Version bump check
# ---------------------------------------------------------------------------

def test_v086_features_remain_in_later_versions() -> None:
    import cozone

    assert tuple(map(int, cozone.__version__.split("."))) >= (0, 86, 0)


# ---------------------------------------------------------------------------
# 1. Clean OmniBar, COZONE-free Workspace Labels, Ctrl+F & Async Net Recovery
# ---------------------------------------------------------------------------

def test_clean_omnibar_workspace_labels_and_ctrl_f(qapp, tmp_path: Path, monkeypatch) -> None:
    from cozone.gui.studio import window as win_mod
    from cozone.gui.studio.omnibar import WorkspaceSwitcherPopover

    # Workspace rail labels must drop redundant "COZONE " prefix
    rail_labels = [item[1] for item in win_mod._WORKSPACE_RAIL_ITEMS]
    assert rail_labels == ["影院", "直播", "音乐", "采集", "电子书"]
    for lbl in rail_labels:
        assert "COZONE" not in lbl

    # Popover module labels must also drop "COZONE " prefix
    if hasattr(WorkspaceSwitcherPopover, "_MODULES"):
        pop_labels = [m[1] for m in WorkspaceSwitcherPopover._MODULES]
        assert all("COZONE" not in x for x in pop_labels)
        assert {"影院", "直播", "音乐", "采集", "电子书"} <= set(pop_labels)

    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        bar = win.omnibar

        # cmd_btn and bridge_btn are instantiated for compatibility but permanently hidden
        assert hasattr(bar, "cmd_btn")
        assert hasattr(bar, "bridge_btn")
        assert bar.cmd_btn.isHidden() is True
        assert bar.bridge_btn.isHidden() is True
        bar.set_compact(False)
        bar.set_bridge_status(18923)
        qapp.processEvents()
        assert bar.cmd_btn.isHidden() is True
        assert bar.bridge_btn.isHidden() is True

        # speed_btn hidden when completely idle, shown when active/queued or paused
        win.host.sched.paused = False
        win.host.sched.tasks.clear()
        bar.refresh_status()
        qapp.processEvents()
        assert bar.speed_btn.isHidden() is True

        win.host.sched.tasks["t1"] = SimpleNamespace(status="running", current_speed=lambda: 1024 * 512)
        bar.refresh_status()
        qapp.processEvents()
        assert bar.speed_btn.isHidden() is False

        win.host.sched.tasks.clear()
        win.host.sched.paused = True
        bar.refresh_status()
        qapp.processEvents()
        assert bar.speed_btn.isHidden() is False

        win.host.sched.paused = False
        bar.refresh_status()
        qapp.processEvents()
        assert bar.speed_btn.isHidden() is True

        # notify_btn hidden when 0 unread, shown when unread > 0
        unread_box = [0]
        monkeypatch.setattr(win.host, "unread_notice_count", lambda: unread_box[0])
        bar.refresh_status()
        qapp.processEvents()
        assert bar.notify_btn.isHidden() is True

        unread_box[0] = 3
        bar.refresh_status()
        qapp.processEvents()
        assert bar.notify_btn.isHidden() is False

        unread_box[0] = 0
        bar.refresh_status()
        qapp.processEvents()
        assert bar.notify_btn.isHidden() is True

        # OmniBar.input hidden in cinema/live/music/ebook and visible in grab
        for ws in ("cinema", "live", "music", "ebook"):
            win.switch_workspace(ws)
            qapp.processEvents()
            assert bar.input.isVisible() is False, f"OmniBar.input should be hidden in {ws}"
            ws_btn_text = bar.ws_btn.text() if hasattr(bar, "ws_btn") else ""
            assert "COZONE" not in ws_btn_text
            if hasattr(bar, "_brand_title"):
                assert "COZONE" not in bar._brand_title.text()

        win.switch_workspace("grab")
        qapp.processEvents()
        assert bar.input.isVisible() is True

        # Ctrl+F (_focus_page_search) focuses search in Cinema, Music, and Ebook
        win.switch_workspace("cinema")
        qapp.processEvents()
        win._focus_page_search()
        qapp.processEvents()
        assert win.page_cinema.search_edit.hasFocus() or qapp.focusWidget() is win.page_cinema.search_edit

        win.switch_workspace("music", target_page="music_discover")
        qapp.processEvents()
        win._focus_page_search()
        qapp.processEvents()
        music_search = getattr(win.page_music, "search_input", None)
        assert music_search is not None
        assert music_search.hasFocus() or qapp.focusWidget() is music_search

        win.switch_workspace("ebook", target_page="ebook_discover")
        qapp.processEvents()
        win._focus_page_search()
        qapp.processEvents()
        ebook_search = getattr(win.page_ebook.discover_sec, "search_edit", None)
        assert ebook_search is not None
        assert ebook_search.hasFocus() or qapp.focusWidget() is ebook_search

        # _check_network_recovery offloads DNS when probe_fn is None, keeps sync path when probe_fn provided
        called_sync = []
        monkeypatch.setattr(win, "_net_recovery_candidates", lambda: ["t1"])
        monkeypatch.setattr(win.host, "retry_tasks", lambda ids: len(ids))
        resumed = win._check_network_recovery(probe_fn=lambda: (called_sync.append(1) or True))
        assert called_sync == [1]
        assert resumed == 1

        src_net = inspect.getsource(win._check_network_recovery)
        assert "FnWorker" in src_net, "_check_network_recovery must offload DNS to FnWorker off GUI thread"
    finally:
        win.shutdown()
        win.close()


# ---------------------------------------------------------------------------
# 2. CapturePage 2-Column Bento Workbench
# ---------------------------------------------------------------------------

def test_capture_page_two_column_bento(qapp, tmp_path: Path, monkeypatch) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        win.switch_workspace("grab", target_page="capture")
        qapp.processEvents()
        page = win.page_capture
        assert page is not None

        # Must preserve all legacy capture widgets & signals
        required_attrs = (
            "link_edit",
            "mode_seg",
            "recog_frame",
            "recog_badge",
            "preadmit_badge",
            "recog_lbl",
            "probe_detail_lbl",
            "pwd_edit",
            "login_btn",
            "yt_sub_btn",
            "pick_files_btn",
            "keep_free_btn",
            "scrape_web_btn",
            "submit_capture",
            "live_queue_card",
            "recent_done_card",
        )
        for attr in required_attrs:
            assert hasattr(page, attr), f"CapturePage missing required attribute: {attr}"

        # No narrow 860px max-width bottleneck on CapturePage or its immediate inner wrapper
        assert page.maximumWidth() > 860
        from PySide6.QtWidgets import QWidget

        narrow_wrappers = [
            w for w in page.findChildren(QWidget)
            if w.maximumWidth() == 860
        ]
        assert not narrow_wrappers, "CapturePage still has 860px max-width bottleneck"

        # 2-column Bento layout: right column cards sit to the right of left console link_edit
        qapp.processEvents()
        left_geo = page.link_edit.mapTo(page, page.link_edit.rect().topLeft())
        right_geo = page.live_queue_card.mapTo(page, page.live_queue_card.rect().topLeft())
        assert right_geo.x() > left_geo.x(), (
            f"Expected 2-column horizontal Bento (live_queue_card x={right_geo.x()} > link_edit x={left_geo.x()})"
        )
    finally:
        win.shutdown()
        win.close()


# ---------------------------------------------------------------------------
# 3. Music Real Covers, Lossless Default Migration, Anti-Spam Dedup & Stage
# ---------------------------------------------------------------------------

def test_music_lossless_default_migration_and_artwork_and_dedup(tmp_path: Path, monkeypatch) -> None:
    import sqlite3
    from cozone.core.music_library_store import MusicLibraryStore
    from cozone.core import music_artwork
    from cozone.core.free_music_hub import FreeMusicTrack, deduplicate_and_rank_tracks, FreeMusicHub

    # 3a. MusicLibraryStore defaults to "lossless" even when legacy DB saved "hires"
    db_path = tmp_path / "music_lib.db"
    store = MusicLibraryStore(db_path=db_path)
    # Simulate v0.85 legacy preference key having "hires"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO music_prefs(key, value, updated_at) VALUES (?, ?, 0)",
            ("preferred_quality", "hires"),
        )
        conn.commit()
    assert store.get_preferred_quality() == "lossless"
    # User explicitly changing quality in v0.86 persists
    store.set_preferred_quality("exhigh")
    assert store.get_preferred_quality() == "exhigh"

    # 3b. music_artwork.fetch_cover_bytes fetches real image bytes & blocks private IPs
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

    class _FakeResp:
        status = 200

        def getheader(self, name: str, default: str = ""):
            if name.lower() == "content-type":
                return "image/png"
            return default

        def read(self, n: int = -1):
            return fake_png

    class _FakeConn:
        def __init__(self, *a, **kw):
            pass

        def request(self, method, path, headers=None):
            self.headers = headers or {}

        def getresponse(self):
            return _FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(
        music_artwork,
        "_pinned_request",
        lambda url, **kw: (200, fake_png, url),
    )
    if hasattr(music_artwork, "clear_cover_cache"):
        music_artwork.clear_cover_cache()

    data = music_artwork.fetch_cover_bytes("https://y.gtimg.cn/music/photo_new/T002R500x500M000test.jpg")
    assert data == fake_png

    # Private / invalid URL must return empty/falsy safely
    monkeypatch.undo()
    assert not music_artwork.fetch_cover_bytes("http://127.0.0.1/secret.png")

    # 3c. FreeMusicHub anti-spam dedup filters 循环/翻唱/车载 spam & enforces unique chart titles
    raw_tracks = [
        FreeMusicTrack(
            track_id="qq:1", source="qq", rid="1", title="大鱼 (循环四遍)", artist="某主播",
            album="车载试音音响", duration_s=240, cover_url="",
        ),
        FreeMusicTrack(
            track_id="qq:2", source="qq", rid="2", title="大鱼 (翻唱)", artist="路人翻唱",
            album="翻唱合集", duration_s=240, cover_url="",
        ),
        FreeMusicTrack(
            track_id="qq:3", source="qq", rid="3", title="大鱼", artist="周深",
            album="大鱼海棠", duration_s=313, cover_url="https://y.gtimg.cn/a.jpg",
        ),
        FreeMusicTrack(
            track_id="wy:4", source="wy", rid="4", title="大鱼 (Live)", artist="周深",
            album="演唱会", duration_s=320, cover_url="https://p1.music.126.net/a.jpg",
        ),
        FreeMusicTrack(
            track_id="qq:5", source="qq", rid="5", title="渡口", artist="蔡琴",
            album="民歌蔡琴", duration_s=182, cover_url="https://y.gtimg.cn/b.jpg",
        ),
    ]
    chart_clean = deduplicate_and_rank_tracks(raw_tracks, strict_unique_title=True)
    titles = [t.title for t in chart_clean]
    assert len(chart_clean) == 2
    assert any(t.artist == "周深" and t.title == "大鱼" for t in chart_clean)
    assert any(t.artist == "蔡琴" and t.title == "渡口" for t in chart_clean)
    assert all("循环" not in t and "翻唱" not in t and "车载" not in t for t in titles)

    # Curated podcasts method exists and returns playable RSS cards
    hub = FreeMusicHub()
    podcasts = hub.featured_podcasts()
    assert len(podcasts) >= 6


def test_music_hub_page_inline_lyrics_mode_and_hires_fallback(qapp, tmp_path: Path, monkeypatch) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        win.switch_workspace("music", target_page="music_discover")
        qapp.processEvents()
        page = win.page_music
        assert page is not None

        # Default preferred quality is lossless
        assert page._library_store.get_preferred_quality() == "lossless"
        if hasattr(page, "quality_combo"):
            assert page.quality_combo.currentData() == "lossless"

        # Inline lyric label & playback mode toggle on bottom bar
        assert hasattr(page, "bar_lyric_lbl")
        assert hasattr(page, "mode_btn")

        # Mode toggle cycles through loop -> one -> shuffle -> loop
        seen_modes = []
        for _ in range(3):
            mode_before = getattr(page, "_play_mode", None)
            if mode_before is not None:
                seen_modes.append(mode_before)
            page.mode_btn.click()
            qapp.processEvents()
        assert len(set(seen_modes)) >= 2

        # Independent worker slots / methods for cover, lyrics, stream
        page_src = inspect.getsource(type(page))
        assert "music_artwork" in page_src or "fetch_cover_bytes" in page_src
        assert "bar_lyric_lbl" in page_src

        # Hi-Res error auto-fallback to lossless in _on_player_error
        err_src = inspect.getsource(page._on_player_error)
        assert "lossless" in err_src
    finally:
        win.shutdown()
        win.close()


# ---------------------------------------------------------------------------
# 4. CNHiFi Auto-Browse & Word-Boundary Wrapping
# ---------------------------------------------------------------------------

def test_cnhifi_auto_browse_and_word_wrap(qapp, tmp_path: Path, monkeypatch) -> None:
    from cozone.gui.studio.page_cnhifi import CnHifiStandalonePage

    browse_calls: list[str] = []

    fake_acc = SimpleNamespace(
        logged_in=True,
        cooldown_remaining=0.0,
        account_label="138****8888",
        vip_level="VIP",
        status_summary=lambda: "已登录 · VIP",
        quota_summary=lambda: "今日可用",
    )
    fake_host = SimpleNamespace(
        s=SimpleNamespace(proxy_for=lambda _n: "", out_dir=str(tmp_path)),
        cnhifi_account=fake_acc,
    )

    monkeypatch.setattr(
        "cozone.core.cnhifi_account.active_account",
        lambda: fake_acc,
    )
    page = CnHifiStandalonePage(fake_host)
    try:
        page._live_loaded = False
        page._live_loading = False
        monkeypatch.setattr(
            page,
            "_browse_live_async",
            lambda cat="", *a, **kw: browse_calls.append(str(cat)),
        )
        page.refresh_account_state()
        qapp.processEvents()
        assert len(browse_calls) >= 1, "CnHifiStandalonePage should auto-trigger live browse when logged_in=True"

        # Delegate must use word-boundary wrapping (no mid-word English splitting)
        from PySide6.QtGui import QFont
        from cozone.gui.studio.page_cnhifi import _wrap_two_lines

        wrap_src = inspect.getsource(_wrap_two_lines)
        assert "WrapAtWordBoundaryOrAnywhere" in wrap_src
        f = QFont()
        f.setPointSizeF(9.2)
        l1, l2 = _wrap_two_lines("Original Motion Picture Soundtrack Studio", f, 150.0)
        assert l1 and l2
        for word in ("Original", "Motion", "Picture"):
            assert not (l1.endswith(word[:-1]) and l2.startswith(word[-1:])), f"Mid-word split: {l1!r} / {l2!r}"

        # Cover fetching uses music_artwork (not 0-byte fetch_document)
        page_src = inspect.getsource(CnHifiStandalonePage)
        assert "fetch_cover_bytes" in page_src or "music_artwork" in page_src
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 5. Live TV Default Japan, Region Dropdown, 10 Categories & Expanded Pools
# ---------------------------------------------------------------------------

def test_live_tv_default_japan_dropdown_categories_and_pools(qapp, tmp_path: Path, monkeypatch) -> None:
    from cozone.core.live_catalog import (
        MAINLAND_VERIFIED_CHANNELS,
        REGIONAL_VERIFIED_CHANNELS,
        STANDARD_LIVE_CATEGORIES,
        normalize_live_category,
    )
    from cozone.gui.studio.page_live import LiveHubPage

    # 5a. Standard categories & normalization
    assert len(STANDARD_LIVE_CATEGORIES) >= 10
    assert normalize_live_category("News;Japan") == "新闻资讯"
    assert normalize_live_category("Sports") == "体育赛事"
    assert normalize_live_category("Kids & Animation") == "动漫少儿"
    assert normalize_live_category("Documentary") == "纪录科教"
    assert normalize_live_category("Undefined", "NHK NEWS 24") == "新闻资讯"

    # 5b. Expanded regional verified pools across jp/tw/hk/kr/us/gb
    for key, min_count in (("jp", 20), ("tw", 20), ("hk", 15), ("kr", 15), ("us", 15), ("gb", 12)):
        pool = REGIONAL_VERIFIED_CHANNELS.get(key, ())
        assert len(pool) >= min_count, f"REGIONAL_VERIFIED_CHANNELS['{key}'] has {len(pool)} < {min_count}"

    # 5c. LiveHubPage hides _region_bar and defaults source_region_combo to "jp"
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    fake_host = SimpleNamespace(
        s=SimpleNamespace(proxy_for=lambda _n: "", out_dir=str(tmp_path), live_proxy_enabled=False),
        cinema_proxy=None,
    )
    page = LiveHubPage(fake_host, auto_probe=False)
    try:
        assert page._region_bar.isHidden() is True
        assert hasattr(page, "source_region_combo")
        assert page.source_region_combo.currentData() == "jp"
        assert "日本" in page.source_region_combo.currentText()

        # search_all_catalogs hits MAINLAND_VERIFIED_CHANNELS & REGIONAL_VERIFIED_CHANNELS
        mainland_sample = MAINLAND_VERIFIED_CHANNELS[0]
        regional_sample = REGIONAL_VERIFIED_CHANNELS["jp"][0]
        src_search = inspect.getsource(page.search_all_catalogs)
        assert "MAINLAND_VERIFIED_CHANNELS" in src_search
        assert "REGIONAL_VERIFIED_CHANNELS" in src_search

        # Verify actual search_all_catalogs returns matches from both pools
        if hasattr(page, "_search_all_catalogs_channels"):
            res_ml = page._search_all_catalogs_channels(mainland_sample.name[:2])
            res_jp = page._search_all_catalogs_channels(regional_sample.name[:3])
            assert res_ml and res_jp
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 6. Cinema 20+ Sources, 4 Dynamic Verticals, Zero-Cyan & AST FnWorker Audit
# ---------------------------------------------------------------------------

def test_cinema_20_sources_and_4_dynamic_verticals() -> None:
    from cozone.core.cinema_sources import default_cinema_sources
    from cozone.core import cinema_curated

    sources = default_cinema_sources()
    assert len(sources) >= 20, f"Expected >= 20 cinema sources, got {len(sources)}"

    # Check 4 verticals support dynamic loading (not purely static offline seeds)
    curated_src = inspect.getsource(cinema_curated)
    for vertical in ("documentary", "variety", "sports", "short_drama"):
        assert vertical in curated_src, f"Vertical '{vertical}' missing in cinema_curated.py"
    # Dynamic pagination / Rexxar or MacCMS vertical fetching present
    assert "page" in curated_src and ("rexxar" in curated_src.lower() or "provide/vod" in curated_src.lower())


def test_zero_cyan_and_ast_fnworker_audit() -> None:
    # 6a. Zero cyan hexes or rgba(34, 211, 238 across all cozone/gui/studio/*.py
    studio_dir = REPO_ROOT / "cozone" / "gui" / "studio"
    forbidden_re = re.compile(
        r"(#22d3ee|#67e8f9|#06b6d4|#0891b2|#102429|#38bdf8|rgba\s*\(\s*34\s*,\s*211\s*,\s*238)",
        re.IGNORECASE,
    )
    cyan_hits: list[str] = []
    for py_file in sorted(studio_dir.glob("*.py")):
        text = py_file.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            m = forbidden_re.search(line)
            if m:
                cyan_hits.append(f"{py_file.name}:{lineno}: {m.group(0)}")
    assert not cyan_hits, "Forbidden cyan colors found in studio UI:\n" + "\n".join(cyan_hits)

    # 6b. AST audit across cozone/**/*.py for FnWorker .finished_ok/.failed bugs
    pkg_dir = REPO_ROOT / "cozone"
    bad_attrs: list[str] = []
    for py_file in sorted(pkg_dir.rglob("*.py")):
        src = py_file.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(src, filename=str(py_file))
        except SyntaxError as exc:
            pytest.fail(f"SyntaxError in {py_file}: {exc}")

        fnworker_vars: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                func = node.value.func
                fname = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
                if fname == "FnWorker":
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            fnworker_vars.add(target.id)
                        elif isinstance(target, ast.Attribute):
                            fnworker_vars.add(target.attr)

        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ("finished_ok", "failed"):
                owner = ""
                if isinstance(node.value, ast.Name):
                    owner = node.value.id
                elif isinstance(node.value, ast.Attribute):
                    owner = node.value.attr
                if owner in fnworker_vars:
                    bad_attrs.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: {owner}.{node.attr}")
            if isinstance(node, ast.Name) and node.id == "CinemaStreamProxy":
                bad_attrs.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: CinemaStreamProxy")

    assert not bad_attrs, "AST contract violations found:\n" + "\n".join(bad_attrs)
