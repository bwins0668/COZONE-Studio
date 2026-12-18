"""Regression & performance tests for v1.22 core optimizations, shared SQLite base, and leak fixes."""
from __future__ import annotations

import errno
import gc
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import types

import pytest
import requests

from cozone.core import (
    app_updater,
    bt_policy,
    cinema_curated,
    cinema_providers,
    db_cache_manager,
    dlna_cast,
    live_health,
    login_guard,
    music_smart_radio,
    netdisk_pwd,
    share_probe,
    sqlite_base,
    vhub_models,
    vhub_registry,
)
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import CinemaStore
from cozone.core.ebook_store import EbookStore
from cozone.core.music_library_store import MusicLibraryStore
from cozone.core.netdisk_search_models import NetdiskHit
from cozone.core.scheduler import Scheduler
from cozone.engines import netdisk as netdisk_engine


def _run_py_probe(code: str) -> str:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _can_acquire_from_other_thread(lock: threading.Lock | threading.RLock) -> bool:
    """Return True iff another thread can immediately acquire ``lock`` without blocking."""
    result = [False]

    def _probe() -> None:
        acquired = lock.acquire(blocking=False)
        result[0] = acquired
        if acquired:
            lock.release()

    t = threading.Thread(target=_probe)
    t.start()
    t.join(timeout=5.0)
    assert not t.is_alive()
    return result[0]


# ---------------------------------------------------------------------------
# 1. music_smart_radio: singleton GenreAcousticTagger + bounded caches
# ---------------------------------------------------------------------------


def test_smart_radio_genre_tagger_singleton_cached_and_respects_monkeypatch(monkeypatch) -> None:
    from cozone.core import music_genre_taxonomy

    music_smart_radio._reset_genre_tagger_cache()
    init_calls = 0

    class _SpyTagger(music_genre_taxonomy.GenreAcousticTagger):
        def __init__(self) -> None:
            nonlocal init_calls
            init_calls += 1
            super().__init__()

    monkeypatch.setattr(music_genre_taxonomy, "GenreAcousticTagger", _SpyTagger)
    try:
        for idx in range(50):
            genre, score = music_smart_radio._lazy_classify_genre(
                f"Symphony No.{idx}", "Berlin Philharmonic", "Live Concert", "classical"
            )
            assert genre
            assert score > 0.0
        assert init_calls == 1, f"Expected singleton GenreAcousticTagger (1 init), got {init_calls}"

        # Swapping the class object transparently invalidates the singleton (test seam safety).
        alt_inits = 0

        class _AltTagger:
            def __init__(self) -> None:
                nonlocal alt_inits
                alt_inits += 1

            def classify_track(self, *, title: str, artist: str, album: str):
                return types.SimpleNamespace(primary_genre="jazz_blues", hifi_stage_score=0.88)

        monkeypatch.setattr(music_genre_taxonomy, "GenreAcousticTagger", _AltTagger)
        g2, s2 = music_smart_radio._lazy_classify_genre("Blue in Green", "Miles Davis", "Kind of Blue", "cpop")
        assert g2 == "jazz_blues"
        assert s2 == pytest.approx(0.88)
        assert alt_inits == 1
    finally:
        music_smart_radio._reset_genre_tagger_cache()


