"""The removed BT feature cannot create a worker, native import, metadata file or download directory."""
from __future__ import annotations

import builtins
from dataclasses import replace
import io
import json
from types import SimpleNamespace

import pytest

from cozone.core.bt_policy import BT_REMOVED_MESSAGE
from cozone.core.errors import UnsupportedError
from cozone.core.models import Platform, TaskOptions, TaskSpec

MAGNET = "magnet:?xt=urn:btih:" + "ab" * 20


class Events(io.StringIO):
    def of(self, kind):
        from cozone.core.events import parse_line

        return [value for line in self.getvalue().splitlines() if (value := parse_line(line)).get("t") == kind]


def forbidden(*args, **kwargs):
    raise AssertionError("retired BT reached a side-effect boundary")


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: this file pins the retirement (gate-closed) behaviour; the default gate is open now.  The gate-open
    contract has its own cases below and in tests/test_v044_bt_gate.py."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


@pytest.fixture(autouse=True)
def isolated_no_native(fresh_appdata, monkeypatch):
    original = builtins.__import__

    def checked(name, *args, **kwargs):
        if name.split(".", 1)[0] == "libtorrent":
            forbidden()
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", checked)


def spec(root, platform="bt", *, dry=False):
    return TaskSpec(MAGNET, platform, "single", str(root), options=TaskOptions(dry_run=dry))


def test_magnet_remains_pure_search_data_and_input_download_is_refused():
    from cozone.core import input_analysis as A, router, torrent_meta as TM
    from cozone.core.resource_models import ResourceHit
    from cozone.core.resource_results import merge_hits

    assert Platform.BT.value == "bt" and router.classify(MAGNET).ident == "ab" * 20
    richer = MAGNET + "&tr=https%3A%2F%2Ftracker.fixture.invalid%2Fa"
    assert TM.parse_magnet(merge_hits((ResourceHit("a", "one", MAGNET),
        ResourceHit("b", "two", richer)))[0].magnet).trackers == ["https://tracker.fixture.invalid/a"]
    rows = A.analyse_input(A.candidates_from_text(MAGNET, 1)).rows
    assert len(rows) == 1 and rows[0].decision == "refused" and rows[0].reason_code == "bt_removed"
    assert rows[0].reason == BT_REMOVED_MESSAGE and "copy" in rows[0].action_codes


@pytest.mark.parametrize("platform", ["bt", "sites", "x", "unknown"])
@pytest.mark.parametrize("dry", [False, True])
def test_worker_refuses_magnets_before_engine_budget_or_directory(og_tmp, monkeypatch, platform, dry):
    from cozone import engines
    from cozone.core import worker
    from cozone.core.events import Emitter

    monkeypatch.setattr(engines, "get_engine", forbidden)
    monkeypatch.setattr(worker, "_find_ffmpeg", forbidden)
    monkeypatch.setattr(worker, "fake_long_engine", forbidden)
    monkeypatch.setenv("OG_TEST_LONG_ENGINE", '{"mode":"done"}')
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "retired_bt_test")
    destination = og_tmp / "must-not-exist"
    events = Events()
    worker.run_worker(spec(destination, platform, dry=dry), Emitter(events))
    assert events.of("error")[0]["kind"] == "unsupported"
    assert events.of("error")[0]["msg"] == BT_REMOVED_MESSAGE
    assert not destination.exists()


