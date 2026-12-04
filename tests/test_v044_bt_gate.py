"""v0.44 built-in BT revival: the single-point policy gate (core/bt_policy.py) in both directions.

Gate closed: the historical retirement refusals keep their exact messages (admission, engine lookup, input
analysis, resource probes).  Gate open: admission and engine lookup pass with libtorrent present, a missing
component is the install hint (never a crash), Settings coerces the two new bool keys, ``bt_slots`` is the real
``limits['bt']`` again, the public-tracker switch injects deduplicated trackers (never in loopback mode, never for
a private torrent), ``options.bt['sequential']`` maps to ``torrent_flags.sequential_download``, and a magnet is
admitted as an ordinary queued task instead of being retired.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from cozone.core import bt_policy as P
from cozone.core.errors import UnsupportedError
from cozone.core.models import TaskOptions, TaskSpec
from tests.native_deps import requires_libtorrent

MAGNET = "magnet:?xt=urn:btih:" + "ab" * 20


@pytest.fixture(autouse=True)
def gate_restore():
    """Every test leaves the process-wide override as it found it (None = the settings-driven default)."""
    yield
    P.override_bt_enabled(None)


def spec(root, platform="bt", url=MAGNET):
    return TaskSpec(url, platform, "single", str(root), options=TaskOptions())


def write_settings(appdir, **values):
    appdir.mkdir(parents=True, exist_ok=True)
    (appdir / "settings.json").write_text(json.dumps(values), encoding="utf-8")


# ---------------------------------------------------------------- gate closed: the messages do not change
def test_settings_directory_closes_gate_without_repairing_or_moving_it(fresh_appdata):
    target = fresh_appdata / "settings.json"
    target.mkdir()
    sentinel = target / "owned-sentinel"
    sentinel.write_text("preserve", "utf-8")
    P.override_bt_enabled(None)
    assert not P.bt_enabled()
    assert sentinel.read_text("utf-8") == "preserve"
    assert not target.with_suffix(".json.bad").exists()


def test_closed_gate_keeps_the_retirement_message(fresh_appdata, og_tmp):
    P.override_bt_enabled(False)
    assert P.bt_enabled() is False
    with pytest.raises(UnsupportedError) as ei:
        P.require_bt_available()
    assert str(ei.value) == P.BT_REMOVED_MESSAGE
    assert P.bt_disabled_reason(spec(og_tmp)) == P.BT_REMOVED_MESSAGE
    assert P.bt_disabled_reason("bt") == P.BT_REMOVED_MESSAGE
    assert P.bt_disabled_reason(SimpleNamespace(platform="unknown", url=MAGNET)) == P.BT_REMOVED_MESSAGE
    assert P.bt_disabled_reason(SimpleNamespace(platform="x", url="https://x.com/owned/status/1")) == ""
    with pytest.raises(UnsupportedError, match="未开启"):
        P.require_download_supported(spec(og_tmp))


def test_closed_gate_via_settings(fresh_appdata):
    write_settings(fresh_appdata, bt_enabled=False)
    P.override_bt_enabled(None)
    assert P.bt_enabled() is False
    with pytest.raises(UnsupportedError) as ei:
        P.require_bt_available()
    assert str(ei.value) == P.BT_REMOVED_MESSAGE


def test_settings_failure_reads_as_closed(fresh_appdata, monkeypatch):
    from cozone.core import settings as PSettings

    P.override_bt_enabled(None)

    def boom():
        raise OSError("settings unreadable")

    monkeypatch.setattr(PSettings.Settings, "load", staticmethod(boom))
    assert P.bt_enabled() is False


def test_closed_scheduler_admission_and_retirement(fresh_appdata, og_tmp):
    from cozone.core import scheduler as S

    P.override_bt_enabled(False)
    scheduler = S.Scheduler(lambda: (2, {}), lambda state: None)
    try:
        with pytest.raises(UnsupportedError, match="未开启"):
            scheduler.add(spec(og_tmp))
        assert not scheduler.tasks
        old = S.TaskState(spec(og_tmp), status="paused")
        scheduler.restore(old)
        assert old.status == "failed" and old.error_reason == "bt_removed"
        assert old.message == P.BT_REMOVED_MESSAGE
    finally:
        scheduler.shutdown()


def test_closed_input_analysis_and_resource_probe(fresh_appdata, og_tmp):
    from cozone.core import input_analysis as A
    from cozone.core import resource_bt as RB

    P.override_bt_enabled(False)
    rows = A.analyse_input(A.candidates_from_text(MAGNET, 1)).rows
    assert len(rows) == 1 and rows[0].decision == "refused" and rows[0].reason_code == "bt_removed"
    assert rows[0].reason == P.BT_REMOVED_MESSAGE
    torrent_rows = A.analyse_input(A.candidates_from_text("https://example.invalid/f.torrent", 1)).rows
    assert torrent_rows[0].decision == "refused" and torrent_rows[0].reason_code == "bt_removed"
    assert RB.probe_metadata(MAGNET) == {"ok": False, "status": "unsupported", "error": P.BT_REMOVED_MESSAGE}
    assert RB._native_probe({"magnet": MAGNET}) == {"ok": False, "status": "unsupported", "error": P.BT_REMOVED_MESSAGE}


# ---------------------------------------------------------------- gate open: pass with the component present
@requires_libtorrent
def test_open_gate_passes_and_engine_constructs(fresh_appdata):
    from cozone import engines

    P.override_bt_enabled(True)
    assert P.bt_enabled() is True
    P.require_bt_available()                      # silent pass
    assert engines.REGISTRY.get("bt") == "bt_engine:BtEngine"
    assert type(engines.get_engine("bt")).__name__ == "BtEngine"


def test_open_gate_without_libtorrent_is_the_install_hint(fresh_appdata, monkeypatch):
    import importlib.util

    P.override_bt_enabled(True)
    real_find_spec = importlib.util.find_spec

    def no_libtorrent(name, *args, **kwargs):
        return None if name == "libtorrent" else real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", no_libtorrent)
    assert P.bt_enabled() is True                 # the gate itself does not check the component
    with pytest.raises(UnsupportedError) as ei:
        P.require_bt_available()
    assert str(ei.value) == P.BT_MISSING_COMPONENT_MESSAGE
    assert "不含内置 BT 组件" in str(ei.value)


def test_open_gate_default_from_settings(fresh_appdata):
    P.override_bt_enabled(None)
    assert P.bt_enabled() is True                 # a fresh installation: the default is open
    write_settings(fresh_appdata, bt_enabled=True)
    assert P.bt_enabled() is True


@requires_libtorrent
def test_open_magnet_admission_is_not_refused(fresh_appdata, og_tmp):
    from cozone.core import scheduler as S

    P.override_bt_enabled(True)
    scheduler = S.Scheduler(lambda: (2, {}), lambda state: None)
    try:
        for i, method in enumerate(("add", "try_add", "admit")):
            url = "magnet:?xt=urn:btih:" + f"{i + 1:040x}"      # distinct hashes: one task per link
            created = getattr(scheduler, method)(spec(og_tmp, url=url))
            assert created is not None
        st = scheduler.add(spec(og_tmp))
        assert st.status == "queued" and st.error_reason != "bt_removed"
        old = S.TaskState(spec(og_tmp, url=MAGNET + "&dn=legacy"), status="paused")
        scheduler.restore(old)
        assert old.status == "paused" and old.error_reason != "bt_removed"
        assert old.message != P.BT_REMOVED_MESSAGE
    finally:
        scheduler.shutdown()


@requires_libtorrent
def test_open_input_analysis_and_resource_probe(fresh_appdata, og_tmp):
    from cozone.core import input_analysis as A
    from cozone.core import resource_bt as RB

    P.override_bt_enabled(True)
    rows = A.analyse_input(A.candidates_from_text(MAGNET, 1)).rows
    assert len(rows) == 1 and rows[0].decision == "ready" and rows[0].reason_code != "bt_removed"
    torrent_rows = A.analyse_input(A.candidates_from_text("https://example.invalid/f.torrent", 1)).rows
    assert torrent_rows[0].reason_code != "bt_removed"
    # gate open: the probe no longer returns the retirement value (a past deadline gives a bounded timeout)
    value = RB.probe_metadata(MAGNET, deadline=time.monotonic() + 0.5)
    assert value.get("error") != P.BT_REMOVED_MESSAGE and value.get("status") != "unsupported"
    value = RB._native_probe({"magnet": MAGNET, "deadline": time.monotonic() - 1})
    assert value == {"ok": False, "status": "timeout", "error": "元数据探测超时"}


# ---------------------------------------------------------------- settings: the two new bool keys
def test_settings_coerce_the_new_bool_keys(fresh_appdata):
    from cozone.core.settings import Settings

    write_settings(fresh_appdata, bt_enabled="no", bt_extra_trackers=0)
    s = Settings.load()
    assert s.bt_enabled is False and s.bt_extra_trackers is False
    assert not [e for e in s.load_errors if e.startswith(("bt_enabled", "bt_extra_trackers"))]
    write_settings(fresh_appdata, bt_enabled="yes", bt_extra_trackers="true")
    s = Settings.load()
    assert s.bt_enabled is True and s.bt_extra_trackers is True
    write_settings(fresh_appdata, bt_enabled="junk", bt_extra_trackers=7)
    s = Settings.load()
    assert s.bt_enabled is True and s.bt_extra_trackers is True      # bad values -> the defaults
    assert any(e.startswith("bt_enabled") for e in s.load_errors)
    assert any(e.startswith("bt_extra_trackers") for e in s.load_errors)
    s = Settings.load()                                                # missing keys -> the defaults
    assert s.bt_enabled is True and s.bt_extra_trackers is True


def test_settings_save_roundtrip_and_positional_layout(fresh_appdata):
    from cozone.core.settings import Settings

    s = Settings()
    assert s.bt_enabled is True and s.bt_extra_trackers is True
    s.bt_enabled = False
    s.save()
    assert Settings.load().bt_enabled is False
    document = json.loads((fresh_appdata / "settings.json").read_text(encoding="utf-8"))
    assert document["bt_enabled"] is False and document["bt_extra_trackers"] is True
    # the v0.27 option fields remain the positional tail; the v0.44 keys sit before them
    names = list(Settings.__dataclass_fields__)
    assert names[-5:] == ["audios", "documents", "motion_mode", "animation_fps", "notified_v027"]
    assert names[names.index("bt_enabled") + 1] == "bt_extra_trackers"
    assert names.index("bt_extra_trackers") < names.index("audios")


def test_bt_slots_is_the_real_limits_bt_again(fresh_appdata):
    from cozone.core.settings import Settings

    assert Settings().download_policy()["bt_slots"] == 2
    assert Settings(limits={"bt": 7}).download_policy()["bt_slots"] == 7
    write_settings(fresh_appdata, limits={"bt": 5})
    assert Settings.load().download_policy()["bt_slots"] == 5
    write_settings(fresh_appdata, limits={"bt": "junk"})
    s = Settings.load()
    assert s.limits["bt"] == 2 and s.download_policy()["bt_slots"] == 2


# ---------------------------------------------------------------- the public-tracker switch
@requires_libtorrent
def _session(opts, loopback):
    from cozone.engines import bt_session as BS

    return BS.BtSession(None, None, BS.options(opts), loopback)


@requires_libtorrent
def test_extra_trackers_appended_deduplicated(fresh_appdata):
    from cozone.engines import bt_session as BS

    P.override_bt_enabled(True)
    write_settings(fresh_appdata, bt_extra_trackers=True)
    session = _session({}, loopback=False)
    own = ["udp://own.example:1337/announce", BS.PUBLIC_TRACKERS[0]]
    atp = SimpleNamespace(trackers=list(own), ti=None, flags=0)
    session._extra_trackers(atp)
    assert atp.trackers[:2] == own                                   # the torrent's own stay first
    assert atp.trackers.count(BS.PUBLIC_TRACKERS[0]) == 1            # deduplicated
    assert set(BS.PUBLIC_TRACKERS) <= set(atp.trackers)
    assert len(atp.trackers) == len(own) + len(BS.PUBLIC_TRACKERS) - 1
    assert 8 <= len(BS.PUBLIC_TRACKERS) <= 12


@requires_libtorrent
def test_extra_trackers_off_keeps_the_old_behavior(fresh_appdata):
    P.override_bt_enabled(True)
    write_settings(fresh_appdata, bt_extra_trackers=False)
    session = _session({}, loopback=False)
    own = ["udp://own.example:1337/announce"]
    atp = SimpleNamespace(trackers=list(own), ti=None, flags=0)
    session._extra_trackers(atp)
    assert atp.trackers == own


@requires_libtorrent
def test_extra_trackers_never_in_loopback(fresh_appdata):
    P.override_bt_enabled(True)
    write_settings(fresh_appdata, bt_extra_trackers=True)
    session = _session({}, loopback=True)
    atp = SimpleNamespace(trackers=[], ti=None, flags=0)
    session._extra_trackers(atp)
    assert atp.trackers == []


@requires_libtorrent
def test_extra_trackers_never_for_a_private_torrent(fresh_appdata):
    P.override_bt_enabled(True)
    write_settings(fresh_appdata, bt_extra_trackers=True)
    session = _session({}, loopback=False)
    ti = SimpleNamespace(priv=lambda: True, trackers=lambda: [])
    atp = SimpleNamespace(trackers=[], ti=ti, flags=0)
    session._extra_trackers(atp)
    assert atp.trackers == []


@requires_libtorrent
def test_extra_trackers_dedup_against_the_torrent_file(fresh_appdata):
    from cozone.engines import bt_session as BS

    P.override_bt_enabled(True)
    write_settings(fresh_appdata, bt_extra_trackers=True)
    session = _session({}, loopback=False)
    entry = SimpleNamespace(url=BS.PUBLIC_TRACKERS[1])
    ti = SimpleNamespace(priv=lambda: False, trackers=lambda: [entry])
    atp = SimpleNamespace(trackers=[], ti=ti, flags=0)
    session._extra_trackers(atp)
    # the .torrent's own announce-list already names it: libtorrent merges that itself, nothing is appended twice
    assert atp.trackers.count(BS.PUBLIC_TRACKERS[1]) == 0
    assert len(atp.trackers) == len(BS.PUBLIC_TRACKERS) - 1


# ---------------------------------------------------------------- the sequential option
def test_options_sequential_only_an_explicit_bool():
    from cozone.engines import bt_session as BS

    assert BS.options({"sequential": True})["sequential"] is True
    assert BS.options({"sequential": False})["sequential"] is False
    assert "sequential" not in BS.options({})
    assert "sequential" not in BS.options({"sequential": "yes"})
    assert "sequential" not in BS.options({"sequential": 1})


@requires_libtorrent
def test_sequential_flag_sets_and_clears(fresh_appdata):
    import libtorrent as lt

    from cozone.engines import bt_session as BS

    P.override_bt_enabled(True)
    bit = int(lt.torrent_flags.sequential_download)
    session = BS.BtSession(lt, None, BS.options({"sequential": True}), False)
    atp = SimpleNamespace(flags=0)
    session._sequential_flag(atp)
    assert int(atp.flags) & bit
    session = BS.BtSession(lt, None, BS.options({"sequential": False}), False)
    session._sequential_flag(atp)
    assert not int(atp.flags) & bit
    session = BS.BtSession(lt, None, BS.options({}), False)
    before = int(atp.flags) | bit
    atp.flags = before
    session._sequential_flag(atp)
    assert int(atp.flags) == before               # a missing key keeps the resume's own flag


# ---------------------------------------------------------------- the worker boundary follows the gate
def test_worker_boundary_require_download_supported(fresh_appdata, og_tmp):
    P.override_bt_enabled(False)
    with pytest.raises(UnsupportedError, match="未开启"):
        P.require_download_supported(spec(og_tmp))
    P.override_bt_enabled(True)
    P.require_download_supported(spec(og_tmp))    # gate open: the magnet passes the admission boundary
    P.require_download_supported(SimpleNamespace(platform="x", url="https://x.com/owned/status/1"))