def test_smart_radio_daily_caches_and_unplayable_ids_bounded() -> None:
    ctrl = music_smart_radio.SmartHiFiRadioController()
    pool = [
        music_smart_radio.RadioTrack(
            track_id=f"trk-{i}",
            title=f"Track {i}",
            artist=f"Artist {i % 5}",
            album=f"Album {i % 3}",
            genre_id="cpop",
        )
        for i in range(40)
    ]
    ctrl._supplied_candidates = list(pool)

    # Exercise more distinct calendar dates than _MAX_DAILY_CACHE_DAYS with refreshes.
    total_days = music_smart_radio._MAX_DAILY_CACHE_DAYS + 8
    for day in range(1, total_days + 1):
        date_key = f"2026-01-{day:02d}"
        tracks = ctrl.daily_mix_tracks(date_key=date_key, limit=10, refresh=False)
        assert len(tracks) == 10
        refreshed = ctrl.daily_mix_tracks(date_key=date_key, limit=10, refresh=True)
        assert len(refreshed) == 10

    assert len(ctrl._daily_mix_cache) <= music_smart_radio._MAX_DAILY_CACHE_DAYS
    assert len(ctrl._daily_previous_ids) <= music_smart_radio._MAX_DAILY_CACHE_DAYS
    assert len(ctrl._daily_refresh_nonce) <= music_smart_radio._MAX_DAILY_CACHE_DAYS
    assert f"2026-01-{total_days:02d}" in ctrl._daily_mix_cache
    assert "2026-01-01" not in ctrl._daily_mix_cache

    # Exercise bounded _SESSION_UNPLAYABLE_IDS.
    music_smart_radio.clear_session_unplayable_tracks()
    try:
        cap = music_smart_radio._MAX_SESSION_UNPLAYABLE_IDS
        for idx in range(cap + 250):
            music_smart_radio.mark_track_unplayable(f"unplayable-{idx}")
        unplayable = music_smart_radio.get_session_unplayable_tracks()
        assert len(unplayable) <= cap
        assert f"unplayable-{cap + 249}" in unplayable
        assert "unplayable-0" not in unplayable
    finally:
        music_smart_radio.clear_session_unplayable_tracks()
        assert len(music_smart_radio.get_session_unplayable_tracks()) == 0


# ---------------------------------------------------------------------------
# 2. vhub_registry: _DEFAULTS_REGISTERED guard + reset_registry()
# ---------------------------------------------------------------------------


def test_vhub_registry_defaults_registered_once_and_reset_clears_guard(monkeypatch) -> None:
    vhub_registry.reset_registry()
    orig_factory = vhub_registry.create_builtin_adapters
    calls = 0

    def _counting_factory():
        nonlocal calls
        calls += 1
        return orig_factory()

    monkeypatch.setattr(vhub_registry, "create_builtin_adapters", _counting_factory)
    try:
        sources = vhub_registry.all_manageable_sources()
        assert len(sources) > 0
        sample_keys = [s.key for s in sources[:10]]
        for _ in range(5):
            for key in sample_keys:
                assert vhub_registry.get_adapter(key) is not None
        assert calls == 1, f"Expected single built-in registration pass, got {calls}"

        # reset_registry() clears the guard so next lookup re-registers built-ins once.
        vhub_registry.reset_registry()
        assert vhub_registry._DEFAULTS_REGISTERED is False
        assert vhub_registry.get_adapter(sample_keys[0]) is not None
        assert calls == 2
    finally:
        monkeypatch.setattr(vhub_registry, "create_builtin_adapters", orig_factory)
        vhub_registry.reset_registry()


# ---------------------------------------------------------------------------
# 3. db_cache_manager: lazy yt_dlp import + monkeypatch seam
# ---------------------------------------------------------------------------


def test_db_cache_manager_cold_import_skips_yt_dlp() -> None:
    out = _run_py_probe(
        "import sys; import cozone.core.db_cache_manager as m; "
        "print('yt_dlp' in sys.modules, 'yt_dlp.aes' in sys.modules)"
    )
    assert out == "False False"


def test_db_cache_manager_aes_decrypt_monkeypatch_and_lazy_real(monkeypatch) -> None:
    seen: list[tuple[bytes, bytes, bytes]] = []

    def _fake_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
        seen.append((data, key, iv))
        return b"DECRYPTED"

    monkeypatch.setattr(db_cache_manager, "aes_cbc_decrypt_bytes", _fake_decrypt, raising=False)
    assert db_cache_manager._aes_cbc_decrypt(b"0" * 16, b"k" * 16, b"i" * 16) == b"DECRYPTED"
    assert len(seen) == 1

    # Remove monkeypatch and verify __getattr__ + real yt_dlp lazy load work.
    monkeypatch.delattr(db_cache_manager, "aes_cbc_decrypt_bytes", raising=False)
    real_fn = getattr(db_cache_manager, "aes_cbc_decrypt_bytes")
    assert callable(real_fn)
    out = db_cache_manager._aes_cbc_decrypt(b"\x00" * 16, b"\x01" * 16, b"\x02" * 16)
    assert isinstance(out, bytes) and len(out) == 16


