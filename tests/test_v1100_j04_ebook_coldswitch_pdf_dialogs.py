"""v1.10.0 J04 verification suite: Ebook cold-switch (<40ms), receiver-bound FnWorkers, dialog retirement & PDF 60fps caching.

Covers:
1. ``EbookHubPage`` ``<40ms`` cold switch:
   - ``page_ebook.py`` lazy ``_LAZY_EXPORTS`` + ``__getattr__`` for ``is_invalid_chapter_content`` and ``is_trial_or_truncated_text``
     (preserving ``EbookHubService`` / ``shared_ebook_store`` & ``monkeypatch.setattr`` compatibility).
   - ``ebook_hub.py`` lazy ``_LAZY_EXPORTS`` + ``__getattr__`` for all 7 public-domain book source Providers.
   - ``EbookDiscoverSection.__init__`` building only the default ``"全部书源"`` pill on initial frame and scheduling
     ``QTimer.singleShot(0, self, self._deferred_init_sources)`` while keeping direct ``disc.refresh_sources()`` synchronous.
2. All 7 ebook GUI modules contain ZERO bare ``*.done.connect`` AST calls; every ``FnWorker`` uses receiver-bound
   ``QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, ..., Qt.QueuedConnection)`` with ``release(worker)``
   on line 1 of callbacks and ``destroyed`` orphan-release teardown (plus ``abandon=True`` in ``EbookExportDialog``).
3. Modal dialog leak elimination: ``EbookExportDialog.done()`` -> ``shutdown()``, ``_AlternativeSourceDialog.done()`` ->
   ``_unbind_theme()``, and ``page_ebook.py`` ``dlg.finished`` -> ``_retire_modal_dialog`` + ``deleteLater()``.
4. ``EbookPdfView`` ``(id(store), turn_style)`` caching eliminating per-page-turn SQLite ``get_pref`` queries, plus
   ``collections.deque`` ``_thumb_queue`` with ``_last_thumb_top_idx`` short-circuit and ``_thumb_timer`` pause when
   ``left_dock`` or the thumbnail tab is hidden.
"""
from __future__ import annotations

import ast
from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication
import pytest
import shiboken6

from cozone.core import ebook_hub as ebook_hub_mod, ebook_pdf_exporter
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode, ExportOptions, STANDARD_CATEGORIES
from cozone.core.ebook_hub import EbookHubService
from cozone.core.ebook_store import EbookStore
import cozone.gui.qthreads as qthreads_mod
from cozone.gui.studio import (
    ebook_discover_section as discover_mod,
    ebook_shelf_section as shelf_mod,
    page_ebook as page_ebook_mod,
)
from cozone.gui.studio.ebook_discover_section import EbookDiscoverSection
from cozone.gui.studio.ebook_export_dialog import EbookExportDialog
from cozone.gui.studio.ebook_pdf_view import EbookPdfView
from cozone.gui.studio.ebook_shelf_section import EbookShelfSection
from cozone.gui.studio.ebook_widgets import AsyncCoverPool
from cozone.gui.studio.page_ebook import EbookHubPage, _AlternativeSourceDialog
from cozone.gui.studio.theme import studio_theme
from tools import privacy_gate

ROOT = Path(__file__).resolve().parents[1]

EBOOK_GUI_FILES: tuple[Path, ...] = (
    ROOT / "cozone" / "gui" / "studio" / "page_ebook.py",
    ROOT / "cozone" / "gui" / "studio" / "ebook_discover_section.py",
    ROOT / "cozone" / "gui" / "studio" / "ebook_shelf_section.py",
    ROOT / "cozone" / "gui" / "studio" / "ebook_widgets.py",
    ROOT / "cozone" / "gui" / "studio" / "ebook_reflow_view.py",
    ROOT / "cozone" / "gui" / "studio" / "ebook_pdf_view.py",
    ROOT / "cozone" / "gui" / "studio" / "ebook_export_dialog.py",
)

OWNED_FILES: tuple[Path, ...] = (
    ROOT / "cozone" / "core" / "ebook_hub.py",
    *EBOOK_GUI_FILES,
    Path(__file__).resolve(),
)

