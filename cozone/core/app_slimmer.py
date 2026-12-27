"""App Slimmer, Cache Cleaner & Windows NTFS LZX Disk Optimizer for COZONE.

Provides:
- ``StorageReport``: structured logical vs. real on-disk footprint breakdown.
- ``scan_storage_footprint``: scans ephemeral caches (Windows ``%LOCALAPPDATA%\\COZONE``
  or macOS ``~/Library/Caches/COZONE``) + install dir / ``.app`` bundle, using Win32
  ``GetCompressedFileSizeW`` on Windows when available.
- ``compact_sqlite_databases``: checkpoints SQLite WAL journals (``TRUNCATE``) and runs
  non-destructive ``VACUUM`` when unlocked.
- ``purge_ephemeral_caches``: safely clears ephemeral poster / ebook_covers / EPG /
  media_temp / ebook_cache / update_staging caches and checkpoints SQLite WAL files
  (including ``ebook_library.db``; NEVER touches user downloads, offline ebooks,
  library records, cookies, favorites/watchlist, or settings).
- ``compress_install_dir_lzx``: invokes Windows ``compact.exe /c /s /exe:LZX`` with
  ``CREATE_NO_WINDOW`` on Windows NTFS, and cleanly reports ``supported=False`` on macOS.
- ``BundlePruningStats`` / ``measure_bundle_pruning_stats``: tracks the retired UI and
  dead runtime modules pruned from ``COZONE.spec`` PYZ archives and reports source,
  bytecode, compressed PYZ payload savings, and ``COZONE.spec`` sync status.
"""
from __future__ import annotations

import ast
import ctypes
from dataclasses import dataclass
import importlib.util
import marshal
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Callable, Iterable
import zlib

from . import settings as _settings
from .settings import app_dir

_ORIG_APP_DIR = app_dir
_INVALID_FILE_SIZE = 0xFFFFFFFF
_SQLITE_HEADER = b"SQLite format 3\x00"
_SQLITE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
KNOWN_SQLITE_DATABASES: tuple[str, ...] = (
    "library.db",
    "cinema_state.db",
    "music_library.db",
    "comic_state.db",
    "ebook_library.db",
)
# Synchronized with COZONE.spec (v1.3.0 S01 bundle slimming & dead PYZ pruning).
RETIRED_UI_MODULES: tuple[str, ...] = (
    "cozone.gui.main_window",
    "cozone.gui.mw_bulk",
    "cozone.gui.mw_collections",
    "cozone.gui.mw_dialogs",
    "cozone.gui.mw_layout",
    "cozone.gui.mw_media",
    "cozone.gui.mw_safety",
    "cozone.gui.mw_selfcheck",
    "cozone.gui.mw_subscriptions",
    "cozone.gui.mw_tasks",
    "cozone.gui.mw_tray",
    "cozone.gui.bulk_dialog",
    "cozone.gui.facets",
    "cozone.gui.input_details",
    "cozone.gui.input_experience",
    "cozone.gui.maintenance_dialog",
    "cozone.gui.notice_bar",
    "cozone.gui.notice_details",
    "cozone.gui.queue_control_controller",
    "cozone.gui.receipt_details",
    "cozone.gui.status_strip",
    "cozone.gui.subscription_update_controller",
    "cozone.gui.subscription_update_dialog",
    "cozone.gui.subscriptions_dialog",
    "cozone.gui.workspace_shell",
    "cozone.gui.capture_guide",
    "cozone.gui.input_controller",
)
DEAD_RUNTIME_MODULES: tuple[str, ...] = (
    "cozone.core.shuge_provider",
    "cozone.core.run_summary",
    "cozone.core.subscription_updates",
    "cozone.core.onboarding",
    "cozone.core.podcast_rss",
    "cozone.core.site_session_base",
    "cozone.engines.secp256k1",
    "cozone.db_module",
    "cozone.gui.media_capabilities_dialog",
    "cozone.gui.cookie_dialog",
    "cozone.gui.collection_table_model",
    "cozone.gui.mw_input",
)
DEV_TOOL_EXCLUDES: tuple[str, ...] = (
    "PyInstaller",
    "pefile",
    "packaging",
    "altgraph",
    "win32ctypes",
    "ordlookup",
    "yt_dlp.__pyinstaller",
    "yt_dlp.__main__",
    "gallery_dl.update",
    "gallery_dl.__main__",
)
PRUNED_BUNDLE_MODULES: tuple[str, ...] = (*RETIRED_UI_MODULES, *DEAD_RUNTIME_MODULES)
# Synchronized with COZONE.spec & COZONE-macos.spec (v1.5.0 E22 protected live runtime modules).
PROTECTED_LIVE_RUNTIME_MODULES: tuple[str, ...] = (
    "cozone.core.public_pooled_http",
    "cozone.gui.studio.video_viewport",
)
KEPT_QT_TRANSLATIONS: tuple[str, ...] = ("qtbase_zh_cn.qm",)
_SPEC_PRUNING_KEYS: tuple[str, ...] = (
    "RETIRED_UI_MODULES",
    "DEAD_RUNTIME_MODULES",
    "DEV_TOOL_EXCLUDES",
    "PROTECTED_LIVE_RUNTIME_MODULES",
    "KEEP_QM",
)
_NAMED_CACHE_ENTRIES = frozenset(
    {
        "live-logos",
        "cinema_posters",
        "thumbs",
        "poster_cache",
        "ebook_covers",
        "live-epg-cache.json",
        "epg_cache",
        "media_temp",
        "probe_tmp",
        "ebook_cache",
        "QtWebEngine",
        "WebKit",
        "com.cozone.app",
        "webengine_cache",
        "app_update",
    }
)

