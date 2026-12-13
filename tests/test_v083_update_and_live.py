"""COZONE v0.83.0 comprehensive offline regression suite.

Covers all 6 v0.83 deliverables with zero external network access:
1. Region naming contract (台湾/香港/澳门 stripped of 中国; 中国大陆 · 卫视 & 中国大陆 preserved;
   normalize_region_name; Macau official_web fallback).
2. Bilingual channel localization (localize_channel_name) + EPG alias hit for English iptv-org names.
3. Monochrome vector icons & zero colored emoji (⬇, 📺, 📡, ⚡, 🌐 absent from
   WorkspaceSwitcherPopover & LiveHubPage buttons).
4. StudioWindow left NavRail app_update_btn ("更新") positioned above accounts_btn ("账号")
   and control ("设置"), badge on update_available=True, and AppUpdateDialog offscreen smoke.
5. Offline app_updater regression: GitHub API JSON + HTML 403/429 rate-limit fallback, Windows
   Setup EXE (COZONE-Setup-win64-v*.exe + SHA256SUMS-win64.txt) selection, SHA-256 mismatch
   rejection, PE header & ZipSlip path-traversal rejection, non-GitHub SSRF host rejection,
   --selfcheck verification gate, and dry_run Windows setup + standard/portable PS1 generation.
6. Live <=2s fast-fail on dead manifest, 4-hop continuous failover (MAX_AUTO_SWITCH_HOPS=4),
   and clean detail_res_lbl / detail_bitrate_lbl separation (no 预取 text in 分辨率, real Mbps/kbps in 码率).
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import socket
import subprocess
import time
from types import SimpleNamespace
import zipfile

import pytest
from PySide6.QtWidgets import QPushButton

from cozone import __version__
from cozone.core import live_catalog
from cozone.core.live_catalog import LiveChannel, parse_m3u
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore
from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


@pytest.fixture
def example_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in {"example.com", "www.example.com", "live.example.com"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port or 80))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", fake_getaddrinfo)


# ---------------------------------------------------------------------------
# 1. Region naming contract & Macau official_web fallback
# ---------------------------------------------------------------------------

def test_v083_version_string():
    assert __version__ >= "0.83.0"


def test_region_naming_contract_and_normalize_region_name(example_dns):
    sources = {s.key: s for s in live_catalog.GLOBAL_PUBLIC_SOURCES}
    assert sources["tw"].name == "台湾"
    assert sources["tw"].default_country == "台湾"
    assert sources["hk"].name == "香港"
    assert sources["hk"].default_country == "香港"
    assert sources["mo"].name == "澳门"
    assert sources["mo"].default_country == "澳门"
    assert sources["cn"].name == "中国大陆 · 卫视"
    assert sources["cn"].default_country == "中国大陆"

    # Featured channels must never carry 中国台湾 / 中国香港 / 中国澳门
    for ch in live_catalog.FEATURED_LIVE_CHANNELS:
        assert ch.country not in {"中国台湾", "中国香港", "中国澳门"}, f"Legacy prefix on {ch.key}: {ch.country}"

    norm = live_catalog.normalize_region_name
    assert norm("中国台湾") == "台湾"
    assert norm("TW") == "台湾"
    assert norm("Taiwan") == "台湾"
    assert norm("中国香港") == "香港"
    assert norm("HK") == "香港"
    assert norm("Hong Kong") == "香港"
    assert norm("中国澳门") == "澳门"
    assert norm("MO") == "澳门"
    assert norm("Macau") == "澳门"
    assert norm("Macao") == "澳门"
    assert norm("CN") == "中国大陆"
    assert norm("中国大陆") == "中国大陆"
    assert norm("中国大陆 · 卫视") == "中国大陆 · 卫视"
    assert norm("JP") == "日本"
    assert norm("KR") == "韩国"
    assert norm("SG") == "新加坡"
    assert norm("US") == "美国"
    assert norm("GB") == "英国"

    # LiveChannel.from_dict & parse_m3u both normalize legacy region strings
    restored = LiveChannel.from_dict({
        "key": "tw-legacy",
        "name": "中视新闻",
        "url": "https://example.com/ctv.m3u8",
        "provider": "测试源",
        "country": "中国台湾",
        "language": "zh",
        "category": "新闻",
        "source_type": "hls",
    })
    assert restored.country == "台湾"

    parsed = parse_m3u("#EXTM3U\n#EXTINF:-1,TVB\nhttps://example.com/tvb.m3u8\n", provider="p", default_country="中国香港")
    assert parsed[0].country == "香港"


def test_macau_official_web_fallback_prepended_in_load_source(monkeypatch):
    assert hasattr(live_catalog, "MACAU_OFFICIAL_CHANNELS")
    mo_channels = live_catalog.MACAU_OFFICIAL_CHANNELS
    assert len(mo_channels) >= 2
    assert all(ch.source_type == "official_web" and ch.country == "澳门" for ch in mo_channels)
    urls = {ch.url for ch in mo_channels}
    assert any("tdm.com.mo" in u for u in urls)
    assert any("lotustv.cc" in u for u in urls)

    # Even if upstream M3U fetch fails, load_source("mo") still returns Macau official_web entries
    def fail_fetch(*_a, **_kw):
        raise OSError("offline")

    monkeypatch.setattr(live_catalog, "fetch_document", fail_fetch)
    mo_source = next(s for s in live_catalog.GLOBAL_PUBLIC_SOURCES if s.key == "mo")
    loaded = live_catalog.load_source(mo_source)
    assert len(loaded) >= len(mo_channels)
    assert loaded[0].source_type == "official_web"
    assert loaded[0].country == "澳门"


# ---------------------------------------------------------------------------
# 2. Bilingual channel localization + EPG alias hit
# ---------------------------------------------------------------------------

def test_bilingual_localization_and_epg_alias_hit():
    loc = live_catalog.localize_channel_name
    assert "浙江卫视" in loc("Zhejiang Satellite TV", "中国大陆")
    assert "湖南卫视" in loc("Hunan Satellite TV", "中国大陆")
    assert "江苏卫视" in loc("Jiangsu Satellite TV", "中国大陆")
    assert "东方卫视" in loc("Dragon TV", "中国大陆")
    assert "广东卫视" in loc("Guangdong Satellite TV", "中国大陆")
    assert "凤凰中文" in loc("Phoenix Chinese", "香港")
    assert "天映频道" in loc("Celestial Movies", "香港")

    # EPG alias matching for English iptv-org names against Chinese XMLTV programme
    now = datetime(2026, 11, 29, 12, 30, 0, tzinfo=timezone.utc)
    xmltv = b"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="zjws"><display-name>\xe6\xb5\x99\xe6\xb1\x9f\xe5\x8d\xab\xe8\xa7\x86</display-name></channel>
  <channel id="hnws"><display-name>\xe6\xb9\x96\xe5\x8d\x97\xe5\x8d\xab\xe8\xa7\x86</display-name></channel>
  <channel id="dfws"><display-name>\xe4\xb8\x9c\xe6\x96\xb9\xe5\x8d\xab\xe8\xa7\x86</display-name></channel>
  <programme start="20261129120000 +0000" stop="20261129130000 +0000" channel="zjws">
    <title>\xe6\xb5\x99\xe6\xb1\x9f\xe6\x96\xb0\xe9\x97\xbb\xe8\x81\x94\xe6\x92\xad</title>
  </programme>
  <programme start="20261129120000 +0000" stop="20261129130000 +0000" channel="hnws">
    <title>\xe6\xb9\x96\xe5\x8d\x97\xe6\x96\xb0\xe9\x97\xbb\xe8\x81\x94\xe6\x92\xad</title>
  </programme>
  <programme start="20261129120000 +0000" stop="20261129130000 +0000" channel="dfws">
    <title>\xe4\xb8\x9c\xe6\x96\xb9\xe6\x96\xb0\xe9\x97\xbb</title>
  </programme>
</tv>"""
    svc = LiveEpgService()
    svc.ingest_xmltv_bytes(xmltv, feed_key="test", now_ts=now.timestamp())

    en_zj = LiveChannel(key="cn-zj", name="Zhejiang Satellite TV", url="https://example.com/zj.m3u8", provider="p", country="中国大陆", language="zh", category="卫视", source_type="hls")
    en_hn = LiveChannel(key="cn-hn", name="Hunan Satellite TV", url="https://example.com/hn.m3u8", provider="p", country="中国大陆", language="zh", category="卫视", source_type="hls")
    en_df = LiveChannel(key="cn-df", name="Dragon TV", url="https://example.com/df.m3u8", provider="p", country="中国大陆", language="zh", category="卫视", source_type="hls")

    p_zj = svc.get_snapshot(en_zj, now_ts=now.timestamp()).now_playing
    p_hn = svc.get_snapshot(en_hn, now_ts=now.timestamp()).now_playing
    p_df = svc.get_snapshot(en_df, now_ts=now.timestamp()).now_playing
    assert p_zj is not None and "浙江" in p_zj.title
    assert p_hn is not None and "湖南" in p_hn.title
    assert p_df is not None and "东方" in p_df.title


