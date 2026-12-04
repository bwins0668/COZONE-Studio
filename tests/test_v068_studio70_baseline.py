"""The later-platform projection is explicit and rejects unrelated drift."""
import copy

import pytest

from tests.tools import studio70_legacy_platforms as L


def test_table_projection_preserves_old_values_and_rejects_changed_defaults():
    document = copy.deepcopy(L.DECLARATION["table_defaults"])
    document["limits"]["instagram"] = 7
    assert L.legacy_table_defaults(document)["limits"] == {"instagram": 7}
    document["limits"]["baidu"] += 1
    with pytest.raises(AssertionError):
        L.legacy_table_defaults(document)


def test_route_declaration_cannot_hide_changes_to_old_or_unowned_hosts():
    assert L.declared_route("https://github.com/example/project", {"platform": "unknown"}, {"platform": "github"})
    assert not L.declared_route("https://github.com.evil.test/project", {"platform": "unknown"}, {"platform": "github"})
    assert not L.declared_route("https://x.com/alice", {"platform": "x"}, {"platform": "github"})
    assert not L.declared_route("https://github.com/example/project", {"platform": "unknown"}, {"platform": "pixiv"})
