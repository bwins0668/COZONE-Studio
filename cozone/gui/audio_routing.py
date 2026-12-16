"""Keep QtMultimedia ``QAudioOutput`` instances aligned with the OS default audio device.

In Qt 6 (including the FFmpeg backend on Windows / macOS / Linux), constructing
``QAudioOutput(parent)`` snapshots ``QMediaDevices.defaultAudioOutput()`` once.
When a user plugs or unplugs headphones or switches the system sound output
while COZONE is already running, existing players stay pinned to the old
endpoint until the process restarts.

This module lazily binds a single per-application ``QMediaDevices`` observer on
first real ``QAudioOutput`` registration so cold boot, ``--selfcheck``, builds
without ``QtMultimedia``, and lightweight unit-test audio stubs incur zero
overhead.
"""
from __future__ import annotations

from dataclasses import dataclass
import functools
import logging
import re
from typing import Any
import weakref

from PySide6.QtCore import QCoreApplication, QObject, QTimer, Qt

try:
    from shiboken6 import isValid as _shiboken_is_valid
except Exception:  # noqa: BLE001
    _shiboken_is_valid = None

logger = logging.getLogger(__name__)

_SETTLE_DELAY_MS = 250
_VOLUME_EPSILON = 1e-6

_USB_DAC_SUBSTRINGS: tuple[str, ...] = (
    "xduoo",
    "xmos",
    "usb audio",
    "usb dac",
    "es9038",
    "es9039",
    "ak4499",
    "fiio",
    "topping",
    "smsl",
    "s.m.s.l",
    "ifi audio",
    "chord",
    "schiit",
    "denafrips",
    "gustard",
    "singxer",
    "shanling",
    "hiby",
    "cayin",
    "questyle",
    "moondrop",
    "khadas",
    "ta-22",
    "ta22",
    "uac2",
)
_USB_DAC_WORD_RE = re.compile(r"\b(?:dac|ifi|xmos)\b", re.IGNORECASE)
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _is_alive(obj: Any) -> bool:
    if obj is None:
        return False
    if isinstance(obj, QObject) and _shiboken_is_valid is not None:
        try:
            return bool(_shiboken_is_valid(obj))
        except Exception:  # noqa: BLE001
            return False
    return True


def _supports_device_routing(audio_output: Any) -> bool:
    if not _is_alive(audio_output):
        return False
    return callable(getattr(audio_output, "device", None)) and callable(
        getattr(audio_output, "setDevice", None)
    )


def _load_media_devices_class() -> Any:
    try:
        from PySide6.QtMultimedia import QMediaDevices

        return QMediaDevices
    except Exception:  # noqa: BLE001
        return None


def _device_is_null(device: Any) -> bool:
    if device is None:
        return True
    is_null = getattr(device, "isNull", None)
    if callable(is_null):
        try:
            return bool(is_null())
        except RuntimeError:
            return True
    return False


def _device_id_bytes(device: Any) -> bytes:
    id_attr = getattr(device, "id", None)
    try:
        raw = id_attr() if callable(id_attr) else id_attr
    except RuntimeError:
        return b""
    if raw is None:
        return b""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw)
    if isinstance(raw, str):
        return raw.encode("utf-8", errors="replace")
    data_fn = getattr(raw, "data", None)
    if callable(data_fn):
        try:
            data = data_fn()
            if isinstance(data, (bytes, bytearray, memoryview)):
                return bytes(data)
        except RuntimeError:
            return b""
    try:
        return bytes(raw)
    except Exception:  # noqa: BLE001
        return repr(raw).encode("utf-8", errors="replace")


def _device_description(device: Any) -> str:
    desc_attr = getattr(device, "description", None)
    try:
        raw = desc_attr() if callable(desc_attr) else desc_attr
    except RuntimeError:
        return ""
    return str(raw or "")


def _device_signature(device: Any) -> tuple[bytes, str] | None:
    if _device_is_null(device):
        return None
    return (_device_id_bytes(device), _device_description(device))


def _device_id_to_str(id_bytes: bytes) -> str:
    if not id_bytes:
        return ""
    try:
        text = id_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return id_bytes.hex()
    if "\x00" in text:
        return id_bytes.hex()
    return text


