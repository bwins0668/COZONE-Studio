"""F: pure logic/default serialization; no Qt, clocks, process or network oracle."""
from __future__ import annotations

import copy
from dataclasses import asdict

import pytest

from cozone.core.settings import Settings
from tests.tools import v019_settings_rules as V019
from tests.tools import v025_settings_rules as V025
from tests.tools import v027_settings_rules as V027

VALIDATION_PHASE = "functional"


def test_actual_settings_only_declares_three_disabled_optional_defaults():
    current = asdict(Settings())
    document = V027.legacy_document(current)
    assert len(current) - len(document) == 5
    assert {key: document[key] for key in V025.OPTION_FIELDS} == V025.OPTION_DEFAULTS
    assert all(type(document[key]) is type(value) for key, value in V025.OPTION_DEFAULTS.items())
    projected = V025.legacy_document(document)
    assert len(document) - len(projected) == 3
    assert projected == {key: value for key, value in document.items() if key not in V025.OPTION_FIELDS}
    fields = V027.legacy_fields(Settings.__dataclass_fields__)
    assert V025.legacy_fields(fields) == tuple(key for key in fields if key not in V025.OPTION_FIELDS)
    assert V019.legacy_fields(fields)[-1] == "last_seen_version"


@pytest.mark.parametrize("field,value", [
    ("global_download_kb", True), ("global_download_kb", False),
    ("global_download_kb", 1), ("global_download_kb", -1), ("global_download_kb", 0.0),
    ("fair_platform_start", 0), ("fair_platform_start", True),
    ("yield_long_waits", 0), ("yield_long_waits", True),
])
def test_projection_refuses_nondeclared_value_or_bool_integer_drift(field, value):
    document = dict(V025.OPTION_DEFAULTS, onboarding_state="")
    document[field] = value
    with pytest.raises(AssertionError):
        V019.legacy_document(document)


@pytest.mark.parametrize("missing", V025.OPTION_FIELDS)
def test_projection_refuses_partial_new_declaration(missing):
    document = dict(V025.OPTION_DEFAULTS, onboarding_state="")
    del document[missing]
    with pytest.raises(AssertionError):
        V019.legacy_document(document)


@pytest.mark.parametrize("drift", ["old_value", "old_type", "unknown", "runtime"])
def test_exact_projection_still_exposes_every_unrelated_difference(drift):
    old = {"out_dir": "old", "restore_tasks": False, "limits": {"instagram": 1}}
    new = copy.deepcopy(dict(old, **V025.OPTION_DEFAULTS, onboarding_state=""))
    if drift == "old_value":
        new["out_dir"] = "changed"
    elif drift == "old_type":
        new["restore_tasks"] = 0
    elif drift == "unknown":
        new["unknown_download_option"] = False
    else:
        new["load_origin"] = "main"
    original = copy.deepcopy(new)
    projected = V019.legacy_document(new)
    assert new == original
    assert not V019.same_value(projected, old)
    assert not V019.declares_help_only(old, new)


@pytest.mark.parametrize("change", ["swap", "duplicate", "missing", "moved_block"])
def test_fields_only_project_exact_new_block_without_hiding_legacy_order(change):
    original = ("window_end", *V025.OPTION_FIELDS, "speed_limit_kb", "onboarding_state")
    fields = list(original)
    if change == "swap":
        fields[1], fields[2] = fields[2], fields[1]
    elif change == "duplicate":
        fields.insert(1, V025.OPTION_FIELDS[0])
    elif change == "missing":
        fields.remove(V025.OPTION_FIELDS[0])
    else:
        fields = [*V025.OPTION_FIELDS, "window_end", "speed_limit_kb", "onboarding_state"]
    with pytest.raises(AssertionError):
        V019.legacy_fields(fields)
    assert V019.legacy_fields(original) == ("window_end", "speed_limit_kb")
