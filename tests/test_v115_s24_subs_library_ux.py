"""v1.1.5 S24 tests: helper deduplication, lazy off-paint existence cache, safe clean-missing, sort UX & relative check times."""
from __future__ import annotations

import ast
from dataclasses import replace
import math
import os
from pathlib import Path
import re
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QListView, QStyle, QStyleOptionViewItem

from cozone.core import durable, settings as _settings
from cozone.core.library import Library
from cozone.core.subscriptions import SubscriptionStore
from cozone.gui.qthreads import wait_orphans
from cozone.gui.studio import (
    library_lightbox as lb_mod,
    library_model as lm_mod,
    page_library as pl_mod,
    page_subscriptions as ps_mod,
)
from cozone.gui.studio.library_model import (
    _ROLE_FILE_EXISTS,
    StudioLibraryDelegate,
    StudioLibraryModel,
    _ensure_contrast,
    _is_qt_valid as lm_is_qt_valid,
    _relative_luminance,
    contrast_ratio,
)
from cozone.gui.studio.page_library import LibraryPage
from cozone.gui.studio.page_subscriptions import (
    SubscriptionsPage,
    _file_identity as ps_file_identity,
    _is_qt_valid as ps_is_qt_valid,
    _rel_luminance as ps_rel_luminance,
    _unlink_if_owned as ps_unlink_if_owned,
    ensure_wcag_contrast,
    format_relative_check_time,
    wcag_contrast_ratio,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.thumbs import ThumbLoader
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, rounds: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(rounds):
        qapp.processEvents()


def _wait_until(qapp: QApplication, pred, timeout_s: float = 4.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush(qapp, 2)
        if pred():
            return
        time.sleep(0.01)
    _flush(qapp, 4)
    assert pred()


def _make_jpg(path: Path, color: str = "#3a70b2", size: tuple[int, int] = (96, 72)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(size[0], size[1], QImage.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "JPG")
    return path


class _FakeSettings:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = str(out_dir)

    def proxy_for(self, _scope: str) -> str:
        return ""

    def bt_skip_dirs(self) -> tuple[str, ...]:
        return ()


class _FakeScheduler:
    def find_active(self, _url: str):
        return None


class _FakeLibraryHost(QObject):
    library_changed = Signal()
    subscriptions_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, lib: Library | None, out_dir: Path, subs: SubscriptionStore | None = None):
        super().__init__()
        self.library = lib
        self._lib_problem = ""
        self.s = _FakeSettings(out_dir)
        self.sched = _FakeScheduler()
        self.subs = subs
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)

    def run_subscriptions_update(self, _keys=None, *, auto: bool = False) -> int:
        return 0

    def admit_text(self, _line: str):
        return (1, 0, [])


# ---------------------------------------------------------------------------
# 1. Helper Deduplication & Module-Level Callable Alias Preservation
# ---------------------------------------------------------------------------

def test_deduplicated_helpers_preserve_module_aliases_and_delegate(tmp_path: Path, monkeypatch):
    # All required module-level aliases remain callable
    assert callable(ps_rel_luminance)
    assert callable(ps_is_qt_valid)
    assert callable(ps_file_identity)
    assert callable(ps_unlink_if_owned)
    assert callable(lm_is_qt_valid)
    assert callable(_relative_luminance)
    assert callable(_ensure_contrast)
    assert callable(lb_mod._is_qt_valid)

    # Direct deduplication checks (works both before and after Wave-2 durable/section_kit merge)
    assert ps_file_identity is getattr(durable, "file_identity", durable._file_identity)
    assert ps_unlink_if_owned is getattr(durable, "unlink_if_owned", durable._unlink_if_owned)
    assert lb_mod._is_qt_valid is lm_is_qt_valid
    assert ps_is_qt_valid is lm_is_qt_valid

    # AST confirms no duplicate top-level `def _is_qt_valid` in library_lightbox or page_subscriptions
    root = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    for fname in ("library_lightbox.py", "page_subscriptions.py"):
        tree = ast.parse((root / fname).read_text(encoding="utf-8"))
        top_defs = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
        assert "_is_qt_valid" not in top_defs, f"Duplicate top-level _is_qt_valid in {fname}"

    # Verify _file_identity & _unlink_if_owned work identically via page_subscriptions aliases
    f = tmp_path / "owned.tmp"
    f.write_text("data", encoding="utf-8")
    ident = ps_file_identity(f)
    assert ident is not None and isinstance(ident, tuple) and len(ident) == 2
    ps_unlink_if_owned(f, (ident[0], ident[1] + 999999))
    assert f.exists(), "Unowned inode must NOT be unlinked"
    ps_unlink_if_owned(f, ident)
    assert not f.exists(), "Owned inode must be unlinked cleanly"

    # Verify luminance / contrast math across tuple, str, and QColor inputs
    assert ps_rel_luminance((0, 0, 0)) == pytest.approx(0.0, abs=1e-6)
    assert ps_rel_luminance((255, 255, 255)) == pytest.approx(1.0, abs=1e-6)
    assert ps_rel_luminance("#ffffff") == pytest.approx(1.0, abs=1e-6)
    assert _relative_luminance(QColor("#000000")) == pytest.approx(0.0, abs=1e-6)
    assert _relative_luminance(QColor("#ffffff")) == pytest.approx(1.0, abs=1e-6)
    assert wcag_contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0, abs=1e-3)
    assert contrast_ratio(QColor("#000000"), QColor("#ffffff")) == pytest.approx(21.0, abs=1e-3)

    adj_hex = ensure_wcag_contrast("#666666", "#555555", 4.5)
    assert adj_hex.startswith("#") and len(adj_hex) == 7
    assert wcag_contrast_ratio(adj_hex, "#555555") >= 4.5

    adj_col = _ensure_contrast(QColor("#666666"), (QColor("#555555"),), fallback_target=QColor("#ffffff"), min_ratio=4.5)
    assert contrast_ratio(adj_col, QColor("#555555")) >= 4.5

    # Verify delegation path when theme.py exports canonical WCAG helpers (Wave-2 s03-themekit)
    delegated_calls: list[str] = []

    def _fake_rel_lum(col):
        delegated_calls.append("rel_lum")
        c = col if isinstance(col, QColor) else QColor(str(col))
        return (0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()) / 255.0

    monkeypatch.setattr(lm_mod, "_theme_relative_luminance", _fake_rel_lum)
    monkeypatch.setattr(ps_mod, "_theme_relative_luminance", _fake_rel_lum)
    assert _relative_luminance(QColor("#ffffff")) == pytest.approx(1.0, abs=1e-6)
    assert ps_rel_luminance("#ffffff") == pytest.approx(1.0, abs=1e-6)
    assert len(delegated_calls) == 2


