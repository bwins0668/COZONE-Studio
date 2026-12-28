"""Subscriptions Studio page: unified feed, unseen '新 N' links, atomic import/export, and drawer override editor."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import errno
import importlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import TYPE_CHECKING, Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import weakref

from PySide6.QtCore import QObject, QTimer, Qt, SIGNAL, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...core import durable, platforms as PF, settings as _settings
from ...core.router import extract_urls
from ...core.settings import QUALITY_HEIGHTS, quality_label
from ...core.subscriptions import (
    export_text,
    interval_text,
    kind_label,
    sub_key,
    subscribe_problem,
    subscription_route,
    subscription_url,
)
from ..qthreads import FnWorker, disconnect_all, release
from .motion import AnimatedProgressTracker, FadeSlideStack, ShimmerSkeleton, animate_variant
from .qt_utils import wcag_contrast, wcag_ensure_contrast, wcag_rel_luminance
from .theme import (
    ensure_wcag_contrast as _theme_ensure_wcag_contrast,
    relative_luminance as _theme_relative_luminance,
    studio_theme,
    wcag_contrast_ratio as _theme_wcag_contrast_ratio,
)
from .widgets import (
    EmptyState,
    KpiMetricCard,
    PillSegment,
    PlatformAvatar,
    StatusBadge,
    StudioCard,
    StudioPageHeader,
    _bind_theme_changed,
    studio_confirm,
)

if TYPE_CHECKING:
    from ...core.keyword_watch import (
        KeywordWatch,
        KeywordWatchStore,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "KeywordWatch": ("...core.keyword_watch", "KeywordWatch"),
    "KeywordWatchStore": ("...core.keyword_watch", "KeywordWatchStore"),
    "check_keyword_watch": ("...core.keyword_watch", "check_keyword_watch"),
    "validate_watch_patterns": ("...core.keyword_watch", "validate_watch_patterns"),
    "NetdiskHit": ("...core.netdisk_search_models", "NetdiskHit"),
    "NetdiskSourceStore": ("...core.netdisk_search_store", "NetdiskSourceStore"),
}


def __getattr__(name: str) -> Any:
    g = globals()
    if name in g:
        return g[name]
    spec = _LAZY_EXPORTS.get(name)
    if spec is not None:
        mod_name, attr_name = spec
        mod = importlib.import_module(mod_name, __package__)
        return getattr(mod, attr_name) if attr_name else mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))

try:
    from .section_kit import is_qt_valid as _is_qt_valid
except ImportError:
    from .library_model import _is_qt_valid as _is_qt_valid

try:
    from ...core.durable import (
        file_identity as _file_identity,
        unlink_if_owned as _unlink_if_owned,
    )
except ImportError:
    try:
        from ...core.durable import (
            _file_identity as _file_identity,
            _unlink_if_owned as _unlink_if_owned,
        )
    except ImportError:  # pragma: no cover - safe fallback
        def _file_identity(path: Path | str, *, follow_symlinks: bool = True) -> tuple[int, int] | None:
            try:
                st = os.stat(path, follow_symlinks=follow_symlinks)
            except OSError:
                return None
            return (st.st_dev, st.st_ino) if st.st_ino else None

        def _unlink_if_owned(path: Path, expected_ident: tuple[int, int] | None) -> None:
            try:
                st = os.stat(path, follow_symlinks=False)
            except OSError:
                return
            if expected_ident is not None and st.st_ino and (st.st_dev, st.st_ino) != expected_ident:
                return
            try:
                os.unlink(path)
            except OSError:
                pass

IMPORT_MAX_BYTES = 2 * 1024 * 1024
_REFRESH_STATE_FILENAME = "subscription_refresh_state.json"
_TRACKING_QUERY_KEYS = frozenset({
    "spm_id_from",
    "vd_source",
    "fbclid",
    "igshid",
    "si",
    "s",
    "t",
    "feature",
    "from",
    "share_source",
    "share_medium",
    "share_plat",
    "share_tag",
    "share_session_id",
    "bbid",
    "ts",
    "ref",
    "ref_src",
    "ref_url",
})


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = str(hex_color or "").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        return (0, 0, 0)
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except ValueError:
        return (0, 0, 0)


def _rel_luminance(rgb: tuple[int, int, int] | str | QColor) -> float:
    if isinstance(rgb, (tuple, list)) and len(rgb) >= 3:
        col = QColor(int(rgb[0]), int(rgb[1]), int(rgb[2]))
        return wcag_rel_luminance(col, theme_fn=_theme_relative_luminance)
    return wcag_rel_luminance(rgb, theme_fn=_theme_relative_luminance)


def wcag_contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Compute WCAG 2.1 contrast ratio between two ``#rrggbb`` hex colors."""
    return wcag_contrast(fg_hex, bg_hex, theme_fn=_theme_wcag_contrast_ratio)


def ensure_wcag_contrast(fg_hex: str, bg_hex: str, min_ratio: float = 4.5) -> str:
    """Return ``fg_hex`` adjusted minimally toward black or white so contrast on ``bg_hex`` meets ``min_ratio``."""
    if wcag_contrast_ratio(fg_hex, bg_hex) >= min_ratio:
        return fg_hex
    return str(
        wcag_ensure_contrast(
            fg_hex,
            bg_hex,
            min_ratio=min_ratio,
            want_qcolor=False,
            theme_fn=_theme_ensure_wcag_contrast,
            ratio_fn=wcag_contrast_ratio,
        )
    )


def format_relative_check_time(ts: float, *, now: float | None = None, empty: str = "尚未检查") -> str:
    """Format a check timestamp into concise relative labels ('刚刚' / 'X 分钟前' / 'X 小时前' / 'X 天前')."""
    try:
        val = float(ts or 0.0)
    except (TypeError, ValueError):
        return empty
    if not math.isfinite(val) or val <= 0.0:
        return empty
    ref = time.time() if now is None else float(now)
    delta = max(0.0, ref - val)
    if delta < 60.0:
        return "刚刚"
    if delta < 3600.0:
        return f"{max(1, int(delta // 60.0))} 分钟前"
    if delta < 86400.0:
        return f"{max(1, int(delta // 3600.0))} 小时前"
    if delta < 86400.0 * 7.0:
        return f"{max(1, int(delta // 86400.0))} 天前"
    return time.strftime("%m-%d %H:%M", time.localtime(val))


def _same_path_or_inode(a: Path, b: Path) -> bool:
    try:
        if os.path.normcase(os.path.realpath(os.fspath(a))) == os.path.normcase(os.path.realpath(os.fspath(b))):
            return True
    except OSError:
        pass
    ia = _file_identity(a, follow_symlinks=True)
    ib = _file_identity(b, follow_symlinks=True)
    if ia is not None and ib is not None and ia == ib:
        return True
    try:
        return a.exists() and b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def atomic_write_export_text(
    target: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    protected_paths: Iterable[Path | str] = (),
) -> Path:
    """Write exported text via an owned sibling temp file + flush + os.fsync + os.replace.

    Preserves any existing target file intact on write/fsync/replace errors and cleans up
    only the temp file owned by this call.
    """
    dst = Path(os.fspath(target))
    for prot in protected_paths or ():
        if prot and _same_path_or_inode(dst, Path(os.fspath(prot))):
            raise OSError(errno.EACCES, "拒绝覆盖受保护的数据文件", os.fspath(dst))

    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    tmp = Path(raw_tmp)
    owned_ident: tuple[int, int] | None = None
    committed = False
    try:
        try:
            st = os.fstat(fd)
            owned_ident = (st.st_dev, st.st_ino) if st.st_ino else None
        except OSError:
            owned_ident = None
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if owned_ident is not None:
            cur_ident = _file_identity(tmp, follow_symlinks=False)
            if cur_ident is not None and cur_ident != owned_ident:
                raise OSError(errno.EEXIST, "导出临时文件在提交前已被外部替换", os.fspath(tmp))
        for attempt in range(3):
            try:
                os.replace(tmp, dst)
                committed = True
                break
            except OSError as exc:
                if attempt >= 2 or not durable.is_busy(exc):
                    raise
                time.sleep(0.015 * (attempt + 1))
        return dst
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not committed:
            _unlink_if_owned(tmp, owned_ident)


def export_subscriptions_json(subs: Iterable) -> str:
    """Serialize subscriptions to portable JSON preserving names and per-subscription overrides."""
    rows: list[dict] = []
    for s in subs:
        rows.append({
            "url": str(getattr(s, "url", "") or ""),
            "name": str(getattr(s, "name", "") or ""),
            "platform": str(getattr(s, "platform", "") or ""),
            "kind": str(getattr(s, "kind", "") or ""),
            "ident": str(getattr(s, "ident", "") or ""),
            "paused": bool(getattr(s, "paused", False)),
            "interval_hours": int(getattr(s, "interval_hours", 0) or 0),
            "notify": bool(getattr(s, "notify", True)),
            "images": getattr(s, "images", None),
            "videos": getattr(s, "videos", None),
            "max_height": getattr(s, "max_height", None),
            "max_items": getattr(s, "max_items", None),
            "captions": getattr(s, "captions", None),
        })
    return json.dumps({"schema": 1, "subscriptions": rows}, ensure_ascii=False, indent=2) + "\n"


