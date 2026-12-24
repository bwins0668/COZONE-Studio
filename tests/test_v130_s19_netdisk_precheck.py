"""v1.3.0 S19 tests: Share-link validity precheck (6 netdisks + LRU + SSRF), one-click 隐藏已失效 toggle,
37 silent-except elimination, retired music-player cleanup, and 2-theme WCAG AA contrast."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from cozone.core.aggregation_models import CatalogItem, ProviderInfo, SearchPage
from cozone.core.netdisk_search_models import (
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    NetdiskHit,
)
from cozone.core.netdisk_search_store import (
    NetdiskSourceStore,
    curated_netdisk_source_presets,
    default_netdisk_sources,
)
from cozone.core.netdisk_source_health import (
    SHARE_LINK_STATUS_EXPIRED,
    SHARE_LINK_STATUS_LABELS,
    SHARE_LINK_STATUS_UNKNOWN,
    SHARE_LINK_STATUS_VALID,
    SHARE_LINK_STATUS_VALID_WITH_PWD,
    ShareLinkPrecheckCache,
    ShareLinkPrecheckResult,
    clear_share_link_precheck_cache,
    detect_share_link_platform,
    probe_share_link_status,
    probe_share_links_batch,
    validate_public_share_url,
)
from cozone.gui.studio.discover_admission import wcag_contrast_ratio
from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget
from cozone.gui.studio.page_discover import DiscoverHubPage
from cozone.gui.studio.theme import STUDIO_THEMES, resolved_tokens, studio_theme
from tests import qt_helpers
from tests.test_v091_copy_guard import brand_violations, hype_violations, tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 5) -> None:
    for _ in range(ticks):
        qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, *, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush(qapp, 2)
        if predicate():
            return True
        time.sleep(0.015)
    _flush(qapp, 3)
    return bool(predicate())


def _make_stub_host(tmp_path: Path):
    toasts: list[str] = []
    return SimpleNamespace(
        toasts=toasts,
        toast_requested=SimpleNamespace(emit=toasts.append),
        tasks_updated=SimpleNamespace(emit=lambda: None),
        _tasks_dirty=False,
        s=SimpleNamespace(
            captions=False,
            out_dir=str(tmp_path),
            proxy_for=lambda _k: None,
            cookie_spec=lambda _p: "",
            cookie_choice=lambda _p: SimpleNamespace(mode="none"),
            reserve_gb=lambda: 1.0,
        ),
        sched=SimpleNamespace(admit=lambda *_a, **_kw: SimpleNamespace(created=True, task_id="t_s19")),
        proxy_manager=lambda: SimpleNamespace(acquire=lambda: None),
        admit_text=lambda *_a, **_kw: (1, 0, []),
    )


# ====================================================================== 1. Static Hygiene & 40-Source Preservation
def test_zero_bare_except_exception_pass_and_copy_hex_hygiene() -> None:
    targets = (
        "cozone/gui/studio/page_discover.py",
        "cozone/gui/studio/netdisk_search_widget.py",
        "cozone/core/netdisk_search_adapters.py",
        "cozone/core/netdisk_source_health.py",
    )
    for rel in targets:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        bad_handlers: list[tuple[int, str]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                is_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                typ = ast.unparse(node.type) if node.type else "bare"
                if is_pass and typ in ("Exception", "BaseException", "bare"):
                    bad_handlers.append((node.lineno, typ))
        assert bad_handlers == [], f"{rel} still contains silent except-pass blocks: {bad_handlers}"

    for gui_rel in ("cozone/gui/studio/page_discover.py", "cozone/gui/studio/netdisk_search_widget.py"):
        src = (REPO_ROOT / gui_rel).read_text(encoding="utf-8")
        assert _HEX_RE.findall(src) == [], f"Hardcoded #hex color found in {gui_rel}"
        assert "setParent(None)" not in src, f"Bare setParent(None) found in {gui_rel}"
        tree = ast.parse(src)
        short_rel = gui_rel.replace("cozone/gui/", "")
        assert tooltip_violations(short_rel, tree) == [], f"Tooltip >20 chars in {gui_rel}"
        assert hype_violations(short_rel, tree) == [], f"Banned hype word in {gui_rel}"
        assert brand_violations(short_rel, tree) == [], f"Banned brand literal in {gui_rel}"

    # Verify all 30+10 pre-configured netdisk sources remain intact
    defaults = default_netdisk_sources()
    curated = curated_netdisk_source_presets()
    assert len(defaults) == 30
    assert len(curated) == 10
    assert len({s.id for s in (*defaults, *curated)}) == 40


# ====================================================================== 2. 6-Platform Share-Link Precheck & LRU Cache
@pytest.mark.parametrize(
    ("url", "expected_platform"),
    [
        ("https://pan.baidu.com/s/1AbCdEfGh", "baidu"),
        ("https://pan.quark.cn/s/987654abcdef", "quark"),
        ("https://www.alipan.com/s/AliShare001", "aliyun"),
        ("https://www.aliyundrive.com/s/AliOld002", "aliyun"),
        ("https://drive.uc.cn/s/UcShare003", "uc"),
        ("https://cloud.189.cn/t/TianyiShare004", "cloud189"),
        ("https://115.com/s/sw3abcde115", "115"),
        ("https://115cdn.com/s/sw3cdn115", "115"),
        ("https://anxia.com/s/sw3anxia115", "115"),
    ],
)
def test_detect_share_link_platform_covers_all_six_major_netdisks(url: str, expected_platform: str) -> None:
    assert detect_share_link_platform(url) == expected_platform


def test_probe_share_link_status_classifies_six_platforms_into_four_verdicts() -> None:
    clear_share_link_precheck_cache()
    cache = ShareLinkPrecheckCache(max_entries=64)

    def _mock_fetcher(url: str, **_kw):
        if "baidu.com/s/1alive" in url:
            return 200, "<html><title>百度网盘-资料包.zip</title><div>yunData file_list</div></html>", url
        if "baidu.com/s/1needpwd" in url:
            return 200, "<html><body>请输入提取码</body></html>", "https://pan.baidu.com/share/init?surl=needpwd"
        if "baidu.com/s/1dead" in url:
            return 200, "<html><body>啊哦，你来晚了，分享的文件已经被取消了</body></html>", url
        if "quark.cn/s/qkalive" in url:
            return 200, "<html><title>夸克网盘分享</title><div>share_title 4K电影</div></html>", url
        if "quark.cn/s/qkdead" in url:
            return 200, '{"status":404,"code":41008,"message":"share expired"}', url
        if "alipan.com/s/alipwd" in url:
            return 200, '{"code":"ShareLink.InvalidPassword","has_pwd":true}', url
        if "alipan.com/s/alidead" in url:
            return 200, '{"code":"ShareLink.Expired","message":"share cancelled"}', url
        if "drive.uc.cn/s/ucalive" in url:
            return 200, "<html><title>UC网盘分享</title><div>正常分享内容</div></html>", url
        if "cloud.189.cn/t/tyneedpwd" in url:
            return 200, '{"res_code":0,"isNeedAccessCode":1,"fileName":"电子书合集"}', url
        if "cloud.189.cn/t/tydead" in url:
            return 200, '{"res_code":"ShareNotFound","res_message":"该分享已失效"}', url
        if "115.com/s/sw115alive" in url:
            return 200, "<html><title>115网盘分享</title><div>snap_id 纪录片合集</div></html>", url
        if "115.com/s/sw115pwd" in url:
            return 200, '{"state":false,"errno":4100008,"error":"请输入访问码"}', url
        if "115.com/s/sw115dead" in url:
            return 200, '{"state":false,"errno":4100010,"error":"访问链接已失效"}', url
        if "404.example" in url:
            return 404, "Not Found", url
        if "captcha" in url:
            return 403, "<html>Cloudflare Turnstile 人机验证</html>", url
        if "503" in url:
            return 503, "Service Unavailable", url
        return 200, "", url

    # Valid (有效)
    r_bd_ok = probe_share_link_status("https://pan.baidu.com/s/1alive", fetcher=_mock_fetcher, cache=cache)
    assert r_bd_ok.platform == "baidu" and r_bd_ok.status == SHARE_LINK_STATUS_VALID and r_bd_ok.label == "有效"

    r_uc_ok = probe_share_link_status("https://drive.uc.cn/s/ucalive", fetcher=_mock_fetcher, cache=cache)
    assert r_uc_ok.platform == "uc" and r_uc_ok.status == SHARE_LINK_STATUS_VALID and r_uc_ok.label == "有效"

    r_115_ok = probe_share_link_status("https://115.com/s/sw115alive", fetcher=_mock_fetcher, cache=cache)
    assert r_115_ok.platform == "115" and r_115_ok.status == SHARE_LINK_STATUS_VALID and r_115_ok.label == "有效"

    # Valid with password (含提取码) — both server-prompted and explicit/embedded password
    r_bd_pwd = probe_share_link_status("https://pan.baidu.com/s/1needpwd", fetcher=_mock_fetcher, cache=cache)
    assert r_bd_pwd.status == SHARE_LINK_STATUS_VALID_WITH_PWD and r_bd_pwd.label == "含提取码"

    r_qk_pwd = probe_share_link_status(
        "https://pan.quark.cn/s/qkalive#提取码:qk88", fetcher=_mock_fetcher, cache=cache
    )
    assert r_qk_pwd.platform == "quark" and r_qk_pwd.status == SHARE_LINK_STATUS_VALID_WITH_PWD and r_qk_pwd.label == "含提取码"

    r_ali_pwd = probe_share_link_status("https://www.alipan.com/s/alipwd", fetcher=_mock_fetcher, cache=cache)
    assert r_ali_pwd.platform == "aliyun" and r_ali_pwd.status == SHARE_LINK_STATUS_VALID_WITH_PWD and r_ali_pwd.label == "含提取码"

    r_ty_pwd = probe_share_link_status("https://cloud.189.cn/t/tyneedpwd", fetcher=_mock_fetcher, cache=cache)
    assert r_ty_pwd.platform == "cloud189" and r_ty_pwd.status == SHARE_LINK_STATUS_VALID_WITH_PWD and r_ty_pwd.label == "含提取码"

    r_115_pwd = probe_share_link_status("https://115.com/s/sw115pwd", fetcher=_mock_fetcher, cache=cache)
    assert r_115_pwd.platform == "115" and r_115_pwd.status == SHARE_LINK_STATUS_VALID_WITH_PWD and r_115_pwd.label == "含提取码"

    # Expired (已失效) — even when a passcode is supplied!
    for exp_url, exp_plat in (
        ("https://pan.baidu.com/s/1dead", "baidu"),
        ("https://pan.quark.cn/s/qkdead", "quark"),
        ("https://www.alipan.com/s/alidead", "aliyun"),
        ("https://cloud.189.cn/t/tydead", "cloud189"),
        ("https://115.com/s/sw115dead", "115"),
    ):
        r_exp = probe_share_link_status(exp_url, password="ab12", fetcher=_mock_fetcher, cache=cache)
        assert r_exp.platform == exp_plat
        assert r_exp.status == SHARE_LINK_STATUS_EXPIRED and r_exp.label == "已失效"

    # Unknown (待验) — 403 captcha, 503, empty 200
    for unk_url in (
        "https://pan.baidu.com/s/1captcha",
        "https://pan.quark.cn/s/503err",
        "https://drive.uc.cn/s/empty",
    ):
        r_unk = probe_share_link_status(unk_url, fetcher=_mock_fetcher, cache=cache)
        assert r_unk.status == SHARE_LINK_STATUS_UNKNOWN and r_unk.label == "待验"


def test_probe_share_link_status_lru_cache_hit_eviction_and_ttl() -> None:
    cache = ShareLinkPrecheckCache(max_entries=2, valid_ttl_s=60.0, expired_ttl_s=60.0)
    calls: list[str] = []

    def _counting_fetcher(url: str, **_kw):
        calls.append(url)
        return 200, "<html><title>有效分享</title><div>file_list</div></html>", url

    # First call hits network; second call serves from LRU cache (0 extra calls)
    r1 = probe_share_link_status("https://pan.quark.cn/s/lruA", fetcher=_counting_fetcher, cache=cache, now=1000.0)
    r2 = probe_share_link_status("https://pan.quark.cn/s/lruA", fetcher=_counting_fetcher, cache=cache, now=1010.0)
    assert r1.from_cache is False and r2.from_cache is True
    assert len(calls) == 1

    # Insert B and C (max_entries=2): A gets promoted by r2, wait: inserting B keeps [A, B],
    # reading A promotes A to MRU -> [B, A], inserting C evicts B (LRU)!
    probe_share_link_status("https://pan.quark.cn/s/lruB", fetcher=_counting_fetcher, cache=cache, now=1011.0)
    probe_share_link_status("https://pan.quark.cn/s/lruA", fetcher=_counting_fetcher, cache=cache, now=1012.0)
    assert len(calls) == 2
    probe_share_link_status("https://pan.quark.cn/s/lruC", fetcher=_counting_fetcher, cache=cache, now=1013.0)
    assert len(cache) == 2 and len(calls) == 3

    # A is still cached; B was evicted and must re-fetch
    r_a_still = probe_share_link_status("https://pan.quark.cn/s/lruA", fetcher=_counting_fetcher, cache=cache, now=1014.0)
    assert r_a_still.from_cache is True and len(calls) == 3
    r_b_evicted = probe_share_link_status("https://pan.quark.cn/s/lruB", fetcher=_counting_fetcher, cache=cache, now=1015.0)
    assert r_b_evicted.from_cache is False and len(calls) == 4

    # TTL expiration forces fresh probe
    r_b_expired_ttl = probe_share_link_status(
        "https://pan.quark.cn/s/lruB", fetcher=_counting_fetcher, cache=cache, now=1200.0
    )
    assert r_b_expired_ttl.from_cache is False and len(calls) == 5


def test_probe_share_link_status_enforces_strict_ssrf_public_ip_validation() -> None:
    cache = ShareLinkPrecheckCache(max_entries=16)
    called: list[str] = []

    def _forbidden_fetcher(url: str, **_kw):
        called.append(url)
        return 200, "<html>should never be reached</html>", url

    blocked_urls = (
        "http://127.0.0.1/s/1secret",
        "http://127.1/s/1short",
        "http://2130706433/s/1decimal",
        "http://0x7f000001/s/1hex",
        "http://10.0.0.8/s/1rfc1918",
        "http://172.16.5.4/s/1rfc1918",
        "http://192.168.1.10/s/1lan",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.5/s/1cgnat",
        "http://[::1]/s/1v6loop",
        "http://[::ffff:127.0.0.1]/s/1v4mapped",
        "http://[fe80::1]/s/1linklocal",
        "http://localhost:8080/s/1local",
        "http://nas.internal/s/1internal",
        "file:///C:/Windows/win.ini",
        "ftp://pan.baidu.com/s/1ftp",
    )
    for bad in blocked_urls:
        ok, reason = validate_public_share_url(bad, resolve_dns=False)
        assert ok is False and reason
        res = probe_share_link_status(bad, fetcher=_forbidden_fetcher, cache=cache)
        assert res.status == SHARE_LINK_STATUS_UNKNOWN and res.label == "待验"
    assert called == [], f"SSRF-blocked URLs must NEVER invoke fetcher, called={called}"

    # DNS rebinding to private IP must also be blocked before fetcher runs
    res_rebind = probe_share_link_status(
        "https://pan.baidu.com/s/1rebind",
        fetcher=_forbidden_fetcher,
        cache=cache,
        dns_resolver=lambda _host: ["127.0.0.1"],
    )
    assert res_rebind.status == SHARE_LINK_STATUS_UNKNOWN
    assert "SSRF" in res_rebind.reason
    assert called == []

    # Public URL whose fetcher redirects to loopback must be rejected too
    def _evil_redirect_fetcher(url: str, **_kw):
        return 200, "<html>secret admin</html>", "http://127.0.0.1:8080/admin"

    res_redir = probe_share_link_status(
        "https://pan.quark.cn/s/evilredir",
        fetcher=_evil_redirect_fetcher,
        cache=cache,
    )
    assert res_redir.status == SHARE_LINK_STATUS_UNKNOWN and "SSRF" in res_redir.reason


def test_probe_share_links_batch_bounded_and_polite() -> None:
    cache = ShareLinkPrecheckCache(max_entries=32)
    hits = [
        NetdiskHit(platform="baidu", title=f"资源 {i}", url=f"https://pan.baidu.com/s/1batch{i}")
        for i in range(6)
    ]
    timestamps: list[float] = []

    def _mock_fetch(url: str, **_kw):
        timestamps.append(time.monotonic())
        return 200, "<html><title>有效分享</title><div>file_list</div></html>", url

    # Bounded to max_items=3 with polite spacing
    res = probe_share_links_batch(
        hits,
        max_items=3,
        max_workers=2,
        fetcher=_mock_fetch,
        cache=cache,
        polite_interval_s=0.04,
    )
    assert len(res) == 3
    assert all(v.status == SHARE_LINK_STATUS_VALID for v in res.values())
    assert len(timestamps) == 3
    timestamps.sort()
    assert (timestamps[-1] - timestamps[0]) >= 0.06


# ====================================================================== 3. Widget Precheck + One-Click 「隐藏已失效」 Toggle + 2-Theme Contrast
def test_netdisk_widget_background_precheck_and_one_click_hide_expired_toggle(app, tmp_path: Path) -> None:
    store = NetdiskSourceStore(tmp_path)
    w = NetdiskSearchWidget(store=store, embedded_in_discover=True)
    try:
        hits = [
            NetdiskHit(platform="baidu", title="百度有效资源", url="https://pan.baidu.com/s/1wbdok", source_name="S1"),
            NetdiskHit(
                platform="quark",
                title="夸克含码资源",
                url="https://pan.quark.cn/s/wqkcode",
                password="qk88",
                source_name="S1",
            ),
            NetdiskHit(platform="aliyun", title="阿里失效资源", url="https://www.alipan.com/s/walidead", source_name="S2"),
            NetdiskHit(platform="uc", title="UC失效资源", url="https://drive.uc.cn/s/wucdead", source_name="S2"),
            NetdiskHit(platform="cloud189", title="天翼有效资源", url="https://cloud.189.cn/t/wtyok", source_name="S3"),
            NetdiskHit(platform="115", title="115待验资源", url="https://115.com/s/w115unk", source_name="S4"),
        ]
        w.set_hits(hits)
        assert w.hide_expired_btn.isChecked() is True
        assert w.hide_expired_btn.text() == "隐藏已失效"

        def _widget_fetcher(url: str, **_kw):
            if "1wbdok" in url:
                return 200, "<html><title>百度有效</title><div>yunData</div></html>", url
            if "wqkcode" in url:
                return 200, "<html><title>夸克分享</title><div>share_title</div></html>", url
            if "walidead" in url:
                return 200, '{"code":"ShareLink.Expired"}', url
            if "wucdead" in url:
                return 404, "Not Found", url
            if "wtyok" in url:
                return 200, "<html><title>天翼云盘</title><div>shareId</div></html>", url
            return 429, "rate limited", url

        done_summaries: list[dict] = []
        w.precheck_finished.connect(done_summaries.append)
        assert w.start_background_precheck(fetcher=_widget_fetcher, polite_interval_s=0.0) is True
        assert _wait_until(app, lambda: bool(done_summaries), timeout_s=3.0)

        summary = done_summaries[-1]
        assert summary[SHARE_LINK_STATUS_VALID] == 2
        assert summary[SHARE_LINK_STATUS_VALID_WITH_PWD] == 1
        assert summary[SHARE_LINK_STATUS_EXPIRED] == 2
        assert summary[SHARE_LINK_STATUS_UNKNOWN] == 1

        # With 「隐藏已失效」 checked (default), 2 expired rows are hidden -> 4 visible rows
        assert w.table.rowCount() == 4
        assert "隐藏已失效 (2)" == w.hide_expired_btn.text()
        visible_statuses = {w.table.item(r, 5).text() for r in range(w.table.rowCount())}
        assert visible_statuses == {"有效", "含提取码", "待验"}
        assert "已失效" not in visible_statuses

        # One-click toggle OFF -> all 6 rows appear including 「已失效」, combo synced to "all"
        w.hide_expired_btn.click()
        _flush(app)
        assert w.hide_expired_btn.isChecked() is False
        assert w.validity_combo.currentData() == "all"
        assert w.table.rowCount() == 6
        all_statuses = {w.table.item(r, 5).text() for r in range(w.table.rowCount())}
        assert all_statuses == {"有效", "含提取码", "已失效", "待验"}

        # One-click toggle ON -> expired rows immediately hidden again, combo synced to "hide_expired"
        w.hide_expired_btn.click()
        _flush(app)
        assert w.hide_expired_btn.isChecked() is True
        assert w.validity_combo.currentData() == "hide_expired"
        assert w.table.rowCount() == 4

        # Verify WCAG AA >= 4.5:1 across obsidian & alabaster for hide_expired_btn and all 4 precheck statuses
        w.hide_expired_btn.click()  # show all 4 status colors in table
        orig_theme = studio_theme.name
        try:
            for th in STUDIO_THEMES:
                studio_theme.apply(th, app=app)
                _flush(app, 3)
                toks = resolved_tokens(th, studio_theme.accent_key)
                for pair_name, (fg, bg) in w.theme_contrast_pairs().items():
                    ratio = wcag_contrast_ratio(fg, bg)
                    assert ratio >= 4.5, f"{th} NetdiskSearchWidget.{pair_name}: {fg} on {bg} = {ratio:.2f} < 4.5"
                for row in range(w.table.rowCount()):
                    fg_col = w.results_model.data(w.results_model.index(row, 5), Qt.ForegroundRole)
                    assert isinstance(fg_col, QColor)
                    for bg_key in ("surface", "card", "card2"):
                        ratio = wcag_contrast_ratio(fg_col, toks[bg_key])
                        assert ratio >= 4.5, f"{th} row={row} col=5 contrast {ratio:.2f} < 4.5 on {bg_key}"
        finally:
            studio_theme.apply(orig_theme, app=app)
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app)


# ====================================================================== 4. Retired Music-Player Cleanup in DiscoverHubPage
class _FakeMusicCtrl(QWidget):
    search_finished = Signal(int, object)
    detail_finished = Signal(int, str, object)
    failed = Signal(int, str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.generation = 0
        self.state = "idle"
        self.proxy = None
        self.registry = None
        self.provider_infos = (ProviderInfo(id="qing_tx", name="QQ音乐", kind="music"),)

    def search(self, query: str, *, provider_ids=()):
        self.generation += 1
        self.state = "running"

    def emit_items(self, items: list[CatalogItem]) -> None:
        self.state = "finished"
        self.search_finished.emit(self.generation, (SearchPage(provider_id="qing_tx", items=tuple(items)),))

    def cancel(self) -> None:
        self.generation += 1
        self.state = "idle"

    def close(self) -> None:
        self.state = "idle"


def test_discover_music_retires_inline_playback_and_routes_to_aggregate_music_downloader(
    app, tmp_path: Path
) -> None:
    from cozone.gui.music_workspace import MusicWorkspace

    host = _make_stub_host(tmp_path)
    page = DiscoverHubPage(host)
    routed_queries: list[str] = []
    radar_clicks: list[bool] = []
    page.music_search_requested.connect(routed_queries.append)
    page.open_music_radar_requested.connect(lambda: radar_clicks.append(True))

    ctrl = _FakeMusicCtrl(page)
    container = page.stack.widget(2)
    lay = container.layout()
    while lay.count():
        old = lay.takeAt(0).widget()
        if old is not None:
            old.hide()
            old.deleteLater()
    mw = MusicWorkspace(
        container,
        controller=ctrl,
        confirm_downloads=lambda _sel: True,
        connection_presets=(),
        embedded_in_discover=True,
    )
    lay.addWidget(mw, 1)
    page._built["music"] = True
    page._widgets["music"] = mw
    page._collection_ctrls["music"] = ctrl
    page._controllers.append(ctrl)
    mw.results_updated.connect(lambda _n, wk=mw: page._on_music_workspace_results_updated(wk))
    page._bind_collection_controller_signals("music", mw, ctrl)
    page._rebind_music_discovery_triggers(mw)

    try:
        page.resize(1260, 830)
        page.show()
        page.ensure_tab("music")
        _flush(app)

        # Retired wording gone, retired inline player hidden while API attribute preserved
        assert "私人 HiFi 雷达" not in page.state_message_lbl.text()
        assert page.music_workspace() is mw
        assert hasattr(mw, "player")
        assert mw.player.isHidden()

        items = [
            CatalogItem(
                provider_id="qing_tx",
                item_id="trk_1",
                kind="music",
                title="渡口 (24bit/96kHz)",
                creators=("蔡琴",),
                album="民歌蔡琴",
                duration=248,
                formats=("FLAC 24bit/96kHz",),
            )
        ]
        page.search_keyword("渡口", tab="music")
        ctrl.emit_items(items)
        _flush(app, 6)

        # Column 5 header & button re-targeted from retired 播放 -> 下载器 / 去下载
        assert mw.results_table.horizontalHeaderItem(5).text() == "下载器"
        row_btn = mw.results_table.cellWidget(0, 5)
        assert isinstance(row_btn, QPushButton)
        assert row_btn.text() == "去下载"
        assert len(re.sub(r"\s+", "", row_btn.toolTip())) <= 20

        # Clicking row button routes to Pure Aggregate Music Downloader via music_search_requested
        row_btn.click()
        assert routed_queries[-1] == "蔡琴 渡口 (24bit/96kHz)"
        assert mw.player.playing is False

        # Calling legacy mw.play(key) or double-click also cleanly routes to downloader without playback
        mw._row_double_clicked(0, 0)
        assert len(routed_queries) == 2
        assert routed_queries[-1] == "蔡琴 渡口 (24bit/96kHz)"
        assert mw.player.playing is False

        # Existing open_music_radar_requested signal preserved on music_radar_btn
        page.music_radar_btn.click()
        assert radar_clicks == [True]

        # Zero clipping at 1260x830
        crect = QRect(0, 0, page.width(), page.height())
        for w_chk in (page.page_header, page.search_toolbar, page.music_hifi_bar, page.music_radar_btn):
            if not w_chk.isVisibleTo(page):
                continue
            tl = w_chk.mapTo(page, QPoint(0, 0))
            assert crect.contains(QRect(tl, w_chk.size()))
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)