_GET_COMPRESSED_FILE_SIZE_W = None
if sys.platform == "win32":
    try:
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _fn = _k32.GetCompressedFileSizeW
        _fn.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
        _fn.restype = ctypes.c_uint32
        _GET_COMPRESSED_FILE_SIZE_W = _fn
    except Exception:
        _GET_COMPRESSED_FILE_SIZE_W = None


@dataclass
class StorageReport:
    poster_cache_bytes: int = 0
    epg_cache_bytes: int = 0
    media_temp_bytes: int = 0
    webengine_cache_bytes: int = 0
    update_staging_bytes: int = 0
    install_logical_bytes: int = 0
    install_disk_bytes: int = 0
    install_dir: str = ""

    @property
    def ephemeral_total_bytes(self) -> int:
        return (
            self.poster_cache_bytes
            + self.epg_cache_bytes
            + self.media_temp_bytes
            + self.update_staging_bytes
        )

    @property
    def install_saved_bytes(self) -> int:
        return max(0, self.install_logical_bytes - self.install_disk_bytes)


@dataclass(frozen=True)
class BundlePruningStats:
    """Summary of retired UI and dead runtime modules pruned from frozen PYZ bundles."""

    retired_ui_count: int
    dead_runtime_count: int
    dev_tool_exclude_count: int
    total_pruned_modules: int
    existing_module_count: int
    missing_modules: tuple[str, ...]
    source_bytes: int
    bytecode_bytes: int
    pyz_bytes: int
    kept_qm_files: tuple[str, ...] = KEPT_QT_TRANSLATIONS
    retired_ui_modules: tuple[str, ...] = ()
    dead_runtime_modules: tuple[str, ...] = ()
    spec_synced: bool | None = None
    protected_live_modules: tuple[str, ...] = PROTECTED_LIVE_RUNTIME_MODULES
    protected_live_conflicts: tuple[str, ...] = ()

    @property
    def source_kb(self) -> float:
        return round(self.source_bytes / 1024.0, 2)

    @property
    def bytecode_kb(self) -> float:
        return round(self.bytecode_bytes / 1024.0, 2)

    @property
    def pyz_kb(self) -> float:
        return round(self.pyz_bytes / 1024.0, 2)

    def to_dict(self) -> dict[str, object]:
        return {
            "retired_ui_count": self.retired_ui_count,
            "dead_runtime_count": self.dead_runtime_count,
            "dev_tool_exclude_count": self.dev_tool_exclude_count,
            "total_pruned_modules": self.total_pruned_modules,
            "existing_module_count": self.existing_module_count,
            "missing_modules": list(self.missing_modules),
            "source_bytes": self.source_bytes,
            "bytecode_bytes": self.bytecode_bytes,
            "pyz_bytes": self.pyz_bytes,
            "source_kb": self.source_kb,
            "bytecode_kb": self.bytecode_kb,
            "pyz_kb": self.pyz_kb,
            "kept_qm_files": list(self.kept_qm_files),
            "spec_synced": self.spec_synced,
            "protected_live_count": len(self.protected_live_modules),
            "protected_live_modules": list(self.protected_live_modules),
            "protected_live_conflicts": list(self.protected_live_conflicts),
        }


