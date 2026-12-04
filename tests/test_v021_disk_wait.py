"""Production disk gate retirement and reserve changes preserve unrelated local/platform protections."""
import pytest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from tests.test_v020_scheduler_control_progress import sched as _sched

sched = _sched
GB = S.GB


def state(sched, drive='A', status=S.QUEUED, index=0):
    task = sched.add(TaskSpec(f'https://example.test/disk/{index}', 'sites', 'single', drive + '/data'))
    task.status = status
    task.disk_waited = task.disk_hit = drive
    return task


@pytest.fixture
def local(monkeypatch, sched):
    monkeypatch.setattr(S, 'root_key', lambda path: path.split('/')[0])
    monkeypatch.setattr(S, 'root_available', lambda path: True)
    monkeypatch.setattr(S, 'free_space', lambda path: (2 * GB, 100 * GB))
    monkeypatch.setattr(sched._probes, 'get', lambda key, probe, wait: probe())
    sched.get_reserve_gb = lambda: 0.
    return sched


def hold(tasks, *, blind=True, big=True):
    return dict(since=0., free=3 * GB, full=True, blind=blind, big=big, reserve=2 * GB,
                retry_at=3600., tasks={t.id for t in tasks}, need={t.id: GB for t in tasks})


def test_idle_drive_retirement_clears_old_flags_without_ending_another_drives_wait(local):
    first = state(local, 'A', S.PAUSED)
    other = state(local, 'B', index=1)
    local._disk_holds = {'A': hold([first]), 'B': hold([other])}
    local._announced = {('disk', 'A'), ('disk', 'B')}
    local._told.add('disk')
    local._drop_unused_gates()
    assert first.disk_waited == first.disk_hit == ''
    assert other.disk_waited == other.disk_hit == 'B'
    assert set(local._disk_holds) == {'B'} and local._announced == {('disk', 'B')}
    assert 'disk' in local._told and not local._overs


def test_lower_reserve_releases_only_known_fitting_files_and_keeps_other_gates(local):
    fitting, too_large = state(local, index=0), state(local, index=1)
    h = hold([fitting, too_large])
    h['need'][too_large.id] = 5 * GB
    local._disk_holds['A'] = h
    local._announced.add(('disk', 'A'))
    local.cooldown_until['sites'] = 9999.
    local._platform_pauses['instagram'] = {'reason': 'user', 'since': 1}
    local.set_paused(True)
    gates, _reports, _changed = local._local_gates(10.)
    assert fitting.id not in gates and too_large.id in gates
    assert h['tasks'] == {too_large.id} and not h['blind']
    assert local.paused and local.cooldown_until['sites'] == 9999.
    assert local._platform_pauses['instagram'] == {'reason': 'user', 'since': 1}
    assert fitting.proc is None and too_large.proc is None


@pytest.mark.parametrize('cause', ['unknown_size', 'unknown_free', 'write_enospc', 'offline_root'])
def test_lower_reserve_does_not_treat_unknown_or_real_write_refusal_as_a_fitting_file(local, monkeypatch, cause):
    task = state(local)
    h = hold([task])
    if cause == 'unknown_size':
        h['need'] = {}
    elif cause == 'unknown_free':
        monkeypatch.setattr(S, 'free_space', lambda path: None)
    elif cause == 'write_enospc':
        h['big'] = False
    else:
        monkeypatch.setattr(S, 'root_available', lambda path: False)
    local._disk_holds['A'] = h
    gates, _reports, _changed = local._local_gates(10.)
    assert task.id in gates and local._disk_holds['A'] is h and h['blind']
    assert task.proc is None and task.status == S.QUEUED
