"""The single-point policy gate of built-in BT (v0.44 revival).

Every BT boundary (scheduler admission / retirement, engine lookup, the worker, the native session factory, the
resource metadata probes, the input analysis) asks this module only:

* gate closed (``Settings.bt_enabled`` False, or the settings cannot be read): the historical retirement behaviour -
  BT records and magnet links are refused with :data:`BT_REMOVED_MESSAGE`, no native import, no side effect;
* gate open: BT downloads and metadata probing run on libtorrent.  :func:`require_bt_available` additionally demands
  the component itself (``importlib.util.find_spec``), so a missing wheel is a clear install hint, never a crash.

:func:`override_bt_enabled` is a process-wide override (tests / diagnostics); ``None`` restores the settings-driven
default.  Pure magnet parsing (``core.torrent_meta`` / ``core.router``) stays available whatever the gate says.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import stat
import sys
import threading
import time

BT_REMOVED_MESSAGE = "内置 BT 未开启。可在资源搜索「更多 → 启用内置 BT 下载」开启，或复制磁力交给外部 BT 客户端下载。"
BT_MISSING_COMPONENT_MESSAGE = "当前版本不含内置 BT 组件（精简版），可使用完整版或复制磁力交给外部 BT 客户端下载。"

_MISSING_UNTIL_TTL_S = 0.5
_CACHE_LOCK = threading.Lock()
_OVERRIDE: bool | None = None
# The gate sits on hot paths (every queued task of every scheduler tick, every bulk claim): the settings read is
# cached by the file's (path, mtime_ns, size) plus a short missing_until_ttl when settings.json does not yet exist.
_cached_settings = None
_cached_stamp: tuple | None = None
_cached_enabled: bool | None = None
_cached_path: str | None = None
_missing_until: float = 0.0


def invalidate_bt_cache() -> None:
    """Drop the cached settings.json probe so the next ``bt_enabled()`` re-stats disk immediately."""
    global _cached_settings, _cached_stamp, _cached_enabled, _cached_path, _missing_until
    with _CACHE_LOCK:
        _cached_settings = None
        _cached_stamp = None
        _cached_enabled = None
        _cached_path = None
        _missing_until = 0.0


def override_bt_enabled(value: bool | None) -> None:
    """Force the gate process-wide: True / False override the setting, None restores the Settings-driven default."""
    global _OVERRIDE, _cached_settings, _cached_stamp, _cached_enabled, _cached_path, _missing_until
    with _CACHE_LOCK:
        _OVERRIDE = None if value is None else bool(value)
        _cached_settings = None
        _cached_stamp = None
        _cached_enabled = None
        _cached_path = None
        _missing_until = 0.0


def bt_enabled() -> bool:
    """Whether built-in BT is enabled: the override first, else ``Settings.load().bt_enabled`` (lazy read, cached
    by the settings file's (path, mtime_ns, size) and a bounded missing-file TTL).  Never raises - any settings
    failure reads as closed (False).  The libtorrent component is NOT checked here (:func:`require_bt_available`
    owns that): an open gate without the wheel still admits tasks, and the engine boundary reports the install hint."""
    ov = _OVERRIDE
    if ov is not None:
        return ov
    global _cached_settings, _cached_stamp, _cached_enabled, _cached_path, _missing_until
    try:
        from .legacy_names import profile_directory
        from .settings import Settings

        # app_dir() would create the profile: a helper process must not, or a first start could not migrate into it
        f = profile_directory() / "settings.json"
        path_str = str(f)
        now_m = time.monotonic()
        with _CACHE_LOCK:
            if _cached_path != path_str:
                _cached_settings = None
                _cached_stamp = None
                _cached_enabled = None
                _cached_path = path_str
                _missing_until = 0.0
            elif _missing_until > 0.0 and now_m < _missing_until and _cached_enabled is not None:
                return _cached_enabled

        try:
            st = f.stat()
            if not stat.S_ISREG(st.st_mode):
                with _CACHE_LOCK:
                    if _cached_path == path_str:
                        _missing_until = 0.0
                return False
            stamp = (path_str, st.st_mtime_ns, st.st_size)
            is_missing = False
        except OSError:
            if not f.parent.is_dir():
                default_val = bool(Settings.__dataclass_fields__["bt_enabled"].default)
                with _CACHE_LOCK:
                    if _cached_path == path_str:
                        _cached_settings = None
                        _cached_stamp = (path_str, None, None)
                        _cached_enabled = default_val
                        _missing_until = time.monotonic() + _MISSING_UNTIL_TTL_S
                return default_val
            stamp = (path_str, None, None)
            is_missing = True

        with _CACHE_LOCK:
            if _cached_settings is not None and stamp == _cached_stamp:
                val = bool(_cached_settings.bt_enabled)
                if is_missing:
                    _missing_until = time.monotonic() + _MISSING_UNTIL_TTL_S
                else:
                    _missing_until = 0.0
                return val

        s = Settings.load()
        val = bool(s.bt_enabled)
        with _CACHE_LOCK:
            if _cached_path == path_str:
                _cached_settings = s
                _cached_stamp = stamp
                _cached_enabled = val
                _missing_until = (time.monotonic() + _MISSING_UNTIL_TTL_S) if is_missing else 0.0
        return val
    except Exception:  # noqa: BLE001 - a damaged / locked settings file closes the gate, never crashes a caller
        return False


def bt_disabled_reason(spec) -> str:
    """Recognize historical BT records and magnet URLs (a spec, a Route or a plain platform key).  Gate open: ''
    (BT rows are ordinary tasks again, never retired).  Gate closed: the retirement message, without native
    imports; the settings read is the cached one of :func:`bt_enabled`."""
    platform = getattr(spec, "platform", spec)
    platform = getattr(platform, "value", platform)
    if platform != "bt":
        url = getattr(spec, "url", "")
        if not (isinstance(url, str) and url.lstrip().lower().startswith("magnet:")):
            return ""
    if bt_enabled():
        return ""
    return BT_REMOVED_MESSAGE


def require_bt_available() -> None:
    """Gate closed -> UnsupportedError(BT_REMOVED_MESSAGE); gate open but libtorrent absent ->
    UnsupportedError(the install hint); gate open with the component -> silent pass."""
    from .errors import UnsupportedError

    if not bt_enabled():
        raise UnsupportedError(BT_REMOVED_MESSAGE)
    if importlib.util.find_spec("libtorrent") is None:
        raise UnsupportedError(BT_MISSING_COMPONENT_MESSAGE)


def require_download_supported(spec) -> None:
    if bt_disabled_reason(spec):
        require_bt_available()


def bt_component_present() -> bool:
    """Detect whether the libtorrent binary component exists on disk without triggering sys.meta_path imports."""
    if getattr(sys, "frozen", False):
        raw_base = getattr(sys, "_MEIPASS", None)
        if not raw_base:
            return False
        base = Path(raw_base)
        if not base.is_dir():
            return False
        lt_dir = base / "libtorrent"
        return bool(
            (lt_dir.is_dir() and any(lt_dir.glob("*.pyd")))
            or any(base.glob("libtorrent*.pyd"))
            or (lt_dir.is_dir() and any(lt_dir.glob("*.so")))
            or any(base.glob("libtorrent*.so"))
        )
    for entry in list(sys.path):
        if not entry:
            continue
        try:
            root = Path(entry)
            if not root.is_dir():
                continue
            lt_dir = root / "libtorrent"
            if lt_dir.is_dir() and (
                (lt_dir / "__init__.py").is_file()
                or any(lt_dir.glob("*.pyd"))
                or any(lt_dir.glob("*.so"))
            ):
                return True
            if any(root.glob("libtorrent*.pyd")) or any(root.glob("libtorrent*.so")):
                return True
        except OSError:
            continue
    return False


def _try_load_libtorrent() -> tuple[bool, str, str]:
    """Attempt to import libtorrent and verify required binding symbols without opening any network session."""
    try:
        import libtorrent as lt  # type: ignore[import-not-found]

        if not (
            callable(getattr(lt, "session", None))
            and callable(getattr(lt, "parse_magnet_uri", None))
        ):
            return False, "", "AttributeError: libtorrent missing required session/parse_magnet_uri bindings"
        lt.parse_magnet_uri("magnet:?xt=urn:btih:" + "ab" * 20)
        ver = str(getattr(lt, "__version__", "") or getattr(lt, "version", "") or "").strip()
        return True, ver, ""
    except Exception as exc:  # noqa: BLE001
        return False, "", f"{type(exc).__name__}: {exc}"


def bt_capability_status(*, force_load_probe: bool = False) -> dict[str, object]:
    """Report separated BT capability dimensions:

    - ``component_present``: whether libtorrent binary files exist in bundle/environment
    - ``component_loadable``: True/False when probed, or None when skipped because settings gate is closed
    - ``settings_enabled``: whether Settings.bt_enabled (or process override) is open
    - ``transfer_verified``: False for static/native-binding checks (live transfer is separate)
    - ``built_in_bt_download``: True iff settings_enabled, component_present, and component_loadable
    """
    enabled = bool(bt_enabled())
    present = bool(bt_component_present())
    if not present:
        return {
            "component_present": False,
            "component_loadable": False,
            "settings_enabled": enabled,
            "transfer_verified": False,
            "built_in_bt_download": False,
            "state": "missing" if enabled else "disabled",
            "version": "",
            "error": "",
        }
    if not enabled and not force_load_probe:
        return {
            "component_present": True,
            "component_loadable": None,
            "settings_enabled": False,
            "transfer_verified": False,
            "built_in_bt_download": False,
            "state": "disabled",
            "version": "",
            "error": "",
        }
    ok, ver, err = _try_load_libtorrent()
    ready = bool(enabled and ok)
    state = "ready" if ready else ("load_failed" if not ok else "disabled")
    return {
        "component_present": True,
        "component_loadable": bool(ok),
        "settings_enabled": enabled,
        "transfer_verified": False,
        "built_in_bt_download": ready,
        "state": state,
        "version": ver,
        "error": err,
    }


def bt_status_summary(cap: dict[str, object] | None = None) -> str:
    """Human-readable Chinese UI summary matching actual BT capability state."""
    info = cap if isinstance(cap, dict) else bt_capability_status()
    st = str(info.get("state") or "")
    if st == "ready":
        return "libtorrent 已就绪"
    if st == "load_failed":
        return "libtorrent 组件加载失败"
    if not info.get("settings_enabled"):
        return "内置 BT 未启用（组件已就绪）" if info.get("component_present") else "内置 BT 未启用"
    return "当前版本不含内置 BT 组件"
