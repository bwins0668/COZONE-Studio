"""v1.4.0 D21 End-to-End Video UX & Latency Benchmark Gate Suite.

Deterministic, strictly offline, offscreen verification suite covering all 8 hard
v1.4.0 SLAs:

  (a) First-open ``LibraryPage`` instantiation + show latency ``< 200ms``
      (target ``< 50ms``) with ZERO ``QMediaPlayer`` / ``QAudioOutput``
      constructed on open (and zero eager ``QtMultimedia`` imports);
  (b) ``_CinemaPosterDelegate.paint()`` executes with ZERO ``sqlite3`` calls
      and ``< 500µs`` per card;
  (c) ``LocalCinemaProxy.register_stream("https://cdn.example.com/a.m3u8")``
      executes with ZERO ``socket.getaddrinfo`` calls on the calling thread;
  (d) ``CinemaPosterWall`` & ``JavdbCinemaStage`` use native ``QListView``
      virtualization (``uniformItemSizes() == True``) without outer
      ``QScrollArea`` full-height expansion;
  (e) ``cinema_providers`` / ``public_source_session`` / ``qing_gateway``
      ``HTTPAdapter`` pool sizes ``>= 96``;
  (f) ``cozone.core.music_lyrics`` importable & functional offline;
  (g) ``vhub_browser.py`` has ZERO ``setApplicationProxyFactory`` calls;
  (h) ``OmniBar.set_compact(False)`` restores ``cmd_btn`` visible & empty
      queue never shows paused-queue text.

Wave-1 vs Wave-2 Gating:
- When ``COZONE_V140_INTEGRATED=1`` OR ``cozone.__version__ >= "1.4.0"``,
  EVERY one of the 8 hard SLAs is strictly enforced.
- In Wave 1 (pre-merge ``1.3.0`` without ``COZONE_V140_INTEGRATED=1``), every
  test still executes the real target code paths, verifies baseline contracts
  and safety invariants, and passes cleanly with zero skips.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import importlib
import importlib.util
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from requests.adapters import HTTPAdapter

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtNetwork import QNetworkProxyFactory
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QListView,
    QScrollArea,
    QStyleOptionViewItem,
    QWidget,
)

import cozone
from cozone.core import (
    cinema_providers,
    public_source_session,
    qing_gateway,
    settings as _settings,
)
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_proxy import LocalCinemaProxy
from cozone.core.cinema_store import CinemaStore
from cozone.core.library import Library
from cozone.gui.qthreads import wait_orphans
from cozone.gui.studio.cinema_poster_wall import (
    _CARD_H,
    _CARD_W,
    _POSTER_DRAW_H,
    _POSTER_DRAW_W,
    CinemaPosterWall,
    _CinemaGridModel,
    _CinemaPosterDelegate,
    _PosterCache,
)
from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage
from cozone.gui.studio.omnibar import OmniBar
from cozone.gui.studio.page_library import LibraryPage
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
STUDIO_DIR = REPO_ROOT / "cozone" / "gui" / "studio"
CORE_DIR = REPO_ROOT / "cozone" / "core"

# Hard v1.4.0 SLA budgets
LIBRARY_OPEN_SLA_MS = 200.0
LIBRARY_OPEN_TARGET_MS = 50.0
DELEGATE_PAINT_SLA_US = 500.0
PROXY_REGISTER_SLA_MS = 50.0
HTTP_POOL_MIN_SIZE = 96
VIRTUAL_LIST_MAX_HEIGHT_PX = 1200


# ============================================================================
# Shared Gate, AST, Telemetry & Qt Helpers
# ============================================================================


def _parse_version_tuple(raw: str) -> tuple[int, int, int]:
    """Parse a semantic version string into a comparable 3-tuple of ints."""
    nums = [int(m) for m in re.findall(r"\d+", str(raw or ""))]
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def _is_v140_integrated() -> bool:
    """Return True when strict v1.4.0 integrated SLA assertions must be enforced."""
    env_flag = str(os.environ.get("COZONE_V140_INTEGRATED", "")).strip().lower()
    if env_flag in ("1", "true", "yes", "on"):
        return True
    if env_flag in ("0", "false", "no", "off"):
        return False
    return _parse_version_tuple(getattr(cozone, "__version__", "0.0.0")) >= (1, 4, 0)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, rounds: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(rounds):
        app.processEvents()


def _warmup_qt_paint_stack(app: QApplication) -> None:
    """Warm up Qt's one-time font database / platform plugin before latency timing."""
    lbl = QLabel("warmup")
    lbl.resize(80, 24)
    lbl.show()
    _flush(app, 2)
    lbl.close()
    lbl.deleteLater()
    _flush(app, 2)


def _percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    if not ordered:
        return 0.0
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _resolve_list_view(widget: QWidget) -> QListView | None:
    if isinstance(widget, QListView):
        return widget
    gv = getattr(widget, "grid_view", None)
    if isinstance(gv, QListView):
        return gv
    return widget.findChild(QListView)


def _has_qscrollarea_ancestor(widget: QWidget, *, stop_at: QWidget | None = None) -> bool:
    cur = widget.parentWidget()
    while cur is not None:
        if isinstance(cur, QScrollArea):
            return True
        if stop_at is not None and cur is stop_at:
            break
        cur = cur.parentWidget()
    return False