def _is_usb_dac_label(name: str) -> bool:
    if not name:
        return False
    lowered = name.casefold()
    if any(token in lowered for token in _USB_DAC_SUBSTRINGS):
        return True
    return bool(_USB_DAC_WORD_RE.search(name))


def _device_preferred_sample_rate(device: Any) -> int:
    pref_fn = getattr(device, "preferredFormat", None)
    if callable(pref_fn):
        try:
            fmt = pref_fn()
            rate_fn = getattr(fmt, "sampleRate", None)
            if callable(rate_fn):
                rate = int(rate_fn())
                if rate > 0:
                    return rate
        except (RuntimeError, TypeError, ValueError):
            pass
    attr_rate = getattr(device, "preferred_sample_rate", None)
    if attr_rate is not None:
        try:
            rate = int(attr_rate() if callable(attr_rate) else attr_rate)
            if rate > 0:
                return rate
        except (RuntimeError, TypeError, ValueError):
            pass
    max_fn = getattr(device, "maximumSampleRate", None)
    if callable(max_fn):
        try:
            rate = int(max_fn())
            if rate > 0:
                return rate
        except (RuntimeError, TypeError, ValueError):
            pass
    return 0


def _list_audio_output_devices(devices_cls: Any = None) -> list[Any]:
    cls = devices_cls if devices_cls is not None else _load_media_devices_class()
    if cls is None:
        return []
    getter = getattr(cls, "audioOutputs", None)
    if callable(getter):
        try:
            raw_list = getter()
        except (RuntimeError, OSError):
            return []
        result: list[Any] = []
        for dev in raw_list or ():
            if not _device_is_null(dev):
                result.append(dev)
        return result
    default_dev = _resolve_default_audio_output(cls)
    return [default_dev] if default_dev is not None else []


def _resolve_default_audio_output(devices_cls: Any = None) -> Any:
    cls = devices_cls if devices_cls is not None else _load_media_devices_class()
    if cls is None:
        return None
    getter = getattr(cls, "defaultAudioOutput", None)
    if not callable(getter):
        return None
    try:
        device = getter()
    except (RuntimeError, OSError):
        return None
    return None if _device_is_null(device) else device


def _connect_queued(signal: Any, slot: Any) -> bool:
    connect = getattr(signal, "connect", None)
    if not callable(connect):
        return False
    try:
        connect(slot, Qt.ConnectionType.QueuedConnection)
        return True
    except TypeError:
        try:
            connect(slot)
            return True
        except (RuntimeError, TypeError):
            return False
    except RuntimeError:
        return False


def _disconnect_quiet(signal: Any, slot: Any) -> None:
    if signal is None or slot is None:
        return
    disconnect = getattr(signal, "disconnect", None)
    if not callable(disconnect):
        return
    try:
        disconnect(slot)
    except (RuntimeError, TypeError):
        pass


def _is_playing_state(player: Any, state: Any) -> bool:
    player_cls = type(player)
    enum_cls = getattr(player_cls, "PlaybackState", None)
    playing = getattr(enum_cls, "PlayingState", None) if enum_cls is not None else None
    if playing is None:
        playing = getattr(player_cls, "PlayingState", None)
    return playing is not None and state == playing