# ---------------------------------------------------------------------------
# 4. Cold-start lazy imports & caches (autostart, data_migration, dlna, netdisk_pwd, bt_policy)
# ---------------------------------------------------------------------------


def test_cold_imports_autostart_data_migration_dlna_and_netdisk_pwd() -> None:
    out = _run_py_probe(
        "import sys; "
        "import cozone.core.netdisk_pwd as npwd; "
        "has_req_after_npwd = 'requests' in sys.modules; "
        "has_eng_after_npwd = 'cozone.engines.netdisk' in sys.modules; "
        "import cozone.core.autostart as autostart; "
        "has_plist = 'plistlib' in sys.modules; "
        "import cozone.core.data_migration as dm; "
        "has_sql = 'sqlite3' in sys.modules; "
        "has_ps = 'cozone.core.proxy_secrets' in sys.modules; "
        "import cozone.core.dlna_cast as dlna; "
        "opener_none = dlna._NO_REDIRECT_OPENER is None; "
        "print(has_req_after_npwd, has_eng_after_npwd, has_plist, has_sql, has_ps, opener_none)"
    )
    assert out == "False False False False False True"

    # Re-export identity and behavior check for netdisk_pwd <-> engines.netdisk.
    assert netdisk_engine.pwd_from_query is netdisk_pwd.pwd_from_query
    assert netdisk_engine.text_pwd is netdisk_pwd.text_pwd
    assert netdisk_pwd.pwd_from_query("https://pan.baidu.com/s/1abc?pwd=xy99") == "xy99"
    assert netdisk_pwd.pwd_from_query("https://pan.quark.cn/s/abc#Ab12") == "Ab12"
    assert netdisk_pwd.text_pwd("链接如下 提取码：q7w8 请保存") == "q7w8"
    assert netdisk_pwd.text_pwd("解压密码：1234") == ""

    # Lazy opener initializes on demand and caches singleton.
    op1 = dlna_cast._get_no_redirect_opener()
    op2 = dlna_cast._get_no_redirect_opener()
    assert op1 is not None and op1 is op2


def test_bt_policy_caches_stat_missing_ttl_override_and_path_change(monkeypatch, tmp_path: Path) -> None:
    from cozone.core.settings import Settings

    bt_policy.override_bt_enabled(None)
    bt_policy.invalidate_bt_cache()

    p1 = tmp_path / "profile1"
    p2 = tmp_path / "profile2"
    monkeypatch.setattr("cozone.core.legacy_names.profile_directory", lambda: p1)

    load_calls = 0
    orig_load = Settings.load

    @classmethod  # type: ignore[misc]
    def _counting_load(cls, *args, **kwargs):
        nonlocal load_calls
        load_calls += 1
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(Settings, "load", _counting_load)
    try:
        # Non-BT spec short-circuits without probing bt_enabled at all.
        assert bt_policy.bt_disabled_reason("bilibili") == ""
        assert load_calls == 0

        # Missing profile directory: returns Settings default, never creates dir, caches within missing TTL.
        default_bt = bool(Settings.__dataclass_fields__["bt_enabled"].default)
        for _ in range(15):
            assert bt_policy.bt_enabled() is default_bt
        assert not p1.exists()
        assert load_calls == 0

        # Write settings.json flipping BT and invalidate cache -> loads once and caches by (mtime_ns, size).
        p1.mkdir(parents=True, exist_ok=True)
        (p1 / "settings.json").write_text(json.dumps({"bt_enabled": not default_bt}), encoding="utf-8")
        bt_policy.invalidate_bt_cache()
        assert bt_policy.bt_enabled() is (not default_bt)
        assert load_calls == 1
        for _ in range(25):
            assert bt_policy.bt_enabled() is (not default_bt)
        assert load_calls == 1, f"Expected cached settings.json stat hit, got {load_calls} loads"

        # override_bt_enabled overrides and invalidates cache cleanly.
        bt_policy.override_bt_enabled(False)
        assert bt_policy.bt_enabled() is False
        assert bt_policy.bt_disabled_reason("bt") == bt_policy.BT_REMOVED_MESSAGE
        bt_policy.override_bt_enabled(None)
        assert bt_policy.bt_enabled() is (not default_bt)
        assert load_calls == 2

        # Path change immediately invalidates cached result.
        monkeypatch.setattr("cozone.core.legacy_names.profile_directory", lambda: p2)
        p2.mkdir(parents=True, exist_ok=True)
        (p2 / "settings.json").write_text(json.dumps({"bt_enabled": default_bt}), encoding="utf-8")
        assert bt_policy.bt_enabled() is default_bt
        assert load_calls == 3
    finally:
        bt_policy.override_bt_enabled(None)
        bt_policy.invalidate_bt_cache()