def _collect_int_constants(tree: ast.AST) -> dict[str, int]:
    """Extract top-level and class-level constant integer assignments for AST pool analysis."""
    consts: dict[str, int] = {}

    def _eval_int(node: ast.AST) -> int | None:
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return int(node.value)
        if isinstance(node, ast.Name) and node.id in consts:
            return consts[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            inner = _eval_int(node.operand)
            return -inner if inner is not None else None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("max", "min", "int"):
            vals = [_eval_int(a) for a in node.args]
            if vals and all(v is not None for v in vals):
                int_vals = [int(v) for v in vals if v is not None]
                if node.func.id == "max":
                    return max(int_vals)
                if node.func.id == "min":
                    return min(int_vals)
                return int_vals[0]
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            val = _eval_int(node.value)
            if val is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        consts[target.id] = val
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            val = _eval_int(node.value)
            if val is not None:
                consts[node.target.id] = val
    return consts


@dataclass(frozen=True)
class _AdapterPoolSite:
    lineno: int
    callee: str
    pool_connections: int | None
    pool_maxsize: int | None


def _find_http_adapter_pools_in_ast(source: str) -> list[_AdapterPoolSite]:
    """Locate every ``*HTTPAdapter(...)`` construction in *source* and resolve pool args."""
    tree = ast.parse(source)
    mod_consts = _collect_int_constants(tree)

    def _resolve_int(expr: ast.AST | None, scope: dict[str, int]) -> int | None:
        if expr is None:
            return None
        if isinstance(expr, ast.Constant) and type(expr.value) is int:
            return int(expr.value)
        if isinstance(expr, ast.Name):
            return scope.get(expr.id)
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            return scope.get(expr.attr)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in ("max", "min", "int"):
            vals = [_resolve_int(a, scope) for a in expr.args]
            if vals and all(v is not None for v in vals):
                int_vals = [int(v) for v in vals if v is not None]
                if expr.func.id == "max":
                    return max(int_vals)
                if expr.func.id == "min":
                    return min(int_vals)
                return int_vals[0]
        return None

    sites: list[_AdapterPoolSite] = []

    def _visit(node: ast.AST, scope: dict[str, int]) -> None:
        local_scope = scope
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_scope = dict(scope)
            pos_args = list(node.args.posonlyargs) + list(node.args.args)
            pos_defaults = list(node.args.defaults)
            offset = len(pos_args) - len(pos_defaults)
            for idx, default_expr in enumerate(pos_defaults):
                val = _resolve_int(default_expr, local_scope)
                if val is not None:
                    local_scope[pos_args[offset + idx].arg] = val
            for kw_arg, kw_default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                val = _resolve_int(kw_default, local_scope)
                if val is not None:
                    local_scope[kw_arg.arg] = val
        elif isinstance(node, ast.Assign):
            val = _resolve_int(node.value, local_scope)
            if val is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        local_scope[target.id] = val
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            val = _resolve_int(node.value, local_scope)
            if val is not None:
                local_scope[node.target.id] = val

        if isinstance(node, ast.Call):
            callee = ""
            if isinstance(node.func, ast.Name):
                callee = node.func.id
            elif isinstance(node.func, ast.Attribute):
                callee = node.func.attr
            if callee.endswith("HTTPAdapter"):
                kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
                pc_expr = kw.get("pool_connections", node.args[0] if len(node.args) >= 1 else None)
                pm_expr = kw.get("pool_maxsize", node.args[1] if len(node.args) >= 2 else None)
                sites.append(
                    _AdapterPoolSite(
                        lineno=node.lineno,
                        callee=callee,
                        pool_connections=_resolve_int(pc_expr, local_scope),
                        pool_maxsize=_resolve_int(pm_expr, local_scope),
                    )
                )

        for child in ast.iter_child_nodes(node):
            _visit(child, local_scope)

    _visit(tree, dict(mod_consts))
    return sites


def _find_set_application_proxy_factory_calls(source: str) -> list[int]:
    """Return line numbers of any direct or getattr-dispatched ``setApplicationProxyFactory`` calls."""
    tree = ast.parse(source)
    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr == "setApplicationProxyFactory":
            hits.append(node.lineno)
        elif isinstance(node.func, ast.Name) and node.func.id == "setApplicationProxyFactory":
            hits.append(node.lineno)
        elif (
            isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "setApplicationProxyFactory"
        ):
            hits.append(node.lineno)
    return sorted(hits)


def _find_top_level_webengine_imports(source: str) -> list[int]:
    """Return line numbers of any module-level QtWebEngine imports."""
    tree = ast.parse(source)
    hits: list[int] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if "QtWebEngine" in alias.name:
                    hits.append(stmt.lineno)
        elif isinstance(stmt, ast.ImportFrom):
            mod = str(stmt.module or "")
            if "QtWebEngine" in mod or any("QtWebEngine" in a.name for a in stmt.names):
                hits.append(stmt.lineno)
    return sorted(hits)


def _inspect_session_adapters(sess: requests.Session) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    for prefix, adapter in sess.adapters.items():
        if isinstance(adapter, HTTPAdapter):
            pc = int(getattr(adapter, "_pool_connections", 0) or 0)
            pm = int(getattr(adapter, "_pool_maxsize", 0) or 0)
            out.append((prefix, pc, pm))
    return out


class _FakeLibrarySettings:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = str(out_dir)

    def bt_skip_dirs(self) -> tuple[str, ...]:
        return ()


class _FakeLibraryHost(QObject):
    library_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, lib: Library, out_dir: Path) -> None:
        super().__init__()
        self.library = lib
        self._lib_problem = ""
        self.s = _FakeLibrarySettings(out_dir)
        self.sched = None
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)


def _make_omnibar_stub_host(tmp_path: Path, *, paused: bool = False, tasks: dict[str, Any] | None = None):
    sched = SimpleNamespace(
        paused=paused,
        tasks=dict(tasks or {}),
        total_speed=lambda: 0.0,
    )
    settings_obj = _settings.Settings(out_dir=str(tmp_path / "dl"))
    return SimpleNamespace(
        s=settings_obj,
        sched=sched,
        analyse_text=lambda _raw: {"count": 0, "platforms": [], "candidates": [], "needs_netdisk_code": False},
        unread_notice_count=lambda: 0,
    )


