"""COZONE v1.0.0 global media focus action registration, routing, fallback & concurrency tests.

Strictly 100% offline: zero network requests, pure stdlib verification on ``media_focus.py``,
isolated temp environment, and deterministic teardown via ``reset_media_focus_for_tests()``.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
import logging
import os
from pathlib import Path
import sys
import threading
from types import MappingProxyType

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(autouse=True)
def _isolated_media_focus_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate environment directories under tmp_path and reset media_focus before/after every test."""
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))

    reset_media_focus_for_tests()
    try:
        yield
    finally:
        reset_media_focus_for_tests()


def test_media_focus_stdlib_purity_exports_and_signatures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """media_focus.py stays 100% pure Python stdlib and exposes exact v1.0.0 symbols & signatures."""
    from cozone.gui.studio import media_focus as mf

    src_path = Path(mf.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".", 1)[0])

    assert imported_roots, "Expected stdlib imports in media_focus.py"
    assert not any(name.startswith(("PySide6", "PyQt", "qt")) for name in imported_roots)
    assert imported_roots <= sys.stdlib_module_names

    # Executing media_focus.py with PySide6 blocked in sys.modules must succeed cleanly.
    monkeypatch.setitem(sys.modules, "PySide6", None)
    spec = importlib.util.spec_from_file_location("_isolated_media_focus_check", src_path)
    assert spec is not None and spec.loader is not None
    isolated_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(isolated_mod)
    assert isolated_mod.active_media_owner() is None

    expected_actions = frozenset(
        {"toggle_play", "play", "pause", "next", "previous", "toggle_mute", "stop"}
    )
    assert mf.SUPPORTED_MEDIA_ACTIONS == expected_actions
    assert isinstance(mf.SUPPORTED_MEDIA_ACTIONS, frozenset)

    expected_exports = {
        "MEDIA_FOCUS_OWNERS",
        "SUPPORTED_MEDIA_ACTIONS",
        "active_media_owner",
        "claim_media_focus",
        "dispatch_media_action",
        "register_media_actions",
        "release_media_focus",
        "reset_media_focus_for_tests",
        "subscribe_focus_changed",
    }
    assert expected_exports <= set(mf.__all__)

    sig = inspect.signature(mf.claim_media_focus)
    params = list(sig.parameters.values())
    assert [p.name for p in params] == ["owner_key", "pause_cb", "alias_of", "actions"]
    assert params[0].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert params[1].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert params[1].default is None
    assert params[2].kind is inspect.Parameter.KEYWORD_ONLY
    assert params[2].default is None
    assert params[3].kind is inspect.Parameter.KEYWORD_ONLY
    assert params[3].default is None


def test_claim_media_focus_actions_shallow_copy_and_same_underlying_preservation() -> None:
    """claim_media_focus stores a shallow copy of actions and preserves actions on same_underlying re-claims."""
    from cozone.gui.studio import media_focus as mf

    calls: list[str] = []
    focus_events: list[str | None] = []
    unsub = mf.subscribe_focus_changed(focus_events.append)

    source_actions = {
        "toggle_play": lambda: calls.append("toggle_v1"),
        "next": lambda: calls.append("next_v1"),
    }
    mf.claim_media_focus(
        "cinema",
        lambda: calls.append("pause_v1"),
        actions=source_actions,
    )

    # Mutating caller's dict after claim_media_focus must not mutate stored callbacks.
    source_actions["toggle_play"] = lambda: calls.append("mutated_toggle")
    source_actions["previous"] = lambda: calls.append("mutated_prev")
    del source_actions["next"]

    assert mf.dispatch_media_action("toggle_play") is True
    assert mf.dispatch_media_action("next") is True
    assert mf.dispatch_media_action("previous") is False
    assert calls == ["toggle_v1", "next_v1"]
    assert focus_events == ["cinema"]

    # Same-owner re-claim with actions=None preserves previously registered actions without self-pause.
    calls.clear()
    mf.claim_media_focus("cinema", lambda: calls.append("pause_v2"))
    assert mf.active_media_owner() == "cinema"
    assert focus_events == ["cinema"]
    assert mf.dispatch_media_action("toggle_play") is True
    assert mf.dispatch_media_action("next") is True
    assert calls == ["toggle_v1", "next_v1"]

    # Read-only MappingProxyType works and replaces owner's action table cleanly.
    calls.clear()
    ro_actions = MappingProxyType({"previous": lambda: calls.append("prev_v2")})
    mf.claim_media_focus("cinema", lambda: calls.append("pause_v2"), actions=ro_actions)
    assert mf.dispatch_media_action("previous") is True
    assert mf.dispatch_media_action("next") is False
    assert calls == ["prev_v2"]

    # Passing an explicit empty mapping clears stored actions for that owner.
    calls.clear()
    mf.claim_media_focus("cinema", None, actions={})
    assert mf.dispatch_media_action("previous") is False
    assert calls == []

    with pytest.raises(TypeError):
        mf.claim_media_focus("cinema", None, actions=["not_a_mapping"])  # type: ignore[arg-type]

    unsub()