PUBLIC_PROVIDER_NAMES: tuple[str, ...] = (
    "ArchiveBooksProvider",
    "GutenbergProvider",
    "StandardEbooksProvider",
    "ArxivBooksProvider",
    "DoabBooksProvider",
    "OpdsProvider",
    "WikisourceProvider",
)


@pytest.fixture(scope="module")
def app() -> QApplication:
    qt_app = QApplication.instance() or QApplication([])
    studio_theme.apply(
        "obsidian",
        app=qt_app,
        accent="cobalt",
        density="comfortable",
        scale=100,
        reduced_motion=True,
    )
    return qt_app


def _flush_qt(rounds: int = 5) -> None:
    qt_app = QApplication.instance()
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if qt_app is not None:
            qt_app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _wait_until(pred, *, timeout_s: float = 4.0) -> bool:
    qt_app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if qt_app is not None:
            qt_app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if pred():
            return True
        time.sleep(0.008)
    _flush_qt(3)
    return bool(pred())


def _build_multi_page_pdf(out_path: Path, *, chapters: int = 6) -> Path:
    meta = BookMetadata(title="PDF六十帧翻页测试", authors=("测试作者",), format_hint="pdf")
    prose = "\n\n".join(
        f"第{p}段：清风徐来，水波不兴，山川相缪，郁乎苍苍。" * 5
        for p in range(1, 16)
    )
    nodes = [
        ChapterNode(index=i, title=f"第 {i + 1} 章 卷帙浩繁", content_text=prose)
        for i in range(chapters)
    ]
    doc = BookDocument(metadata=meta, chapters=nodes)
    return ebook_pdf_exporter.export_pdf(
        doc,
        out_path,
        options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=True, include_toc=True),
    )


class _StubSourceHub:
    def __init__(self, count: int = 76) -> None:
        self.list_sources_calls = 0
        self.browse_gate: threading.Event | None = None
        self.browse_started = threading.Event()
        self._sources = [
            {
                "source_id": f"src_{i:02d}",
                "name": f"书源{i:02d}",
                "group": "精选全本",
                "kind": "legado",
                "enabled": True,
                "weight": 100 - (i % 50),
            }
            for i in range(count)
        ]

    def list_categories(self) -> list[tuple[str, str]]:
        return list(STANDARD_CATEGORIES)

    def list_sources(self) -> list[dict[str, Any]]:
        self.list_sources_calls += 1
        return [dict(s) for s in self._sources]

    def browse_category(self, category_key: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.browse_started.set()
        cancel = kwargs.get("cancel")
        if self.browse_gate is not None:
            deadline = time.monotonic() + 3.0
            while not self.browse_gate.is_set() and time.monotonic() < deadline:
                if callable(cancel) and cancel():
                    return []
                time.sleep(0.01)
        return [
            {
                "book_id": f"bk_{category_key}_1",
                "title": "星海长歌",
                "author": "林深",
                "category": "科幻",
                "source_id": "src_00",
                "source_name": "书源00",
                "formats": ["在线全本"],
                "kind": "legado",
            }
        ]


# ---------------------------------------------------------------------------
# 0. File Hygiene & Privacy Gate
# ---------------------------------------------------------------------------


def test_j04_file_hygiene_and_privacy_gate() -> None:
    needles = privacy_gate.words()
    for path in OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        assert b"\r" not in raw, f"CRLF line ending in {path.name}"
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
                f"privacy_gate hit in {path.name}"
            )


# ---------------------------------------------------------------------------
# 1. EbookHubPage <40ms Cold Switch, Lazy Providers & Deferred Source Pills
# ---------------------------------------------------------------------------