# ---------------------------------------------------------------------------
# 5. Session / Pool leak fixes (app_updater, share_probe, vhub_models, cinema_*)
# ---------------------------------------------------------------------------


def test_app_updater_http_get_validated_closes_session_for_non_stream_and_stream(monkeypatch) -> None:
    created_sessions: list[_FakeSession] = []

    class _FakeResp:
        def __init__(self) -> None:
            self.status_code = 200
            self.headers: dict[str, str] = {}
            self.resp_closed = False

        def close(self) -> None:
            self.resp_closed = True

    class _FakeSession:
        def __init__(self) -> None:
            self.trust_env = True
            self.proxies: dict[str, str] = {}
            self.close_count = 0
            created_sessions.append(self)

        def get(self, url, **kwargs):
            return _FakeResp()

        def close(self) -> None:
            self.close_count += 1

    monkeypatch.setattr(requests, "Session", _FakeSession)
    monkeypatch.setattr(app_updater, "_validate_url", lambda u: u)

    # Non-stream path: session must already be closed on return.
    resp_non_stream = app_updater._http_get_validated("https://api.github.com/repos/x/y", stream=False)
    assert resp_non_stream.status_code == 200
    assert created_sessions[-1].close_count == 1

    # Stream path: session stays open while streaming, closes once when resp.close() is called.
    resp_stream = app_updater._http_get_validated("https://api.github.com/repos/x/y", stream=True)
    stream_sess = created_sessions[-1]
    assert stream_sess.close_count == 0
    resp_stream.close()
    assert resp_stream.resp_closed is True
    assert stream_sess.close_count == 1
    # Double-close is idempotent.
    resp_stream.close()
    assert stream_sess.close_count == 1

    # Stream path abandoned without explicit close(): weakref.finalize closes session on GC.
    resp_gc = app_updater._http_get_validated("https://api.github.com/repos/x/y", stream=True)
    gc_sess = created_sessions[-1]
    assert gc_sess.close_count == 0
    del resp_gc
    gc.collect()
    assert gc_sess.close_count == 1


def test_share_probe_closes_session_on_setup_failure_and_bounds_semaphores(monkeypatch) -> None:
    closed_flags: list[bool] = []

    class _TrackedSession:
        def __init__(self) -> None:
            self.trust_env = True
            self.proxies: dict[str, str] = {}
            self._idx = len(closed_flags)
            closed_flags.append(False)

        def close(self) -> None:
            closed_flags[self._idx] = True

    monkeypatch.setattr(share_probe.requests, "Session", _TrackedSession)
    monkeypatch.setattr(share_probe, "_is_private_host", lambda *a, **kw: False)

    def _boom_resolver(*args, **kwargs):
        raise RuntimeError("resolver boom")

    hit = NetdiskHit(
        platform="quark",
        url="https://pan.quark.cn/s/abcdef123456",
        title="Sample",
    )
    with pytest.raises(RuntimeError, match="resolver boom"):
        share_probe.probe_netdisk_hit(
            hit,
            resolver_factory=_boom_resolver,
            timeout=1.0,
        )
    assert closed_flags == [True], "share_probe leaked requests.Session when resolver_factory failed"

    # Verify _PLATFORM_SEMAPHORES is bounded by _MAX_PLATFORM_SEMAPHORES.
    with share_probe._SEMAPHORE_LOCK:
        saved = dict(share_probe._PLATFORM_SEMAPHORES)
        share_probe._PLATFORM_SEMAPHORES.clear()
    try:
        for i in range(share_probe._MAX_PLATFORM_SEMAPHORES + 30):
            share_probe._platform_semaphore(f"plat-{i}")
        with share_probe._SEMAPHORE_LOCK:
            assert len(share_probe._PLATFORM_SEMAPHORES) <= share_probe._MAX_PLATFORM_SEMAPHORES
    finally:
        with share_probe._SEMAPHORE_LOCK:
            share_probe._PLATFORM_SEMAPHORES.clear()
            share_probe._PLATFORM_SEMAPHORES.update(saved)