def test_register_media_actions_update_clear_and_dispatch_all_supported_actions() -> None:
    """register_media_actions updates/clears per-owner callbacks and handles all 7 supported actions."""
    from cozone.gui.studio import media_focus as mf

    # Idle bus returns False for every supported and unsupported action.
    for act in mf.SUPPORTED_MEDIA_ACTIONS:
        assert mf.dispatch_media_action(act) is False
    assert mf.dispatch_media_action("") is False
    assert mf.dispatch_media_action("   ") is False
    assert mf.dispatch_media_action("unknown_action") is False

    # Pre-registering before claim_media_focus preserves callbacks when owner claims focus.
    log: list[str] = []
    raw_map = {
        "toggle_play": lambda: log.append("tp"),
        "play": lambda: log.append("play"),
        "pause": lambda: log.append("pause"),
        "next": lambda: log.append("next"),
        "previous": lambda: log.append("prev"),
        # Return False intentionally (e.g. unmute returning False) -> dispatch must still return True!
        "toggle_mute": lambda: (log.append("mute"), False)[1],
        "stop": lambda: (log.append("stop"), 0)[1],
    }
    mf.register_media_actions("music", raw_map)
    raw_map.clear()  # Shallow copy must protect stored map.

    # Registered actions on a non-active owner do not run while idle or while another owner holds focus.
    assert mf.dispatch_media_action("toggle_play") is False
    mf.claim_media_focus("live", lambda: log.append("live_pause"))
    assert mf.dispatch_media_action("next") is False

    # Switching focus to "music" activates all 7 pre-registered actions.
    mf.claim_media_focus("music", lambda: log.append("music_pause_cb"))
    assert log == ["live_pause"]
    log.clear()

    for act in ("toggle_play", "play", "pause", "next", "previous", "toggle_mute", "stop"):
        assert mf.dispatch_media_action(act) is True
    assert log == ["tp", "play", "pause", "next", "prev", "mute", "stop"]

    # Case/whitespace normalization on dispatch and registration.
    log.clear()
    mf.register_media_actions("music", {"  Toggle_Mute ": lambda: log.append("norm_mute")})
    assert mf.dispatch_media_action(" TOGGLE_MUTE ") is True
    assert mf.dispatch_media_action("next") is False
    assert log == ["norm_mute"]

    # Clearing via None removes callbacks; empty owner_key is a safe no-op.
    mf.register_media_actions("   ", {"toggle_play": lambda: log.append("ignored")})
    mf.register_media_actions("music", None)
    assert mf.dispatch_media_action("toggle_mute") is False

    with pytest.raises(TypeError):
        mf.register_media_actions("music", 42)  # type: ignore[arg-type]


