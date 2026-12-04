"""Scale tests for 📚 已下载内容: the library index and its dialog at tens of thousands of posts.

A synthetic library is generated straight into SQLite (no media files on disk: queries only need the
rows; thumbnail requests for missing files simply fail, which is what the grid test counts).  Realistic
shape: 7 platforms, authors with a Zipf-like post distribution (the top author has ~5% of all posts),
dates over four years, Chinese + English captions, ~3 files per post (images and videos).

Size: ``OG_SCALE_N`` posts (default 2000, so the module runs in about a second); the big run is
``OG_SCALE_N=50000`` (151 680 files, 2 000 authors, 69 MB database, ~7 s to generate).  Every test is
marked ``scale``.  Timing targets (this machine, offscreen): every query the dialog runs on a keystroke
< 150 ms, first paint of the dialog < 500 ms, the dialog with all rows loaded < 200 MB, ``wait_idle``
after a grid scroll < 1 s.  Run with ``-s`` to see the measured table.

Measured with OG_SCALE_N=50000 on the development machine (v0.7; v0.6 numbers in brackets):

    cold open (existing db)              1.5 ms   (2 ms; +60 ms once to add the two new indexes)
    count()                             13.8 ms   (14 ms)
    search() page 1                      3.2 ms   (64 ms)
    search(author) page 1                2.8 ms   (18 ms)
    search(text=3-char FTS) page 1       5.6 ms   (21 ms)
    search(date range) page 1            3.0 ms   (29 ms)
    search(platform) / (kind=video)      3.3 / 4.5 ms   (71 / 44 ms)
    search(after=...) page 2             2.9 ms   (page 200 via OFFSET 40000: 569 ms)
    stats() cold / cached               44 / 0 ms   (35 ms on every call)
    authors() cold / cached              5 / 0 ms   (7 ms on every call)
    usage(platform / author / kind)    256 / 248 / 56 ms cold, cached per revision (new)
    dialog: first results applied      122 ms   (194 ms)
    dialog: per keystroke             13-58 ms   (55-150 ms)
    dialog: all 50 000 rows loaded     +96 MB, query + apply 0.99 s   (+442 MB, 3.0 s)
    grid: tiles requested per screen   15-20 of 50 000 (1020x620); Qt's batched layout of 50 000 tiles
                                       settles in 2.1 s without blocking (60 tiles per timer tick)

v0.8 (收藏与标签 / 回收站 / 导出; ``seed_tags_and_favorites``: 2 % starred, 6 % tagged), OG_SCALE_N=50000:

    search(favorite=True) / count       5.5 / 0.5 ms   (partial index idx_items_fav)
    search(tag) / count                11.9 / 5.4 ms
    search('#旅行') / count             12.4 / 6.0 ms   (tag OR caption '#旅行')
    all_tags() cold                     0.4 ms
    set_favorite / add_tags (200)       6.5 / 1.8 ms   (the FTS trigger no longer fires on a star)
    items_usage(5000 posts)            36.7 ms        (the delete confirmation)
    usage(author=top) cold             20.8 ms        (按作者删除)
    dialog: star one post               10 ms with all 50 000 rows loaded; F on 1000 selected 138 ms
    (the per-row tags sub-select costs nothing measurable: all 50 000 rows load in the same time)

v0.11 (排序 / 最近下载 / 来自订阅 / 重复作品; ``_seed_v011``: ``added_at`` over 60 days, 5 % of the posts from 40
subscriptions), OG_SCALE_N=50000, while other test runs shared the machine:

    search(sort=added / author) page 1   4.2 / 4.6 ms   (idx_items_added / idx_items_author_date; keyset pages alike)
    search(sort=size) page 1 / page 2   38 / 37 ms      (byte sums over the covering idx_files_item_kind_size)
    search(src) page 1 / count(src)     0.8 / 0.0 ms    (idx_items_src)
    search(added_since 7 d, sort=added)  4.5 ms
    subscription_sources() / folders() cold   17.5 / 14.8 ms
    duplicate_groups() (+500 copies)    39 ms; the 重复作品 window opens in ~110 ms
    dialog: switch to 按大小             126-143 ms; 加载更多 (按大小) 44-50 ms
"""
from __future__ import annotations

import ctypes
import os
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import relocate
from cozone.core.library import Library
from cozone.gui import library_dialog as LD
from cozone.gui.library_dialog import LibraryDialog
from tests import qt_helpers

pytestmark = pytest.mark.scale

N = int(os.environ.get("OG_SCALE_N", "2000"))
BUDGET_QUERY_MS = 150.0
# v0.11 按大小: one byte sum per post over every file (a covering-index scan, ~40 ms at 50 000 posts) on top of
# the dialog's usual round trip - an order the user picks, not a keystroke
BUDGET_SIZE_ORDER_MS = 250.0
BUDGET_FIRST_PAINT_MS = 500.0
BUDGET_MEMORY_MB = 200.0
BUDGET_IDLE_S = 1.0

PLATFORMS = ["instagram", "x", "weibo", "bilibili", "douyin", "tiktok", "threads"]
# the synthetic posts' download folder: never on disk, never a real folder of this PC (v0.13 regression check: 重复作品
# looks at its copies' files on disk - it used to list D:\Downloads\OmniGrab, a real drive here)
SCALE_ROOT = str(Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "Temp" / "og" / "scale_never_on_disk"
                 / "OmniGrab")
