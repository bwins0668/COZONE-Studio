"""The one declared v0.19 settings addition, composed with unchanged older format rules.

v0.44: the later declared blocks compose in front of the help preference - the two BT revival
gate keys (v044) and the five v0.27 option fields. Both layers stay optional for the older
synthetic documents; when present they are checked exactly like every other declaration.
"""
from __future__ import annotations

import copy

from tests.tools import v025_settings_rules as V025
from tests.tools import v027_settings_rules as V027
from tests.tools import v044_settings_rules as V044
from tests.tools import v062_settings_rules as V062
from tests.tools.studio70_legacy_platforms import legacy_table_defaults


HELP_FIELD = "onboarding_state"


def legacy_document(document: dict, *, expected: str = "") -> dict:
    """Remove exactly the declared, checked help field; preserve every other key/value for old rules."""
    document = V062.legacy_document(document)
    document = V044.legacy_document(document)
    if set(V027.OPTION_FIELDS).intersection(document):
        document = V027.legacy_document(document)
    document = V025.legacy_document(document)
    assert type(document) is dict
    assert type(expected) is str and expected in ("", "pending", "done")
    assert HELP_FIELD in document and type(document[HELP_FIELD]) is str and document[HELP_FIELD] == expected
    return legacy_table_defaults({key: value for key, value in document.items() if key != HELP_FIELD})


def legacy_fields(fields) -> tuple:
    fields = tuple(fields)
    fields = V062.legacy_fields(fields)
    if set(V027.OPTION_FIELDS).intersection(fields):
        fields = V027.legacy_fields(fields)
    fields = V044.legacy_fields(fields)
    fields = V025.legacy_fields(fields)
    assert fields[-1:] == (HELP_FIELD,) and fields.count(HELP_FIELD) == 1
    return fields[:-1]


def legacy_registry(record: dict) -> dict:
    result = copy.deepcopy(record)
    result["settings_keys"] = list(legacy_fields(result["settings_keys"]))
    result["settings_defaults"] = legacy_document(result["settings_defaults"])
    extra_logins = ["quark", "uc", "baidu", "pan123", "aliyun"]
    if any(key in result.get("LOGIN_PLATFORMS", ()) for key in extra_logins):
        assert result["LOGIN_PLATFORMS"][-len(extra_logins):] == extra_logins
        result["LOGIN_PLATFORMS"] = result["LOGIN_PLATFORMS"][:-len(extra_logins)]
    return result


def declares_help_only(old: dict, new: dict, *, expected: str = "") -> bool:
    if type(old) is not dict or HELP_FIELD in old:
        return False
    try:
        return same_value(legacy_document(new, expected=expected), old)
    except (AssertionError, TypeError):
        return False


def same_value(a, b) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same_value(a[key], b[key]) for key in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same_value(x, y) for x, y in zip(a, b))
    return a == b