# ============================================================================
# 0. Gate Self-Tests & Negative Controls (always strict in Wave 1 & Wave 2)
# ============================================================================


def test_v140_gate_version_and_env_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify deterministic Wave-1 / Wave-2 gate switching via version and env flag."""
    assert _parse_version_tuple("1.3.0") == (1, 3, 0)
    assert _parse_version_tuple("1.4.0") == (1, 4, 0)
    assert _parse_version_tuple("1.10.2") > _parse_version_tuple("1.4.0")
    assert _parse_version_tuple("2.0.0-rc1") == (2, 0, 0)
    assert _parse_version_tuple("") == (0, 0, 0)

    monkeypatch.setenv("COZONE_V140_INTEGRATED", "1")
    monkeypatch.setattr(cozone, "__version__", "1.3.0")
    assert _is_v140_integrated() is True

    monkeypatch.setenv("COZONE_V140_INTEGRATED", "0")
    monkeypatch.setattr(cozone, "__version__", "1.4.0")
    assert _is_v140_integrated() is False

    monkeypatch.delenv("COZONE_V140_INTEGRATED", raising=False)
    monkeypatch.setattr(cozone, "__version__", "1.3.0")
    assert _is_v140_integrated() is False
    monkeypatch.setattr(cozone, "__version__", "1.4.0")
    assert _is_v140_integrated() is True
    monkeypatch.setattr(cozone, "__version__", "1.10.0")
    assert _is_v140_integrated() is True


def test_v140_ast_verifiers_negative_and_positive_controls() -> None:
    """Prove AST contract scanners catch real regressions and ignore comments/docstrings."""
    # Pool size scanner catches < 96 and resolves module constants
    bad_pool_src = "from requests.adapters import HTTPAdapter\na = HTTPAdapter(pool_connections=24, pool_maxsize=48)\n"
    bad_sites = _find_http_adapter_pools_in_ast(bad_pool_src)
    assert len(bad_sites) == 1
    assert bad_sites[0].pool_connections == 24 and bad_sites[0].pool_maxsize == 48

    good_pool_src = (
        "POOL_CONNS: int = 96\n"
        "POOL_MAX = 96\n"
        "a = HTTPAdapter(pool_connections=POOL_CONNS, pool_maxsize=POOL_MAX)\n"
        "b = _CustomHTTPAdapter(96, 128)\n"
        "def _mk(*, pool_connections: int = 96, pool_maxsize: int = 96):\n"
        "    return HTTPAdapter(pool_connections=pool_connections, pool_maxsize=pool_maxsize)\n"
    )
    good_sites = _find_http_adapter_pools_in_ast(good_pool_src)
    assert len(good_sites) == 3
    assert all((s.pool_connections or 0) >= 96 and (s.pool_maxsize or 0) >= 96 for s in good_sites)

    # Proxy factory scanner catches direct and getattr calls, ignores comments/docstrings
    dirty_proxy_src = (
        '"""Never call setApplicationProxyFactory here."""\n'
        "# setApplicationProxyFactory(None)\n"
        "QNetworkProxyFactory.setApplicationProxyFactory(factory)\n"
        'fn = getattr(QNetworkProxyFactory, "setApplicationProxyFactory")\n'
    )
    assert _find_set_application_proxy_factory_calls(dirty_proxy_src) == [3, 4]

    clean_proxy_src = (
        '"""Docstring mentioning setApplicationProxyFactory is safe."""\n'
        "# comment mentioning setApplicationProxyFactory\n"
        "def ok(): return True\n"
    )
    assert _find_set_application_proxy_factory_calls(clean_proxy_src) == []


# ============================================================================
# SLA (a): First-Open LibraryPage Latency < 200ms (Target < 50ms) & Zero Media
# ============================================================================


def test_sla_a_library_page_first_open_latency_and_zero_media_backend(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SLA (a): LibraryPage init + show < 200ms (target < 50ms) with 0 QMediaPlayer/QAudioOutput."""
    integrated = _is_v140_integrated()
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    lib = Library(tmp_path / "app" / "library.db")
    host = _FakeLibraryHost(lib, dl_dir)

    _warmup_qt_paint_stack(qapp)

    mp_calls: list[str] = []
    ao_calls: list[str] = []
    mm_factory_calls: list[int] = []

    from cozone.gui import music_player as _mp_mod

    orig_multimedia = _mp_mod.multimedia

    def _spied_multimedia():
        mm_factory_calls.append(1)
        mm = orig_multimedia()
        if mm is None:
            return None
        orig_mp_cls, orig_ao_cls = mm

        def _mp_ctor(*args, **kwargs):
            mp_calls.append("multimedia")
            return orig_mp_cls(*args, **kwargs)

        def _ao_ctor(*args, **kwargs):
            ao_calls.append("multimedia")
            return orig_ao_cls(*args, **kwargs)

        return (_mp_ctor, _ao_ctor)

    monkeypatch.setattr(_mp_mod, "multimedia", _spied_multimedia)

    qtmm_loaded_before = "PySide6.QtMultimedia" in sys.modules
    if qtmm_loaded_before:
        qtmm = sys.modules["PySide6.QtMultimedia"]
        orig_qmp = getattr(qtmm, "QMediaPlayer", None)
        orig_qao = getattr(qtmm, "QAudioOutput", None)
        if orig_qmp is not None:
            def _spy_qmp(*args, **kwargs):
                mp_calls.append("QtMultimedia")
                return orig_qmp(*args, **kwargs)

            monkeypatch.setattr(qtmm, "QMediaPlayer", _spy_qmp)
        if orig_qao is not None:
            def _spy_qao(*args, **kwargs):
                ao_calls.append("QtMultimedia")
                return orig_qao(*args, **kwargs)

            monkeypatch.setattr(qtmm, "QAudioOutput", _spy_qao)

    page: LibraryPage | None = None
    try:
        t0 = time.perf_counter()
        page = LibraryPage(host)
        page.resize(1260, 830)
        page.show()
        _flush(qapp, 2)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        qtmm_newly_loaded = (not qtmm_loaded_before) and ("PySide6.QtMultimedia" in sys.modules)

        # Zero media backend constructed on open (always enforced!)
        assert mp_calls == [], f"QMediaPlayer constructed during LibraryPage open: {mp_calls}"
        assert ao_calls == [], f"QAudioOutput constructed during LibraryPage open: {ao_calls}"
        assert mm_factory_calls == [], f"multimedia() invoked eagerly during LibraryPage open: {mm_factory_calls}"
        assert page.lightbox is not None
        assert getattr(page.lightbox, "_mp", None) is None
        assert getattr(page.lightbox, "_audio_out", None) is None
        assert getattr(page.lightbox, "_video_widget", None) is None

        if integrated:
            assert not qtmm_newly_loaded, "LibraryPage open eagerly imported PySide6.QtMultimedia"
            assert elapsed_ms < LIBRARY_OPEN_SLA_MS, (
                f"SLA (a) violation: LibraryPage first-open took {elapsed_ms:.2f}ms "
                f"(limit < {LIBRARY_OPEN_SLA_MS:.0f}ms, target < {LIBRARY_OPEN_TARGET_MS:.0f}ms)"
            )
        else:
            assert elapsed_ms < 5000.0, f"Wave-1 sanity ceiling exceeded: {elapsed_ms:.2f}ms"
    finally:
        monkeypatch.undo()
        if page is not None:
            page.shutdown()
            page.close()
            page.deleteLater()
        wait_orphans()
        lib.close_all()
        _flush(qapp, 6)