def test_alias_fallback_and_owner_override_routing() -> None:
    """Active alias owner (e.g. pip -> cinema) falls back to _active_alias_of actions unless overridden."""
    from cozone.gui.studio import media_focus as mf

    calls: list[str] = []
    mf.claim_media_focus(
        "cinema",
        lambda: calls.append("cinema_pause_cb"),
        actions={
            "toggle_play": lambda: calls.append("cinema_toggle"),
            "next": lambda: calls.append("cinema_next"),
            "previous": lambda: calls.append("cinema_prev"),
            "toggle_mute": lambda: calls.append("cinema_mute"),
            "stop": lambda: calls.append("cinema_stop"),
        },
    )

    # PiP claims focus aliasing "cinema" without registering its own actions.
    mf.claim_media_focus(
        "pip",
        lambda: calls.append("pip_pause_cb"),
        alias_of="cinema",
    )
    assert mf.active_media_owner() == "pip"
    assert calls == []  # same_underlying transition must not pause cinema!

    for act in ("toggle_play", "next", "previous", "toggle_mute", "stop"):
        assert mf.dispatch_media_action(act) is True
    assert calls == [
        "cinema_toggle",
        "cinema_next",
        "cinema_prev",
        "cinema_mute",
        "cinema_stop",
    ]

    # If PiP registers a specific override (e.g. toggle_play), PiP's callback wins for that action,
    # while unhandled actions continue falling back to cinema!
    calls.clear()
    mf.register_media_actions("pip", {"toggle_play": lambda: calls.append("pip_toggle")})
    assert mf.dispatch_media_action("toggle_play") is True
    assert mf.dispatch_media_action("next") is True
    assert calls == ["pip_toggle", "cinema_next"]

    # Expanding PiP back to cinema (same_underlying=True, actions=None) + detaching PiP keeps cinema actions.
    calls.clear()
    mf.claim_media_focus("cinema", lambda: calls.append("cinema_pause_cb"))
    mf.release_media_focus("pip")
    assert mf.active_media_owner() == "cinema"
    assert mf.dispatch_media_action("toggle_play") is True
    assert mf.dispatch_media_action("next") is True
    assert calls == ["cinema_toggle", "cinema_next"]


def test_pause_stop_and_play_fallback_rules() -> None:
    """Verify exact fallback rules for pause, stop, and play when explicit callbacks are absent."""
    from cozone.gui.studio import media_focus as mf

    calls: list[str] = []

    # 1. Owner with _active_pause_cb AND toggle_play, but NO explicit play/pause/stop:
    #    - "pause" -> invokes _active_pause_cb (preferred over toggle_play)
    #    - "stop"  -> invokes _active_pause_cb
    #    - "play"  -> returns False (MUST NOT invoke toggle_play and accidentally pause!)
    mf.claim_media_focus(
        "portal",
        lambda: calls.append("portal_pause_cb"),
        actions={"toggle_play": lambda: calls.append("portal_toggle")},
    )
    assert mf.dispatch_media_action("pause") is True
    assert mf.dispatch_media_action("stop") is True
    assert mf.dispatch_media_action("play") is False
    assert calls == ["portal_pause_cb", "portal_pause_cb"]

    # 2. Owner with pause_cb=None and toggle_play registered (no explicit pause/stop/play):
    #    - "pause" -> falls back to "toggle_play"
    #    - "stop"  -> returns False (no _active_pause_cb, stop does not toggle play)
    #    - "play"  -> returns False (play never falls back to toggle_play)
    calls.clear()
    mf.claim_media_focus(
        "portal",
        None,
        actions={"toggle_play": lambda: calls.append("portal_toggle")},
    )
    assert mf.dispatch_media_action("pause") is True
    assert mf.dispatch_media_action("stop") is False
    assert mf.dispatch_media_action("play") is False
    assert calls == ["portal_toggle"]

    # 3. Alias fallback for "pause" -> alias's "toggle_play" when _active_pause_cb is None:
    calls.clear()
    mf.claim_media_focus("pip", None, alias_of="portal")
    assert mf.dispatch_media_action("pause") is True
    assert mf.dispatch_media_action("play") is False
    assert calls == ["portal_toggle"]

    # 4. Explicit "play", "pause", and "stop" callbacks always take priority over fallbacks:
    calls.clear()
    mf.claim_media_focus(
        "music",
        lambda: calls.append("music_pause_cb"),
        actions={
            "play": lambda: calls.append("explicit_play"),
            "pause": lambda: calls.append("explicit_pause"),
            "stop": lambda: calls.append("explicit_stop"),
            "toggle_play": lambda: calls.append("explicit_toggle"),
        },
    )
    assert mf.dispatch_media_action("play") is True
    assert mf.dispatch_media_action("pause") is True
    assert mf.dispatch_media_action("stop") is True
    assert calls == ["explicit_play", "explicit_pause", "explicit_stop"]


