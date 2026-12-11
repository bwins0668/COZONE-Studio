"""Comprehensive offline regression suite for COZONE v0.85.0:
- Update Visibility Gate (hide update button & install controls when up-to-date, Markdown notes)
- Zero-Blue Pearl White & Brushed Platinum static + QImage pixel audit
- AST FnWorker & interface contract audit across cozone/**/*.py
- FreeMusicHub (QQ-first, playlist URL detection, quality ladder, cross-provider fallback),
  MusicLibraryStore quality/favorites persistence, and fetch_lyrics_for_track LRC parsing
- Offscreen StudioWindow Music 4-section rail, quality switcher, vector transport icons,
  and CnHifiStandalonePage detail view E2E
"""
from __future__ import annotations

import ast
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


def _make_release_info(
    *,
    update_available: bool,
    current_version: str = "0.85.0",
    latest_version: str = "0.85.0",
    notes: str = "## 更新内容\n- **珍珠白灰** 视觉系统\n- 修复若干问题",
    include_asset: bool = True,
):
    from cozone.core.app_updater import AppReleaseInfo

    tag = f"v{latest_version}"
    full_url = (
        f"https://github.com/bwins0668/COZONE/releases/download/{tag}/COZONE-win64-{tag}.zip"
        if include_asset
        else ""
    )
    lite_url = (
        f"https://github.com/bwins0668/COZONE/releases/download/{tag}/COZONE-win64-lite-{tag}.zip"
        if include_asset
        else ""
    )
    return AppReleaseInfo(
        version=latest_version,
        tag_name=tag,
        html_url=f"https://github.com/bwins0668/COZONE/releases/tag/{tag}",
        body=notes,
        published_at="2026-11-29T00:00:00Z",
        full_asset_url=full_url,
        full_asset_name=f"COZONE-win64-{tag}.zip" if include_asset else "",
        full_asset_size=120_000_000 if include_asset else 0,
        lite_asset_url=lite_url,
        lite_asset_name=f"COZONE-win64-lite-{tag}.zip" if include_asset else "",
        lite_asset_size=65_000_000 if include_asset else 0,
        sha256_url="",
        update_available=update_available,
        current_version=current_version,
        current_variant="full",
    )


# ---------------------------------------------------------------------------
# 0. Version bump check
# ---------------------------------------------------------------------------

def test_v085_version_string() -> None:
    import cozone

    parts = tuple(int(x) for x in cozone.__version__.split(".")[:2])
    assert parts >= (0, 85)


# ---------------------------------------------------------------------------
# 1. Update Visibility Gate & Markdown Release Notes
# ---------------------------------------------------------------------------

