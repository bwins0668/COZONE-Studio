"""Thread-safe, re-entrant global media focus arbitration bus.

Pure Python standard library only (zero Qt / multimedia / webengine imports)
so cold-boot lazy hydration stays lightweight.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import threading

logger = logging.getLogger(__name__)

MEDIA_FOCUS_OWNERS: frozenset[str] = frozenset(
    {"cinema", "live", "music", "discover_music", "pip", "portal", "library"}
)

SUPPORTED_MEDIA_ACTIONS: frozenset[str] = frozenset(
    {"toggle_play", "play", "pause", "next", "previous", "toggle_mute", "stop"}
)

_lock = threading.RLock()
_active_owner: str | None = None
_active_alias_of: str | None = None
_active_pause_cb: Callable[[], None] | None = None
_owner_actions: dict[str, dict[str, Callable[[], object]]] = {}
_listeners: dict[object, Callable[[str | None], None]] = {}
_generation: int = 0
_thread_state = threading.local()


def _pausing_owners() -> set[str]:
    owners = getattr(_thread_state, "pausing_owners", None)
    if owners is None:
        owners = set()
        _thread_state.pausing_owners = owners
    return owners


def _notifying_pairs() -> set[tuple[object, str | None]]:
    pairs = getattr(_thread_state, "notifying_pairs", None)
    if pairs is None:
        pairs = set()
        _thread_state.notifying_pairs = pairs
    return pairs


def _dispatching_actions() -> set[tuple[str, str]]:
    active = getattr(_thread_state, "dispatching_actions", None)
    if active is None:
        active = set()
        _thread_state.dispatching_actions = active
    return active


def _copy_actions(
    actions: Mapping[str, Callable[[], object]],
) -> dict[str, Callable[[], object]]:
    if not isinstance(actions, Mapping):
        raise TypeError("actions must be a mapping or None")
    copied: dict[str, Callable[[], object]] = {}
    for raw_name, cb in actions.items():
        name = str(raw_name or "").strip().lower()
        if name and callable(cb):
            copied[name] = cb
    return copied


def _notify_listeners(
    snapshot: list[tuple[object, Callable[[str | None], None]]],
    owner: str | None,
    *,
    expected_gen: int,
) -> None:
    active_pairs = _notifying_pairs()
    for token, listener in snapshot:
        with _lock:
            if _generation != expected_gen:
                break
            if token not in _listeners:
                continue
        pair = (token, owner)
        if pair in active_pairs:
            continue
        active_pairs.add(pair)
        try:
            listener(owner)
        except Exception:
            logger.debug(
                "media_focus listener failed for owner=%r",
                owner,
                exc_info=True,
            )
        finally:
            active_pairs.discard(pair)


def claim_media_focus(
    owner_key: str,
    pause_cb: Callable[[], None] | None = None,
    *,
    alias_of: str | None = None,
    actions: Mapping[str, Callable[[], object]] | None = None,
) -> None:
    """Claim global media focus for ``owner_key``, pausing any different active owner.

    When ``alias_of`` is supplied (for example, a PiP mirror aliasing ``"cinema"``,
    ``"live"``, or ``"portal"``), transitions between an owner and its alias update the
    active focus record without invoking the previous ``pause_cb`` on the same player.
    When ``actions`` is supplied, a shallow copy of the action callbacks is stored for
    ``owner_key``; when ``actions`` is ``None``, previously registered actions for
    ``owner_key`` are preserved.
    """
    global _active_owner, _active_alias_of, _active_pause_cb, _generation

    copied_actions = _copy_actions(actions) if actions is not None else None

    key = str(owner_key or "").strip()
    if not key:
        return

    norm_alias = str(alias_of or "").strip() or None
    if norm_alias == key:
        norm_alias = None

    pausing = _pausing_owners()
    if key in pausing or (norm_alias is not None and norm_alias in pausing):
        return

    with _lock:
        prev_owner = _active_owner
        prev_alias_of = _active_alias_of
        prev_cb = _active_pause_cb
        owner_changed = prev_owner != key
        same_underlying = (
            (
                prev_owner == key
                and (
                    prev_alias_of == norm_alias
                    or prev_alias_of is None
                    or norm_alias is None
                )
            )
            or (norm_alias is not None and prev_owner == norm_alias)
            or (prev_alias_of is not None and prev_alias_of == key)
        )
        notify_needed = owner_changed or not same_underlying
        _active_owner = key
        _active_alias_of = norm_alias
        _active_pause_cb = pause_cb
        if copied_actions is not None:
            if copied_actions:
                _owner_actions[key] = copied_actions
            else:
                _owner_actions.pop(key, None)
        if notify_needed:
            _generation += 1
        my_gen = _generation
        should_pause_prev = (
            not same_underlying
            and prev_owner is not None
            and callable(prev_cb)
            and prev_owner not in pausing
        )

    if should_pause_prev and prev_owner is not None and callable(prev_cb):
        added_guards = [prev_owner]
        if prev_alias_of is not None and prev_alias_of not in pausing:
            added_guards.append(prev_alias_of)
        for guard_key in added_guards:
            pausing.add(guard_key)
        try:
            prev_cb()
        except Exception:
            logger.debug(
                "media_focus pause callback failed for owner=%r",
                prev_owner,
                exc_info=True,
            )
        finally:
            for guard_key in added_guards:
                pausing.discard(guard_key)

    if not notify_needed:
        return

    with _lock:
        if _generation != my_gen:
            return
        listeners_snapshot = list(_listeners.items())
        current_owner = _active_owner
    _notify_listeners(listeners_snapshot, current_owner, expected_gen=my_gen)


def register_media_actions(
    owner_key: str,
    actions: Mapping[str, Callable[[], object]] | None,
) -> None:
    """Thread-safely update or clear media action callbacks for ``owner_key``."""
    copied = _copy_actions(actions) if actions is not None else None
    key = str(owner_key or "").strip()
    if not key:
        return
    with _lock:
        if copied:
            _owner_actions[key] = copied
        else:
            _owner_actions.pop(key, None)


def dispatch_media_action(action: str) -> bool:
    """Dispatch a hardware/global media action to the active media focus owner.

    Falls back to ``_active_alias_of``'s registered actions when the active owner
    has no explicit callback for ``action``, and applies safe pause/stop fallbacks
    (``pause`` -> ``_active_pause_cb`` or ``toggle_play``; ``stop`` -> ``_active_pause_cb``).
    """
    act = str(action or "").strip().lower()
    if not act or act not in SUPPORTED_MEDIA_ACTIONS:
        return False

    with _lock:
        owner = _active_owner
        if owner is None:
            return False
        alias_of = _active_alias_of
        pause_cb = _active_pause_cb
        owner_map = _owner_actions.get(owner)
        alias_map = _owner_actions.get(alias_of) if alias_of is not None else None

        target_owner = owner
        resolved_act = act
        cb: Callable[[], object] | None = None
        if owner_map is not None and act in owner_map:
            cb = owner_map[act]
        elif alias_map is not None and alias_of is not None and act in alias_map:
            cb = alias_map[act]
            target_owner = alias_of

        if cb is None:
            if act == "pause":
                if callable(pause_cb):
                    cb = pause_cb
                    target_owner = owner
                    resolved_act = "pause"
                elif owner_map is not None and "toggle_play" in owner_map:
                    cb = owner_map["toggle_play"]
                    target_owner = owner
                    resolved_act = "toggle_play"
                elif alias_map is not None and alias_of is not None and "toggle_play" in alias_map:
                    cb = alias_map["toggle_play"]
                    target_owner = alias_of
                    resolved_act = "toggle_play"
            elif act == "stop":
                if callable(pause_cb):
                    cb = pause_cb
                    target_owner = owner
                    resolved_act = "stop"

    if not callable(cb):
        return False

    dispatching = _dispatching_actions()
    guard_keys = {(owner, act), (target_owner, act), (target_owner, resolved_act)}
    if dispatching.intersection(guard_keys):
        return False

    dispatching.update(guard_keys)
    try:
        cb()
    except Exception:
        logger.debug(
            "media_focus action callback failed for owner=%r action=%r",
            target_owner,
            act,
            exc_info=True,
        )
        return False
    finally:
        dispatching.difference_update(guard_keys)
    return True


def release_media_focus(owner_key: str) -> None:
    """Release media focus if ``owner_key`` currently holds it, clearing its actions."""
    global _active_owner, _active_alias_of, _active_pause_cb, _generation

    key = str(owner_key or "").strip()
    if not key:
        return

    with _lock:
        _owner_actions.pop(key, None)
        if _active_owner != key:
            return
        _active_owner = None
        _active_alias_of = None
        _active_pause_cb = None
        _generation += 1
        my_gen = _generation
        listeners_snapshot = list(_listeners.items())

    _notify_listeners(listeners_snapshot, None, expected_gen=my_gen)


def active_media_owner() -> str | None:
    """Return the active media focus owner key, or ``None`` if idle."""
    with _lock:
        return _active_owner


def subscribe_focus_changed(
    listener: Callable[[str | None], None],
) -> Callable[[], None]:
    """Register a focus-change listener and return an idempotent unsubscribe callable."""
    if not callable(listener):
        raise TypeError("listener must be callable")
    token = object()
    with _lock:
        _listeners[token] = listener

    def _unsubscribe() -> None:
        with _lock:
            _listeners.pop(token, None)

    return _unsubscribe


def reset_media_focus_for_tests() -> None:
    """Reset active owner, callbacks, actions, and listeners for isolated unit tests."""
    global _active_owner, _active_alias_of, _active_pause_cb, _generation
    with _lock:
        _active_owner = None
        _active_alias_of = None
        _active_pause_cb = None
        _owner_actions.clear()
        _listeners.clear()
        _generation += 1
    _pausing_owners().clear()
    _notifying_pairs().clear()
    _dispatching_actions().clear()


__all__ = [
    "MEDIA_FOCUS_OWNERS",
    "SUPPORTED_MEDIA_ACTIONS",
    "active_media_owner",
    "claim_media_focus",
    "dispatch_media_action",
    "register_media_actions",
    "release_media_focus",
    "reset_media_focus_for_tests",
    "subscribe_focus_changed",
]