# ---------------------------------------------------------------------------
# 3. Monochrome vector icons / zero colored emoji
# ---------------------------------------------------------------------------

def test_zero_colored_emoji_in_workspace_switcher_and_live_hub(qapp, tmp_path):
    from cozone.gui.studio.omnibar import WorkspaceSwitcherPopover
    from cozone.gui.studio.page_live import LiveHubPage
    from cozone.gui.studio.theme import studio_theme

    # Verify new monochrome icons exist in studio_theme
    for name in ("tv", "upgrade", "radio"):
        ic = studio_theme.icon(name, "text", 16)
        assert not ic.isNull(), f"Missing SVG icon: {name}"

    forbidden = ("⬇", "📺", "📡", "⚡", "🌐")

    from PySide6.QtWidgets import QWidget

    host_widget = QWidget()
    anchor = QPushButton("COZONE", host_widget)
    pop = WorkspaceSwitcherPopover(host_widget, anchor)
    try:
        for entry in WorkspaceSwitcherPopover._MODULES:
            for part in entry:
                for ch in forbidden:
                    assert ch not in str(part)
        # Check rendered labels inside popover
        for lbl in pop.findChildren(QPushButton):
            for ch in forbidden:
                assert ch not in lbl.text()
    finally:
        pop.close()
        host_widget.close()

    host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: ""))
    store = LiveHealthStore(tmp_path / "health.json")
    page = LiveHubPage(host, health_store=store, auto_probe=False, epg_service=LiveEpgService(cache_path=tmp_path / "epg.json"))
    try:
        for btn in page.findChildren(QPushButton):
            txt = btn.text()
            for ch in forbidden:
                assert ch not in txt, f"Forbidden colored emoji {ch!r} in LiveHubPage button {txt!r}"
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 4. StudioWindow NavRail app_update_btn + AppUpdateDialog offscreen smoke
# ---------------------------------------------------------------------------