def test_release_and_reset_clear_stored_actions() -> None:
    """release_media_focus and reset_media_focus_for_tests purge stored actions cleanly."""
    from cozone.gui.studio import media_focus as mf

    calls: list[str] = []
    mf.claim_media_focus(
        "cinema",
        lambda: calls.append("cinema_pause"),
        actions={"next": lambda: calls.append("stale_cinema_next")},
    )
    mf.release_media_focus("cinema")
    assert mf.active_media_owner() is None
    assert mf.dispatch_media_action("next") is False

    # Re-claiming cinema with actions=None after release must NOT resurrect pre-release actions.
    mf.claim_media_focus("cinema", lambda: calls.append("cinema_pause_2"))
    assert mf.dispatch_media_action("next") is False

    # Releasing a non-active owner purges that owner's stored actions without disturbing active owner.
    mf.register_media_actions("cinema", {"next": lambda: calls.append("cinema_next_2")})
    mf.claim_media_focus(
        "music",
        lambda: calls.append("music_pause"),
        actions={"next": lambda: calls.append("music_next")},
    )
    calls.clear()
    mf.release_media_focus("cinema")
    assert mf.active_media_owner() == "music"
    assert mf.dispatch_media_action("next") is True
    assert calls == ["music_next"]

    # If cinema later claims focus without re-registering, its released actions stay cleared.
    calls.clear()
    mf.claim_media_focus("cinema", None)
    assert mf.dispatch_media_action("next") is False

    # reset_media_focus_for_tests clears everything.
    mf.register_media_actions("cinema", {"toggle_play": lambda: calls.append("tp")})
    mf.reset_media_focus_for_tests()
    assert mf.active_media_owner() is None
    assert mf.dispatch_media_action("toggle_play") is False


