"""External unexecuted draft: budget ownership, compatibility and admission policy."""

from dataclasses import replace
from types import SimpleNamespace
import json

import pytest

from cozone.core.bandwidth_budget import BandwidthPool, BudgetConfig, FairStarts, read_worker_lease, ENV_KEY
from cozone.core.download_policy import DownloadPolicy, local_bandwidth_wait
from cozone.core.models import TaskOptions, TaskSpec


def test_real_total_shares_never_exceed_cap_and_zero_is_never_finite_unlimited():
    pool = BandwidthPool(BudgetConfig(3, 64))
    leases = [pool.reserve(object()) for _ in range(4)]
    assert [lease.share_bps for lease in leases[:3]] == [1, 1, 1]
    assert leases[3] is None
    assert sum(lease.share_bps for lease in leases[:3]) <= 3
    assert [read_worker_lease(lease.worker_env({})).share_bps for lease in leases[:3]] == [1, 1, 1]


def test_enabling_budget_blocks_admission_until_original_unrestricted_child_reaped():
    pool = BandwidthPool(BudgetConfig(0, 2))
    lease = pool.reserve(object())
    pending = pool.request(BudgetConfig(1024, 2))
    assert pending.pending and pending.effective_bps == 0 and pending.requested_bps == 1024
    assert pool.reserve(object()) is None
    assert not pool.release(lease)  # task row done or delayed Popen is insufficient
    assert pool.state().pending
    assert pool.release(lease, reaped=True)
    assert not pool.state().pending and pool.reserve(object()).share_bps == 512


@pytest.mark.parametrize("target", [BudgetConfig(512, 2), BudgetConfig(1024, 1), BudgetConfig(0, 2)])
def test_limit_or_width_changes_are_pending_and_stale_release_cannot_free_new_worker(target):
    pool = BandwidthPool(BudgetConfig(1024, 2))
    first, second = pool.reserve(object()), pool.reserve(object())
    assert pool.request(target).pending
    assert pool.release(first, reaped=True) and pool.state().pending
    assert not pool.release(replace(second), reaped=True)  # equal fields are not the original owner
    assert pool.release(second, reaped=True)
    current = pool.reserve(object())
    before = pool.state().leased_slots
    assert not pool.release(first, reaped=True)
    assert pool.state().leased_slots == before
    assert current.share_bps == (target.share if target.cap_bps else None)


def test_runtime_env_does_not_change_original_task_options_cookies_or_persistence():
    spec = TaskSpec(
        url="https://example.org/original",
        platform="sites",
        kind="single",
        out_dir="X:/media",
        cookies={"mode": "file", "path": "X:/only-original.txt"},
        options=TaskOptions(speed_limit_kb=7, sleep=2.25),
    )
    raw = spec.to_json()
    lease = BandwidthPool(BudgetConfig(1024, 2)).reserve(spec)
    inherited = {"ORIGINAL": "kept", ENV_KEY: "stale"}
    outgoing = lease.worker_env(inherited)
    assert inherited[ENV_KEY] == "stale" and outgoing["ORIGINAL"] == "kept"
    assert spec.to_json() == raw
    assert TaskSpec.from_json(raw).to_json() == raw
    assert "global_download" not in json.loads(raw)["options"]
    assert ENV_KEY not in BandwidthPool().reserve(spec).worker_env(inherited)


@pytest.mark.parametrize("field,value", [("share_bps", 0), ("share_bps", True), ("epoch", False), ("version", True)])
def test_invalid_finite_environment_fails_closed(field, value):
    lease = BandwidthPool(BudgetConfig(1024, 2)).reserve(object())
    value_map = json.loads(lease.worker_env({})[ENV_KEY])
    value_map[field] = value
    with pytest.raises(ValueError):
        read_worker_lease({ENV_KEY: json.dumps(value_map)})


def test_fair_admission_preserves_priority_and_fifo_and_advances_only_after_actual_start():
    tasks = [
        SimpleNamespace(priority=p, platform=k, ident=n)
        for p, k, n in [(0, "x", 1), (0, "x", 2), (0, "instagram", 3), (10, "youtube", 4)]
    ]
    fair = FairStarts()

    def order():
        return [t.ident for t in fair.ordered(tasks, lambda t: t.platform)]

    assert order() == [1, 3, 2, 4]
    assert order() == [1, 3, 2, 4]  # rejected/held candidate never consumes a turn
    fair.started(0, "x")
    assert order() == [3, 1, 2, 4]


def test_bandwidth_wait_wire_is_independent_and_invalid_events_cannot_create_platform_wait():
    policy = DownloadPolicy()
    value = local_bandwidth_wait(dict(waiting=True, rate_bps=2, wait_s=3.5))
    assert value == dict(active=True, rate_bps=2, wait_seconds=3.5)
    assert policy.state()["phase"] == "off"
    for bad in (float("nan"), float("inf"), -1, 3601, True):
        assert local_bandwidth_wait(dict(waiting=True, rate_bps=2, wait_s=bad)) is None


def test_old_settings_json_omitting_new_policy_loads_defaults_then_new_values_survive_reload(fresh_appdata):
    from cozone.core.settings import Settings

    settings_file = fresh_appdata / "settings.json"
    old = dict(max_tasks=3, speed_limit_kb=123, file_workers=2)
    settings_file.write_text(json.dumps(old), encoding="utf-8")
    settings = Settings.load()
    assert settings.global_download_kb == 0 and not settings.fair_platform_start and not settings.yield_long_waits
    assert (settings.max_tasks, settings.speed_limit_kb, settings.file_workers) == (3, 123, 2)
    settings.global_download_kb = 99
    settings.fair_platform_start = settings.yield_long_waits = True
    settings.save()
    restored = Settings.load()
    assert restored.global_download_kb == 99 and restored.fair_platform_start and restored.yield_long_waits
    assert (restored.max_tasks, restored.speed_limit_kb, restored.file_workers) == (3, 123, 2)


def test_confirmed_store_policy_owns_cap_flags_and_web_width_even_when_live_limits_change(fresh_appdata):
    from cozone.core.settings import Settings

    settings = Settings()
    settings.global_download_kb = 8
    settings.max_tasks = 4
    settings.limits["bt"] = 2
    settings.fair_platform_start = settings.yield_long_waits = True
    settings.save()
    committed = settings.download_policy()
    settings.global_download_kb = 1
    settings.max_tasks = 1
    settings.limits["bt"] = 4
    settings.fair_platform_start = settings.yield_long_waits = False
    assert settings.download_policy() == committed
    returned = settings.download_policy()
    returned["max_tasks"] = 500
    assert settings.download_policy()["max_tasks"] == 4
    policy = DownloadPolicy()
    policy.refresh(settings.download_policy(), settings.max_tasks, settings.limits)
    assert policy.state()["effective_bps"] == 8 * 1024
    assert policy.state()["slot_limit"] == 4  # historical BT settings no longer reserve media-budget slots
    assert policy.fair_enabled and policy.yield_long_waits