def test_vhub_models_http_sessions_prunes_dead_threads_and_closes_all() -> None:
    vhub_models.close_all_vhub_http_sessions()
    closed_ids: list[int] = []
    worker_sessions: list[object] = []
    lock = threading.Lock()

    def _worker() -> None:
        sess = vhub_models.get_vhub_http_session()
        orig_close = sess.close

        def _wrapped_close() -> None:
            with lock:
                closed_ids.append(id(sess))
            orig_close()

        sess.close = _wrapped_close  # type: ignore[method-assign]
        with lock:
            worker_sessions.append(sess)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert len(worker_sessions) == 8
    # Next session request on a new/main thread prunes all 8 exited worker threads and closes their sessions.
    main_sess = vhub_models.get_vhub_http_session()
    assert main_sess is not None
    for ws in worker_sessions:
        assert id(ws) in closed_ids, "Dead-thread vhub HTTP session was not pruned and closed"

    # close_all_vhub_http_sessions closes remaining active sessions and next call creates a fresh live one.
    closed_count = vhub_models.close_all_vhub_http_sessions()
    assert closed_count >= 1
    fresh_sess = vhub_models.get_vhub_http_session()
    assert fresh_sess is not main_sess
    assert not getattr(fresh_sess, "_vhub_closed", False)
    vhub_models.close_all_vhub_http_sessions()


def test_cinema_http_pools_bounded_lru_and_eviction_closes_sessions() -> None:
    cinema_providers.close_cinema_http_pools()
    cinema_curated.close_curated_http_pools()
    try:
        # 1) cinema_providers._HTTP_POOLS (max 8)
        prov_closed: list[str] = []
        for idx in range(cinema_providers._MAX_HTTP_POOLS + 4):
            proxy = f"http://127.0.0.1:{18000 + idx}"
            sess = cinema_providers._get_pooled_session(proxy)
            orig_close = sess.close

            def _make_close(p=proxy, fn=orig_close):
                def _c():
                    prov_closed.append(p)
                    fn()
                return _c

            sess.close = _make_close()  # type: ignore[method-assign]

        assert len(cinema_providers._HTTP_POOLS) == cinema_providers._MAX_HTTP_POOLS
        assert len(prov_closed) == 4
        assert prov_closed == [f"http://127.0.0.1:{18000 + i}" for i in range(4)]
        assert cinema_providers.close_cinema_http_pools() == cinema_providers._MAX_HTTP_POOLS
        assert len(prov_closed) == cinema_providers._MAX_HTTP_POOLS + 4

        # 2) cinema_curated._CURATED_HTTP_POOLS (max 8)
        cur_closed: list[str] = []
        for idx in range(cinema_curated._MAX_CURATED_HTTP_POOLS + 4):
            proxy = f"http://127.0.0.1:{19000 + idx}"
            sess = cinema_curated._get_curated_session(proxy)
            orig_close = sess.close

            def _make_cur_close(p=proxy, fn=orig_close):
                def _c():
                    cur_closed.append(p)
                    fn()
                return _c

            sess.close = _make_cur_close()  # type: ignore[method-assign]

        assert len(cinema_curated._CURATED_HTTP_POOLS) == cinema_curated._MAX_CURATED_HTTP_POOLS
        assert len(cur_closed) == 4
        assert cur_closed == [f"http://127.0.0.1:{19000 + i}" for i in range(4)]
        assert cinema_curated.close_curated_http_pools() == cinema_curated._MAX_CURATED_HTTP_POOLS
        assert len(cur_closed) == cinema_curated._MAX_CURATED_HTTP_POOLS + 4
    finally:
        cinema_providers.close_cinema_http_pools()
        cinema_curated.close_curated_http_pools()


