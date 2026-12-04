"""Exact Studio appearance preference declaration for historical settings oracles."""
from __future__ import annotations


OPTION_DEFAULTS = {"ui_accent": "cobalt", "ui_density": "comfortable", "ui_scale": 100}
OPTION_FIELDS = tuple(OPTION_DEFAULTS)


def legacy_document(document: dict) -> dict:
    assert type(document) is dict
    present = set(OPTION_FIELDS).intersection(document)
    if not present:
        return dict(document)
    assert present == set(OPTION_FIELDS), "partial v062 appearance declaration"
    for key, expected in OPTION_DEFAULTS.items():
        assert type(document[key]) is type(expected) and document[key] == expected, key
    return {key: value for key, value in document.items() if key not in OPTION_DEFAULTS}


def legacy_fields(fields) -> tuple:
    fields = tuple(fields)
    present = set(OPTION_FIELDS).intersection(fields)
    if not present:
        return fields
    assert present == set(OPTION_FIELDS) and all(fields.count(key) == 1 for key in OPTION_FIELDS)
    start = fields.index(OPTION_FIELDS[0])
    assert fields[start:start + len(OPTION_FIELDS)] == OPTION_FIELDS
    return fields[:start] + fields[start + len(OPTION_FIELDS):]