def test_all_native_and_metadata_entrypoints_refuse_without_side_effects(og_tmp, monkeypatch):
    from cozone import engines
    from cozone.core import resource_bt as RB, settings, torrent_meta as TM
    from cozone.engines import bt_engine as BE, bt_session as BS, bt_storage

    monkeypatch.setattr(bt_storage, "load_torrent_file", forbidden)
    monkeypatch.setattr(TM, "load_state", forbidden)
    monkeypatch.setattr(RB.subprocess, "Popen", forbidden)
    # v0.44: the registry carries BT again; the closed gate (not a missing entry) is what refuses the lookup.
    assert engines.REGISTRY.get("bt") == "bt_engine:BtEngine"
    destination = og_tmp / "absent"
    target = spec(destination)
    calls = (lambda: engines.get_engine("bt"), lambda: BE.BtEngine().run(target, None),
             lambda: BE._Run(target, None), lambda: BE.bt_selftest(destination),
             lambda: BE._Run.__new__(BE._Run).run(),
             BS.libtorrent, BS.open_session, lambda: BS.BtSession(None, None, {}, False),
             lambda: BS.BtSession.__new__(BS.BtSession).add_torrent(None),
             lambda: RB._exchange({}, None, 0), lambda: settings.refresh_bt_spec(target, settings.Settings()))
    for call in calls:
        with pytest.raises(UnsupportedError, match="未开启"):
            call()
    for value in (RB.probe_metadata(MAGNET, destination / "export.torrent"), RB._native_probe({"magnet": MAGNET})):
        assert value == {"ok": False, "status": "unsupported", "error": BT_REMOVED_MESSAGE}
    assert not destination.exists()
    with monkeypatch.context() as scoped:
        output = io.StringIO()
        scoped.setattr(RB.sys, "stdout", output)
        scoped.setattr(RB.sys, "stdin", SimpleNamespace(buffer=SimpleNamespace(read=forbidden)))
        assert RB.metadata_worker_main() == 0
        assert json.loads(output.getvalue())["status"] == "unsupported"


@pytest.mark.parametrize("old_status", ["queued", "running", "paused", "failed", "done", "canceled"])
def test_historical_tasks_remain_visible_but_cannot_restart(og_tmp, monkeypatch, old_status):
    from cozone.core import scheduler as S, torrent_meta as TM

    monkeypatch.setattr(S, "spawn_worker", forbidden)
    monkeypatch.setattr(TM, "save_state", forbidden)
    destination = og_tmp / "legacy-directory-not-created"
    scheduler = S.Scheduler(lambda: (2, {}), lambda state: None)
    scheduler.refresh_spec = forbidden
    old = S.TaskState(spec(destination), status=old_status)
    old.ok, old.total, old.xfer_got = 7, 11, 12345
    try:
        assert scheduler.restore(old) is old and scheduler.tasks[old.id] is old
        assert (old.ok, old.total, old.xfer_got) == (7, 11, 12345)
        assert old.status == (old_status if old_status in ("done", "canceled") else "failed")
        scheduler.retry(old.id)
        assert scheduler.resume(old.id) is False
        before = dict(old.spec.options.bt or {})
        assert scheduler.restart(old.id, {"files": [0]}) is False
        assert (old.spec.options.bt or {}) == before
        scheduler._run_attempt(old)
        assert old.status not in ("queued", "running") and old.message == BT_REMOVED_MESSAGE
        assert not destination.exists()
    finally:
        scheduler.shutdown()


@pytest.mark.parametrize("method", ["add", "try_add", "admit"])
def test_scheduler_new_admission_rejects_before_record_or_spawn(og_tmp, monkeypatch, method):
    from cozone.core import scheduler as S

    monkeypatch.setattr(S, "spawn_worker", forbidden)
    scheduler = S.Scheduler(lambda: (2, {}), lambda state: None)
    try:
        with pytest.raises(UnsupportedError, match="未开启"):
            getattr(scheduler, method)(spec(og_tmp / "absent", platform="sites"))
        assert not scheduler.tasks and not (og_tmp / "absent").exists()
    finally:
        scheduler.shutdown()


def test_ordinary_web_worker_still_routes_to_its_engine(og_tmp, monkeypatch):
    from cozone import engines
    from cozone.core import worker
    from cozone.core.events import Emitter

    calls = []
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda target: None)
    monkeypatch.setattr(engines, "get_engine", lambda platform: SimpleNamespace(
        run=lambda target, emitter: calls.append((platform, target.url))))
    target = replace(spec(og_tmp, "x"), url="https://x.com/owned/status/123456789")
    events = Events()
    worker.run_worker(target, Emitter(events))
    assert calls == [("x", target.url)] and not events.of("error")


def test_legacy_bt_limits_do_not_reserve_web_media_budget_slots():
    from cozone.core.download_policy import DownloadPolicy
    from cozone.core.settings import Settings

    settings = Settings(limits={"bt": 64}, max_tasks=4, global_download_kb=8)
    # v0.44: bt_slots is the real limits['bt'] again (the retirement's forced 0 is gone); the web media budget
    # still never reserves BT slots: DownloadPolicy counts max_tasks only.
    assert settings.limits["bt"] == 64 and settings.download_policy()["bt_slots"] == 64
    policy = DownloadPolicy()
    policy.refresh({"global_download_kb": 8, "max_tasks": 4, "bt_slots": 64}, 4, settings.limits)
    assert policy.state()["slot_limit"] == 4 and policy.state()["effective_bps"] == 8192


