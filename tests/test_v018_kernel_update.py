from __future__ import annotations

from cozone.core import platforms as PF, scheduler as S
from cozone.core.models import TaskSpec


def test_new_platform_failures_tell_the_user_without_updating_shared_kernels(monkeypatch, og_tmp):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (1, {}), lambda st: None)
    s.clock = lambda: 1_800_000_000.0
    s.check_updates = lambda: True
    s.last_update_time = lambda: 0
    spawned, notices = [], []
    s._start_task_thread = lambda *a, **kw: spawned.append((a, kw))
    s.on_notice = lambda title, text: notices.append(title)
    try:
        for p in PF.REGISTRY:
            if p.since < 17 or not p.failure_notice:
                continue
            for n in range(S.FAILURE_THRESHOLD):
                st = s.add(TaskSpec(url=f"https://fixture.test/{p.key}/{n}", platform=p.key,
                                    kind="profile", out_dir=str(og_tmp)))
                st.status = S.FAILED
                s._platform_failure(st, "fixture decoder failure")
        assert not spawned and "平台多次失败" in notices
        assert not s._may_auto_update(s.clock(), "bluesky")
        assert s._may_auto_update(s.clock(), "instagram")
    finally:
        s.shutdown()
