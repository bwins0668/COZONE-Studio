"""v1.0.4 TDD regression suite for Control Center & Settings (B01, B02, B03, B04, D03 UI)."""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog, QPushButton

from cozone.core import autostart, bt_policy
from cozone.core.settings import PLATFORMS, Settings, app_dir
from cozone.gui.studio.page_control_center import ControlCenterPage
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.widgets import StudioCard
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _isolate_side_effects(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    reg_calls: list[bool] = []
    monkeypatch.setattr(autostart, "set_enabled", lambda on: reg_calls.append(bool(on)) or True)
    monkeypatch.setattr(autostart, "winreg", None)
    bt_policy.override_bt_enabled(None)
    prev = (
        studio_theme.preference,
        studio_theme.accent_key,
        studio_theme.density,
        studio_theme.scale_pct,
        studio_theme.reduced_motion,
        studio_theme.motion_feel,
    )
    yield reg_calls
    bt_policy.override_bt_enabled(None)
    studio_theme.apply(
        prev[0],
        accent=prev[1],
        density=prev[2],
        scale=prev[3],
        reduced_motion=prev[4],
        motion_feel=prev[5],
    )


def _flush(qapp: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        qapp.processEvents()


def _maybe_shot(widget, filename: str, qapp: QApplication) -> None:
    shots_dir = os.environ.get("V104_SHOTS", "").strip()
    if not shots_dir:
        return
    out_dir = Path(shots_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _flush(qapp, 4)
    pix = widget.grab()
    assert not pix.isNull(), f"grab() returned null pixmap for {filename}"
    dest = out_dir / filename
    assert pix.save(str(dest)), f"failed to save screenshot {dest}"
    assert dest.is_file() and dest.stat().st_size > 1000


def _make_stub_host(s: Settings, notices: list[str]):
    class _FakeHealth:
        @staticmethod
        def latest():
            return {}

    return SimpleNamespace(
        s=s,
        toast_requested=SimpleNamespace(emit=notices.append),
        library=None,
        refresh_queued_specs=lambda: None,
        health=_FakeHealth(),
        sched=SimpleNamespace(snapshot=lambda: {}),
        start_health_probe=lambda: False,
        _health_thread=None,
    )


def _dir_browse_button(line_edit) -> QPushButton:
    buttons = [
        b for b in line_edit.parentWidget().findChildren(QPushButton)
        if b.text() == "选择目录…"
    ]
    assert len(buttons) == 1
    return buttons[0]


# ====================================================================== B01
def test_b01_page_search_section_names_and_keys_never_blank_out_section(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
) -> None:
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, onboarding_state="done")
    s.save()
    notices: list[str] = []
    cc = ControlCenterPage(_make_stub_host(s, notices))
    cc.resize(1100, 720)
    cc.show()
    _flush(app)
    try:
        cases = (
            ("常规与外观", "general"),
            ("!常规与外观", "general"),
            ("general", "general"),
            ("网络与策略", "network"),
            ("!网络与策略", "network"),
            ("network", "network"),
            ("!network", "network"),
            ("引擎与 BT", "engines"),
            ("!引擎与 BT", "engines"),
            ("引擎与BT", "engines"),
            ("engines", "engines"),
            ("清理与健康", "health"),
            ("!清理与健康", "health"),
            ("health", "health"),
            ("!health", "health"),
        )
        for query, expected_tab in cases:
            # First inject a 0-result filter to test residual/empty-state recovery as well
            cc.search_box.setText("zzzz_residual_empty_104")
            _flush(app, 2)
            assert not cc.search_empty.isHidden() and cc.stack.isHidden()

            cc.search_box.setText(query)
            _flush(app, 2)
            assert cc.sub_seg.current == expected_tab, f"query={query!r} landed on {cc.sub_seg.current!r}"
            assert cc.search_empty.isHidden(), f"query={query!r} wrongly showed empty state"
            assert not cc.stack.isHidden(), f"query={query!r} left stack hidden"
            sec_page = cc._section_pages[expected_tab]
            cards = sec_page.findChildren(StudioCard)
            assert len(cards) > 0
            assert all(not c.isHidden() for c in cards), f"query={query!r} hid cards in {expected_tab}"

        # Concrete setting keyword still filters matching cards instead of showing everything
        cc.search_box.setText("!代理")
        _flush(app, 2)
        assert cc.search_empty.isHidden() and not cc.stack.isHidden()
        net_cards = cc._section_pages["network"].findChildren(StudioCard)
        assert any(not c.isHidden() for c in net_cards)
        gen_cards = cc._section_pages["general"].findChildren(StudioCard)
        assert any(c.isHidden() for c in gen_cards)
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        _flush(app)


def test_b01_palette_six_direct_jumps_residual_filter_and_focus(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
) -> None:
    s = Settings(
        out_dir=str(tmp_path / "dl"),
        check_updates=False,
        auto_update_kernel=False,
        motion_mode="reduced",
        onboarding_state="done",
    )
    s.save()
    win = StudioWindow(s)
    win.resize(1260, 830)
    win.show()
    _flush(app, 4)
    try:
        jumps = (
            ("general", "常规与外观"),
            ("network", "网络与策略"),
            ("engines", "引擎与 bt"),
            ("health", "清理与健康"),
            ("network", "network"),
            ("health", "health"),
        )
        for tab_key, term in jumps:
            # Residual filter + zero-result state before jumping
            win.switch_page("control")
            win.page_control.search_box.setText("zzzz_no_match_before_jump")
            _flush(app, 2)
            assert not win.page_control.search_empty.isHidden()

            win.switch_page("capture")
            _flush(app, 2)
            win._open_control_section_from_palette(tab_key, term)
            _flush(app, 3)

            pc = win.page_control
            assert pc.sub_seg.current == tab_key
            assert pc.search_empty.isHidden() and not pc.stack.isHidden()
            cards = pc._section_pages[tab_key].findChildren(StudioCard)
            assert len(cards) > 0 and all(not c.isHidden() for c in cards)
            # Repeat the same jump to confirm idempotency
            win._open_control_section_from_palette(tab_key, term)
            _flush(app, 2)
            assert pc.sub_seg.current == tab_key
            assert pc.search_empty.isHidden() and all(not c.isHidden() for c in cards)

        # Control comparison: "!代理" filters specifically to proxy cards
        win._open_control_section_from_palette("network", "代理")
        _flush(app, 3)
        pc = win.page_control
        assert pc.search_box.text() == "代理"
        assert pc.search_empty.isHidden() and not pc.stack.isHidden()
        assert any(not c.isHidden() for c in pc._section_pages["network"].findChildren(StudioCard))
        _maybe_shot(win, "B01-control-center-section-jump.png", app)
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app, 4)


# ====================================================================== B02
def test_b02_download_dir_picker_cancel_same_manual_restore_and_save_reload(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
) -> None:
    orig_dl = tmp_path / "dl_orig"
    chosen_dl = tmp_path / "dl_chosen"
    manual_dl = tmp_path / "dl_manual"
    orig_dl.mkdir()
    chosen_dl.mkdir()
    manual_dl.mkdir()

    s = Settings(out_dir=str(orig_dl), bt_dir="", auto_update_kernel=False, motion_mode="reduced")
    s.save()
    notices: list[str] = []
    cc = ControlCenterPage(_make_stub_host(s, notices))
    cc.resize(1100, 720)
    cc.show()
    _flush(app, 3)
    try:
        # 1. Initialization must never falsely mark dirty
        assert cc._dirty is False
        assert cc.dirty_bar.isHidden()
        assert cc.out_dir_edit.text() == str(orig_dl)

        browse_btn = _dir_browse_button(cc.out_dir_edit)

        # 2. Cancel picker -> no change, still clean
        with patch.object(QFileDialog, "getExistingDirectory", return_value=""):
            browse_btn.click()
        assert cc.out_dir_edit.text() == str(orig_dl)
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # 3. Re-selecting the exact same path -> no change, still clean
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(orig_dl)):
            browse_btn.click()
        assert cc.out_dir_edit.text() == str(orig_dl)
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # 4. Selecting a new folder -> updates text, marks dirty, shows dirty_bar
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(chosen_dl)):
            browse_btn.click()
        _flush(app, 2)
        assert cc.out_dir_edit.text() == str(chosen_dl)
        assert cc._dirty is True
        assert not cc.dirty_bar.isHidden()
        # Committed settings in memory not mutated before save
        assert s.out_dir == str(orig_dl)
        _maybe_shot(cc, "B02-download-dir-picker-dirty.png", app)

        # 5. Restoring back to original path clears dirty state
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(orig_dl)):
            browse_btn.click()
        _flush(app, 2)
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # 6. Manual edit -> dirty -> manual restore -> clean
        cc.out_dir_edit.setText(str(manual_dl))
        cc.out_dir_edit.textEdited.emit(str(manual_dl))
        _flush(app, 2)
        assert cc._dirty is True and not cc.dirty_bar.isHidden()
        cc.out_dir_edit.setText(str(orig_dl))
        cc.out_dir_edit.textEdited.emit(str(orig_dl))
        _flush(app, 2)
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # 7. Pick new folder -> save -> reload from disk & fresh ControlCenterPage
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(chosen_dl)):
            browse_btn.click()
        assert cc._dirty is True and not cc.dirty_bar.isHidden()
        cc.save_settings()
        _flush(app, 2)
        assert cc._dirty is False and cc.dirty_bar.isHidden()
        assert s.out_dir == str(chosen_dl)

        reloaded = Settings.load()
        assert reloaded.out_dir == str(chosen_dl)
        assert reloaded.bt_dir == ""
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        _flush(app)

    cc2 = ControlCenterPage(_make_stub_host(Settings.load(), []))
    try:
        assert cc2.out_dir_edit.text() == str(chosen_dl)
        assert cc2._dirty is False and cc2.dirty_bar.isHidden()
    finally:
        cc2.shutdown()
        cc2.close()
        cc2.deleteLater()
        _flush(app)