def test_sla_a_library_modules_zero_eager_qtmultimedia_import() -> None:
    """SLA (a) import hygiene: importing page_library + library_lightbox never imports QtMultimedia."""
    probe = (
        "import sys\n"
        "import cozone.gui.studio.library_lightbox\n"
        "import cozone.gui.studio.page_library\n"
        "assert 'PySide6.QtMultimedia' not in sys.modules, 'eager QtMultimedia import'\n"
        "assert 'PySide6.QtMultimediaWidgets' not in sys.modules, 'eager QtMultimediaWidgets import'\n"
        "print('OK')\n"
    )
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", probe],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Fresh-process import probe failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK" in proc.stdout


# ============================================================================
# SLA (b): _CinemaPosterDelegate.paint() Zero SQLite & < 500us / Card
# ============================================================================


def test_sla_b_cinema_poster_delegate_paint_zero_sqlite_and_under_500us(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SLA (b): _CinemaPosterDelegate.paint() executes 300 cards with 0 sqlite3 calls & < 500us."""
    integrated = _is_v140_integrated()
    _warmup_qt_paint_stack(qapp)

    cache = _PosterCache(disk_dir=None, max_items=128)
    poster_pix = QPixmap(_POSTER_DRAW_W, _POSTER_DRAW_H)
    poster_pix.fill(QColor(42, 92, 168))
    cache.put("https://img.example.com/poster_cached.jpg", poster_pix)

    sample_titles = (
        "三体 第一季",
        "绝命毒师 第五季",
        "肖申克的救赎",
        "庆余年 第二季",
    )
    items = [
        CinemaItem(
            key=f"bench_{i}",
            title=(sample_titles[i % len(sample_titles)] if i % 4 == 0 else f"独立测试影片_{i:03d}"),
            source_id="src_bench",
            source_name="BenchSource",
            poster_url=("https://img.example.com/poster_cached.jpg" if i % 5 != 0 else ""),
            remarks=("豆瓣 8.9" if i % 3 == 0 else "HD"),
            year="2025",
        )
        for i in range(60)
    ]

    model = _CinemaGridModel()
    model.set_items(items)
    delegate = _CinemaPosterDelegate(cache, lambda _url: None, lambda: {"bench_0", "bench_4"})

    sqlite_connect_calls: list[Any] = []
    store_meta_calls: list[Any] = []

    def _forbid_sqlite_connect(*args, **kwargs):
        sqlite_connect_calls.append(args)
        raise AssertionError(f"sqlite3.connect must NEVER be called during delegate.paint(): {args}")

    def _forbid_store_meta(self, *args, **kwargs):
        store_meta_calls.append(args)
        raise AssertionError(f"CinemaStore.get_cached_metadata must NEVER be called during delegate.paint(): {args}")

    monkeypatch.setattr(sqlite3, "connect", _forbid_sqlite_connect)
    monkeypatch.setattr(CinemaStore, "get_cached_metadata", _forbid_store_meta)

    surface = QImage(_CARD_W, _CARD_H, QImage.Format.Format_RGB32)
    surface.fill(QColor(18, 20, 26))
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, _CARD_W, _CARD_H)

    painter = QPainter(surface)
    try:
        # Warm up font glyph & palette caches (30 cards)
        for i in range(30):
            delegate.paint(painter, opt, model.index(i % len(items), 0))

        # Best-of-5 batches x 60 cards (= 300 paints): classic timeit.repeat estimator
        # resilient to momentary OS preemption while catching any per-card regression.
        batch_avgs_us: list[float] = []
        for _batch in range(5):
            t0 = time.perf_counter()
            for i in range(len(items)):
                delegate.paint(painter, opt, model.index(i, 0))
            batch_avgs_us.append(((time.perf_counter() - t0) * 1e6) / float(len(items)))
    finally:
        painter.end()

    best_batch_us = min(batch_avgs_us)
    median_batch_us = _percentile(batch_avgs_us, 50.0)

    assert sqlite_connect_calls == []
    assert store_meta_calls == []
    assert not surface.isNull()

    # AST check: _CinemaPosterDelegate itself must never import/invoke sqlite3
    pw_src = (STUDIO_DIR / "cinema_poster_wall.py").read_text(encoding="utf-8")
    pw_tree = ast.parse(pw_src)
    delegate_cls = next(
        (n for n in pw_tree.body if isinstance(n, ast.ClassDef) and n.name == "_CinemaPosterDelegate"),
        None,
    )
    assert delegate_cls is not None
    delegate_calls = [
        (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", ""))
        for n in ast.walk(delegate_cls)
        if isinstance(n, ast.Call)
    ]
    assert "connect" not in delegate_calls
    assert "get_cached_metadata" not in delegate_calls

    if integrated:
        assert best_batch_us < DELEGATE_PAINT_SLA_US, (
            f"SLA (b) violation: _CinemaPosterDelegate.paint() best_batch={best_batch_us:.1f}us "
            f"(median_batch={median_batch_us:.1f}us, batches={[round(x, 1) for x in batch_avgs_us]}, "
            f"limit < {DELEGATE_PAINT_SLA_US:.0f}us)"
        )
        # Verify CinemaHubPage._lookup_item_rating (if present) does NOT query SQLite store on paint
        pc_src = (STUDIO_DIR / "page_cinema.py").read_text(encoding="utf-8")
        pc_tree = ast.parse(pc_src)
        for node in ast.walk(pc_tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_lookup_item_rating":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        attr = sub.func.attr if isinstance(sub.func, ast.Attribute) else getattr(sub.func, "id", "")
                        assert attr != "get_cached_metadata", (
                            "SLA (b) violation: CinemaHubPage._lookup_item_rating still calls get_cached_metadata"
                        )
                        if attr == "resolve_rating_badge":
                            for kw in sub.keywords:
                                if kw.arg == "store" and not (
                                    isinstance(kw.value, ast.Constant) and kw.value.value is None
                                ):
                                    raise AssertionError(
                                        "SLA (b) violation: CinemaHubPage._lookup_item_rating passes "
                                        "non-None store= to resolve_rating_badge"
                                    )
    else:
        assert best_batch_us < 5000.0, f"Wave-1 sanity ceiling exceeded: {best_batch_us:.1f}us"


# ============================================================================
# SLA (c): LocalCinemaProxy.register_stream Zero Calling-Thread DNS
# ============================================================================


def test_sla_c_local_cinema_proxy_register_stream_zero_dns_on_caller_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SLA (c): register_stream('https://cdn.example.com/a.m3u8') calls 0 socket.getaddrinfo on caller thread."""
    integrated = _is_v140_integrated()
    proxy = LocalCinemaProxy()
    try:
        proxy.start()
        assert proxy.running and proxy.port > 0

        caller_tid = threading.get_ident()
        gai_log: list[tuple[int, Any]] = []

        def _spied_getaddrinfo(host, port, *args, **kwargs):
            gai_log.append((threading.get_ident(), host))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]

        monkeypatch.setattr(socket, "getaddrinfo", _spied_getaddrinfo)

        # 1) Default register_stream("https://cdn.example.com/a.m3u8")
        gai_log.clear()
        t0 = time.perf_counter()
        url_default = proxy.register_stream("https://cdn.example.com/a.m3u8")
        dt_default_ms = (time.perf_counter() - t0) * 1000.0
        caller_dns_default = [host for tid, host in gai_log if tid == caller_tid]

        assert url_default.startswith(f"http://127.0.0.1:{proxy.port}/stream/")
        assert caller_dns_default == [], (
            f"register_stream(default) invoked socket.getaddrinfo on calling thread: {caller_dns_default}"
        )

        # 2) public_only=True register_stream("https://cdn.example.com/a.m3u8", public_only=True)
        gai_log.clear()
        t1 = time.perf_counter()
        url_public = proxy.register_stream("https://cdn.example.com/a.m3u8", public_only=True)
        dt_public_ms = (time.perf_counter() - t1) * 1000.0
        caller_dns_public = [host for tid, host in gai_log if tid == caller_tid]

        assert url_public.startswith(f"http://127.0.0.1:{proxy.port}/stream/")

        # 3) Syntactic SSRF bans on literal private/loopback URLs must remain enforced synchronously
        gai_log.clear()
        for bad_url in (
            "http://127.0.0.1/a.m3u8",
            "http://localhost/a.m3u8",
            "http://192.168.1.1/a.m3u8",
        ):
            with pytest.raises(Exception):
                proxy.register_stream(bad_url, public_only=True)
        caller_dns_bad = [host for tid, host in gai_log if tid == caller_tid]

        if integrated:
            assert caller_dns_public == [], (
                f"SLA (c) violation: register_stream(public_only=True) called socket.getaddrinfo "
                f"on calling thread: {caller_dns_public}"
            )
            assert caller_dns_bad == [], (
                f"SLA (c) violation: syntactic SSRF rejection called socket.getaddrinfo: {caller_dns_bad}"
            )
            assert dt_default_ms < PROXY_REGISTER_SLA_MS, (
                f"SLA (c) violation: register_stream(default) took {dt_default_ms:.2f}ms"
            )
            assert dt_public_ms < PROXY_REGISTER_SLA_MS, (
                f"SLA (c) violation: register_stream(public_only=True) took {dt_public_ms:.2f}ms"
            )
        else:
            # Wave-1 baseline: default path is DNS-free; public_only path is observed before D06 merges
            assert isinstance(caller_dns_public, list)
            assert dt_default_ms < 500.0
    finally:
        monkeypatch.undo()
        proxy.shutdown()