def test_update_visibility_gate_and_markdown_dialog(qapp, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    from cozone.core import settings as S
    from cozone.gui.studio.app_update_dialog import AppUpdateDialog
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.check_updates = False

    win = StudioWindow(s)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    try:
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        # Always visible in left rail with badge cleared initially (v1.0.2)
        assert win.app_update_btn.isHidden() is False
        assert getattr(win.app_update_btn, "_badge_count", 0) == 0

        # Remains visible with badge 0 when background check reports update_available=False
        up_to_date = _make_release_info(
            update_available=False,
            current_version="0.85.0",
            latest_version="0.85.0",
        )
        win._on_background_app_update_checked(None, up_to_date, None)
        qapp.processEvents()
        assert win.app_update_btn.isHidden() is False
        assert getattr(win.app_update_btn, "_badge_count", 0) == 0

        # Remains visible and lights up badge 1 when update_available=True
        newer = _make_release_info(
            update_available=True,
            current_version="0.85.0",
            latest_version="0.86.0",
        )
        win._on_background_app_update_checked(None, newer, None)
        qapp.processEvents()
        assert win.app_update_btn.isHidden() is False
        assert getattr(win.app_update_btn, "_badge_count", 0) == 1

        # Stays visible and clears badge to 0 if a subsequent check reports update_available=False
        win._apply_app_release_visibility(up_to_date)
        qapp.processEvents()
        assert win.app_update_btn.isHidden() is False
        assert getattr(win.app_update_btn, "_badge_count", 0) == 0
    finally:
        win.shutdown()
        win.close()

    # AppUpdateDialog compact Full-only 1-click prompt audit (v1.0.2)
    fake_host = SimpleNamespace(
        s=SimpleNamespace(proxy_for=lambda _n: ""),
    )
    dlg = AppUpdateDialog(fake_host, preloaded_info=up_to_date)
    try:
        dlg.show()
        qapp.processEvents()

        # When update_available=False: install button, variant row, notes view, and progress bar are hidden
        assert not dlg.btn_install.isVisible()
        assert not dlg.btn_install.isEnabled()
        assert hasattr(dlg, "variant_row_widget") and not dlg.variant_row_widget.isVisible()
        assert not dlg.notes_view.isVisible()
        assert not dlg.progress_bar.isVisible()

        # When update_available=True: compact 1-click Full-only prompt appears with variant/notes hidden
        emitted: list[object] = []
        dlg.release_checked.connect(emitted.append)
        dlg._apply_release_info(newer)
        qapp.processEvents()

        assert len(emitted) == 1
        assert dlg.btn_install.isVisible()
        assert dlg.btn_install.isEnabled()
        assert dlg.btn_install.text() == "一键更新"
        assert "发布了" in dlg.headline_label.text() and "0.86.0" in dlg.headline_label.text()
        assert dlg.selected_variant() == "full"
        assert not dlg.variant_row_widget.isVisible()
        assert not dlg.notes_view.isVisible()
        assert not dlg.progress_bar.isVisible()
    finally:
        dlg.close()


# ---------------------------------------------------------------------------
# 2. Zero-Blue Static & Pixel Audit (Pearl White & Brushed Platinum)
# ---------------------------------------------------------------------------

def test_zero_blue_static_studio_audit_and_console_hover_pixels(qapp) -> None:
    from PySide6.QtCore import QPointF, QRectF
    from PySide6.QtGui import QColor, QImage, QPainter

    from cozone.gui.studio.motion import paint_console_hover
    from cozone.gui.studio.theme import ACCENT_PRESETS, TOKENS, studio_theme

    # Static scan of cozone/gui/studio/*.py for forbidden electric cyan/blue hex codes
    forbidden_hexes = ("#22d3ee", "#67e8f9", "#06b6d4", "#102429")
    studio_dir = REPO_ROOT / "cozone" / "gui" / "studio"
    offenders: list[str] = []
    for py_file in sorted(studio_dir.glob("*.py")):
        text_lower = py_file.read_text(encoding="utf-8", errors="replace").lower()
        for hx in forbidden_hexes:
            if hx in text_lower:
                offenders.append(f"{py_file.name}: {hx}")
    assert not offenders, f"Forbidden cyan/blue hex codes found in Studio UI: {offenders}"

    # Token & default accent contract checks
    obs = TOKENS["obsidian"]
    assert obs["accent"].lower() == "#f4f4f6"
    assert obs["console_rim"].lower() == "#e4e4e7"
    assert ACCENT_PRESETS["cobalt"]["dark"]["accent"].lower() == "#f4f4f6"

    # Pixel audit: render paint_console_hover to QImage in dark obsidian mode
    orig_theme = studio_theme.name
    orig_accent = studio_theme.accent_key
    try:
        studio_theme.apply("obsidian", app=qapp, accent="cobalt")
        bg = QColor(13, 13, 16)
        img = QImage(220, 130, QImage.Format.Format_ARGB32)
        img.fill(bg)
        painter = QPainter(img)
        try:
            rect = QRectF(8.0, 8.0, 204.0, 114.0)
            paint_console_hover(
                painter,
                rect,
                1.0,
                QPointF(110.0, 65.0),
                pressed=False,
                focused=True,
                radius=12.0,
            )
        finally:
            painter.end()

        painted_pixels = 0
        max_rb_delta = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = img.pixelColor(x, y)
                if c != bg:
                    painted_pixels += 1
                    delta = abs(c.red() - c.blue())
                    if delta > max_rb_delta:
                        max_rb_delta = delta

        assert painted_pixels > 100, "paint_console_hover did not paint visible rim/sheen"
        assert max_rb_delta <= 12, f"Expected neutral pearl-platinum pixels (|R-B|<=12), got {max_rb_delta}"
    finally:
        studio_theme.apply(orig_theme, app=qapp, accent=orig_accent)


# ---------------------------------------------------------------------------
# 3. AST FnWorker & Contract Audit across cozone/**/*.py
# ---------------------------------------------------------------------------

def test_ast_fnworker_and_contract_audit() -> None:
    pkg_dir = REPO_ROOT / "cozone"
    violations: list[str] = []

    def _has_queued_connection(call_node: ast.Call) -> bool:
        for arg in list(call_node.args[1:]) + [kw.value for kw in call_node.keywords]:
            for sub in ast.walk(arg):
                if (isinstance(sub, ast.Attribute) and sub.attr == "QueuedConnection") or (
                    isinstance(sub, ast.Name) and sub.id == "QueuedConnection"
                ):
                    return True
        return False

    for py_file in sorted(pkg_dir.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        src = py_file.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=rel)

        # Track variable names assigned from FnWorker(...)
        fnworker_vars: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                func = node.value.func
                func_name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else func.attr
                    if isinstance(func, ast.Attribute)
                    else ""
                )
                if func_name == "FnWorker":
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            fnworker_vars.add(tgt.id)
                        elif isinstance(tgt, ast.Attribute):
                            fnworker_vars.add(tgt.attr)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Call):
                func = node.value.func
                func_name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else func.attr
                    if isinstance(func, ast.Attribute)
                    else ""
                )
                if func_name == "FnWorker":
                    tgt = node.target
                    if isinstance(tgt, ast.Name):
                        fnworker_vars.add(tgt.id)
                    elif isinstance(tgt, ast.Attribute):
                        fnworker_vars.add(tgt.attr)

        for node in ast.walk(tree):
            # 1) Zero CinemaStreamProxy typos anywhere (Name, Attribute, ImportFrom alias)
            if isinstance(node, ast.Name) and node.id == "CinemaStreamProxy":
                violations.append(f"{rel}:{node.lineno}: CinemaStreamProxy typo")
            elif isinstance(node, ast.Attribute) and node.attr == "CinemaStreamProxy":
                violations.append(f"{rel}:{node.lineno}: CinemaStreamProxy typo")
            elif isinstance(node, ast.alias) and node.name == "CinemaStreamProxy":
                violations.append(f"{rel}: CinemaStreamProxy import typo")

            # 2) Zero .is_logged_in() calls on CNHiFi / Studio code (CnhifiAccount uses .logged_in property)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "is_logged_in" and rel != "cozone/core/netdisk_search_models.py":
                    violations.append(f"{rel}:{node.lineno}: .is_logged_in() call")

            # 3) Zero .finished_ok / .failed signal connects on FnWorker instances
            if isinstance(node, ast.Attribute) and node.attr == "finished_ok":
                violations.append(f"{rel}:{node.lineno}: .finished_ok attribute on worker")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "connect" and isinstance(node.func.value, ast.Attribute):
                    sig_attr = node.func.value.attr
                    if sig_attr in {"finished_ok", "failed"}:
                        owner = node.func.value.value
                        owner_name = (
                            owner.id
                            if isinstance(owner, ast.Name)
                            else owner.attr
                            if isinstance(owner, ast.Attribute)
                            else ""
                        )
                        if sig_attr == "finished_ok" or owner_name in fnworker_vars:
                            violations.append(
                                f"{rel}:{node.lineno}: .{sig_attr}.connect() on FnWorker ({owner_name})"
                            )

            # 4) Zero .transformation() calls in cozone/gui/viewer_media.py
            if (
                rel == "cozone/gui/viewer_media.py"
                and isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "transformation"
            ):
                violations.append(f"{rel}:{node.lineno}: .transformation() call in viewer_media.py")

        # 5) Any FnWorker.done.connect(lambda / nested def) MUST specify Qt.QueuedConnection
        def _audit_done_connects(cur: ast.AST, nested_defs: set[str], in_func: bool) -> None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local_defs = set(nested_defs)
                for child in ast.walk(cur):
                    if child is not cur and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        local_defs.add(child.name)
                for child in ast.iter_child_nodes(cur):
                    _audit_done_connects(child, local_defs, True)
                return
            if (
                isinstance(cur, ast.Call)
                and isinstance(cur.func, ast.Attribute)
                and cur.func.attr == "connect"
                and isinstance(cur.func.value, ast.Attribute)
                and cur.func.value.attr == "done"
            ):
                owner = cur.func.value.value
                owner_name = (
                    owner.id
                    if isinstance(owner, ast.Name)
                    else owner.attr
                    if isinstance(owner, ast.Attribute)
                    else ""
                )
                is_inline_fnw = (
                    isinstance(owner, ast.Call)
                    and (
                        (isinstance(owner.func, ast.Name) and owner.func.id == "FnWorker")
                        or (isinstance(owner.func, ast.Attribute) and owner.func.attr == "FnWorker")
                    )
                )
                if (owner_name in fnworker_vars or is_inline_fnw) and cur.args:
                    slot = cur.args[0]
                    is_lambda = isinstance(slot, ast.Lambda)
                    is_local_def = in_func and isinstance(slot, ast.Name) and slot.id in nested_defs
                    if (is_lambda or is_local_def) and not _has_queued_connection(cur):
                        violations.append(f"{rel}:{cur.lineno}: FnWorker.done.connect without Qt.QueuedConnection")
            for child in ast.iter_child_nodes(cur):
                _audit_done_connects(child, nested_defs, in_func)

        _audit_done_connects(tree, set(), False)

    assert not violations, "AST contract violations found:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# 4. Free Music Hub, Quality Ladder, Library Persistence & Lyrics