def is_protected_live_module(
    module_name: str,
    *,
    protected: tuple[str, ...] = PROTECTED_LIVE_RUNTIME_MODULES,
) -> bool:
    """Return True if ``module_name`` is a protected live runtime module or submodule thereof."""
    name = str(module_name or "").strip()
    if not name:
        return False
    return any(name == mod or name.startswith(mod + ".") for mod in protected)


def find_protected_module_conflicts(
    excluded_modules: Iterable[str],
    *,
    protected: tuple[str, ...] = PROTECTED_LIVE_RUNTIME_MODULES,
) -> tuple[str, ...]:
    """Return protected live runtime modules that collide with any entry in ``excluded_modules``."""
    excluded = tuple(str(item).strip() for item in excluded_modules if str(item).strip())
    conflicts: list[str] = []
    for mod in protected:
        if any(mod == old or mod.startswith(old + ".") or old.startswith(mod + ".") for old in excluded):
            conflicts.append(mod)
    return tuple(dict.fromkeys(conflicts))


def filter_prunable_modules(
    candidate_modules: Iterable[str],
    *,
    protected: tuple[str, ...] = PROTECTED_LIVE_RUNTIME_MODULES,
) -> tuple[str, ...]:
    """Remove protected live runtime modules (and ancestors covering them) from pruning candidates."""
    kept: list[str] = []
    for raw in candidate_modules:
        mod = str(raw or "").strip()
        if not mod:
            continue
        if any(mod == live or mod.startswith(live + ".") or live.startswith(mod + ".") for live in protected):
            continue
        kept.append(mod)
    return tuple(dict.fromkeys(kept))


def probe_protected_live_module_specs() -> dict[str, bool]:
    """Check whether protected v1.5.0 live modules have import specs without executing them.

    Uses ``importlib.util.find_spec`` on each protected runtime module so AST/dynamic
    reachability analyzers recognize them deterministically without triggering top-level
    imports at ``app_slimmer`` load time.
    """
    def _has_spec(finder_call: Callable[[], object | None]) -> bool:
        try:
            return finder_call() is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            return False

    return {
        "cozone.core.public_pooled_http": _has_spec(
            lambda: importlib.util.find_spec("cozone.core.public_pooled_http")
        ),
        "cozone.gui.studio.video_viewport": _has_spec(
            lambda: importlib.util.find_spec("cozone.gui.studio.video_viewport")
        ),
    }


def verify_spec_bundle_protection(
    spec_path: Path | None = None,
    *,
    macos_spec_path: Path | None = None,
) -> dict[str, object]:
    """Verify Windows (and optionally macOS) spec pruning & protected live module contracts via AST."""
    win_spec = Path(spec_path) if spec_path is not None else (Path(__file__).resolve().parents[2] / "COZONE.spec")
    win_lists = load_spec_pruning_lists(win_spec) if win_spec.is_file() else {}
    win_excluded = (
        *win_lists.get("RETIRED_UI_MODULES", ()),
        *win_lists.get("DEAD_RUNTIME_MODULES", ()),
        *win_lists.get("DEV_TOOL_EXCLUDES", ()),
    )
    win_conflicts = find_protected_module_conflicts(win_excluded, protected=PROTECTED_LIVE_RUNTIME_MODULES)
    win_synced = (
        win_spec.is_file()
        and win_lists.get("RETIRED_UI_MODULES") == RETIRED_UI_MODULES
        and win_lists.get("DEAD_RUNTIME_MODULES") == DEAD_RUNTIME_MODULES
        and win_lists.get("DEV_TOOL_EXCLUDES") == DEV_TOOL_EXCLUDES
        and win_lists.get("PROTECTED_LIVE_RUNTIME_MODULES") == PROTECTED_LIVE_RUNTIME_MODULES
        and win_lists.get("KEEP_QM") == KEPT_QT_TRANSLATIONS
        and not win_conflicts
    )

    candidate_macos: Path | None
    if macos_spec_path is not None:
        candidate_macos = Path(macos_spec_path)
    else:
        sibling = win_spec.with_name("COZONE-macos.spec")
        candidate_macos = sibling if sibling.is_file() and sibling != win_spec else None

    macos_synced: bool | None = None
    cross_spec_synced: bool | None = None
    macos_conflicts: tuple[str, ...] = ()
    if candidate_macos is not None:
        mac_lists = load_spec_pruning_lists(candidate_macos) if candidate_macos.is_file() else {}
        mac_excluded = (
            *mac_lists.get("RETIRED_UI_MODULES", ()),
            *mac_lists.get("DEAD_RUNTIME_MODULES", ()),
            *mac_lists.get("DEV_TOOL_EXCLUDES", ()),
        )
        macos_conflicts = find_protected_module_conflicts(mac_excluded, protected=PROTECTED_LIVE_RUNTIME_MODULES)
        macos_synced = (
            candidate_macos.is_file()
            and mac_lists.get("RETIRED_UI_MODULES") == RETIRED_UI_MODULES
            and mac_lists.get("DEAD_RUNTIME_MODULES") == DEAD_RUNTIME_MODULES
            and mac_lists.get("DEV_TOOL_EXCLUDES") == DEV_TOOL_EXCLUDES
            and mac_lists.get("PROTECTED_LIVE_RUNTIME_MODULES") == PROTECTED_LIVE_RUNTIME_MODULES
            and mac_lists.get("KEEP_QM") == KEPT_QT_TRANSLATIONS
            and not macos_conflicts
        )
        cross_spec_synced = (
            win_spec.is_file()
            and candidate_macos.is_file()
            and all(win_lists.get(key) == mac_lists.get(key) for key in _SPEC_PRUNING_KEYS)
        )

    all_conflicts = tuple(dict.fromkeys((*win_conflicts, *macos_conflicts)))
    ok = bool(
        win_synced
        and (macos_synced is not False)
        and (cross_spec_synced is not False)
        and not all_conflicts
    )
    return {
        "ok": ok,
        "windows_synced": win_synced,
        "macos_synced": macos_synced,
        "cross_spec_synced": cross_spec_synced,
        "protected_live_modules": PROTECTED_LIVE_RUNTIME_MODULES,
        "conflicts": all_conflicts,
        "retired_ui_count": len(RETIRED_UI_MODULES),
        "dead_runtime_count": len(DEAD_RUNTIME_MODULES),
        "dev_tool_exclude_count": len(DEV_TOOL_EXCLUDES),
        "total_pruned_modules": len(PRUNED_BUNDLE_MODULES),
    }