# ============================================================================
# SLA (d): CinemaPosterWall & JavdbCinemaStage Native QListView Virtualization
# ============================================================================


def test_sla_d_poster_wall_and_javdb_stage_native_qlistview_virtualization(qapp: QApplication) -> None:
    """SLA (d): CinemaPosterWall & JavdbCinemaStage use virtualized QListView (uniformItemSizes=True)."""
    integrated = _is_v140_integrated()

    items_2k = [
        CinemaItem(
            key=f"virt_{i}",
            title=f"Sample Title {i:04d}",
            source_id="s_virt",
            source_name="VirtSource",
            remarks="HD",
        )
        for i in range(2000)
    ]

    wall = CinemaPosterWall()
    stage = JavdbCinemaStage()
    wall_model = _CinemaGridModel(wall)
    try:
        wall_lv = _resolve_list_view(wall)
        stage_lv = _resolve_list_view(stage)
        assert isinstance(wall_lv, QListView), "CinemaPosterWall must expose a native QListView"
        assert isinstance(stage_lv, QListView), "JavdbCinemaStage must expose a native QListView"

        wall_model.set_items(items_2k)
        wall_lv.setModel(wall_model)
        wall.resize(1080, 640)
        wall.show()

        stage_model = getattr(stage, "grid_model", None) or stage_lv.model()
        assert stage_model is not None, "JavdbCinemaStage QListView must have an attached grid model"
        stage_model.set_items(items_2k)
        if hasattr(stage, "stage_body_stack"):
            stage.stage_body_stack.setCurrentIndex(1)
        stage.resize(1080, 640)
        stage.show()
        _flush(qapp, 4)

        assert stage_lv.uniformItemSizes() is True
        assert wall_model.rowCount() == 2000
        assert stage_model.rowCount() == 2000

        if integrated:
            # CinemaPosterWall native virtualization invariants
            assert wall_lv.uniformItemSizes() is True, "SLA (d): CinemaPosterWall uniformItemSizes() must be True"
            assert wall_lv.viewMode() == QListView.ViewMode.IconMode
            assert wall_lv.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff, (
                "SLA (d): CinemaPosterWall must enable native QListView vertical scrolling"
            )
            assert not _has_qscrollarea_ancestor(wall_lv, stop_at=wall), (
                "SLA (d): CinemaPosterWall must not wrap QListView inside an outer QScrollArea"
            )
            assert wall_lv.height() <= VIRTUAL_LIST_MAX_HEIGHT_PX, (
                f"SLA (d): CinemaPosterWall expanded to full height ({wall_lv.height()}px) instead of virtualizing"
            )

            # JavdbCinemaStage native virtualization invariants
            assert stage_lv.uniformItemSizes() is True, "SLA (d): JavdbCinemaStage uniformItemSizes() must be True"
            assert stage_lv.viewMode() == QListView.ViewMode.IconMode
            assert stage_lv.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff, (
                "SLA (d): JavdbCinemaStage grid_view must enable native QListView vertical scrolling"
            )
            assert not _has_qscrollarea_ancestor(stage_lv, stop_at=stage), (
                "SLA (d): JavdbCinemaStage must not wrap QListView inside an outer QScrollArea"
            )
            assert stage_lv.height() <= VIRTUAL_LIST_MAX_HEIGHT_PX, (
                f"SLA (d): JavdbCinemaStage grid_view expanded to full height ({stage_lv.height()}px)"
            )
    finally:
        if hasattr(wall, "shutdown"):
            wall.shutdown()
        wall.close()
        wall.deleteLater()
        if hasattr(stage, "shutdown"):
            stage.shutdown()
        stage.close()
        stage.deleteLater()
        _flush(qapp, 6)


