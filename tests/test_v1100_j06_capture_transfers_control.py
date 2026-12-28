"""v1100 j06 tests: decouple task_model, lazy CapturePage/TransfersPage subpages, ControlCenter O(1) search & fast clone."""
from __future__ import annotations

import ast
import copy
from pathlib import Path
import re
import time
from unittest.mock import MagicMock

from PySide6.QtCore import Signal, QObject
import pytest

from cozone.core.settings import Settings
from cozone.gui.studio import page_capture as PC
from cozone.gui.studio import page_control_center as PCC
from cozone.gui.studio import page_transfers as PT
from tests.qt_helpers import qapp

_ROOT = Path(__file__).resolve().parents[1]
_OWNED_FILES = [
    "cozone/gui/studio/page_capture.py",
    "cozone/gui/studio/page_transfers.py",
    "cozone/gui/studio/transfers_model.py",
    "cozone/gui/studio/page_control_center.py",
    "cozone/gui/studio/page_library.py",
    "cozone/gui/studio/library_model.py",
    "cozone/gui/studio/library_lightbox.py",
    "cozone/gui/studio/mini_pill.py",
]
_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b")


class _FakeSched:
    def __init__(self):
        self.tasks = {}
        self.paused = False
        self._job = None

    def paused_platforms(self):
        return {}

    def speed_total(self):
        return 0


class _FakeHealth:
    def latest(self):
        return {}


class _FakeHost(QObject):
    tasks_updated = Signal()
    status_changed = Signal()
    bulk_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, settings: Settings | None = None):
        super().__init__()
        self.s = settings if settings is not None else Settings()
        self.sched = _FakeSched()
        self.health = _FakeHealth()
        self._bulk_dispatcher = None

    def bulk_batches(self):
        return []

    def recent_tasks(self, limit=10):
        return []

    def paused_platforms(self):
        return {}


