"""Appearance defaults project exactly; unknown fields and changed values stay visible."""
from __future__ import annotations

from dataclasses import asdict

import pytest

from cozone.core.settings import Settings
from tests.tools import v019_settings_rules as V019
from tests.tools import v062_settings_rules as V062


def test_appearance_projection_composes_with_all_legacy_setting_declarations():
    current = asdict(Settings())
    projected = V062.legacy_document(current)
    assert set(current) - set(projected) == set(V062.OPTION_FIELDS)
    assert V019.legacy_fields(Settings.__dataclass_fields__)[-1] == "last_seen_version"
    assert not set(V062.OPTION_FIELDS).intersection(V019.legacy_document(current))


@pytest.mark.parametrize("field,value", [("ui_accent", "violet"), ("ui_density", "compact"),
                                        ("ui_scale", 110), ("ui_scale", True), ("ui_scale", 100.0)])
def test_changed_appearance_values_cannot_hide_from_the_original_comparison(field, value):
    document = dict(V062.OPTION_DEFAULTS)
    document[field] = value
    with pytest.raises(AssertionError):
        V062.legacy_document(document)


def test_projection_preserves_unknown_fields_and_refuses_partial_or_reordered_blocks():
    document = dict(V062.OPTION_DEFAULTS, unknown_extension={"keep": True})
    assert V062.legacy_document(document) == {"unknown_extension": {"keep": True}}
    with pytest.raises(AssertionError):
        V062.legacy_document({"ui_scale": 100})
    with pytest.raises(AssertionError):
        V062.legacy_fields(("ui_scale", "ui_accent", "ui_density"))