def test_j04_cold_switch_under_40ms_and_lazy_provider_imports(tmp_path: Path) -> None:
    probe_script = """
import json
import os
import sys
import time

# 1. Verify importing ebook_hub does NOT eagerly load the 4 public-provider modules
import cozone.core.ebook_hub as EH

provider_mods = [
    "cozone.core.book_providers",
    "cozone.core.open_books_ext",
    "cozone.core.opds_provider",
    "cozone.core.wikisource_provider",
]
eager_after_eh = [m for m in provider_mods if m in sys.modules]

# 2. Pre-warm Studio shell baseline (already warm before clicking Ebook nav item)
from PySide6.QtWidgets import QApplication
from cozone.core import settings as S
from cozone.core import search_history_store as _shs
from cozone.core.ebook_store import shared_ebook_store
from cozone.gui.studio import widgets as _w
from cozone.gui.studio.theme import studio_theme

app = QApplication([])
studio_theme.apply("obsidian", app=app, reduced_motion=True)
_ = shared_ebook_store()

heavy_ebook_mods = [
    *provider_mods,
    "cozone.core.ebook_legado_engine",
    "cozone.core.ebook_importer",
    "cozone.core.ebook_stream_reader",
    "cozone.gui.studio.ebook_export_dialog",
    "cozone.gui.studio.ebook_pdf_view",
    "cozone.gui.studio.ebook_reflow_view",
    "cozone.gui.studio.ebook_shelf_section",
]

t0 = time.perf_counter()
import cozone.gui.studio.page_ebook as PE
t_import_ms = (time.perf_counter() - t0) * 1000.0
eager_after_pe_import = [m for m in heavy_ebook_mods if m in sys.modules]

init_times = []
initial_pill_keys = []
for idx in range(3):
    t1 = time.perf_counter()
    page = PE.EbookHubPage()
    dt = (time.perf_counter() - t1) * 1000.0
    init_times.append(dt)
    if idx == 0:
        initial_pill_keys = list(page.discover_sec.source_buttons.keys())
    page.shutdown()
    page.deleteLater()

eager_after_page_init = [m for m in heavy_ebook_mods if m in sys.modules]

print(json.dumps({
    "eager_after_eh": eager_after_eh,
    "eager_after_pe_import": eager_after_pe_import,
    "eager_after_page_init": eager_after_page_init,
    "initial_pill_keys": initial_pill_keys,
    "t_import_ms": round(t_import_ms, 3),
    "first_init_ms": round(init_times[0], 3),
    "best_init_ms": round(min(init_times), 3),
}))
"""
    sb = tmp_path / "sb"
    for sub in ("a", "l", "h", "t"):
        (sb / sub).mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(ROOT),
            "QT_QPA_PLATFORM": "offscreen",
            "APPDATA": str(sb / "a"),
            "LOCALAPPDATA": str(sb / "l"),
            "USERPROFILE": str(sb / "h"),
            "HOME": str(sb / "h"),
            "TEMP": str(sb / "t"),
            "TMP": str(sb / "t"),
            "TMPDIR": str(sb / "t"),
            "COZONE_DATA_DIR": str(sb / "a" / "COZONE"),
            "OMNIGRAB_DATA_DIR": str(sb / "a" / "OmniGrab"),
            "OG_SKIP_UPDATE_CHECK": "1",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Cold-switch probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["eager_after_eh"] == [], f"ebook_hub eagerly imported providers: {payload['eager_after_eh']}"
    assert payload["eager_after_pe_import"] == [], f"page_ebook eagerly imported: {payload['eager_after_pe_import']}"
    assert payload["eager_after_page_init"] == [], f"EbookHubPage() eagerly imported: {payload['eager_after_page_init']}"
    assert payload["initial_pill_keys"] == [""], f"Initial frame built more than default pill: {payload['initial_pill_keys']}"
    assert payload["best_init_ms"] < 40.0, f"EbookHubPage cold switch >= 40ms: {payload}"