def _apply_audio_device(audio_output: Any, target: Any) -> tuple[bool, bool]:
    """Apply ``target`` to ``audio_output`` while preserving volume and mute state.

    Returns ``(ok, changed)`` where ``ok`` is ``False`` on invalid/null inputs or
    backend ``RuntimeError`` and ``changed`` is ``True`` only when ``setDevice``
    was actually invoked for a differing device signature.
    """
    if not _supports_device_routing(audio_output):
        return (False, False)

    target_sig = _device_signature(target)
    if target_sig is None:
        return (False, False)

    try:
        current = audio_output.device()
    except RuntimeError:
        return (False, False)
    if _device_signature(current) == target_sig:
        return (True, False)

    prev_muted: bool | None = None
    prev_vol: float | None = None
    is_muted_fn = getattr(audio_output, "isMuted", None)
    if callable(is_muted_fn):
        try:
            prev_muted = bool(is_muted_fn())
        except RuntimeError:
            prev_muted = None
    vol_fn = getattr(audio_output, "volume", None)
    if callable(vol_fn):
        try:
            prev_vol = float(vol_fn())
        except (RuntimeError, TypeError, ValueError):
            prev_vol = None

    try:
        audio_output.setDevice(target)
    except RuntimeError:
        return (False, False)

    if prev_muted is not None:
        set_muted_fn = getattr(audio_output, "setMuted", None)
        if callable(set_muted_fn):
            try:
                cur_muted = bool(is_muted_fn()) if callable(is_muted_fn) else None
                if cur_muted != prev_muted:
                    set_muted_fn(prev_muted)
            except RuntimeError:
                pass

    if prev_vol is not None:
        set_vol_fn = getattr(audio_output, "setVolume", None)
        if callable(set_vol_fn):
            try:
                cur_vol = float(vol_fn()) if callable(vol_fn) else None
                if cur_vol is None or abs(cur_vol - prev_vol) > _VOLUME_EPSILON:
                    set_vol_fn(prev_vol)
            except (RuntimeError, TypeError, ValueError):
                pass

    return (True, True)


def sync_audio_output_to_default(
    audio_output: Any,
    *,
    default_device: Any = None,
    devices_cls: Any = None,
) -> bool:
    """Switch ``audio_output`` to the current system default endpoint if it differs.

    Returns ``True`` only when ``setDevice`` was invoked for a new non-null
    default output device. Skips outputs explicitly pinned to a dedicated device,
    preserves existing volume and mute state across the switch, and omits device
    names from logs to avoid leaking personal headset labels.
    """
    if not _supports_device_routing(audio_output):
        return False
    if is_audio_output_pinned(audio_output):
        return False

    target = (
        default_device
        if default_device is not None
        else _resolve_default_audio_output(devices_cls)
    )
    ok, changed = _apply_audio_device(audio_output, target)
    if ok and changed:
        logger.debug("audio_routing: switched audio output to updated system default device")
        return True
    return False


@dataclass
class _TrackedOutput:
    token: int
    obj_id: int
    audio_ref: weakref.ref[Any]
    player_ref: weakref.ref[Any] | None = None
    destroyed_slot: Any = None
    state_slot: Any = None


def _on_audio_destroyed(
    router_ref: weakref.ref[_DefaultAudioOutputRouter],
    token: int,
    *_args: object,
) -> None:
    router = router_ref()
    if router is not None:
        router.remove_token(token)


def _on_player_state_changed(
    router_ref: weakref.ref[_DefaultAudioOutputRouter],
    token: int,
    state: Any,
) -> None:
    router = router_ref()
    if router is not None:
        router.handle_player_state(token, state)