# ---------------------------------------------------------------------------
# 2. Zero Sync os.path.exists During Delegate Paint + Lazy Off-Paint Caching
# ---------------------------------------------------------------------------

def test_delegate_paint_makes_zero_sync_fs_checks_and_caches_existence_off_paint(
    app: QApplication, tmp_path: Path, monkeypatch
):
    real_img = _make_jpg(tmp_path / "pixiv" / "alice" / "20250101_W1_1.jpg")
    missing_img = tmp_path / "pixiv" / "alice" / "20250101_W2_1.jpg"
    assert real_img.is_file() and not missing_img.exists()

    loader = ThumbLoader()
    model = StudioLibraryModel(loader)
    view = QListView()
    dl = StudioLibraryDelegate(view)
    view.setModel(model)
    view.setItemDelegate(dl)
    prev_theme = studio_theme.name
    try:
        rows = [
            {
                "id": 1,
                "work_id": "W1",
                "platform": "pixiv",
                "author": "Alice",
                "caption": "Existing work",
                "kinds": "image",
                "first_image": str(real_img),
                "first_file": str(real_img),
                "favorite": 1,
                "is_new": 0,
                "n_files": 1,
                "size": 4096,
                "tags": "精选",
            },
            {
                "id": 2,
                "work_id": "W2",
                "platform": "pixiv",
                "author": "Alice",
                "caption": "Missing work",
                "kinds": "image",
                "first_image": str(missing_img),
                "first_file": str(missing_img),
                "favorite": 0,
                "is_new": 1,
                "n_files": 1,
                "size": 2048,
                "tags": "",
            },
        ]
        model.set_defer_thumb_requests(True)
        model.reset_rows(rows, has_more=False)

        # Spy on os.path.exists / isfile / isdir / stat during delegate painting
        fs_calls: list[tuple[str, str]] = []
        orig_exists = os.path.exists
        orig_isfile = os.path.isfile
        orig_isdir = os.path.isdir
        orig_stat = os.stat

        def spy_exists(p):
            fs_calls.append(("exists", str(p)))
            return orig_exists(p)

        def spy_isfile(p):
            fs_calls.append(("isfile", str(p)))
            return orig_isfile(p)

        def spy_isdir(p):
            fs_calls.append(("isdir", str(p)))
            return orig_isdir(p)

        def spy_stat(p, *a, **kw):
            fs_calls.append(("stat", str(p)))
            return orig_stat(p, *a, **kw)

        # Paint both grid and list modes across obsidian & alabaster -> ZERO filesystem hits during paint
        for theme_name in ("obsidian", "alabaster"):
            monkeypatch.undo()
            studio_theme.apply(theme_name, app=app, reduced_motion=True)
            fs_calls.clear()
            monkeypatch.setattr(os.path, "exists", spy_exists)
            monkeypatch.setattr(os.path, "isfile", spy_isfile)
            monkeypatch.setattr(os.path, "isdir", spy_isdir)
            monkeypatch.setattr(os, "stat", spy_stat)
            for mode in ("grid", "list"):
                dl.set_view_mode(mode)
                for row_i in range(2):
                    opt = QStyleOptionViewItem()
                    opt.rect = QRect(0, 0, 210 if mode == "grid" else 460, 224 if mode == "grid" else 66)
                    opt.state = QStyle.State_Enabled | (QStyle.State_MouseOver if row_i == 1 else QStyle.State_None)
                    opt.widget = view
                    pix = QPixmap(opt.rect.size())
                    pix.fill(QColor(studio_theme.token("bg")))
                    painter = QPainter(pix)
                    dl.paint(painter, opt, model.index(row_i, 0))
                    painter.end()
            assert fs_calls == [], f"Delegate paint ({theme_name}) performed synchronous filesystem I/O: {fs_calls}"

        # Now restore real fs and run lazy off-paint existence probe
        monkeypatch.undo()
        model.set_defer_thumb_requests(False)
        model.set_visible_row_range(0, 1, overscan=0)
        queued = model.probe_visible_existence_async()
        assert queued == 2

        _wait_until(
            app,
            lambda: model.cached_file_exists(str(real_img)) is True
            and model.cached_file_exists(str(missing_img)) is False,
        )
        assert model.data(model.index(0, 0), _ROLE_FILE_EXISTS) is True
        assert model.data(model.index(1, 0), _ROLE_FILE_EXISTS) is False

        # Re-paint with cached missing state -> STILL zero sync fs hits!
        fs_calls.clear()
        monkeypatch.setattr(os.path, "exists", spy_exists)
        monkeypatch.setattr(os.path, "isfile", spy_isfile)
        for mode in ("grid", "list"):
            dl.set_view_mode(mode)
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, 210 if mode == "grid" else 460, 224 if mode == "grid" else 66)
            opt.state = QStyle.State_Enabled
            opt.widget = view
            pix = QPixmap(opt.rect.size())
            pix.fill(QColor(studio_theme.token("bg")))
            painter = QPainter(pix)
            dl.paint(painter, opt, model.index(1, 0))
            painter.end()
        assert fs_calls == [], f"Cached paint performed synchronous filesystem I/O: {fs_calls}"
    finally:
        monkeypatch.undo()
        studio_theme.apply(prev_theme, app=app, reduced_motion=True)
        model.shutdown()
        view.close()
        view.deleteLater()
        loader.shutdown(wait_ms=400)
        _flush(app)
        assert wait_orphans(timeout_ms=3000) is True