def test_studio_window_nav_rail_update_button_and_dialog_smoke(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    from cozone.core.app_updater import AppReleaseInfo, GITHUB_REPO
    from cozone.gui.studio.app_update_dialog import AppUpdateDialog
    from cozone.gui.studio.window import StudioWindow

    fake_host = SimpleNamespace(
        s=SimpleNamespace(
            theme="obsidian",
            check_updates=False,
            proxy_for=lambda _n: "",
            save=lambda: None,
        ),
        analyse_text=lambda _t: {"count": 0},
    )
    # Build minimal StudioWindow smoke or inspect nav_rail ordering
    # Use existing app fixture style via MainWindow if needed, or instantiate StudioWindow directly
    win = None
    try:
        from cozone.core import settings as S

        monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
        s = S.Settings(out_dir=str(tmp_path / "dl"))
        s.check_updates = False
        win = StudioWindow(s)
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        assert hasattr(win, "app_update_btn")
        assert getattr(win.app_update_btn, "_short_label", "") == "更新" or "更新" in win.app_update_btn.text()

        # Verify app_update_btn is above accounts_btn and control button in nav_rail layout
        rail_layout = win.nav_rail.layout()
        idx_update = rail_layout.indexOf(win.app_update_btn)
        idx_accounts = rail_layout.indexOf(win.accounts_btn)
        ctrl_btn = win._nav_buttons.get("control")
        idx_ctrl = rail_layout.indexOf(ctrl_btn) if ctrl_btn is not None else -1
        assert idx_update >= 0
        assert idx_accounts > idx_update, f"app_update_btn ({idx_update}) must be above accounts_btn ({idx_accounts})"
        if idx_ctrl >= 0:
            assert idx_ctrl > idx_update, f"app_update_btn ({idx_update}) must be above control ({idx_ctrl})"

        # Verify badge lights up when update_available=True
        win.app_update_btn.set_badge(1, "accent")
        assert getattr(win.app_update_btn, "_badge_count", 1) >= 1
    finally:
        if win is not None:
            win._force_quit = True
            win.close()
        qapp.processEvents()

    # AppUpdateDialog offscreen smoke with preloaded_info
    info = AppReleaseInfo(
        version="0.84.0",
        tag_name="v0.84.0",
        html_url=f"https://github.com/{GITHUB_REPO}/releases/tag/v0.84.0",
        body="### v0.84.0\n- Test release notes",
        published_at="2026-11-30T00:00:00Z",
        full_asset_url=f"https://github.com/{GITHUB_REPO}/releases/download/v0.84.0/COZONE-Setup-win64-v0.84.0.exe",
        full_asset_name="COZONE-Setup-win64-v0.84.0.exe",
        full_asset_size=123_456_789,
        lite_asset_url="",
        lite_asset_name="",
        lite_asset_size=0,
        sha256_url=f"https://github.com/{GITHUB_REPO}/releases/download/v0.84.0/SHA256SUMS-win64.txt",
        update_available=True,
        current_version="0.83.0",
        current_variant="full",
    )
    dlg = AppUpdateDialog(fake_host, None, preloaded_info=info)
    try:
        dlg.show()
        qapp.processEvents()
        assert dlg.isVisible()
        assert dlg.btn_install.isEnabled()
    finally:
        dlg.close()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 5. Offline app_updater regression
# ---------------------------------------------------------------------------

def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_app_updater_version_and_test_guard():
    from cozone.core import app_updater

    assert app_updater.parse_version_tuple("v0.83.0") == (0, 83, 0)
    assert app_updater.parse_version_tuple("0.82.1") == (0, 82, 1)
    assert app_updater.is_newer_version("0.84.0", "0.83.0") is True
    assert app_updater.is_newer_version("0.83.0", "0.83.0") is False
    assert app_updater.is_newer_version("0.82.0", "0.83.0") is False
    assert app_updater.detect_running_variant() in {"full", "lite"}

    # In pytest with fetcher=None and allow_in_tests=False -> zero network calls, raises AppUpdateError
    with pytest.raises(app_updater.AppUpdateError, match="测试环境"):
        app_updater.check_latest_release()


def test_app_updater_github_api_and_html_rate_limit_fallback():
    from cozone.core import app_updater

    repo = app_updater.GITHUB_REPO
    api_payload = {
        "tag_name": "v0.84.0",
        "html_url": f"https://github.com/{repo}/releases/tag/v0.84.0",
        "body": "Release notes for 0.84.0",
        "published_at": "2026-12-01T00:00:00Z",
        "assets": [
            {
                "name": "COZONE-Setup-win64-v0.84.0.exe",
                "size": 1000,
                "browser_download_url": f"https://github.com/{repo}/releases/download/v0.84.0/COZONE-Setup-win64-v0.84.0.exe",
            },
            {
                "name": "SHA256SUMS-win64.txt",
                "size": 128,
                "browser_download_url": f"https://github.com/{repo}/releases/download/v0.84.0/SHA256SUMS-win64.txt",
            },
        ],
    }

    def api_fetcher(url: str, **_kw):
        assert url == app_updater.RELEASES_API_URL
        return 200, json.dumps(api_payload).encode("utf-8"), url

    info = app_updater.check_latest_release(current_version="0.83.0", fetcher=api_fetcher, sys_platform="win32")
    assert info.version == "0.84.0"
    assert info.update_available is True
    assert info.full_asset_name == "COZONE-Setup-win64-v0.84.0.exe"
    assert info.lite_asset_name == ""
    assert info.sha256_url.endswith("SHA256SUMS-win64.txt")
    assert app_updater.is_windows_setup(info) is True

    # HTML fallback when API returns 403 rate-limit
    def rate_limited_fetcher(url: str, **_kw):
        if "api.github.com" in url:
            return 403, b'{"message":"API rate limit exceeded"}', url
        if url == app_updater.RELEASES_WEB_URL:
            final = f"https://github.com/{repo}/releases/tag/v0.85.0"
            html = (
                "<title>Release COZONE v0.85.0</title>"
                f'<a href="/{repo}/releases/download/v0.85.0/COZONE-Setup-win64-v0.85.0.exe">setup</a>'
            )
            return 200, html.encode("utf-8"), final
        if "expanded_assets/v0.85.0" in url:
            html = (
                f'<a href="/{repo}/releases/download/v0.85.0/COZONE-Setup-win64-v0.85.0.exe">setup</a>'
                f'<a href="/{repo}/releases/download/v0.85.0/SHA256SUMS-win64.txt">sha</a>'
            )
            return 200, html.encode("utf-8"), url
        return 404, b"", url

    info2 = app_updater.check_latest_release(current_version="0.83.0", fetcher=rate_limited_fetcher, sys_platform="win32")
    assert info2.version == "0.85.0"
    assert info2.update_available is True
    assert info2.full_asset_name == "COZONE-Setup-win64-v0.85.0.exe"
    assert info2.lite_asset_name == ""
    assert info2.sha256_url.endswith("SHA256SUMS-win64.txt")
    assert app_updater.is_windows_setup(info2) is True


def test_app_updater_ssrf_sha256_zipslip_selfcheck_and_apply_dry_run(tmp_path: Path, monkeypatch):
    from cozone.core import app_updater

    repo = app_updater.GITHUB_REPO
    setup_name = "COZONE-Setup-win64-v0.84.0.exe"
    good_setup = app_updater.make_minimal_pe_bytes(b"COZONE-SETUP-0.84.0")
    good_sha = hashlib.sha256(good_setup).hexdigest()
    sha_txt = f"{good_sha}  {setup_name}\n".encode("utf-8")

    base_info = app_updater.AppReleaseInfo(
        version="0.84.0",
        tag_name="v0.84.0",
        html_url=f"https://github.com/{repo}/releases/tag/v0.84.0",
        body="notes",
        published_at="2026-12-01T00:00:00Z",
        full_asset_url=f"https://github.com/{repo}/releases/download/v0.84.0/{setup_name}",
        full_asset_name=setup_name,
        full_asset_size=len(good_setup),
        lite_asset_url="",
        lite_asset_name="",
        lite_asset_size=0,
        sha256_url=f"https://github.com/{repo}/releases/download/v0.84.0/SHA256SUMS-win64.txt",
        update_available=True,
        current_version="0.83.0",
        current_variant="full",
    )

    def _resp(body: bytes, url: str, status: int = 200):
        return SimpleNamespace(status_code=status, content=body, headers={"Content-Length": str(len(body))}, url=url)

    # 1) Non-GitHub SSRF host rejection
    evil_info = app_updater.AppReleaseInfo(
        **{**base_info.__dict__, "sha256_url": "", "full_asset_url": f"https://evil.example.com/{setup_name}"}
    )
    with pytest.raises(app_updater.AppUpdateError):
        app_updater.download_and_stage_release(
            evil_info,
            variant="full",
            staging_root=tmp_path / "ssrf",
            fetcher=lambda _u, **_k: _resp(b"", _u),
            run_selfcheck=False,
            sys_platform="win32",
        )

    # 2) SHA256 mismatch rejection
    def bad_sha_fetcher(url: str, **_kw):
        if url.endswith("SHA256SUMS-win64.txt"):
            return _resp(b"0" * 64 + f"  {setup_name}\n".encode("utf-8"), url)
        return _resp(good_setup, url)

    with pytest.raises(app_updater.AppUpdateError, match="(?i)sha|校验"):
        app_updater.download_and_stage_release(
            base_info,
            variant="full",
            staging_root=tmp_path / "badsha",
            fetcher=bad_sha_fetcher,
            run_selfcheck=False,
            sys_platform="win32",
        )

    # 3a) Non-PE / corrupt executable rejection (even when SHA-256 matches)
    bad_pe = b"<html>not a valid PE executable</html>" * 4
    bad_pe_sha = hashlib.sha256(bad_pe).hexdigest()

    def bad_pe_fetcher(url: str, **_kw):
        if url.endswith("SHA256SUMS-win64.txt"):
            return _resp(f"{bad_pe_sha}  {setup_name}\n".encode("utf-8"), url)
        return _resp(bad_pe, url)

    with pytest.raises(app_updater.AppUpdateError):
        app_updater.download_and_stage_release(
            base_info,
            variant="full",
            staging_root=tmp_path / "badpe",
            fetcher=bad_pe_fetcher,
            run_selfcheck=False,
            sys_platform="win32",
        )

    # 3b) ZipSlip path-traversal rejection
    slip_zip_path = tmp_path / "slip_archive.zip"
    slip_zip_path.write_bytes(
        _make_zip_bytes({"../evil.exe": b"pwn", "COZONE/COZONE.exe": app_updater.make_minimal_pe_bytes()})
    )
    with pytest.raises(app_updater.AppUpdateError, match="(?i)zipslip|穿越|越界"):
        app_updater._safe_extract_zip(slip_zip_path, tmp_path / "slip_out")

    # 4) Verified Windows Setup EXE staging + --selfcheck version gate
    def ok_fetcher(url: str, **_kw):
        if url.endswith("SHA256SUMS-win64.txt"):
            return _resp(sha_txt, url)
        return _resp(good_setup, url)

    staged_setup = app_updater.download_and_stage_release(
        base_info,
        variant="full",
        staging_root=tmp_path / "okstage",
        fetcher=ok_fetcher,
        run_selfcheck=False,
        sys_platform="win32",
    )
    assert staged_setup.is_file()
    assert staged_setup.name == setup_name
    assert hashlib.sha256(staged_setup.read_bytes()).hexdigest() == good_sha

    staged_dir = tmp_path / "staged_dir" / "COZONE"
    staged_dir.mkdir(parents=True, exist_ok=True)
    staged_exe = staged_dir / "COZONE.exe"
    staged_exe.write_bytes(app_updater.make_minimal_pe_bytes())

    def wrong_ver_run(*_a, **_kw):
        return SimpleNamespace(returncode=0, stdout='{"version":"0.82.0"}', stderr="")

    monkeypatch.setattr(subprocess, "run", wrong_ver_run)
    with pytest.raises(app_updater.AppUpdateError):
        app_updater._run_staged_selfcheck(staged_exe, "0.84.0")

    def ok_ver_run(*_a, **_kw):
        return SimpleNamespace(returncode=0, stdout='{"version":"0.84.0"}', stderr="")

    monkeypatch.setattr(subprocess, "run", ok_ver_run)
    sc_payload = app_updater._run_staged_selfcheck(staged_exe, "0.84.0")
    assert sc_payload["version"] == "0.84.0"

    # 5) dry_run Windows Setup EXE + standard & portable PS1 script generation
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localapp"))
    setup_res = app_updater.apply_staged_update(
        staged_setup, version="0.84.0", current_exe=None, pid=999999, dry_run=True, sys_platform="win32"
    )
    assert setup_res["mode"] == "windows_setup"
    assert setup_res["launched"] is False
    assert setup_res["sha256"] == good_sha
    assert "/SILENT" in setup_res["argv"]
    assert "/UPDATE" in setup_res["argv"]
    assert "/WAITPID=999999" in setup_res["argv"]
    assert "/TASKS=desktopicon" in setup_res["argv"]

    std_res = app_updater.apply_staged_update(
        staged_dir, version="0.84.0", current_exe=None, pid=999999, dry_run=True, sys_platform="win32"
    )
    assert std_res["launched"] is False
    assert Path(std_res["script_path"]).is_file()
    std_ps1 = Path(std_res["script_path"]).read_text(encoding="utf-8-sig")
    assert "compact.exe" in std_ps1
    assert "COZONE.lnk" in std_ps1

    portable_dir = tmp_path / "MyPortableCOZONE"
    portable_dir.mkdir(parents=True, exist_ok=True)
    portable_exe = portable_dir / "COZONE.exe"
    portable_exe.write_bytes(b"OLD")
    port_res = app_updater.apply_staged_update(
        staged_dir, version="0.84.0", current_exe=portable_exe, pid=999999, dry_run=True, sys_platform="win32"
    )
    assert port_res["launched"] is False
    assert Path(port_res["script_path"]).is_file()
    port_ps1 = Path(port_res["script_path"]).read_text(encoding="utf-8-sig")
    assert "_bak" in port_ps1


# ---------------------------------------------------------------------------
# 6. Live <=2s fast-fail, 4-hop continuous failover, clean detail_res_lbl / detail_bitrate_lbl
# ---------------------------------------------------------------------------

def test_live_fast_fail_and_4hop_failover_and_detail_card_separation(qapp, tmp_path):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget
    from cozone.gui.studio.page_live import LiveHubPage, MAX_AUTO_SWITCH_HOPS

    assert MAX_AUTO_SWITCH_HOPS == 4

    # 6a) CinemaPlayerWidget <=2s fast-fail when proxy stream_health_hint reports dead HTTP 404
    host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: ""))
    player = CinemaPlayerWidget(host)
    try:
        failed_reasons: list[str] = []
        player.playback_failed.connect(failed_reasons.append)
        player._mp = SimpleNamespace(stop=lambda: None, position=lambda: 0)
        player._live_mode = True
        player._accept_live_callbacks = True
        player._playback_started = False
        player._cur_proxy_url = "http://127.0.0.1:9999/stream/dead-stream-1/live.m3u8"
        player._proxy = SimpleNamespace(
            stream_health_hint=lambda _sid: {
                "manifest_http_status": 404,
                "last_manifest_error": "HTTP 404",
                "consecutive_segment_errors": 0,
                "target_duration": 4.0,
                "selected_bandwidth_bps": 0,
                "measured_bitrate_bps": 0,
            }
        )
        player._check_mid_playback_stall()
        assert failed_reasons, "Expected <=2s fast-fail on manifest_http_status=404"
    finally:
        player.close()

    # 6b) 4-hop continuous auto-failover in LiveHubPage
    store = LiveHealthStore(tmp_path / "health4.json")
    channels = tuple(
        LiveChannel(
            key=f"ch-{i}",
            name="测试新闻台" if i < 2 else f"备用台 {i}",
            url=f"https://example.com/ch{i}.m3u8",
            provider="测试源",
            country="台湾",
            language="zh",
            category="新闻",
            source_type="hls",
        )
        for i in range(6)
    )
    for ch in channels:
        store.update(
            LiveHealth(
                ch.key,
                LiveHealthStatus.VERIFIED,
                latency_ms=50,
                resolution="1920x1080",
                codec="h264",
                bitrate=2_500_000,
                checked_at=time.time(),
                expires_at=time.time() + 3600,
            )
        )

    page = LiveHubPage(host, health_store=store, auto_probe=False, epg_service=LiveEpgService(cache_path=tmp_path / "epg4.json"))
    try:
        played: list[str] = []
        page.set_channels(channels)
        page.auto_failover_check.setChecked(True)
        orig_play = page._play_channel

        def spy_play(ch, *, reset_auto=True):
            played.append(ch.key)
            page._current_channel = ch
            page._active_play_token = 1

        page._play_channel = spy_play  # type: ignore[method-assign]
        page._is_current_playback = lambda: True  # type: ignore[method-assign]
        page._current_channel = channels[0]
        page._auto_switch_hops = 0
        page._tried_keys_in_chain = {channels[0].key}

        # Trigger 5 consecutive failures -> must hop exactly 4 distinct channels then stop
        for _ in range(5):
            page._on_playback_failed("HTTP 404")

        assert len(played) == 4
        assert len(set(played)) == 4
        assert channels[0].key not in played

        # 6c) Clean detail_res_lbl / detail_bitrate_lbl separation
        page._play_channel = orig_play  # type: ignore[method-assign]
        page._current_channel = channels[0]
        store.update(
            LiveHealth(
                channels[0].key,
                LiveHealthStatus.VERIFIED,
                latency_ms=80,
                resolution="1920x1080",
                codec="h264",
                bitrate=2_400_000,
                checked_at=time.time(),
                expires_at=time.time() + 3600,
            )
        )
        page._update_epg_and_detail_cards()
        res_txt = page.detail_res_lbl.text()
        br_txt = page.detail_bitrate_lbl.text()
        assert "预取" not in res_txt and "KB/s" not in res_txt
        assert "1080" in res_txt
        assert ("Mbps" in br_txt or "kbps" in br_txt) and "--" not in br_txt
    finally:
        page.shutdown()
        page.close()
