"""Project exactly the declared v0.27 defaults before applying unchanged older format rules."""
from __future__ import annotations


OPTION_DEFAULTS = {"audios": True, "documents": True, "motion_mode": "system", "animation_fps": 0,
                   "notified_v027": False}
OPTION_FIELDS = tuple(OPTION_DEFAULTS)


def legacy_document(document: dict) -> dict:
    assert type(document) is dict
    assert set(OPTION_FIELDS).issubset(document), "partial v027 settings declaration"
    for key, default in OPTION_DEFAULTS.items():
        assert type(document[key]) is type(default) and document[key] == default, key
    return {key: value for key, value in document.items() if key not in OPTION_DEFAULTS}


def legacy_fields(fields) -> tuple:
    fields = tuple(fields)
    assert fields[-len(OPTION_FIELDS):] == OPTION_FIELDS, "v027 fields must be appended in their declared order"
    assert all(fields.count(key) == 1 for key in OPTION_FIELDS), "duplicate v027 field"
    return fields[:-len(OPTION_FIELDS)]