def test_gate_open_registry_engine_admission_and_bt_slots(og_tmp, monkeypatch):
    """v0.44 gate-open contract: the registry carries BT, the engine constructs (availability simulated), a magnet is
    admitted as an ordinary queued task, and bt_slots is the real limits['bt']."""
    from cozone import engines
    from cozone.core import bt_policy, scheduler as S
    from cozone.core.settings import Settings
    from tests.native_deps import simulate_libtorrent_available

    simulate_libtorrent_available(monkeypatch)
    assert engines.REGISTRY.get("bt") == "bt_engine:BtEngine"
    assert Settings(limits={"bt": 9}).download_policy()["bt_slots"] == 9
    bt_policy.override_bt_enabled(True)
    try:
        assert type(engines.get_engine("bt")).__name__ == "BtEngine"
        scheduler = S.Scheduler(lambda: (2, {}), lambda state: None)
        try:
            st = scheduler.add(spec(og_tmp))
            assert st.status == "queued" and st.error_reason != "bt_removed"
        finally:
            scheduler.shutdown()
    finally:
        bt_policy.override_bt_enabled(None)


def test_support_summary_and_matrix_advertise_bt_only_while_the_gate_is_open():
    # v0.44 dual contract: the shipped summary carries a draft BT record again;
    # the overview matrix hides BT while the gate is closed and shows it when open.
    import hashlib
    from pathlib import Path

    from cozone.core import bt_policy, platform_matrix, support_details
    from cozone.core.settings import Settings

    path = Path(__file__).resolve().parents[1] / "cozone/resources/support-summary.json"
    data = path.read_bytes()
    summary = support_details.load_packaged_summary(data, hashlib.sha256(data).hexdigest())
    bt = [record for record in summary.records if record.key == "bt"]
    assert bt and bt[0].evidence is None and bt[0].public_claims
    assert any(record.key == "youtube" for record in summary.records)
    bt_policy.override_bt_enabled(False)
    try:
        assert all(row.key != "bt" for row in platform_matrix.rows(Settings(), {}, {}))
    finally:
        bt_policy.override_bt_enabled(None)
    bt_policy.override_bt_enabled(True)
    try:
        assert any(row.key == "bt" for row in platform_matrix.rows(Settings(), {}, {}))
    finally:
        bt_policy.override_bt_enabled(None)


def test_retirement_releases_a_never_spawned_budget_lease(og_tmp, monkeypatch):
    from cozone.core import scheduler as S

    monkeypatch.setattr(S, "spawn_worker", forbidden)
    scheduler = S.Scheduler(lambda: (1, {}), lambda state: None)
    try:
        target = replace(spec(og_tmp, "x"), url="https://x.com/owned/status/123456789")
        state = scheduler.add(target)
        scheduler._download_policy.refresh({"global_download_kb": 8}, 1, {})
        with scheduler._lock:
            record = scheduler._control_run_locked(state)
            assert scheduler._download_policy.reserve(state, record) is not None
        state.spec.url = MAGNET
        scheduler._run_attempt(state)
        assert record["finished"] and scheduler._download_policy.state()["leased_slots"] == 0
        other = S.TaskState(replace(target, url="https://x.com/other/status/123456780"))
        assert scheduler._download_policy.reserve(other, scheduler._control_run_locked(other)) is not None
    finally:
        scheduler.shutdown()


@pytest.mark.parametrize("action", ["resume", "retry"])
def test_bulk_control_refuses_bt_before_refresh_and_hold(og_tmp, action):
    from cozone.core import scheduler as S

    scheduler = S.Scheduler(lambda: (1, {}), lambda state: None)
    scheduler.refresh_spec = forbidden
    scheduler.control_retry_policy = forbidden
    try:
        old = scheduler.restore(S.TaskState(spec(og_tmp), status="paused"))
        refs = scheduler.capture_control_refs((old.id,))
        plan = scheduler.prepare_control(action, refs, hold="must not overwrite retirement")
        result = scheduler.apply_control(plan)
        assert len(result.items) == 1 and result.items[0].outcome == "skipped"
        assert result.items[0].reason == "bt_removed" and old.message == BT_REMOVED_MESSAGE
        assert old.status == "failed"
    finally:
        scheduler.shutdown()