class _DefaultAudioOutputRouter(QObject):
    """Per-application ``QMediaDevices`` listener keeping registered outputs on default."""

    def __init__(
        self,
        app: QCoreApplication,
        *,
        devices_cls: Any = None,
        settle_delay_ms: int | None = None,
    ) -> None:
        super().__init__(app)
        self._app_ref: weakref.ref[QCoreApplication] = weakref.ref(app)
        self._devices_cls = devices_cls if devices_cls is not None else _load_media_devices_class()
        self._devices: Any = None
        self._entries: dict[int, _TrackedOutput] = {}
        self._by_obj_id: dict[int, int] = {}
        self._syncing_tokens: set[int] = set()
        self._next_token = 1
        delay = _SETTLE_DELAY_MS if settle_delay_ms is None else settle_delay_ms
        self._settle_delay_ms = max(0, int(delay))
        self._shut = False

        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._on_settle_timeout)

        if self._devices_cls is not None:
            try:
                self._devices = self._devices_cls(self)
            except TypeError:
                try:
                    self._devices = self._devices_cls()
                except Exception:  # noqa: BLE001
                    self._devices = None
            except Exception:  # noqa: BLE001
                self._devices = None

        if self._devices is not None:
            sig = getattr(self._devices, "audioOutputsChanged", None)
            if sig is not None:
                _connect_queued(sig, self._on_audio_outputs_changed)

        about_to_quit = getattr(app, "aboutToQuit", None)
        if about_to_quit is not None:
            try:
                about_to_quit.connect(self.shutdown)
            except (RuntimeError, TypeError):
                pass

        app_state_sig = getattr(app, "applicationStateChanged", None)
        if app_state_sig is not None:
            try:
                app_state_sig.connect(self._on_app_state_changed)
            except (RuntimeError, TypeError):
                pass

    @property
    def active_count(self) -> int:
        self._prune_dead()
        return len(self._entries)

    def matches_app(self, app: QCoreApplication | None) -> bool:
        return (not self._shut) and _is_alive(self) and app is not None and self._app_ref() is app

    def _find_entry(self, audio_output: Any) -> _TrackedOutput | None:
        obj_id = id(audio_output)
        token = self._by_obj_id.get(obj_id)
        if token is None:
            return None
        entry = self._entries.get(token)
        if entry is None:
            self._by_obj_id.pop(obj_id, None)
            return None
        existing = entry.audio_ref()
        if existing is audio_output and _is_alive(existing):
            return entry
        if existing is None or not _is_alive(existing):
            self.remove_token(token)
        return None

    def _attach_player(self, entry: _TrackedOutput, player: Any) -> None:
        if player is None or not _is_alive(player):
            return
        cur_player = entry.player_ref() if entry.player_ref is not None else None
        if cur_player is player:
            return
        if cur_player is not None and _is_alive(cur_player) and entry.state_slot is not None:
            _disconnect_quiet(getattr(cur_player, "playbackStateChanged", None), entry.state_slot)
        entry.player_ref = None
        entry.state_slot = None
        state_sig = getattr(player, "playbackStateChanged", None)
        if state_sig is None or not callable(getattr(state_sig, "connect", None)):
            return
        try:
            player_ref = weakref.ref(player)
        except TypeError:
            return
        slot = functools.partial(_on_player_state_changed, weakref.ref(self), entry.token)
        try:
            state_sig.connect(slot)
        except (RuntimeError, TypeError):
            return
        entry.player_ref = player_ref
        entry.state_slot = slot

    def track(self, audio_output: Any, *, player: Any = None) -> bool:
        if self._shut or not _supports_device_routing(audio_output):
            return False

        existing = self._find_entry(audio_output)
        if existing is not None:
            if player is not None:
                self._attach_player(existing, player)
            self.sync_token(existing.token)
            return True

        try:
            audio_ref = weakref.ref(audio_output)
        except TypeError:
            sync_audio_output_to_default(audio_output, devices_cls=self._devices_cls)
            return False

        token = self._next_token
        self._next_token += 1
        obj_id = id(audio_output)
        entry = _TrackedOutput(token=token, obj_id=obj_id, audio_ref=audio_ref)

        destroyed_sig = getattr(audio_output, "destroyed", None)
        if destroyed_sig is not None and callable(getattr(destroyed_sig, "connect", None)):
            d_slot = functools.partial(_on_audio_destroyed, weakref.ref(self), token)
            try:
                destroyed_sig.connect(d_slot)
                entry.destroyed_slot = d_slot
            except (RuntimeError, TypeError):
                pass

        self._entries[token] = entry
        self._by_obj_id[obj_id] = token
        if player is not None:
            self._attach_player(entry, player)

        self.sync_token(token)
        return True

    def untrack(self, audio_output: Any) -> None:
        if audio_output is None:
            return
        entry = self._find_entry(audio_output)
        if entry is not None:
            self.remove_token(entry.token)
            return
        for token, cand in list(self._entries.items()):
            obj = cand.audio_ref()
            if obj is audio_output or obj is None or not _is_alive(obj):
                self.remove_token(token)

    def remove_token(self, token: int) -> None:
        entry = self._entries.pop(token, None)
        if entry is None:
            return
        if self._by_obj_id.get(entry.obj_id) == token:
            self._by_obj_id.pop(entry.obj_id, None)
        audio = entry.audio_ref()
        if audio is not None and _is_alive(audio) and entry.destroyed_slot is not None:
            _disconnect_quiet(getattr(audio, "destroyed", None), entry.destroyed_slot)
        player = entry.player_ref() if entry.player_ref is not None else None
        if player is not None and _is_alive(player) and entry.state_slot is not None:
            _disconnect_quiet(getattr(player, "playbackStateChanged", None), entry.state_slot)

    def _prune_dead(self) -> None:
        dead: list[int] = []
        for token, entry in list(self._entries.items()):
            audio = entry.audio_ref()
            if audio is None or not _is_alive(audio):
                dead.append(token)
        for token in dead:
            self.remove_token(token)

    def sync_token(self, token: int, *, default_device: Any = None) -> bool:
        if self._shut or token in self._syncing_tokens:
            return False
        entry = self._entries.get(token)
        if entry is None:
            return False
        audio = entry.audio_ref()
        if audio is None or not _is_alive(audio):
            self.remove_token(token)
            return False
        if is_audio_output_pinned(audio):
            return False
        self._syncing_tokens.add(token)
        try:
            return sync_audio_output_to_default(
                audio,
                default_device=default_device,
                devices_cls=self._devices_cls,
            )
        finally:
            self._syncing_tokens.discard(token)

    def sync_all(self) -> int:
        if self._shut:
            return 0
        self._prune_dead()
        if not self._entries:
            return 0
        target = _resolve_default_audio_output(self._devices_cls)
        if _device_signature(target) is None:
            return 0
        switched = 0
        for token in list(self._entries):
            if self.sync_token(token, default_device=target):
                switched += 1
        return switched

    def handle_player_state(self, token: int, state: Any) -> None:
        if self._shut:
            return
        entry = self._entries.get(token)
        if entry is None or entry.player_ref is None:
            return
        player = entry.player_ref()
        if player is None or not _is_alive(player):
            return
        if _is_playing_state(player, state):
            self.sync_token(token)

    def _on_audio_outputs_changed(self) -> None:
        if self._shut:
            return
        self.sync_all()
        if self._entries and _is_alive(self._settle_timer):
            try:
                self._settle_timer.start(self._settle_delay_ms)
            except RuntimeError:
                pass

    def _on_settle_timeout(self) -> None:
        if self._shut:
            return
        self.sync_all()

    def _on_app_state_changed(self, state: Any) -> None:
        if self._shut:
            return
        if state == Qt.ApplicationState.ApplicationActive:
            self.sync_all()

    def shutdown(self) -> None:
        global _router
        if self._shut:
            return
        self._shut = True
        if _is_alive(self._settle_timer):
            try:
                self._settle_timer.stop()
            except RuntimeError:
                pass
        devices = self._devices
        self._devices = None
        if devices is not None and _is_alive(devices):
            _disconnect_quiet(getattr(devices, "audioOutputsChanged", None), self._on_audio_outputs_changed)
            if isinstance(devices, QObject):
                try:
                    devices.deleteLater()
                except RuntimeError:
                    pass
        app = self._app_ref()
        if app is not None and _is_alive(app):
            _disconnect_quiet(getattr(app, "aboutToQuit", None), self.shutdown)
            _disconnect_quiet(getattr(app, "applicationStateChanged", None), self._on_app_state_changed)
        for token in list(self._entries):
            self.remove_token(token)
        self._entries.clear()
        self._by_obj_id.clear()
        self._syncing_tokens.clear()
        if _router is self:
            _router = None
        if _is_alive(self):
            try:
                self.deleteLater()
            except RuntimeError:
                pass


