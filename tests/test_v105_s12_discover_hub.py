"""S12 tests: DiscoverHub 4-tab generation isolation, leave-cancel resume, 4-state CTAs, honest admission receipts & 4-theme WCAG layout."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, QRect, Signal
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QWidget

from cozone.core import bt_policy
from cozone.core.netdisk_search_models import NetdiskHit
from cozone.core.resource_models import ResourceHit
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests import qt_helpers


@pytest.fixture
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def _make_stub_host(admit_fn=None):
    toasts: list[str] = []

    class _StubHost:
        def __init__(self):
            self.toasts = toasts
            self.toast_requested = SimpleNamespace(emit=toasts.append)
            self.tasks_updated = SimpleNamespace(emit=lambda: None)
            self._tasks_dirty = False
            self.s = SimpleNamespace(
                captions=False,
                out_dir="",
                proxy_for=lambda _k: None,
                cookie_spec=lambda _p: "",
                cookie_choice=lambda _p: SimpleNamespace(mode="none"),
                reserve_gb=lambda: 1.0,
            )
            self.sched = SimpleNamespace(admit=lambda *_a, **_kw: SimpleNamespace(created=True, task_id="t_1"))
            self._admit_fn = admit_fn

        def proxy_manager(self):
            return SimpleNamespace(acquire=lambda: None)

        def admit_text(self, text, **kwargs):
            if callable(self._admit_fn):
                return self._admit_fn(text, **kwargs)
            admissions = kwargs.get("admissions")
            if isinstance(admissions, list):
                admissions.append(SimpleNamespace(task_id="task_ok_1", created=True))
            return 1, 0, []

    return _StubHost()


class _FakeTabWidget(QWidget):
    def __init__(self, tab_key: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.tab_key = tab_key
        self.keyword = QLineEdit(self)
        self.search_calls: list[str] = []
        self.cancel_calls: int = 0
        self.sources_opened: int = 0
        self.items: list[str] = []
        self.fail_with: Exception | None = None

    def start_search(self) -> None:
        self.search_calls.append(self.keyword.text().strip())
        if self.fail_with is not None:
            raise self.fail_with

    def cancel_search(self) -> None:
        self.cancel_calls += 1

    def open_sources_dialog(self) -> None:
        self.sources_opened += 1


def _attach_fake_tabs(page) -> dict[str, _FakeTabWidget]:
    tabs: dict[str, _FakeTabWidget] = {}
    for key in ("magnet", "netdisk", "music", "ebooks"):
        w = _FakeTabWidget(key, page)
        page._built[key] = True
        page._widgets[key] = w
        tabs[key] = w
    return tabs


def test_generation_isolation_drops_stale_callbacks_across_all_4_tabs(app):
    from cozone.gui.studio.page_discover import DiscoverHubPage

    host = _make_stub_host()
    page = DiscoverHubPage(host)
    tabs = _attach_fake_tabs(page)
    try:
        for key in ("magnet", "netdisk", "music", "ebooks"):
            page.search_keyword("旧关键词A", tab=key)
            gen1 = page.active_generation(key)
            tok1 = page.active_search_token(key)
            assert tok1 is not None and tok1.active is True
            assert tok1.keyword == "旧关键词A"

            page.search_keyword("新关键词B", tab=key)
            gen2 = page.active_generation(key)
            tok2 = page.active_search_token(key)
            assert gen2 > gen1
            assert tok1.cancelled is True
            assert tok2 is not None and tok2.active is True
            assert tabs[key].cancel_calls >= 1

            # Stale result callback from superseded keyword A must be dropped completely
            mutated = []
            applied_stale = page.apply_search_results(
                key,
                99,
                generation=gen1,
                token=tok1,
                keyword="旧关键词A",
                apply_fn=lambda m=mutated: m.append("stale_item"),
            )
            assert applied_stale is False
            assert mutated == []
            assert page.tab_count(key) != 99
            assert page.tab_state(key) == "searching"
            if key in page._visible_tabs:
                assert "(99)" not in page.seg._buttons[key].text()

            # Stale error callback from superseded keyword A must also be dropped
            err_stale = page.apply_search_error(
                key,
                "HTTPSConnectionPool: proxy connect timeout",
                generation=gen1,
                token=tok1,
                keyword="旧关键词A",
            )
            assert err_stale is False
            assert page.tab_state(key) == "searching"

            # Current generation callback succeeds and updates results & badge
            applied_cur = page.apply_search_results(
                key,
                4,
                generation=gen2,
                token=tok2,
                keyword="新关键词B",
                apply_fn=lambda k=key: tabs[k].items.extend(["b1", "b2", "b3", "b4"]),
            )
            assert applied_cur is True
            assert len(tabs[key].items) == 4
            assert page.tab_count(key) == 4
            assert page.tab_state(key) == "ok"
            if key in page._visible_tabs:
                assert page.seg._buttons[key].text().endswith("(4)")
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_collection_delayed_stale_finished_and_failed_are_dropped(app):
    from cozone.gui.studio.page_discover import DiscoverHubPage

    class _FakeCtrl(QWidget):
        search_finished = Signal(int, object)
        failed = Signal(int, str)

        def __init__(self, parent=None):
            super().__init__(parent)
            self.generation = 0
            self.state = "idle"
            self.cancel_count = 0

        def cancel(self):
            self.cancel_count += 1
            self.generation += 1
            self.state = "idle"

    host = _make_stub_host()
    page = DiscoverHubPage(host)
    try:
        for kind in ("music", "ebooks"):
            ctrl = _FakeCtrl(page)
            w = QWidget(page)
            w.keyword = QLineEdit(w)
            w.items = []
            w.search_calls = []
            w.results_table = SimpleNamespace(rowCount=lambda wk=w: len(wk.items))

            def _do_search(c=ctrl, wk=w):
                c.generation += 1
                c.state = "running"
                wk.search_calls.append(wk.keyword.text().strip())

            w.search = _do_search
            page._built[kind] = True
            page._widgets[kind] = w
            page._collection_ctrls[kind] = ctrl
            page._bind_collection_controller_signals(kind, w, ctrl)

            # Search 1 ("老歌")
            page.search_keyword("老歌", tab=kind)
            rid1 = ctrl.generation
            gen1 = page.active_generation(kind)
            tok1 = page.active_search_token(kind)

            # Search 2 ("新歌") supersedes Search 1 before Search 1's queued signal drains
            page.search_keyword("新歌", tab=kind)
            rid2 = ctrl.generation
            assert rid2 > rid1
            assert ctrl.cancel_count >= 1
            assert tok1.cancelled is True

            # Emit stale failed & search_finished with rid1
            w.items = ["stale_1", "stale_2", "stale_3"]
            ctrl.failed.emit(rid1, "proxy timeout")
            ctrl.search_finished.emit(rid1, [])
            _flush(app, 6)
            assert page.tab_state(kind) == "searching"
            assert page.tab_count(kind) != 3

            # Emit current rid2 completion with 2 real hits
            w.items = ["new_1", "new_2"]
            ctrl.state = "finished"
            ctrl.search_finished.emit(rid2, [])
            _flush(app, 6)
            assert page.tab_state(kind) == "ok"
            assert page.tab_count(kind) == 2
            assert page.active_generation(kind) > gen1
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_hide_event_cancels_inflight_remembers_keyword_and_show_event_surfaces_retry_strip(app):
    from cozone.gui.studio.page_discover import DiscoverHubPage

    host = _make_stub_host()
    page = DiscoverHubPage(host)
    tabs = _attach_fake_tabs(page)
    try:
        page.resize(940, 620)
        page.show()
        _flush(app)

        # Launch federated search across tabs
        page.search_all_tabs("星际穿越")
        gen_before = page.active_generation("netdisk")
        tok_before = page.active_search_token("netdisk")
        assert page.tab_state("netdisk") == "searching"
        assert tok_before is not None and tok_before.active is True

        # Leaving page (hideEvent) cancels all in-flight remote requests & remembers keyword
        page.hide()
        _flush(app)
        assert tok_before.cancelled is True
        assert all(tabs[k].cancel_calls >= 1 for k in ("magnet", "netdisk", "music", "ebooks"))
        assert page.interrupted_keyword() == "星际穿越"
        assert page.tab_state("netdisk") == "interrupted"

        # Late callback after hide must be dropped
        assert page.apply_search_results("netdisk", 7, generation=gen_before, token=tok_before) is False
        assert page.tab_state("netdisk") == "interrupted"

        # Returning to page (showEvent) displays clear "重试" strip with remembered keyword
        page.ensure_tab("netdisk")
        page.show()
        _flush(app)
        assert not page.state_strip.isHidden()
        assert "星际穿越" in page.state_message_lbl.text()
        assert not page.state_retry_btn.isHidden()
        assert page.state_retry_btn.text() == "重试"

        # Clicking "重试" resumes search cleanly with a new generation
        prev_calls = len(tabs["netdisk"].search_calls)
        page.state_retry_btn.click()
        _flush(app)
        assert len(tabs["netdisk"].search_calls) == prev_calls + 1
        assert tabs["netdisk"].search_calls[-1] == "星际穿越"
        assert page.active_generation("netdisk") > gen_before
        assert page.tab_state("netdisk") == "searching"

        # Auto-resume mode: hide then show resumes immediately
        page._auto_resume_on_show = True
        page.hide()
        _flush(app)
        assert page.interrupted_keyword() == "星际穿越"
        calls_before_auto = len(tabs["netdisk"].search_calls)
        page.show()
        _flush(app)
        assert len(tabs["netdisk"].search_calls) == calls_before_auto + 1
        assert page.tab_state("netdisk") == "searching"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_shutdown_cancels_inflight_remembers_keyword_and_drops_late_callbacks(app):
    from cozone.gui.studio.page_discover import DiscoverHubPage

    host = _make_stub_host()
    page = DiscoverHubPage(host)
    tabs = _attach_fake_tabs(page)
    try:
        page.search_keyword("沙丘", tab="ebooks")
        gen = page.active_generation("ebooks")
        tok = page.active_search_token("ebooks")
        assert tok is not None and tok.active is True

        page.shutdown()
        assert tok.cancelled is True
        assert tabs["ebooks"].cancel_calls >= 1
        assert page.interrupted_keyword() == "沙丘"

        # Any late callback after shutdown is dropped safely
        assert page.apply_search_results("ebooks", 5, generation=gen, token=tok) is False
        assert page.apply_search_error("ebooks", "timeout", generation=gen, token=tok) is False
    finally:
        page.close()
        page.deleteLater()
        _flush(app)


def test_four_explicit_states_per_tab_with_ctas(app):
    from cozone.gui.studio.page_discover import DiscoverHubPage

    host = _make_stub_host()
    page = DiscoverHubPage(host)
    tabs = _attach_fake_tabs(page)
    network_signals: list[bool] = []
    bt_signals: list[bool] = []
    page.open_network_settings.connect(lambda: network_signals.append(True))
    page.open_bt_settings.connect(lambda: bt_signals.append(True))
    try:
        page.resize(940, 620)
        page.show()
        _flush(app)

        # (a) Initial unsearched guidance on every tab
        for key in ("magnet", "netdisk", "music", "ebooks"):
            page.ensure_tab(key)
            _flush(app)
            assert page.tab_state(key) == "idle"
            assert page.tab_count(key) is None
            assert not page.state_strip.isHidden()
            assert page.state_badge.text() == "待搜索"
            if key in page._visible_tabs:
                assert "(0)" not in page.seg._buttons[key].text()

        # (b) Completed search with 0 hits -> explicit empty state suggesting keyword/sources change
        page.ensure_tab("netdisk")
        page.search_keyword("冷门无结果词", tab="netdisk")
        tok_e = page.active_search_token("netdisk")
        assert page.apply_search_results("netdisk", 0, token=tok_e) is True
        _flush(app)
        assert page.tab_state("netdisk") == "empty"
        assert page.tab_count("netdisk") == 0
        assert not page.state_strip.isHidden()
        assert "0 条结果" in page.state_badge.text()
        assert "关键词" in page.state_message_lbl.text()
        assert "源" in page.state_message_lbl.text()
        assert not page.state_secondary_btn.isHidden()
        page.state_secondary_btn.click()
        assert tabs["netdisk"].sources_opened == 1

        # (c) Network/proxy timeout failure -> in-place "重试" + open_network_settings signal
        page.search_keyword("超时测试", tab="netdisk")
        tok_err = page.active_search_token("netdisk")
        assert page.apply_search_error(
            "netdisk",
            "HTTPSConnectionPool: proxy connect timeout",
            token=tok_err,
        ) is True
        _flush(app)
        assert page.tab_state("netdisk") == "error"
        assert page.tab_count("netdisk") is None
        assert "(0)" not in page.seg._buttons["netdisk"].text()
        assert "失败" in page.seg._buttons["netdisk"].text()
        assert not page.state_retry_btn.isHidden()
        assert page.state_retry_btn.text() == "重试"
        assert not page.state_network_btn.isHidden()
        page.state_network_btn.click()
        assert network_signals == [True]
        before_retry = len(tabs["netdisk"].search_calls)
        page.state_retry_btn.click()
        assert len(tabs["netdisk"].search_calls) == before_retry + 1

        # (d) Retired magnet link showing exact BT_REMOVED_MESSAGE contract
        bt_policy.override_bt_enabled(False)
        try:
            magnet_uri = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=RetiredTest"
            page.ensure_tab("magnet")
            page.search_keyword(magnet_uri, tab="magnet")
            _flush(app)
            assert page.tab_state("magnet") == "bt_retired"
            assert not page.state_strip.isHidden()
            assert bt_policy.BT_REMOVED_MESSAGE in page.state_message_lbl.text()
            assert not page.state_bt_settings_btn.isHidden()
            page.state_bt_settings_btn.click()
            assert bt_signals == [True]

            # Attempting magnet download when BT disabled also enforces BT_REMOVED_MESSAGE & never queues
            submitted_events: list[bool] = []
            page.submitted.connect(lambda: submitted_events.append(True))
            hit = ResourceHit(source_id="demo", title="Retired ISO", magnet=magnet_uri)
            page._on_magnet_download([hit])
            assert submitted_events == []
            assert any(bt_policy.BT_REMOVED_MESSAGE in t for t in host.toasts)
            assert page._last_admission_receipt is not None
            assert page._last_admission_receipt.added == 0
            assert page._last_admission_receipt.blocked == 1
        finally:
            bt_policy.override_bt_enabled(None)
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_discover_admission_honest_host_receipts_and_bt_policy_blocking(app):
    from cozone.gui.studio.discover_admission import (
        AdmissionReceipt,
        AdmissionResults,
        AdmissionRow,
        aggregate_receipts,
        build_host_admission_receipt,
    )
    from cozone.gui.studio.page_discover import DiscoverHubPage

    bt_policy.override_bt_enabled(False)
    try:
        # 1. Queued item
        r_ok = build_host_admission_receipt(
            "正常网盘资源",
            (1, 0, []),
            admissions=[SimpleNamespace(task_id="t_101", created=True)],
            url="https://pan.quark.cn/s/ok123",
            platform_label="夸克网盘",
        )
        assert r_ok.added == 1 and r_ok.duplicates == 0 and r_ok.blocked == 0 and r_ok.errors == ()
        assert r_ok.rows[0].status == "已入队"

        # 2. Duplicate item must NEVER be reported as queued
        r_dup = build_host_admission_receipt(
            "重复资源",
            (0, 1, []),
            admissions=[SimpleNamespace(task_id="t_101", created=False)],
            url="https://pan.quark.cn/s/dup123",
            platform_label="夸克网盘",
        )
        assert r_dup.added == 0 and r_dup.duplicates == 1 and r_dup.blocked == 0
        assert r_dup.rows[0].status == "已在队列"

        # 2b. Even if host misreports added=1 while admission.created is False, honesty guard blocks false queued claim
        r_dup_guard = build_host_admission_receipt(
            "误报重复",
            (1, 0, []),
            admissions=[SimpleNamespace(task_id="t_101", created=False)],
            url="https://pan.quark.cn/s/dup999",
            platform_label="夸克网盘",
        )
        assert r_dup_guard.added == 0 and r_dup_guard.duplicates == 1

        # 3. bt_policy-blocked magnet item must NEVER be reported as queued even if host count lies
        r_bt = build_host_admission_receipt(
            "磁力资源",
            (1, 0, [bt_policy.BT_REMOVED_MESSAGE]),
            url="magnet:?xt=urn:btih:" + "b" * 40,
            platform_label="磁力",
        )
        assert r_bt.added == 0 and r_bt.blocked == 1
        assert bt_policy.BT_REMOVED_MESSAGE in r_bt.errors[0]
        assert r_bt.rows[0].status == "未启用BT"

        # 4. Real error item
        r_err = build_host_admission_receipt(
            "异常分享",
            (0, 0, ["无法识别的链接"]),
            url="https://example.invalid/bad",
            platform_label="网盘",
        )
        assert r_err.added == 0 and r_err.errors == ("无法识别的链接",)
        assert r_err.rows[0].status == "失败"

        # 5. Aggregate batch receipt
        agg = aggregate_receipts([r_ok, r_dup, r_bt, r_err])
        assert isinstance(agg, AdmissionReceipt)
        assert agg.added == 1
        assert agg.duplicates == 1
        assert agg.blocked == 1
        assert len(agg.errors) == 2
        summary = agg.summary_text()
        assert "已入队 1" in summary
        assert "已在队列 1" in summary
        assert "未启用BT 1" in summary

        # 6. AdmissionResults widget renders receipt honestly and handles locate signal
        panel = AdmissionResults(agg)
        located: list[str] = []
        panel.locate_requested.connect(located.append)
        assert "已入队 1" in panel.summary_label.text()
        assert panel.results.count() == 4
        panel.results.setCurrentRow(0)
        panel.action_btn.click()
        assert located == ["t_101"]
        panel.deleteLater()

        # 7. DiscoverHubPage._on_netdisk_download aggregates real host (added, dup, errors) without claiming dup/bt as queued
        def _mixed_admit(text, **kwargs):
            admissions = kwargs.get("admissions")
            if "dup_share" in text:
                if isinstance(admissions, list):
                    admissions.append(SimpleNamespace(task_id="t_dup", created=False))
                return 0, 1, []
            if "magnet:" in text:
                return 0, 0, [bt_policy.BT_REMOVED_MESSAGE]
            if "broken_share" in text:
                return 0, 0, ["链接格式无效"]
            if isinstance(admissions, list):
                admissions.append(SimpleNamespace(task_id="t_new", created=True))
            return 1, 0, []

        host = _make_stub_host(admit_fn=_mixed_admit)
        page = DiscoverHubPage(host)
        submitted: list[bool] = []
        page.submitted.connect(lambda: submitted.append(True))
        try:
            dup_hit = NetdiskHit(platform="quark", title="重复分享", url="https://pan.quark.cn/s/dup_share")
            bt_hit = NetdiskHit(platform="quark", title="磁力伪装", url="magnet:?xt=urn:btih:" + "c" * 40)
            bad_hit = NetdiskHit(platform="quark", title="损坏分享", url="https://pan.quark.cn/s/broken_share")
            ok_hit = NetdiskHit(platform="lanzou", title="正常分享", url="https://wwa.lanzoum.com/iOk123")

            # Batch with ONLY duplicate + bt_policy-blocked + error -> submitted MUST NOT emit!
            page._on_netdisk_download((dup_hit, bt_hit, bad_hit))
            assert submitted == []
            rec1 = page._last_admission_receipt
            assert rec1 is not None
            assert rec1.added == 0 and rec1.duplicates == 1 and rec1.blocked == 1

            # Batch with 1 queued + 1 dup + 1 bt-blocked -> submitted emits once, added == 1 (NOT 3!)
            page._on_netdisk_download((ok_hit, dup_hit, bt_hit))
            assert submitted == [True]
            rec2 = page._last_admission_receipt
            assert rec2 is not None
            assert rec2.added == 1 and rec2.duplicates == 1 and rec2.blocked == 1
        finally:
            page.shutdown()
            page.close()
            page.deleteLater()
            _flush(app)
    finally:
        bt_policy.override_bt_enabled(None)


def test_four_themes_wcag_contrast_and_zero_clipping_at_940x620(app):
    from cozone.gui.studio.discover_admission import (
        AdmissionReceipt,
        AdmissionResults,
        AdmissionRow,
        wcag_contrast_ratio,
    )
    from cozone.gui.studio.page_discover import DiscoverHubPage

    host = _make_stub_host()
    page = DiscoverHubPage(host)
    _attach_fake_tabs(page)
    receipt = AdmissionReceipt(
        added=1,
        duplicates=1,
        blocked=1,
        errors=(bt_policy.BT_REMOVED_MESSAGE,),
        rows=(
            AdmissionRow("正常文件.mkv", "已入队", "", "t_1", category="added"),
            AdmissionRow("重复文件.mkv", "已在队列", "任务已在下载队列中", "t_2", category="duplicate"),
            AdmissionRow("磁力链接", "未启用BT", bt_policy.BT_REMOVED_MESSAGE, "", category="blocked"),
        ),
    )
    panel = AdmissionResults(receipt)

    def _assert_no_clipping(container: QWidget, widgets: list[QWidget], label: str) -> None:
        crect = QRect(0, 0, container.width(), container.height())
        for w in widgets:
            if w.isHidden() or not w.isVisibleTo(container):
                continue
            tl = w.mapTo(container, QPoint(0, 0))
            wr = QRect(tl.x(), tl.y(), w.width(), w.height())
            assert wr.left() >= crect.left() - 1, f"{label}: {w.objectName() or type(w).__name__} clipped left ({wr} vs {crect})"
            assert wr.top() >= crect.top() - 1, f"{label}: {w.objectName() or type(w).__name__} clipped top ({wr} vs {crect})"
            assert wr.right() <= crect.right() + 1, f"{label}: {w.objectName() or type(w).__name__} clipped right ({wr} vs {crect})"
            assert wr.bottom() <= crect.bottom() + 1, f"{label}: {w.objectName() or type(w).__name__} clipped bottom ({wr} vs {crect})"
            assert w.width() > 0 and w.height() > 0, f"{label}: zero size widget {w}"

    try:
        page.resize(940, 620)
        page.show()
        panel.resize(360, 560)
        panel.show()
        _flush(app)

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app)
            _flush(app)

            # Verify every DiscoverHubPage & AdmissionResults contrast pair meets WCAG AA (>= 4.5:1)
            for pair_name, (fg, bg) in page.theme_contrast_pairs().items():
                ratio = wcag_contrast_ratio(fg, bg)
                assert ratio >= 4.5, f"{theme_name} DiscoverHubPage.{pair_name}: {fg} on {bg} = {ratio:.2f}:1 < 4.5"

            for pair_name, (fg, bg) in panel.theme_contrast_pairs().items():
                ratio = wcag_contrast_ratio(fg, bg)
                assert ratio >= 4.5, f"{theme_name} AdmissionResults.{pair_name}: {fg} on {bg} = {ratio:.2f}:1 < 4.5"

            # Verify zero clipping across states at 940x620 (including worst-case error with retry + proxy buttons)
            page.ensure_tab("netdisk")
            page.search_keyword("超长关键词测试对比", tab="netdisk")
            tok = page.active_search_token("netdisk")
            page.apply_search_error("netdisk", "HTTPSConnectionPool: proxy connect timeout", token=tok)
            _flush(app)

            chrome_widgets = [
                page.page_header,
                page.seg,
                page.fed_input,
                page.search_cur_btn,
                page.fed_btn,
                page.retry_search_btn,
                page.proxy_hint_btn,
                page.src_btn,
                page.state_strip,
                page.state_badge,
                page.state_message_lbl,
                page.state_retry_btn,
                page.state_network_btn,
            ]
            _assert_no_clipping(page, chrome_widgets, f"{theme_name}/error@940x620")

            # Verify sibling toolbar buttons do not overlap horizontally
            toolbar_btns = [
                w for w in (page.fed_input, page.search_cur_btn, page.fed_btn, page.retry_search_btn, page.proxy_hint_btn)
                if not w.isHidden()
            ]
            rects = [QRect(w.mapTo(page, QPoint(0, 0)), w.size()) for w in toolbar_btns]
            for i in range(len(rects) - 1):
                assert rects[i].right() < rects[i + 1].left(), f"{theme_name}: toolbar overlap {rects[i]} vs {rects[i+1]}"

            # Verify AdmissionResults zero clipping inside 360px drawer width
            _assert_no_clipping(
                panel,
                [panel.summary_label, panel.results, panel.action_btn],
                f"{theme_name}/admission@360x560",
            )
    finally:
        studio_theme.apply("obsidian", app=app)
        panel.close()
        panel.deleteLater()
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_receipt_from_magnet_summary_and_aggregate_host_admissions():
    from cozone.gui.studio.discover_admission import (
        aggregate_host_admissions,
        receipt_from_magnet_summary,
    )

    bt_policy.override_bt_enabled(False)
    try:
        hit = ResourceHit(source_id="s1", title="Linux.iso", magnet="magnet:?xt=urn:btih:" + "d" * 40)
        rec_refused = receipt_from_magnet_summary(
            {"status": "refused", "reason": bt_policy.BT_REMOVED_MESSAGE, "added": 0, "already_queued": 0},
            [hit],
        )
        assert rec_refused.added == 0
        assert rec_refused.blocked == 1
        assert rec_refused.rows[0].status == "未启用BT"
        assert bt_policy.BT_REMOVED_MESSAGE in rec_refused.rows[0].detail

        batch = aggregate_host_admissions([
            ("文件A", (1, 0, []), {"url": "https://pan.quark.cn/s/a1"}),
            ("文件B", (0, 1, []), {"url": "https://pan.quark.cn/s/b2"}),
            ("磁力C", (1, 0, []), {"url": "magnet:?xt=urn:btih:" + "e" * 40}),
            ("错误D", (0, 0, ["解析失败"]), {"url": "https://example.invalid/d4"}),
        ])
        assert batch.added == 1
        assert batch.duplicates == 1
        assert batch.blocked == 1
        assert len(batch.errors) == 2
        assert "已入队 1" in batch.summary_text()
        assert "已在队列 1" in batch.summary_text()
        assert "未启用BT 1" in batch.summary_text()
        assert "失败 1" in batch.summary_text()
    finally:
        bt_policy.override_bt_enabled(None)

    bt_policy.override_bt_enabled(True)
    try:
        rec_mixed = receipt_from_magnet_summary(
            {
                "status": "ok",
                "reason": "",
                "added": 1,
                "already_queued": 1,
                "busy": 0,
                "invalid": 1,
                "items": (
                    {"key": "k1", "title": "New.mkv", "status": "added", "reason": "", "task_id": "tid_1"},
                    {"key": "k2", "title": "Dup.mkv", "status": "already_queued", "reason": "已在队列", "task_id": "tid_2"},
                    {"key": "k3", "title": "Bad.mkv", "status": "invalid", "reason": "无有效磁链哈希", "task_id": ""},
                ),
            }
        )
        assert rec_mixed.added == 1
        assert rec_mixed.duplicates == 1
        assert rec_mixed.blocked == 0
        assert len(rec_mixed.errors) == 1
        assert [r.status for r in rec_mixed.rows] == ["已入队", "已在队列", "失败"]
    finally:
        bt_policy.override_bt_enabled(None)


def test_collection_download_receipt_tracks_added_duplicates_and_errors(app, tmp_path):
    from cozone.core.aggregation_models import CatalogItem, DownloadOption
    from cozone.gui.studio.page_discover import DiscoverHubPage

    seen: set[str] = set()

    def _admit_spec(spec, intent_id=""):
        if spec.url in seen:
            return SimpleNamespace(created=False, task_id="tid_existing")
        seen.add(spec.url)
        return SimpleNamespace(created=True, task_id="tid_new")

    host = _make_stub_host()
    host.s.out_dir = str(tmp_path)
    host.sched = SimpleNamespace(admit=_admit_spec)
    page = DiscoverHubPage(host)
    submitted: list[bool] = []
    page.submitted.connect(lambda: submitted.append(True))
    try:
        item = CatalogItem(kind="ebooks", provider_id="gutenberg", item_id="1", title="三体")
        opt = DownloadOption(
            provider_id="gutenberg",
            item_id="1",
            option_id="epub",
            title="三体.epub",
            url="https://example.org/santi.epub",
            format="epub",
            availability="public",
        )
        page._on_collection_download("ebooks", [(item, opt)])
        assert submitted == [True]
        assert page._last_admission_receipt is not None
        assert page._last_admission_receipt.added == 1
        assert page._last_admission_receipt.duplicates == 0

        # Second identical download must report duplicate, NOT queued, and must NOT emit submitted
        page._on_collection_download("ebooks", [(item, opt)])
        assert submitted == [True]
        assert page._last_admission_receipt.added == 0
        assert page._last_admission_receipt.duplicates == 1
        assert page._last_admission_receipt.rows[0].status == "已在队列"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_real_subview_widgets_and_theme_rebind_at_940x620(app, tmp_path, monkeypatch):
    from cozone.core import settings as _settings
    from cozone.gui.studio.page_discover import DiscoverHubPage

    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)
    host = _make_stub_host()
    page = DiscoverHubPage(host)
    apply_hits: list[str] = []
    orig_apply = page.apply_theme

    def _spy_apply(name: str = "") -> None:
        apply_hits.append(name or studio_theme.name)
        orig_apply(name)

    monkeypatch.setattr(page, "apply_theme", _spy_apply)
    try:
        page.resize(940, 620)
        page.show()
        _flush(app)
        for tab in ("magnet", "netdisk", "ebooks"):
            page.ensure_tab(tab)
            _flush(app)
            assert page._built[tab] is True
            assert page._widgets[tab].isVisible()
            crect = QRect(0, 0, page.width(), page.height())
            for ctl in (page.page_header, page.search_toolbar, page.state_strip):
                if ctl.isHidden():
                    continue
                tl = ctl.mapTo(page, QPoint(0, 0))
                wr = QRect(tl.x(), tl.y(), ctl.width(), ctl.height())
                assert wr.left() >= crect.left() - 1
                assert wr.right() <= crect.right() + 1
                assert wr.bottom() <= crect.bottom() + 1

        studio_theme.apply("alabaster", app=app)
        _flush(app)
        assert apply_hits, "studio_theme.theme_changed must invoke apply_theme"
    finally:
        studio_theme.apply("obsidian", app=app)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_s12_files_have_zero_forbidden_disclosure():
    from pathlib import Path
    from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

    root = Path(__file__).resolve().parents[1]
    for rel in (
        "cozone/gui/studio/page_discover.py",
        "cozone/gui/studio/discover_admission.py",
        "tests/test_v105_s12_discover_hub.py",
    ):
        txt = (root / rel).read_text(encoding="utf-8")
        assert not FORBIDDEN_DISCLOSURE_RE.search(txt), f"Forbidden disclosure found in {rel}"