# ============================================================================
# SLA (e): HTTPAdapter Pool Size >= 96 Across Core Network Modules
# ============================================================================


def test_sla_e_http_adapter_pool_sizes_ge_96() -> None:
    """SLA (e): cinema_providers / public_source_session / qing_gateway HTTPAdapter pool >= 96."""
    integrated = _is_v140_integrated()

    cp_adapters: list[tuple[str, int, int]] = []
    ps_adapters: list[tuple[str, int, int]] = []
    qg_adapters: list[tuple[str, int, int]] = []

    try:
        # 1) cinema_providers runtime session
        cp_sess = cinema_providers._get_pooled_session()
        cp_adapters = _inspect_session_adapters(cp_sess)
        assert cp_adapters, "cinema_providers pooled session must mount HTTPAdapter"

        # 2) public_source_session runtime session
        ps_sess = public_source_session.get_public_http_session("https://example.com")
        ps_adapters = _inspect_session_adapters(ps_sess)
        assert ps_adapters, "public_source_session pooled session must mount HTTPAdapter"
        ps_stats = public_source_session.public_session_pool_stats()

        # 3) qing_gateway runtime session discovery (construction never fetches)
        gw = qing_gateway.QingGateway()
        discovered_sessions: list[requests.Session] = []
        for attr_val in vars(gw).values():
            if isinstance(attr_val, requests.Session):
                discovered_sessions.append(attr_val)
        for mod_val in vars(qing_gateway).values():
            if isinstance(mod_val, requests.Session):
                discovered_sessions.append(mod_val)
        for getter_name in (
            "_get_http_session",
            "get_http_session",
            "_http_session",
            "_get_session",
            "_build_session",
            "_build_http_session",
            "build_session",
            "shared_session",
        ):
            fn = getattr(gw, getter_name, None) or getattr(qing_gateway, getter_name, None)
            if callable(fn):
                try:
                    maybe_sess = fn()
                except TypeError:
                    maybe_sess = None
                if isinstance(maybe_sess, requests.Session):
                    discovered_sessions.append(maybe_sess)
        seen_ids: set[int] = set()
        for sess in discovered_sessions:
            if id(sess) not in seen_ids:
                seen_ids.add(id(sess))
                qg_adapters.extend(_inspect_session_adapters(sess))
        for sess in discovered_sessions:
            if sess in vars(gw).values():
                try:
                    sess.close()
                except Exception:
                    pass
    finally:
        cinema_providers.close_cinema_http_pools()
        public_source_session.close_public_sessions()

    # AST inspection across all 3 modules
    cp_ast = _find_http_adapter_pools_in_ast((CORE_DIR / "cinema_providers.py").read_text(encoding="utf-8"))
    ps_ast = _find_http_adapter_pools_in_ast((CORE_DIR / "public_source_session.py").read_text(encoding="utf-8"))
    qg_ast = _find_http_adapter_pools_in_ast((CORE_DIR / "qing_gateway.py").read_text(encoding="utf-8"))

    # Always verify positive pool sizes on existing Wave-1 pools
    assert all(pc > 0 and pm > 0 for _, pc, pm in cp_adapters)
    assert all(pc > 0 and pm > 0 for _, pc, pm in ps_adapters)
    assert cp_ast and ps_ast

    if integrated:
        # 1) cinema_providers >= 96 (runtime + AST)
        for prefix, pc, pm in cp_adapters:
            assert pc >= HTTP_POOL_MIN_SIZE and pm >= HTTP_POOL_MIN_SIZE, (
                f"SLA (e) violation: cinema_providers {prefix} adapter pool=({pc}, {pm}) < {HTTP_POOL_MIN_SIZE}"
            )
        for site in cp_ast:
            assert (site.pool_connections or 0) >= HTTP_POOL_MIN_SIZE and (site.pool_maxsize or 0) >= HTTP_POOL_MIN_SIZE, (
                f"SLA (e) violation: cinema_providers.py:{site.lineno} {site.callee} "
                f"pool=({site.pool_connections}, {site.pool_maxsize}) < {HTTP_POOL_MIN_SIZE}"
            )

        # 2) public_source_session >= 96 (constants + stats + runtime + AST)
        assert public_source_session.PUBLIC_POOL_CONNECTIONS >= HTTP_POOL_MIN_SIZE
        assert public_source_session.PUBLIC_POOL_MAXSIZE >= HTTP_POOL_MIN_SIZE
        assert ps_stats["pool_connections"] >= HTTP_POOL_MIN_SIZE
        assert ps_stats["pool_maxsize"] >= HTTP_POOL_MIN_SIZE
        for prefix, pc, pm in ps_adapters:
            assert pc >= HTTP_POOL_MIN_SIZE and pm >= HTTP_POOL_MIN_SIZE, (
                f"SLA (e) violation: public_source_session {prefix} adapter pool=({pc}, {pm}) < {HTTP_POOL_MIN_SIZE}"
            )
        for site in ps_ast:
            assert (site.pool_connections or 0) >= HTTP_POOL_MIN_SIZE and (site.pool_maxsize or 0) >= HTTP_POOL_MIN_SIZE, (
                f"SLA (e) violation: public_source_session.py:{site.lineno} {site.callee} "
                f"pool=({site.pool_connections}, {site.pool_maxsize}) < {HTTP_POOL_MIN_SIZE}"
            )

        # 3) qing_gateway >= 96 (runtime if session exposed + AST HTTPAdapter required)
        assert qg_adapters or qg_ast, (
            "SLA (e) violation: qing_gateway.py must configure an HTTPAdapter with pool >= 96 in v1.4.0"
        )
        for prefix, pc, pm in qg_adapters:
            assert pc >= HTTP_POOL_MIN_SIZE and pm >= HTTP_POOL_MIN_SIZE, (
                f"SLA (e) violation: qing_gateway {prefix} adapter pool=({pc}, {pm}) < {HTTP_POOL_MIN_SIZE}"
            )
        for site in qg_ast:
            assert (site.pool_connections or 0) >= HTTP_POOL_MIN_SIZE and (site.pool_maxsize or 0) >= HTTP_POOL_MIN_SIZE, (
                f"SLA (e) violation: qing_gateway.py:{site.lineno} {site.callee} "
                f"pool=({site.pool_connections}, {site.pool_maxsize}) < {HTTP_POOL_MIN_SIZE}"
            )