def test_b02_bt_dir_picker_cancel_same_manual_restore_and_save_reload(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
) -> None:
    orig_dl = tmp_path / "dl_root"
    orig_bt = tmp_path / "bt_orig"
    chosen_bt = tmp_path / "bt_chosen"
    manual_bt = tmp_path / "bt_manual"
    for p in (orig_dl, orig_bt, chosen_bt, manual_bt):
        p.mkdir()

    s = Settings(out_dir=str(orig_dl), bt_dir=str(orig_bt), auto_update_kernel=False, motion_mode="reduced")
    s.save()
    notices: list[str] = []
    cc = ControlCenterPage(_make_stub_host(s, notices))
    cc.select_tab("engines")
    cc.resize(1100, 720)
    cc.show()
    _flush(app, 3)
    try:
        assert cc._dirty is False and cc.dirty_bar.isHidden()
        assert cc.bt_dir_edit.text() == str(orig_bt)

        bt_btn = _dir_browse_button(cc.bt_dir_edit)

        # Cancel picker -> no change
        with patch.object(QFileDialog, "getExistingDirectory", return_value=""):
            bt_btn.click()
        assert cc.bt_dir_edit.text() == str(orig_bt)
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # Re-select original BT path -> no false dirty
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(orig_bt)):
            bt_btn.click()
        assert cc.bt_dir_edit.text() == str(orig_bt)
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # Select new BT path -> dirty & visible save bar
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(chosen_bt)):
            bt_btn.click()
        _flush(app, 2)
        assert cc.bt_dir_edit.text() == str(chosen_bt)
        assert cc._dirty is True and not cc.dirty_bar.isHidden()
        assert s.bt_dir == str(orig_bt)
        _maybe_shot(cc, "B02-bt-dir-picker-dirty.png", app)

        # Restore original BT path -> clean
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(orig_bt)):
            bt_btn.click()
        _flush(app, 2)
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # Manual edit -> dirty -> discard -> clean
        cc.bt_dir_edit.setText(str(manual_bt))
        cc.bt_dir_edit.textEdited.emit(str(manual_bt))
        _flush(app, 2)
        assert cc._dirty is True and not cc.dirty_bar.isHidden()
        cc._discard_changes()
        _flush(app, 2)
        assert cc.bt_dir_edit.text() == str(orig_bt)
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # Pick new BT dir -> save -> reload & reopen
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(chosen_bt)):
            bt_btn.click()
        cc.save_settings()
        _flush(app, 2)
        assert cc._dirty is False and cc.dirty_bar.isHidden()
        assert s.bt_dir == str(chosen_bt)
        assert s.out_dir == str(orig_dl)

        reloaded = Settings.load()
        assert reloaded.bt_dir == str(chosen_bt)
        assert reloaded.out_dir == str(orig_dl)
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        _flush(app)

    cc2 = ControlCenterPage(_make_stub_host(Settings.load(), []))
    try:
        assert cc2.bt_dir_edit.text() == str(chosen_bt)
        assert cc2._dirty is False and cc2.dirty_bar.isHidden()
    finally:
        cc2.shutdown()
        cc2.close()
        cc2.deleteLater()
        _flush(app)