# ---------------------------------------------------------------------------
# 6. Shared SQLite resilience & lock-free retry sleep (sqlite_base, stores, live_health)
# ---------------------------------------------------------------------------


def test_sqlite_base_run_with_lock_retry_sleeps_outside_lock(monkeypatch, tmp_path: Path) -> None:
    lock = threading.RLock()
    conn = sqlite3.connect(str(tmp_path / "retry.db"), check_same_thread=False)
    sqlite_base.configure_sqlite_pragmas(conn)

    sleep_lock_free: list[bool] = []
    attempts = 0

    def _spy_sleep(sec: float) -> None:
        sleep_lock_free.append(_can_acquire_from_other_thread(lock))

    monkeypatch.setattr(sqlite_base.time, "sleep", _spy_sleep)

    def _flaky(c: sqlite3.Connection) -> str:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    try:
        res = sqlite_base.run_with_lock_retry(
            lock,
            lambda: conn,
            _flaky,
            is_closed=lambda: False,
            reset_conn=lambda: None,
            heal_corrupt=lambda exc: None,
            timeout_sec=2.0,
        )
        assert res == "ok"
        assert attempts == 3
        assert sleep_lock_free == [True, True], "sqlite_base slept while holding Python threading lock!"
    finally:
        sqlite_base.close_healthy_conn(conn)


def test_cinema_ebook_music_stores_never_hold_lock_during_retry_sleep(monkeypatch, tmp_path: Path) -> None:
    cstore = CinemaStore(tmp_path / "cinema")
    estore = EbookStore(tmp_path / "ebook")
    mstore = MusicLibraryStore(tmp_path / "music")

    try:
        for label, store in [("cinema", cstore), ("ebook", estore), ("music", mstore)]:
            sleep_lock_free: list[bool] = []
            attempts = 0

            def _spy_sleep(sec: float, _lock=store._lock, _out=sleep_lock_free) -> None:
                _out.append(_can_acquire_from_other_thread(_lock))

            monkeypatch.setattr(sqlite_base.time, "sleep", _spy_sleep)

            def _flaky_op(conn: sqlite3.Connection) -> int:
                nonlocal attempts
                attempts += 1
                if attempts <= 2:
                    raise sqlite3.OperationalError("database is locked")
                return 42

            assert store._run_locked(_flaky_op) == 42
            assert sleep_lock_free == [True, True], f"{label} store held self._lock during retry sleep!"

        # Also verify CinemaStore's cache-aware outer methods (record_progress / list_history) release self._lock!
        outer_lock_free: list[bool] = []
        orig_exec = sqlite_base.exec_sql
        fail_once = [True]

        def _spy_sleep_outer(sec: float) -> None:
            outer_lock_free.append(_can_acquire_from_other_thread(cstore._lock))

        def _flaky_exec(conn, sql, params=()):
            if fail_once[0] and "INSERT INTO watch_history" in sql:
                fail_once[0] = False
                raise sqlite3.OperationalError("database is locked")
            return orig_exec(conn, sql, params)

        monkeypatch.setattr(sqlite_base.time, "sleep", _spy_sleep_outer)
        monkeypatch.setattr("cozone.core.cinema_store._exec", _flaky_exec)
        item = CinemaItem(key="test:v1", title="Test Movie", source_id="test", source_name="Test", vod_id="v1")
        cstore.record_progress(
            item,
            route_name="默认线路",
            episode_index=0,
            episode_name="EP1",
            episode_url="https://cdn.example/ep1.m3u8",
            position_ms=1000,
            duration_ms=5000,
        )
        assert outer_lock_free == [True], "CinemaStore.record_progress held self._lock across _run_locked sleep!"
        assert len(cstore.list_history()) == 1
    finally:
        cstore.close()
        estore.close()
        mstore.close()