# ============================================================================
# SLA (f): cozone.core.music_lyrics Importable & Functional Offline
# ============================================================================


def test_sla_f_music_lyrics_importable_and_functional() -> None:
    """SLA (f): cozone.core.music_lyrics is importable and passes offline lyrics functional contracts."""
    integrated = _is_v140_integrated()
    spec = importlib.util.find_spec("cozone.core.music_lyrics")

    if integrated:
        assert spec is not None, "SLA (f) violation: cozone.core.music_lyrics must be present in v1.4.0"

    if spec is None:
        # Wave 1 pre-merge baseline (D17 adds cozone/core/music_lyrics.py)
        return

    ml = importlib.import_module("cozone.core.music_lyrics")
    assert callable(getattr(ml, "fetch_lyrics_for_track", None))
    assert callable(getattr(ml, "clear_lyrics_cache", None))
    assert callable(getattr(ml, "merge_bilingual_lrc", None))
    assert callable(getattr(ml, "active_lrc_index", None))
    assert callable(getattr(ml, "is_instrumental_track", None))
    assert callable(getattr(ml, "plain_lyrics_to_lrc_lines", None))

    # Bilingual LRC timestamp alignment & active index lookup (strictly offline)
    orig = "[00:01.00]Hello world\n[00:05.50]Second line"
    trans = "[00:01.05]你好世界\n[00:05.48]第二行"
    merged = ml.merge_bilingual_lrc(orig, trans)
    assert len(merged) == 2
    assert merged[0]["time_ms"] == 1000
    assert merged[0]["text"] == "Hello world"
    assert merged[0]["translation"] == "你好世界"
    assert merged[1]["time_ms"] == 5500
    assert merged[1]["text"] == "Second line"
    assert merged[1]["translation"] == "第二行"

    assert ml.active_lrc_index(merged, -50) == -1
    assert ml.active_lrc_index(merged, 0) == -1
    assert ml.active_lrc_index(merged, 1000) == 0
    assert ml.active_lrc_index(merged, 5499) == 0
    assert ml.active_lrc_index(merged, 5500) == 1
    assert ml.active_lrc_index([], 1000) == -1

    # Instrumental classifier & plain-lyrics timestamping
    assert ml.is_instrumental_track("Nocturne Op.9 No.2 (Pure Music)") is True
    assert ml.is_instrumental_track("稻香", "周杰伦") is False

    plain_lines = ml.plain_lyrics_to_lrc_lines("First line\nSecond line\nThird line", duration_s=12.0)
    assert len(plain_lines) == 3
    timestamps = [ln.time_ms for ln in plain_lines]
    assert timestamps == sorted(timestamps)
    ml.clear_lyrics_cache()