# ---------------------------------------------------------------------------
# 3. Safe "清理失效记录" Maintenance & "按最近添加 / 文件大小" Sort Selector
# ---------------------------------------------------------------------------

def test_clean_missing_records_prunes_only_stale_db_rows_never_deletes_real_files(
    app: QApplication, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    dl_dir = tmp_path / "downloads"
    lib = Library(tmp_path / "app" / "library.db")

    keep_a = _make_jpg(dl_dir / "pixiv" / "ArtistA" / "20250101_KEEP1_1.jpg")
    keep_b = _make_jpg(dl_dir / "pixiv" / "ArtistA" / "20250102_KEEP2_1.jpg")
    partial_keep = _make_jpg(dl_dir / "pixiv" / "ArtistB" / "20250103_PART1_1.jpg")
    partial_gone = _make_jpg(dl_dir / "pixiv" / "ArtistB" / "20250103_PART1_2.jpg")
    stale_1 = _make_jpg(dl_dir / "bilibili" / "AuthorC" / "20250104_GONE1_1.jpg")
    stale_2 = _make_jpg(dl_dir / "bilibili" / "AuthorC" / "20250105_GONE2_1.jpg")

    for p in (keep_a, keep_b, partial_keep, partial_gone, stale_1, stale_2):
        assert lib.add_file(p, root=dl_dir) is not None

    # Record original content & file identity of real files that must survive untouched
    keep_bytes = {p: p.read_bytes() for p in (keep_a, keep_b, partial_keep)}
    keep_idents = {p: durable._file_identity(p) for p in (keep_a, keep_b, partial_keep)}

    # Externally remove 3 files from disk so DB contains 2 fully stale items + 1 partial stale file
    stale_1.unlink()
    stale_2.unlink()
    partial_gone.unlink()

    host = _FakeLibraryHost(lib, dl_dir)
    page = LibraryPage(host)
    try:
        page.refresh()
        assert page.model.rowCount() == 5
        assert hasattr(page, "clean_missing_btn")
        assert page.clean_missing_btn.text() == "清理失效记录"
        menu_texts = [a.text() for a in page.tools_menu_btn.menu().actions()]
        assert "清理失效记录" in menu_texts

        # Guard: ensure NO disk deletion API is ever invoked during clean_missing_records!
        def _forbid_delete(*args, **kwargs):
            raise AssertionError(f"clean_missing_records MUST NEVER delete any file on disk: {args}")

        monkeypatch.setattr(os, "unlink", _forbid_delete)
        monkeypatch.setattr(os, "remove", _forbid_delete)
        monkeypatch.setattr(Path, "unlink", _forbid_delete)
        monkeypatch.setattr(pl_mod.trash, "trash_posts", _forbid_delete)

        res = page.clean_missing_records()
        assert res["items"] == 2
        assert res["files"] == 3
        assert res["cleaned"] == 2
        assert page.model.rowCount() == 3
        assert lib.count() == 3
        assert lib.count_files() == 3
        assert any("已清理 2 条失效记录" in t and "3 个缺失文件索引" in t for t in host.toasts)

        # Verify ALL real files on disk survived byte-identically with same inode
        for p, orig_data in keep_bytes.items():
            assert p.is_file()
            assert p.read_bytes() == orig_data
            assert durable._file_identity(p) == keep_idents[p]

        # Clicking the maintenance button a second time reports 0 cleaned cleanly
        host.toasts.clear()
        page.clean_missing_btn.click()
        assert any("未发现失效记录" in t for t in host.toasts)
    finally:
        monkeypatch.undo()
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(app)


def test_library_sort_selector_recent_added_and_file_size(app: QApplication, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    dl_dir = tmp_path / "downloads"
    lib = Library(tmp_path / "app" / "library.db")

    # Create 3 files whose added_at order is OPPOSITE to their byte-size order
    f_old_big = dl_dir / "pixiv" / "A" / "20250101_BIG1_1.jpg"
    f_mid_med = dl_dir / "pixiv" / "B" / "20250102_MED2_1.jpg"
    f_new_sml = dl_dir / "pixiv" / "C" / "20250103_SML3_1.jpg"
    for p, sz in ((f_old_big, 50_000), (f_mid_med, 12_000), (f_new_sml, 1_500)):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\xff\xd8\xff" + b"x" * sz)

    r_big = lib.add_file(f_old_big, root=dl_dir)
    r_med = lib.add_file(f_mid_med, root=dl_dir)
    r_sml = lib.add_file(f_new_sml, root=dl_dir)
    assert r_big and r_med and r_sml

    # Deterministic added_at ordering: f_new_sml newest, f_old_big oldest
    with lib._wlock:
        c = lib._conn()
        with c:
            c.execute("UPDATE items SET added_at=? WHERE id=?", (1000.0, r_big["item_id"]))
            c.execute("UPDATE items SET added_at=? WHERE id=?", (2000.0, r_med["item_id"]))
            c.execute("UPDATE items SET added_at=? WHERE id=?", (3000.0, r_sml["item_id"]))
        lib.revision += 1

    host = _FakeLibraryHost(lib, dl_dir)
    page = LibraryPage(host)
    try:
        labels = [page.sort_cb.itemText(i) for i in range(page.sort_cb.count())]
        assert "按最近添加" in labels
        assert "按文件大小" in labels

        # Default or explicit "按最近添加" -> SML3, MED2, BIG1
        assert page.set_sort_mode("added") is True
        assert [r["work_id"] for r in page.model.rows] == ["SML3", "MED2", "BIG1"]

        # Switch to "按文件大小" -> BIG1, MED2, SML3
        assert page.set_sort_mode("size") is True
        assert [r["work_id"] for r in page.model.rows] == ["BIG1", "MED2", "SML3"]

        # Switch back via combobox index directly
        idx_added = page.sort_cb.findData("added")
        assert idx_added >= 0
        page.sort_cb.setCurrentIndex(idx_added)
        assert [r["work_id"] for r in page.model.rows] == ["SML3", "MED2", "BIG1"]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Subscriptions Relative "上次检查时间" Human-Readable Labels
# ---------------------------------------------------------------------------

def test_format_relative_check_time_boundaries():
    now = 1_750_000_000.0
    assert format_relative_check_time(0.0, now=now) == "尚未检查"
    assert format_relative_check_time(-10.0, now=now, empty="尚未成功") == "尚未成功"
    assert format_relative_check_time(math.nan, now=now) == "尚未检查"
    assert format_relative_check_time(now + 10.0, now=now) == "刚刚"
    assert format_relative_check_time(now, now=now) == "刚刚"
    assert format_relative_check_time(now - 59.0, now=now) == "刚刚"
    assert format_relative_check_time(now - 60.0, now=now) == "1 分钟前"
    assert format_relative_check_time(now - 15 * 60.0, now=now) == "15 分钟前"
    assert format_relative_check_time(now - 3599.0, now=now) == "59 分钟前"
    assert format_relative_check_time(now - 3600.0, now=now) == "1 小时前"
    assert format_relative_check_time(now - 5 * 3600.0, now=now) == "5 小时前"
    assert format_relative_check_time(now - 23 * 3600.0, now=now) == "23 小时前"
    assert format_relative_check_time(now - 2 * 86400.0, now=now) == "2 天前"
    old_lbl = format_relative_check_time(now - 14 * 86400.0, now=now)
    assert re.match(r"^\d{2}-\d{2} \d{2}:\d{2}$", old_lbl)


def test_subscriptions_page_displays_relative_last_checked_labels_and_updates_on_refresh(
    app: QApplication, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)
    base_now = 1_760_000_000.0
    cur_clock = [base_now]
    monkeypatch.setattr(ps_mod.time, "time", lambda: cur_clock[0])

    store = SubscriptionStore.load(tmp_path / "subscriptions.json")
    s_just, _ = store.add("https://space.bilibili.com/1001", name="刚刚更新UP")
    s_mins, _ = store.add("https://space.bilibili.com/1002", name="分钟前UP")
    s_hrs, _ = store.add("https://space.bilibili.com/1003", name="小时前UP")
    store.record_run(s_just.url, 1, when=base_now - 20.0, ok=True)
    store.record_run(s_mins.url, 0, when=base_now - 12 * 60.0, ok=True)
    store.record_run(s_hrs.url, 0, when=base_now - 3 * 3600.0, ok=True)

    host = _FakeLibraryHost(None, tmp_path / "dl", subs=store)
    page = SubscriptionsPage(host)
    drawers: list[object] = []
    page.inspect_requested.connect(lambda _t, w: drawers.append(w))
    try:
        # KPI strip reflects latest check ("刚刚")
        kpi_texts = " ".join(lbl.text() for lbl in page.kpi_sync.findChildren(QLabel))
        assert "刚刚" in kpi_texts

        # Cards display relative "上次检查" labels
        all_card_texts = " ".join(
            lbl.text() for card in page._sub_cards for lbl in card.findChildren(QLabel)
        )
        assert "上次检查：刚刚" in all_card_texts
        assert "上次检查：12 分钟前" in all_card_texts
        assert "上次检查：3 小时前" in all_card_texts

        # Detail drawer displays relative + exact timestamp
        page._open_sub_drawer(s_mins)
        assert drawers
        dw = drawers[-1]
        lr_lbl = dw.findChild(QLabel, "subDrawerLastCheckLabel")
        assert lr_lbl is not None and "12 分钟前" in lr_lbl.text()
        dw.deleteLater()

        # Keyword watch card also displays relative "上次检查"
        kw_item, _ = page._kw_store.add_keyword("测试追更词")
        page._kw_store.upsert(replace(kw_item, last_checked=base_now - 25 * 60.0))
        page.refresh_keywords()
        kw_texts = " ".join(lbl.text() for lbl in page._kw_host.findChildren(QLabel))
        assert "上次检查：25 分钟前" in kw_texts

        # Advancing clock by 5 minutes updates "刚刚" -> "5 分钟前" on refresh
        cur_clock[0] = base_now + 5 * 60.0
        page.refresh()
        refreshed_texts = " ".join(
            lbl.text() for card in page._sub_cards for lbl in card.findChildren(QLabel)
        )
        assert "上次检查：5 分钟前" in refreshed_texts
        assert "上次检查：17 分钟前" in refreshed_texts
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 5. Zero #hex QSS & setToolTip <= 20 Non-Whitespace Chars Across Owned Files
# ---------------------------------------------------------------------------

def test_owned_files_have_zero_hex_qss_and_concise_tooltips():
    root = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    owned = (
        "page_subscriptions.py",
        "page_library.py",
        "library_model.py",
        "library_lightbox.py",
    )
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")

    for fname in owned:
        src = (root / fname).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if attr == "setStyleSheet":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        assert not hex_pat.search(sub.value), f"Hardcoded #hex in QSS: {fname}:{sub.lineno}"
            elif attr == "setToolTip" and node.args:
                arg = node.args[-1]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    non_ws = re.sub(r"\s+", "", arg.value)
                    assert len(non_ws) <= 20, f"Tooltip > 20 chars in {fname}:{arg.lineno}: {arg.value!r}"