def normalize_subscription_url(url: str) -> str:
    """Normalize scheme/host case, default ports, trailing slashes, and tracking query params."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
    except ValueError:
        return raw
    if not sp.scheme or not sp.netloc:
        return raw.rstrip("/")
    scheme = sp.scheme.lower()
    host = (sp.hostname or "").lower()
    port = None
    try:
        port = sp.port
    except ValueError:
        port = None
    if not host:
        return raw
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host_fmt}:{port}"
    else:
        netloc = host_fmt
    if sp.username:
        auth = sp.username + (f":{sp.password}" if sp.password is not None else "")
        netloc = f"{auth}@{netloc}"
    path = sp.path.rstrip("/") if sp.path not in ("", "/") else ""
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(sp.query, keep_blank_values=False)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_QUERY_KEYS)
    ]
    query = urlencode(filtered_q, doseq=True)
    frag = sp.fragment if sp.fragment.startswith("/") else ""
    return urlunsplit((scheme, netloc, path, query, frag))


def subscription_dedupe_key(url: str) -> str:
    """Canonical idempotent deduplication key for a subscription URL."""
    norm = normalize_subscription_url(url)
    try:
        return sub_key(norm)
    except Exception:
        return norm.casefold()


@dataclass(frozen=True)
class ImportCandidate:
    raw_url: str
    normalized_url: str
    dedupe_key: str
    name: str = ""
    overrides: dict[str, object] | None = None


@dataclass(frozen=True)
class ImportInvalidEntry:
    raw: str
    reason: str


@dataclass(frozen=True)
class ImportPreflightReport:
    fmt: str
    candidates: tuple[ImportCandidate, ...]
    skipped_duplicates: tuple[str, ...]
    invalid_entries: tuple[ImportInvalidEntry, ...]
    parse_error: str = ""

    @property
    def would_add(self) -> int:
        return len(self.candidates)

    @property
    def skipped_dup(self) -> int:
        return len(self.skipped_duplicates)

    @property
    def invalid(self) -> int:
        return len(self.invalid_entries)


@dataclass(frozen=True)
class ImportCommitResult:
    ok: bool
    added: int
    skipped_dup: int
    invalid: int
    rolled_back: bool = False
    error: str = ""
    preflight: ImportPreflightReport | None = None


def _extract_raw_import_rows(
    text: str,
    fmt: str,
) -> tuple[str, list[tuple[str, str, dict[str, object] | None]], list[ImportInvalidEntry], str]:
    body = (text or "").lstrip("\ufeff")
    stripped = body.strip()
    eff_fmt = fmt.lower().strip() if fmt else "auto"
    if eff_fmt == "auto":
        eff_fmt = "json" if stripped.startswith(("{", "[")) else "txt"

    raw_rows: list[tuple[str, str, dict[str, object] | None]] = []
    invalids: list[ImportInvalidEntry] = []

    if eff_fmt == "json":
        try:
            parsed = json.loads(stripped) if stripped else []
        except ValueError as exc:
            err = f"JSON 解析失败：{exc}"
            return "json", [], [ImportInvalidEntry(stripped[:120], err)], err
        if isinstance(parsed, list):
            seq = parsed
        elif isinstance(parsed, dict) and isinstance(parsed.get("subscriptions"), list):
            seq = parsed["subscriptions"]
        elif isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
            seq = parsed["items"]
        else:
            err = "JSON 结构无效，需要订阅数组或含 subscriptions 字段的对象"
            return "json", [], [ImportInvalidEntry(stripped[:120], err)], err

        override_keys = ("paused", "interval_hours", "notify", "images", "videos", "max_height", "max_items", "captions")
        for idx, entry in enumerate(seq):
            if isinstance(entry, str):
                u = entry.strip()
                if not u:
                    invalids.append(ImportInvalidEntry(f"#{idx + 1}", "空链接"))
                else:
                    raw_rows.append((u, "", None))
            elif isinstance(entry, dict):
                u = str(entry.get("url") or "").strip()
                if not u:
                    invalids.append(ImportInvalidEntry(json.dumps(entry, ensure_ascii=False)[:120], "缺少 url 字段"))
                    continue
                name = str(entry.get("name") or "").strip()[:200]
                ov = {k: entry[k] for k in override_keys if k in entry}
                raw_rows.append((u, name, ov or None))
            else:
                invalids.append(ImportInvalidEntry(str(entry)[:120], "条目类型无效"))
        return "json", raw_rows, invalids, ""

    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        urls = extract_urls(s)
        if not urls:
            invalids.append(ImportInvalidEntry(s[:160], "未识别到有效订阅链接"))
            continue
        for u in urls:
            rest = s.split(u, 1)[1].strip() if u in s else ""
            name = rest[1:].strip()[:200] if rest.startswith("#") else ""
            raw_rows.append((u, name, None))
    return "txt", raw_rows, invalids, ""


def preflight_subscription_import(
    text: str,
    existing_subs: Iterable,
    *,
    fmt: str = "auto",
) -> ImportPreflightReport:
    """Dry-run preflight parser with normalized-URL idempotent dedupe; never mutates store or disk."""
    eff_fmt, raw_rows, invalids, parse_err = _extract_raw_import_rows(text, fmt)
    if parse_err:
        return ImportPreflightReport(
            fmt=eff_fmt,
            candidates=(),
            skipped_duplicates=(),
            invalid_entries=tuple(invalids),
            parse_error=parse_err,
        )

    existing_keys: set[str] = set()
    for s in existing_subs:
        k = getattr(s, "key", "")
        if k:
            existing_keys.add(k)
        u = getattr(s, "url", "")
        if u:
            existing_keys.add(subscription_dedupe_key(u))

    batch_keys: set[str] = set()
    candidates: list[ImportCandidate] = []
    skipped_dups: list[str] = []

    for raw_url, name, overrides in raw_rows:
        norm_url = normalize_subscription_url(raw_url)
        eff_url = norm_url
        why = subscribe_problem(eff_url)
        if why and norm_url != raw_url:
            alt_why = subscribe_problem(raw_url)
            if not alt_why:
                eff_url = raw_url
                why = ""
        if why:
            invalids.append(ImportInvalidEntry(raw_url, why))
            continue
        try:
            route = subscription_route(eff_url)
            stored_url = subscription_url(eff_url)
        except Exception as exc:  # noqa: BLE001
            invalids.append(ImportInvalidEntry(raw_url, str(exc)))
            continue
        if route is None:
            invalids.append(ImportInvalidEntry(raw_url, "不支持订阅该链接"))
            continue

        dkey = subscription_dedupe_key(stored_url)
        if dkey in existing_keys or dkey in batch_keys:
            skipped_dups.append(raw_url)
            continue
        batch_keys.add(dkey)
        candidates.append(
            ImportCandidate(
                raw_url=raw_url,
                normalized_url=stored_url,
                dedupe_key=dkey,
                name=name,
                overrides=overrides,
            )
        )

    return ImportPreflightReport(
        fmt=eff_fmt,
        candidates=tuple(candidates),
        skipped_duplicates=tuple(skipped_dups),
        invalid_entries=tuple(invalids),
        parse_error="",
    )


def _apply_json_overrides(sub, overrides: dict[str, object] | None) -> None:
    if not overrides:
        return
    if "paused" in overrides:
        sub.paused = bool(overrides["paused"])
    if "interval_hours" in overrides:
        try:
            iv = int(overrides["interval_hours"] or 0)
            sub.interval_hours = max(0, min(168, iv))
        except (TypeError, ValueError):
            pass
    if "notify" in overrides:
        sub.notify = bool(overrides["notify"])
    if any(k in overrides for k in ("images", "videos", "max_height", "max_items", "captions")):
        if hasattr(sub, "set_override"):
            sub.set_override(
                overrides.get("images", getattr(sub, "images", None)),
                overrides.get("videos", getattr(sub, "videos", None)),
                overrides.get("max_height", getattr(sub, "max_height", None)),
                max_items=overrides.get("max_items", getattr(sub, "max_items", None)),
                captions=overrides.get("captions", getattr(sub, "captions", None)),
            )


def commit_subscription_import(
    store,
    text: str,
    *,
    fmt: str = "auto",
    dry_run: bool = False,
) -> ImportCommitResult:
    """Preflight and commit subscription import with full in-memory rollback on persistence failure."""
    report = preflight_subscription_import(text, list(store), fmt=fmt)
    if report.parse_error:
        return ImportCommitResult(
            ok=False,
            added=0,
            skipped_dup=report.skipped_dup,
            invalid=report.invalid,
            rolled_back=False,
            error=report.parse_error,
            preflight=report,
        )
    if dry_run:
        return ImportCommitResult(
            ok=True,
            added=report.would_add,
            skipped_dup=report.skipped_dup,
            invalid=report.invalid,
            rolled_back=False,
            preflight=report,
        )
    if report.would_add == 0:
        return ImportCommitResult(
            ok=True,
            added=0,
            skipped_dup=report.skipped_dup,
            invalid=report.invalid,
            rolled_back=False,
            preflight=report,
        )
    if getattr(store, "read_only", False):
        return ImportCommitResult(
            ok=False,
            added=0,
            skipped_dup=report.skipped_dup,
            invalid=report.invalid,
            rolled_back=True,
            error=str(getattr(store, "save_failed", "") or "订阅列表处于只读状态，已回滚导入"),
            preflight=report,
        )
    if getattr(store, "damaged", ""):
        return ImportCommitResult(
            ok=False,
            added=0,
            skipped_dup=report.skipped_dup,
            invalid=report.invalid,
            rolled_back=True,
            error="订阅数据文件异常未恢复，已回滚导入",
            preflight=report,
        )

    snap_items = copy.deepcopy(list(getattr(store, "items", [])))
    snap_notes = list(getattr(store, "notes", []))
    snap_last_removed = copy.deepcopy(list(getattr(store, "last_removed", [])))
    snap_backup_written = getattr(store, "backup_written", False)
    snap_save_serial = getattr(store, "_save_serial", 0)
    snap_last_saved_runs = dict(getattr(store, "_last_saved_runs", {}))

    def _rollback() -> None:
        if hasattr(store, "items"):
            store.items[:] = snap_items
        if hasattr(store, "notes"):
            store.notes[:] = snap_notes
        if hasattr(store, "last_removed"):
            store.last_removed[:] = snap_last_removed
        if hasattr(store, "backup_written"):
            store.backup_written = snap_backup_written
        if hasattr(store, "_save_serial"):
            store._save_serial = snap_save_serial
        if hasattr(store, "_last_saved_runs"):
            store._last_saved_runs = snap_last_saved_runs

    added = 0
    extra_dup = 0
    extra_invalid = 0
    try:
        for cand in report.candidates:
            sub, created = store.add(cand.normalized_url, name=cand.name, save=False)
            if sub is not None and created:
                _apply_json_overrides(sub, cand.overrides)
                added += 1
            elif sub is not None:
                extra_dup += 1
            else:
                extra_invalid += 1
        if added > 0:
            saved = bool(store.save())
            if not saved:
                _rollback()
                err = str(getattr(store, "save_failed", "") or "持久化保存失败，已回滚内存变更")
                return ImportCommitResult(
                    ok=False,
                    added=0,
                    skipped_dup=report.skipped_dup + extra_dup,
                    invalid=report.invalid + extra_invalid,
                    rolled_back=True,
                    error=err,
                    preflight=report,
                )
    except Exception as exc:  # noqa: BLE001 - guarantee memory rollback on any persistence error
        _rollback()
        return ImportCommitResult(
            ok=False,
            added=0,
            skipped_dup=report.skipped_dup + extra_dup,
            invalid=report.invalid + extra_invalid,
            rolled_back=True,
            error=str(exc),
            preflight=report,
        )

    return ImportCommitResult(
        ok=True,
        added=added,
        skipped_dup=report.skipped_dup + extra_dup,
        invalid=report.invalid + extra_invalid,
        rolled_back=False,
        preflight=report,
    )


class SubscriptionsPage(QWidget):
    """Replaces the 1368px-wide SubscriptionsDialog with an inline Studio workspace."""

    open_library_new = Signal(str)       # sub_key
    inspect_requested = Signal(str, object)

    _LAZY_KW_ATTRS: frozenset[str] = frozenset({
        "kw_add_edit",
        "_kw_search_action",
        "kw_check_all_btn",
        "kw_fmt_combo",
        "kw_require_alive_cb",
        "kw_auto_dl_cb",
        "kw_regex_cb",
        "_kw_batch_bar",
        "kw_sel_all_cb",
        "kw_sel_lbl",
        "kw_content_stack",
        "_kw_scroll",
        "_kw_host",
        "_kw_lay",
        "kw_loading_skeleton",
    })

    @property
    def _kw_store(self) -> KeywordWatchStore:
        store = self._kw_store_obj
        if store is None:
            store = __getattr__("KeywordWatchStore")(_settings.app_dir())
            self._kw_store_obj = store
        return store

    @_kw_store.setter
    def _kw_store(self, value: KeywordWatchStore | None) -> None:
        self._kw_store_obj = value

    def __getattr__(self, name: str) -> Any:
        if name in self._LAZY_KW_ATTRS and not self.__dict__.get("_kw_building", False):
            self._ensure_keywords_page()
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __init__(self, host_obj, parent: QWidget | None = None, *, defer_initial_load: bool = False):
        super().__init__(parent)
        self._host = host_obj
        self._shut = False
        self._filter = "all"
        self._initial_loading: bool = bool(defer_initial_load)
        self._kw_store_obj: KeywordWatchStore | None = None
        self._kw_built: bool = False
        self._kw_building: bool = False
        self._kw_workers: list[FnWorker] = []
        self._poll_workers: list[FnWorker] = []
        self._sub_selected_keys: set[str] = set()
        self._sub_checks: dict[str, QCheckBox] = {}
        self._sub_cards: list[QWidget] = []
        self._last_creator_sig: tuple | None = None
        self._creator_cols: int = 2
        self._kw_selected_ids: set[str] = set()
        self._kw_checks: dict[str, QCheckBox] = {}
        self._refreshing_keys: set[str] = set()
        self._refresh_batch_keys: list[str] = []
        self._refresh_prog_tracker = AnimatedProgressTracker(smoothing=0.28)
        self._refresh_errors: dict[str, str] = {}
        self._refresh_state: dict[str, str] = {}
        self._last_success_at: dict[str, float] = {}
        self._active_drawer_key: str = ""
        self._drawer_panel_ref: weakref.ref[QWidget] | None = None

        self._load_refresh_state()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._poll_refresh_progress)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(12)

        # Unified Page Header (overflow menu for import/preflight/export/retry)
        self.mode_seg = PillSegment([("creators", "博主 / 频道订阅"), ("keywords", "网盘关键词追更")], self)
        self.mode_seg.changed.connect(self._on_mode_changed)

        self.page_header = StudioPageHeader(
            "订阅追更",
            segment=self.mode_seg,
            parent=self,
        )
        more_btn = QPushButton("更多", self)
        more_btn.setIcon(studio_theme.icon("more", "muted", 14))
        self._more_btn = more_btn
        more_btn.setProperty("pill", True)
        more_btn.setCursor(Qt.PointingHandCursor)
        more_menu = QMenu(more_btn)
        more_menu.addAction("导入订阅列表…", self._import_txt)
        more_menu.addAction("预检导入文件…", self._preflight_import_file_dialog)
        more_menu.addSeparator()
        more_menu.addAction("导出 TXT 订阅列表…", self._export_txt)
        more_menu.addAction("导出 JSON 订阅列表…", self._export_json)
        more_menu.addSeparator()
        more_menu.addAction("重试失败订阅", self._retry_failed_subscriptions)
        more_btn.setMenu(more_menu)
        self.page_header.add_action(more_btn)

        upd_btn = QPushButton("立即更新全部", self)
        upd_btn.setProperty("tier", "primary")
        upd_btn.setCursor(Qt.PointingHandCursor)
        upd_btn.clicked.connect(self._update_all)
        self.page_header.add_action(upd_btn)
        root.addWidget(self.page_header)

        # Unified KPI Overview Strip (Creators + Keyword Watch; auto-hidden when empty)
        self._kpi_strip = QWidget(self)
        kpi_row = QHBoxLayout(self._kpi_strip)
        kpi_row.setContentsMargins(0, 0, 0, 0)
        kpi_row.setSpacing(10)
        self.kpi_total = KpiMetricCard("订阅", "0 订阅", "0 词条", role="accent", parent=self._kpi_strip)
        self.kpi_unread = KpiMetricCard("未读", "0 条", role="ok", parent=self._kpi_strip)
        self.kpi_unread.setCursor(Qt.PointingHandCursor)
        self.kpi_unread.clicked.connect(lambda: (self.mode_seg.set_current("creators", emit=True), self._set_filter("new")))
        self.kpi_issue = KpiMetricCard("异常", "0 异常", "0 个已暂停", role="warn", parent=self._kpi_strip)
        self.kpi_issue.setCursor(Qt.PointingHandCursor)
        self.kpi_issue.clicked.connect(lambda: (self.mode_seg.set_current("creators", emit=True), self._set_filter("failed")))
        self.kpi_sync = KpiMetricCard("最近检查", "尚未检查", role="accent", parent=self._kpi_strip)
        for card in (self.kpi_total, self.kpi_unread, self.kpi_issue, self.kpi_sync):
            card.setFixedHeight(78)
            kpi_row.addWidget(card, 1)
        self._kpi_strip.hide()
        root.addWidget(self._kpi_strip)

        self.mode_stack = FadeSlideStack(self)
        root.addWidget(self.mode_stack, 1)

        # Page 0: Creator / Channel Subscriptions
        creators_page = QWidget(self.mode_stack)
        cl = QVBoxLayout(creators_page)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(10)

        # Quick add bar + filter pills
        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.add_edit = QLineEdit(creators_page)
        self.add_edit.setAccessibleName("订阅链接")
        self._add_action = self.add_edit.addAction(studio_theme.icon("paste", "muted", 14), QLineEdit.LeadingPosition)
        self.add_edit.returnPressed.connect(self._add_subscription)
        add_btn = QPushButton("加入订阅", creators_page)
        add_btn.setProperty("tier", "primary")
        add_btn.clicked.connect(self._add_subscription)
        add_row.addWidget(self.add_edit, 1)
        add_row.addWidget(add_btn)
        cl.addLayout(add_row)

        f_row = QHBoxLayout()
        f_row.setSpacing(6)
        self._f_btns: dict[str, QPushButton] = {}
        for k, lbl in (("all", "全部"), ("new", "有新作品"), ("failed", "有异常"), ("paused", "已暂停")):
            b = QPushButton(lbl, creators_page)
            b.setProperty("pill", True)
            b.setCheckable(True)
            b.clicked.connect(lambda _c=False, kk=k: self._set_filter(kk))
            f_row.addWidget(b)
            self._f_btns[k] = b
        self._f_btns["all"].setChecked(True)
        f_row.addStretch(1)
        self.retry_failed_btn = QPushButton("重试失败订阅", creators_page)
        self.retry_failed_btn.setProperty("pill", True)
        self.retry_failed_btn.setCursor(Qt.PointingHandCursor)
        self.retry_failed_btn.setToolTip("重新检查全部失败订阅")
        self.retry_failed_btn.setEnabled(False)
        self.retry_failed_btn.clicked.connect(self._retry_failed_subscriptions)
        f_row.addWidget(self.retry_failed_btn)
        cl.addLayout(f_row)

        # Smooth batch refresh progress indicator ("正在检查 X/Y 个订阅…")
        self.refresh_progress_bar = StudioCard(creators_page, padding=(12, 8, 12, 8), spacing=6)
        self.refresh_progress_bar.setObjectName("subscriptionsRefreshProgress")
        rpl = self.refresh_progress_bar.body_layout()
        rp_top = QHBoxLayout()
        rp_top.setContentsMargins(0, 0, 0, 0)
        rp_top.setSpacing(8)
        self.refresh_progress_badge = StatusBadge("检查中", "accent", self.refresh_progress_bar)
        self.refresh_progress_lbl = QLabel("", self.refresh_progress_bar)
        self.refresh_progress_pct_lbl = QLabel("", self.refresh_progress_bar)
        self.refresh_progress_pct_lbl.setProperty("role", "muted")
        rp_top.addWidget(self.refresh_progress_badge)
        rp_top.addWidget(self.refresh_progress_lbl, 1)
        rp_top.addWidget(self.refresh_progress_pct_lbl)
        rpl.addLayout(rp_top)
        self.refresh_prog_widget = QProgressBar(self.refresh_progress_bar)
        self.refresh_prog_widget.setRange(0, 1000)
        self.refresh_prog_widget.setValue(0)
        self.refresh_prog_widget.setTextVisible(False)
        self.refresh_prog_widget.setFixedHeight(4)
        self.refresh_prog_widget.setStyleSheet(self._progress_bar_qss())
        rpl.addWidget(self.refresh_prog_widget)
        self.refresh_progress_bar.hide()
        cl.addWidget(self.refresh_progress_bar)

        # Creators multi-select floating dock strip
        self._sub_batch_bar = QFrame(creators_page)
        self._sub_batch_bar.setObjectName("studioFloatingDock")
        sbl = QHBoxLayout(self._sub_batch_bar)
        sbl.setContentsMargins(12, 7, 12, 7)
        sbl.setSpacing(8)
        self.sub_sel_all_cb = QCheckBox("全选订阅", self._sub_batch_bar)
        self.sub_sel_all_cb.clicked.connect(self._toggle_select_all_subs)
        sbl.addWidget(self.sub_sel_all_cb)
        self.sub_sel_lbl = QLabel("已选 0 个订阅", self._sub_batch_bar)
        self.sub_sel_lbl.setProperty("role", "muted")
        sbl.addWidget(self.sub_sel_lbl)
        sbl.addStretch(1)
        for lbl, fn, tier in (
            ("批量更新", self._update_selected_subs, ""),
            ("批量暂停", lambda: self._pause_selected_subs(True), ""),
            ("批量恢复", lambda: self._pause_selected_subs(False), ""),
            ("删除所选", self._delete_selected_subs, "danger"),
        ):
            b = QPushButton(lbl, self._sub_batch_bar)
            if tier:
                b.setProperty("tier", tier)
            b.clicked.connect(fn)
            sbl.addWidget(b)
        self._sub_batch_bar.hide()
        cl.addWidget(self._sub_batch_bar)

        self.creators_content_stack = QStackedWidget(creators_page)
        scroll = QScrollArea(self.creators_content_stack)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self._creators_scroll = scroll
        self._grid_host = QWidget(scroll)
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(0, 2, 4, 2)
        self._grid.setSpacing(10)
        scroll.setWidget(self._grid_host)
        self.creators_content_stack.addWidget(scroll)
        self.loading_skeleton = ShimmerSkeleton(self.creators_content_stack, rows=4, card_height=68)
        self.loading_skeleton.setObjectName("subscriptionsShimmerSkeleton")
        self.loading_skeleton.setMinimumHeight(120)
        self.loading_skeleton.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.creators_content_stack.addWidget(self.loading_skeleton)
        cl.addWidget(self.creators_content_stack, 1)
        self.mode_stack.addWidget(creators_page)

        # Page 1: Netdisk Keyword Watch (v0.61) — lazily materialized on tab switch or attribute access
        self._kw_placeholder = QWidget(self.mode_stack)
        self._kw_page: QWidget = self._kw_placeholder
        self.mode_stack.addWidget(self._kw_placeholder)

        self._host.subscriptions_changed.connect(self.refresh)
        self._host.library_changed.connect(self.refresh)
        _bind_theme_changed(self, "apply_theme")
        if self._initial_loading:
            self.set_loading(True)
        else:
            self.refresh()

    def _ensure_keywords_page(self) -> None:
        if self._kw_built or self._kw_building:
            return
        self._kw_building = True
        try:
            kw_page = self._build_keywords_page()
            placeholder = getattr(self, "_kw_placeholder", None)
            if placeholder is not None and _is_qt_valid(placeholder):
                idx = self.mode_stack.indexOf(placeholder)
                if idx >= 0:
                    cur = self.mode_stack.currentIndex()
                    self.mode_stack.removeWidget(placeholder)
                    self.mode_stack.insertWidget(idx, kw_page)
                    if cur == idx:
                        self.mode_stack.setCurrentIndex(idx)
                else:
                    self.mode_stack.addWidget(kw_page)
                placeholder.deleteLater()
            else:
                self.mode_stack.addWidget(kw_page)
            self._kw_placeholder = None
            self._kw_page = kw_page
            self._kw_built = True
            if self._initial_loading:
                self.kw_content_stack.setCurrentWidget(self.kw_loading_skeleton)
            else:
                self.kw_content_stack.setCurrentWidget(self._kw_scroll)
        finally:
            self._kw_building = False

    def _build_keywords_page(self) -> QWidget:
        kw_page = QWidget(self.mode_stack)
        kl = QVBoxLayout(kw_page)
        kl.setContentsMargins(0, 0, 0, 0)
        kl.setSpacing(10)

        kw_bar = QHBoxLayout()
        kw_bar.setSpacing(8)
        self.kw_add_edit = QLineEdit(kw_page)
        self.kw_add_edit.setAccessibleName("网盘追更关键词")
        self._kw_search_action = self.kw_add_edit.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self.kw_add_edit.returnPressed.connect(self._add_keyword_watch)
        kw_add_btn = QPushButton("添加关键词", kw_page)
        kw_add_btn.setProperty("tier", "primary")
        kw_add_btn.clicked.connect(self._add_keyword_watch)
        self.kw_check_all_btn = QPushButton("检查全部", kw_page)
        self.kw_check_all_btn.clicked.connect(self._check_all_keywords)
        kw_bar.addWidget(self.kw_add_edit, 1)
        kw_bar.addWidget(kw_add_btn)
        kw_bar.addWidget(self.kw_check_all_btn)
        kl.addLayout(kw_bar)

        kw_opts = QHBoxLayout()
        kw_opts.setSpacing(10)
        self.kw_fmt_combo = QComboBox(kw_page)
        self.kw_fmt_combo.setToolTip("按文件类型筛选")
        for lbl, fkey in (
            ("全部格式", ""),
            ("仅视频", "video"),
            ("仅软件", "software"),
            ("仅电子书", "ebook"),
            ("仅无损音频", "audio"),
            ("仅压缩包", "archive"),
        ):
            self.kw_fmt_combo.addItem(lbl, fkey)
        self.kw_require_alive_cb = QCheckBox("仅保留可用链接", kw_page)
        self.kw_require_alive_cb.setToolTip("检查分享有效性，过滤取消或失效的链接")
        self.kw_require_alive_cb.setChecked(True)
        self.kw_auto_dl_cb = QCheckBox("自动下载", kw_page)
        self.kw_auto_dl_cb.setToolTip("自动下载优先可用的链接")
        self.kw_regex_cb = QCheckBox("正则匹配", kw_page)
        self.kw_regex_cb.setToolTip("按正则表达式筛选标题")
        kw_opts.addWidget(self.kw_fmt_combo)
        kw_opts.addWidget(self.kw_require_alive_cb)
        kw_opts.addWidget(self.kw_auto_dl_cb)
        kw_opts.addWidget(self.kw_regex_cb)
        kw_opts.addStretch(1)
        kl.addLayout(kw_opts)

        # Keyword Watch multi-select floating dock strip
        self._kw_batch_bar = QFrame(kw_page)
        self._kw_batch_bar.setObjectName("studioFloatingDock")
        kbl = QHBoxLayout(self._kw_batch_bar)
        kbl.setContentsMargins(12, 7, 12, 7)
        kbl.setSpacing(8)
        self.kw_sel_all_cb = QCheckBox("全选关键词", self._kw_batch_bar)
        self.kw_sel_all_cb.clicked.connect(self._toggle_select_all_keywords)
        kbl.addWidget(self.kw_sel_all_cb)
        self.kw_sel_lbl = QLabel("已选 0 条", self._kw_batch_bar)
        self.kw_sel_lbl.setProperty("role", "muted")
        kbl.addWidget(self.kw_sel_lbl)
        kbl.addStretch(1)
        for lbl, fn, tier in (
            ("批量检查", self._check_selected_keywords, ""),
            ("批量标为已读", self._mark_read_selected_keywords, ""),
            ("删除所选", self._delete_selected_keywords, "danger"),
        ):
            b = QPushButton(lbl, self._kw_batch_bar)
            if tier:
                b.setProperty("tier", tier)
            b.clicked.connect(fn)
            kbl.addWidget(b)
        self._kw_batch_bar.hide()
        kl.addWidget(self._kw_batch_bar)

        self.kw_content_stack = QStackedWidget(kw_page)
        kw_scroll = QScrollArea(self.kw_content_stack)
        kw_scroll.setWidgetResizable(True)
        kw_scroll.setFrameShape(QFrame.NoFrame)
        self._kw_scroll = kw_scroll
        self._kw_host = QWidget(kw_scroll)
        self._kw_lay = QVBoxLayout(self._kw_host)
        self._kw_lay.setContentsMargins(0, 2, 4, 2)
        self._kw_lay.setSpacing(10)
        kw_scroll.setWidget(self._kw_host)
        self.kw_content_stack.addWidget(kw_scroll)
        self.kw_loading_skeleton = ShimmerSkeleton(self.kw_content_stack, rows=3, card_height=64)
        self.kw_loading_skeleton.setObjectName("keywordWatchShimmerSkeleton")
        self.kw_loading_skeleton.setMinimumHeight(120)
        self.kw_loading_skeleton.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.kw_content_stack.addWidget(self.kw_loading_skeleton)
        kl.addWidget(self.kw_content_stack, 1)
        return kw_page

    # ------------------------------------------------------------------ refresh state persistence & helpers
    def _refresh_state_path(self) -> Path:
        subs = getattr(self._host, "subs", None)
        sp = getattr(subs, "path", None)
        base = Path(sp).parent if sp is not None else _settings.app_dir()
        return base / _REFRESH_STATE_FILENAME

    def _load_refresh_state(self) -> None:
        try:
            res = durable.read_json(self._refresh_state_path(), expect=dict, retries=1, max_wait=0.05)
        except Exception:
            return
        if not isinstance(res.data, dict):
            return
        raw_map = res.data.get("last_success_at")
        if isinstance(raw_map, dict):
            for k, v in raw_map.items():
                try:
                    ts = float(v)
                    if ts > 0:
                        self._last_success_at[str(k)] = ts
                except (TypeError, ValueError):
                    continue

    def _save_refresh_state(self) -> None:
        if not self._last_success_at:
            return
        payload = {"schema": 1, "last_success_at": dict(self._last_success_at)}
        try:
            durable.atomic_write_text(
                self._refresh_state_path(),
                json.dumps(payload, ensure_ascii=False, indent=2),
                keep_bak=0,
            )
        except OSError:
            pass

    def _is_sub_failed(self, s) -> bool:
        if s is None:
            return False
        key = getattr(s, "key", "")
        if key and self._refresh_errors.get(key):
            return True
        if int(getattr(s, "fail_streak", 0) or 0) > 0:
            return True
        if getattr(s, "local_pending", False):
            return True
        outcome = str(getattr(s, "last_outcome", "") or "")
        if outcome in ("failed", "partial"):
            return True
        if float(getattr(s, "last_run", 0.0) or 0.0) > 0 and not bool(getattr(s, "last_ok", True)):
            return True
        return False

    def _is_sub_clean_success(self, s) -> bool:
        if s is None:
            return False
        lr = float(getattr(s, "last_run", 0.0) or 0.0)
        if lr <= 0:
            return False
        if self._is_sub_failed(s):
            return False
        return bool(getattr(s, "last_ok", True)) and str(getattr(s, "last_outcome", "") or "") in ("", "ok")

    def _sync_subscription_states(self, subs: list) -> None:
        changed = False
        sched = getattr(self._host, "sched", None)
        for s in subs:
            key = s.key
            prev = max(
                float(self._last_success_at.get(key, 0.0) or 0.0),
                float(getattr(s, "last_success_at", 0.0) or 0.0),
            )
            if self._is_sub_clean_success(s):
                lr = float(getattr(s, "last_run", 0.0) or 0.0)
                nxt = max(prev, lr)
                if nxt > float(self._last_success_at.get(key, 0.0) or 0.0):
                    self._last_success_at[key] = nxt
                    changed = True
                self._refresh_errors.pop(key, None)
                prev = nxt
            elif prev > 0 and prev > float(self._last_success_at.get(key, 0.0) or 0.0):
                self._last_success_at[key] = prev
                changed = True
            try:
                setattr(s, "last_success_at", prev)
            except (AttributeError, TypeError):
                pass

            active = False
            if key in self._refreshing_keys:
                if sched is not None and hasattr(sched, "find_active"):
                    try:
                        active = sched.find_active(s.url) is not None
                    except Exception:
                        active = False
                else:
                    active = False
                if not active:
                    self._refreshing_keys.discard(key)

            if active or key in self._refreshing_keys:
                self._refresh_state[key] = "refreshing"
            elif bool(getattr(s, "paused", False)):
                self._refresh_state[key] = "paused"
            elif self._is_sub_failed(s):
                outcome = str(getattr(s, "last_outcome", "") or "")
                self._refresh_state[key] = "partial" if outcome == "partial" else "failed"
            elif prev > 0:
                self._refresh_state[key] = "ok"
            else:
                self._refresh_state[key] = "idle"

        if changed:
            self._save_refresh_state()

    def last_success_at_for(self, sub_or_key) -> float:
        """Return preserved Unix timestamp of the last clean successful refresh (0.0 if never succeeded)."""
        key = sub_or_key if isinstance(sub_or_key, str) else getattr(sub_or_key, "key", "")
        ts = float(self._last_success_at.get(key, 0.0) or 0.0)
        if not isinstance(sub_or_key, str):
            ts = max(ts, float(getattr(sub_or_key, "last_success_at", 0.0) or 0.0))
            if self._is_sub_clean_success(sub_or_key):
                ts = max(ts, float(getattr(sub_or_key, "last_run", 0.0) or 0.0))
        return ts

    def refresh_state_for(self, sub_or_key) -> str:
        """Return current refresh state machine value: idle / refreshing / ok / partial / failed / paused."""
        key = sub_or_key if isinstance(sub_or_key, str) else getattr(sub_or_key, "key", "")
        if key in self._refreshing_keys:
            return "refreshing"
        if key in self._refresh_state:
            return self._refresh_state[key]
        if not isinstance(sub_or_key, str):
            if bool(getattr(sub_or_key, "paused", False)):
                return "paused"
            if self._is_sub_failed(sub_or_key):
                return "partial" if getattr(sub_or_key, "last_outcome", "") == "partial" else "failed"
            if self.last_success_at_for(sub_or_key) > 0:
                return "ok"
        return "idle"

    def failure_reason_for(self, s) -> str:
        """Return concise, untruncated human-readable failure reason for card and detail drawer."""
        if s is None:
            return ""
        key = getattr(s, "key", "")
        if getattr(s, "local_pending", False) and getattr(s, "local_error", ""):
            return f"本机问题：{s.local_error}"
        err_kind = str(getattr(s, "last_error_kind", "") or "")
        err_msg = str(getattr(s, "last_error", "") or "").strip()
        transient = str(self._refresh_errors.get(key, "") or "").strip()
        msg = err_msg or transient
        if err_kind and msg:
            k_lbl = kind_label(err_kind)
            return msg if msg.startswith(k_lbl) else f"{k_lbl}：{msg}"
        if msg:
            return msg
        if err_kind:
            return kind_label(err_kind)
        if self._is_sub_failed(s):
            return "刷新失败"
        return ""

    def failed_subscription_keys(self, *, include_paused: bool = False) -> list[str]:
        out: list[str] = []
        for s in list(self._host.subs):
            if not self._is_sub_failed(s):
                continue
            if not include_paused and bool(getattr(s, "paused", False)):
                continue
            out.append(s.key)
        return out

    def record_refresh_result(
        self,
        key: str,
        *,
        ok: bool,
        when: float | None = None,
        error: str = "",
        error_kind: str = "",
        partial: bool = False,
        new_files: int = 0,
    ) -> None:
        """Apply a refresh completion event while preserving ``last_success_at`` on failure."""
        ts = float(when if when is not None else time.time())
        sub = self._host.subs.get(key) if hasattr(self._host.subs, "get") else None
        self._refreshing_keys.discard(key)
        if sub is not None and hasattr(self._host.subs, "record_run"):
            self._host.subs.record_run(
                sub.url,
                int(new_files),
                when=ts,
                ok=bool(ok),
                error_kind=error_kind,
                error=error,
                partial=bool(partial),
            )
        if ok and not partial:
            self._last_success_at[key] = max(float(self._last_success_at.get(key, 0.0) or 0.0), ts)
            self._refresh_errors.pop(key, None)
            self._save_refresh_state()
        else:
            if error:
                self._refresh_errors[key] = error[:300]
        if not self._shut:
            self._sync_refresh_progress_ui()
            self._last_creator_sig = None
            self.refresh()

    @property
    def is_loading(self) -> bool:
        return bool(
            self._initial_loading
            or getattr(self._host, "subs", None) is None
            or bool(getattr(self._host, "subs_loading", False))
        )

    def set_loading(self, active: bool) -> None:
        """Toggle first-load shimmer skeleton placeholder across Creators and Keyword Watch tabs."""
        if self._shut or not _is_qt_valid(self):
            return
        self._initial_loading = bool(active)
        if self._initial_loading:
            self.creators_content_stack.setCurrentWidget(self.loading_skeleton)
            if self._kw_built:
                self.kw_content_stack.setCurrentWidget(self.kw_loading_skeleton)
        else:
            self.creators_content_stack.setCurrentWidget(self._creators_scroll)
            if self._kw_built:
                self.kw_content_stack.setCurrentWidget(self._kw_scroll)

    @staticmethod
    def _progress_bar_qss() -> str:
        track = studio_theme.token("track")
        accent = studio_theme.token("accent")
        return (
            f"QProgressBar {{ background: {track}; border: none; border-radius: 2px; max-height: 4px; min-height: 4px; }}"
            f"QProgressBar::chunk {{ background: {accent}; border-radius: 2px; }}"
        )

    def refresh_progress_counts(self) -> tuple[int, int, int]:
        """Return (completed_count, current_index_x, total_count_y) for active batch refresh."""
        if not self._refreshing_keys:
            return (0, 0, 0)
        for k in self._refreshing_keys:
            if k not in self._refresh_batch_keys:
                self._refresh_batch_keys.append(k)
        total = max(1, len(self._refresh_batch_keys))
        remaining = sum(1 for k in self._refresh_batch_keys if k in self._refreshing_keys)
        done_n = max(0, total - remaining)
        cur_x = min(total, done_n + 1) if remaining > 0 else total
        return (done_n, cur_x, total)

    def _sync_refresh_progress_ui(self) -> None:
        if not hasattr(self, "refresh_progress_bar") or not _is_qt_valid(self.refresh_progress_bar):
            return
        if not self._refreshing_keys:
            self._refresh_batch_keys.clear()
            self._refresh_prog_tracker.prune(set())
            self.refresh_progress_bar.hide()
            self.refresh_prog_widget.setValue(0)
            return
        done_n, cur_x, total = self.refresh_progress_counts()
        self.refresh_progress_lbl.setText(f"正在检查 {cur_x}/{total} 个订阅…")
        self.refresh_progress_pct_lbl.setText(f"已完成 {done_n}/{total}")
        raw_pct = max(10.0, min(98.0, ((done_n + 0.35) / float(total)) * 100.0))
        damped_pct = self._refresh_prog_tracker.value_for("sub_batch", raw_pct, animate=True)
        target_permille = int(round(damped_pct * 10.0))
        cur_val = self.refresh_prog_widget.value()
        self.refresh_progress_bar.show()
        animate_variant(
            self.refresh_progress_bar,
            "sub_refresh_prog",
            cur_val,
            target_permille,
            lambda val: self.refresh_prog_widget.setValue(int(round(float(val))))
            if _is_qt_valid(self.refresh_prog_widget)
            else None,
            duration=180,
        )

    def _begin_refresh(self, keys: list[str]) -> None:
        if self._shut or not keys:
            return
        clean_keys = list(dict.fromkeys(k for k in keys if k))
        if not clean_keys:
            return
        if not self._refreshing_keys:
            self._refresh_batch_keys = list(clean_keys)
            self._refresh_prog_tracker.prune(set())
            if hasattr(self, "refresh_prog_widget"):
                self.refresh_prog_widget.setValue(0)
        else:
            for k in clean_keys:
                if k not in self._refresh_batch_keys:
                    self._refresh_batch_keys.append(k)
        for k in clean_keys:
            self._refreshing_keys.add(k)
            self._refresh_state[k] = "refreshing"
        if not self._poll_timer.isActive():
            self._poll_timer.start()
        self._sync_refresh_progress_ui()
        self._last_creator_sig = None
        self.refresh()

    def _poll_refresh_progress(self) -> None:
        if self._shut or not _is_qt_valid(self):
            self._poll_timer.stop()
            return
        if not self._refreshing_keys:
            self._poll_timer.stop()
            self._sync_refresh_progress_ui()
            return
        sched = getattr(self._host, "sched", None)
        still_active: set[str] = set()
        subs_raw = getattr(self._host, "subs", None)
        subs_by_key = {s.key: s for s in list(subs_raw)} if subs_raw is not None else {}
        for k in list(self._refreshing_keys):
            s = subs_by_key.get(k)
            if s is None:
                continue
            if sched is not None and hasattr(sched, "find_active"):
                try:
                    if sched.find_active(s.url) is not None:
                        still_active.add(k)
                except Exception:
                    pass
        if still_active != self._refreshing_keys:
            self._refreshing_keys = still_active
            if not self._refreshing_keys:
                self._poll_timer.stop()
            self._sync_refresh_progress_ui()
            self._last_creator_sig = None
            self.refresh()

    # ------------------------------------------------------------------ theme styling (WCAG >= 4.5:1)
    @staticmethod
    def _error_banner_qss() -> str:
        err_bg = studio_theme.token("err_bg")
        err_fg = ensure_wcag_contrast(studio_theme.token("err"), err_bg, 4.5)
        border = studio_theme.token("err")
        return (
            f"background: {err_bg}; color: {err_fg}; "
            f"border: 1px solid {border}; border-radius: 6px; padding: 5px 8px;"
        )

    def apply_theme(self) -> None:
        if self._shut or not _is_qt_valid(self):
            return
        try:
            if hasattr(self, "_more_btn"):
                self._more_btn.setIcon(studio_theme.icon("more", "muted", 14))
            if getattr(self, "_add_action", None) is not None:
                self._add_action.setIcon(studio_theme.icon("paste", "muted", 14))
            if self._kw_built and self.__dict__.get("_kw_search_action") is not None:
                self._kw_search_action.setIcon(studio_theme.icon("search", "muted", 14))
            if hasattr(self, "refresh_prog_widget"):
                self.refresh_prog_widget.setStyleSheet(self._progress_bar_qss())
            if self._drawer_panel_ref is not None:
                panel = self._drawer_panel_ref()
                if _is_qt_valid(panel):
                    err_lbl = panel.findChild(QLabel, "subDrawerErrorLabel")
                    if err_lbl is not None:
                        err_lbl.setStyleSheet(self._error_banner_qss())
            self._last_creator_sig = None
            self.refresh()
            if self.mode_stack.currentIndex() == 1:
                self.refresh_keywords()
        except RuntimeError:
            return

    def _on_theme_changed(self) -> None:
        self.apply_theme()

    def _cancel_and_release_workers(self, workers: list[FnWorker]) -> None:
        snapshot = list(workers)
        workers.clear()
        for wk in snapshot:
            try:
                wk.cancel()
            except Exception:
                pass
            try:
                disconnect_all(wk.done)
            except Exception:
                pass
            try:
                release(wk)
            except Exception:
                pass

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        try:
            self._poll_timer.stop()
        except Exception:
            pass
        unbind_fn = getattr(self, "_unbind_theme", None)
        if callable(unbind_fn):
            unbind_fn()
        for sig_name in ("subscriptions_changed", "library_changed"):
            sig = getattr(self._host, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect(self.refresh)
                except (RuntimeError, TypeError):
                    pass
        self._refreshing_keys.clear()
        self._refresh_batch_keys.clear()
        if hasattr(self, "refresh_progress_bar") and _is_qt_valid(self.refresh_progress_bar):
            self.refresh_progress_bar.hide()
        sk_list = [getattr(self, "loading_skeleton", None)]
        if self._kw_built:
            sk_list.append(self.__dict__.get("kw_loading_skeleton"))
        for sk in sk_list:
            if sk is not None and _is_qt_valid(sk):
                sk.hide()
        self._cancel_and_release_workers(self._kw_workers)
        self._cancel_and_release_workers(self._poll_workers)
        kw_store = self._kw_store_obj
        if kw_store is not None:
            close_fn = getattr(kw_store, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def _on_mode_changed(self, key: str) -> None:
        if key == "keywords":
            self._ensure_keywords_page()
            self.mode_stack.setCurrentIndex(1)
            self.refresh_keywords()
        else:
            self.mode_stack.setCurrentIndex(0)

    def _add_keyword_watch(self) -> None:
        kw = self.kw_add_edit.text().strip()
        if not kw:
            return
        fmt = str(self.kw_fmt_combo.currentData() or "") if hasattr(self, "kw_fmt_combo") else ""
        live_only = bool(self.kw_require_alive_cb.isChecked()) if hasattr(self, "kw_require_alive_cb") else True
        auto_dl = bool(self.kw_auto_dl_cb.isChecked()) if hasattr(self, "kw_auto_dl_cb") else False
        use_regex = bool(self.kw_regex_cb.isChecked()) if hasattr(self, "kw_regex_cb") else False
        for vr in __getattr__("validate_watch_patterns")(kw, use_regex=use_regex):
            if not vr.valid:
                self._host.toast_requested.emit(f"无法添加关键词：{vr.error}")
                return
        _w, created = self._kw_store.add_keyword(
            kw,
            format_filter=fmt,
            exclude_expired=True,
            require_alive=live_only,
            auto_download=auto_dl,
            use_regex=use_regex,
        )
        self.kw_add_edit.clear()
        self._host.toast_requested.emit(f"已添加关键词追更「{kw}」" if created else f"「{kw}」已在追更列表")
        self.refresh_keywords()

    def _sync_kw_sel_ui(self) -> None:
        valid = set(self._kw_checks.keys())
        self._kw_selected_ids.intersection_update(valid)
        n = len(self._kw_selected_ids)
        self.kw_sel_lbl.setText(f"已选 {n} 条")
        self.kw_sel_all_cb.blockSignals(True)
        self.kw_sel_all_cb.setChecked(bool(valid) and n == len(valid))
        self.kw_sel_all_cb.blockSignals(False)

    def _on_kw_check(self, wid: str, checked: bool) -> None:
        if checked:
            self._kw_selected_ids.add(wid)
        else:
            self._kw_selected_ids.discard(wid)
        self._sync_kw_sel_ui()

    def _toggle_select_all_keywords(self) -> None:
        on = self.kw_sel_all_cb.isChecked()
        for wid, cb in self._kw_checks.items():
            cb.blockSignals(True)
            cb.setChecked(on)
            cb.blockSignals(False)
            if on:
                self._kw_selected_ids.add(wid)
            else:
                self._kw_selected_ids.discard(wid)
        self._sync_kw_sel_ui()

    def _check_selected_keywords(self) -> None:
        ids = set(self._kw_selected_ids)
        if not ids:
            self._host.toast_requested.emit("选择要检查的关键词")
            return
        targets = [w for w in self._kw_store.load() if w.id in ids]
        for w in targets[:8]:
            self._check_one_keyword(w)

    def _mark_read_selected_keywords(self) -> None:
        ids = list(self._kw_selected_ids)
        if not ids:
            self._host.toast_requested.emit("选择要标为已读的关键词")
            return
        n = self._kw_store.mark_read_many(ids)
        self._host.toast_requested.emit(f"已将 {n} 条关键词标为已读" if n else "所选关键词暂无未读资源")
        self.refresh_keywords()

    def _delete_selected_keywords(self) -> None:
        ids = list(self._kw_selected_ids)
        if not ids:
            self._host.toast_requested.emit("选择要删除的关键词")
            return
        n = self._kw_store.remove_many(ids)
        self._kw_selected_ids.difference_update(ids)
        self._host.toast_requested.emit(f"已删除 {n} 条关键词追更" if n else "未删除任何关键词")
        self.refresh_keywords()

    def _refresh_kpis(self) -> None:
        if not hasattr(self, "kpi_total"):
            return
        subs_raw = getattr(self._host, "subs", None)
        subs = list(subs_raw) if subs_raw is not None else []
        try:
            watches = list(self._kw_store_obj.load()) if self._kw_store_obj is not None else []
        except Exception:
            watches = []
        new_counts = {}
        if self._host.library is not None:
            try:
                new_counts = self._host.library.new_counts()
            except Exception:
                pass
        unread_sub = sum(int(new_counts.get(s.key, 0) or 0) for s in subs)
        unread_kw = sum(len(getattr(w, "new_hits", ()) or ()) for w in watches)
        unread_total = unread_sub + unread_kw
        fail_n = sum(1 for s in subs if self._is_sub_failed(s))
        paused_n = sum(1 for s in subs if getattr(s, "paused", False))
        last_ts = max(
            [float(getattr(s, "last_run", 0) or 0) for s in subs]
            + [float(getattr(w, "last_checked", 0) or 0) for w in watches],
            default=0.0,
        )
        sync_txt = format_relative_check_time(last_ts, empty="尚未检查")
        sync_sub = time.strftime("%m-%d %H:%M", time.localtime(last_ts)) if last_ts > 0 else ""
        self.kpi_total.set_value(f"{len(subs)} 订阅", f"另 {len(watches)} 条关键词追更")
        self.kpi_unread.set_value(f"{unread_total} 条", f"博主 {unread_sub} · 网盘 {unread_kw}", role="err" if unread_total else "ok")
        self.kpi_issue.set_value(f"{fail_n} 异常", f"{paused_n} 个已暂停", role="err" if fail_n else "warn")
        self.kpi_sync.set_value(sync_txt, sync_sub)
        if hasattr(self, "_kpi_strip"):
            self._kpi_strip.setVisible(bool(subs or watches))

    def refresh_keywords(self) -> None:
        if self._shut or not _is_qt_valid(self):
            return
        self._ensure_keywords_page()
        self._kw_checks.clear()
        while self._kw_lay.count():
            it = self._kw_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        watches = self._kw_store.load()
        self._kw_batch_bar.setVisible(bool(watches))
        if self._initial_loading or (not watches and bool(self._kw_workers)):
            self.kw_content_stack.setCurrentWidget(self.kw_loading_skeleton)
            return
        self.kw_content_stack.setCurrentWidget(self._kw_scroll)
        if not watches:
            self._kw_selected_ids.clear()
            self._refresh_kpis()
            empty = EmptyState(
                "尚未添加关键词追更",
                "输入关键词，或在网盘搜索结果中选择「追更此词」。",
                icon_name="star",
                parent=self._kw_host,
            )
            self._kw_lay.addWidget(empty)
            self._kw_lay.addStretch(1)
            return
        for w_item in watches:
            card = StudioCard(self._kw_host, padding=(14, 12, 14, 12), spacing=8)
            cl = card.body_layout()
            top = QHBoxLayout()
            top.setSpacing(8)
            cb = QCheckBox(card)
            cb.setChecked(w_item.id in self._kw_selected_ids)
            cb.toggled.connect(lambda checked, wid=w_item.id: self._on_kw_check(wid, checked))
            self._kw_checks[w_item.id] = cb
            top.addWidget(cb)
            star_ico = QLabel(card)
            star_ico.setPixmap(studio_theme.pixmap("star", "warn", 14))
            star_ico.setFixedSize(16, 16)
            star_ico.setAlignment(Qt.AlignCenter)
            top.addWidget(star_ico)
            title_lbl = QLabel(str(w_item.keyword), card)
            title_lbl.setProperty("role", "section")
            top.addWidget(title_lbl, 1)
            if getattr(w_item, "use_regex", False):
                top.addWidget(StatusBadge("正则", "accent", card))
            cl.addLayout(top)

            meta_parts: list[str] = []
            if w_item.unread_count > 0:
                meta_parts.append(f"新 {w_item.unread_count} 条")
            elif w_item.last_error:
                meta_parts.append("检查异常")
            else:
                meta_parts.append(f"已跟踪 {len(w_item.seen_keys)} 链")
            if getattr(w_item, "format_filter", ""):
                meta_parts.append(w_item.format_filter.upper())
            if getattr(w_item, "min_size_bytes", 0):
                meta_parts.append(f">={w_item.min_size_bytes // (1024 * 1024)}MB")
            if getattr(w_item, "exclude_expired", True):
                meta_parts.append("过滤死链")
            if getattr(w_item, "auto_download", False):
                meta_parts.append("自动入队")
            kw_checked_ts = float(getattr(w_item, "last_checked", 0.0) or 0.0)
            meta_parts.append(f"上次检查：{format_relative_check_time(kw_checked_ts, empty='尚未检查')}")
            meta_lbl = QLabel(" · ".join(meta_parts), card)
            meta_lbl.setProperty("role", "muted")
            meta_lbl.setWordWrap(True)
            cl.addWidget(meta_lbl)

            if w_item.last_error:
                kw_err = QLabel(f"异常：{w_item.last_error}", card)
                kw_err.setObjectName("kwCardErrorLabel")
                kw_err.setWordWrap(True)
                kw_err.setStyleSheet(self._error_banner_qss())
                cl.addWidget(kw_err)

            act = QHBoxLayout()
            chk_btn = QPushButton("立即检查新资源", card)
            chk_btn.clicked.connect(lambda _c=False, wi=w_item: self._check_one_keyword(wi))
            act.addWidget(chk_btn)
            if w_item.unread_count > 0:
                view_btn = QPushButton(f"查看 / 下载新资源 ({w_item.unread_count})", card)
                view_btn.setProperty("tier", "primary")
                view_btn.clicked.connect(lambda _c=False, wi=w_item: self._inspect_keyword_hits(wi))
                act.addWidget(view_btn)
                read_btn = QPushButton("标为已读", card)
                read_btn.setProperty("tier", "ghost")
                read_btn.clicked.connect(lambda _c=False, wid=w_item.id: (self._kw_store.mark_read(wid), self.refresh_keywords()))
                act.addWidget(read_btn)
            act.addStretch(1)
            del_btn = QPushButton("删除", card)
            del_btn.setProperty("tier", "ghost")
            del_btn.clicked.connect(lambda _c=False, wid=w_item.id: (self._kw_store.remove(wid), self._kw_selected_ids.discard(wid), self.refresh_keywords()))
            act.addWidget(del_btn)
            cl.addLayout(act)
            self._kw_lay.addWidget(card)
            card.show()
        self._kw_lay.addStretch(1)
        self._sync_kw_sel_ui()
        self._refresh_kpis()

    def _check_one_keyword(self, watch: KeywordWatch) -> None:
        if self._shut:
            return
        sources = __getattr__("NetdiskSourceStore")(_settings.app_dir()).load()
        proxy = self._host.s.proxy_for("sites")
        self._host.toast_requested.emit(f"正在检查「{watch.keyword}」")

        def _work(stop):
            if stop():
                return None
            return __getattr__("check_keyword_watch")(watch, sources, proxy=proxy)

        kw_wk = FnWorker(_work, abandon=True)
        self._kw_workers.append(kw_wk)
        QObject.connect(
            kw_wk,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, w=kw_wk: self._on_kw_checked(w, res, err),
            Qt.QueuedConnection,
        )
        kw_wk.start()

    def _check_all_keywords(self) -> None:
        if self._shut:
            return
        watches = [w for w in self._kw_store.load() if w.enabled]
        if not watches:
            self._host.toast_requested.emit("当前没有启用的关键词追更")
            return
        for w in watches[:8]:
            self._check_one_keyword(w)

    def _on_kw_checked(self, kw_wk: FnWorker, res, err) -> None:
        if kw_wk is not None:
            if kw_wk in self._kw_workers:
                self._kw_workers.remove(kw_wk)
            disconnect_all(kw_wk.done)
            release(kw_wk)
        if self._shut or not _is_qt_valid(self):
            return
        try:
            if err or not res:
                self._host.toast_requested.emit(f"关键词追更检查失败：{err}")
                return
            updated, added_n = res
            self._kw_store.upsert(updated)
            self.refresh_keywords()
            if added_n > 0:
                if getattr(updated, "auto_download", False) and updated.new_hits:
                    try:
                        best = __getattr__("NetdiskHit").from_dict(updated.new_hits[0])
                        admitted, _dup, _e = self._host.admit_text(best.admit_line())
                        if admitted:
                            self._host.toast_requested.emit(f"「{updated.keyword}」新增 {added_n} 条资源，已自动安排下载")
                            return
                    except Exception:
                        pass
                self._host.toast_requested.emit(f"「{updated.keyword}」新增 {added_n} 条资源")
            elif updated.last_error:
                self._host.toast_requested.emit(f"「{updated.keyword}」{updated.last_error}")
            else:
                self._host.toast_requested.emit(f"追更「{updated.keyword}」暂无新增资源")
        except RuntimeError:
            return

    def _inspect_keyword_hits(self, watch: KeywordWatch) -> None:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addWidget(QLabel(f"「{watch.keyword}」本次发现 {len(watch.new_hits)} 条新网盘资源：", panel))
        for raw in watch.new_hits[:20]:
            try:
                hit = __getattr__("NetdiskHit").from_dict(raw)
            except ValueError:
                continue
            c = StudioCard(panel, padding=(10, 8, 10, 8), spacing=4)
            cl = c.body_layout()
            cl.addWidget(QLabel(f"[{hit.platform_label}] {hit.title}", c))
            row = QHBoxLayout()
            pwd_lbl = QLabel(f"提取码：{hit.password or '无'}", c)
            pwd_lbl.setProperty("role", "muted")
            row.addWidget(pwd_lbl, 1)
            dl_b = QPushButton("立即下载", c)
            dl_b.setProperty("tier", "primary")
            dl_b.clicked.connect(lambda _c=False, line=hit.admit_line(): self._admit_kw_line(line))
            row.addWidget(dl_b)
            cl.addLayout(row)
            lay.addWidget(c)
        lay.addStretch(1)
        self.inspect_requested.emit(f"追更新资源 · {watch.keyword}", panel)

    def _admit_kw_line(self, line: str) -> None:
        added, dup, errs = self._host.admit_text(line)
        if added:
            self._host.toast_requested.emit("已加入下载队列")
        elif dup:
            self._host.toast_requested.emit("该资源已在下载队列中")
        elif errs:
            self._host.toast_requested.emit(errs[0])

    def _set_filter(self, k: str) -> None:
        self._filter = k
        for key, b in self._f_btns.items():
            b.setChecked(key == k)
        self.refresh()

    def _sync_sub_sel_ui(self) -> None:
        valid = set(self._sub_checks.keys())
        self._sub_selected_keys.intersection_update(valid)
        n = len(self._sub_selected_keys)
        self.sub_sel_lbl.setText(f"已选 {n} 个订阅")
        self.sub_sel_all_cb.blockSignals(True)
        self.sub_sel_all_cb.setChecked(bool(valid) and n == len(valid))
        self.sub_sel_all_cb.blockSignals(False)

    def _on_sub_check(self, key: str, checked: bool) -> None:
        if checked:
            self._sub_selected_keys.add(key)
        else:
            self._sub_selected_keys.discard(key)
        self._sync_sub_sel_ui()

    def _toggle_select_all_subs(self) -> None:
        on = self.sub_sel_all_cb.isChecked()
        for key, cb in self._sub_checks.items():
            cb.blockSignals(True)
            cb.setChecked(on)
            cb.blockSignals(False)
            if on:
                self._sub_selected_keys.add(key)
            else:
                self._sub_selected_keys.discard(key)
        self._sync_sub_sel_ui()

    def _update_selected_subs(self) -> None:
        if self._shut:
            return
        keys = list(self._sub_selected_keys)
        if not keys:
            self._host.toast_requested.emit("选择要更新的订阅")
            return
        n = self._host.run_subscriptions_update(keys, auto=False)
        if n:
            self._begin_refresh(keys)
        self._host.toast_requested.emit(f"已将 {n} 个选中订阅加入更新队列" if n else "所选订阅已在队列中")

    def _pause_selected_subs(self, paused: bool) -> None:
        keys = list(self._sub_selected_keys)
        if not keys:
            self._host.toast_requested.emit("选择要操作的订阅")
            return
        n = self._host.subs.set_paused(keys, paused)
        if n:
            self._host.subs.save()
        self._host.subscriptions_changed.emit()
        self._host.toast_requested.emit(f"已{'暂停' if paused else '恢复'} {n} 个订阅")

    def _remove_sub_keys(self, keys: list[str], *, confirm_multi: bool = True) -> None:
        targets = [k for k in (keys or ()) if k]
        if not targets:
            self._host.toast_requested.emit("选择要删除的订阅")
            return
        if confirm_multi and len(targets) > 1:
            if not studio_confirm(
                self,
                "批量移除订阅",
                f"确定移除选中的 {len(targets)} 个订阅？（不会删除本地已下载作品）",
                ok_text="确认移除",
                cancel_text="取消",
                danger=True,
                default_ok=False,
            ):
                return
        n = self._host.subs.remove(targets)
        self._sub_selected_keys.difference_update(targets)
        for k in targets:
            self._refreshing_keys.discard(k)
            self._refresh_errors.pop(k, None)
            self._refresh_state.pop(k, None)
        self._host.subscriptions_changed.emit()
        self._host.toast_requested.emit(f"已移除 {n} 个订阅" if n else "未移除任何订阅")

    def _delete_selected_subs(self) -> None:
        self._remove_sub_keys(list(self._sub_selected_keys), confirm_multi=True)

    def _on_sub_card_menu(self, card: QWidget, s, pos) -> None:
        m = QMenu(card)
        m.addAction("立即更新", lambda: self._update_one(s.key))
        m.addAction("单独配置 / 换链", lambda: self._open_sub_drawer(s))
        m.addAction(
            "恢复自动检查" if s.paused else "暂停自动检查",
            lambda: (self._host.subs.set_paused([s.key], not s.paused), self._host.subs.save(), self._host.subscriptions_changed.emit()),
        )
        m.addSeparator()
        m.addAction("移除此订阅", lambda: self._remove_sub_keys([s.key], confirm_multi=False))
        m.exec(card.mapToGlobal(pos))
        m.deleteLater()

    def _grid_cols(self) -> int:
        w = max(self.width(), self._grid_host.width())
        if w >= 1460:
            return 4
        if w >= 1060:
            return 3
        if w >= 660:
            return 2
        return 1

    def _reflow_grid_cards(self, cols: int) -> None:
        if not self._sub_cards:
            return
        while self._grid.count():
            self._grid.takeAt(0)
        for r in range(self._grid.rowCount()):
            self._grid.setRowStretch(r, 0)
        for idx, card in enumerate(self._sub_cards):
            self._grid.addWidget(card, idx // cols, idx % cols)
            card.show()
        rows_n = (len(self._sub_cards) + cols - 1) // cols
        self._grid.setRowStretch(rows_n, 1)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        cols = self._grid_cols()
        if cols != self._creator_cols and self._sub_cards:
            self._creator_cols = cols
            self._reflow_grid_cards(cols)

    def refresh(self) -> None:
        if self._shut or not _is_qt_valid(self):
            return
        subs_store = getattr(self._host, "subs", None)
        if subs_store is None or bool(getattr(self._host, "subs_loading", False)):
            self._initial_loading = True
            self.creators_content_stack.setCurrentWidget(self.loading_skeleton)
            return
        self._initial_loading = False
        self.creators_content_stack.setCurrentWidget(self._creators_scroll)
        new_counts = {}
        if self._host.library is not None:
            try:
                new_counts = self._host.library.new_counts()
            except Exception:
                pass

        subs = list(subs_store)
        self._sync_subscription_states(subs)
        self._sync_refresh_progress_ui()
        if hasattr(self, "retry_failed_btn"):
            self.retry_failed_btn.setEnabled(bool(self.failed_subscription_keys()))

        shown = []
        sig_items = []
        for s in subs:
            n_new = int(new_counts.get(s.key, 0) or 0)
            is_failed = self._is_sub_failed(s)
            if self._filter == "new" and n_new <= 0:
                continue
            if self._filter == "failed" and not is_failed:
                continue
            if self._filter == "paused" and not s.paused:
                continue
            shown.append((s, n_new))
            lr_ts = float(getattr(s, "last_run", 0) or 0)
            ok_ts = self.last_success_at_for(s)
            sig_items.append((
                s.key,
                s.name or s.ident or s.url,
                n_new,
                bool(s.paused),
                int(getattr(s, "fail_streak", 0) or 0),
                lr_ts,
                ok_ts,
                format_relative_check_time(lr_ts, empty="尚未检查"),
                format_relative_check_time(ok_ts, empty="尚未成功"),
                self.refresh_state_for(s),
                self.failure_reason_for(s),
                int(getattr(s, "interval_hours", 0) or 0),
                s.override_text() if hasattr(s, "override_text") else "",
            ))

        cols = self._grid_cols()
        cur_sig = (self._filter, studio_theme.name, tuple(sig_items))
        if cur_sig == self._last_creator_sig and self._sub_cards and shown:
            if cols != self._creator_cols:
                self._creator_cols = cols
                self._reflow_grid_cards(cols)
            self._sync_sub_sel_ui()
            self._refresh_kpis()
            return

        self._last_creator_sig = cur_sig
        self._creator_cols = cols
        self._sub_checks.clear()
        self._sub_cards.clear()
        while self._grid.count():
            it = self._grid.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        self._sub_batch_bar.setVisible(bool(shown))
        if not shown:
            self._sub_selected_keys.clear()
            empty = EmptyState(
                "暂无匹配的订阅",
                "粘贴创作者主页或播放列表链接以订阅更新。",
                icon_name="sync",
                action_text="输入订阅链接",
                on_action=self.add_edit.setFocus,
                secondary_text="导入订阅文件",
                on_secondary=self._import_txt,
                parent=self._grid_host,
            )
            self._grid.addWidget(empty, 0, 0, 1, cols)
            empty.show()
            self._refresh_kpis()
            return

        for _idx, (s, n_new) in enumerate(shown):
            card = self._build_sub_card(s, n_new)
            self._sub_cards.append(card)
        self._reflow_grid_cards(cols)
        self._sync_sub_sel_ui()
        self._refresh_kpis()

    def _build_sub_card(self, s, n_new: int) -> QFrame:
        card = StudioCard(self._grid_host, padding=(14, 12, 14, 12), spacing=8)
        card.setContextMenuPolicy(Qt.CustomContextMenu)
        card.customContextMenuRequested.connect(lambda pos, c=card, sub=s: self._on_sub_card_menu(c, sub, pos))
        cl = card.body_layout()

        top = QHBoxLayout()
        top.setSpacing(10)
        cb = QCheckBox(card)
        cb.setChecked(s.key in self._sub_selected_keys)
        cb.toggled.connect(lambda checked, k=s.key: self._on_sub_check(k, checked))
        self._sub_checks[s.key] = cb
        top.addWidget(cb)
        plat_short = PF.short(s.platform) if PF.is_known(s.platform) else s.platform[:2]
        top.addWidget(PlatformAvatar(s.platform, plat_short, card, size=34))

        info = QVBoxLayout()
        info.setSpacing(3)
        nr = QHBoxLayout()
        nr.setSpacing(6)
        name_lbl = QLabel(s.name or s.ident or s.url, card)
        nf = QFont(name_lbl.font())
        nf.setWeight(QFont.Weight.DemiBold)
        name_lbl.setFont(nf)
        nr.addWidget(name_lbl)
        if n_new > 0:
            nb = QPushButton(f"新 {n_new}", card)
            nb.setProperty("tier", "danger")
            nb.setCursor(Qt.PointingHandCursor)
            nb.clicked.connect(lambda _c=False, k=s.key: self.open_library_new.emit(k))
            nr.addWidget(nb)
        state = self.refresh_state_for(s)
        if state == "refreshing":
            nr.addWidget(StatusBadge("更新中", "accent", card))
        elif s.paused:
            nr.addWidget(StatusBadge("已暂停", "warn", card))
        elif self._is_sub_failed(s):
            streak = int(getattr(s, "fail_streak", 0) or 0)
            badge_txt = f"异常 ×{streak}" if streak else "刷新异常"
            nr.addWidget(StatusBadge(badge_txt, "err", card))
        nr.addStretch(1)
        info.addLayout(nr)

        iv = interval_text(int(getattr(s, "interval_hours", 0) or 0))
        lr_ts = float(getattr(s, "last_run", 0.0) or 0.0)
        lr_str = format_relative_check_time(lr_ts, empty="尚未检查")
        ok_ts = self.last_success_at_for(s)
        ok_str = format_relative_check_time(ok_ts, empty="尚未成功")
        parts = [
            f"{PF.label(s.platform) if PF.is_known(s.platform) else s.platform}",
            f"周期：{iv}",
            f"上次检查：{lr_str}",
            f"上次成功：{ok_str}",
        ]
        ov = s.override_text() if hasattr(s, "override_text") else ""
        if ov:
            parts.append(ov)
        sub_lbl = QLabel(" · ".join(parts), card)
        sub_lbl.setProperty("role", "muted")
        sub_lbl.setWordWrap(True)
        info.addWidget(sub_lbl)
        top.addLayout(info, 1)
        cl.addLayout(top)

        reason = self.failure_reason_for(s)
        if reason:
            err_lbl = QLabel(f"失败原因：{reason}", card)
            err_lbl.setObjectName("subCardErrorLabel")
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet(self._error_banner_qss())
            cl.addWidget(err_lbl)

        foot = QHBoxLayout()
        upd = QPushButton("立即更新", card)
        upd.setProperty("pill", True)
        upd.setCursor(Qt.PointingHandCursor)
        upd.clicked.connect(lambda _c=False, k=s.key: self._update_one(k))
        cfg = QPushButton("单独配置 / 换链", card)
        cfg.setProperty("tier", "ghost")
        cfg.clicked.connect(lambda _c=False, sub=s: self._open_sub_drawer(sub))
        rm = QPushButton("删除", card)
        rm.setProperty("tier", "ghost")
        rm.clicked.connect(lambda _c=False, k=s.key: self._remove_sub_keys([k], confirm_multi=False))
        foot.addWidget(rm)
        foot.addStretch(1)
        foot.addWidget(cfg)
        foot.addWidget(upd)
        cl.addLayout(foot)
        return card

    def _add_subscription(self) -> None:
        url = self.add_edit.text().strip()
        if not url:
            return
        why = subscribe_problem(url)
        if why:
            self._host.toast_requested.emit(f"无法订阅：{why}")
            return
        sub, created = self._host.subs.add(url)
        if sub is None:
            self._host.toast_requested.emit("仅支持创作者主页 / 播放列表 / 合集链接")
            return
        self.add_edit.clear()
        self._host.subscriptions_changed.emit()
        self._host.toast_requested.emit(f"已加入订阅：{sub.name}" if created else "该主页已在订阅列表中")

    def _update_one(self, key: str) -> None:
        if self._shut:
            return
        n = self._host.run_subscriptions_update([key], auto=False)
        if n:
            self._begin_refresh([key])
        self._host.toast_requested.emit("已加入更新队列" if n else "该订阅已在队列中")

    def _update_all(self) -> None:
        if self._shut:
            return
        active_keys = [s.key for s in list(self._host.subs) if not getattr(s, "paused", False)]
        n = self._host.run_subscriptions_update(None, auto=False)
        if n and active_keys:
            self._begin_refresh(active_keys)
        self._host.toast_requested.emit(f"已提交 {n} 个订阅进入更新队列" if n else "所有有效订阅已在队列中")

    def retry_failed_subscriptions(self) -> int:
        """Retry all non-paused failed subscriptions through the refresh state machine."""
        if self._shut:
            return 0
        failed_keys = self.failed_subscription_keys(include_paused=False)
        if not failed_keys:
            paused_failed = self.failed_subscription_keys(include_paused=True)
            if paused_failed:
                self._host.toast_requested.emit("失败订阅均已暂停，请先恢复后再重试")
            else:
                self._host.toast_requested.emit("当前没有失败订阅需要重试")
            return 0
        n = self._host.run_subscriptions_update(failed_keys, auto=False)
        if n:
            self._begin_refresh(failed_keys)
            self._host.toast_requested.emit(f"已重新提交 {n} 个失败订阅")
        else:
            self._host.toast_requested.emit("失败订阅已在更新队列中")
        return int(n or 0)

    def _retry_failed_subscriptions(self) -> None:
        self.retry_failed_subscriptions()

    # ------------------------------------------------------------------ import / export
    @staticmethod
    def _detect_format_from_path(path: Path, fmt: str | None = None) -> str:
        if fmt and fmt != "auto":
            return fmt.lower().strip()
        if path.suffix.lower() == ".json":
            return "json"
        return "auto"

    def _read_import_file_checked(self, path: str | Path) -> tuple[str, str]:
        p = Path(os.fspath(path))
        st = p.stat()
        if st.st_size > IMPORT_MAX_BYTES:
            raise ValueError(f"文件过大（上限 {IMPORT_MAX_BYTES // (1024 * 1024)} MB）")
        text = p.read_text(encoding="utf-8-sig", errors="replace")
        return text, self._detect_format_from_path(p)

    def preflight_import_text(self, text: str, *, fmt: str = "auto") -> ImportPreflightReport:
        return preflight_subscription_import(text, list(self._host.subs), fmt=fmt)

    def preflight_import_file(self, path: str | Path) -> ImportPreflightReport:
        text, fmt = self._read_import_file_checked(path)
        return self.preflight_import_text(text, fmt=fmt)

    def import_text(self, text: str, *, fmt: str = "auto", dry_run: bool = False) -> ImportCommitResult:
        res = commit_subscription_import(self._host.subs, text, fmt=fmt, dry_run=dry_run)
        if dry_run:
            return res
        if res.ok:
            if res.added > 0:
                self._host.subscriptions_changed.emit()
            self._host.toast_requested.emit(
                f"导入完成：新增 {res.added} 条 · 跳过重复 {res.skipped_dup} 条 · 无效 {res.invalid} 条"
            )
        elif res.rolled_back:
            self._host.toast_requested.emit(
                f"导入已回滚（{res.error}）：新增 0 条 · 跳过重复 {res.skipped_dup} 条 · 无效 {res.invalid} 条"
            )
        else:
            self._host.toast_requested.emit(f"导入失败：{res.error}")
        return res

    def import_from_file(self, path: str | Path, *, dry_run: bool = False) -> ImportCommitResult:
        try:
            text, fmt = self._read_import_file_checked(path)
        except Exception as exc:
            err = str(exc)
            self._host.toast_requested.emit(f"导入失败：{err}")
            return ImportCommitResult(ok=False, added=0, skipped_dup=0, invalid=0, rolled_back=False, error=err)
        return self.import_text(text, fmt=fmt, dry_run=dry_run)

    def _import_txt(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "导入订阅列表",
            "",
            "订阅列表 (*.txt *.json);;文本文件 (*.txt);;JSON 文件 (*.json)",
        )
        if not path:
            return
        self.import_from_file(path, dry_run=False)

    def _preflight_import_file_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "预检导入文件",
            "",
            "订阅列表 (*.txt *.json);;文本文件 (*.txt);;JSON 文件 (*.json)",
        )
        if not path:
            return
        try:
            report = self.preflight_import_file(path)
        except Exception as exc:
            self._host.toast_requested.emit(f"预检失败：{exc}")
            return
        self._open_import_preflight_drawer(Path(path), report)

    def _open_import_preflight_drawer(self, path: Path, report: ImportPreflightReport) -> None:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        summary = QLabel(
            f"文件：{path.name}（{report.fmt.upper()}）\n"
            f"可新增 {report.would_add} 条 · 跳过重复 {report.skipped_dup} 条 · 无效 {report.invalid} 条",
            panel,
        )
        summary.setWordWrap(True)
        lay.addWidget(summary)

        if report.parse_error:
            err_lbl = QLabel(f"解析错误：{report.parse_error}", panel)
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet(self._error_banner_qss())
            lay.addWidget(err_lbl)
        elif report.invalid_entries:
            lines = [f"• {e.raw[:48]} — {e.reason}" for e in report.invalid_entries[:8]]
            inv_lbl = QLabel("无效条目示例：\n" + "\n".join(lines), panel)
            inv_lbl.setProperty("role", "muted")
            inv_lbl.setWordWrap(True)
            lay.addWidget(inv_lbl)

        if not report.parse_error and report.would_add > 0:
            commit_btn = QPushButton(f"确认导入 ({report.would_add})", panel)
            commit_btn.setProperty("tier", "primary")
            commit_btn.clicked.connect(lambda: self.import_from_file(path, dry_run=False))
            lay.addWidget(commit_btn)

        lay.addStretch(1)
        self.inspect_requested.emit("导入预检结果", panel)

    def export_to_file(self, path: str | Path, *, fmt: str | None = None) -> int:
        """Atomically export subscriptions as TXT or JSON using owned temp + flush + fsync + os.replace."""
        dst = Path(os.fspath(path))
        eff_fmt = (fmt or ("json" if dst.suffix.lower() == ".json" else "txt")).lower().strip()
        subs = list(self._host.subs)
        content = export_subscriptions_json(subs) if eff_fmt == "json" else export_text(subs)
        store_path = getattr(getattr(self._host, "subs", None), "path", None)
        protected = (store_path,) if store_path is not None else ()
        atomic_write_export_text(dst, content, encoding="utf-8", protected_paths=protected)
        return len(subs)

    def _export_txt(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "导出订阅列表",
            "subscriptions.txt",
            "文本文件 (*.txt);;JSON 文件 (*.json)",
        )
        if not path:
            return
        try:
            n = self.export_to_file(path)
            self._host.toast_requested.emit(f"已导出 {n} 条订阅")
        except Exception as exc:
            self._host.toast_requested.emit(f"导出失败：{exc}")

    def _export_json(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "导出 JSON 订阅列表",
            "subscriptions_export.json",
            "JSON 文件 (*.json)",
        )
        if not path:
            return
        try:
            n = self.export_to_file(path, fmt="json")
            self._host.toast_requested.emit(f"已导出 {n} 条订阅 (JSON)")
        except Exception as exc:
            self._host.toast_requested.emit(f"导出失败：{exc}")

    # ------------------------------------------------------------------ detail drawer
    def _open_sub_drawer(self, s) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        # Status & sync diagnostics card (shows preserved last_success_at + full failure reason)
        status_card = StudioCard(w, padding=(12, 10, 12, 10), spacing=6)
        sc_lay = status_card.body_layout()
        st_top = QHBoxLayout()
        st_top.setSpacing(8)
        st_title = QLabel("同步状态", status_card)
        st_title.setProperty("role", "section")
        st_top.addWidget(st_title)
        state = self.refresh_state_for(s)
        if state == "refreshing":
            st_top.addWidget(StatusBadge("更新中", "accent", status_card))
        elif s.paused:
            st_top.addWidget(StatusBadge("已暂停", "warn", status_card))
        elif self._is_sub_failed(s):
            streak = int(getattr(s, "fail_streak", 0) or 0)
            st_top.addWidget(StatusBadge(f"异常 ×{streak}" if streak else "刷新异常", "err", status_card))
        else:
            st_top.addWidget(StatusBadge("正常", "ok", status_card))
        st_top.addStretch(1)
        sc_lay.addLayout(st_top)

        ok_ts = self.last_success_at_for(s)
        if ok_ts > 0:
            ok_rel = format_relative_check_time(ok_ts, empty="尚未成功")
            ok_abs = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ok_ts))
            ok_str = f"{ok_rel}（{ok_abs}）" if ok_rel != ok_abs else ok_abs
        else:
            ok_str = "尚未成功"
        ok_lbl = QLabel(f"上次成功：{ok_str}", status_card)
        ok_lbl.setObjectName("subDrawerLastSuccessLabel")
        ok_lbl.setProperty("role", "muted")
        sc_lay.addWidget(ok_lbl)

        lr_ts = float(getattr(s, "last_run", 0.0) or 0.0)
        if lr_ts > 0:
            lr_rel = format_relative_check_time(lr_ts, empty="尚未检查")
            lr_abs = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(lr_ts))
            lr_str = f"{lr_rel}（{lr_abs}）" if lr_rel != lr_abs else lr_abs
            lr_lbl = QLabel(f"上次检查：{lr_str}", status_card)
            lr_lbl.setObjectName("subDrawerLastCheckLabel")
            lr_lbl.setProperty("role", "muted")
            sc_lay.addWidget(lr_lbl)

        reason = self.failure_reason_for(s)
        if reason:
            err_lbl = QLabel(f"失败原因：{reason}", status_card)
            err_lbl.setObjectName("subDrawerErrorLabel")
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet(self._error_banner_qss())
            sc_lay.addWidget(err_lbl)
            retry_one_btn = QPushButton("重试此订阅", status_card)
            retry_one_btn.setProperty("pill", True)
            retry_one_btn.setCursor(Qt.PointingHandCursor)
            retry_one_btn.clicked.connect(lambda _c=False, k=s.key: self._update_one(k))
            sc_lay.addWidget(retry_one_btn)

        lay.addWidget(status_card)

        name_edit = QLineEdit(s.name or "", w)
        lay.addWidget(QLabel("自定义名称", w))
        lay.addWidget(name_edit)

        relink_edit = QLineEdit(s.url, w)
        lay.addWidget(QLabel("订阅链接（失效时可更换）", w))
        lay.addWidget(relink_edit)

        iv_spin = QSpinBox(w)
        iv_spin.setRange(0, 168)
        iv_spin.setValue(int(getattr(s, "interval_hours", 0) or 0))
        lay.addWidget(QLabel("检查周期（小时，0 为跟随全局）", w))
        lay.addWidget(iv_spin)

        def _tri_combo(cur_val: bool | None) -> QComboBox:
            cb = QComboBox(w)
            cb.addItem("跟随全局设置", None)
            cb.addItem("开启", True)
            cb.addItem("关闭", False)
            cb.setCurrentIndex(1 if cur_val is True else (2 if cur_val is False else 0))
            return cb

        lay.addWidget(QLabel("此订阅的下载设置", w))
        img_cb = _tri_combo(s.images)
        vid_cb = _tri_combo(s.videos)
        cap_cb = _tri_combo(s.captions)
        ov_row = QHBoxLayout()
        ov_row.addWidget(QLabel("图片:", w))
        ov_row.addWidget(img_cb, 1)
        ov_row.addWidget(QLabel("视频:", w))
        ov_row.addWidget(vid_cb, 1)
        lay.addLayout(ov_row)

        qh_cb = QComboBox(w)
        qh_cb.addItem("画质跟随全局", None)
        for qh in QUALITY_HEIGHTS:
            qh_cb.addItem(quality_label(qh), qh)
        if s.max_height is not None:
            idx = qh_cb.findData(int(s.max_height))
            if idx >= 0:
                qh_cb.setCurrentIndex(idx)
        max_spin = QSpinBox(w)
        max_spin.setRange(0, 5000)
        max_spin.setSpecialValueText("全部 (不限)")
        max_spin.setValue(int(s.max_items or 0))
        ov2 = QHBoxLayout()
        ov2.addWidget(qh_cb, 1)
        ov2.addWidget(QLabel("最多:", w))
        ov2.addWidget(max_spin)
        lay.addLayout(ov2)

        cap_row = QHBoxLayout()
        cap_row.addWidget(QLabel("保存文案:", w))
        cap_row.addWidget(cap_cb, 1)
        lay.addLayout(cap_row)

        cb_paused = QCheckBox("暂停本订阅的自动检查", w)
        cb_paused.setChecked(bool(s.paused))
        lay.addWidget(cb_paused)

        cb_notify = QCheckBox("失败或发现新内容时发送托盘/弹窗提醒", w)
        cb_notify.setChecked(bool(getattr(s, "notify", True)))
        lay.addWidget(cb_notify)

        save_btn = QPushButton("保存修改", w)
        save_btn.setProperty("tier", "primary")

        def _save():
            s.name = name_edit.text().strip() or s.name
            new_url = relink_edit.text().strip()
            if new_url and new_url != s.url:
                old_key, err = self._host.subs.relink(s, new_url, save=False)
                if err:
                    self._host.toast_requested.emit(f"换链失败：{err}")
                    return
                if old_key and old_key != s.key:
                    if old_key in self._last_success_at:
                        self._last_success_at[s.key] = self._last_success_at.pop(old_key)
                        self._save_refresh_state()
                    if self._host.library is not None:
                        try:
                            self._host.library.rename_src(old_key, s.key)
                        except Exception:
                            pass
            self._host.subs.set_override(
                [s.key],
                img_cb.currentData(),
                vid_cb.currentData(),
                qh_cb.currentData(),
                max_items=int(max_spin.value()) or None,
                captions=cap_cb.currentData(),
            )
            self._host.subs.set_interval([s.key], iv_spin.value())
            self._host.subs.set_paused([s.key], cb_paused.isChecked())
            self._host.subs.set_notify([s.key], cb_notify.isChecked())
            self._host.subs.save()
            self._host.subscriptions_changed.emit()
            self._host.toast_requested.emit("订阅设置已更新")

        save_btn.clicked.connect(_save)
        lay.addWidget(save_btn)

        del_btn = QPushButton("移除此订阅", w)
        del_btn.setProperty("tier", "danger")

        def _remove():
            self._host.subs.remove([s.key])
            win = self.window()
            if hasattr(win, "drawer"):
                win.drawer.dismiss()
                win.drawer.clear_body()
            self._host.subscriptions_changed.emit()
            self._host.toast_requested.emit("已移除订阅")

        del_btn.clicked.connect(_remove)
        lay.addWidget(del_btn)
        self._active_drawer_key = s.key
        self._drawer_panel_ref = weakref.ref(w)
        self.inspect_requested.emit(f"订阅配置 · {s.name or s.ident}", w)