def test_live_health_atomic_write_sleeps_outside_path_lock(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "live_health.json"
    path_lock = live_health._path_write_lock(target)
    sleep_lock_free: list[bool] = []
    replace_calls = 0
    orig_replace = os.replace

    def _flaky_replace(src, dst):
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 1:
            raise PermissionError(errno.EACCES, "locked by AV", str(dst))
        return orig_replace(src, dst)

    def _spy_sleep(sec: float) -> None:
        sleep_lock_free.append(_can_acquire_from_other_thread(path_lock))

    monkeypatch.setattr(live_health.os, "replace", _flaky_replace)
    monkeypatch.setattr(live_health.time, "sleep", _spy_sleep)

    ok, err = live_health._atomic_write_json(target, {"records": {}, "favorites": []})
    assert ok is True and err == ""
    assert replace_calls == 2
    assert sleep_lock_free == [True], "live_health._atomic_write_json slept while holding path_lock!"


# ---------------------------------------------------------------------------
# 7. Idle disk-polling fix (scheduler._tick + login_guard)
# ---------------------------------------------------------------------------


def test_scheduler_idle_tick_skips_login_guard_and_disk_polling() -> None:
    held_calls = 0
    limit_calls = 0

    def _counting_held():
        nonlocal held_calls
        held_calls += 1
        return {}

    def _counting_limits():
        nonlocal limit_calls
        limit_calls += 1
        return (4, {})

    sched = Scheduler(
        get_limits=_counting_limits,
        on_change=lambda st: None,
    )
    try:
        sched.held_platforms = _counting_held
        for _ in range(50):
            sched._tick()

        assert held_calls == 0, f"Idle scheduler polled held_platforms {held_calls} times with 0 tasks!"
        assert limit_calls == 0, f"Idle scheduler polled get_limits {limit_calls} times with 0 tasks!"
    finally:
        sched.shutdown()


def test_login_guard_avoids_mkdir_on_reads_and_caches_until_change(monkeypatch, tmp_path: Path) -> None:
    login_guard.invalidate_cache()
    p1 = tmp_path / "lg_profile_1"
    p2 = tmp_path / "lg_profile_2"
    monkeypatch.setattr(login_guard, "_profile_directory", lambda: p1)

    read_calls = 0
    orig_read_json = login_guard._durable.read_json

    def _counting_read_json(*args, **kwargs):
        nonlocal read_calls
        read_calls += 1
        return orig_read_json(*args, **kwargs)

    monkeypatch.setattr(login_guard._durable, "read_json", _counting_read_json)
    try:
        # 50 reads when file/dir do not exist: NEVER creates profile dir, reads disk only once!
        for _ in range(50):
            assert login_guard.all_held() == {}
        assert not p1.exists(), "login_guard.all_held() must not create profile directory"
        assert read_calls == 1, f"Expected 1 initial read_json, got {read_calls}"

        # hold() creates dir + writes file + updates in-memory cache; subsequent reads do 0 JSON reads.
        assert login_guard.hold("bilibili", "captcha") is True
        assert p1.is_dir()
        reads_after_hold = read_calls
        for _ in range(30):
            held = login_guard.all_held()
            assert "bilibili" in held
        assert read_calls == reads_after_hold

        # External file replacement is immediately detected via (path, mtime_ns, size).
        guard_path = p1 / login_guard.FILE_NAME
        external = {"youtube": {"since": time.time(), "reason": "external check", "url": "https://yt.example"}}
        guard_path.write_text(json.dumps(external), encoding="utf-8")
        # Bump mtime explicitly in case filesystem mtime resolution matches same tick.
        st = guard_path.stat()
        os.utime(guard_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
        reloaded = login_guard.all_held()
        assert "youtube" in reloaded and "bilibili" not in reloaded
        assert read_calls == reads_after_hold + 1

        # Path switch invalidates cache immediately without creating p2.
        monkeypatch.setattr(login_guard, "_profile_directory", lambda: p2)
        assert login_guard.all_held() == {}
        assert not p2.exists()
    finally:
        login_guard.invalidate_cache()