# ====================================================================== B03
def test_b03_reset_defaults_then_discard_preserves_memory_disk_and_theme(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
) -> None:
    dl = tmp_path / "dl"
    dl.mkdir()
    s = Settings(max_tasks=11, theme="paper", out_dir=str(dl), autostart=False, motion_mode="reduced")
    s.save()
    studio_theme.apply("paper", reduced_motion=True, motion_feel="reduced")

    notices: list[str] = []
    cc = ControlCenterPage(_make_stub_host(s, notices))
    cc.resize(1100, 720)
    cc.show()
    _flush(app, 3)
    try:
        assert cc.reset_to_defaults(confirm=False) is True
        _flush(app, 2)
        assert cc._dirty is True and not cc.dirty_bar.isHidden()
        # Draft in UI reflects factory defaults (6 tasks, system theme), while live host.s is untouched!
        assert cc.max_tasks_spin.value() == 6
        assert cc.theme_combo.currentData() == "system"
        assert s.max_tasks == 11 and s.theme == "paper"

        cc._discard_changes()
        _flush(app, 2)
        disk = Settings.load()
        assert (s.max_tasks, s.theme) == (11, "paper")
        assert (disk.max_tasks, disk.theme) == (11, "paper")
        assert cc.max_tasks_spin.value() == 11
        assert cc.theme_combo.currentData() == "light"
        assert studio_theme.name == "alabaster"
        assert cc._dirty is False and cc.dirty_bar.isHidden()
        assert notices and "已放弃" in notices[-1]
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        _flush(app)