_router: _DefaultAudioOutputRouter | None = None
_pinned_outputs: dict[int, tuple[weakref.ref[Any], bytes]] = {}


def _prune_pinned_outputs() -> None:
    dead = []
    for obj_id, (ref, _dev_id) in list(_pinned_outputs.items()):
        obj = ref()
        if obj is None or not _is_alive(obj):
            dead.append(obj_id)
    for obj_id in dead:
        _pinned_outputs.pop(obj_id, None)


def _set_pinned_output(audio_output: Any, device_id_bytes: bytes | None) -> None:
    _prune_pinned_outputs()
    obj_id = id(audio_output)
    if device_id_bytes is None:
        entry = _pinned_outputs.get(obj_id)
        if entry is not None and entry[0]() is audio_output:
            _pinned_outputs.pop(obj_id, None)
        return
    try:
        ref = weakref.ref(audio_output)
    except TypeError:
        return
    _pinned_outputs[obj_id] = (ref, bytes(device_id_bytes))


def is_audio_output_pinned(audio_output: Any) -> bool:
    """Return ``True`` when ``audio_output`` is pinned to a dedicated output device."""
    if not _is_alive(audio_output):
        return False
    obj_id = id(audio_output)
    entry = _pinned_outputs.get(obj_id)
    if entry is None:
        return False
    ref, _dev_id = entry
    obj = ref()
    if obj is not audio_output or not _is_alive(obj):
        _pinned_outputs.pop(obj_id, None)
        return False
    return True


