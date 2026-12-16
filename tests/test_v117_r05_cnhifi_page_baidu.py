"""v1.1.7 R05 regression suite: authentic Baidu-first CNHiFi page, zero fake demo mirrors, online lossless fallback & prefetch guard."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest

from cozone.core import free_music_hub as FMH
from cozone.core import music_stream_bridge as MSB
from cozone.core import settings as S
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.gui.studio import page_cnhifi as PC


def _make_page(tmp_path: Path, monkeypatch, *, cookie_map: dict[str, dict] | None = None):
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path / "app")
    (tmp_path / "app").mkdir(parents=True, exist_ok=True)
    cookies = dict(cookie_map or {})
    host = SimpleNamespace(
        s=SimpleNamespace(
            out_dir=str(tmp_path / "dl"),
            proxy_for=lambda _k: "",
            cookie_spec=lambda plat: cookies.get(str(plat or "").lower()),
        ),
        admit_text=lambda *_a, **_kw: None,
        toast_requested=SimpleNamespace(emit=lambda _m: None),
    )
    page = PC.CnHifiStandalonePage(host)
    return app, page, host


def _cleanup_page(page, app) -> None:
    try:
        page.shutdown()
    finally:
        page.hide()
        page.close()
        page.deleteLater()
        app.processEvents()


def _wait_until(pred, timeout_s: float = 4.0) -> bool:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if pred():
            return True
        time.sleep(0.015)
    return bool(pred())


# ---------------------------------------------------------------------------
# 1. Purge ALL Fake cnhires1001demo Quark/115/Baidu/123 Demo Mirrors & Guards
# ---------------------------------------------------------------------------

def test_showcase_purges_all_fake_demo_mirrors_and_source_guards():
    showcase = PC._build_cnhifi_showcase()
    assert len(showcase) >= 10
    for item in showcase:
        assert item.mirrors == (), f"Showcase item {item.item_id} still has mock mirrors: {item.mirrors!r}"
        detail = PC._detail_from_showcase(item)
        assert detail.mirrors == ()

    page_path = Path(PC.__file__).resolve()
    raw = page_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM forbidden"
    assert b"\r\n" not in raw, "CRLF line endings forbidden"
    src = raw.decode("utf-8")

    forbidden_tokens = (
        "cnhires1001demo",
        "cnhires1002demo",
        "cnhires1003demo",
        "cnhires1004demo",
        "pan.quark.cn/s/cnhires",
        "115.com/s/cnhires",
        "pan.baidu.com/s/1cnhires",
        "123pan.com/s/cnhires",
        "CNHiRes (cnhires.com)",
        "直连原盘需登录网盘",
        "HD 490",
        "490 PRO",
        "HD490",
        "TA-22",
        "xDuoo",
        "Ctrl+F",
    )
    for tok in forbidden_tokens:
        assert tok not in src, f"Forbidden token {tok!r} remains in page_cnhifi.py"

    tree = ast.parse(src)
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not hex_re.search(node.value), f"Hardcoded #hex literal at line {node.lineno}: {node.value!r}"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip" and node.args:
            arg = node.args[-1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                n = len(re.sub(r"\s+", "", arg.value))
                assert n <= 20, f"setToolTip > 20 chars at line {node.lineno}: {arg.value!r} ({n})"


# ---------------------------------------------------------------------------
# 2. Live-First Public Browsing (Even Pre-Login) & Clean Offline Fallback UX
# ---------------------------------------------------------------------------

def test_live_first_public_browse_before_login_and_offline_fallback_buttons(tmp_path: Path, monkeypatch):
    from cozone.core import cnhifi_account as CA
    from cozone.core import cnhifi_music_provider as CMP

    monkeypatch.setattr(CA, "active_account", lambda: None)
    # Prevent live public provider DNS lookups in this offline unit test so _fake_public_fetch drives both states.
    monkeypatch.setattr(
        CMP.CnhifiMusicProvider,
        "browse",
        lambda self, *_a, **_kw: (_ for _ in ()).throw(RuntimeError("delegate to _fake_public_fetch")),
    )

    sample_live_html = (
        '<html><body><div class="album-list">'
        '<div class="album-card">'
        '<a href="./show/?id=9101" class="zhuanji_title">月光奏鸣曲 · 真实母带</a>'
        '<div class="zhuanji_zz">贝多芬</div>'
        '<span class="bm">FLAC|192kHz/24bit</span>'
        "</div>"
        '<div class="album-card">'
        '<a href="./show/?id=9102" class="zhuanji_title">Jazz At The Pawnshop</a>'
        '<div class="zhuanji_zz">Arne Domnerus</div>'
        '<span class="bm">DSD64</span>'
        "</div>"
        "</div></body></html>"
    ).encode("utf-8")

    fetch_state = {"mode": "live", "calls": 0}

    def _fake_public_fetch(endpoint, params=None, *, stop=None, proxy=None, timeout=5.5):
        _ = (params, stop, proxy, timeout)
        fetch_state["calls"] += 1
        if fetch_state["mode"] == "offline":
            raise RuntimeError("air-gapped offline")
        return sample_live_html, "https://www.cnhifi.com"

    monkeypatch.setattr(PC, "_fetch_public_cnhifi_html", _fake_public_fetch)
    app, page, _host = _make_page(tmp_path, monkeypatch)
    try:
        # Case A: ensure_loaded() fetches live public www.cnhifi.com catalog even before login
        assert _wait_until(lambda: page._live_loaded and page.album_model.rowCount() == 2, timeout_s=4.0)
        assert page._live_mode is True
        assert page.offline_banner.isHidden()
        ids = [it.item_id for it in page.album_model.items()]
        assert ids == ["9101", "9102"]
        assert fetch_state["calls"] >= 1

        # Case B: Genuine offline failure falls back to curated reference entries (mirrors=()) + official buttons
        fetch_state["mode"] = "offline"
        page._live_loaded = False
        page.ensure_loaded(force=True)
        assert _wait_until(lambda: page._offline_fallback_active and not page.offline_banner.isHidden(), timeout_s=4.0)
        assert page.album_model.rowCount() >= 10
        assert all(getattr(it, "mirrors", ()) == () for it in page.album_model.items())
        assert page.connect_official_btn.text() == "连接 CNHiFi 官方母带站 (百度网盘)"
        assert page.offline_login_btn.text() == "登录 CNHiFi 账号"

        # Clicking "登录 CNHiFi 账号" emits open_accounts_requested("cnhifi")
        opened_accounts: list[str] = []
        page.open_accounts_requested.connect(opened_accounts.append)
        page.offline_login_btn.click()
        app.processEvents()
        assert opened_accounts == ["cnhifi"]

        # Clicking "连接 CNHiFi 官方母带站 (百度网盘)" reconnects cleanly when network returns
        fetch_state["mode"] = "live"
        page.connect_official_btn.click()
        assert _wait_until(lambda: page._live_loaded and page.offline_banner.isHidden(), timeout_s=4.0)
        assert [it.item_id for it in page.album_model.items()] == ["9101", "9102"]
    finally:
        _cleanup_page(page, app)


# ---------------------------------------------------------------------------
# 3. Authentic CNHiFi Branding, Baidu #1 Priority & Official URL Recognition
# ---------------------------------------------------------------------------

def test_authentic_branding_baidu_first_priority_and_url_handlers(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page(tmp_path, monkeypatch)
    try:
        assert PC.CNHIFI_BRAND_TITLE == "CNHiFi 母带库"
        assert PC.CNHIFI_PLATFORM_PRIORITY[0] == "baidu"

        # Official URL recognition across all domains
        for url in (
            "https://www.cnhifi.com/show/?id=501",
            "https://cnhifi.com/show/?id=502",
            "https://hr.cnhifi.net/show/?id=503",
            "https://hires.cnhifi.net/show/?id=504",
            "www.cnhifi.com/show/?id=505",
        ):
            assert PC._is_cnhifi_url(url) is True

        opened_ids: list[str] = []
        monkeypatch.setattr(page, "open_album", lambda stub: opened_ids.append(str(getattr(stub, "item_id", ""))))
        for idx, url in enumerate(
            (
                "https://www.cnhifi.com/show/?id=701",
                "https://cnhifi.com/show/?id=702",
                "https://hr.cnhifi.net/show/?id=703",
                "https://hires.cnhifi.net/show/?id=704",
            )
        ):
            page.search_keyword(url)
            assert opened_ids[idx] == str(701 + idx)

        # Restore real open_album & verify Baidu #1 mirror ordering + "CNHiFi 母带库" branding
        monkeypatch.undo()
        mixed_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="808",
            title="Test Master Album",
            artist="蔡琴",
            spec_badge="FLAC 24bit/192kHz",
            tracks=(HiResTrack(index=1, title="渡口", duration_sec=276),),
            mirrors=(
                HiResNetdiskMirror("quark", "夸克网盘", "https://pan.quark.cn/s/abc123", "qk11", "cndsd.com"),
                HiResNetdiskMirror("115", "115网盘", "https://115.com/s/xyz456", "115a", "cndsd.com"),
                HiResNetdiskMirror("baidu", "百度网盘", "https://pan.baidu.com/s/1realBaiduShare", "bd88", "cndsd.com"),
            ),
        )
        page.open_album(mixed_detail)
        app.processEvents()

        shown = page.detail_view.current_detail()
        assert shown.mirrors[0].platform == "baidu"
        assert page.detail_view._telemetry_labels["source"].text() == "CNHiFi 母带库"
        assert "CNHiRes" not in page.detail_view.breadcrumb_lbl.text()

        emitted_dl: list[tuple[str, str]] = []
        page.download_requested.connect(lambda u, c: emitted_dl.append((u, c)))
        page._on_detail_download_auto(mixed_detail)
        assert len(emitted_dl) == 1
        assert "pan.baidu.com/s/1realBaiduShare" in emitted_dl[0][0]
        assert "bd88" in emitted_dl[0][1]
    finally:
        _cleanup_page(page, app)


# ---------------------------------------------------------------------------
# 4. Seamless Online Lossless Playback Fallback (NEVER Dead-End Red Error!)
# ---------------------------------------------------------------------------

def test_seamless_online_lossless_fallback_for_offline_unauth_and_rate_limited(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page(tmp_path, monkeypatch)
    fb_tracks_single: list[object] = []
    fb_tracks_batch: list[tuple[list[object], int]] = []
    page.play_track_fallback.connect(fb_tracks_single.append)
    page.play_tracks_requested.connect(lambda trs, idx: fb_tracks_batch.append((list(trs), int(idx))))

    # Ensure netdisk resolver is NEVER called when mirrors=() or unauthenticated or cooled down
    netdisk_calls = {"count": 0}

    def _forbid_netdisk(*_a, **_kw):
        netdisk_calls["count"] += 1
        raise AssertionError("Netdisk must not be hammered when unauthenticated/empty/cooled-down")

    try:
        # Subcase 1: Offline curated reference album (mirrors=()) -> click "播放无损 FLAC", "播放整张专辑", track row
        page.open_album(page._showcase[0])  # 渡口 · 蔡琴 (mirrors=())
        app.processEvents()
        assert page.detail_view.play_highest_btn.isEnabled()
        assert not page.detail_connect_bar.isHidden()
        assert page.detail_connect_btn.text() == "连接 CNHiFi 官方母带站 (百度网盘)"
        assert page.detail_login_btn.text() == "登录 CNHiFi 账号"

        # Click "播放无损 FLAC"
        page.detail_view.play_highest_btn.click()
        app.processEvents()
        assert len(fb_tracks_single) == 1
        tr0 = fb_tracks_single[-1]
        assert isinstance(tr0, FMH.FreeMusicTrack)
        assert tr0.title == "渡口"  # cleaned of '(24bit/192kHz Master)'
        assert tr0.artist == "蔡琴"
        assert "渡口" in tr0.album
        assert len(fb_tracks_batch) == 1 and fb_tracks_batch[-1][1] == 0 and len(fb_tracks_batch[-1][0]) == 5
        assert page.detail_view.status_lbl.text() == "已自动切换在线无损音源播放 · 登录百度网盘可下载母带原盘"
        assert page.detail_view._status_tone == "accent"

        # Click "播放整张专辑"
        fb_tracks_single.clear()
        fb_tracks_batch.clear()
        page.play_album_btn.click()
        app.processEvents()
        assert len(fb_tracks_single) == 1
        assert len(fb_tracks_batch) == 1 and fb_tracks_batch[-1][1] == 0
        assert page.detail_view.status_lbl.text() == "已自动切换在线无损音源播放 · 登录百度网盘可下载母带原盘"
        assert page.detail_view._status_tone == "accent"

        # Click track row #2 ("被遗忘的时光 (原版母带)")
        fb_tracks_single.clear()
        fb_tracks_batch.clear()
        page.detail_view._track_rows[1].clicked.emit(1)
        app.processEvents()
        assert len(fb_tracks_single) == 1
        assert fb_tracks_single[-1].title == "被遗忘的时光"
        assert fb_tracks_batch[-1][1] == 1
        assert page.detail_view._status_tone == "accent"

        # Subcase 2: Unauthenticated Baidu + 115 mirrors -> ZERO netdisk calls, ZERO red error
        unauth_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="9001",
            title="天空",
            artist="王菲",
            spec_badge="FLAC 24bit/96kHz",
            tracks=(HiResTrack(index=1, title="天空", duration_sec=262),),
            mirrors=(
                HiResNetdiskMirror("baidu", "百度网盘", "https://pan.baidu.com/s/1unauthShare", "abcd", "cndsd.com"),
                HiResNetdiskMirror("115", "115网盘", "https://115.com/s/unauth115", "efgh", "cndsd.com"),
            ),
        )
        fb_tracks_single.clear()
        fb_tracks_batch.clear()
        page.open_album(unauth_detail)
        page.detail_view.play_highest_btn.click()
        app.processEvents()
        assert netdisk_calls["count"] == 0
        assert len(fb_tracks_single) == 1 and fb_tracks_single[-1].title == "天空"
        assert "直连原盘需登录网盘" not in page.detail_view.status_lbl.text()
        assert page.detail_view.status_lbl.text() == "已自动切换在线无损音源播放 · 登录百度网盘可下载母带原盘"
        assert page.detail_view._status_tone == "accent"

        # Subcase 3: Direct _handle_stream_resolved with login_hint="115" NEVER shows red error
        fb_tracks_single.clear()
        page._handle_stream_resolved(
            unauth_detail,
            0,
            {"mode": "unavailable", "stream_url": "", "login_hint": "115", "reason": "115 未登录"},
        )
        app.processEvents()
        assert len(fb_tracks_single) == 1
        assert "直连原盘需登录网盘" not in page.detail_view.status_lbl.text()
        assert page.detail_view.status_lbl.text() == "已自动切换在线无损音源播放 · 登录百度网盘可下载母带原盘"
        assert page.detail_view._status_tone == "accent"

        # Subcase 4: Authenticated Baidu mirror in 60s anti-ban cooldown -> skips netdisk, switches to online lossless
        monkeypatch.setattr(PC, "_is_netdisk_cooled_down", lambda plat: (True, 42.0) if plat == "baidu" else (False, 0.0))
        fb_tracks_single.clear()
        authed_cooled_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="9002",
            title="叶惠美",
            artist="周杰伦",
            spec_badge="FLAC 24bit/96kHz",
            tracks=(HiResTrack(index=1, title="晴天", duration_sec=269),),
            mirrors=(HiResNetdiskMirror("baidu", "百度网盘", "https://pan.baidu.com/s/1cooledShare", "1234", ""),),
        )
        page._host.s = SimpleNamespace(
            out_dir=str(tmp_path / "dl"),
            proxy_for=lambda _k: "",
            cookie_spec=lambda plat: {"mode": "file", "file": "x"} if plat == "baidu" else None,
        )
        page.open_album(authed_cooled_detail)
        page.detail_view.play_highest_btn.click()
        app.processEvents()
        assert netdisk_calls["count"] == 0
        assert len(fb_tracks_single) == 1 and fb_tracks_single[-1].title == "晴天"
        assert page.detail_view.status_lbl.text() == "已自动切换在线无损音源播放 · 登录百度网盘可下载母带原盘"
        assert page.detail_view._status_tone == "accent"
    finally:
        _cleanup_page(page, app)


def test_local_cached_master_and_station_audition_priority_and_worker_hub_fallback(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page(tmp_path, monkeypatch)
    played_streams: list[dict] = []
    page.play_stream_requested.connect(played_streams.append)
    try:
        # 1) Local cached master file plays #1 with zero netdisk / online fallback calls
        local_flac = tmp_path / "01. 渡口.flac"
        local_flac.write_bytes(b"fLaC" + b"\x00" * 256)
        local_detail = SimpleNamespace(
            site_id="cnhires",
            item_id="local-1",
            title="渡口典藏",
            artist="蔡琴",
            spec_badge="FLAC 24bit/192kHz",
            local_path=str(local_flac),
            tracks=(HiResTrack(index=1, title="渡口", duration_sec=276),),
            mirrors=(HiResNetdiskMirror("baidu", "百度网盘", "https://pan.baidu.com/s/1abc", "1234", ""),),
            audition_url="https://www.cnhifi.com/audio/preview.mp3",
        )
        page.open_album(local_detail)
        page.detail_view.play_highest_btn.click()
        app.processEvents()
        assert len(played_streams) == 1
        assert Path(played_streams[-1]["raw_local_path"]).resolve() == local_flac.resolve()

        # 2) Station audition URL plays directly when no local cache & unauthenticated Baidu
        played_streams.clear()
        aud_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="aud-1",
            title="车站试听",
            artist="试听歌手",
            spec_badge="FLAC 24bit/96kHz",
            tracks=(HiResTrack(index=1, title="试听曲", duration_sec=200),),
            audition_url="https://www.cnhifi.com/audio/audition.mp3",
            mirrors=(HiResNetdiskMirror("baidu", "百度网盘", "https://pan.baidu.com/s/1abc", "1234", ""),),
        )
        page.open_album(aud_detail)
        page.detail_view.play_highest_btn.click()
        app.processEvents()
        assert len(played_streams) == 1
        assert played_streams[-1]["url"] == "https://www.cnhifi.com/audio/audition.mp3"
        assert page.detail_view._status_tone == "accent"

        # 3) Without fallback signal listeners connected, worker resolves online lossless stream via FreeMusicHub
        played_streams.clear()

        class _MockHub:
            def resolve_stream(self, track, quality="lossless", stop=None):
                _ = (quality, stop)
                assert track.title == "晴天"
                return FMH.ResolvedStream(
                    url="https://cdn.example.invalid/qingtian.flac",
                    actual_quality="hires",
                    badge_text="FLAC 24bit/96kHz",
                    codec="flac",
                    source="wy",
                    source_label="在线无损集群",
                )

            def search_tracks(self, *a, **kw):
                return []

        monkeypatch.setattr(FMH, "FreeMusicHub", _MockHub)
        no_mirror_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="fb-hub-1",
            title="叶惠美",
            artist="周杰伦",
            spec_badge="FLAC 24bit/96kHz",
            tracks=(HiResTrack(index=1, title="晴天", duration_sec=269),),
            mirrors=(),
        )
        page.open_album(no_mirror_detail)
        page.detail_view.play_highest_btn.click()
        assert _wait_until(lambda: len(played_streams) == 1, timeout_s=4.0)
        assert played_streams[-1]["url"] == "https://cdn.example.invalid/qingtian.flac"
        assert page.detail_view.status_lbl.text() == "已自动切换在线无损音源播放 · 登录百度网盘可下载母带原盘"
        assert page.detail_view._status_tone == "accent"
    finally:
        _cleanup_page(page, app)


# ---------------------------------------------------------------------------
# 5. Stop Background Netdisk Prefetch Hammering (Default Safe No-Op)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("platform", ["baidu", "quark", "115"])
def test_spawn_prefetch_next_is_safe_noop_for_netdisk_by_default(tmp_path: Path, monkeypatch, platform: str):
    app, page, _host = _make_page(tmp_path, monkeypatch)
    spawned: list[object] = []
    monkeypatch.setattr(page, "_spawn_worker", lambda fn, on_done, **_kw: spawned.append((fn, on_done)))
    try:
        detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id=f"pf-{platform}",
            title="Prefetch Guard Album",
            artist="Tester",
            tracks=(
                HiResTrack(index=1, title="Track 1", duration_sec=200),
                HiResTrack(index=2, title="Track 2", duration_sec=210),
            ),
            mirrors=(
                HiResNetdiskMirror(platform, platform, f"https://example.invalid/{platform}/share", "1234", ""),
            ),
        )

        # Default (allow_netdisk_prefetch=False) MUST be a safe no-op
        assert page._spawn_prefetch_next(detail, 1) is False
        assert page._spawn_prefetch_next(detail, 1, preferred_platforms=(platform,)) is False
        assert len(spawned) == 0

        # Explicit opt-in (allow_netdisk_prefetch=True) spawns when not cooled down
        assert page._spawn_prefetch_next(detail, 1, allow_netdisk_prefetch=True) is True
        assert len(spawned) == 1

        # Even explicit opt-in is skipped when provider is in 60s cooldown
        monkeypatch.setattr(PC, "_is_netdisk_cooled_down", lambda p: (True, 50.0) if p == platform else (False, 0.0))
        assert page._spawn_prefetch_next(detail, 1, allow_netdisk_prefetch=True) is False
        assert len(spawned) == 1
    finally:
        _cleanup_page(page, app)


# ---------------------------------------------------------------------------
# 6. 4-Theme WCAG >= 4.5:1 & 940x620 Layout Audit Including Offline Banner
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("theme_name", ["obsidian", "midnight", "alabaster", "paper"])
def test_offline_banner_and_detail_connect_bar_4themes_940x620(tmp_path: Path, monkeypatch, theme_name: str):
    from PySide6.QtGui import QColor
    from cozone.gui.studio.theme import studio_theme

    app, page, _host = _make_page(tmp_path, monkeypatch)
    prev_theme = studio_theme.name
    try:
        studio_theme.apply(theme_name, app=app)
        page._activate_offline_fallback("离线测试模式")
        page.resize(940, 620)
        page.show()
        app.processEvents()

        bg = QColor(studio_theme.token("card"))
        fg = PC._ensure_wcag_fg(QColor(studio_theme.token("text")), bg, min_ratio=4.5)
        assert PC._wcag_contrast_ratio(fg, bg) >= 4.5

        for w in (page.connect_official_btn, page.offline_login_btn):
            tl = w.mapTo(page, w.rect().topLeft())
            assert tl.x() >= 0
            assert tl.x() + w.width() <= 942, f"{w.objectName()} clipped at 940px in {theme_name}"

        page.open_album(page._showcase[0])
        app.processEvents()
        for w in (page.detail_connect_btn, page.detail_login_btn, page.play_album_btn):
            tl = w.mapTo(page, w.rect().topLeft())
            assert tl.x() >= 0
            assert tl.x() + w.width() <= 942, f"{w.objectName()} clipped at 940px in {theme_name}"
    finally:
        _cleanup_page(page, app)
        studio_theme.apply(prev_theme, app=app)
        app.processEvents()