def test_zero_task_model_imports_across_owned_files():
    for rel in _OWNED_FILES:
        src = (_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert "task_model" not in (node.module or ""), f"{rel} still imports from {node.module}"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert "task_model" not in alias.name, f"{rel} still imports {alias.name}"


def test_zero_hardcoded_hex_in_capture_and_transfers():
    for rel in ("cozone/gui/studio/page_capture.py", "cozone/gui/studio/page_transfers.py"):
        src = (_ROOT / rel).read_text(encoding="utf-8")
        hits = _HEX_RE.findall(src)
        assert not hits, f"{rel} contains hardcoded hex colors: {hits[:5]}"


def test_lazy_exports_registry_and_monkeypatch_globals_first(monkeypatch):
    assert set(PC._LAZY_EXPORTS) >= {
        "IMAGE_EXTENSIONS",
        "decode_qr_image",
        "extract_qr_payloads_from_files",
        "is_image_file",
    }
    assert set(PT._LAZY_EXPORTS) >= {"LoginBrowser", "TaskResultDialog"}

    fake_fn = lambda _x: ["mock-qr"]  # noqa: E731
    monkeypatch.setattr(PC, "decode_qr_image", fake_fn)
    assert PC._resolve_lazy_export("decode_qr_image") is fake_fn
    assert PC.decode_qr_image("img") == ["mock-qr"]

    fake_dlg = object()
    monkeypatch.setattr(PT, "LoginBrowser", fake_dlg)
    assert PT._resolve_lazy_export("LoginBrowser") is fake_dlg
    assert PT.LoginBrowser is fake_dlg


def test_capture_page_lazy_subpages_and_shutdown_guard(request):
    qapp(request)
    host = _FakeHost()
    pc = PC.CapturePage(host)
    try:
        assert pc._bulk_built is False
        assert pc._tor_built is False
        assert "_pick_tor_btn" not in pc.__dict__
        assert "bulk_w" not in pc.__dict__
        assert "tor_w" not in pc.__dict__

        # refresh_bt_state must not eagerly construct tor_w
        pc.refresh_bt_state()
        assert pc._tor_built is False

        # Transparent lazy attribute access constructs tor_w
        tor_btn = pc._pick_tor_btn
        assert tor_btn is not None
        assert pc._tor_built is True
        assert pc._bulk_built is False

        # Switching mode builds bulk_w
        pc._on_mode("bulk")
        assert pc._bulk_built is True
        assert pc.sub_stack.currentIndex() == 1
    finally:
        pc.shutdown()
        pc.deleteLater()

    # Post-shutdown guard: fresh instance shut down before lazy build must not build
    pc2 = PC.CapturePage(host)
    pc2.shutdown()
    try:
        with pytest.raises(AttributeError):
            _ = pc2._pick_tor_btn
        assert pc2._tor_built is False
    finally:
        pc2.deleteLater()


def test_transfers_page_lazy_subpages_and_shutdown_guard(request):
    qapp(request)
    host = _FakeHost()
    tp = PT.TransfersPage(host)
    try:
        assert tp._bulk_built is False
        assert tp._arch_built is False
        assert "arch_sel_all_cb" not in tp.__dict__
        assert "bulk_sel_all_cb" not in tp.__dict__

        # apply_theme must not eagerly construct bulk_page or arch_page
        tp.apply_theme()
        assert tp._bulk_built is False
        assert tp._arch_built is False

        # Transparent lazy attribute access
        arch_cb = tp.arch_sel_all_cb
        assert arch_cb is not None
        assert tp._arch_built is True
        assert tp._bulk_built is False

        bulk_cb = tp.bulk_sel_all_cb
        assert bulk_cb is not None
        assert tp._bulk_built is True
    finally:
        tp.shutdown()
        tp.deleteLater()

    # Post-shutdown guard
    tp2 = PT.TransfersPage(host)
    tp2.shutdown()
    try:
        with pytest.raises(AttributeError):
            _ = tp2.arch_sel_all_cb
        with pytest.raises(AttributeError):
            _ = tp2.bulk_sel_all_cb
        assert tp2._arch_built is False
        assert tp2._bulk_built is False
    finally:
        tp2.deleteLater()


def test_worker_abandon_and_disconnect_all_present():
    pt_src = (_ROOT / "cozone/gui/studio/page_transfers.py").read_text(encoding="utf-8")
    assert "FnWorker(_load_archive_payload, abandon=True)" in pt_src
    assert pt_src.count("disconnect_all(") >= 4
    pcc_src = (_ROOT / "cozone/gui/studio/page_control_center.py").read_text(encoding="utf-8")
    assert "w = FnWorker(_work, abandon=True)" in pcc_src
    assert "disconnect_all(worker.done)" in pcc_src


def test_control_center_clone_settings_isolation_and_speed():
    src = Settings()
    src.limits["bilibili"] = 7
    src.cookies["bilibili"]["mode"] = "browser"
    src.paused_platforms["youtube"] = {"reason": "rate", "since": 123.0}
    src.ig_pacing["wait"] = [1, 2, 3]
    src.bulk_pacing["default"] = {"min": 2, "max": 5}
    src.my_platforms = ["bilibili", "youtube"]
    src.load_recovered = {"source": "bak", "at": 10.0, "aside": "x"}

    clone = PCC.ControlCenterPage._clone_settings(src)
    assert clone is not src
    clone.limits["bilibili"] = 99
    clone.cookies["bilibili"]["mode"] = "file"
    clone.paused_platforms["youtube"]["reason"] = "changed"
    clone.ig_pacing["wait"].append(4)
    clone.bulk_pacing["default"]["min"] = 99
    clone.my_platforms.append("douyin")
    clone.load_recovered["source"] = "mut"

    assert src.limits["bilibili"] == 7
    assert src.cookies["bilibili"]["mode"] == "browser"
    assert src.paused_platforms["youtube"]["reason"] == "rate"
    assert src.ig_pacing["wait"] == [1, 2, 3]
    assert src.bulk_pacing["default"]["min"] == 2
    assert src.my_platforms == ["bilibili", "youtube"]
    assert src.load_recovered["source"] == "bak"

    t0 = time.perf_counter()
    for _ in range(50):
        PCC.ControlCenterPage._clone_settings(src)
    fast_dt = time.perf_counter() - t0

    t1 = time.perf_counter()
    for _ in range(50):
        c2 = Settings()
        for k, v in {f.name: copy.deepcopy(getattr(src, f.name)) for f in src.__dataclass_fields__.values()}.items():
            setattr(c2, k, copy.deepcopy(v))
    slow_dt = time.perf_counter() - t1
    assert fast_dt < slow_dt, f"expected fast clone ({fast_dt:.4f}s) < double deepcopy ({slow_dt:.4f}s)"


def test_control_center_search_cached_fast(request, monkeypatch):
    qapp(request)
    host = _FakeHost()
    pcc = PCC.ControlCenterPage(host)
    try:
        # Warm all tabs and index cache
        pcc._on_search("proxy")
        assert len(pcc._section_cards_cache) == len(pcc._TAB_ORDER)
        assert len(pcc._card_search_cache) > 0

        # Warm cached search must NOT call _card_search_text / _card_title_text / findChildren on cards
        orig_st = pcc._card_search_text
        orig_tt = pcc._card_title_text
        spy_st = MagicMock(side_effect=orig_st)
        spy_tt = MagicMock(side_effect=orig_tt)
        monkeypatch.setattr(pcc, "_card_search_text", spy_st)
        monkeypatch.setattr(pcc, "_card_title_text", spy_tt)

        # Warm the target tab selection so we measure pure _on_search filtering
        samples = []
        for q in ("proxy", "proxy", "代理", "theme", "ffmpeg", "nonexistent_xyz_token"):
            t0 = time.perf_counter()
            pcc._on_search(q)
            samples.append((time.perf_counter() - t0) * 1000.0)
        assert spy_st.call_count == 0
        assert spy_tt.call_count == 0
        # Repeated same-tab warm search must be ultra-fast
        repeat_samples = []
        for _ in range(20):
            t0 = time.perf_counter()
            pcc._on_search("nonexistent_xyz_token")
            repeat_samples.append((time.perf_counter() - t0) * 1000.0)
        repeat_samples.sort()
        assert repeat_samples[10] < 0.15, f"median warm _on_search too slow: {repeat_samples[10]:.4f}ms"

        # Invalidation clears cache cleanly
        pcc._invalidate_card_search_cache("general")
        assert "general" not in pcc._section_cards_cache
        pcc._invalidate_card_search_cache()
        assert not pcc._section_cards_cache
        assert not pcc._card_search_cache
    finally:
        pcc.shutdown()
        pcc.deleteLater()