def get_pinned_audio_device_id(audio_output: Any) -> bytes | None:
    """Return the pinned device ID bytes for ``audio_output``, or ``None`` if unpinned."""
    if not is_audio_output_pinned(audio_output):
        return None
    entry = _pinned_outputs.get(id(audio_output))
    return entry[1] if entry is not None else None


def list_output_devices_for_ui(*, devices_cls: Any = None) -> list[dict[str, Any]]:
    """List available audio output endpoints for UI selection without logging device names."""
    cls = devices_cls if devices_cls is not None else _load_media_devices_class()
    if cls is None:
        return []
    devices = _list_audio_output_devices(cls)
    default_dev = _resolve_default_audio_output(cls)
    default_sig = _device_signature(default_dev)

    items: list[dict[str, Any]] = []
    for dev in devices:
        id_bytes = _device_id_bytes(dev)
        name = _device_description(dev)
        if default_sig is not None:
            is_default = _device_signature(dev) == default_sig
        else:
            is_default_fn = getattr(dev, "isDefault", None)
            if callable(is_default_fn):
                try:
                    is_default = bool(is_default_fn())
                except RuntimeError:
                    is_default = False
            else:
                is_default = False
        items.append(
            {
                "id": _device_id_to_str(id_bytes),
                "id_bytes": id_bytes,
                "name": name,
                "is_default": is_default,
                "is_usb_dac": _is_usb_dac_label(name),
                "preferred_sample_rate": _device_preferred_sample_rate(dev),
            }
        )
    return items


def _parse_hex_bytes(text: str) -> bytes | None:
    raw = text[4:] if text.lower().startswith("hex:") else text
    if not raw or len(raw) % 2 != 0 or not _HEX_RE.match(raw):
        return None
    try:
        return bytes.fromhex(raw)
    except ValueError:
        return None


def find_audio_device_by_id(
    device_id: str | bytes,
    *,
    devices_cls: Any = None,
) -> Any:
    """Resolve a matching ``QAudioDevice`` by raw bytes, UTF-8 string, or hex ID."""
    if device_id is None:
        return None

    query_bytes: bytes | None = None
    query_str: str = ""
    query_hex_bytes: bytes | None = None

    if isinstance(device_id, (bytes, bytearray, memoryview)):
        query_bytes = bytes(device_id)
        if not query_bytes:
            return None
    elif isinstance(device_id, str):
        if not device_id or not device_id.strip():
            return None
        query_str = device_id
        query_bytes = device_id.encode("utf-8", errors="ignore")
        query_hex_bytes = _parse_hex_bytes(device_id.strip())
    else:
        data_fn = getattr(device_id, "data", None)
        if callable(data_fn):
            try:
                raw = data_fn()
                if isinstance(raw, (bytes, bytearray, memoryview)):
                    query_bytes = bytes(raw)
            except RuntimeError:
                return None
        if not query_bytes:
            return None

    devices = _list_audio_output_devices(devices_cls)
    if not devices:
        return None

    # Pass 1: exact raw-byte, UTF-8 string, or hex-decoded match.
    for dev in devices:
        dev_bytes = _device_id_bytes(dev)
        if query_bytes is not None and dev_bytes == query_bytes:
            return dev
        if query_hex_bytes is not None and dev_bytes == query_hex_bytes:
            return dev
        if query_str and _device_id_to_str(dev_bytes) == query_str:
            return dev

    # Pass 2: case-insensitive string fallback (handles Windows GUID casing).
    if query_str:
        folded = query_str.strip().casefold()
        for dev in devices:
            dev_bytes = _device_id_bytes(dev)
            if _device_id_to_str(dev_bytes).casefold() == folded:
                return dev
            if dev_bytes.hex().casefold() == folded:
                return dev

    return None


