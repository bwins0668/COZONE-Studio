"""Tests for v1100 j05: lazy Discover/Sniff/Subscriptions init, theme dedup, and 10 network worker guards."""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _read_ast(rel_path: str) -> tuple[str, ast.Module]:
    src = (ROOT / rel_path).read_text(encoding="utf-8")
    return src, ast.parse(src, filename=rel_path)


def _has_abandon_true(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "abandon" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return True
    return False


def _fnworker_calls(tree: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "FnWorker"
    ]


class _FakeSubsHost(QObject):
    subscriptions_changed = Signal()
    library_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.subs = []
        self.subs_loading = False
        self.library = None
        self.sched = None
        self.s = SimpleNamespace(proxy_for=lambda _k: "")

    def admit_text(self, _text: str):
        return (1, 0, [])


def test_no_task_model_imports_in_sniff_and_share_picker() -> None:
    for rel in (
        "cozone/gui/studio/page_sniff.py",
        "cozone/gui/studio/share_picker_dialog.py",
    ):
        src, tree = _read_ast(rel)
        assert "task_model" not in src, f"{rel} still references task_model"
        imported = [
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "qt_utils"
            for alias in node.names
        ]
        assert "fmt_bytes" in imported, f"{rel} should import fmt_bytes from .qt_utils"


def test_lazy_exports_contract_and_globals_first(monkeypatch: pytest.MonkeyPatch) -> None:
    import cozone.gui.resource_search_dialog as rsd
    import cozone.gui.studio.page_subscriptions as ps

    assert set(rsd._LAZY_EXPORTS) >= {"ResourceSourcesDialog", "ResourceSourcesModel"}
    assert set(ps._LAZY_EXPORTS) >= {
        "KeywordWatch",
        "KeywordWatchStore",
        "check_keyword_watch",
        "validate_watch_patterns",
        "NetdiskHit",
        "NetdiskSourceStore",
    }

    sentinel_a = object()
    monkeypatch.setattr(rsd, "ResourceSourcesDialog", sentinel_a, raising=False)
    assert rsd.__getattr__("ResourceSourcesDialog") is sentinel_a

    sentinel_b = object()
    monkeypatch.setattr(ps, "KeywordWatchStore", sentinel_b, raising=False)
    assert ps.__getattr__("KeywordWatchStore") is sentinel_b

    with pytest.raises(AttributeError):
        rsd.__getattr__("DefinitelyNotExported")
    with pytest.raises(AttributeError):
        ps.__getattr__("DefinitelyNotExported")


def test_discover_magnet_widget_no_eager_proxy_and_passes_preloaded() -> None:
    src, tree = _read_ast("cozone/gui/studio/page_discover.py")
    fn = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_create_magnet_widget"
    )
    fn_src = ast.get_source_segment(src, fn) or ""
    assert "self._proxy_manager_obj()\n" not in fn_src
    assert "proxy_provider=lambda: self._proxy_manager_obj().acquire()" in fn_src
    assert "preloaded_sources=" in fn_src
    assert "preloaded_catalog=" in fn_src


def test_resource_search_widget_skips_reconcile_when_preloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    _ensure_app()
    from cozone.core.resource_models import Catalog
    import cozone.gui.resource_search_dialog as rsd

    called = {"state": 0, "reconcile": 0}

    def _boom_state(_store):
        called["state"] += 1
        raise AssertionError("resource_catalog_state should not be called when preloaded")

    def _boom_reconcile(*_a, **_kw):
        called["reconcile"] += 1
        raise AssertionError("reconcile_resource_sources should not be called when preloaded")

    monkeypatch.setattr(rsd, "resource_catalog_state", _boom_state)
    monkeypatch.setattr(rsd, "reconcile_resource_sources", _boom_reconcile)

    fake_store = MagicMock()
    fake_ctrl = MagicMock()
    fake_ctrl.sources = ()
    w = rsd.ResourceSearchWidget(
        store=fake_store,
        controller=fake_ctrl,
        embedded_in_discover=True,
        preloaded_catalog=Catalog((), {}, ()),
        preloaded_sources=(),
        preloaded_provenance=None,
        preloaded_omitted=(),
    )
    try:
        assert called == {"state": 0, "reconcile": 0}
    finally:
        w.shutdown()
        w.deleteLater()