def _module_source_path(root: Path, dotted: str) -> Path | None:
    parts = [p for p in dotted.split(".") if p]
    if not parts:
        return None
    mod_file = root.joinpath(*parts).with_suffix(".py")
    if mod_file.is_file():
        return mod_file
    pkg_init = root.joinpath(*parts, "__init__.py")
    if pkg_init.is_file():
        return pkg_init
    return None


def load_spec_pruning_lists(spec_path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """Parse bundle pruning tuple literals from ``COZONE.spec`` via AST without executing it."""
    path = Path(spec_path) if spec_path is not None else (Path(__file__).resolve().parents[2] / "COZONE.spec")
    if not path.is_file():
        return {}
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError):
        return {}
    found: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name) and t.id in _SPEC_PRUNING_KEYS]
        if not names:
            continue
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            continue
        if isinstance(value, tuple) and all(isinstance(item, str) for item in value):
            for name in names:
                found[name] = value
    return found


def measure_bundle_pruning_stats(
    repo_root: Path | None = None,
    *,
    spec_path: Path | None = None,
    optimize: int = 2,
) -> BundlePruningStats:
    """Measure source, optimized bytecode, and compressed PYZ payload savings for pruned modules."""
    if repo_root is not None:
        root = Path(repo_root)
    elif getattr(sys, "frozen", False):
        root = _resolve_install_dir()
    else:
        root = Path(__file__).resolve().parents[2]

    candidate_spec = Path(spec_path) if spec_path is not None else (root / "COZONE.spec")
    spec_synced: bool | None = None
    protected_conflicts = find_protected_module_conflicts(
        (*RETIRED_UI_MODULES, *DEAD_RUNTIME_MODULES, *DEV_TOOL_EXCLUDES),
        protected=PROTECTED_LIVE_RUNTIME_MODULES,
    )
    if candidate_spec.is_file():
        spec_lists = load_spec_pruning_lists(candidate_spec)
        spec_excluded = (
            *spec_lists.get("RETIRED_UI_MODULES", ()),
            *spec_lists.get("DEAD_RUNTIME_MODULES", ()),
            *spec_lists.get("DEV_TOOL_EXCLUDES", ()),
        )
        spec_conflicts = find_protected_module_conflicts(
            spec_excluded,
            protected=PROTECTED_LIVE_RUNTIME_MODULES,
        )
        protected_conflicts = tuple(dict.fromkeys((*protected_conflicts, *spec_conflicts)))
        spec_synced = (
            spec_lists.get("RETIRED_UI_MODULES") == RETIRED_UI_MODULES
            and spec_lists.get("DEAD_RUNTIME_MODULES") == DEAD_RUNTIME_MODULES
            and spec_lists.get("DEV_TOOL_EXCLUDES") == DEV_TOOL_EXCLUDES
            and spec_lists.get("PROTECTED_LIVE_RUNTIME_MODULES") == PROTECTED_LIVE_RUNTIME_MODULES
            and not protected_conflicts
            and spec_lists.get("KEEP_QM") == KEPT_QT_TRANSLATIONS
        )

    pruned_unique = tuple(dict.fromkeys((*RETIRED_UI_MODULES, *DEAD_RUNTIME_MODULES)))
    existing_count = 0
    missing: list[str] = []
    source_bytes = 0
    bytecode_bytes = 0
    pyz_bytes = 0
    opt_level = max(0, min(2, int(optimize)))

    for mod in pruned_unique:
        src_path = _module_source_path(root, mod)
        if src_path is None:
            missing.append(mod)
            continue
        try:
            raw_bytes = src_path.read_bytes()
            text = raw_bytes.decode("utf-8-sig")
            code = compile(text, mod.replace(".", "/") + ".py", "exec", optimize=opt_level)
            pyc_blob = marshal.dumps(code)
            pyz_blob = zlib.compress(pyc_blob, 6)
        except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
            missing.append(mod)
            continue
        existing_count += 1
        source_bytes += len(raw_bytes)
        bytecode_bytes += len(pyc_blob)
        pyz_bytes += len(pyz_blob)

    return BundlePruningStats(
        retired_ui_count=len(RETIRED_UI_MODULES),
        dead_runtime_count=len(DEAD_RUNTIME_MODULES),
        dev_tool_exclude_count=len(DEV_TOOL_EXCLUDES),
        total_pruned_modules=len(pruned_unique),
        existing_module_count=existing_count,
        missing_modules=tuple(missing),
        source_bytes=source_bytes,
        bytecode_bytes=bytecode_bytes,
        pyz_bytes=pyz_bytes,
        kept_qm_files=KEPT_QT_TRANSLATIONS,
        retired_ui_modules=RETIRED_UI_MODULES,
        dead_runtime_modules=DEAD_RUNTIME_MODULES,
        spec_synced=spec_synced,
        protected_live_modules=PROTECTED_LIVE_RUNTIME_MODULES,
        protected_live_conflicts=protected_conflicts,
    )


