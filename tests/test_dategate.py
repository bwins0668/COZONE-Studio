"""One date semantic (engines/common.py): ``day_str`` converts every platform timestamp to an
Asia/Shanghai day, ``DateGate`` applies the inclusive YYYYMMDD range with the newest-first
stop and the shared pinned heuristic. Also checks the gallery-dl / yt-dlp glue uses the same day."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cozone.core.models import TaskOptions  # noqa: E402
from cozone.engines import common  # noqa: E402
from cozone.engines.common import DateGate, day_str  # noqa: E402

# 2025-10-29 16:00:00 UTC == 2025-10-30 00:00:00 Asia/Shanghai
T_MIDNIGHT_SH = 1761753600


class Em:
    def __init__(self):
        self.logs = []

    def log(self, msg, level="info"):
        self.logs.append((level, str(msg)))

    def warn(self, msg):
        self.log(msg, "warn")


# ---------------------------------------------------------------- day_str
@pytest.mark.parametrize("offset_s, day", [
    (-1, "20251029"),            # 23:59:59 Shanghai on the 29th
    (0, "20251030"),             # 00:00:00 Shanghai on the 30th (16:00 UTC the day before)
    (3 * 3600, "20251030"),      # 03:00 Shanghai (19:00 UTC the 29th) -> the UTC day would be wrong
    (8 * 3600 - 1, "20251030"),  # 07:59:59 Shanghai = 23:59:59 UTC the 29th
    (8 * 3600, "20251030"),      # 08:00 Shanghai = 00:00 UTC the 30th
    (24 * 3600 - 1, "20251030"),
    (24 * 3600, "20251031"),
])
def test_day_str_midnight_to_eight_band(offset_s, day):
    ts = T_MIDNIGHT_SH + offset_s
    assert day_str(ts) == day
    assert day_str(str(ts)) == day
    assert day_str(float(ts)) == day
    assert day_str(ts * 1000) == day                                  # milliseconds
    assert day_str(datetime.fromtimestamp(ts, UTC)) == day   # aware UTC datetime
    assert day_str(datetime.fromtimestamp(ts, UTC).replace(tzinfo=None)) == day              # naive == UTC (gallery-dl / yt-dlp)
    assert day_str(datetime.fromtimestamp(ts, timezone(timedelta(hours=8)))) == day
    assert day_str(datetime.fromtimestamp(ts, timezone(timedelta(hours=-5)))) == day   # any zone


def test_day_str_is_independent_of_machine_timezone(monkeypatch):
    # day_str never calls time.localtime / naive fromtimestamp
    import time

    monkeypatch.setattr(time, "localtime", lambda *a: pytest.fail("day_str must not use localtime"))
    assert day_str(T_MIDNIGHT_SH + 3600) == "20251030"


def test_day_str_unknown_values():
    for v in (None, "", 0, -5, "abc", object(), [1]):
        assert day_str(v) == "00000000"


def test_tz_is_shanghai_or_fixed_plus_8():
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    assert now.astimezone(common.TZ).utcoffset() == timedelta(hours=8)


def test_weibo_created_at_matches_day_str():
    from cozone.engines.weibo_engine import _ymd

    # Weibo already reports Beijing time; the engine must keep the same day as day_str
    assert _ymd({"created_at": "Thu Oct 30 00:30:00 +0800 2025"}) == "20251030"
    assert _ymd({"created_at": "garbage", "mid": str(((T_MIDNIGHT_SH + 60 - 515483463) << 22))}) == "20251030"


def test_x_date_helpers_use_shanghai():
    from cozone.engines import x_engine as x

    assert x._ymd_from_iso("2025-10-29T16:30:00.000Z") == "20251030"
    assert x._ymd_from_twitter("Wed Oct 29 16:30:00 +0000 2025") == "20251030"
    snowflake = ((T_MIDNIGHT_SH * 1000 - 1288834974657) << 22)
    assert x._ymd_from_snowflake(str(snowflake)) == "20251030"


def test_bilibili_and_douyin_dates_use_shanghai():
    from cozone.engines.bilibili_engine import _date as bili_date
    from cozone.engines.douyin_engine import _date as dy_date

    assert bili_date(T_MIDNIGHT_SH + 3600) == "20251030"
    assert dy_date({"create_time": T_MIDNIGHT_SH + 3600}) == "20251030"


def test_ytdl_runner_og_day_from_timestamp():
    from cozone.engines.ytdl_runner import YtdlRunner

    info = {"timestamp": T_MIDNIGHT_SH + 3600, "upload_date": "20251029"}   # yt-dlp's UTC upload_date
    assert YtdlRunner.og_day(info) == "20251030"
    assert YtdlRunner.og_day({"upload_date": "20240101"}) == "20240101"
    assert YtdlRunner.og_day({}) == "00000000"


def test_gallery_dl_day_template_and_filter_shift_by_8h():
    """gallery-dl keeps naive UTC datetimes: the ``GDL_DAY`` template and the post-filter must
    both give the Shanghai day of a 19:00 UTC post (next day)."""
    from gallery_dl import formatter, util

    from cozone.engines.gdl_runner import GDL_DAY, date_filter_expr

    dt = datetime.fromtimestamp(T_MIDNIGHT_SH + 3 * 3600, UTC).replace(tzinfo=None)      # 19:00 UTC Oct 29
    assert formatter.parse(GDL_DAY).format_map({"date": dt}) == "20251030"
    assert formatter.parse("{date:%Y%m%d}").format_map({"date": dt}) == "20251029"   # the old UTC day
    o = TaskOptions(date_from="20251030", date_to="20251030")
    f = util.compile_filter(date_filter_expr(o, "date"))
    assert f({"date": dt}) is True
    assert f({"date": datetime.fromtimestamp(T_MIDNIGHT_SH + 25 * 3600, UTC).replace(tzinfo=None)}) is False   # newer: skip
    with pytest.raises(Exception):                                                      # older: abort()
        f({"date": datetime.fromtimestamp(T_MIDNIGHT_SH - 3600, UTC).replace(tzinfo=None)})
    assert date_filter_expr(TaskOptions(), "date") is None


# ---------------------------------------------------------------- DateGate
def test_dategate_inactive_passes_everything():
    g = DateGate(TaskOptions(), Em())
    assert [g.check(d) for d in ("19990101", "20991231", "00000000", "")] == [0, 0, 0, 0]
    assert g.seen == 4 and g.skipped == 0 and not g.stopped and not g.active


def test_dategate_inclusive_bounds_and_unknown_days():
    g = DateGate(TaskOptions(date_from="20250110", date_to="20250120"), Em(), pinned_slots=0)
    assert g.check("20250120") == 0        # == date_to inside
    assert g.check("20250110") == 0        # == date_from inside
    assert g.check("20250121") == 1        # newer: skip, keep paging
    assert g.check("00000000") == 0        # unknown passes
    assert g.check("") == 0
    assert g.check("20250109") == -1       # older: stop
    assert g.stopped and g.skipped == 2


def test_dategate_newest_first_stop_after_pinned_slots():
    em = Em()
    g = DateGate(TaskOptions(date_from="20250110"), em)
    # the first 3 entries may be pinned older posts: skipped, not a stop signal
    assert g.check("20240101") == 1
    assert g.check("20240102") == 1
    assert g.check("20240103") == 1
    assert not g.stopped
    assert g.check("20250115") == 0
    assert g.check("20250101", ident="abc") == -1     # 5th entry, older -> stop
    assert g.stopped and g.skipped == 4
    assert any("abc" in m and "20250110" in m for _, m in em.logs)


def test_dategate_platform_pinned_flag_beyond_slots():
    g = DateGate(TaskOptions(date_from="20250110"), Em(), pinned_slots=0)
    assert g.check("20240101", pinned=True) == 1      # flagged pinned: skip only
    assert g.check("20240101", pinned=False) == -1    # not pinned: stop


def test_dategate_only_date_to_never_stops():
    g = DateGate(TaskOptions(date_to="20250110"), Em(), pinned_slots=0)
    assert g.check("20250111") == 1
    assert g.check("20250110") == 0
    assert g.check("20200101") == 0        # no date_from -> never older than the range
    assert not g.stopped


def test_dategate_announce_logs_range():
    em = Em()
    DateGate(TaskOptions(date_from="20250101"), em).announce()
    assert em.logs and "20250101" in em.logs[0][1] and "不限" in em.logs[0][1]
    em2 = Em()
    DateGate(TaskOptions(), em2).announce()
    assert em2.logs == []


# ---------------------------------------------------------------- incomplete marker / streak
def test_incomplete_marker_disables_streak_until_cleared(og_tmp):
    from cozone.core.models import TaskSpec
    from cozone.engines.common import IncompleteMarker, finish_listing, make_streak

    spec = TaskSpec(url="u", platform="weibo", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(stop_on_existing=5))
    folder = og_tmp / "weibo" / "someone"
    em = Em()
    assert make_streak(spec, em, folder).limit == 5
    finish_listing(em, folder, complete=False, reason="429")
    assert IncompleteMarker(folder).exists()
    em = Em()
    assert make_streak(spec, em, folder).limit == 0           # full scan forced
    assert any("完整扫描" in m for _, m in em.logs)
    finish_listing(em, folder, complete=True)
    assert not IncompleteMarker(folder).exists()
    assert make_streak(spec, Em(), folder).limit == 5


def test_listing_interrupted_raises_when_nothing_downloaded(og_tmp):
    from cozone.core.errors import RateLimitedError, TransientError
    from cozone.engines.common import IncompleteMarker, listing_interrupted

    class Em2(Em):
        def __init__(self):
            super().__init__()
            self.incomplete = False

        def mark_incomplete(self, reason=""):
            self.incomplete = True

    folder = og_tmp / "x" / "a"
    with pytest.raises(RateLimitedError):
        listing_interrupted(Em2(), folder, RateLimitedError("429"), 0)
    assert not IncompleteMarker(folder).exists()
    em = Em2()
    listing_interrupted(em, folder, TransientError("api"), 3)      # some posts: finish, mark
    assert em.incomplete and IncompleteMarker(folder).exists()
    assert any("完整扫描" in m for _, m in em.logs)
