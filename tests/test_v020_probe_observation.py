"""Concurrent probe observations retain every invocation; registry order is a display convention."""
import pytest

import test_v016_e2e_safety as legacy


@pytest.mark.parametrize('calls,accepted', [
    (('weibo', 'youtube', 'douyin'), True),
    (('douyin', 'weibo', 'youtube'), True),
    (('weibo', 'douyin', 'youtube', 'instagram'), False),
    (('weibo', 'douyin', 'youtube', 'douyin'), False),
    (('weibo', 'youtube'), False),
])
def test_probe_scope_observation_normalizes_only_order_without_hiding_extra_duplicate_or_missing_calls(calls, accepted):
    observed = []
    for platform in calls:
        legacy._record_probe_platform(observed, platform)
    expected = [p for p in legacy.PROBE_PLATFORMS if p in ('weibo', 'douyin', 'youtube')]
    assert (observed == expected) is accepted
    assert len(observed) == len(calls)