def _current_app_dir() -> Path:
    if app_dir is not _ORIG_APP_DIR:
        return app_dir()
    return _settings.app_dir()


def _local_appdata_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA", "").strip()
    if base:
        return Path(base)
    if sys.platform == "darwin":
        return _settings._user_home() / "Library" / "Caches"
    return Path.home() / "AppData" / "Local"


def _cache_root_dir() -> Path:
    """Return COZONE's per-user cache directory (honoring ``LOCALAPPDATA`` first)."""
    return _settings.cache_dir()


def _resolve_install_dir(install_dir: Path | None = None) -> Path:
    if install_dir is not None:
        return Path(install_dir)
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable)
        try:
            exe = exe.resolve()
        except OSError:
            pass
        if sys.platform == "darwin":
            for parent in exe.parents:
                if parent.name.lower().endswith(".app"):
                    return parent
        return exe.parent
    return Path(__file__).resolve().parents[2]


def get_compressed_file_size(path: Path) -> int:
    """Return actual on-disk bytes using Win32 GetCompressedFileSizeW on Windows, falling back to st_size."""
    try:
        st = path.stat()
        st_size = int(st.st_size)
    except OSError:
        return 0
    if sys.platform != "win32" or _GET_COMPRESSED_FILE_SIZE_W is None:
        return st_size
    try:
        high = ctypes.c_uint32(0)
        ctypes.set_last_error(0)
        low = int(_GET_COMPRESSED_FILE_SIZE_W(str(path), ctypes.byref(high)))
        if low == _INVALID_FILE_SIZE:
            err = ctypes.get_last_error()
            if err != 0:
                return st_size
        return (int(high.value) << 32) | low
    except Exception:
        return st_size


def _path_logical_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return int(path.stat().st_size)
        except OSError:
            return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += int((Path(dirpath) / fn).stat().st_size)
            except OSError:
                continue
    return total


