"""F: calendar-key sorting only; no clocks, network, processes or Qt oracle."""
from __future__ import annotations

import pytest

from cozone.core.resource_models import ResourceHit, SearchOptions
from cozone.core.resource_results import filter_hits

VALIDATION_PHASE = "functional"


def _hits(*dates):
    return tuple(ResourceHit(str(i), f"row-{i}", date_text=value) for i, value in enumerate(dates))


def _ordered(hits, *, descending=False, maximum=5000):
    return filter_hits(hits, "", SearchOptions(sort_by="date", descending=descending,
                                              deduplicate=False, max_results=maximum))


@pytest.mark.parametrize("descending", [False, True])
def test_unpadded_dates_sort_chronologically_without_rewriting_text(descending):
    values = ("2024-9-1", "2024-12-1", "2023-12-31", "2024-10-2")
    hits = _hits(*values)
    expected = [2, 0, 3, 1] if not descending else [1, 3, 0, 2]
    result = _ordered(hits, descending=descending)
    assert [h.title for h in result] == [f"row-{i}" for i in expected]
    assert [h.date_text for h in hits] == list(values)
    assert all(result[j] is hits[i] for j, i in enumerate(expected))


@pytest.mark.parametrize("values", [
    ("2024/9/1", "2024/12/1", "2024/2/29"),
    ("2024.9.1", "2024.12.1", "2024.2.29"),
    ("2024年9月1日", "2024年12月1日", "2024年2月29日"),
])
def test_reported_year_first_calendar_separators(values):
    assert [h.title for h in _ordered(_hits(*values))] == ["row-2", "row-0", "row-1"]


def test_time_components_and_fractional_seconds_are_numeric():
    hits = _hits("2024-1-2 10:00", "2024-1-2 9:05:01", "2024-1-2 9:05",
                 "2024-1-2T09:05:00.000000009", "2024-1-2T09:05:00.000000001")
    assert [h.title for h in _ordered(hits)] == ["row-2", "row-4", "row-3", "row-1", "row-0"]


def test_explicit_offsets_normalize_and_equal_instants_remain_stable():
    hits = _hits("2024-09-01T10:00:00+02:00", "2024-09-01T08:00:00Z",
                 "2024-09-01T09:00:00+0200", "2024-09-01T09:00:00Z")
    assert [h.title for h in _ordered(hits)] == ["row-2", "row-0", "row-1", "row-3"]
    assert [h.title for h in _ordered(hits, descending=True)] == ["row-3", "row-0", "row-1", "row-2"]


def test_offset_crossing_a_calendar_day_uses_actual_offset_not_machine_zone():
    hits = _hits("2024-1-1T00:30:00+01:00", "2023-12-31T23:00:00Z", "2024-1-1T00:00:00Z")
    assert [h.title for h in _ordered(hits)] == ["row-1", "row-0", "row-2"]


@pytest.mark.parametrize("descending", [False, True])
def test_unknown_ambiguous_and_invalid_dates_stay_last_in_original_order(descending):
    unknown = ("", "未知", "yesterday", "1712345678", "20240901", "01/02/2024",
               "2024-02-30", "2023-2-29", "2024-1", "2024-1-1T24:00:00",
               "2024-1-1T12:60:00", "2024-1-1T12:00:60", "2024-1-1T12:00:00+24:00",
               "2024-1-1T12:00:00+01:60", "2024-1-1T12:00:00-00:00",
               "2024-1/1", "2024-1-1Z", "2024-1-1 suffix", "２０２４-1-1", "x" * 16384)
    hits = _hits(unknown[0], "2024-9-1", *unknown[1:], "2024-12-1")
    result = _ordered(hits, descending=descending)
    assert [h.date_text for h in result[:2]] == (["2024-12-1", "2024-9-1"] if descending
                                                 else ["2024-9-1", "2024-12-1"])
    assert [h.date_text for h in result[2:]] == list(unknown)


def test_equal_dates_remain_stable_and_result_limit_does_not_change_identity():
    hits = _hits("2024/9/1", "2024-09-01", "2024年9月1日", "未知")
    for descending in (False, True):
        result = _ordered(hits, descending=descending, maximum=2)
        assert result == hits[:2]
        assert result[0] is hits[0] and result[1] is hits[1]
        assert [h.key for h in result] == [hits[0].key, hits[1].key]


def test_date_only_keeps_coarser_precision_and_does_not_become_midnight():
    hits = _hits("2024-9-1T00:00:00", "2024-9-1", "2024-9-1T00:00:00.000000001")
    assert [h.title for h in _ordered(hits)] == ["row-1", "row-0", "row-2"]
    assert [h.title for h in _ordered(hits, descending=True)] == ["row-2", "row-0", "row-1"]


def test_minute_only_keeps_coarser_precision_than_explicit_seconds():
    hits = _hits("2024-9-1T09:05:00Z", "2024-9-1T11:05+02:00", "2024-9-1T09:05:01Z")
    assert [h.title for h in _ordered(hits)] == ["row-1", "row-0", "row-2"]
    assert [h.title for h in _ordered(hits, descending=True)] == ["row-2", "row-0", "row-1"]


def test_timezone_normalization_at_calendar_limits_does_not_overflow():
    hits = _hits("0001-1-1T00:00Z", "9999-12-31T23:59Z", "0001-1-1T00:00+01:00",
                 "9999-12-31T23:59-01:00")
    assert [h.title for h in _ordered(hits)] == ["row-2", "row-0", "row-1", "row-3"]


def test_untyped_direct_dto_values_are_unknown_without_guessing_epochs():
    hits = _hits(None, 1712345678, "2024-9-1")
    assert [h.title for h in _ordered(hits)] == ["row-2", "row-0", "row-1"]


def test_mixed_zone_values_keep_floating_civil_fields_for_missing_zones():
    hits = _hits("2024-9-1T08:00", "2024-9-1T10:00+02:00", "2024-9-1T09:00",
                 "2024-9-1T10:00Z")
    assert [h.title for h in _ordered(hits)] == ["row-0", "row-1", "row-2", "row-3"]
    assert [h.title for h in _ordered(hits, descending=True)] == ["row-3", "row-2", "row-0", "row-1"]