def test_b03_failed_save_oserror_and_false_rollback_retry_and_no_piggyback_on_theme_or_restart(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dl = tmp_path / "dl"
    dl.mkdir()
    s = Settings(
        max_tasks=11,
        theme="paper",
        out_dir=str(dl),
        autostart=False,
        check_updates=False,
        auto_update_kernel=False,
        motion_mode="reduced",
        onboarding_state="done",
    )
    s.save()
    studio_theme.apply("paper", reduced_motion=True, motion_feel="reduced")

    win = StudioWindow(s)
    win.resize(1260, 830)
    win.show()
    win.switch_page("control")
    _flush(app, 4)
    cc = win.page_control
    notices: list[str] = []
    win.host.toast_requested.connect(notices.append)
    try:
        # --- Part A: Read-only / OSError save failure ---
        s.read_only = True
        notices.clear()
        cc.select_tab("network")
        cc.max_tasks_spin.setValue(5)
        cc._pick_theme_swatch("dark")
        _flush(app, 2)
        assert studio_theme.name == "obsidian"  # previewed before save

        # Must NOT raise uncaught OSError; must roll back s & runtime theme, keeping draft dirty for retry/discard
        cc.save_settings()
        _flush(app, 2)
        assert s.max_tasks == 11
        assert s.theme == "paper"
        assert Settings.load().max_tasks == 11
        assert Settings.load().theme == "paper"
        assert studio_theme.name == "alabaster"
        assert cc._dirty is True and not cc.dirty_bar.isHidden()
        assert cc.max_tasks_spin.value() == 5
        assert any("失败" in n or "占用" in n or "不会保存" in n for n in notices), f"unexpected notices={notices!r}"
        _maybe_shot(win, "B03-reset-discard-and-readonly-rollback.png", app)

        # Unlock disk and switch theme via StudioWindow + simulate session restart save:
        # Failed draft max_tasks=5 must NEVER be piggyback-saved!
        s.read_only = False
        win._apply_theme_pref("obsidian")
        win._session_end()
        _flush(app, 2)
        after_theme_disk = Settings.load()
        assert after_theme_disk.max_tasks == 11
        assert after_theme_disk.theme == "obsidian"
        assert s.max_tasks == 11

        # Discard brings spinbox back to committed 11
        cc._discard_changes()
        _flush(app, 2)
        assert cc.max_tasks_spin.value() == 11
        assert s.max_tasks == 11
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # --- Part B: Uncommitted draft can be retried after transient OSError ---
        win._apply_theme_pref("paper")
        _flush(app, 2)
        cc._load_from_settings()
        fail_once = {"active": True}
        real_save = s.save

        def _flaky_oserror_save():
            if fail_once["active"]:
                raise OSError("模拟磁盘写入冲突")
            return real_save()

        monkeypatch.setattr(s, "save", _flaky_oserror_save)
        notices.clear()
        cc.max_tasks_spin.setValue(7)
        cc.save_settings()
        _flush(app, 2)
        assert s.max_tasks == 11 and Settings.load().max_tasks == 11
        assert cc._dirty is True and cc.max_tasks_spin.value() == 7

        # Retry without re-entering value -> succeeds and publishes 7
        fail_once["active"] = False
        cc.save_settings()
        _flush(app, 2)
        assert s.max_tasks == 7 and Settings.load().max_tasks == 7
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # --- Part C: Injected save() returning False ---
        s.max_tasks = 11
        real_save()
        cc._load_from_settings()
        monkeypatch.setattr(s, "save", lambda: False)
        notices.clear()
        cc.max_tasks_spin.setValue(5)
        cc._pick_theme_swatch("dark")
        assert studio_theme.name == "obsidian"
        cc.save_settings()
        _flush(app, 2)
        assert s.max_tasks == 11 and s.theme == "alabaster"
        assert Settings.load().max_tasks == 11 and Settings.load().theme == "alabaster"
        assert studio_theme.name == "alabaster"
        assert cc._dirty is True and cc.max_tasks_spin.value() == 5
        assert any("失败" in n for n in notices)

        # Discard after return-False failure leaves runtime & disk at 11 / alabaster
        monkeypatch.setattr(s, "save", real_save)
        cc._discard_changes()
        _flush(app, 2)
        assert cc.max_tasks_spin.value() == 11 and s.max_tasks == 11
        assert cc._dirty is False and cc.dirty_bar.isHidden()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app, 4)