def _tree_logical_and_disk_bytes(root: Path, *, skip_git: bool = False) -> tuple[int, int]:
    if not root.exists():
        return 0, 0
    if root.is_file():
        try:
            logical = int(root.stat().st_size)
        except OSError:
            return 0, 0
        return logical, get_compressed_file_size(root)
    logical_total = 0
    disk_total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        if skip_git and ".git" in dirnames:
            dirnames.remove(".git")
        for fn in filenames:
            fp = Path(dirpath) / fn
            try:
                logical_total += int(fp.stat().st_size)
                disk_total += get_compressed_file_size(fp)
            except OSError:
                continue
    return logical_total, disk_total


def _dedup_paths(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for p in paths:
        key = os.path.normcase(os.path.abspath(str(p))) if os.name == "nt" and sys.platform != "darwin" else str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _ephemeral_targets() -> dict[str, list[Path]]:
    """Return strictly ephemeral cache paths (never downloads, library, cookies, favorites, or settings)."""
    app = _current_app_dir()
    croot = _cache_root_dir()
    local_env = os.environ.get("LOCALAPPDATA", "").strip()
    staging = (
        (Path(local_env) / "Temp" / "og" / "app_update")
        if local_env
        else (Path(tempfile.gettempdir()) / "og" / "app_update")
    )

    poster_paths = [
        app / "cinema_posters",
        app / "thumbs",
        app / "poster_cache",
        croot / "live-logos",
        croot / "ebook_covers",
    ]
    epg_paths = [
        croot / "live-epg-cache.json",
        croot / "epg_cache",
        app / "cinema_resolve_cache.json",
    ]
    media_paths = [
        app / "media_temp",
        app / "probe_tmp",
        croot / "media_temp",
        croot / "probe_tmp",
        croot / "ebook_cache",
    ]
    webengine_paths = [
        croot / "QtWebEngine",
        app / "webengine_cache",
    ]
    staging_paths = [staging]

    if sys.platform == "darwin":
        poster_paths.extend([croot / "cinema_posters", croot / "thumbs", croot / "poster_cache"])
        webengine_paths.extend([croot / "WebKit", croot / "com.cozone.app"])
        staging_paths.append(croot / "app_update")
        if not local_env and croot.is_dir():
            try:
                for entry in sorted(croot.iterdir()):
                    if entry.name not in _NAMED_CACHE_ENTRIES:
                        media_paths.append(entry)
            except OSError:
                pass

    return {
        "poster_cache": _dedup_paths(poster_paths),
        "epg_cache": _dedup_paths(epg_paths),
        "media_temp": _dedup_paths(media_paths),
        "webengine_cache": _dedup_paths(webengine_paths),
        "update_staging": _dedup_paths(staging_paths),
    }


def scan_storage_footprint(install_dir: Path | None = None) -> StorageReport:
    """Scan ephemeral caches and installation directory logical vs. real on-disk footprint."""
    targets = _ephemeral_targets()
    poster_bytes = sum(_path_logical_bytes(p) for p in targets["poster_cache"])
    epg_bytes = sum(_path_logical_bytes(p) for p in targets["epg_cache"])
    media_temp_bytes = sum(_path_logical_bytes(p) for p in targets["media_temp"])
    webengine_bytes = sum(_path_logical_bytes(p) for p in targets["webengine_cache"])
    staging_bytes = sum(_path_logical_bytes(p) for p in targets["update_staging"])

    resolved_dir = _resolve_install_dir(install_dir)
    skip_git = install_dir is None and not getattr(sys, "frozen", False)
    logical_bytes, disk_bytes = _tree_logical_and_disk_bytes(resolved_dir, skip_git=skip_git)

    return StorageReport(
        poster_cache_bytes=poster_bytes,
        epg_cache_bytes=epg_bytes,
        media_temp_bytes=media_temp_bytes,
        webengine_cache_bytes=webengine_bytes,
        update_staging_bytes=staging_bytes,
        install_logical_bytes=logical_bytes,
        install_disk_bytes=disk_bytes,
        install_dir=str(resolved_dir),
    )


def _sqlite_family_bytes(db_path: Path) -> int:
    total = 0
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        try:
            if candidate.is_file():
                total += int(candidate.stat().st_size)
        except OSError:
            continue
    return total


def _is_valid_sqlite_file(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        if path.stat().st_size < len(_SQLITE_HEADER):
            return False
        with path.open("rb") as fh:
            return fh.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False


def compact_sqlite_databases(db_dir: Path | None = None, *, vacuum: bool = True) -> dict:
    """Checkpoint SQLite WAL files (``TRUNCATE``) and run ``VACUUM`` when unlocked.

    Never deletes or alters table rows; busy/locked databases are skipped gracefully.
    """
    root = Path(db_dir) if db_dir is not None else _current_app_dir()
    databases: dict[str, int] = {}
    errors: list[str] = []
    processed = 0
    total_reclaimed = 0

    if not root.is_dir():
        return {
            "databases": databases,
            "processed": 0,
            "reclaimed_bytes": 0,
            "errors": errors,
        }

    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        return {
            "databases": databases,
            "processed": 0,
            "reclaimed_bytes": 0,
            "errors": [f"{root}: {exc}"],
        }

    seen_names = {e.name.lower() for e in entries}
    for db_name in KNOWN_SQLITE_DATABASES:
        if db_name.lower() not in seen_names:
            cand = root / db_name
            if cand.is_file():
                entries.append(cand)
                seen_names.add(db_name.lower())

    for fp in entries:
        if fp.suffix.lower() not in _SQLITE_SUFFIXES:
            continue
        low_name = fp.name.lower()
        if (
            "-damaged-" in low_name
            or "-backup-" in low_name
            or "-corrupt-" in low_name
            or ".corrupt-" in low_name
            or low_name.endswith(".restoring")
        ):
            continue
        if not _is_valid_sqlite_file(fp):
            continue

        before_bytes = _sqlite_family_bytes(fp)
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(fp), timeout=0.5, isolation_level=None)
            conn.execute("PRAGMA busy_timeout = 500;")
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.Error:
                pass
            if vacuum:
                try:
                    conn.execute("VACUUM;")
                except sqlite3.Error:
                    pass
            processed += 1
        except sqlite3.Error as exc:
            errors.append(f"{fp.name}: {exc}")
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

        after_bytes = _sqlite_family_bytes(fp)
        reclaimed = max(0, before_bytes - after_bytes)
        databases[fp.name] = reclaimed
        total_reclaimed += reclaimed

    return {
        "databases": databases,
        "processed": processed,
        "reclaimed_bytes": total_reclaimed,
        "errors": errors,
    }


def _purge_path(path: Path, *, now: float, max_age_sec: float, errors: list[str]) -> tuple[int, int]:
    """Remove ephemeral files under ``path``. Returns ``(freed_bytes, removed_files)``."""
    if not path.exists():
        return 0, 0
    freed = 0
    removed = 0
    if path.is_file():
        try:
            st = path.stat()
            if max_age_sec > 0.0 and (now - st.st_mtime) < max_age_sec:
                return 0, 0
            path.unlink()
            return int(st.st_size), 1
        except OSError as exc:
            errors.append(f"{path}: {exc}")
            return 0, 0

    for dirpath, dirnames, filenames in os.walk(path, topdown=False):
        for fn in filenames:
            fp = Path(dirpath) / fn
            try:
                st = fp.stat()
                if max_age_sec > 0.0 and (now - st.st_mtime) < max_age_sec:
                    continue
                fp.unlink()
                freed += int(st.st_size)
                removed += 1
            except OSError as exc:
                errors.append(f"{fp}: {exc}")
        for dn in dirnames:
            dp = Path(dirpath) / dn
            try:
                if not any(dp.iterdir()):
                    dp.rmdir()
            except OSError:
                pass
    return freed, removed


def purge_ephemeral_caches(max_age_sec: float = 0.0, *, compact_sqlite: bool = True) -> dict:
    """Clear ephemeral poster / EPG / media_temp / update_staging caches cleanly.

    Also checkpoints SQLite WAL journals when ``compact_sqlite=True``.
    NEVER deletes user downloads, library records, cookies, favorites/watchlist, or settings.
    """
    targets = _ephemeral_targets()
    now = time.time()
    errors: list[str] = []
    category_freed: dict[str, int] = {}
    total_freed = 0
    total_removed = 0

    for key in ("poster_cache", "epg_cache", "media_temp", "update_staging"):
        cat_freed = 0
        for target in targets[key]:
            f_bytes, f_count = _purge_path(target, now=now, max_age_sec=max(0.0, float(max_age_sec)), errors=errors)
            cat_freed += f_bytes
            total_freed += f_bytes
            total_removed += f_count
        category_freed[key] = cat_freed

    sqlite_reclaimed = 0
    sqlite_dbs: dict[str, int] = {}
    if compact_sqlite and max_age_sec <= 0.0:
        sqlite_res = compact_sqlite_databases(vacuum=True)
        sqlite_reclaimed = int(sqlite_res.get("reclaimed_bytes") or 0)
        sqlite_dbs = dict(sqlite_res.get("databases") or {})
        category_freed["sqlite_wal"] = sqlite_reclaimed
        total_freed += sqlite_reclaimed

    return {
        "freed_bytes": total_freed,
        "freed_mb": round(total_freed / (1024 * 1024), 2),
        "removed_files": total_removed,
        "categories": category_freed,
        "sqlite_reclaimed_bytes": sqlite_reclaimed,
        "sqlite_databases": sqlite_dbs,
        "errors": errors,
    }


def _emit_progress(progress_cb: Callable | None, pct: int, message: str) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(pct, message)
    except TypeError:
        try:
            progress_cb(message)
        except Exception:
            pass
    except Exception:
        pass


def _find_compact_exe() -> str:
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(sys_root) / "System32" / "compact.exe"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("compact.exe") or "compact.exe"


def compress_install_dir_lzx(target_dir: Path, progress_cb: Callable | None = None) -> dict:
    """Losslessly compress ``target_dir`` with Windows NTFS LZX (``compact.exe /c /s /exe:LZX``).

    On macOS / non-Windows platforms, cleanly reports ``supported=False`` with a clear Chinese note.
    """
    target = Path(target_dir)
    if sys.platform == "win32":
        target = target.resolve()

    if sys.platform != "win32":
        before_logical, before_disk = _tree_logical_and_disk_bytes(target) if target.exists() else (0, 0)
        return {
            "ok": False,
            "supported": False,
            "target_dir": str(target),
            "returncode": -1,
            "before_logical_bytes": before_logical,
            "before_disk_bytes": before_disk,
            "after_logical_bytes": before_logical,
            "after_disk_bytes": before_disk,
            "saved_bytes": 0,
            "before_disk_mb": round(before_disk / (1024 * 1024), 2),
            "after_disk_mb": round(before_disk / (1024 * 1024), 2),
            "saved_mb": 0.0,
            "note": "LZX 压缩（compact.exe）仅支持 Windows NTFS 文件系统，macOS 无需执行此操作",
        }

    if not target.is_dir():
        return {
            "ok": False,
            "supported": True,
            "target_dir": str(target),
            "returncode": -1,
            "before_logical_bytes": 0,
            "before_disk_bytes": 0,
            "after_logical_bytes": 0,
            "after_disk_bytes": 0,
            "saved_bytes": 0,
            "before_disk_mb": 0.0,
            "after_disk_mb": 0.0,
            "saved_mb": 0.0,
            "note": f"目录不存在：{target}",
        }

    _emit_progress(progress_cb, 10, "正在统计压缩前磁盘占用…")
    before_logical, before_disk = _tree_logical_and_disk_bytes(target)

    _emit_progress(progress_cb, 35, "正在执行 Windows NTFS LZX 无损压缩…")
    compact_exe = _find_compact_exe()
    cmd = [compact_exe, "/c", "/s", "/i", "/exe:LZX"]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(target),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=600,
            creationflags=creationflags,
        )
        rc = int(proc.returncode)
        note = "" if rc == 0 else (proc.stderr.strip() or proc.stdout.strip() or f"compact.exe 退出码 {rc}")
    except Exception as exc:
        return {
            "ok": False,
            "supported": True,
            "target_dir": str(target),
            "returncode": -1,
            "before_logical_bytes": before_logical,
            "before_disk_bytes": before_disk,
            "after_logical_bytes": before_logical,
            "after_disk_bytes": before_disk,
            "saved_bytes": 0,
            "before_disk_mb": round(before_disk / (1024 * 1024), 2),
            "after_disk_mb": round(before_disk / (1024 * 1024), 2),
            "saved_mb": 0.0,
            "note": f"执行 compact.exe 失败：{exc}",
        }

    _emit_progress(progress_cb, 90, "正在复核压缩后实际磁盘占用…")
    after_logical, after_disk = _tree_logical_and_disk_bytes(target)
    saved_bytes = max(0, before_disk - after_disk)
    _emit_progress(progress_cb, 100, "LZX 无损压缩完成")

    return {
        "ok": rc == 0,
        "supported": True,
        "target_dir": str(target),
        "returncode": rc,
        "before_logical_bytes": before_logical,
        "before_disk_bytes": before_disk,
        "after_logical_bytes": after_logical,
        "after_disk_bytes": after_disk,
        "saved_bytes": saved_bytes,
        "before_disk_mb": round(before_disk / (1024 * 1024), 2),
        "after_disk_mb": round(after_disk / (1024 * 1024), 2),
        "saved_mb": round(saved_bytes / (1024 * 1024), 2),
        "note": note,
    }