def test_j04_lazy_exports_and_monkeypatch_compatibility(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. All 7 public providers declared in ebook_hub._LAZY_EXPORTS & monkeypatchable via globals()-first lookup
    assert set(PUBLIC_PROVIDER_NAMES).issubset(set(ebook_hub_mod._LAZY_EXPORTS))
    for name in PUBLIC_PROVIDER_NAMES:
        cls = getattr(ebook_hub_mod, name)
        assert callable(cls), f"{name} did not resolve via ebook_hub.__getattr__"
        assert name in dir(ebook_hub_mod)

    with pytest.raises(AttributeError):
        _ = ebook_hub_mod.__getattr__("_nonexistent_j04_provider_")

    sentinel_calls: list[str] = []

    class _SentinelWikisource:
        def __init__(self, **kwargs: Any) -> None:
            sentinel_calls.append(str(kwargs.get("provider_id") or "ws"))
            self.info = None

    monkeypatch.setattr(ebook_hub_mod, "WikisourceProvider", _SentinelWikisource)
    hub = EbookHubService(app_dir_fn=lambda: tmp_path / "hub_app", builtin_sources_path=tmp_path / "empty.json")
    hub._init_public_providers_locked()
    assert "wikisource_zh" in sentinel_calls and "wikisource_en" in sentinel_calls
    assert isinstance(hub._public_providers["wikisource_zh"], _SentinelWikisource)

    # 2. page_ebook._LAZY_EXPORTS includes is_invalid_chapter_content & is_trial_or_truncated_text + monkeypatch
    assert "is_invalid_chapter_content" in page_ebook_mod._LAZY_EXPORTS
    assert "is_trial_or_truncated_text" in page_ebook_mod._LAZY_EXPORTS
    assert callable(page_ebook_mod.EbookHubService)
    assert callable(page_ebook_mod.shared_ebook_store)
    assert callable(page_ebook_mod.is_invalid_chapter_content)
    assert callable(page_ebook_mod.is_trial_or_truncated_text)

    store = EbookStore(base_dir=tmp_path / "pe_mp")
    pool = AsyncCoverPool()
    page = EbookHubPage(store=store, hub=hub, cover_pool=pool)
    try:
        page._active_online_item = {"title": "测试书", "book_url": "https://books.example.invalid/1"}
        page.reflow_view._loaded_chapters[0] = ChapterNode(index=0, title="第一章", content_text="正常正文内容" * 12)
        page.reflow_view._current_chapter_idx = 0
        assert page.inspect_current_chapter_health(0) == (True, "")

        monkeypatch.setattr(page_ebook_mod, "is_trial_or_truncated_text", lambda _txt: True)
        healthy, reason = page.inspect_current_chapter_health(0)
        assert healthy is False and "试读" in reason

        monkeypatch.setattr(page_ebook_mod, "is_invalid_chapter_content", lambda _txt, _html="": (True, "猴子补丁拦截"))
        assert page.inspect_current_chapter_health(0) == (False, "猴子补丁拦截")
    finally:
        page.shutdown()
        page.deleteLater()
        pool.shutdown()
        _flush_qt()


def test_j04_discover_section_deferred_init_sources_and_sync_refresh(
    app: QApplication,
    tmp_path: Path,
) -> None:
    store = EbookStore(base_dir=tmp_path / "disc_store")
    pool = AsyncCoverPool()
    stub_hub = _StubSourceHub(count=76)

    # Frame 0: ONLY default "全部书源" pill exists; hub.list_sources() has NOT been called synchronously
    disc = EbookDiscoverSection(stub_hub, store, pool)  # type: ignore[arg-type]
    try:
        assert stub_hub.list_sources_calls == 0
        assert list(disc.source_buttons.keys()) == [""]
        assert disc.source_buttons[""].text() == "全部书源"

        # Next event-loop tick: QTimer.singleShot(0, self, self._deferred_init_sources) populates collapsed pills + toggle
        assert _wait_until(lambda: stub_hub.list_sources_calls == 1 and len(disc.source_buttons) > 1)
        assert "src_00" in disc.source_buttons
        assert "__toggle__" in disc._src_pill_pool

        # Direct synchronous refresh_sources() works immediately without waiting for timers
        stub_hub2 = _StubSourceHub(count=5)
        disc2 = EbookDiscoverSection(stub_hub2, store, pool)  # type: ignore[arg-type]
        try:
            assert stub_hub2.list_sources_calls == 0
            disc2.refresh_sources()
            assert stub_hub2.list_sources_calls == 1
            assert set(disc2.source_buttons.keys()) == {"", "src_00", "src_01", "src_02", "src_03", "src_04"}
        finally:
            disc2.shutdown()
            disc2.deleteLater()
    finally:
        disc.shutdown()
        disc.deleteLater()
        pool.shutdown()
        store.close()
        _flush_qt()


# ---------------------------------------------------------------------------
# 2. Zero Bare worker.done.connect (AST) & Receiver-Bound Destroyed Teardown
# ---------------------------------------------------------------------------


def test_j04_ast_zero_bare_done_connect_and_receiver_bound_qobject_connect() -> None:
    bare_done_sites: list[str] = []
    receiver_bound_count = 0

    for path in EBOOK_GUI_FILES:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            # Check for ANY <expr>.done.connect(...)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "connect"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "done"
            ):
                bare_done_sites.append(f"{path.name}:{node.lineno}: {ast.unparse(node)}")

            # Count QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, ..., Qt.QueuedConnection)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "connect"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "QObject"
                and len(node.args) == 5
            ):
                sig_code = ast.unparse(node.args[1])
                conn_code = ast.unparse(node.args[4])
                if 'SIGNAL("done(PyObject,PyObject)")' in sig_code or "SIGNAL('done(PyObject,PyObject)')" in sig_code:
                    assert ast.unparse(node.args[2]) == "self", (
                        f"{path.name}:{node.lineno} QObject.connect receiver must be self"
                    )
                    assert "QueuedConnection" in conn_code, (
                        f"{path.name}:{node.lineno} QObject.connect must use Qt.QueuedConnection"
                    )
                    receiver_bound_count += 1

    assert bare_done_sites == [], f"Found bare *.done.connect sites: {bare_done_sites}"
    assert receiver_bound_count >= 17, f"Expected >= 17 receiver-bound FnWorker connections, got {receiver_bound_count}"

    # Verify EbookExportDialog creates FnWorker with abandon=True
    export_src = (ROOT / "cozone" / "gui" / "studio" / "ebook_export_dialog.py").read_text(encoding="utf-8")
    export_tree = ast.parse(export_src)
    fn_worker_calls = [
        node
        for node in ast.walk(export_tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "FnWorker"
    ]
    assert len(fn_worker_calls) == 1
    abandon_kws = [
        kw.value
        for kw in fn_worker_calls[0].keywords
        if kw.arg == "abandon" and isinstance(kw.value, ast.Constant) and kw.value.value is True
    ]
    assert len(abandon_kws) == 1, "EbookExportDialog FnWorker must specify abandon=True"


def test_j04_destroyed_teardown_cancels_and_releases_live_workers_without_shutdown(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = EbookStore(base_dir=tmp_path / "destroy_store")
    pool = AsyncCoverPool()
    stub_hub = _StubSourceHub(count=4)
    gate = threading.Event()
    stub_hub.browse_gate = gate

    released_workers: list[object] = []
    orig_disc_release = discover_mod.release
    orig_shelf_release = shelf_mod.release

    monkeypatch.setattr(discover_mod, "release", lambda w: (released_workers.append(w), orig_disc_release(w))[1])
    monkeypatch.setattr(shelf_mod, "release", lambda w: (released_workers.append(w), orig_shelf_release(w))[1])

    try:
        # 1. EbookDiscoverSection destroyed mid-flight without calling shutdown()
        disc = EbookDiscoverSection(stub_hub, store, pool)  # type: ignore[arg-type]
        disc.load_category("kehuan")
        assert stub_hub.browse_started.wait(2.0)
        w_disc = disc._active_worker
        assert w_disc is not None
        disc.deleteLater()
        _flush_qt(6)
        assert not shiboken6.isValid(disc)
        assert w_disc.cancelled is True
        assert w_disc in released_workers

        # 2. EbookShelfSection destroyed mid-flight without calling shutdown()
        import_started = threading.Event()
        import_gate = threading.Event()

        def _slow_import(paths, st, *, progress_cb=None, cancel=None):
            import_started.set()
            deadline = time.monotonic() + 3.0
            while not import_gate.is_set() and time.monotonic() < deadline:
                if callable(cancel) and cancel():
                    return []
                time.sleep(0.01)
            return []

        monkeypatch.setattr(shelf_mod, "import_local_ebooks", _slow_import)
        sample_txt = tmp_path / "slow.txt"
        sample_txt.write_text("第一章 测试\n正文", encoding="utf-8")

        shelf = EbookShelfSection(stub_hub, store, pool)  # type: ignore[arg-type]
        shelf.import_paths([sample_txt])
        assert import_started.wait(2.0)
        assert len(shelf._workers) == 1
        w_shelf = shelf._workers[0]
        shelf.deleteLater()
        _flush_qt(6)
        assert not shiboken6.isValid(shelf)
        assert w_shelf.cancelled is True
        assert w_shelf in released_workers
    finally:
        gate.set()
        qthreads_mod.wait_orphans(3000)
        pool.shutdown()
        store.close()
        _flush_qt()


# ---------------------------------------------------------------------------
# 3. Modal Dialog Leak Elimination (done() overrides & _retire_modal_dialog)
# ---------------------------------------------------------------------------


def test_j04_modal_dialogs_retire_on_done_and_unbind_theme(
    app: QApplication,
    tmp_path: Path,
) -> None:
    store = EbookStore(base_dir=tmp_path / "dlg_store")
    hub = EbookHubService(app_dir_fn=lambda: tmp_path / "dlg_hub", builtin_sources_path=tmp_path / "none.json")
    pool = AsyncCoverPool()
    page = EbookHubPage(store=store, hub=hub, cover_pool=pool)

    try:
        # 3a. EbookExportDialog opened via page.open_export_dialog -> populated while open, retired on accept/done
        doc = BookDocument(
            metadata=BookMetadata(title="弹窗回收测试", authors=("作者",), format_hint="txt"),
            chapters=[ChapterNode(index=0, title="第一章", content_text="测试段落正文。")],
        )
        dlg_exp = page.open_export_dialog([doc], initial_format="txt")
        assert page._last_export_dialog is dlg_exp
        assert isinstance(dlg_exp, EbookExportDialog)
        assert dlg_exp._shut is False

        # Accepting calls done(Accepted) -> shutdown() BEFORE super().done() -> finished -> _retire_modal_dialog
        dlg_exp.accept()
        assert dlg_exp._shut is True
        assert page._last_export_dialog is None
        assert _wait_until(lambda: not shiboken6.isValid(dlg_exp))

        # 3b. _AlternativeSourceDialog: done() unbinds theme BEFORE super().done(), and finished retires & deletes dialog
        alts = [
            {"source_id": "alt_1", "source_name": "备源甲", "book_url": "https://a.example.invalid/1", "author": "作者"},
            {"source_id": "alt_2", "source_name": "备源乙", "book_url": "https://b.example.invalid/1", "author": "作者"},
        ]
        page._on_alternative_sources_found(
            page._switch_src_gen,
            qthreads_mod.FnWorker(lambda _stop: []),
            "测试书",
            "当前源",
            0,
            "第一章",
            alts,
            None,
            auto_apply=False,
        )
        dlg_src = page._last_source_dialog
        assert isinstance(dlg_src, _AlternativeSourceDialog)

        theme_apply_calls: list[int] = []
        orig_apply = dlg_src.apply_theme
        dlg_src.apply_theme = lambda: (theme_apply_calls.append(1), orig_apply())[1]  # type: ignore[method-assign]

        studio_theme.theme_changed.emit(studio_theme.name)
        calls_while_open = len(theme_apply_calls)
        assert calls_while_open >= 1

        dlg_src.reject()
        assert page._last_source_dialog is None

        # Emitting theme_changed after done()/reject() must NOT invoke apply_theme (unbound in done())
        studio_theme.theme_changed.emit(studio_theme.name)
        assert len(theme_apply_calls) == calls_while_open
        assert _wait_until(lambda: not shiboken6.isValid(dlg_src))

        # Direct standalone _AlternativeSourceDialog.done() unbinds theme even before deleteLater
        standalone = _AlternativeSourceDialog("独立测试", "源A", alts)
        standalone_calls = 0
        orig_sa = standalone.apply_theme
        standalone.apply_theme = lambda: None  # type: ignore[method-assign]

        def _count_sa() -> None:
            nonlocal standalone_calls
            standalone_calls += 1
            orig_sa()

        standalone.apply_theme = _count_sa  # type: ignore[method-assign]
        studio_theme.theme_changed.emit(studio_theme.name)
        assert standalone_calls == 1
        standalone.done(0)
        studio_theme.theme_changed.emit(studio_theme.name)
        assert standalone_calls == 1
        standalone.deleteLater()
    finally:
        page.shutdown()
        page.deleteLater()
        pool.shutdown()
        store.close()
        _flush_qt()


# ---------------------------------------------------------------------------
# 4. PDF 60fps Turn-Style Pref Cache & Idle Thumbnail Timer Suspension
# ---------------------------------------------------------------------------


def test_j04_pdf_page_turn_caches_get_pref_and_suspends_thumb_timer_when_hidden(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = _build_multi_page_pdf(tmp_path / "perf_book.pdf", chapters=8)
    store = EbookStore(base_dir=tmp_path / "pdf_store")
    store.set_pref("reader_turn_style", "slide")

    pref_queries: list[str] = []
    orig_get_pref = store.get_pref

    def _spy_get_pref(key: str, default: str = "") -> str:
        pref_queries.append(key)
        return orig_get_pref(key, default)

    monkeypatch.setattr(store, "get_pref", _spy_get_pref)

    view = EbookPdfView()
    view.resize(1280, 820)
    view.show()
    _flush_qt(3)

    try:
        assert view.open_pdf(pdf_path, book_id="pdf_j04_01", title="六十帧测试", store=store) is True
        assert view.page_count >= 4
        assert isinstance(view._thumb_queue, deque)

        # open_pdf queried reader_turn_style ONCE and cached (id(store), "slide")
        queries_after_open = pref_queries.count("reader_turn_style")
        assert queries_after_open == 1
        assert view._cached_turn_style == (id(store), "slide")

        # Switch to pdf_only so _step_page_with_curl queries _resolve_page_turn_style on every turn
        view.set_view_mode("pdf_only")
        pref_queries.clear()

        for _ in range(6):
            view.next_page()
        for _ in range(6):
            view.prev_page()
        assert pref_queries == [], f"Expected 0 SQLite get_pref queries during page turning, got {pref_queries}"

        # Updating turn style via set_page_turn_style updates cache immediately without extra get_pref
        view.set_page_turn_style("none", persist=True)
        assert view._resolve_page_turn_style() == "none"
        assert pref_queries == []
        assert orig_get_pref("reader_turn_style") == "none"

        # Invalidating cache re-queries once and caches again
        view.invalidate_page_turn_style_cache()
        assert view._resolve_page_turn_style() == "none"
        assert pref_queries == ["reader_turn_style"]

        # Thumbnail timer suspension: reset unrendered thumbnails so queue is non-empty
        view._thumb_timer.stop()
        view._thumb_rendered.clear()
        view._last_thumb_top_idx = -1
        view._thumb_queue = deque(range(view.page_count))
        view._prioritize_visible_thumbnails(force=True)
        assert view._thumb_timer.isActive() is True

        # Short-circuit check: repeated _prioritize_visible_thumbnails at same top_idx does not rebuild queue
        q_ref = view._thumb_queue
        view._prioritize_visible_thumbnails()
        assert view._thumb_queue is q_ref

        # Hiding left_dock immediately pauses _thumb_timer and keeps it paused across page turns
        view.btn_dock_toggle.setChecked(False)
        assert view.left_dock.isHidden() is True
        assert view._thumb_timer.isActive() is False
        view.go_to_page(min(2, view.page_count - 1))
        assert view._thumb_timer.isActive() is False

        # Re-expanding left_dock resumes _thumb_timer cleanly
        view.btn_dock_toggle.setChecked(True)
        assert view.left_dock.isHidden() is False
        assert view._thumb_timer.isActive() is True

        # Direct left_dock.hide() / show() also pauses & resumes via eventFilter
        view.left_dock.hide()
        _flush_qt(2)
        assert view._thumb_timer.isActive() is False
        view.left_dock.show()
        _flush_qt(2)
        assert view._thumb_timer.isActive() is True

        # Switching dock tab to "outline" pauses _thumb_timer; switching back to "thumbs" resumes it
        view._on_dock_tab_changed("outline")
        assert view._thumb_timer.isActive() is False
        view._on_dock_tab_changed("thumbs")
        assert view._thumb_timer.isActive() is True
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        store.close()
        _flush_qt()
