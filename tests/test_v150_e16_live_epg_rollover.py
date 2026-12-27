"""COZONE Studio v1.5.0 E16 regression suite:
Batch Live EPG Remaining-Minutes Snapshot, Hour-Boundary Rollover & Zero-Jump Delegate Tick.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt
from PySide6.QtGui import QFont, QFontMetrics, QImage, QPainter
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from cozone.core import live_epg
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import (
    ActiveProgrammeSnapshot,
    LiveEpgService,
    format_remaining_minutes,
)
from cozone.gui.studio.live_list_view import (
    LiveChannelDelegate,
    VirtualChannelListView,
    VirtualChannelRow,
    contrast_ratio,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.qt_helpers import qapp as _shared_qapp

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _fmt_offset(ts: float, offset_hours: int = 0) -> str:
    tz = timezone(timedelta(hours=offset_hours))
    dt = datetime.fromtimestamp(ts, tz=tz)
    sign = "+" if offset_hours >= 0 else "-"
    return f"{dt.strftime('%Y%m%d%H%M%S')} {sign}{abs(offset_hours):02d}00"


def _make_channel(key: str, *, name: str = "", tvg_id: str = "", country: str = "中国") -> LiveChannel:
    return LiveChannel(
        key=key,
        name=name or f"测试频道 {key}",
        provider="Public",
        country=country,
        language="中文",
        category="新闻资讯",
        url=f"https://93.184.216.34/{key}.m3u8",
        source_type="hls",
        tvg_id=tvg_id,
    )


class _LazyRowLike(VirtualChannelRow):
    """Subclass mimicking page_live._LazyChannelRow (custom __init__ via object.__setattr__)."""

    def __init__(self, *, channel: object, epg_now: str = "", epg_progress: float = -1.0) -> None:
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "status_key", "verified")
        object.__setattr__(self, "status_label", "可用")
        object.__setattr__(self, "resolution", "1080P")
        object.__setattr__(self, "is_favorite", False)
        object.__setattr__(self, "is_active", False)
        object.__setattr__(self, "tooltip", "")
        object.__setattr__(self, "epg_now", epg_now)
        object.__setattr__(self, "epg_progress", epg_progress)
        object.__setattr__(self, "epg_start_ts", 0.0)
        object.__setattr__(self, "epg_stop_ts", 0.0)
        object.__setattr__(self, "logo_bytes", None)
        object.__setattr__(self, "requires_proxy", False)
        object.__setattr__(self, "line_count", 1)
        object.__setattr__(self, "category_label", "新闻资讯")
        object.__setattr__(self, "latency_ms", 48)
        object.__setattr__(self, "tested_at", 1_700_000_000.0)


def _build_rollover_xml(anchor_top_of_hour_utc: float) -> bytes:
    """Build multi-channel, multi-timezone XMLTV around a top-of-hour & +0800 midnight boundary."""
    t0 = anchor_top_of_hour_utc - 3600.0  # 19:00 UTC
    t1 = anchor_top_of_hour_utc           # 20:00 UTC (exact top-of-hour boundary)
    t2 = anchor_top_of_hour_utc + 3600.0  # 21:00 UTC
    t3 = anchor_top_of_hour_utc + 7200.0  # 22:00 UTC

    # +0800 midnight: 16:00 UTC == 00:00 +0800 (we use t1 directly as +0800 midnight if anchor is 16:00 UTC)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="cctv1.cn"><display-name>CCTV-1 综合</display-name></channel>'
        '<channel id="tw.midnight"><display-name>跨夜新闻台</display-name></channel>'
        '<channel id="same.title"><display-name>整点循环台</display-name></channel>'
        '<channel id="gap.ch"><display-name>分段播映台</display-name></channel>'
        # cctv1.cn: 3 back-to-back hourly shows across t1 boundary
        f'<programme start="{_fmt_offset(t0, 8)}" stop="{_fmt_offset(t1, 8)}" channel="cctv1.cn">'
        "<title>晚间新闻</title></programme>"
        f'<programme start="{_fmt_offset(t1, 8)}" stop="{_fmt_offset(t2, 8)}" channel="cctv1.cn">'
        "<title>整点财经</title></programme>"
        f'<programme start="{_fmt_offset(t2, 8)}" stop="{_fmt_offset(t3, 8)}" channel="cctv1.cn">'
        "<title>深夜访谈</title></programme>"
        # tw.midnight: +0800 midnight rollover (23:00..00:00 -> 00:00..01:00 +0800)
        f'<programme start="{_fmt_offset(t0, 8)}" stop="{_fmt_offset(t1, 8)}" channel="tw.midnight">'
        "<title>午夜倒数</title></programme>"
        f'<programme start="{_fmt_offset(t1, 8)}" stop="{_fmt_offset(t2, 8)}" channel="tw.midnight">'
        "<title>零点直击</title></programme>"
        # same.title: back-to-back identically titled episodes (must still report rolled_over=True!)
        f'<programme start="{_fmt_offset(t0, 0)}" stop="{_fmt_offset(t1, 0)}" channel="same.title">'
        "<title>整点快讯</title></programme>"
        f'<programme start="{_fmt_offset(t1, 0)}" stop="{_fmt_offset(t2, 0)}" channel="same.title">'
        "<title>整点快讯</title></programme>"
        # gap.ch: ends at t1, 30-minute gap until t1 + 1800, then resumes
        f'<programme start="{_fmt_offset(t0, -5)}" stop="{_fmt_offset(t1, -5)}" channel="gap.ch">'
        "<title>晚间剧场</title></programme>"
        f'<programme start="{_fmt_offset(t1 + 1800.0, -5)}" stop="{_fmt_offset(t2 + 1800.0, -5)}" channel="gap.ch">'
        "<title>深夜影院</title></programme>"
        "</tv>"
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Batch Snapshot Fields, Exact Remaining Minutes & Formatting
# ---------------------------------------------------------------------------


def test_snapshot_active_programmes_fields_progress_and_remaining_minutes(tmp_path: Path) -> None:
    assert format_remaining_minutes(None) == ""
    assert format_remaining_minutes(0) == ""
    assert format_remaining_minutes(-5) == ""
    assert format_remaining_minutes(1) == "剩余 1 分钟"
    assert format_remaining_minutes(45) == "剩余 45 分钟"

    # 2026-12-10 16:00:00 UTC == 2026-12-11 00:00:00 +0800
    anchor = datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc).timestamp()
    xml_bytes = _build_rollover_xml(anchor)

    svc = LiveEpgService(cache_path=tmp_path / "epg-e16.json", logo_dir=tmp_path / "logos")
    try:
        assert svc.ingest_xmltv_bytes(xml_bytes, feed_key="e16", now_ts=anchor) == 4

        # Exact 15m elapsed (45m remaining) -> progress=0.25, remaining_minutes=45
        t_quarter = anchor - 2700.0
        ch_obj = _make_channel("row-cctv1", name="CCTV-1 综合", tvg_id="cctv1.cn")
        snaps = svc.snapshot_active_programmes(
            ["cctv1.cn", "CCTV1.CN", ch_obj, "跨夜新闻台", "unknown.channel", "cctv1.cn"],
            now=t_quarter,
        )
        assert list(snaps.keys()) == ["cctv1.cn", "CCTV1.CN", "row-cctv1", "跨夜新闻台", "unknown.channel"]

        s_main = snaps["cctv1.cn"]
        assert isinstance(s_main, ActiveProgrammeSnapshot)
        assert s_main.has_current is True
        assert s_main.matched_id == "cctv1.cn"
        assert s_main.current_title == "晚间新闻"
        assert s_main.next_title == "整点财经"
        assert s_main.progress == pytest.approx(0.25)
        assert 0.0 <= s_main.progress <= 1.0
        assert s_main.remaining_minutes == 45
        assert s_main.remaining_text == "剩余 45 分钟"
        assert s_main.remaining_seconds == pytest.approx(2700.0)
        assert s_main.start_ts == pytest.approx(anchor - 3600.0)
        assert s_main.stop_ts == pytest.approx(anchor)
        assert s_main.rolled_over is False

        # Case-insensitive ID, LiveChannel object, and display-name queries all match identically
        assert snaps["CCTV1.CN"].current_title == "晚间新闻"
        assert snaps["row-cctv1"].current_title == "晚间新闻"
        assert snaps["row-cctv1"].remaining_text == "剩余 45 分钟"
        assert snaps["跨夜新闻台"].current_title == "午夜倒数"
        assert snaps["跨夜新闻台"].next_title == "零点直击"

        # Unknown channel returns clean inactive snapshot
        s_unk = snaps["unknown.channel"]
        assert s_unk.has_current is False
        assert s_unk.matched_id == ""
        assert s_unk.current_title == ""
        assert s_unk.next_title == ""
        assert s_unk.progress == 0.0
        assert s_unk.remaining_minutes == 0
        assert s_unk.remaining_text == ""
        assert s_unk.rolled_over is False

        # Boundary checks: exact start (60m), exact 1m left, 15s left (still 1m), tiny float drift at 30m
        s_start = svc.snapshot_active_programmes(["cctv1.cn"], now=anchor - 3600.0)["cctv1.cn"]
        assert s_start.progress == pytest.approx(0.0)
        assert s_start.remaining_minutes == 60
        assert s_start.remaining_text == "剩余 60 分钟"

        s_half_drift = svc.snapshot_active_programmes(["cctv1.cn"], now=anchor - 1800.0 - 1e-9)["cctv1.cn"]
        assert s_half_drift.remaining_minutes == 30
        assert s_half_drift.remaining_text == "剩余 30 分钟"

        s_1m = svc.snapshot_active_programmes(["cctv1.cn"], now=anchor - 60.0)["cctv1.cn"]
        assert s_1m.remaining_minutes == 1
        assert s_1m.remaining_text == "剩余 1 分钟"

        s_15s = svc.snapshot_active_programmes(["cctv1.cn"], now=anchor - 15.0)["cctv1.cn"]
        assert s_15s.remaining_minutes == 1
        assert s_15s.remaining_text == "剩余 1 分钟"
        assert s_15s.progress == pytest.approx(3585.0 / 3600.0)
    finally:
        svc.shutdown()


# ---------------------------------------------------------------------------
# 2. 15s Ticks Across Top-of-Hour & Midnight Rollovers (Zero XMLTV Re-Parse)
# ---------------------------------------------------------------------------


def test_snapshot_15s_ticks_hour_boundary_and_midnight_rollover_no_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    anchor = datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc).timestamp()
    xml_bytes = _build_rollover_xml(anchor)

    svc = LiveEpgService(cache_path=tmp_path / "epg-rollover.json", logo_dir=tmp_path / "logos")
    try:
        assert svc.ingest_xmltv_bytes(xml_bytes, feed_key="roll", now_ts=anchor) == 4

        # Hard guard: XMLTV parser MUST NOT be called during 15s ticks!
        def _forbid_parse(*_args, **_kwargs):
            raise AssertionError("XMLTV re-parsing must never run during 15s EPG ticks")

        monkeypatch.setattr(live_epg, "parse_xmltv_bytes", _forbid_parse)
        monkeypatch.setattr(ET, "iterparse", _forbid_parse)

        ids = ["cctv1.cn", "tw.midnight", "same.title", "gap.ch"]

        # Simulate 15s ticks from anchor-90s (15:58:30 UTC / 23:58:30 +0800) to anchor+60s (16:01:00 UTC / 00:01:00 +0800)
        rollover_ticks: dict[str, list[float]] = {k: [] for k in ids}
        prev_progress: dict[str, float] = {}

        for step in range(11):  # -90, -75, -60, -45, -30, -15, 0, +15, +30, +45, +60
            tick_ts = anchor - 90.0 + step * 15.0
            batch = svc.snapshot_active_programmes(ids, now=tick_ts)
            for k in ids:
                snap = batch[k]
                assert 0.0 <= snap.progress <= 1.0
                if snap.rolled_over:
                    rollover_ticks[k].append(tick_ts)
                if tick_ts < anchor:
                    assert snap.has_current is True
                    assert snap.remaining_minutes in (1, 2)
                    if k in prev_progress:
                        assert snap.progress > prev_progress[k]
                    prev_progress[k] = snap.progress

            if tick_ts == anchor - 15.0:
                assert batch["cctv1.cn"].current_title == "晚间新闻"
                assert batch["cctv1.cn"].next_title == "整点财经"
                assert batch["cctv1.cn"].remaining_text == "剩余 1 分钟"
                assert batch["cctv1.cn"].rolled_over is False
            elif tick_ts == anchor:
                # Exact top-of-hour & +0800 midnight rollover tick!
                assert batch["cctv1.cn"].rolled_over is True
                assert batch["cctv1.cn"].current_title == "整点财经"
                assert batch["cctv1.cn"].next_title == "深夜访谈"
                assert batch["cctv1.cn"].progress == pytest.approx(0.0)
                assert batch["cctv1.cn"].remaining_minutes == 60
                assert batch["cctv1.cn"].remaining_text == "剩余 60 分钟"

                assert batch["tw.midnight"].rolled_over is True
                assert batch["tw.midnight"].current_title == "零点直击"
                assert batch["tw.midnight"].remaining_minutes == 60

                # Same-title back-to-back episode still flips rolled_over=True
                assert batch["same.title"].rolled_over is True
                assert batch["same.title"].current_title == "整点快讯"
                assert batch["same.title"].start_ts == pytest.approx(anchor)

                # Gap channel rolls over cleanly into inactive gap with upcoming next_title
                assert batch["gap.ch"].rolled_over is True
                assert batch["gap.ch"].has_current is False
                assert batch["gap.ch"].current_title == ""
                assert batch["gap.ch"].next_title == "深夜影院"
                assert batch["gap.ch"].progress == 0.0
                assert batch["gap.ch"].remaining_minutes == 0
                assert batch["gap.ch"].remaining_text == ""
            elif tick_ts == anchor + 15.0:
                # Next 15s tick after rollover MUST clear rolled_over back to False
                for k in ids:
                    assert batch[k].rolled_over is False
                assert batch["cctv1.cn"].current_title == "整点财经"
                assert batch["cctv1.cn"].progress == pytest.approx(15.0 / 3600.0)

        for k in ids:
            assert rollover_ticks[k] == [anchor], f"Expected single exact rollover for {k}, got {rollover_ticks[k]}"

        # Gap exit at anchor + 1800s also triggers rolled_over=True cleanly
        in_gap = svc.snapshot_active_programmes(["gap.ch"], now=anchor + 1785.0)["gap.ch"]
        assert in_gap.has_current is False and in_gap.rolled_over is False
        gap_exit = svc.snapshot_active_programmes(["gap.ch"], now=anchor + 1800.0)["gap.ch"]
        assert gap_exit.has_current is True
        assert gap_exit.rolled_over is True
        assert gap_exit.current_title == "深夜影院"
        assert gap_exit.remaining_minutes == 60

        # Non-exact boundary straddle (15s tick from +3590s to +3605s across 2nd hour boundary)
        pre_2nd = svc.snapshot_active_programmes(["cctv1.cn"], now=anchor + 3590.0)
        assert pre_2nd["cctv1.cn"].current_title == "整点财经"
        assert pre_2nd["cctv1.cn"].remaining_minutes == 1
        post_2nd = svc.snapshot_active_programmes(["cctv1.cn"], now=anchor + 3605.0, previous=pre_2nd)
        assert post_2nd["cctv1.cn"].rolled_over is True
        assert post_2nd["cctv1.cn"].current_title == "深夜访谈"
        assert post_2nd["cctv1.cn"].progress == pytest.approx(5.0 / 3600.0)
        assert post_2nd["cctv1.cn"].remaining_minutes == 60

        # Backward time jump (e.g. NTP clock adjustment) recovers accurately via O(log P) bisect
        jumped_back = svc.snapshot_active_programmes(["cctv1.cn"], now=anchor - 1800.0)["cctv1.cn"]
        assert jumped_back.current_title == "晚间新闻"
        assert jumped_back.progress == pytest.approx(0.5)
        assert jumped_back.remaining_minutes == 30
        assert jumped_back.rolled_over is True
    finally:
        svc.shutdown()


def test_overlapping_xmltv_and_dict_snapshot_inputs_supported(qapp: QApplication, tmp_path: Path) -> None:
    anchor = datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc).timestamp()
    # Dirty XMLTV with overlapping programmes must match now_and_next_progress identically
    xml_overlap = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="ov.ch"><display-name>重叠节目台</display-name></channel>'
        f'<programme start="{_fmt_offset(anchor - 1800, 0)}" stop="{_fmt_offset(anchor + 1800, 0)}" channel="ov.ch">'
        "<title>特别长档</title></programme>"
        f'<programme start="{_fmt_offset(anchor - 600, 0)}" stop="{_fmt_offset(anchor + 600, 0)}" channel="ov.ch">'
        "<title>插播简讯</title></programme>"
        f'<programme start="{_fmt_offset(anchor + 1800, 0)}" stop="{_fmt_offset(anchor + 3600, 0)}" channel="ov.ch">'
        "<title>晚间专题</title></programme>"
        "</tv>"
    ).encode("utf-8")

    svc = LiveEpgService(cache_path=tmp_path / "epg-ov.json", logo_dir=tmp_path / "logos")
    view = VirtualChannelListView()
    try:
        assert svc.ingest_xmltv_bytes(xml_overlap, feed_key="ov", now_ts=anchor) == 1
        nn = svc.now_and_next_progress("ov.ch", now=anchor)
        snap = svc.snapshot_active_programmes(["ov.ch"], now=anchor)["ov.ch"]
        assert nn.current is not None and snap.current_title == nn.current.title
        assert nn.next_program is not None and snap.next_title == nn.next_program.title
        assert snap.progress == pytest.approx(nn.progress)
        assert snap.remaining_minutes == 30
        assert snap.remaining_text == "剩余 30 分钟"

        # Empty/None guard and dict snapshot update on VirtualChannelListView
        assert view.refresh_visible_epg_ticks(None) == 0
        assert view.refresh_visible_epg_ticks({}) == 0
        ch = _make_channel("ov-key", name="重叠节目台", tvg_id="ov.ch")
        view.resize(400, 320)
        view.show()
        view.set_rows(
            [
                VirtualChannelRow(
                    channel=ch,
                    status_key="verified",
                    status_label="可用",
                    resolution="1080P",
                    is_favorite=False,
                    is_active=False,
                    tooltip="",
                )
            ],
            preserve_scroll=False,
        )
        _flush(qapp)

        updated = view.refresh_visible_epg_ticks(
            {
                "ov.ch": {
                    "current_title": "特别长档",
                    "next_title": "晚间专题",
                    "progress": 0.5,
                    "remaining_minutes": 30,
                    "has_current": True,
                }
            }
        )
        assert updated == 1
        row0 = view.channel_model.row_at(0)
        assert row0 is not None
        assert row0.epg_now == "特别长档"
        assert row0.epg_next == "晚间专题"
        assert row0.epg_remaining_minutes == 30
        assert row0.epg_remaining_text == "剩余 30 分钟"

        # Roll over to gap via ChannelEpgSnapshot (now_playing=None) clears badge & progress cleanly
        cleared = view.refresh_visible_epg_ticks({"ov-key": live_epg.ChannelEpgSnapshot(now_playing=None, next_playing=None)})
        assert cleared == 1
        row0_after = view.channel_model.row_at(0)
        assert row0_after is not None
        assert row0_after.epg_now == ""
        assert row0_after.epg_progress == -1.0
        assert row0_after.epg_remaining_minutes == 0
        assert row0_after.epg_remaining_text == ""
    finally:
        view.close()
        svc.shutdown()


# ---------------------------------------------------------------------------
# 3. O(1) Per-Channel Scaling Verification (No Linear Scan Across Programmes)
# ---------------------------------------------------------------------------


def test_snapshot_active_programmes_o1_per_channel_scaling(tmp_path: Path) -> None:
    anchor = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()

    def _build_service(name: str, num_channels: int, progs_per_channel: int) -> tuple[LiveEpgService, list[str]]:
        svc = LiveEpgService(cache_path=tmp_path / f"{name}.json", logo_dir=tmp_path / f"logos-{name}")
        progs_map: dict[str, list[live_epg.EpgProgram]] = {}
        chans_map: dict[str, dict] = {}
        ids: list[str] = []
        # Place active programme near the END of a long schedule so an O(P) linear scan would hurt maximally
        start_base = anchor - (progs_per_channel - 2) * 3600.0
        for ci in range(num_channels):
            cid = f"ch{ci:04d}.tv"
            ids.append(cid)
            chans_map[cid] = {"names": [f"频道 {ci:04d}"], "icon": ""}
            progs_map[cid] = [
                live_epg.EpgProgram(
                    title=f"节目 {ci}-{pi}",
                    start_ts=start_base + pi * 3600.0,
                    stop_ts=start_base + (pi + 1) * 3600.0,
                )
                for pi in range(progs_per_channel)
            ]
        with svc._lock:
            svc._merge_parsed_schedule_locked(chans_map, progs_map, feed_key=name, now_ts=anchor)
        return svc, ids

    svc_small, ids_small = _build_service("small", 250, 4)
    svc_large, ids_large = _build_service("large", 250, 96)
    try:
        # Warm cursor on initial tick
        svc_small.snapshot_active_programmes(ids_small, now=anchor + 30.0)
        svc_large.snapshot_active_programmes(ids_large, now=anchor + 30.0)

        # Measure 20 steady-state 15s ticks including an exact hour rollover
        t0 = time.perf_counter()
        for k in range(20):
            ts = anchor + 3540.0 + k * 15.0 if k >= 10 else anchor + 45.0 + k * 15.0
            res_s = svc_small.snapshot_active_programmes(ids_small, now=ts)
            assert len(res_s) == 250
        small_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        for k in range(20):
            ts = anchor + 3540.0 + k * 15.0 if k >= 10 else anchor + 45.0 + k * 15.0
            res_l = svc_large.snapshot_active_programmes(ids_large, now=ts)
            assert len(res_l) == 250
        large_ms = (time.perf_counter() - t1) * 1000.0

        # 24x more programmes per channel must remain near-constant time (O(1) cursor, not 24x slower)
        assert large_ms < 250.0, f"20x250 batch ticks too slow: {large_ms:.1f}ms"
        assert large_ms <= max(small_ms * 3.0, small_ms + 25.0), (
            f"Expected O(1) per-channel scaling (96 vs 4 progs/ch): large={large_ms:.2f}ms small={small_ms:.2f}ms"
        )
    finally:
        svc_small.shutdown()
        svc_large.shutdown()


# ---------------------------------------------------------------------------
# 4. Zero-Jump Visible-Only In-Place Delegate Tick (Materialized & Virtual)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("virtual_mode", [False, True])
def test_refresh_visible_epg_ticks_in_place_zero_scroll_jump(
    qapp: QApplication, tmp_path: Path, virtual_mode: bool
) -> None:
    anchor = datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc).timestamp()

    # Build 120 channels with distinct schedules crossing `anchor`
    channels = [_make_channel(f"ch-{i:03d}", name=f"新闻频道 {i:03d}", tvg_id=f"ch-{i:03d}") for i in range(120)]
    progs_map = {
        ch.key: [
            live_epg.EpgProgram(title=f"前档节目 {i}", start_ts=anchor - 3600.0, stop_ts=anchor),
            live_epg.EpgProgram(title=f"整点新档 {i}", start_ts=anchor, stop_ts=anchor + 3600.0),
            live_epg.EpgProgram(title=f"后续节目 {i}", start_ts=anchor + 3600.0, stop_ts=anchor + 7200.0),
        ]
        for i, ch in enumerate(channels)
    }
    chans_map = {ch.key: {"names": [ch.name], "icon": ""} for ch in channels}

    svc = LiveEpgService(cache_path=tmp_path / f"epg-ui-{virtual_mode}.json", logo_dir=tmp_path / "logos")
    view = VirtualChannelListView()
    try:
        with svc._lock:
            svc._merge_parsed_schedule_locked(chans_map, progs_map, feed_key="ui", now_ts=anchor)

        view.resize(400, 440)
        view.show()
        _flush(qapp)

        if virtual_mode:
            def _factory(_idx: int, ch: LiveChannel) -> VirtualChannelRow:
                return _LazyRowLike(channel=ch, epg_now="初始节目", epg_progress=0.1)

            view.set_virtual_channels(channels, _factory, selected_key=channels[2].key, preserve_scroll=False)
        else:
            rows = [
                VirtualChannelRow(
                    channel=ch,
                    status_key="verified",
                    status_label="可用",
                    resolution="1080P",
                    is_favorite=False,
                    is_active=(i == 2),
                    tooltip="",
                    epg_now="初始节目",
                    epg_progress=0.1,
                    category_label="新闻资讯",
                    latency_ms=42,
                    tested_at=anchor - 10.0,
                )
                for i, ch in enumerate(channels)
            ]
            view.set_rows(rows, selected_key=channels[2].key, preserve_scroll=False)
        _flush(qapp)

        # Scroll well down the list (away from selected row #2) to prove ZERO scroll jump
        vbar = view.verticalScrollBar()
        row_h = view.current_row_height()
        target_px = min(vbar.maximum(), row_h * 58 + 13)  # Deliberately mid-row pixel offset!
        vbar.setValue(target_px)
        _flush(qapp)

        first_vis, last_vis = view.visible_row_range()
        vis_keys = view.visible_channel_keys()
        assert 0 < first_vis <= last_vis < len(channels) - 1
        assert len(vis_keys) == (last_vis - first_vis + 1)
        assert len(vis_keys) < 25

        def _top_visible_key() -> str:
            idx = view.indexAt(QPoint(4, 4))
            return view.channel_model.key_at(idx.row()) if idx.isValid() else ""

        anchor_key = _top_visible_key()
        assert anchor_key and anchor_key != channels[2].key

        # Guard against any structural reset or layout rebuild during ticks
        resets: list[int] = []
        layouts: list[int] = []
        data_changes: list[tuple[int, int]] = []
        view.channel_model.modelReset.connect(lambda: resets.append(1))
        view.channel_model.layoutChanged.connect(lambda: layouts.append(1))
        view.channel_model.dataChanged.connect(lambda tl, br, _r=None: data_changes.append((tl.row(), br.row())))

        # Tick 1: 15s before top-of-hour (pass ALL 120 channel snapshots to prove only visible rows update!)
        all_keys = [ch.key for ch in channels]
        snaps_before = svc.snapshot_active_programmes(all_keys, now=anchor - 15.0)
        updated_1 = view.refresh_visible_epg_ticks(snaps_before)
        _flush(qapp)

        assert updated_1 == len(vis_keys)
        assert vbar.value() == target_px, f"Scroll jumped on tick 1: {vbar.value()} != {target_px}"
        assert _top_visible_key() == anchor_key
        assert resets == [] and layouts == []
        assert len(data_changes) >= 1
        for tl_r, br_r in data_changes:
            assert first_vis <= tl_r <= br_r <= last_vis

        vis_row = view.channel_model.row_at(first_vis)
        assert vis_row is not None
        assert vis_row.epg_now == f"前档节目 {first_vis}"
        assert vis_row.epg_next == f"整点新档 {first_vis}"
        assert vis_row.epg_remaining_minutes == 1
        assert vis_row.epg_remaining_text == "剩余 1 分钟"
        assert vis_row.epg_progress == pytest.approx(3585.0 / 3600.0)

        # Offscreen rows were NOT touched
        offscreen_row = view.channel_model.row_at(0)
        assert offscreen_row is not None and offscreen_row.epg_now == "初始节目"

        # Idempotent re-tick with identical snapshot triggers 0 updates and 0 scroll movement
        assert view.refresh_visible_epg_ticks(snaps_before) == 0
        assert vbar.value() == target_px

        # Tick 2: cross top-of-hour boundary (anchor + 0s -> rolled_over=True)
        snaps_after = svc.snapshot_active_programmes(all_keys, now=anchor)
        assert snaps_after[vis_keys[0]].rolled_over is True
        updated_2 = view.refresh_visible_epg_ticks(snaps_after)
        _flush(qapp)

        assert updated_2 == len(vis_keys)
        assert vbar.value() == target_px, f"Scroll jumped on rollover tick: {vbar.value()} != {target_px}"
        assert _top_visible_key() == anchor_key
        assert resets == [] and layouts == []

        rolled_row = view.channel_model.row_at(first_vis)
        assert rolled_row is not None
        assert rolled_row.epg_now == f"整点新档 {first_vis}"
        assert rolled_row.epg_next == f"后续节目 {first_vis}"
        assert rolled_row.epg_remaining_minutes == 60
        assert rolled_row.epg_remaining_text == "剩余 60 分钟"
        assert rolled_row.epg_progress == pytest.approx(0.0)
    finally:
        view.close()
        svc.shutdown()


# ---------------------------------------------------------------------------
# 5. Zero Hardcoded #RRGGBB Hex, WCAG >= 4.5:1 in obsidian & alabaster, Visual Paint
# ---------------------------------------------------------------------------


def test_live_list_view_file_has_zero_hardcoded_hex_colors() -> None:
    src = (ROOT / "cozone" / "gui" / "studio" / "live_list_view.py").read_text("utf-8")
    assert not re.search(r"#[0-9a-fA-F]{6}\b", src), "live_list_view.py must contain zero #RRGGBB hex literals"


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_remaining_badge_and_progress_wcag_contrast_and_paint_both_themes(
    qapp: QApplication, theme_name: str
) -> None:
    orig_theme = studio_theme.name
    studio_theme.apply(theme_name, app=qapp)
    _flush(qapp)
    view = VirtualChannelListView()
    try:
        delegate = LiveChannelDelegate()
        pal = delegate.resolved_palette()

        # WCAG >= 4.5:1 for normal & ending-soon remaining badges and progress fill against all states
        assert contrast_ratio(pal["badge_epg_rem_fg"], pal["badge_epg_rem_bg"]) >= 4.5
        assert contrast_ratio(pal["badge_epg_rem_soon_fg"], pal["badge_epg_rem_soon_bg"]) >= 4.5
        assert contrast_ratio(pal["epg_progress_fill"], pal["epg_progress_track"]) >= 4.5
        for bg_key in ("row_bg", "hover_bg", "selected_bg", "active_bg"):
            bg = pal[bg_key]
            assert contrast_ratio(pal["badge_epg_rem_fg"], bg) >= 4.5, f"{theme_name} rem_fg vs {bg_key}"
            assert contrast_ratio(pal["badge_epg_rem_soon_fg"], bg) >= 4.5, f"{theme_name} rem_soon_fg vs {bg_key}"
            assert contrast_ratio(pal["epg_progress_fill"], bg) >= 4.5, f"{theme_name} progress_fill vs {bg_key}"

        row_normal = VirtualChannelRow(
            channel=_make_channel("c-norm", name="东方卫视高清"),
            status_key="verified",
            status_label="可用",
            resolution="1080P",
            is_favorite=False,
            is_active=False,
            tooltip="",
            epg_now="整点财经",
            epg_progress=0.35,
            epg_remaining_minutes=39,
            epg_remaining_text="剩余 39 分钟",
            category_label="新闻资讯",
        )
        row_soon = VirtualChannelRow(
            channel=_make_channel("c-soon", name="浙江卫视高清"),
            status_key="verified",
            status_label="可用",
            resolution="4K",
            is_favorite=True,
            is_active=True,
            tooltip="",
            epg_now="晚间新闻联播",
            epg_progress=0.96,
            epg_remaining_minutes=2,
            epg_remaining_text="剩余 2 分钟",
            category_label="新闻资讯",
        )
        row_inactive = VirtualChannelRow(
            channel=_make_channel("c-gap", name="休播频道"),
            status_key="unknown",
            status_label="未检测",
            resolution="",
            is_favorite=False,
            is_active=False,
            tooltip="",
            epg_now="",
            epg_next="晨间新闻",
            epg_progress=-1.0,
            epg_remaining_minutes=0,
            epg_remaining_text="",
        )

        spec_norm = delegate.remaining_badge_spec(row_normal, pal)
        spec_soon = delegate.remaining_badge_spec(row_soon, pal)
        assert spec_norm is not None and spec_norm[0] == "剩余 39 分钟" and spec_norm[1] == 39
        assert contrast_ratio(spec_norm[2], spec_norm[3]) >= 4.5
        assert spec_soon is not None and spec_soon[0] == "剩余 2 分钟" and spec_soon[1] == 2
        assert contrast_ratio(spec_soon[2], spec_soon[3]) >= 4.5
        assert delegate.remaining_badge_spec(row_inactive, pal) is None

        # Offscreen QImage render verifies both badge & progress pixels appear ONLY when active
        view.set_rows([row_normal, row_soon, row_inactive], preserve_scroll=False)
        metrics = delegate.compute_metrics(view.font())
        row_rect = QRect(0, 0, max(380, metrics.min_width), metrics.row_height)
        rem_rect_norm = delegate.remaining_badge_rect(row_rect, row_normal, metrics)
        bar_rect = delegate.epg_progress_bar_rect(row_rect, metrics)
        assert rem_rect_norm is not None

        def _paint(idx: int) -> QImage:
            img = QImage(row_rect.width(), row_rect.height(), QImage.Format_ARGB32)
            img.fill(pal["row_bg"])
            opt = QStyleOptionViewItem()
            opt.rect = QRect(row_rect)
            opt.font = view.font()
            p = QPainter(img)
            delegate.paint(p, opt, view.channel_model.index(idx, 0))
            p.end()
            return img

        img_norm = _paint(0)
        img_inactive = _paint(2)
        # Badge pill border/fill pixels painted inside rem_rect_norm for active row, absent on inactive row
        assert img_norm.pixelColor(rem_rect_norm.left() + 2, rem_rect_norm.top() + 2) != pal["row_bg"]
        assert img_norm.pixelColor(bar_rect.left() + 4, bar_rect.top()) != pal["row_bg"]
        assert img_inactive.pixelColor(bar_rect.left() + 4, bar_rect.top()) == pal["row_bg"]
    finally:
        view.close()
        studio_theme.apply(orig_theme, app=qapp)


# ---------------------------------------------------------------------------
# 6. Zero Text Clip at 150% & 200% DPI Across obsidian & alabaster
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
@pytest.mark.parametrize("scale_pct", [100, 125, 150, 200])
def test_remaining_badge_zero_text_clip_at_hidpi(
    qapp: QApplication, theme_name: str, scale_pct: int
) -> None:
    orig_theme = studio_theme.name
    studio_theme.apply(theme_name, app=qapp)
    _flush(qapp)
    view = VirtualChannelListView()
    try:
        dpi_font = QFont(qapp.font())
        dpi_font.setPointSizeF(round(9.5 * scale_pct / 100.0, 2))
        view.setFont(dpi_font)
        view.apply_theme()

        delegate = LiveChannelDelegate()
        metrics = delegate.compute_metrics(dpi_font)
        badge_fm = QFontMetrics(metrics.badge_font)
        epg_fm = QFontMetrics(metrics.epg_font)

        row_w = max(360, metrics.min_width)
        row_rect = QRect(0, 0, row_w, metrics.row_height)
        bar_rect = delegate.epg_progress_bar_rect(row_rect, metrics)
        inner = row_rect.adjusted(2, 1, -2, -1)
        star_left = inner.right() - metrics.star_width

        for mins in (1, 15, 60, 120):
            label = f"剩余 {mins} 分钟"
            row = VirtualChannelRow(
                channel=_make_channel(f"dpi-{scale_pct}-{mins}", name="中央电视台综合频道"),
                status_key="verified",
                status_label="可用",
                resolution="4K",
                is_favorite=True,
                is_active=False,
                tooltip="",
                epg_now="跨夜整点深度新闻联播报道",
                epg_progress=0.5,
                epg_remaining_minutes=mins,
                epg_remaining_text=label,
                category_label="新闻资讯",
                line_count=3,
                latency_ms=85,
                tested_at=1_700_000_000.0,
            )
            rem_rect = delegate.remaining_badge_rect(row_rect, row, metrics)
            assert rem_rect is not None, f"{theme_name} {scale_pct}% badge hidden for {label}"

            glyph_w = max(badge_fm.horizontalAdvance(label), badge_fm.boundingRect(label).width())
            glyph_h = max(badge_fm.height(), badge_fm.boundingRect(label).height())
            epg_glyph_h = max(epg_fm.height(), epg_fm.boundingRect("跨夜整点深度新闻联播报道").height())

            # Zero horizontal or vertical text clipping
            assert rem_rect.width() >= glyph_w + 2 * metrics.badge_pad_x, f"{scale_pct}% horizontal clip on {label}"
            assert rem_rect.height() >= glyph_h + 2 * metrics.badge_pad_y, f"{scale_pct}% vertical clip on {label}"
            assert metrics.epg_height >= max(epg_glyph_h, rem_rect.height()), f"{scale_pct}% Row-2 height clip"

            # Zero overlap with Row 1, progress bar, star hit-zone, or EPG text column
            assert rem_rect.top() >= metrics.title_top + metrics.top_slot_height
            assert rem_rect.bottom() < bar_rect.top()
            assert rem_rect.right() <= star_left - 6
            assert rem_rect.left() - 6 - (inner.left() + metrics.text_left_offset) >= 40
            assert bar_rect.bottom() <= metrics.row_height - 2

        # Paint full 150%/200% DPI row to QImage to verify live rendering completes cleanly
        view.set_rows([row], preserve_scroll=False)
        img = QImage(row_w, metrics.row_height, QImage.Format_ARGB32)
        img.fill(delegate.resolved_palette()["row_bg"])
        opt = QStyleOptionViewItem()
        opt.rect = QRect(row_rect)
        opt.font = dpi_font
        p = QPainter(img)
        delegate.paint(p, opt, view.channel_model.index(0, 0))
        p.end()
        assert not img.isNull()
    finally:
        view.close()
        studio_theme.apply(orig_theme, app=qapp)


# ---------------------------------------------------------------------------
# 7. UTF-8 LF Hygiene & Privacy Gate (0 Hits)
# ---------------------------------------------------------------------------


def test_e16_owned_files_utf8_lf_and_privacy_gate_zero_hits(tmp_path: Path) -> None:
    from tools import privacy_gate

    owned = [
        ROOT / "cozone" / "core" / "live_epg.py",
        ROOT / "cozone" / "gui" / "studio" / "live_list_view.py",
        ROOT / "tests" / "test_v150_e16_live_epg_rollover.py",
    ]
    staged = tmp_path / "e16_privacy_stage"
    staged.mkdir(parents=True, exist_ok=True)
    needles = privacy_gate.words()
    for p in owned:
        raw = p.read_bytes()
        assert b"\r\n" not in raw, f"Expected LF-only line endings in {p.name}"
        raw.decode("utf-8")
        if needles:
            assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + raw, needles), f"privacy hit in {p.name}"
        shutil.copy2(p, staged / p.name)

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"privacy_gate failed: {proc.stdout}\n{proc.stderr}"
    assert "0 hits" in proc.stdout
