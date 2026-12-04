"""Fixed v0.18 archive: only the declared help preference may change the complete settings object."""
import copy
import json

import pytest

from tests import test_v016_pins as P16
from tests import test_v018_pins as P18
from tests.tools.v019_settings_rules import declares_help_only, legacy_document, legacy_fields, same_value
from tests.tools import v027_settings_rules as V027
from tests.tools.studio70_legacy_platforms import legacy_table_defaults


@pytest.fixture(scope="module")
def old_tree():
    return P18.BD.tree_for_ref("15e686db364319b1b6383dc3fe6941a7288007e0")


def test_complete_settings_write_and_both_readers_have_only_the_declared_help_addition(og_tmp, child_env, old_tree):
    old, new = P18.run_pin("settings_write", {"old": P16.SETTINGS_OLD, "new": P16.SETTINGS_NEW},
                           og_tmp / "write", child_env, old_tree)
    before, current = json.loads(old["file"]), json.loads(new["file"])
    assert declares_help_only(before, V027.legacy_document(current)), P16.diff_paths(before, current)
    assert "load_origin" not in current
    files = {"legacy": old["file"], **{value or "unset": json.dumps(dict(current, onboarding_state=value))
                                       for value in ("", "pending", "done")}}
    a, b = P18.run_pin("settings_read", {"files": files}, og_tmp / "read", child_env, old_tree)
    for label, expected in (("legacy", ""), ("unset", ""), ("pending", "pending"), ("done", "done")):
        extra = set(current['bulk_pacing']) - set(before['bulk_pacing']) if label != 'legacy' else set()
        assert a[label]["errors"] == [f'bulk_pacing.{key}（未知平台，已忽略）' for key in sorted(extra)]
        assert b[label]["errors"] == []
        assert same_value(legacy_table_defaults(a[label]["saved"]), before)
        assert same_value(legacy_document(V027.legacy_document(b[label]["saved"]), expected=expected), before)


@pytest.mark.parametrize("mutation", ["missing", "wrong_default", "wrong_type", "unknown_key", "old_value", "old_type",
                                      "runtime_key"])
def test_help_declaration_rejects_every_unrelated_or_wrong_difference(mutation):
    old = {"out_dir": "synthetic", "limits": {"instagram": 1}, "restore_tasks": False}
    new = copy.deepcopy(dict(old, onboarding_state=""))
    if mutation == "missing":
        del new["onboarding_state"]
    elif mutation == "wrong_default":
        new["onboarding_state"] = "pending"
    elif mutation == "wrong_type":
        new["onboarding_state"] = False
    elif mutation == "unknown_key":
        new["other_new_state"] = ""
    elif mutation == "runtime_key":
        new["load_origin"] = "main"
    elif mutation == "old_type":
        new["limits"]["instagram"] = True
    else:
        new["limits"]["instagram"] = 2
    assert not declares_help_only(old, new)


def test_field_projection_requires_exact_append_and_never_filters_an_unknown_field():
    assert legacy_fields(("a", "b", "onboarding_state")) == ("a", "b")
    for fields in (("a", "onboarding_state", "b"), ("a",), ("onboarding_state", "onboarding_state")):
        with pytest.raises(AssertionError):
            legacy_fields(fields)
    old = {"a": 1}
    new = {"a": 1, "onboarding_state": "", "unknown": 2}
    assert legacy_document(new) == {"a": 1, "unknown": 2} and not declares_help_only(old, new)


def test_reader_comparison_rejects_bool_integer_drift_that_plain_equality_hides():
    expected = {"restore_tasks": False, "limits": {"instagram": 1}}
    drifted = {"restore_tasks": 0, "limits": {"instagram": True}}
    assert drifted == expected and not same_value(drifted, expected)