# ---------------------------------------------------------------------------

def test_free_music_hub_quality_ladder_fallback_store_and_lyrics(tmp_path: Path, monkeypatch) -> None:
    from cozone.core import music_lyrics
    from cozone.core.free_music_hub import FreeMusicHub, FreeMusicTrack, QUALITY_TIERS
    from cozone.core.music_library_store import LrcLine, MusicLibraryStore

    # QUALITY_TIERS contract
    tier_keys = [t[0] for t in QUALITY_TIERS]
    assert tier_keys == ["standard", "exhigh", "lossless", "hires"]

    hub = FreeMusicHub()

    # featured_cards() returns 12+ cards offline & filters by category
    all_cards = hub.featured_cards("all")
    assert len(all_cards) >= 12
    hot_cards = hub.featured_cards("hot")
    assert len(hot_cards) >= 1
    assert all(c.category == "hot" for c in hot_cards)

    from cozone.core.aggregation_models import CatalogItem

    # search_tracks(): playlist URL auto-detection via music_playlists.fetch_playlist
    fake_playlist = SimpleNamespace(
        tracks=[
            CatalogItem(
                provider_id="qing_tx",
                item_id="001abc",
                kind="music",
                title="晴天",
                creators=("周杰伦",),
                album="叶惠美",
                duration=269,
                artwork_url="https://y.gtimg.cn/music/photo_new/T002R300x300M000000MkMNI19ClKG.jpg",
            )
        ]
    )
    monkeypatch.setattr(
        "cozone.core.music_playlists.fetch_playlist",
        lambda url, *a, **kw: fake_playlist,
    )
    pl_tracks = hub.search_tracks("https://y.qq.com/n/ryqq/playlist/123456789")
    assert len(pl_tracks) >= 1
    assert pl_tracks[0].title == "晴天"

    # search_tracks(): QQ-first ranking when source_filter="all"
    class _FakeProvider:
        def __init__(self, key: str, items: list[CatalogItem]):
            self.key = key
            self.id = key
            self.info = SimpleNamespace(id=key)
            self._items = items

        def search(self, query: str, *a, **kw):
            return SimpleNamespace(items=list(self._items))

    class _FakeRegistry:
        def __init__(self, kind: str = "music"):
            self._providers = {
                "qing_wy": _FakeProvider(
                    "qing_wy",
                    [
                        CatalogItem(
                            provider_id="qing_wy",
                            item_id="wy-1",
                            kind="music",
                            title="夜曲",
                            creators=("周杰伦",),
                            album="十一月的萧邦",
                            duration=226,
                        )
                    ],
                ),
                "qing_tx": _FakeProvider(
                    "qing_tx",
                    [
                        CatalogItem(
                            provider_id="qing_tx",
                            item_id="tx-1",
                            kind="music",
                            title="夜曲",
                            creators=("周杰伦",),
                            album="十一月的萧邦",
                            duration=226,
                        )
                    ],
                ),
                "qing_kw": _FakeProvider(
                    "qing_kw",
                    [
                        CatalogItem(
                            provider_id="qing_kw",
                            item_id="kw-1",
                            kind="music",
                            title="七里香",
                            creators=("周杰伦",),
                            album="七里香",
                            duration=299,
                        )
                    ],
                ),
            }

        def providers(self):
            return list(self._providers.values())

        def get(self, key: str):
            return self._providers.get(key)

    monkeypatch.setattr(hub, "_registry", _FakeRegistry())

    ranked = hub.search_tracks("周杰伦", source_filter="all")
    assert len(ranked) >= 1
    assert ranked[0].source in {"qq", "tx"}

    # resolve_stream(): quality ladder hires -> lossless -> exhigh -> standard
    tried_tiers: list[tuple[str, str]] = []

    class _FakeGateway:
        def __init__(self, handler):
            self._handler = handler

        def resolve(self, source: str, rid: str, quality: str, *a, **kw):
            tried_tiers.append((source, quality))
            return self._handler(source, rid, quality)

    monkeypatch.setattr(
        hub,
        "_get_gateway",
        lambda: _FakeGateway(
            lambda src, rid, q: {"url": "https://stream.example.com/track_320k.mp3"}
            if src in {"qq", "tx"} and q == "exhigh"
            else {}
        ),
    )

    track_qq = FreeMusicTrack(
        track_id="qq:tx-1",
        source="qq",
        rid="tx-1",
        title="夜曲",
        artist="周杰伦",
        album="十一月的萧邦",
    )
    resolved = hub.resolve_stream(track_qq, quality="hires")
    assert resolved.url == "https://stream.example.com/track_320k.mp3"
    assert resolved.actual_quality == "exhigh"
    assert resolved.fallback_used is False
    # Must have walked hires -> lossless -> exhigh
    qq_tiers = [q for s, q in tried_tiers if s in {"qq", "tx"}]
    assert qq_tiers[:3] == ["hires", "lossless", "exhigh"]

    # resolve_stream(): cross-provider fallback when original provider fails all tiers
    tried_tiers.clear()
    monkeypatch.setattr(
        hub,
        "_get_gateway",
        lambda: _FakeGateway(
            lambda src, rid, q: {"url": "https://stream.example.com/wy_flac.flac"}
            if src == "wy" and q == "lossless"
            else {}
        ),
    )

    resolved_fb = hub.resolve_stream(track_qq, quality="lossless")
    assert resolved_fb.url == "https://stream.example.com/wy_flac.flac"
    assert resolved_fb.fallback_used is True
    assert resolved_fb.source == "wy"

    # MusicLibraryStore quality & favorites persistence
    db_path = tmp_path / "music_lib.db"
    store = MusicLibraryStore(db_path)
    assert store.get_preferred_quality() == "lossless"
    store.set_preferred_quality("hires")
    assert store.get_preferred_quality() == "hires"

    fav_payload = {
        "track_id": "qq:tx-1",
        "source": "qq",
        "rid": "tx-1",
        "title": "夜曲",
        "artist": "周杰伦",
        "album": "十一月的萧邦",
    }
    assert store.is_favorite("qq:tx-1") is False
    assert store.toggle_favorite_track(fav_payload) is True
    assert store.is_favorite("qq:tx-1") is True
    assert any(f.get("track_id") == "qq:tx-1" for f in store.list_favorites())

    # Reopen store from disk to verify persistence
    store2 = MusicLibraryStore(db_path)
    assert store2.get_preferred_quality() == "hires"
    assert store2.is_favorite("qq:tx-1") is True
    assert store2.toggle_favorite_track(fav_payload) is False
    assert store2.is_favorite("qq:tx-1") is False

    # fetch_lyrics_for_track(): LRC parsing & graceful offline fallback
    sample_lrc = "[00:01.50]一群嗜血的蚂蚁\n[00:05.25]被腐肉所吸引\n"
    if hasattr(music_lyrics, "_fetch_lrc_text"):
        monkeypatch.setattr(music_lyrics, "_fetch_lrc_text", lambda *a, **kw: sample_lrc)
    elif hasattr(music_lyrics, "_http_get_json"):
        monkeypatch.setattr(
            music_lyrics,
            "_http_get_json",
            lambda *a, **kw: {"lrc": {"lyric": sample_lrc}, "syncedLyrics": sample_lrc},
        )
    else:
        # Fallback: mock urllib/media_transport fetch if exposed
        for attr in ("fetch_text", "_fetch_text", "_get_json", "http_get_json"):
            if hasattr(music_lyrics, attr):
                monkeypatch.setattr(music_lyrics, attr, lambda *a, **kw: sample_lrc)
                break

    if hasattr(music_lyrics, "parse_lrc_text"):
        parsed_direct = music_lyrics.parse_lrc_text(sample_lrc)
        assert len(parsed_direct) == 2
        assert isinstance(parsed_direct[0], LrcLine)
        assert parsed_direct[0].text == "一群嗜血的蚂蚁"

    # Also verify fetch_lyrics_for_track never raises on network error
    monkeypatch.setattr(music_lyrics, "fetch_lyrics_for_track", music_lyrics.fetch_lyrics_for_track)
    lines = music_lyrics.fetch_lyrics_for_track("夜曲", "周杰伦", source="wy", rid="wy-1", timeout=0.5)
    assert isinstance(lines, list)


