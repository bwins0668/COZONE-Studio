"""Exact optional v0.25 settings declaration for the legacy format producers.

Only the three new, disabled defaults may be projected. Every legacy or
unknown field/value remains available to the original comparison oracle.
"""
from __future__ import annotations


OPTION_DEFAULTS = {
    "global_download_kb": 0,
    "fair_platform_start": False,
    "yield_long_waits": False,
}
OPTION_FIELDS = tuple(OPTION_DEFAULTS)


def legacy_document(document: dict) -> dict:
    assert type(document) is dict
    present = set(OPTION_FIELDS).intersection(document)
    if not present:
        return dict(document)  # unchanged older synthetic documents remain supported
    assert present == set(OPTION_FIELDS), "partial v025 settings declaration"
    for key, expected in OPTION_DEFAULTS.items():
        assert type(document[key]) is type(expected) and document[key] == expected, key
    return {key: value for key, value in document.items() if key not in OPTION_DEFAULTS}


def legacy_fields(fields) -> tuple:
    fields = tuple(fields)
    present = set(OPTION_FIELDS).intersection(fields)
    if not present:
        return fields
    assert present == set(OPTION_FIELDS) and all(fields.count(k) == 1 for k in OPTION_FIELDS)
    start = fields.index(OPTION_FIELDS[0])
    assert start > 0 and fields[start - 1] == "window_end"
    assert fields[start:start + len(OPTION_FIELDS)] == OPTION_FIELDS
    assert fields[start + len(OPTION_FIELDS):start + len(OPTION_FIELDS) + 1] == ("speed_limit_kb",)
    return fields[:start] + fields[start + len(OPTION_FIELDS):]