# ====================================================================== B04
def test_b04_three_motion_modes_roundtrip_and_preserve_per_platform_quality_caps(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
) -> None:
    dl = tmp_path / "dl"
    dl.mkdir()
    s = Settings(max_tasks=11, theme="paper", out_dir=str(dl), autostart=False)
    s.quality_cap.update(youtube=1080, bilibili=720, tiktok=480)
    s.limits.update(youtube=3, bilibili=2)
    s.save()

    baseline_doc = asdict(Settings.load())
    assert baseline_doc["quality_cap"]["youtube"] == 1080
    assert baseline_doc["quality_cap"]["bilibili"] == 720
    assert baseline_doc["quality_cap"]["tiktok"] == 480

    for choice in ("snappy", "reduced", "fluid"):
        live = Settings.load()
        notices: list[str] = []
        cc = ControlCenterPage(_make_stub_host(live, notices))
        cc.resize(1100, 720)
        cc.show()
        _flush(app, 2)
        try:
            cc.motion_feel_seg.set_current(choice, emit=True)
            if not cc._dirty:
                cc._on_motion_feel_changed(choice)
            _flush(app, 2)
            cc.save_settings()
            _flush(app, 2)
            assert live.motion_mode == choice
            assert studio_theme.motion_feel == choice
            assert studio_theme.reduced_motion is (choice == "reduced")
            if choice == "snappy":
                _maybe_shot(cc, "B04-motion-modes-preserve-platform-caps.png", app)
        finally:
            cc.shutdown()
            cc.close()
            cc.deleteLater()
            _flush(app)

        reloaded = Settings.load()
        assert reloaded.load_errors == [], f"choice={choice} produced load_errors={reloaded.load_errors!r}"
        assert reloaded.motion_mode == choice
        reloaded_doc = asdict(reloaded)
        # Compare entire persisted Settings document: ONLY motion_mode may differ from baseline_doc!
        diffs = {
            k for k in baseline_doc
            if reloaded_doc.get(k) != baseline_doc.get(k)
        }
        assert diffs == {"motion_mode"}, f"choice={choice} unexpectedly mutated fields: {diffs}"
        assert reloaded.quality_cap["youtube"] == 1080
        assert reloaded.quality_cap["bilibili"] == 720
        assert reloaded.quality_cap["tiktok"] == 480

        # Reopening ControlCenterPage reflects the saved motion feel cleanly without dirty state
        cc_reopen = ControlCenterPage(_make_stub_host(reloaded, []))
        try:
            assert cc_reopen.motion_feel_seg.current == choice
            assert cc_reopen._dirty is False and cc_reopen.dirty_bar.isHidden()
        finally:
            cc_reopen.shutdown()
            cc_reopen.close()
            cc_reopen.deleteLater()
            _flush(app)