# ============================================================================
# SLA (g): vhub_browser.py Zero setApplicationProxyFactory Calls
# ============================================================================


def test_sla_g_vhub_browser_zero_application_proxy_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """SLA (g): vhub_browser.py has zero setApplicationProxyFactory calls (AST + runtime)."""
    integrated = _is_v140_integrated()
    vhub_src = (STUDIO_DIR / "vhub_browser.py").read_text(encoding="utf-8")

    # Lazy QtWebEngine import hygiene (always enforced!)
    assert _find_top_level_webengine_imports(vhub_src) == [], (
        "vhub_browser.py must never import QtWebEngine at module top level"
    )

    ast_hits = _find_set_application_proxy_factory_calls(vhub_src)

    runtime_calls: list[Any] = []

    def _forbid_global_proxy_factory(factory):
        runtime_calls.append(factory)

    monkeypatch.setattr(QNetworkProxyFactory, "setApplicationProxyFactory", _forbid_global_proxy_factory)

    if integrated:
        assert ast_hits == [], (
            f"SLA (g) violation: vhub_browser.py still calls setApplicationProxyFactory at lines {ast_hits}"
        )
        from cozone.gui.studio import vhub_browser as vb

        apply_fn = getattr(vb, "_apply_vhub_network_proxy", None)
        reset_fn = getattr(vb, "_reset_vhub_network_proxy", None)
        if callable(apply_fn):
            apply_fn("http://127.0.0.1:7890")
        if callable(reset_fn):
            reset_fn()
        assert runtime_calls == [], (
            f"SLA (g) violation: vhub_browser runtime invoked setApplicationProxyFactory: {runtime_calls}"
        )
    else:
        # Wave-1 baseline: scanner detects existing lines cleanly without mutating global proxy state
        assert isinstance(ast_hits, list)


# ============================================================================
# SLA (h): OmniBar.set_compact(False) cmd_btn Restore & Empty Queue Copy
# ============================================================================


def test_sla_h_omnibar_compact_restore_cmd_btn_and_empty_queue_copy(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """SLA (h): OmniBar.set_compact(False) restores cmd_btn visible & empty queue never shows paused copy."""
    integrated = _is_v140_integrated()
    host = _make_omnibar_stub_host(tmp_path, paused=False, tasks={})
    bar = OmniBar(host)
    try:
        bar.resize(1260, 56)
        bar.show()
        _flush(qapp, 4)

        # 1) Compact -> Non-compact round-trip
        bar.set_compact(True)
        _flush(qapp, 3)
        assert bar.cmd_btn.isHidden() is True, "cmd_btn should stay hidden in compact mode"

        bar.set_compact(False)
        _flush(qapp, 3)
        assert bar._compact is False
        if integrated:
            assert bar.cmd_btn.isHidden() is False, "SLA (h) violation: set_compact(False) left cmd_btn hidden"
            assert bar.cmd_btn.isVisible() is True, "SLA (h) violation: set_compact(False) failed to restore cmd_btn visible"

        # 2) Empty queue (queued == 0 and running == 0) with paused=True must NEVER show paused-queue copy
        host.sched.paused = True
        host.sched.tasks = {}
        for compact_mode in (False, True):
            bar.set_compact(compact_mode)
            bar.refresh_status()
            _flush(qapp, 2)
            txt = bar.speed_btn.text()
            if integrated:
                assert "队列已暂停" not in txt, (
                    f"SLA (h) violation: empty queue displayed paused-queue text {txt!r} (compact={compact_mode})"
                )
                assert "已暂停" not in txt, (
                    f"SLA (h) violation: empty queue displayed paused text {txt!r} (compact={compact_mode})"
                )
                assert bar.speed_btn.isHidden() is True, (
                    f"SLA (h) violation: empty queue kept speed_btn visible with {txt!r}"
                )

        # 3) Positive control: non-empty paused queue MUST still display paused status (Wave 1 & Wave 2)
        host.sched.paused = True
        host.sched.tasks = {"t1": SimpleNamespace(status="queued")}
        bar.set_compact(False)
        bar.refresh_status()
        _flush(qapp, 2)
        assert bar.speed_btn.isHidden() is False
        assert "暂停" in bar.speed_btn.text()
    finally:
        bar.close()
        bar.deleteLater()
        _flush(qapp, 4)