def pin_audio_output_device(
    audio_output: Any,
    device_id: str | bytes | None,
    *,
    devices_cls: Any = None,
) -> bool:
    """Pin ``audio_output`` to a dedicated endpoint so OS default changes do not override it.

    Passing ``None`` or an empty string/bytes unpins ``audio_output`` and immediately
    syncs it back to the current OS default device. Device names are never logged.
    """
    if not _supports_device_routing(audio_output):
        return False

    effective_cls = devices_cls
    if effective_cls is None:
        router = _router
        if router is not None and not router._shut and _is_alive(router) and router._devices_cls is not None:
            effective_cls = router._devices_cls

    is_unpin = (
        device_id is None
        or (isinstance(device_id, str) and not device_id.strip())
        or (isinstance(device_id, (bytes, bytearray, memoryview)) and len(device_id) == 0)
    )
    if is_unpin:
        _set_pinned_output(audio_output, None)
        sync_audio_output_to_default(audio_output, devices_cls=effective_cls)
        logger.debug("audio_routing: unpinned audio output to follow system default")
        return True

    target = find_audio_device_by_id(device_id, devices_cls=effective_cls)
    if target is None or _device_is_null(target):
        return False

    ok, _changed = _apply_audio_device(audio_output, target)
    if not ok:
        return False

    _set_pinned_output(audio_output, _device_id_bytes(target))
    logger.debug("audio_routing: pinned audio output to dedicated device")
    return True


def _get_or_create_router(*, devices_cls: Any = None) -> _DefaultAudioOutputRouter | None:
    global _router
    app = QCoreApplication.instance()
    if app is None or not _is_alive(app):
        return None
    if _router is not None and _router.matches_app(app):
        return _router
    if _router is not None:
        try:
            _router.shutdown()
        except Exception:  # noqa: BLE001
            _router = None
    _router = _DefaultAudioOutputRouter(app, devices_cls=devices_cls)
    return _router


def follow_default_audio_output(audio_output: Any, *, player: Any = None) -> bool:
    """Register ``audio_output`` to track OS default audio output device changes.

    Safe to call on stub audio outputs lacking ``device`` / ``setDevice`` (no-op
    returning ``False``) and safe to call repeatedly on the same object.
    """
    if not _supports_device_routing(audio_output):
        return False
    router = _get_or_create_router()
    if router is None:
        sync_audio_output_to_default(audio_output)
        return False
    return router.track(audio_output, player=player)


def unfollow_default_audio_output(audio_output: Any) -> None:
    """Stop tracking ``audio_output`` (also happens automatically on ``destroyed``)."""
    router = _router
    if router is not None and not router._shut and _is_alive(router):
        router.untrack(audio_output)


def sync_all_audio_outputs() -> int:
    """Immediately re-check every tracked ``QAudioOutput`` against the system default."""
    router = _router
    if router is None or router._shut or not _is_alive(router):
        return 0
    return router.sync_all()


def shutdown_audio_output_router() -> None:
    """Disconnect the shared ``QMediaDevices`` observer and release weak references."""
    global _router
    _pinned_outputs.clear()
    router = _router
    _router = None
    if router is not None:
        try:
            router.shutdown()
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "find_audio_device_by_id",
    "follow_default_audio_output",
    "get_pinned_audio_device_id",
    "is_audio_output_pinned",
    "list_output_devices_for_ui",
    "pin_audio_output_device",
    "shutdown_audio_output_router",
    "sync_all_audio_outputs",
    "sync_audio_output_to_default",
    "unfollow_default_audio_output",
]
