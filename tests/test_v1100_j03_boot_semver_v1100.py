"""COZONE v1.10.0 J03 verification suite:
1. Cold-boot lazy imports & AST bundle-closure compliance:
   - cinema_metadata.py defers `requests` via `_LAZY_EXPORTS` + `__getattr__` caching into `globals()["requests"]`
     with full `monkeypatch.setattr(cinema_metadata.requests, ...)` compatibility.
   - keyword_watch.py defers `search_netdisk_sources` via `_LAZY_EXPORTS` + `__getattr__`.
   - engine_host.py defers `link_key`, `task_archive` (inlining `ARCHIVE_DAYS_DEFAULT = 30`,
     `ARCHIVE_KEEP_DEFAULT = 2000`, `MAX_SAVED_TASKS = 2000`), `BulkDispatcher`, `BulkQueue`,
     `input_analysis`, `NotifyPolicy`, and `userdata` while keeping `bt_enabled` top-level;
     defers creating/opening `bulk_queue.sqlite3` & `BulkDispatcher` on cold boot when the DB file
     does not exist, and lazily initializes them on `host.bulk_queue`, `host.bulk_dispatcher`, or
     `host.import_bulk_files(...)`.
   - window.py defers `url2pathname` inside `_file_url_to_local_path()`, imports task status constants
     from `cozone.core.task_state`, short-circuits `_refresh_kw_badge_cache()` in O(1) when
     `keyword_watches.json` is absent, and defers `register_pre_update_drain_hook` via 3-arg
     `QTimer.singleShot(500, self, self._register_update_drain_hook)` so cold-boot does not import
     `cozone.core.app_updater`.
   - page_cinema.py initializes `_poster_pool = None`, lazily creates it via `_ensure_poster_pool()`,
     and safely shuts down when `_poster_pool is None`.
2. `_FloatingScrubPopup` 240Hz geometry deduplication & DLNA `_connect_worker_done` receiver context:
   - Caches `_size_cache`, `_last_fixed_size`, and `_last_pos`, calling `setFixedSize` / `move` ONLY
     when size or position actually changes, and clears caches on `apply_theme`, `setFont`, `hide`,
     and `hideEvent`.
3. `v1.10.0` two-digit minor semver conflict fix & full version bump:
   - `release_gate.external_test_doc_candidates("1.10.0")` prioritizes `v1100-external-test.md` and
     NEVER collides with `v1.1.0`'s `v110-external-test.md`; `0.x.0` still includes 2-part `v0xx` slug.
   - `verify_external_test_doc_content` rejects residual `1.9.0` or `v190` strings for `>= 1.10.0`.
   - `deliver.ps1` preserves UTF-8 BOM, tightens 2-part slug to `[int]$vParts[0] -eq 0 -and [int]$vParts[2] -eq 0`,
     and verifies `$testDoc` content matches `v$Version`.
   - `cozone.__version__ == "1.10.0"`, `tools/COZONE.iss` (`#CozoneVerSlug == "1100"`, single UTF-8 BOM + LF),
     `README.md`, and `docs/v1100-external-test.md` (with historical `docs/v190-external-test.md` preserved).
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QSize
from PySide6.QtGui import QHideEvent
from PySide6.QtWidgets import QApplication

import cozone
from cozone.core import app_updater, cinema_metadata, keyword_watch, settings as S
from cozone.core.app_updater import parse_version_tuple
from cozone.core.netdisk_search_models import NetdiskHit, NetdiskSource
from cozone.core.settings import Settings
from cozone.gui import task_archive
from cozone.gui.studio import engine_host as eh_mod, page_cinema as pc_mod, window as win_mod
from cozone.gui.studio.cinema_player import _FloatingScrubPopup
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.theme import mono_font, studio_theme
from tools import privacy_gate, release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


def _flush_qt(qapp: QApplication, rounds: int = 5) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


@pytest.fixture(autouse=True)
def _isolated_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("COZONE_DATA_DIR", str(appdata / "COZONE"))
    monkeypatch.setenv("OMNIGRAB_DATA_DIR", str(appdata / "OmniGrab"))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")

    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(eh_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(win_mod, "app_dir", lambda: app_root)
    return app_root


def _subproc_env(tmp_path: Path) -> dict[str, str]:
    sb = tmp_path / "subproc"
    for sub in ("a", "l", "h", "t"):
        (sb / sub).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "APPDATA": str(sb / "a"),
            "LOCALAPPDATA": str(sb / "l"),
            "USERPROFILE": str(sb / "h"),
            "HOME": str(sb / "h"),
            "TEMP": str(sb / "t"),
            "TMP": str(sb / "t"),
            "TMPDIR": str(sb / "t"),
            "COZONE_DATA_DIR": str(sb / "a" / "COZONE"),
            "OMNIGRAB_DATA_DIR": str(sb / "a" / "OmniGrab"),
            "QT_QPA_PLATFORM": "offscreen",
            "OG_DISABLE_BRIDGE": "1",
            "OG_SKIP_ONBOARDING": "1",
            "OG_SKIP_UPDATE_CHECK": "1",
            "OG_INTENT_PROBE": "0",
            "PYTHONPATH": str(REPO_ROOT),
        }
    )
    return env


def _make_settings(tmp_path: Path) -> Settings:
    dl = tmp_path / "downloads"
    dl.mkdir(parents=True, exist_ok=True)
    opts = Settings(
        out_dir=str(dl),
        check_updates=False,
        restore_tasks=False,
        auto_update_kernel=False,
    )
    opts.health_probe = False
    return opts


# ==============================================================================
# 1. Cold-Boot Lazy Imports, Deferred Hooks & On-Demand BulkQueue / Poster Pool
# ==============================================================================


def test_cold_import_isolation_across_metadata_keyword_watch_and_studio_boot(tmp_path: Path) -> None:
    env = _subproc_env(tmp_path)
    probe = (
        "import json, os, sys, types\n"
        "from pathlib import Path\n"
        "# Verify cinema_metadata itself never imports requests on cold import\n"
        "stub_cc = types.ModuleType('cozone.core.cinema_curated')\n"
        "for sym in ('_RATING_INDEX', '_fast_normalize_title', 'extract_rating_from_text', 'get_rating_index_version', 'lookup_curated_rating', 'strip_season_suffix'):\n"
        "    setattr(stub_cc, sym, {} if sym == '_RATING_INDEX' else (lambda *a, **k: 0 if 'version' in sym else ''))\n"
        "sys.modules['cozone.core.cinema_curated'] = stub_cc\n"
        "import cozone.core.cinema_metadata as cm\n"
        "cm_isolated_has_req = 'requests' in sys.modules or 'requests' in cm.__dict__\n"
        "del sys.modules['cozone.core.cinema_metadata'], sys.modules['cozone.core.cinema_curated']\n"
        "import cozone.core.cinema_metadata as cm_real\n"
        "cm_dict_has_req = 'requests' in cm_real.__dict__\n"
        "import cozone.core.keyword_watch as kw\n"
        "kw_has_adapters = 'cozone.core.netdisk_search_adapters' in sys.modules or 'search_netdisk_sources' in kw.__dict__\n"
        "import cozone.gui.studio.engine_host as eh\n"
        "eh_eager = [m for m in (\n"
        "    'cozone.core.bulk_queue',\n"
        "    'cozone.core.bulk_dispatch',\n"
        "    'cozone.core.input_analysis',\n"
        "    'cozone.core.notify_policy',\n"
        "    'cozone.core.userdata',\n"
        "    'cozone.gui.bulk_input',\n"
        "    'cozone.gui.task_archive',\n"
        ") if m in sys.modules]\n"
        "import cozone.gui.studio.window as win_m\n"
        "win_import_has_urllib_req = win_m._file_url_to_local_path('https://example.com/a.mp4') != ''\n"
        "from PySide6.QtWidgets import QApplication\n"
        "from cozone.core.settings import Settings, app_dir\n"
        "app = QApplication([])\n"
        "dl = Path(os.environ['TEMP']) / 'dl'\n"
        "dl.mkdir(parents=True, exist_ok=True)\n"
        "s = Settings(out_dir=str(dl), check_updates=False, restore_tasks=False, auto_update_kernel=False)\n"
        "s.health_probe = False\n"
        "w = win_m.StudioWindow(s)\n"
        "boot_app_updater_loaded = 'cozone.core.app_updater' in sys.modules\n"
        "boot_bulk_loaded = 'cozone.core.bulk_queue' in sys.modules or 'cozone.core.bulk_dispatch' in sys.modules\n"
        "boot_bulk_db_exists = (app_dir() / 'bulk_queue.sqlite3').exists()\n"
        "boot_poster_pool_is_none = (w.page_cinema is not None and w.page_cinema._poster_pool is None)\n"
        "w.shutdown()\n"
        "w.close()\n"
        "print(json.dumps({\n"
        "    'cm_has_req': cm_isolated_has_req or cm_dict_has_req,\n"
        "    'kw_has_adapters': kw_has_adapters,\n"
        "    'eh_eager': eh_eager,\n"
        "    'bt_top_level': 'bt_enabled' in eh.__dict__,\n"
        "    'win_import_has_urllib_req': win_import_has_urllib_req,\n"
        "    'boot_app_updater_loaded': boot_app_updater_loaded,\n"
        "    'boot_bulk_loaded': boot_bulk_loaded,\n"
        "    'boot_bulk_db_exists': boot_bulk_db_exists,\n"
        "    'boot_poster_pool_is_none': boot_poster_pool_is_none,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    res = json.loads(proc.stdout.strip().splitlines()[-1])
    assert res["cm_has_req"] is False
    assert res["kw_has_adapters"] is False
    assert res["eh_eager"] == []
    assert res["bt_top_level"] is True
    assert res["win_import_has_urllib_req"] is False
    assert res["boot_app_updater_loaded"] is False
    assert res["boot_bulk_loaded"] is False
    assert res["boot_bulk_db_exists"] is False
    assert res["boot_poster_pool_is_none"] is True


def test_lazy_exports_caching_and_monkeypatch_compat(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. AST bundle-closure contract: _LAZY_EXPORTS declared on all three modules
    for mod in (cinema_metadata, keyword_watch, eh_mod):
        assert isinstance(mod._LAZY_EXPORTS, dict) and mod._LAZY_EXPORTS
        for export_name in mod._LAZY_EXPORTS:
            assert export_name in dir(mod)

    # 2. cinema_metadata.requests caching into globals() + monkeypatch.setattr(cinema_metadata.requests, ...)
    req_obj = cinema_metadata.requests
    assert cinema_metadata.__dict__.get("requests") is req_obj

    seen_trust_env: list[bool] = []

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, object]:
            return {
                "list": [
                    {
                        "air_date": "2025-01-01",
                        "rating": {"score": 9.1},
                        "images": {"large": "https://img.example.org/p.jpg"},
                        "summary": "测试简介",
                    }
                ]
            }

    class _FakeSess:
        def __init__(self) -> None:
            self.trust_env = True

        def __enter__(self) -> _FakeSess:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def get(self, _url: str, **_kw: object) -> _FakeResp:
            seen_trust_env.append(self.trust_env)
            return _FakeResp()

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(cinema_metadata.requests, "Session", _FakeSess)
    meta = cinema_metadata.fetch_open_cinema_metadata("测试冷启动元数据影片")
    assert meta is not None and meta.rating == "9.1"
    assert seen_trust_env == [False]

    # 3. keyword_watch.search_netdisk_sources lazy export & monkeypatch
    real_search = keyword_watch.search_netdisk_sources
    assert callable(real_search)
    assert keyword_watch.__dict__.get("search_netdisk_sources") is real_search

    stub_hit = NetdiskHit(
        title="测试合集 1080p",
        url="https://pan.quark.cn/s/abcdef123456",
        platform="quark",
        source_id="s1",
        source_name="测试源",
    )
    monkeypatch.setattr(keyword_watch, "search_netdisk_sources", lambda *_a, **_kw: ([stub_hit], []))
    watch = keyword_watch.KeywordWatch(id="w1", keyword="测试合集")
    src = NetdiskSource(id="s1", name="测试源", kind="api", endpoint="https://api.example.org/s", enabled=True)
    updated, new_cnt = keyword_watch.check_keyword_watch(watch, [src])
    assert new_cnt == 1
    assert len(updated.new_hits) == 1

    # 4. engine_host inline archive constants match task_archive
    assert eh_mod.ARCHIVE_DAYS_DEFAULT == task_archive.ARCHIVE_DAYS_DEFAULT == 30
    assert eh_mod.ARCHIVE_KEEP_DEFAULT == task_archive.ARCHIVE_KEEP_DEFAULT == 2000
    assert eh_mod.MAX_SAVED_TASKS == task_archive.MAX_SAVED_TASKS == 2000


def test_engine_host_lazy_bulk_queue_and_window_deferred_hooks(
    qapp: QApplication, tmp_path: Path, _isolated_sandbox: Path
) -> None:
    bulk_db = _isolated_sandbox / "bulk_queue.sqlite3"
    assert not bulk_db.exists()

    host = StudioHost(_make_settings(tmp_path))
    try:
        # No bulk_queue.sqlite3 on disk -> deferred
        assert host._bulk_store is None
        assert host._bulk_dispatcher is None
        assert host.bulk_batches() == []
        assert not bulk_db.exists()

        # First bulk operation lazily creates BulkQueue + BulkDispatcher
        links_txt = tmp_path / "batch_links.txt"
        links_txt.write_text("https://www.youtube.com/watch?v=dQw4w9WgXcQ\n", encoding="utf-8")
        imported = host.import_bulk_files([str(links_txt)])
        assert imported == 1
        assert host._bulk_store is not None
        assert host._bulk_dispatcher is not None
        assert host.bulk_queue is host._bulk_store
        assert host.bulk_dispatcher is host._bulk_dispatcher
        assert bulk_db.exists()
        assert len(host.bulk_batches()) == 1
    finally:
        host.shutdown()
        _flush_qt(qapp)

    # Second boot when bulk_queue.sqlite3 ALREADY exists on disk -> opens eagerly
    host2 = StudioHost(_make_settings(tmp_path))
    try:
        assert host2._bulk_store is not None
        assert host2._bulk_dispatcher is not None
        assert len(host2.bulk_batches()) == 1
    finally:
        host2.shutdown()
        _flush_qt(qapp)

    # Window file:// helper, O(1) keyword_watches fast-exit, deferred drain hook & lazy poster pool
    sample_file = tmp_path / "demo video.mp4"
    sample_file.write_bytes(b"00")
    f_url = win_mod._local_file_to_url(sample_file)
    assert Path(win_mod._file_url_to_local_path(f_url)) == sample_file.resolve()
    assert win_mod._file_url_to_local_path("") == ""
    assert win_mod._file_url_to_local_path("https://example.org/x.mp4") == ""

    app_updater.clear_pre_update_drain_hooks()
    win = win_mod.StudioWindow(_make_settings(tmp_path))
    try:
        if win.page_cinema is not None:
            win.page_cinema._init_load_timer.stop()
            assert win.page_cinema._poster_pool is None
            pool = win.page_cinema._ensure_poster_pool()
            assert pool is not None
            assert win.page_cinema._poster_pool is pool
        assert win._unreg_update_drain is None
        assert win._cached_kw_new == 0

        # Firing the deferred 500ms slot registers the pre-update drain hook once
        win._register_update_drain_hook()
        assert callable(win._unreg_update_drain)
        first_unreg = win._unreg_update_drain
        win._register_update_drain_hook()
        assert win._unreg_update_drain is first_unreg
    finally:
        win.shutdown()
        assert win._unreg_update_drain is None
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


def test_page_cinema_shutdown_safe_when_poster_pool_never_created(
    qapp: QApplication, tmp_path: Path
) -> None:
    host = StudioHost(_make_settings(tmp_path))
    page = pc_mod.CinemaHubPage(host)
    try:
        page._init_load_timer.stop()
        assert page._poster_pool is None
        page.shutdown()
        assert page._poster_pool is None
        assert page._ensure_poster_pool() is None
    finally:
        page.deleteLater()
        host.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. _FloatingScrubPopup 240Hz Geometry Deduplication & DLNA Worker Guard
# ==============================================================================


def test_floating_scrub_popup_240hz_geometry_deduplication(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    popup = _FloatingScrubPopup()
    try:
        fixed_calls: list[QSize] = []
        move_calls: list[QPoint] = []
        orig_set_fixed = popup.setFixedSize
        orig_move = popup.move

        def _spy_fixed(*args: object) -> None:
            sz = args[0] if len(args) == 1 and isinstance(args[0], QSize) else QSize(int(args[0]), int(args[1]))  # type: ignore[arg-type]
            fixed_calls.append(QSize(sz))
            orig_set_fixed(sz)

        def _spy_move(*args: object) -> None:
            pt = args[0] if len(args) == 1 and isinstance(args[0], QPoint) else QPoint(int(args[0]), int(args[1]))  # type: ignore[arg-type]
            move_calls.append(QPoint(pt))
            orig_move(pt)

        monkeypatch.setattr(popup, "setFixedSize", _spy_fixed)
        monkeypatch.setattr(popup, "move", _spy_move)

        p1 = QPoint(240, 260)
        popup.show_at("01:23", p1)
        assert len(fixed_calls) == 1
        assert len(move_calls) == 1

        # 60 repeated 240Hz hover events at identical timestamp & position -> 0 setFixedSize, 0 move!
        for _ in range(60):
            popup.show_at("01:23", p1)
        assert len(fixed_calls) == 1
        assert len(move_calls) == 1

        # Tabular timestamps with identical glyph width at same pos -> 0 setFixedSize, 0 move!
        for sec in range(24, 50):
            popup.show_at(f"01:{sec:02d}", p1)
        assert len(fixed_calls) == 1
        assert len(move_calls) == 1

        # Horizontal scrub to new position with tabular timestamp -> 0 setFixedSize, 1 move!
        p2 = QPoint(280, 260)
        popup.show_at("01:50", p2)
        assert len(fixed_calls) == 1
        assert len(move_calls) == 2

        # Wider chapter string changes pill width -> 1 setFixedSize, 0 move (same p2)!
        popup.show_at("01:23:45 · 第三章", p2)
        assert len(fixed_calls) == 2
        assert len(move_calls) == 2

        # apply_theme clears caches and refreshes size
        popup.apply_theme()
        assert popup._last_pos is None
        fixed_after_theme = len(fixed_calls)
        assert fixed_after_theme == 3

        # hide() clears caches so next show_at re-applies fixed size and position
        popup.hide()
        assert popup._size_cache == {}
        assert popup._last_fixed_size is None
        assert popup._last_pos is None

        popup.show_at("01:23", p1)
        assert len(fixed_calls) == fixed_after_theme + 1
        assert len(move_calls) == 3

        # hideEvent also clears caches
        popup.hideEvent(QHideEvent())
        assert popup._size_cache == {}
        assert popup._last_fixed_size is None
        assert popup._last_pos is None

        # setFont invalidates size cache
        popup.show_at("01:23", p1)
        prev_fixed = len(fixed_calls)
        popup.setFont(mono_font(12.0, bold=True))
        assert popup._size_cache == {}
        assert popup._last_fixed_size is None
        popup.show_at("01:23", p1)
        assert len(fixed_calls) == prev_fixed + 1
    finally:
        popup.shutdown()
        popup.deleteLater()
        _flush_qt(qapp)


def test_cinema_player_dlna_workers_use_connect_worker_done() -> None:
    cp_tree = ast.parse((REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player.py").read_text(encoding="utf-8"))
    found_methods: dict[str, int] = {}
    for node in ast.walk(cp_tree):
        if isinstance(node, ast.FunctionDef) and node.name in {"cast_to_dlna_device", "stop_dlna_cast"}:
            calls = [
                sub
                for sub in ast.walk(node)
                if isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Name)
                and sub.func.id == "_connect_worker_done"
                and len(sub.args) == 3
                and isinstance(sub.args[1], ast.Name)
                and sub.args[1].id == "self"
            ]
            found_methods[node.name] = len(calls)
    assert found_methods == {"cast_to_dlna_device": 1, "stop_dlna_cast": 1}


# ==============================================================================
# 3. v1.10.0 Semver Disambiguation, deliver.ps1 Gate & Full Version Bump Hygiene
# ==============================================================================


def test_v1100_vs_v110_semver_disambiguation_and_residual_190_rejection(tmp_path: Path) -> None:
    # 1. Tuple comparison beats lexicographic string ordering across two-digit minor bumps
    assert cozone.__version__ == "1.10.0"
    assert parse_version_tuple("1.10.0") > parse_version_tuple("1.9.0")
    assert parse_version_tuple("1.10.0") > parse_version_tuple("1.1.0")
    assert parse_version_tuple("1.10.0") > parse_version_tuple("0.84.0")

    # 2. Candidate generation disambiguates 1.10.0 (v1100) from 1.1.0 (v110) while keeping 0.88.0 (v088)
    cands_1100 = release_gate.external_test_doc_candidates("1.10.0")
    assert cands_1100[0] == "v1100-external-test.md"
    assert "v110-external-test.md" not in cands_1100

    cands_110 = release_gate.external_test_doc_candidates("1.1.0")
    assert cands_110[0] == "v110-external-test.md"
    assert "v1100-external-test.md" not in cands_110

    cands_088 = release_gate.external_test_doc_candidates("0.88.0")
    assert "v088-external-test.md" in cands_088

    # 3. Synthetic repo with ONLY v110-external-test.md MUST fail when resolving 1.10.0
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / "docs").mkdir(parents=True)
    (fake_repo / "docs" / "v110-external-test.md").write_text(
        (REPO_ROOT / "docs" / "v110-external-test.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    assert release_gate.resolve_external_test_doc(fake_repo, "1.1.0").name == "v110-external-test.md"
    with pytest.raises(release_gate.ReleaseGateError, match="未找到与版本 v1.10.0 精确匹配的外测说明文档"):
        release_gate.resolve_external_test_doc(fake_repo, "1.10.0")

    # 4. Real repo resolves both 1.1.0 -> v110, 1.9.0 -> v190, and 1.10.0 -> v1100 cleanly
    assert release_gate.resolve_external_test_doc(REPO_ROOT, "1.1.0").name == "v110-external-test.md"
    assert release_gate.resolve_external_test_doc(REPO_ROOT, "1.9.0").name == "v190-external-test.md"
    assert release_gate.resolve_external_test_doc(REPO_ROOT, "1.10.0").name == "v1100-external-test.md"

    # 5. Residual 1.9.0 or v190 strings are strictly rejected for >= 1.10.0
    clean_v1100 = (REPO_ROOT / "docs" / "v1100-external-test.md").read_text(encoding="utf-8")
    release_gate.verify_external_test_doc_content(clean_v1100, "1.10.0")
    for leak in (
        "确认当前显示的版本号为 `1.9.0`",
        "COZONE-Setup-win64-v1.9.0.exe",
        "历史链接 docs/v190-external-test.md",
        "v190",
    ):
        with pytest.raises(release_gate.ReleaseGateError, match="1.9.0|v190"):
            release_gate.verify_external_test_doc_content(clean_v1100 + f"\n{leak}\n", "1.10.0")


def test_deliver_ps1_bom_2part_guard_and_version_hygiene() -> None:
    # 1. deliver.ps1 retains single UTF-8 BOM and strict 0.x.0 two-part slug guard + version content check
    deliver_path = REPO_ROOT / "deliver.ps1"
    deliver_raw = deliver_path.read_bytes()
    assert deliver_raw.startswith(b"\xef\xbb\xbf"), "deliver.ps1 must retain UTF-8 BOM"
    assert not deliver_raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "deliver.ps1 must not double-encode BOM"
    deliver_txt = deliver_raw.decode("utf-8-sig")
    assert "if ([int]$vParts[0] -eq 0 -and [int]$vParts[2] -eq 0)" in deliver_txt
    assert "external test instructions version mismatch" in deliver_txt

    # 2. COZONE.iss retains single UTF-8 BOM + pure LF + CozoneVersion 1.10.0 (CozoneVerSlug == 1100)
    iss_raw = (REPO_ROOT / "tools" / "COZONE.iss").read_bytes()
    assert iss_raw.startswith(b"\xef\xbb\xbf")
    assert not iss_raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf")
    assert b"\r" not in iss_raw
    iss_txt = iss_raw.decode("utf-8-sig")
    assert '#define CozoneVersion "1.10.0"' in iss_txt

    # 3. Full repo doc & privacy gate check for v1.10.0
    repo_res = release_gate.verify_repo_docs(REPO_ROOT, "1.10.0")
    assert repo_res["version"] == "1.10.0"
    assert repo_res["external_test_doc"] == "v1100-external-test.md"
    assert repo_res["broken_links"] == 0
    assert repo_res["forbidden_disclosure_hits"] == 0

    needles = privacy_gate.words()
    for rel in (
        "cozone/__init__.py",
        "cozone/core/cinema_metadata.py",
        "cozone/core/keyword_watch.py",
        "cozone/gui/studio/page_cinema.py",
        "cozone/gui/studio/cinema_player.py",
        "cozone/gui/studio/window.py",
        "cozone/gui/studio/engine_host.py",
        "tools/release_gate.py",
        "docs/v1100-external-test.md",
        "README.md",
        "tests/test_v1100_j03_boot_semver_v1100.py",
    ):
        p = REPO_ROOT / rel
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"Unexpected BOM in {rel}"
        assert b"\r" not in raw, f"CRLF found in {rel}"
        if needles:
            assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + raw, needles), f"PII leak in {rel}"