WORDS_ZH = "火箭 发射 成功 月球 照片 今天 分享 日常 旅行 美食 风景 小猫 小狗 音乐 电影 读书 健身 工作 周末 城市 夜景 海边 雪山 樱花".split()
WORDS_EN = "launch rocket moon photo daily travel food view cat dog music movie book gym work weekend city night sea snow".split()
_FTS_TERM = "火箭发"          # 3 characters: the shortest term that takes the FTS trigram path


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== generator
def build_library(path: Path, n: int, seed: int = 7) -> Library:
    """Insert ``n`` synthetic posts (+ files) into a fresh ``Library`` at ``path`` and return it (open)."""
    rnd = random.Random(seed)
    lib = Library(path)
    c = lib._conn()
    n_authors = max(10, n // 25)
    authors = [f"user_{i:05d}" if i % 3 else f"作者{i}" for i in range(n_authors)]
    weights = [1.0 / (i + 1) ** 0.8 for i in range(n_authors)]
    plat_of = {a: rnd.choice(PLATFORMS) for a in authors}
    items, files = [], []
    fid = 0
    now = time.time()
    for i in range(n):
        a = rnd.choices(authors, weights)[0]
        p = plat_of[a]
        date = f"{2022 + rnd.randrange(4)}{1 + rnd.randrange(12):02d}{1 + rnd.randrange(28):02d}"
        if p in ("x", "douyin", "tiktok"):
            wid = f"{rnd.randrange(10 ** 12):012d}"
        else:
            wid = "".join(rnd.choices("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", k=11))
        cap = "".join(rnd.choices(WORDS_ZH, k=rnd.randrange(2, 9))) + " " + " ".join(rnd.choices(WORDS_EN, k=rnd.randrange(0, 6)))
        folder = f"{SCALE_ROOT}\\{p}\\{a}"
        items.append((i + 1, p, a, wid, date, f"https://{p}.com/{a}/status/{wid}", cap.strip(), folder, now))
        for k in range(rnd.choices([1, 2, 3, 4, 6, 10], [30, 22, 18, 14, 10, 6])[0]):
            fid += 1
            ext = rnd.choice([".jpg", ".jpg", ".jpg", ".mp4", ".png", ".webp"])
            kind = "video" if ext == ".mp4" else "image"
            size = rnd.randrange(20_000, 8_000_000) if kind == "image" else rnd.randrange(500_000, 300_000_000)
            files.append((fid, i + 1, f"{folder}\\{date}_{wid}_{k + 1}{ext}", size, ext, kind, now))
    with lib._wlock, c:
        c.executemany("INSERT INTO items(id, platform, author, work_id, date, url, caption, folder, added_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", items)
        c.executemany("INSERT INTO files(id, item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?,?)", files)
    lib.revision += 1
    return lib


SCALE_TAGS = ["旅行", "风景", "美食", "收藏夹A", "work", "猫"]


def seed_tags_and_favorites(lib: Library, seed: int = 11) -> dict:
    """v0.8: star ~2 % of the posts and tag ~6 % (one to three of ``SCALE_TAGS``), straight into SQLite."""
    rnd = random.Random(seed)
    c = lib._conn()
    ids = [r[0] for r in c.execute("SELECT id FROM items")]
    favs = rnd.sample(ids, max(1, len(ids) // 50))
    tagged = rnd.sample(ids, max(1, len(ids) * 6 // 100))
    pairs = {(i, t) for i in tagged for t in rnd.sample(SCALE_TAGS, rnd.randrange(1, 4))}
    with lib._wlock, c:
        c.executemany("UPDATE items SET favorite=1 WHERE id=?", [(i,) for i in favs])
        c.executemany("INSERT OR IGNORE INTO tags(item_id, tag) VALUES (?,?)", sorted(pairs))
    lib.revision += 1
    return {"favorites": len(favs), "tagged": len(tagged), "pairs": len(pairs)}


@pytest.fixture(scope="module")
def scale_db():
    """One synthetic library per module run, under %LOCALAPPDATA%\\Temp\\og (short paths, cleaned up)."""
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "Temp" / "og"
    base.mkdir(parents=True, exist_ok=True)
    d = Path(tempfile.mkdtemp(prefix="pytest_scale_", dir=base))
    path = d / "scale.db"
    t0 = time.perf_counter()
    lib = build_library(path, N)
    seed_tags_and_favorites(lib)
    _report("generate %d posts" % N, (time.perf_counter() - t0) * 1000, budget=None)
    lib.close()
    yield path
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def scale_lib(scale_db):
    lib = Library(scale_db)
    yield lib
    lib.close()


# ====================================================================== helpers
_MEASURED: list[tuple[str, float]] = []


def _report(label: str, ms: float, budget: float | None = BUDGET_QUERY_MS) -> float:
    _MEASURED.append((label, ms))
    tag = "" if budget is None else (" OK" if ms < budget else f" OVER {budget:.0f}")
    print(f"    [scale N={N}] {label:40s} {ms:8.1f} ms{tag}")
    return ms


def _timed(label: str, fn, reps: int = 3, budget: float | None = BUDGET_QUERY_MS):
    """Best of ``reps`` runs (ms) - the dialog's per-keystroke cost is the warm one."""
    best, result = None, None
    for _ in range(reps):
        t0 = time.perf_counter()
        result = fn()
        dt = (time.perf_counter() - t0) * 1000
        best = dt if best is None else min(best, dt)
    _report(label, best, budget)
    if budget is not None:
        assert best < budget, f"{label}: {best:.1f} ms >= {budget} ms"
    return result


def _private_mb() -> float | None:
    """Private bytes of this process (Windows); None elsewhere."""
    if sys.platform != "win32":
        return None
    import ctypes.wintypes as w

    class PMC(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("PageFaultCount", w.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t), ("PrivateUsage", ctypes.c_size_t)]

    k = ctypes.WinDLL("kernel32")
    fn = k.K32GetProcessMemoryInfo
    fn.argtypes = [w.HANDLE, ctypes.POINTER(PMC), w.DWORD]
    fn.restype = w.BOOL
    pmc = PMC()
    pmc.cb = ctypes.sizeof(pmc)
    if not fn(k.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
        return None
    return pmc.PrivateUsage / 1e6


def _pump(n: int = 5) -> None:
    for _ in range(n):
        QApplication.processEvents()


def _settle(view, timeout: float = 60.0) -> None:
    """Let the view's batched layout finish: QListView lays out ``batchSize`` tiles per timer tick and only
    then updates the scroll range, so wait until the last tile has a rectangle."""
    model = view.model()
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if model.rowCount() == 0 or view.visualRect(model.index(model.rowCount() - 1, 0)).isValid():
            return
        time.sleep(0.002)


def _ids(rows) -> list:
    return [r["id"] for r in rows]


# ====================================================================== library queries
def test_queries_under_budget(scale_db):
    t0 = time.perf_counter()
    lib = Library(scale_db)
    _report("cold open (existing db)", (time.perf_counter() - t0) * 1000, budget=BUDGET_QUERY_MS)
    try:
        assert lib.fts, "the scale numbers are for the FTS5 trigram path"
        top_author = lib.authors(limit=1)[0]
        total = _timed("count()", lib.count)
        assert total == N
        page = _timed("search() page 1", lambda: lib.search(limit=LD.PAGE))
        assert len(page) == LD.PAGE and all(r["n_files"] >= 1 and r["first_file"] for r in page)
        dates = [(r["date"], r["id"]) for r in page]
        assert dates == sorted(dates, reverse=True), "newest first, id desc within a day"
        by_author = _timed("search(author) page 1", lambda: lib.search(author=top_author, limit=LD.PAGE))
        assert by_author and all(r["author"] == top_author for r in by_author)
        assert _timed("count(author)", lambda: lib.count(author=top_author)) == len(lib.search(author=top_author, limit=N))
        fts = _timed("search(text=3-char FTS) page 1", lambda: lib.search(text=_FTS_TERM, limit=LD.PAGE))
        assert fts and all(_FTS_TERM in r["caption"] for r in fts)
        _timed("count(text=3-char FTS)", lambda: lib.count(text=_FTS_TERM))
        rng = _timed("search(date range) page 1", lambda: lib.search(date_from="20240101", date_to="20240331", limit=LD.PAGE))
        assert rng and all("20240101" <= r["date"] <= "20240331" for r in rng)
        _timed("search(platform) page 1", lambda: lib.search(platform="x", limit=LD.PAGE))
        _timed("search(kind=video) page 1", lambda: lib.search(kind="video", limit=LD.PAGE))
        # keyset paging: page k starts right after page k-1, no overlap, same order as OFFSET, flat cost
        last = page[-1]
        page2 = _timed("search(after=page 1) page 2", lambda: lib.search(limit=LD.PAGE, after=(last["date"], last["id"])))
        assert page2 == lib.search(limit=LD.PAGE, offset=LD.PAGE)
        assert not set(_ids(page)) & set(_ids(page2))
        deep = lib.search(limit=1, offset=N - 1)
        before_deep = lib.search(limit=1, offset=N - 2)[0]
        _timed("search(after=...) last page", lambda: lib.search(limit=LD.PAGE, after=(before_deep["date"], before_deep["id"])))
        assert lib.search(limit=LD.PAGE, after=(before_deep["date"], before_deep["id"])) == deep
        # summaries: cold (first call after a write) and warm (cached per revision)
        lib.revision += 1
        _timed("stats() cold", lib.stats, reps=1)
        _timed("stats() cached", lib.stats)
        lib.revision += 1
        auth = _timed("authors() cold", lib.authors, reps=1)
        assert auth[0] == top_author and len(auth) == len(set(auth))
        _timed("authors(limit=AUTHORS_MAX)", lambda: lib.authors(limit=LD.AUTHORS_MAX))
        assert lib.authors(limit=LD.AUTHORS_MAX) == auth[:LD.AUTHORS_MAX]
        assert lib.has_author(auth[-1]) and not lib.has_author("nobody-" + auth[-1])
        _timed("platforms()", lib.platforms)
        assert lib.platforms() == sorted(PLATFORMS)
        _timed("total_bytes()", lib.total_bytes)
        for g in ("platform", "author", "kind"):
            lib.revision += 1
            rows = _timed(f"usage({g}) cold", lambda g=g: lib.usage(g), reps=1, budget=None)
            assert rows == sorted(rows, key=lambda r: -r["bytes"])
            assert sum(r["bytes"] for r in rows) <= lib.total_bytes()
        assert sum(r["bytes"] for r in lib.usage("platform")) == lib.total_bytes() == lib.stats()["size"]
        assert sum(r["posts"] for r in lib.usage("platform")) == N
    finally:
        lib.close()


# ====================================================================== dialog: first paint, keystrokes, paging, memory
def test_dialog_first_paint_paging_and_memory(scale_lib, monkeypatch, fresh_appdata):
    lib = scale_lib
    m0 = _private_mb()
    t0 = time.perf_counter()
    dlg = LibraryDialog(lib, lambda: r"D:\nope")
    dlg.resize(1020, 620)
    dlg.show()
    QApplication.processEvents()
    shown = (time.perf_counter() - t0) * 1000
    assert dlg.wait_idle(30)
    _pump()
    first = _report("dialog: first results applied", (time.perf_counter() - t0) * 1000, budget=BUDGET_FIRST_PAINT_MS)
    _report("dialog: window shown (before results)", shown, budget=BUDGET_FIRST_PAINT_MS)
    assert first < BUDGET_FIRST_PAINT_MS
    try:
        # page 1 only: PAGE rows loaded, total known from count(), the "more" affordance visible
        assert len(dlg.rows) == LD.PAGE and dlg.total == N and dlg.has_more
        assert dlg.table.model().rowCount() == LD.PAGE and dlg.grid_model.rowCount() == LD.PAGE
        assert dlg.btn_more.isVisible() and dlg.count_label.text() == f"共 {N} 条，已显示 {LD.PAGE} 条 · {LD.MORE_HINT}"
        assert dlg.status.text().startswith(f"共 {N} 条 · ")
        assert dlg.author.count() - 1 == min(LD.AUTHORS_MAX, len(lib.authors())), "author combo is bounded"
        # a keystroke: debounce timer -> query thread -> results; the round trip is the per-keystroke cost
        for txt in ("火", "火箭", _FTS_TERM, "nothing-matches-xyz"):
            dlg.search.setText(txt)
            assert dlg._search_timer.isActive() and dlg._search_timer.interval() == LD.SEARCH_DELAY_MS
            dlg._search_timer.stop()
            t0 = time.perf_counter()
            dlg.refresh()
            assert dlg.wait_idle(30)
            _pump(2)
            ms = _report(f"dialog: keystroke {txt!r}", (time.perf_counter() - t0) * 1000)
            assert ms < BUDGET_QUERY_MS
        assert len(dlg.rows) == 0 and dlg.count_label.text() == "显示 0 条" and not dlg.btn_more.isVisible()
        dlg.search.setText("")
        dlg._search_timer.stop()
        t0 = time.perf_counter()
        dlg.refresh()
        assert dlg.wait_idle(30)
        _pump(2)
        assert _report("dialog: keystroke cleared", (time.perf_counter() - t0) * 1000) < BUDGET_QUERY_MS
        # 加载更多 appends the next page without overlap; a hidden view never pulls pages by itself
        first_ids = _ids(dlg.rows)
        dlg.btn_more.click()
        assert dlg.busy and dlg.wait_idle(30)
        _pump(2)
        assert len(dlg.rows) == 2 * LD.PAGE and _ids(dlg.rows)[:LD.PAGE] == first_ids
        assert len(set(_ids(dlg.rows))) == 2 * LD.PAGE
        assert dlg.table.model().rowCount() == 2 * LD.PAGE == dlg.grid_model.rowCount()
        assert dlg.count_label.text() == f"共 {N} 条，已显示 {2 * LD.PAGE} 条 · {LD.MORE_HINT}"
        assert dlg.table_model.canFetchMore() and not dlg.grid_model.canFetchMore(), "only the showing view fetches"
        # Qt's own trigger: scrolling the list to the bottom fetches the next page
        dlg.table.scrollToBottom()
        _pump(3)
        assert dlg.wait_idle(30)
        _pump(2)
        assert len(dlg.rows) == 3 * LD.PAGE, "scroll-to-bottom -> canFetchMore/fetchMore -> load_more"
        # a quiet refresh (background indexer) keeps the loaded window instead of snapping back to page 1
        sel = dlg.rows[2 * LD.PAGE + 3]["id"]
        dlg.table.selectRow(2 * LD.PAGE + 3)
        lib.revision += 1
        dlg._poll_changes()
        assert dlg.busy and dlg.wait_idle(30)
        _pump(2)
        assert len(dlg.rows) == 3 * LD.PAGE and [r["id"] for r in dlg.selected()] == [sel]
        # all rows: one query (PAGE = N) - memory of the dialog with every row loaded
        monkeypatch.setattr(LD, "PAGE", N)
        t0 = time.perf_counter()
        dlg.refresh()
        assert dlg.wait_idle(60)
        _pump(2)
        _report("dialog: query + apply all rows", (time.perf_counter() - t0) * 1000, budget=None)
        assert len(dlg.rows) == N and not dlg.has_more and not dlg.btn_more.isVisible() and dlg.count_label.text() == ""
        m1 = _private_mb()
        if m0 is not None and m1 is not None:
            _report(f"dialog: memory with {N} rows (MB)", m1 - m0, budget=BUDGET_MEMORY_MB)
            assert m1 - m0 < BUDGET_MEMORY_MB
        # row access does not depend on how many rows there are
        model = dlg.table.model()
        t0 = time.perf_counter()
        for r in (0, N // 2, N - 1):
            assert model.index(r, LD.COL_ID).data() == dlg.rows[r]["work_id"]
        assert (time.perf_counter() - t0) * 1000 < 50
    finally:
        dlg.close()


# ====================================================================== dialog: grid at full scale
def test_grid_scroll_requests_only_visible_tiles(scale_lib, monkeypatch, fresh_appdata):
    """``fresh_appdata``: closing the dialog persists the view choice to ui_state.ini; it must not leak
    into other modules' dialogs."""
    monkeypatch.setattr(LD, "PAGE", N)                    # every row in the model, as after scrolling through all pages
    dlg = LibraryDialog(scale_lib, lambda: r"D:\nope")
    dlg.resize(1020, 620)
    dlg.set_view(LD.VIEW_GRID, persist=False)
    dlg.show()
    QApplication.processEvents()
    try:
        assert dlg.wait_idle(60) and len(dlg.rows) == N and dlg.grid_model.rowCount() == N
        vp = dlg.grid.viewport().size()
        cell_w = LD.TILE + 2 * LD.TILE_PAD + dlg.grid.spacing()
        cell_h = LD.TILE + 2 * LD.TILE_PAD + dlg.fontMetrics().height() + 4 + dlg.grid.spacing()
        cols = max(1, vp.width() // cell_w)
        per_screen = cols * (vp.height() // cell_h + 2)          # + partially visible top / bottom rows
        t0 = time.perf_counter()
        _settle(dlg.grid)
        _report(f"grid: layout of {N} tiles settled", (time.perf_counter() - t0) * 1000, budget=None)
        initial = dlg.grid_model.requested
        _report("grid: tiles requested for the first screen", initial, budget=None)
        assert 0 < initial <= per_screen, f"{initial} thumbnails requested for ~{per_screen} visible tiles"
        seen_at: dict[float, int] = {}
        asked = initial
        sb = dlg.grid.verticalScrollBar()
        for frac in (0.25, 0.5, 0.75, 1.0):
            before = dlg.grid_model.requested
            if frac == 1.0:
                dlg.grid.scrollToBottom()
            else:
                sb.setValue(int(sb.maximum() * frac))
            _pump(5)
            t0 = time.perf_counter()
            assert dlg.wait_idle(BUDGET_IDLE_S), "no query may be pending after a scroll"
            idle_ms = (time.perf_counter() - t0) * 1000
            assert idle_ms < BUDGET_IDLE_S * 1000
            new = dlg.grid_model.requested - before
            seen_at[frac] = new
            asked += new
            _report(f"grid: tiles requested after scroll {frac:.2f}", new, budget=None)
            assert new <= per_screen, f"{new} thumbnails requested at {frac} for ~{per_screen} visible tiles"
        assert seen_at[1.0] > 0, "the tiles that scrolled into view do get requested"
        assert asked <= 5 * per_screen and asked < N // 4, f"{asked} requests for {N} rows"
        assert sb.maximum() > 0 and sb.value() == sb.maximum()
        # the loader drains (every file is missing -> failed), nothing is left queued, no query ran
        assert dlg.loader.wait_idle(30)
        t0 = time.perf_counter()
        assert dlg.wait_idle(BUDGET_IDLE_S)
        assert (time.perf_counter() - t0) < BUDGET_IDLE_S
        assert dlg.grid_model.state_of(dlg.rows[-1]) == "failed" and dlg.grid_model.state_of(dlg.rows[N // 3]) == "pending"
    finally:
        dlg.close()


# ====================================================================== v0.8: favorites / tags / bulk operations
def test_tags_favorites_and_bulk_queries_under_budget(scale_db):
    lib = Library(scale_db)
    try:
        n_fav = lib.count(favorite=True)
        assert 0 < n_fav < N
        favs = _timed("search(favorite=True) page 1", lambda: lib.search(favorite=True, limit=LD.PAGE))
        assert favs and all(r["favorite"] == 1 for r in favs)
        assert _timed("count(favorite=True)", lambda: lib.count(favorite=True)) == n_fav
        tagged = _timed("search(tag) page 1", lambda: lib.search(tag="旅行", limit=LD.PAGE))
        assert tagged and all("旅行" in r["tags"].split(",") for r in tagged)
        n_tag = _timed("count(tag)", lambda: lib.count(tag="旅行"))
        hashed = _timed("search('#旅行') page 1", lambda: lib.search(text="#旅行", limit=LD.PAGE))
        assert len(hashed) >= min(LD.PAGE, n_tag)
        _timed("count('#旅行')", lambda: lib.count(text="#旅行"))
        _timed("search(tag + favorite + platform)", lambda: lib.search(tag="猫", favorite=True, platform="x"))
        lib.revision += 1
        tags = _timed("all_tags() cold", lib.all_tags, reps=1)
        assert {t for t, _n in tags} == set(SCALE_TAGS)
        page = lib.search(limit=LD.PAGE)
        assert all("favorite" in r and "tags" in r for r in page)
        ids = [r["id"] for r in page]
        before = {r["id"]: r["favorite"] for r in page}
        _timed("set_favorite(200 posts)", lambda: lib.set_favorite(ids, True), reps=1)
        _timed("add_tags(200 posts)", lambda: lib.add_tags(ids, "scale-test"), reps=1)
        assert lib.count(tag="scale-test") == len(ids)
        _timed("remove_tags(200 posts)", lambda: lib.remove_tags(ids, "scale-test"), reps=1)
        lib.set_favorite([i for i, f in before.items() if not f], False)
        many = lib.item_ids()[:5000]
        u = _timed("items_usage(5000 posts) (delete confirm)", lambda: lib.items_usage(many))
        assert u["posts"] == len(many)
        top = lib.authors(limit=1)[0]
        plat = lib.search(author=top, limit=1)[0]["platform"]
        lib.revision += 1
        ua = _timed("usage(author=top) (按作者删除)", lambda: lib.usage("author", platform=plat, author=top), reps=1)
        assert ua[0]["posts"] == lib.count(author=top)
        _timed("files_of_items(200 posts) (export / delete batch)", lambda: lib.files_of_items(ids))
        assert lib.count(favorite=True) == n_fav, "the test left the starred set as it found it"
    finally:
        lib.close()


def test_dialog_star_toggle_with_all_rows_loaded(scale_lib, monkeypatch, fresh_appdata):
    monkeypatch.setattr(LD, "PAGE", N)
    dlg = LibraryDialog(scale_lib, lambda: r"D:\nope")
    dlg.resize(1020, 620)
    dlg.show()
    QApplication.processEvents()
    try:
        assert dlg.wait_idle(60) and len(dlg.rows) == N
        _pump(3)
        row0 = dlg.rows[0]
        was = row0["favorite"]
        t0 = time.perf_counter()
        dlg.set_favorite([row0], not was)
        _pump(2)
        ms = _report("dialog: star one post (all rows loaded)", (time.perf_counter() - t0) * 1000)
        assert ms < BUDGET_QUERY_MS and row0["favorite"] == (0 if was else 1)
        dlg.set_favorite([row0], bool(was))
        k = min(1000, N)
        dlg._select_rows(list(range(k)))
        sel = dlg.selected()
        states = {r["id"]: r["favorite"] for r in sel}
        t0 = time.perf_counter()
        dlg.toggle_favorite()
        _pump(2)
        ms = _report(f"dialog: F on {k} selected posts", (time.perf_counter() - t0) * 1000)
        assert ms < BUDGET_QUERY_MS and all(r["favorite"] == 1 for r in sel)
        scale_lib.set_favorite([i for i, f in states.items() if not f], False)
        t0 = time.perf_counter()
        m = dlg.build_menu(sel)
        _report(f"dialog: context menu for {k} posts", (time.perf_counter() - t0) * 1000)
        m.deleteLater()
    finally:
        dlg.close()


# ====================================================================== v0.11: orders, 最近下载 / 来自订阅, duplicates
def _seed_v011(lib: Library, seed: int = 23) -> dict:
    """Spread ``added_at`` over 60 days and give ~5 % of the posts a ``new_src`` (40 subscriptions, a third of
    those still 「新」) - straight into SQLite, like the generator."""
    rnd = random.Random(seed)
    c = lib._conn()
    ids = [r[0] for r in c.execute("SELECT id FROM items")]
    now = time.time()
    added = [(now - rnd.random() * 60 * 86400, i) for i in ids]
    srcs = rnd.sample(ids, max(1, len(ids) // 20))
    with lib._wlock, c:
        c.executemany("UPDATE items SET added_at=? WHERE id=?", added)
        c.executemany("UPDATE items SET new_src=?, is_new=? WHERE id=?",
                      [(f"douyin:profile:sub{k % 40:02d}", int(k % 3 == 0), i) for k, i in enumerate(srcs)])
    lib.revision += 1
    return {"now": now, "src": "douyin:profile:sub07"}


def _monotonic(rows: list[dict], sort) -> bool:
    keys = [LD.page_after(r, sort) for r in rows]
    if sort == "author":                                    # author A-Z, then (date, id) newest first
        return all((a[0] < b[0]) or (a[0] == b[0] and a[1:] > b[1:]) for a, b in zip(keys, keys[1:], strict=False))
    return all(a > b for a, b in zip(keys, keys[1:], strict=False))


def test_v011_orders_and_filters_page_correctly_under_budget(scale_db):
    lib = Library(scale_db)
    try:
        info = _seed_v011(lib)
        assert {"idx_items_added", "idx_items_src"} <= {r[0] for r in lib._conn().execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        for sort in ("added", "size", "author"):
            p1 = _timed(f"search(sort={sort}) page 1", lambda s=sort: lib.search(limit=LD.PAGE, sort=s))
            assert len(p1) == LD.PAGE and _monotonic(p1, sort)
            after = LD.page_after(p1[-1], sort)
            p2 = _timed(f"search(sort={sort}) page 2 (keyset)", lambda s=sort, a=after: lib.search(
                limit=LD.PAGE, sort=s, after=a))
            assert [r["id"] for r in p2] == [r["id"] for r in lib.search(limit=LD.PAGE, offset=LD.PAGE, sort=sort)]
            assert _monotonic(p1 + p2, sort) and not {r["id"] for r in p1} & {r["id"] for r in p2}
            prev = lib.search(limit=1, offset=N - 2, sort=sort)[0]
            key = LD.page_after(prev, sort)
            last = _timed(f"search(sort={sort}) last page (keyset)",
                          lambda s=sort, a=key: lib.search(limit=LD.PAGE, sort=s, after=a))
            assert [r["id"] for r in last] == [r["id"] for r in lib.search(limit=1, offset=N - 1, sort=sort)]
        _timed("search(sort=size, kind=video) page 1", lambda: lib.search(limit=LD.PAGE, sort="size", kind="video"))
        # 来自订阅 / 最近下载: every page of the subset, no row twice, in order
        src = info["src"]
        n_src = _timed("count(src)", lambda: lib.count(src=src))
        _timed("search(src) page 1", lambda: lib.search(src=src, limit=LD.PAGE))
        _timed("search(src, sort=size) page 1", lambda: lib.search(src=src, sort="size", limit=LD.PAGE))
        since = info["now"] - 7 * 86400
        n_week = _timed("count(added_since=7 days)", lambda: lib.count(added_since=since))
        week = _timed("search(added_since, sort=added) page 1",
                      lambda: lib.search(added_since=since, sort="added", limit=LD.PAGE))
        assert week and all(r["added_at"] >= since for r in week) and _monotonic(week, "added")
        for q, n in (({"src": src}, n_src), ({"added_since": since, "sort": "added"}, n_week)):
            got, after = [], None
            while True:
                page = lib.search(limit=LD.PAGE, after=after, **q)
                if not page:
                    break
                got += page
                after = LD.page_after(page[-1], q.get("sort"))
            assert len(got) == n == len({r["id"] for r in got}) and _monotonic(got, q.get("sort"))
        lib.revision += 1
        srcs = _timed("subscription_sources() cold", lib.subscription_sources, reps=1)
        assert len(srcs) == 40 and sum(s["posts"] for s in srcs) == max(1, N // 20)
        lib.revision += 1
        _timed("folders() cold", lib.folders, reps=1)
    finally:
        lib.close()


def test_v011_dialog_size_order_and_duplicates_at_scale(scale_db, fresh_appdata, monkeypatch):
    # the duplicates go into a copy: the module's other tests count exactly N posts
    copy = scale_db.with_name("dups.db")
    shutil.copy(scale_db, copy)
    lib = Library(copy)
    try:
        c = lib._conn()
        rows = c.execute("SELECT i.id, i.platform, i.author, i.work_id, i.date, i.folder, (SELECT f.path FROM files f "
                         "WHERE f.item_id = i.id ORDER BY f.path LIMIT 1) FROM items i ORDER BY i.id LIMIT ?",
                         (max(10, N // 100),)).fetchall()
        with lib._wlock, c:
            for r in rows:                                   # the same work again in a renamed author's folder
                cur = c.execute("INSERT INTO items(platform, author, work_id, date, url, caption, folder, added_at) "
                                "VALUES (?,?,?,?,'','',?,?)", (r[1], r[2] + "_new", r[3], r[4], r[5] + "_new",
                                                               time.time()))
                name = r[6].rsplit("\\", 1)[-1]               # (a copy has the same file names)
                ext = os.path.splitext(name)[1]
                c.execute("INSERT INTO files(item_id, path, size, ext, kind) VALUES (?,?,?,?,?)",
                          (cur.lastrowid, f"{r[5]}_new\\{name}", 1000, ext, "video" if ext == ".mp4" else "image"))
        lib.revision += 1
        groups = _timed("duplicate_groups()", lib.duplicate_groups, reps=1, budget=1000.0)
        assert len(groups) == len(rows) and all(len(g) == 2 for g in groups)
        assert all(g[0]["folder"].endswith("_new") for g in groups), "the newest download first"
        # the dialog: switching to 按大小 is one query round trip
        dlg = LibraryDialog(lib, lambda: r"D:\nope")
        dlg.resize(1020, 620)
        dlg.show()
        QApplication.processEvents()
        assert dlg.wait_idle(30)
        dlg.sort.blockSignals(True)
        dlg.sort.setCurrentIndex(dlg.sort.findData("size"))
        dlg.sort.blockSignals(False)
        t0 = time.perf_counter()
        dlg.refresh()
        assert dlg.wait_idle(30)
        _pump(2)
        ms = _report("dialog: switch to 按大小", (time.perf_counter() - t0) * 1000, budget=BUDGET_SIZE_ORDER_MS)
        assert ms < BUDGET_SIZE_ORDER_MS
        sizes = [r["size"] for r in dlg.rows]
        assert len(dlg.rows) == LD.PAGE and sizes == sorted(sizes, reverse=True)
        dlg.search.setText(_FTS_TERM)                        # a keystroke while sorted by size
        dlg._search_timer.stop()
        t0 = time.perf_counter()
        dlg.refresh()
        assert dlg.wait_idle(30)
        _pump(2)
        ms = _report("dialog: keystroke while 按大小", (time.perf_counter() - t0) * 1000, budget=BUDGET_SIZE_ORDER_MS)
        assert ms < BUDGET_SIZE_ORDER_MS and all(_FTS_TERM in r["caption"] for r in dlg.rows)
        sizes = [r["size"] for r in dlg.rows]
        assert sizes == sorted(sizes, reverse=True)
        dlg.search.setText("")
        dlg._search_timer.stop()
        dlg.refresh()
        assert dlg.wait_idle(30)
        t0 = time.perf_counter()
        dlg.load_more()
        assert dlg.wait_idle(30)
        _report("dialog: 加载更多 (按大小)", (time.perf_counter() - t0) * 1000)
        sizes = [r["size"] for r in dlg.rows]
        assert len(dlg.rows) == 2 * LD.PAGE and sizes == sorted(sizes, reverse=True)
        assert len({r["id"] for r in dlg.rows}) == 2 * LD.PAGE
        t0 = time.perf_counter()
        d = dlg.open_duplicates()
        _report("dialog: open 重复作品", (time.perf_counter() - t0) * 1000, budget=None)
        assert d is not None and len(d.groups) == len(rows) and len(d.extra_ids()) == len(rows)
        dlg.close()
    finally:
        lib.close()


# ====================================================================== v0.12: moved folders keep their ★
BUDGET_ROOT_MOVE_S = 3.0          # the whole download directory moved: backup + rewrite (plan: 50 000 posts <= 3 s)
BUDGET_AUTHOR_MOVE_S = 0.5        # one author folder renamed (author column and full-text rows too)
BUDGET_REATTACH_S = 0.1           # 重建索引 hands ★ / 标签 / 「新」 of a renamed author's posts to their copies
OLD_ROOT = SCALE_ROOT                           # (build_library's paths; nothing on disk)


def test_v012_moved_folders_keep_their_stars_at_scale(scale_db, og_tmp):
    """On a copy of the synthetic library: the download directory moved (every author folder exists at the new
    place), the biggest author folder renamed, and a renamed author's posts found again by 重建索引."""
    src = Library(scale_db)
    try:
        t0 = time.perf_counter()
        src.backup(og_tmp / "moved.db")
        _report("v0.12 backup() of the index", (time.perf_counter() - t0) * 1000, budget=None)
    finally:
        src.close()
    lib = Library(og_tmp / "moved.db")
    try:
        c = lib._conn()

        def counts() -> tuple:
            return tuple(c.execute(q).fetchone()[0] for q in (
                "SELECT COUNT(*) FROM items WHERE favorite = 1", "SELECT COUNT(*) FROM tags",
                "SELECT COUNT(*) FROM items", "SELECT COUNT(*) FROM files"))
        before = counts()
        new_root = og_tmp / "new_root"
        for f in lib.folder_posts():
            (new_root / f[len(OLD_ROOT) + 1:]).mkdir(parents=True, exist_ok=True)
        t0 = time.perf_counter()
        plan = relocate.plan_root_move(lib, OLD_ROOT, new_root)
        _report("v0.12 plan_root_move()", (time.perf_counter() - t0) * 1000, budget=None)
        assert len(plan.moves) == len(lib.folder_posts()) and plan.posts == N and not plan.missing
        t0 = time.perf_counter()
        ok, msg, res = relocate.apply_root_move(lib, plan)
        s = time.perf_counter() - t0
        _report("v0.12 download dir moved (backup + rewrite)", s * 1000, budget=BUDGET_ROOT_MOVE_S * 1000)
        assert ok and res["posts"] == N and res["files"] == before[3] and s < BUDGET_ROOT_MOVE_S, msg
        assert counts() == before and lib.paths_under(OLD_ROOT) == []
        assert len(lib.paths_under(str(new_root))) == before[3]
        # the biggest author folder renamed
        top, posts = c.execute("SELECT folder, COUNT(*) FROM items GROUP BY folder ORDER BY 2 DESC LIMIT 1").fetchone()
        t0 = time.perf_counter()
        r = lib.move_folders([(top, top + "_新名字")], rename_author=True)
        s = time.perf_counter() - t0
        _report(f"v0.12 one author folder renamed ({posts} posts)", s * 1000, budget=BUDGET_AUTHOR_MOVE_S * 1000)
        assert r["posts"] == posts and s < BUDGET_AUTHOR_MOVE_S and counts() == before
        # 重建索引 after a rename by hand: the copies were indexed (new rows), the old rows' files are gone
        second, posts2 = c.execute("SELECT folder, COUNT(*) FROM items GROUP BY folder ORDER BY 2 DESC "
                                   "LIMIT 1 OFFSET 1").fetchone()
        moved = second + "_改"
        with lib._wlock, c:
            c.execute("INSERT INTO items(platform, author, work_id, date, url, caption, folder, added_at) "
                      "SELECT platform, author || '_改', work_id, date, url, caption, ?, ? FROM items WHERE folder = ?",
                      (moved, time.time(), second))
            c.execute("INSERT INTO files(item_id, path, size, ext, kind, mtime) SELECT n.id, ? || substr(f.path, ?), "
                      "f.size, f.ext, f.kind, f.mtime FROM files f JOIN items o ON o.id = f.item_id JOIN items n ON "
                      "n.platform = o.platform AND n.work_id = o.work_id AND n.date = o.date AND n.folder = ? "
                      "WHERE o.folder = ?", (moved, len(second) + 1, moved, second))
        lib.revision += 1
        gone = [tuple(x) for x in c.execute("SELECT f.id, f.item_id, f.path FROM files f JOIN items i ON "
                                            "i.id = f.item_id WHERE i.folder = ?", (second,))]
        spent: list[float] = []
        real = lib._reattach

        def timed(*a):                                       # the re-attach itself; dropping rows cost as in v0.11
            t = time.perf_counter()
            try:
                return real(*a)
            finally:
                spent.append(time.perf_counter() - t)
        lib._reattach = timed
        t0 = time.perf_counter()
        out = lib.drop_files(gone)
        _report(f"v0.12 drop_files: {len(gone)} rows gone", (time.perf_counter() - t0) * 1000, budget=None)
        s = spent[0]
        _report(f"v0.12 重建索引 finds {posts2} posts again", s * 1000, budget=BUDGET_REATTACH_S * 1000)
        assert out["reattached"] == posts2 and s < BUDGET_REATTACH_S
        assert counts() == before, "every ★ and tag is on the copies now"
        assert c.execute("SELECT COUNT(*) FROM items WHERE folder = ?", (second,)).fetchone()[0] == 0
    finally:
        lib.close()


def test_report_table():
    """Prints the measured table at the end of the module (``pytest -s tests/test_scale.py``)."""
    print(f"\n    scale run N={N}:")
    for label, ms in _MEASURED:
        print(f"      {label:44s} {ms:9.1f}")
