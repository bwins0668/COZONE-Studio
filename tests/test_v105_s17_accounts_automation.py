"""Contract tests for COZONE Studio v1.0.5 S17:
Accounts Overlay & Automation Dialog 4-Theme Adaptation, Credential Masking,
Dirty/Esc Safety, Scroll/Tab Accessibility & Rule Atomic Persistence.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import stat
import zipfile

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
)
import pytest

from cozone.core import automation_rules as AR
from cozone.core import cookies as CK
from cozone.core import durable
from cozone.core import settings as S
from cozone.core.automation_rules import (
    AutomationRule,
    AutomationRuleEngine,
    AutomationRuleStore,
    PasswordVaultStore,
    TaskAutomationContext,
)
from cozone.core.settings import LOGIN_PLATFORMS, Settings
from cozone.gui.studio import accounts_overlay, automation_dialog
from cozone.gui.studio.accounts_overlay import AccountsDialog
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        app.processEvents()


def _luminance(c: QColor) -> float:
    def _ch(v: int) -> float:
        x = v / 255.0
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(c.red()) + 0.7152 * _ch(c.green()) + 0.0722 * _ch(c.blue())


def _contrast_ratio(fg: QColor, bg: QColor) -> float:
    l1, l2 = _luminance(fg), _luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _sample_region_bg_and_peak_fg(img, x: int, y: int, w: int, h: int) -> tuple[QColor, QColor, float]:
    x0 = max(0, min(img.width() - 1, int(x)))
    y0 = max(0, min(img.height() - 1, int(y)))
    x1 = max(x0 + 1, min(img.width(), x0 + max(1, int(w))))
    y1 = max(y0 + 1, min(img.height(), y0 + max(1, int(h))))
    buckets: dict[tuple[int, int, int], int] = {}
    for py in range(y0, y1):
        for px in range(x0, x1):
            c = img.pixelColor(px, py)
            key = (c.red(), c.green(), c.blue())
            buckets[key] = buckets.get(key, 0) + 1
    bg_rgb = max(buckets.items(), key=lambda kv: kv[1])[0]
    bg = QColor(*bg_rgb)
    best_fg = bg
    best_ratio = 1.0
    for rgb in buckets:
        cand = QColor(*rgb)
        r = _contrast_ratio(cand, bg)
        if r > best_ratio:
            best_ratio = r
            best_fg = cand
    return bg, best_fg, best_ratio


def _make_isolated_host(tmp_path: Path, monkeypatch) -> StudioHost:
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(CK, "cookies_dir", lambda: tmp_path / "cookies")
    (tmp_path / "cookies").mkdir(parents=True, exist_ok=True)
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    s.check_updates = False
    s.health_probe = False
    host = StudioHost(s)
    host.set_paused(True)
    return host


def _send_escape(widget) -> None:
    ev = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
    QApplication.sendEvent(widget, ev)


def _walk_focus_chain(start_widget) -> list:
    chain = [start_widget]
    cur = start_widget.nextInFocusChain()
    guard = 0
    while cur is not None and cur is not start_widget and guard < 400:
        chain.append(cur)
        cur = cur.nextInFocusChain()
        guard += 1
    return chain


# ---------------------------------------------------------------------------
# 1. AutomationRuleStore atomic persistence, OSError propagation, path & overwrite hardening
# ---------------------------------------------------------------------------


def test_s17_rule_store_atomic_durable_write_and_oserror_propagation(tmp_path: Path, monkeypatch) -> None:
    store = AutomationRuleStore(tmp_path)
    r1 = AutomationRule(id="r1", name="RuleOne", enabled=True, actions=("notify",))
    r2 = AutomationRule(id="r2", name="RuleTwo", enabled=False, actions=("categorize_move",))

    assert store.save([r1]) is True
    assert store.path.is_file()
    assert not list(tmp_path.glob("automation_rules.json.*.tmp"))

    # Second save creates/keeps durable .bak of previous valid content
    assert store.save([r1, r2]) is True
    bak = durable.bak_path(store.path)
    assert bak.is_file()
    assert json.loads(bak.read_text(encoding="utf-8"))["rules"][0]["id"] == "r1"

    # Inject OSError in durable.atomic_write_text -> MUST propagate cleanly, leaving disk intact
    before_bytes = store.path.read_bytes()

    def _boom(*_a, **_kw):
        raise PermissionError("disk read-only")

    monkeypatch.setattr(durable, "atomic_write_text", _boom)
    with pytest.raises(OSError):
        store.save([r1])
    with pytest.raises(OSError):
        store.upsert(AutomationRule(id="r3", name="RuleThree", enabled=True, actions=("notify",)))
    with pytest.raises(OSError):
        store.remove("r1")
    assert store.path.read_bytes() == before_bytes


def test_s17_rule_store_refuses_reparse_rules_file(tmp_path: Path, monkeypatch) -> None:
    store = AutomationRuleStore(tmp_path)
    store.path.write_text('{"schema": 1, "rules": []}', encoding="utf-8")
    monkeypatch.setattr(AR, "_is_reparse_or_symlink", lambda p: Path(p) == store.path)
    with pytest.raises(OSError):
        store.save([AutomationRule(id="r1", name="Blocked", enabled=True, actions=("notify",))])


def test_s17_destination_path_blocks_traversal_unc_and_reparse_escapes(tmp_path: Path, monkeypatch) -> None:
    anchor = tmp_path / "dl"
    anchor.mkdir()

    # .. traversal & unsafe paths must be rejected
    for bad in (
        "../outside",
        "sub/../../outside",
        r"..\outside",
        str(anchor / "sub" / ".." / ".." / "escape"),
        r"\\server\share\dir",
        r"\\?\C:\Windows\System32",
        "bad\x00path",
    ):
        with pytest.raises(ValueError):
            AR.validate_destination_path(bad, anchor_dir=anchor)

    # Safe relative subdir under anchor succeeds
    safe_rel = AR.validate_destination_path("sorted/books", anchor_dir=anchor)
    assert safe_rel.resolve().is_relative_to(anchor.resolve())

    # Reparse point in an intermediate ancestor directory must be blocked
    link_mid = anchor / "linked_mid"
    link_mid.mkdir()
    monkeypatch.setattr(AR, "_is_reparse_or_symlink", lambda p: Path(p) == link_mid)
    with pytest.raises(ValueError):
        AR.validate_destination_path(str(link_mid / "nested"), anchor_dir=anchor)

    # Engine categorize_move must reject .. traversal and leave source untouched
    src = anchor / "report.pdf"
    src.write_bytes(b"%PDF-1.4")
    engine = AutomationRuleEngine(base_dir=tmp_path)
    bad_rule = AutomationRule(id="r_trav", name="Trav", enabled=True, actions=("categorize_move",), target_dir="../escape")
    ctx = TaskAutomationContext(task_id="t1", platform="lanzou", title="report.pdf", url="https://ex.test/1", folder=str(anchor), file_path=str(src))
    rep = engine.execute_task_done(ctx, rules=[bad_rule])
    assert rep.results[0].status == "error"
    assert src.is_file()
    assert not (tmp_path / "escape").exists()

    # Engine auto_unpack must also reject .. traversal in target_dir
    zp = anchor / "pkg.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("hello.txt", "hi")
    bad_unpack = AutomationRule(id="r_up", name="UpTrav", enabled=True, actions=("auto_unpack",), target_dir="../escape_up")
    ctx_up = TaskAutomationContext(task_id="t2", platform="lanzou", title="pkg.zip", url="https://ex.test/2", folder=str(anchor), file_path=str(zp))
    rep_up = engine.execute_task_done(ctx_up, rules=[bad_unpack])
    assert rep_up.results[0].status == "error"
    assert not (tmp_path / "escape_up").exists()


def test_s17_categorize_move_and_auto_unpack_never_silently_overwrite_same_name(tmp_path: Path) -> None:
    dl = tmp_path / "dl"
    dl.mkdir()
    docs_dir = dl / "documents"
    docs_dir.mkdir()

    # Pre-existing files with same name AND _1 suffix
    existing_0 = docs_dir / "manual.pdf"
    existing_0.write_bytes(b"ORIGINAL_0")
    existing_1 = docs_dir / "manual_1.pdf"
    existing_1.write_bytes(b"ORIGINAL_1")

    incoming = dl / "manual.pdf"
    incoming.write_bytes(b"INCOMING_NEW")

    engine = AutomationRuleEngine(base_dir=tmp_path)
    rule_cat = AutomationRule(id="r_cat", name="Cat", enabled=True, actions=("categorize_move",))
    ctx_cat = TaskAutomationContext(task_id="t_cat", platform="generic", title="manual.pdf", url="https://ex.test/m.pdf", folder=str(dl), file_path=str(incoming))
    rep_cat = engine.execute_task_done(ctx_cat, rules=[rule_cat])
    assert rep_cat.results[0].status == "ok"
    assert existing_0.read_bytes() == b"ORIGINAL_0"
    assert existing_1.read_bytes() == b"ORIGINAL_1"
    moved_files = [p for p in docs_dir.glob("manual*.pdf") if p.read_bytes() == b"INCOMING_NEW"]
    assert len(moved_files) == 1
    assert moved_files[0] not in (existing_0, existing_1)
    assert not incoming.exists()

    # Archive unpack collision: pre-existing folder with same-name file must NOT be overwritten
    existing_pkg = dl / "bundle"
    existing_pkg.mkdir()
    (existing_pkg / "readme.txt").write_text("KEEP_OLD_README", encoding="utf-8")

    zp = dl / "bundle.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("readme.txt", "NEW_UNPACKED_README")

    rule_up = AutomationRule(id="r_up", name="Unpack", enabled=True, file_kinds=("archive",), actions=("auto_unpack",))
    ctx_up = TaskAutomationContext(task_id="t_up", platform="lanzou", title="bundle.zip", url="https://ex.test/b.zip", folder=str(dl), file_path=str(zp))
    rep_up = engine.execute_task_done(ctx_up, rules=[rule_up])
    assert rep_up.results[0].status == "ok"
    assert (existing_pkg / "readme.txt").read_text(encoding="utf-8") == "KEEP_OLD_README"
    sibling_readmes = [
        p for p in dl.glob("bundle_*/readme.txt")
        if p.read_text(encoding="utf-8") == "NEW_UNPACKED_README"
    ]
    assert len(sibling_readmes) == 1


# ---------------------------------------------------------------------------
# 2. AccountsDialog & AutomationDialog 4-Theme Adaptation + >= 4.5:1 Contrast + Screenshots
# ---------------------------------------------------------------------------


def test_s17_both_dialogs_export_apply_theme_binding_and_4theme_contrast(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    assert hasattr(automation_dialog, "AutomationDialog")
    assert automation_dialog.AutomationDialog is automation_dialog.AutomationRulesDialog

    host = _make_isolated_host(tmp_path, monkeypatch)
    screens_dir_env = os.environ.get("COZONE_S17_SCREENS_DIR", "").strip()
    out_dir = Path(screens_dir_env) if screens_dir_env else (tmp_path / "screens")
    out_dir.mkdir(parents=True, exist_ok=True)

    # Populate a couple of sample rules for rich visual rendering
    rule_store = AutomationRuleStore(tmp_path)
    rule_store.save(
        [
            AutomationRule(id="r_demo_1", name="网盘压缩包自动解压", enabled=True, file_kinds=("archive",), actions=("auto_unpack", "notify")),
            AutomationRule(id="r_demo_2", name="视频封装 MP4 归档", enabled=False, file_kinds=("video",), actions=("remux_mp4", "categorize_move")),
        ]
    )

    acc_dlg = AccountsDialog(host)
    auto_dlg = automation_dialog.AutomationDialog(base_dir=tmp_path)
    vault_dlg = automation_dialog.PasswordVaultDialog(base_dir=tmp_path)
    try:
        for dlg in (acc_dlg, auto_dlg, vault_dlg):
            assert callable(getattr(dlg, "apply_theme", None))
            assert callable(getattr(dlg, "_unbind_theme", None))

        acc_dlg.resize(940, 620)
        auto_dlg.resize(940, 620)
        acc_dlg.show()
        auto_dlg.show()
        _flush(app, 4)

        studio_theme.apply("obsidian", app=app)
        _flush(app, 2)

        acc_calls = []
        auto_calls = []
        orig_acc_apply = acc_dlg.apply_theme
        orig_auto_apply = auto_dlg.apply_theme
        monkeypatch.setattr(acc_dlg, "apply_theme", lambda *a, **kw: (acc_calls.append(studio_theme.name), orig_acc_apply(*a, **kw))[1])
        monkeypatch.setattr(auto_dlg, "apply_theme", lambda *a, **kw: (auto_calls.append(studio_theme.name), orig_auto_apply(*a, **kw))[1])

        bg_lums: dict[str, tuple[float, float]] = {}
        for th in ("alabaster", "obsidian"):
            studio_theme.apply(th, app=app)
            _flush(app, 4)
            tok = studio_theme.token

            # Token contrast checks across all 4 themes (>= 4.5:1)
            assert _contrast_ratio(QColor(tok("text")), QColor(tok("bg"))) >= 4.5
            assert _contrast_ratio(QColor(tok("text")), QColor(tok("surface"))) >= 4.5
            assert _contrast_ratio(QColor(tok("text")), QColor(tok("card"))) >= 4.5
            assert _contrast_ratio(QColor(tok("muted")), QColor(tok("surface"))) >= 4.5
            assert _contrast_ratio(QColor(tok("muted")), QColor(tok("card"))) >= 4.5

            # Render pixel checks & screenshots at 940x620
            acc_pm = acc_dlg.grab()
            auto_pm = auto_dlg.grab()
            assert not acc_pm.isNull() and acc_pm.width() == 940 and acc_pm.height() == 620
            assert not auto_pm.isNull() and auto_pm.width() == 940 and auto_pm.height() == 620

            acc_img = acc_pm.toImage()
            auto_img = auto_pm.toImage()
            bg_lums[th] = (
                _luminance(acc_img.pixelColor(6, 6)),
                _luminance(auto_img.pixelColor(6, 6)),
            )

            # Check rendered contrast on header title and KPI/list regions
            for name, dlg, img in (("accounts", acc_dlg, acc_img), ("automation", auto_dlg, auto_img)):
                hdr = dlg._header
                r_hdr = hdr.title_lbl.geometry()
                tl = hdr.title_lbl.mapTo(dlg, r_hdr.topLeft())
                _bg, _fg, ratio = _sample_region_bg_and_peak_fg(img, tl.x(), tl.y(), min(220, r_hdr.width()), r_hdr.height())
                assert ratio >= 4.5, f"{name}/{th} title rendered contrast {ratio:.2f} < 4.5"

            # KPI card label contrast in AccountsDialog
            kpi_r = acc_dlg._kpi_logged.label_lbl.geometry()
            kpi_tl = acc_dlg._kpi_logged.label_lbl.mapTo(acc_dlg, kpi_r.topLeft())
            _bg, _fg, kpi_ratio = _sample_region_bg_and_peak_fg(acc_img, kpi_tl.x(), kpi_tl.y(), min(140, kpi_r.width()), kpi_r.height())
            assert kpi_ratio >= 4.5, f"accounts/{th} KPI label rendered contrast {kpi_ratio:.2f} < 4.5"

            # Rule list item contrast in AutomationDialog
            list_vp = auto_dlg.rule_list.viewport()
            item_rect = auto_dlg.rule_list.visualItemRect(auto_dlg.rule_list.item(0))
            item_tl = list_vp.mapTo(auto_dlg, item_rect.topLeft())
            _bg, _fg, list_ratio = _sample_region_bg_and_peak_fg(auto_img, item_tl.x() + 24, item_tl.y() + 2, min(220, item_rect.width() - 28), max(12, item_rect.height() - 4))
            assert list_ratio >= 4.5, f"automation/{th} rule row rendered contrast {list_ratio:.2f} < 4.5"

            acc_path = out_dir / f"S17_accounts_{th}.png"
            auto_path = out_dir / f"S17_automation_{th}.png"
            assert acc_pm.save(str(acc_path)) and acc_path.stat().st_size > 1000
            assert auto_pm.save(str(auto_path)) and auto_path.stat().st_size > 1000

        # Theme signal actually drove runtime updates (obsidian -> alabaster -> obsidian)
        assert set(STUDIO_THEMES).issubset(set(acc_calls))
        assert set(STUDIO_THEMES).issubset(set(auto_calls))
        assert len(acc_calls) >= 2 and len(auto_calls) >= 2
        # Dark theme renders dark backgrounds, light theme renders bright backgrounds
        assert bg_lums["obsidian"][0] < 0.08
        assert bg_lums["alabaster"][0] > 0.75
        assert bg_lums["obsidian"][1] < 0.08 and bg_lums["alabaster"][1] > 0.75
    finally:
        studio_theme.apply("obsidian", app=app)
        acc_dlg.close()
        acc_dlg.deleteLater()
        auto_dlg.close()
        auto_dlg.deleteLater()
        vault_dlg.close()
        vault_dlg.deleteLater()
        host.shutdown()
        _flush(app)


# ---------------------------------------------------------------------------
# 3. Tab Focus Order & Full Scroll Reachability at 940x620
# ---------------------------------------------------------------------------


def test_s17_tab_focus_order_and_scroll_reachability_at_940x620(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    studio_theme.apply("obsidian", app=app)
    host = _make_isolated_host(tmp_path, monkeypatch)

    # Seed 24 automation rules to require vertical scrolling inside AutomationDialog
    AutomationRuleStore(tmp_path).save(
        [
            AutomationRule(id=f"r_{i:02d}", name=f"自动化规则 {i:02d}", enabled=(i % 2 == 0), actions=("notify",))
            for i in range(24)
        ]
    )

    acc = AccountsDialog(host)
    auto = automation_dialog.AutomationDialog(base_dir=tmp_path)
    try:
        acc.resize(940, 620)
        acc.show()
        _flush(app, 4)

        # AccountsDialog scroll reachability
        sb = acc._scroll.verticalScrollBar()
        assert sb.maximum() > 0, "AccountsDialog must scroll at 940x620 across all platforms"
        last_plat = list(acc._platform_cards.keys())[-1]
        last_card = acc._platform_cards[last_plat]
        sb.setValue(sb.maximum())
        acc._scroll.ensureWidgetVisible(last_card)
        _flush(app, 2)
        vp_rect = acc._scroll.viewport().rect()
        top_left = last_card.mapTo(acc._scroll.viewport(), last_card.rect().topLeft())
        bot_right = last_card.mapTo(acc._scroll.viewport(), last_card.rect().bottomRight())
        assert vp_rect.contains(top_left) and vp_rect.contains(bot_right)
        assert last_card.width() <= vp_rect.width()

        # AccountsDialog Tab focus order includes header, card controls, and footer close button
        chain_acc = _walk_focus_chain(acc.ext_members_btn)
        card_combos = [c for c in acc._grid_host.findChildren(QComboBox) if c.isVisible()]
        assert len(card_combos) == len(LOGIN_PLATFORMS)
        assert acc._close_btn in chain_acc
        idx_ext = chain_acc.index(acc.ext_members_btn)
        idx_first_combo = chain_acc.index(card_combos[0])
        idx_last_combo = chain_acc.index(card_combos[-1])
        idx_close = chain_acc.index(acc._close_btn)
        assert idx_ext < idx_first_combo < idx_last_combo < idx_close

        # AutomationDialog scroll reachability & no clipping at 940x620
        auto.resize(940, 620)
        auto.show()
        _flush(app, 4)
        rsb = auto.rule_list.verticalScrollBar()
        assert rsb.maximum() > 0, "AutomationDialog rule_list must scroll for 24 rules at 940x620"
        last_item = auto.rule_list.item(auto.rule_list.count() - 1)
        auto.rule_list.scrollToItem(last_item)
        _flush(app, 2)
        vis_rect = auto.rule_list.visualItemRect(last_item)
        assert auto.rule_list.viewport().rect().intersects(vis_rect)
        assert vis_rect.bottom() <= auto.rule_list.viewport().rect().bottom() + 2

        # All primary AutomationDialog controls fit inside 940x620 bounds
        for w in (auto.preset_btn, auto.dryrun_btn, auto.vault_btn, auto.name_edit, auto.kind_combo, auto.action_combo, auto.target_dir_edit, auto.add_btn, auto.del_btn, auto._close_btn):
            assert w.isVisible() and w.width() > 20 and w.height() > 16
            br = w.mapTo(auto, w.rect().bottomRight())
            assert br.x() <= 940 and br.y() <= 620

        # AutomationDialog Tab focus order
        chain_auto = _walk_focus_chain(auto.preset_btn)
        expected_order = [
            auto.preset_btn,
            auto.dryrun_btn,
            auto.vault_btn,
            auto.name_edit,
            auto.kind_combo,
            auto.action_combo,
            auto.target_dir_edit,
            auto.browse_target_btn,
            auto.add_btn,
            auto.rule_list,
            auto.del_btn,
            auto._close_btn,
        ]
        positions = [chain_auto.index(w) for w in expected_order]
        assert positions == sorted(positions), f"Unexpected Tab order positions: {positions}"
    finally:
        acc.close()
        acc.deleteLater()
        auto.close()
        auto.deleteLater()
        host.shutdown()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Esc Dirty Prompt & Failed-to-Save Rollback (AccountsDialog & AutomationDialog)
# ---------------------------------------------------------------------------


def test_s17_accounts_dialog_dirty_esc_prompt_and_save_failure_rollback(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    host = _make_isolated_host(tmp_path, monkeypatch)
    orig_cookies = copy.deepcopy(dict(host.s.cookies))

    acc = AccountsDialog(host)
    try:
        acc.resize(940, 620)
        acc.show()
        _flush(app, 2)
        assert not acc.is_dirty()

        # Change bilibili cookie mode -> staged draft, runtime host.s.cookies UNCHANGED
        acc._change_cookie_mode("bilibili", "browser")
        assert acc.is_dirty() is True
        assert host.s.cookies == orig_cookies

        # Esc + cancel -> dialog stays open, draft preserved
        prompts: list[str] = []
        monkeypatch.setattr(acc, "_prompt_dirty_action", lambda: (prompts.append("cancel"), "cancel")[1])
        _send_escape(acc)
        _flush(app, 2)
        assert prompts == ["cancel"]
        assert acc.isVisible() is True
        assert acc.is_dirty() is True
        assert host.s.cookies == orig_cookies

        # Esc + save when Settings.save() raises OSError -> stays open, draft kept, runtime rolled back!
        monkeypatch.setattr(host.s, "save", lambda: (_ for _ in ()).throw(PermissionError("settings.json read-only")))
        monkeypatch.setattr(acc, "_prompt_dirty_action", lambda: (prompts.append("save_fail"), "save")[1])
        _send_escape(acc)
        _flush(app, 2)
        assert acc.isVisible() is True
        assert acc.is_dirty() is True
        assert host.s.cookies == orig_cookies, "Failed save must NOT leave draft active in runtime host.s.cookies"
        assert acc._recovery_banner.isVisible()

        # Esc + discard -> clears draft, runtime stays at original, dialog closes cleanly
        monkeypatch.setattr(acc, "_prompt_dirty_action", lambda: (prompts.append("discard"), "discard")[1])
        _send_escape(acc)
        _flush(app, 2)
        assert acc.isVisible() is False
        assert acc.is_dirty() is False
        assert host.s.cookies == orig_cookies
    finally:
        acc.close()
        acc.deleteLater()
        host.shutdown()
        _flush(app)


def test_s17_automation_dialog_dirty_esc_prompt_and_save_failure_keeps_draft(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    store = AutomationRuleStore(tmp_path)
    base_rule = AutomationRule(id="r_base", name="BaseRule", enabled=True, actions=("notify",))
    store.save([base_rule])

    dlg = automation_dialog.AutomationDialog(base_dir=tmp_path)
    try:
        dlg.resize(940, 620)
        dlg.show()
        _flush(app, 2)
        assert not dlg.is_dirty()

        # 1. Typing uncommitted builder draft marks dirty; Esc prompts instead of silent drop
        dlg.name_edit.setText("DraftRuleOne")
        assert dlg.is_dirty() is True
        seen = []
        monkeypatch.setattr(dlg, "_prompt_dirty_action", lambda: (seen.append("cancel"), "cancel")[1])
        _send_escape(dlg)
        _flush(app, 2)
        assert seen == ["cancel"] and dlg.isVisible() is True
        assert dlg.name_edit.text() == "DraftRuleOne"

        # 2. Failed save via OSError keeps uncommitted draft in UI & never activates it in runtime/store
        def _fail_write(*_a, **_kw):
            raise PermissionError("rules file locked")

        monkeypatch.setattr(durable, "atomic_write_text", _fail_write)
        dlg._add_rule()
        _flush(app, 2)
        assert dlg.is_dirty() is True
        assert dlg._dirty_bar.isVisible()
        # Disk & committed runtime snapshot remain strictly at [base_rule]
        assert [r.id for r in AutomationRuleStore(tmp_path).load()] == ["r_base"]
        assert [r.id for r in dlg._committed_rules] == ["r_base"]

        # 3. Esc + save while still failing -> stays open, draft preserved, committed unchanged
        monkeypatch.setattr(dlg, "_prompt_dirty_action", lambda: (seen.append("save_fail"), "save")[1])
        _send_escape(dlg)
        _flush(app, 2)
        assert dlg.isVisible() is True
        assert dlg.is_dirty() is True
        assert [r.id for r in AutomationRuleStore(tmp_path).load()] == ["r_base"]

        # 4. Esc + discard -> reverts draft and closes cleanly
        monkeypatch.setattr(dlg, "_prompt_dirty_action", lambda: (seen.append("discard"), "discard")[1])
        _send_escape(dlg)
        _flush(app, 2)
        assert dlg.isVisible() is False
        assert dlg.is_dirty() is False
        assert [r.id for r in AutomationRuleStore(tmp_path).load()] == ["r_base"]
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 5. AccountsDialog Credential Masking & Read-Only / Decryption-Failure Degradation
# ---------------------------------------------------------------------------


def test_s17_accounts_dialog_masks_all_credential_summaries(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    host = _make_isolated_host(tmp_path, monkeypatch)

    raw_cookie = "SESSDATA=ultra_secret_sessdata_987654321"
    raw_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyX3NlY3JldCJ9.SignaturePayloadXYZ123"
    raw_pwd = "MySuperSecretPassword!999"
    raw_token = "bduss_raw_plaintext_token_abcdef123456"

    monkeypatch.setattr(accounts_overlay, "is_logged_in", lambda p: p in ("bilibili", "baidu", "pan123"))
    monkeypatch.setattr(
        CK,
        "account_text",
        lambda p: {
            "bilibili": f"user {raw_cookie}",
            "baidu": f"BDUSS={raw_token} password={raw_pwd}",
            "pan123": f"Bearer {raw_jwt}",
        }.get(p, ""),
    )
    fake_status = lambda p, _s: type(
        "FakeStatus",
        (),
        {
            "source": "login",
            "path": str(tmp_path / "cookies" / f"{p}.txt"),
            "state": "ok",
            "source_text": "登录助手",
            "state_text": "正常",
            "detail": lambda self: f"来源：登录助手\n{raw_cookie}\npassword={raw_pwd}\nBearer {raw_jwt}",
        },
    )()
    monkeypatch.setattr(CK, "cookie_status", fake_status)

    acc = AccountsDialog(host)
    try:
        acc.resize(940, 620)
        acc.show()
        _flush(app, 2)

        # Trigger check_login returning leaked secret string -> status label must also mask!
        monkeypatch.setattr(
            CK,
            "check_login",
            lambda p, _s, _u: type("R", (), {"detail": f"OK:{p} token={raw_token} {raw_jwt}"})(),
        )
        acc._check_one("bilibili")
        for _ in range(60):
            _flush(app, 2)
            if "OK:bilibili" in acc._status_lbl.text():
                break

        all_texts: list[str] = []
        for lbl in acc.findChildren(QLabel):
            all_texts.append(lbl.text())
            all_texts.append(lbl.toolTip())
        joined = "\n".join(all_texts)

        for secret in (
            "ultra_secret_sessdata_987654321",
            raw_jwt,
            raw_pwd,
            raw_token,
        ):
            assert secret not in joined, f"Plaintext credential leaked in AccountsDialog UI: {secret!r}"
        assert "OK:bilibili" in acc._status_lbl.text()
    finally:
        acc.close()
        acc.deleteLater()
        host.shutdown()
        _flush(app)


def test_s17_accounts_and_vault_degrade_gracefully_on_readonly_and_decrypt_failure(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    host = _make_isolated_host(tmp_path, monkeypatch)

    # Case A: Tampered / undecryptable password_vault.json + read-only cookie file
    vault_file = tmp_path / "password_vault.json"
    tampered_vault = json.dumps(
        {"schema": 2, "entries": [{"id": "pv_bad", "password": {"marker": "dpapi-v1", "protected": "NOT_VALID_DPAPI"}}]}
    )
    vault_file.write_text(tampered_vault, encoding="utf-8")

    ro_cookie = tmp_path / "cookies" / "bilibili.txt"
    ro_cookie.write_text(".bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tx\n", encoding="utf-8")
    os.chmod(ro_cookie, stat.S_IREAD)

    try:
        acc = AccountsDialog(host)
        try:
            acc.resize(940, 620)
            acc.show()
            _flush(app, 2)
            assert acc._recovery_banner.isVisible() is True
            guidance = acc._recovery_lbl.text()
            assert "只读" in guidance or "权限" in guidance
            assert "解密" in guidance or "密码库" in guidance
            # Original vault file was NOT deleted or overwritten by passive dialog open
            assert vault_file.read_text(encoding="utf-8") == tampered_vault
        finally:
            acc.close()
            acc.deleteLater()

        # PasswordVaultDialog must also degrade gracefully and show recovery guidance
        vdlg = automation_dialog.PasswordVaultDialog(base_dir=tmp_path)
        try:
            vdlg.show()
            _flush(app, 2)
            assert vdlg._recovery_banner.isVisible() is True
            assert "解密" in vdlg._recovery_lbl.text() or "损坏" in vdlg._recovery_lbl.text()
            assert vault_file.read_text(encoding="utf-8") == tampered_vault
        finally:
            vdlg.close()
            vdlg.deleteLater()
    finally:
        os.chmod(ro_cookie, stat.S_IREAD | stat.S_IWRITE)
        host.shutdown()
        _flush(app)


def test_s17_dirty_prompt_dialog_buttons_and_ui_traversal_guard(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    # 1. Explicit 3-way dirty prompt buttons return save / discard / cancel cleanly
    for attr, expected in (("save_btn", "save"), ("discard_btn", "discard"), ("cancel_btn", "cancel")):
        prompt = accounts_overlay._DirtyClosePromptDialog(None, title="测试提示", message="未保存更改")
        try:
            prompt.apply_theme()
            getattr(prompt, attr).click()
            assert prompt.choice == expected
        finally:
            prompt.close()
            prompt.deleteLater()

    # 2. AutomationDialog rejects .. traversal target_dir in UI without saving
    dlg = automation_dialog.AutomationDialog(base_dir=tmp_path)
    try:
        dlg.name_edit.setText("EvilRule")
        dlg.target_dir_edit.setText("../escape_dir")
        assert dlg._add_rule() is False
        assert dlg.dryrun_badge.text() == "路径无效"
        assert AutomationRuleStore(tmp_path).load() == ()
        dlg.discard_changes()
        assert not dlg.is_dirty()
    finally:
        dlg.close()
        dlg.deleteLater()

    # 3. AccountsDialog detects tampered DPAPI cnhifi_account.bin without deleting it
    host = _make_isolated_host(tmp_path, monkeypatch)
    bad_bin = tmp_path / "cnhifi_account.bin"
    bad_bin.write_bytes(b"CORRUPT_DPAPI_PAYLOAD")
    acc = AccountsDialog(host)
    try:
        acc.show()
        _flush(app, 2)
        assert acc._recovery_banner.isVisible() is True
        assert "解密" in acc._recovery_lbl.text()
        assert bad_bin.read_bytes() == b"CORRUPT_DPAPI_PAYLOAD"
    finally:
        acc.close()
        acc.deleteLater()
        host.shutdown()
        _flush(app)