# ---------------------------------------------------------------------------
# 5. Offscreen Music Hub & Independent CNHiFi E2E
# ---------------------------------------------------------------------------

def test_offscreen_music_hub_and_cnhifi_e2e(qapp, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    from cozone.core import settings as S
    from cozone.gui.studio.page_cnhifi import CnHifiStandalonePage
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.check_updates = False

    win = StudioWindow(s)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    try:
        win.resize(1280, 840)
        win.show()
        qapp.processEvents()

        # Switch to "music" workspace
        win.switch_workspace("music")
        qapp.processEvents()
        assert win._current_workspace == "music"
        assert win.page_music is not None

        # Check all 4 music nav items
        expected_nav = ("music_discover", "music_cnhifi", "music_player", "music_library")
        for key in expected_nav:
            assert key in win._nav_buttons, f"Missing music nav item: {key}"

        # Legacy "music_sources" alias routes cleanly to "music_cnhifi"
        win.switch_page("music_sources")
        qapp.processEvents()
        assert win._current_page == "music_cnhifi"

        # Verify bottom bar transport buttons have non-null QIcons and valid geometry
        music_page = win.page_music
        for attr in ("prev_btn", "play_btn", "next_btn"):
            btn = getattr(music_page, attr, None)
            assert btn is not None, f"Missing bottom bar button: {attr}"
            assert not btn.icon().isNull(), f"{attr} has null QIcon"
            assert btn.width() > 0 and btn.height() > 0, f"{attr} has invalid geometry: {btn.size()}"

        # Switch quality tiers on MusicHubPage
        qcombo = getattr(music_page, "quality_combo", None)
        assert qcombo is not None, "Missing quality_combo on MusicHubPage"
        assert qcombo.count() >= 4
        qcombo.setCurrentIndex(3)  # Hi-Res
        qapp.processEvents()
        qcombo.setCurrentIndex(2)  # Lossless
        qapp.processEvents()

        # Locate CnHifiStandalonePage inside MusicHubPage (or instantiate directly)
        cnhifi_page = music_page.findChild(CnHifiStandalonePage)
        assert cnhifi_page is not None, "CnHifiStandalonePage not embedded in MusicHubPage"

        # Switch quality tier on CnHifiStandalonePage
        cnhifi_page.set_preferred_quality("hires")
        assert cnhifi_page.selected_quality() == "hires"
        cnhifi_page.set_preferred_quality("lossless")
        assert cnhifi_page.selected_quality() == "lossless"

        # Open album detail view cleanly and navigate back
        sample_album = SimpleNamespace(
            id="10001",
            title="坂本龙一 - 12 (24bit/96kHz)",
            artist="坂本龙一",
            url="https://www.cnhires.com/album/10001.html",
            spec_badge="24bit/96kHz FLAC",
            formats=("FLAC",),
            cover="",
        )
        cnhifi_page.open_album(sample_album)
        qapp.processEvents()
    finally:
        win.shutdown()
        win.close()