def test_callback_runs_outside_lock_with_reentrancy_and_exception_guards(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Action callbacks execute outside _lock, guard infinite recursion, and swallow/log exceptions."""
    from cozone.gui.studio import media_focus as mf

    # 1. Prove _lock is NOT held during callback execution by acquiring _lock on a separate thread!
    cross_thread_ok = False

    def _check_unlocked_from_other_thread() -> None:
        nonlocal cross_thread_ok

        def _worker() -> None:
            nonlocal cross_thread_ok
            assert mf.active_media_owner() == "cinema"
            mf.register_media_actions("live", {"next": lambda: None})
            cross_thread_ok = True

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive(), "Deadlock: media_focus._lock was held while invoking action callback!"

    mf.claim_media_focus("cinema", None, actions={"toggle_play": _check_unlocked_from_other_thread})
    assert mf.dispatch_media_action("toggle_play") is True
    assert cross_thread_ok is True

    # 2. Direct self-recursion guard: callback re-dispatching the same action returns False cleanly.
    reentrant_results: list[bool] = []
    run_count = 0

    def _recursive_toggle() -> None:
        nonlocal run_count
        run_count += 1
        reentrant_results.append(mf.dispatch_media_action("toggle_play"))

    mf.register_media_actions("cinema", {"toggle_play": _recursive_toggle})
    assert mf.dispatch_media_action("toggle_play") is True
    assert run_count == 1
    assert reentrant_results == [False]
    # Guard is cleaned up after return, so subsequent dispatch works again.
    assert mf.dispatch_media_action("toggle_play") is True
    assert run_count == 2

    # 3. Fallback cross-action re-entrancy guard: "pause" -> "toggle_play" must not re-enter either.
    fallback_reentrant: list[bool] = []
    fallback_runs = 0

    def _fallback_toggle() -> None:
        nonlocal fallback_runs
        fallback_runs += 1
        fallback_reentrant.append(mf.dispatch_media_action("pause"))
        fallback_reentrant.append(mf.dispatch_media_action("toggle_play"))

    mf.claim_media_focus("cinema", None, actions={"toggle_play": _fallback_toggle})
    assert mf.dispatch_media_action("pause") is True
    assert fallback_runs == 1
    assert fallback_reentrant == [False, False]

    # 4. Legitimate re-entrant focus mutations inside action callbacks (stop -> release / handoff).
    handoff_calls: list[str] = []

    def _stop_and_handoff() -> None:
        handoff_calls.append("portal_stop")
        mf.release_media_focus("portal")
        mf.claim_media_focus(
            "music",
            None,
            actions={"play": lambda: handoff_calls.append("music_play")},
        )
        assert mf.dispatch_media_action("play") is True

    mf.claim_media_focus("portal", None, actions={"stop": _stop_and_handoff})
    assert mf.dispatch_media_action("stop") is True
    assert mf.active_media_owner() == "music"
    assert handoff_calls == ["portal_stop", "music_play"]

    # 5. Exception guard: deleted-widget RuntimeError logs at DEBUG, returns False, and resets guard.
    def _deleted_widget_cb() -> None:
        raise RuntimeError("Internal C++ object (QWidget) already deleted.")

    mf.register_media_actions("music", {"next": _deleted_widget_cb})
    with caplog.at_level(logging.DEBUG, logger=mf.__name__):
        assert mf.dispatch_media_action("next") is False
    assert any("media_focus action callback failed" in rec.message for rec in caplog.records)

    # Replacing failing callback with healthy one succeeds immediately (guard state not poisoned).
    recovered: list[str] = []
    mf.register_media_actions("music", {"next": lambda: recovered.append("ok")})
    assert mf.dispatch_media_action("next") is True
    assert recovered == ["ok"]


def test_multithread_24_worker_high_contention_soak() -> None:
    """24 concurrent threads hammering claim/register/dispatch/release/subscribe never race or deadlock."""
    from cozone.gui.studio import media_focus as mf

    num_threads = 24
    iterations = 120
    owners = ("cinema", "live", "music", "discover_music", "pip", "portal")
    actions_cycle = ("toggle_play", "play", "pause", "next", "previous", "toggle_mute", "stop", "noop")
    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    executed_lock = threading.Lock()
    executed_count = 0

    def _inc() -> None:
        nonlocal executed_count
        with executed_lock:
            executed_count += 1

    def _worker(tid: int) -> None:
        try:
            unsub = mf.subscribe_focus_changed(lambda _o: None)
            barrier.wait(timeout=5.0)
            for step in range(iterations):
                owner = owners[(tid + step) % len(owners)]
                alias = "cinema" if owner == "pip" else None

                def _tp_cb(o: str = owner, s: int = step) -> None:
                    _inc()
                    if s % 17 == 0:
                        # Recursive re-entrant dispatch attempt on same thread
                        mf.dispatch_media_action("toggle_play")
                    if s % 29 == 0:
                        raise RuntimeError(f"synthetic widget teardown in {o}")

                act_map = {
                    "toggle_play": _tp_cb,
                    "next": _inc,
                    "previous": _inc,
                    "toggle_mute": _inc,
                }
                if step % 3 == 0:
                    mf.claim_media_focus(owner, _inc, alias_of=alias, actions=act_map)
                else:
                    mf.claim_media_focus(owner, _inc, alias_of=alias)
                    mf.register_media_actions(owner, act_map)

                act = actions_cycle[(tid + step) % len(actions_cycle)]
                res = mf.dispatch_media_action(act)
                assert isinstance(res, bool)

                if step % 11 == 0:
                    mf.register_media_actions(owner, None)
                if step % 13 == 0:
                    mf.release_media_focus(owner)
                _ = mf.active_media_owner()
            unsub()
        except BaseException as exc:  # noqa: BLE001
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive(), "Worker thread hung during 24-thread media_focus stress test"

    assert errors == []
    assert executed_count > 0

    mf.reset_media_focus_for_tests()
    assert mf.active_media_owner() is None
    assert mf.dispatch_media_action("toggle_play") is False
