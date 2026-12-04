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
import stat

BT_REMOVED_MESSAGE = "内置 BT 未开启。可在资源搜索「更多 → 启用内置 BT 下载」开启，或复制磁力交给外部 BT 客户端下载。"
BT_MISSING_COMPONENT_MESSAGE = "当前版本不含内置 BT 组件（精简版），可使用完整版或复制磁力交给外部 BT 客户端下载。"

_OVERRIDE: bool | None = None
# The gate sits on hot paths (every queued task of every scheduler tick, every bulk claim): the settings read is
# cached by the file's (path, mtime, size) - a save replaces settings.json atomically and invalidates it at once.
_cached_settings = None
_cached_stamp: tuple | None = None


def override_bt_enabled(value: bool | None) -> None:
    """Force the gate process-wide: True / False override the setting, None restores the Settings-driven default."""
    global _OVERRIDE, _cached_settings, _cached_stamp
    _OVERRIDE = None if value is None else bool(value)
    _cached_settings, _cached_stamp = None, None


def bt_enabled() -> bool:
    """Whether built-in BT is enabled: the override first, else ``Settings.load().bt_enabled`` (lazy read, cached
    by the settings file's stamp).  Never raises - any settings failure reads as closed (False).  The libtorrent
    component is NOT checked here (:func:`require_bt_available` owns that): an open gate without the wheel still
    admits tasks, and the engine boundary reports the install hint."""
    if _OVERRIDE is not None:
        return _OVERRIDE
    global _cached_settings, _cached_stamp
    try:
        from .legacy_names import profile_directory
        from .settings import Settings

        # app_dir() would create the profile: a helper process must not, or a first start could not migrate into it
        f = profile_directory() / "settings.json"
        try:
            st = f.stat()
            if not stat.S_ISREG(st.st_mode):
                return False
            stamp = (str(f), st.st_mtime_ns, st.st_size)
        except OSError:
            if not f.parent.is_dir():
                return bool(Settings.__dataclass_fields__["bt_enabled"].default)
            stamp = (str(f), None, None)
        if _cached_settings is not None and stamp == _cached_stamp:
            return bool(_cached_settings.bt_enabled)
        s = Settings.load()
        _cached_settings, _cached_stamp = s, stamp
        return bool(s.bt_enabled)
    except Exception:  # noqa: BLE001 - a damaged / locked settings file closes the gate, never crashes a caller
        return False


def bt_disabled_reason(spec) -> str:
    """Recognize historical BT records and magnet URLs (a spec, a Route or a plain platform key).  Gate open: ''
    (BT rows are ordinary tasks again, never retired).  Gate closed: the retirement message, without native
    imports; the settings read is the cached one of :func:`bt_enabled`."""
    if bt_enabled():
        return ""
    platform = getattr(spec, "platform", spec)
    platform = getattr(platform, "value", platform)
    url = getattr(spec, "url", "")
    return BT_REMOVED_MESSAGE if platform == "bt" or (
        isinstance(url, str) and url.lstrip().lower().startswith("magnet:")) else ""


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