def test_discover_and_sniff_apply_theme_signature_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    _ensure_app()
    from cozone.gui.studio.page_discover import DiscoverHubPage
    from cozone.gui.studio.page_sniff import SniffStudioPage

    discover = DiscoverHubPage(_FakeSubsHost())
    try:
        calls = 0
        orig = discover._refresh_header_icons

        def _count(*a, **kw):
            nonlocal calls
            calls += 1
            return orig(*a, **kw)

        monkeypatch.setattr(discover, "_refresh_header_icons", _count)
        discover.apply_theme()
        discover.apply_theme()
        assert calls == 0, "Repeated apply_theme with same sig must be skipped"
        discover._tab_states[discover.current_tab()] = "error"
        discover.apply_theme()
        assert calls == 1, "State change must invalidate _applied_theme_sig"
    finally:
        if hasattr(discover, "shutdown"):
            discover.shutdown()
        discover.deleteLater()

    host = _FakeSubsHost()
    sniff = SniffStudioPage(host)
    try:
        polish_calls = 0
        orig_ensure = SniffStudioPage._ensure_wcag_fg if hasattr(SniffStudioPage, "_ensure_wcag_fg") else None
        assert orig_ensure is None
        import cozone.gui.studio.page_sniff as ps_mod

        orig_set_fg = ps_mod._set_label_fg

        def _count_fg(*a, **kw):
            nonlocal polish_calls
            polish_calls += 1
            return orig_set_fg(*a, **kw)

        monkeypatch.setattr(ps_mod, "_set_label_fg", _count_fg)
        sniff.apply_theme()
        sniff.apply_theme()
        assert polish_calls == 0, "Repeated SniffStudioPage.apply_theme with same sig must be skipped"
        sniff._applied_theme_sig = ("__force_stale__", 0)
        sniff.apply_theme()
        assert polish_calls > 0
    finally:
        sniff.shutdown()
        sniff.deleteLater()


def test_subscriptions_lazy_kw_page_and_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _ensure_app()
    import cozone.core.settings as _settings
    from cozone.gui.studio.page_subscriptions import SubscriptionsPage

    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)

    src, tree = _read_ast("cozone/gui/studio/page_subscriptions.py")
    cls_node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SubscriptionsPage")
    methods = {n.name for n in cls_node.body if isinstance(n, ast.FunctionDef)}
    assert "_build_keywords_page" in methods
    assert "__getattr__" in methods
    assert "QObject.connect(" in src

    host = _FakeSubsHost()
    page = SubscriptionsPage(host)
    try:
        assert page._kw_built is False
        assert page._kw_store_obj is None

        # Accessing a lazy keyword attribute materializes cleanly without recursion.
        edit = page.kw_add_edit
        assert edit is not None
        assert page._kw_built is True
        assert page._kw_store_obj is None

        # Setter works for test doubles.
        fake_store = MagicMock()
        fake_store.load.return_value = ()
        page._kw_store = fake_store
        assert page._kw_store is fake_store
        page.shutdown()
        fake_store.close.assert_called_once()
    finally:
        page.shutdown()
        page.deleteLater()


def test_all_10_network_workers_abandon_and_teardown_guards() -> None:
    # netdisk_search_widget.py: 4 FnWorkers, all abandon=True + disconnect_all
    nd_src, nd_tree = _read_ast("cozone/gui/studio/netdisk_search_widget.py")
    nd_calls = _fnworker_calls(nd_tree)
    assert len(nd_calls) == 4
    assert all(_has_abandon_true(c) for c in nd_calls)
    assert nd_src.count("disconnect_all(") >= 8

    # netdisk_sources_dialog.py: 2 FnWorkers
    ns_src, ns_tree = _read_ast("cozone/gui/studio/netdisk_sources_dialog.py")
    ns_calls = _fnworker_calls(ns_tree)
    assert len(ns_calls) == 2
    assert all(_has_abandon_true(c) for c in ns_calls)
    assert ns_src.count("QObject.connect(") >= 2
    assert ns_src.count("disconnect_all(") >= 3

    # share_picker_dialog.py: 1 FnWorker
    sp_src, sp_tree = _read_ast("cozone/gui/studio/share_picker_dialog.py")
    sp_calls = _fnworker_calls(sp_tree)
    assert len(sp_calls) == 1
    assert _has_abandon_true(sp_calls[0])
    assert "QObject.connect(" in sp_src
    assert sp_src.count("disconnect_all(") >= 2

    # web_scrape_dialog.py: 1 FnWorker
    ws_src, ws_tree = _read_ast("cozone/gui/studio/web_scrape_dialog.py")
    ws_calls = _fnworker_calls(ws_tree)
    assert len(ws_calls) == 1
    assert _has_abandon_true(ws_calls[0])
    assert "QObject.connect(" in ws_src
    assert ws_src.count("disconnect_all(") >= 2

    # accounts_overlay.py: 1 FnWorker
    ao_src, ao_tree = _read_ast("cozone/gui/studio/accounts_overlay.py")
    ao_calls = _fnworker_calls(ao_tree)
    assert len(ao_calls) == 1
    assert _has_abandon_true(ao_calls[0])
    assert "QObject.connect(" in ao_src
    assert ao_src.count("disconnect_all(") >= 2

    # db_p5_section.py: _on_start_farm worker abandon=True + _progress guard
    p5_src, p5_tree = _read_ast("cozone/gui/studio/db_p5_section.py")
    farm_fn = next(
        n for n in ast.walk(p5_tree) if isinstance(n, ast.FunctionDef) and n.name == "_on_start_farm"
    )
    farm_calls = _fnworker_calls(farm_fn)
    assert len(farm_calls) == 1
    assert _has_abandon_true(farm_calls[0])
    farm_src = ast.get_source_segment(p5_src, farm_fn) or ""
    assert "if not self._shut and _qt_valid(self):" in farm_src
    assert "QObject.connect(" in farm_src