def test_b04_legacy_motion_migration_and_explicit_bulk_quality_override(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
) -> None:
    dl = tmp_path / "dl"
    dl.mkdir()
    cfg_path = app_dir() / "settings.json"
    cfg_path.write_text(
        json.dumps(
            {
                "out_dir": str(dl),
                "max_tasks": 9,
                "motion_mode": "full",
                "quality_cap": {"youtube": 1080, "bilibili": 720},
                "onboarding_state": "done",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded = Settings.load()
    assert loaded.load_errors == []
    assert loaded.motion_mode == "full"
    assert loaded.quality_cap["youtube"] == 1080 and loaded.quality_cap["bilibili"] == 720

    notices: list[str] = []
    cc = ControlCenterPage(_make_stub_host(loaded, notices))
    try:
        # Legacy 'full' maps cleanly to 'fluid' in UI without false dirty state
        assert cc.motion_feel_seg.current == "fluid"
        assert cc._dirty is False and cc.dirty_bar.isHidden()

        # Saving an unrelated field keeps bilibili=720 intact
        cc.max_tasks_spin.setValue(10)
        cc.save_settings()
        disk1 = Settings.load()
        assert disk1.max_tasks == 10
        assert disk1.quality_cap["youtube"] == 1080
        assert disk1.quality_cap["bilibili"] == 720

        # Explicit user action on quality_combo bulk-applies the chosen height across platforms
        idx_1080 = cc.quality_combo.findData(1080)
        assert idx_1080 >= 0
        cc.quality_combo.setCurrentIndex(idx_1080)
        assert cc._dirty is True
        cc.save_settings()
        disk2 = Settings.load()
        assert all(disk2.quality_cap[p] == 1080 for p in PLATFORMS)
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        _flush(app)


# ====================================================================== D03 (UI alignment)
def test_d03_control_center_health_kernel_label_matches_four_bt_states(
    app: QApplication,
    fresh_appdata: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dl = tmp_path / "dl"
    dl.mkdir()
    s = Settings(out_dir=str(dl), auto_update_kernel=False, motion_mode="reduced", onboarding_state="done")
    s.save()
    cc = ControlCenterPage(_make_stub_host(s, []))
    cc.select_tab("health")
    cc.resize(1100, 720)
    cc.show()
    _flush(app, 3)
    try:
        four_states = (
            (
                True,
                {
                    "component_present": True,
                    "component_loadable": True,
                    "settings_enabled": True,
                    "transfer_verified": False,
                    "built_in_bt_download": True,
                    "state": "ready",
                    "version": "2.0.15",
                    "error": "",
                },
                "libtorrent 已就绪",
                "ok",
            ),
            (
                False,
                {
                    "component_present": True,
                    "component_loadable": None,
                    "settings_enabled": False,
                    "transfer_verified": False,
                    "built_in_bt_download": False,
                    "state": "disabled",
                    "version": "",
                    "error": "",
                },
                "内置 BT 未启用",
                "muted",
            ),
            (
                True,
                {
                    "component_present": False,
                    "component_loadable": False,
                    "settings_enabled": True,
                    "transfer_verified": False,
                    "built_in_bt_download": False,
                    "state": "missing",
                    "version": "",
                    "error": "",
                },
                "当前版本不含内置 BT 组件",
                "muted",
            ),
            (
                True,
                {
                    "component_present": True,
                    "component_loadable": False,
                    "settings_enabled": True,
                    "transfer_verified": False,
                    "built_in_bt_download": False,
                    "state": "load_failed",
                    "version": "",
                    "error": "ImportError: DLL load failed",
                },
                "libtorrent 组件加载失败",
                "err",
            ),
        )
        for enabled_flag, cap_dict, expected_text, expected_role in four_states:
            bt_policy.override_bt_enabled(enabled_flag)
            monkeypatch.setattr(bt_policy, "bt_capability_status", lambda c=cap_dict, **kw: dict(c))
            cc.refresh_health_and_updates(force=True)
            import time as _time
            deadline = _time.perf_counter() + 5.0
            while _time.perf_counter() < deadline:
                _flush(app, 2)
                if cc._health_worker is None and expected_text in cc.kernel_lbl.text():
                    break
                _time.sleep(0.01)
            assert expected_text in cc.kernel_lbl.text(), (
                f"state={cap_dict['state']} expected {expected_text!r} in {cc.kernel_lbl.text()!r}"
            )
            badges = {
                cc._toolchain_flow.itemAt(i).widget().text().split(" · ")[0]: cc._toolchain_flow.itemAt(i).widget()
                for i in range(cc._toolchain_flow.count())
            }
            assert "BT 内核" in badges
            assert badges["BT 内核"]._role == expected_role
        _maybe_shot(cc, "D03-control-center-bt-four-states.png", app)
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        _flush(app)
