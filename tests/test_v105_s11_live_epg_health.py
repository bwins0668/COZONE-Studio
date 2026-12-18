"""COZONE Studio v1.0.5 S11 regression suite: Live EPG, Health Timestamps & List HiDPI/4-Theme."""
from __future__ import annotations

from datetime import datetime, timezone
import gzip
import inspect
import json
import os
from pathlib import Path
import re
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics
from PySide6.QtWidgets import QApplication

from cozone.core import live_epg, live_health
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import (
    EpgDecompressionError,
    EpgSecurityError,
    LiveEpgService,
    _gunzip_bounded,
    parse_xmltv_bytes,
    parse_xmltv_timestamp,
    sanitize_xml_control_chars,
)
from cozone.core.live_health import (
    LOCAL_MEASURED_LABEL,
    UNPROBED_LABEL,
    LiveHealth,
    LiveHealthStatus,
    LiveHealthStore,
    load_live_prefs,
    save_live_prefs,
)
from cozone.core.live_probe import LiveProbeResult
from cozone.gui.studio.live_list_view import (
    LiveChannelDelegate,
    VirtualChannelListView,
    VirtualChannelRow,
    contrast_ratio,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _fmt_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def _sample_xml(now_ts: float, *, title: str = "Evening News", cid: str = "nhk.jp", name: str = "NHK World") -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<tv>"
        f'<channel id="{cid}"><display-name>{name}</display-name></channel>'
        f'<programme start="{_fmt_utc(now_ts - 600)}" stop="{_fmt_utc(now_ts + 1200)}" channel="{cid}">'
        f"<title>{title}</title><desc>Live broadcast</desc></programme>"
        f'<programme start="{_fmt_utc(now_ts + 1200)}" stop="{_fmt_utc(now_ts + 3000)}" channel="{cid}">'
        f"<title>{title} Next</title></programme>"
        "</tv>"
    ).encode("utf-8")


def _channel(key: str = "nhk", name: str = "NHK World", country: str = "日本") -> LiveChannel:
    return LiveChannel(
        key=key,
        name=name,
        provider="Public",
        country=country,
        language="中文",
        category="新闻资讯",
        url=f"https://93.184.216.34/{key}.m3u8",
        source_type="hls",
    )


# ---------------------------------------------------------------------------
# 1. live_epg: streaming gzip bomb defense, XML safety, cross-midnight, atomic cache
# ---------------------------------------------------------------------------


def test_epg_streaming_gzip_bomb_rejected_with_byte_limit() -> None:
    # 4 MiB of zeros compresses to ~4 KiB (>1000x ratio)
    bomb = gzip.compress(b"\x00" * (4 * 1024 * 1024))
    assert len(bomb) < 16 * 1024
    with pytest.raises(EpgDecompressionError):
        _gunzip_bounded(bomb, max_bytes=64 * 1024)

    # Truncated gzip stream is also rejected cleanly instead of returning partial garbage
    valid_gz = gzip.compress(b'<?xml version="1.0"?><tv><channel id="a"/></tv>')
    truncated_gz = valid_gz[:-6]
    with pytest.raises(EpgDecompressionError):
        _gunzip_bounded(truncated_gz, max_bytes=64 * 1024)


def test_epg_control_char_sanitization_parses_dirty_xml() -> None:
    now_ts = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    dirty_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<tv>"
        '<channel id="ch.dirty"><display-name>中文\x00测试台\x0b</display-name></channel>'
        f'<programme start="{_fmt_utc(now_ts - 600)}" stop="{_fmt_utc(now_ts + 600)}" channel="ch.dirty">'
        "<title>晚间\x0c新闻&#x0b;&#0;联播\x1f</title>"
        "<desc>焦点\x07访谈&#11;栏目</desc>"
        "</programme>"
        "</tv>"
    ).encode("utf-8")

    cleaned = sanitize_xml_control_chars(dirty_xml)
    assert b"\x00" not in cleaned and b"\x0b" not in cleaned and b"&#x0b;" not in cleaned

    chans, progs = parse_xmltv_bytes(dirty_xml, now_ts=now_ts)
    assert "ch.dirty" in chans
    assert chans["ch.dirty"]["names"] == ["中文测试台"]
    assert "ch.dirty" in progs and len(progs["ch.dirty"]) == 1
    assert progs["ch.dirty"][0].title == "晚间新闻联播"
    assert progs["ch.dirty"][0].desc == "焦点访谈栏目"


@pytest.mark.parametrize(
    "payload",
    [
        b'<?xml version="1.0"?><!DOCTYPE tv [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><tv><programme start="20261210110000 +0000" stop="20261210130000 +0000" channel="a"><title>&xxe;</title></programme></tv>',
        b'<?xml version="1.0"?><!DOCTYPE tv [<!ENTITY a "xxxxxxxxxx"><!ENTITY b "&a;&a;&a;&a;&a;">]><tv><programme start="20261210110000 +0000" stop="20261210130000 +0000" channel="a"><title>&b;</title></programme></tv>',
        b'<?xml version="1.0"?><!DOCTYPE tv SYSTEM "http://evil.example/xmltv.dtd"><tv></tv>',
    ],
)
def test_epg_blocks_dtd_and_xxe_declarations(payload: bytes) -> None:
    now_ts = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    with pytest.raises(EpgSecurityError):
        parse_xmltv_bytes(payload, now_ts=now_ts)


def test_epg_cross_midnight_timezone_program_matching(tmp_path: Path) -> None:
    # 2026-12-10 00:15:00 +0800 == 2026-12-09 16:15:00 UTC
    t_after_midnight_utc = datetime(2026, 12, 9, 16, 15, 0, tzinfo=timezone.utc).timestamp()
    t_before_midnight_utc = datetime(2026, 12, 9, 15, 45, 0, tzinfo=timezone.utc).timestamp()
    t_next_slot_utc = datetime(2026, 12, 9, 16, 35, 0, tzinfo=timezone.utc).timestamp()

    # Verify UTC Z, +05:30, and Japanese 24:30 broadcast timestamps
    assert parse_xmltv_timestamp("20261209161500 Z") == pytest.approx(t_after_midnight_utc)
    assert parse_xmltv_timestamp("20261209214500 +05:30") == pytest.approx(t_after_midnight_utc)
    assert parse_xmltv_timestamp("20261209243000 +0900") == pytest.approx(
        datetime(2026, 12, 9, 15, 30, 0, tzinfo=timezone.utc).timestamp()
    )

    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="tw.night"><display-name>跨夜新闻台</display-name></channel>'
        '<channel id="us.night"><display-name>US Late</display-name></channel>'
        '<channel id="broken.midnight"><display-name>Broken Midnight</display-name></channel>'
        # +0800 cross-midnight slot: 23:30 -> 00:30 (+0800) == 15:30 -> 16:30 UTC
        '<programme start="20261209233000 +0800" stop="20261210003000 +0800" channel="tw.night">'
        "<title>零点跨夜报道</title></programme>"
        '<programme start="20261210003000 +0800" stop="20261210013000 +0800" channel="tw.night">'
        "<title>凌晨深评</title></programme>"
        # -0500 cross-midnight slot: 10:30 -0500 -> 12:00 -0500 == 15:30 -> 17:00 UTC
        '<programme start="20261209103000 -0500" stop="20261209120000 -0500" channel="us.night">'
        "<title>Midday EST</title></programme>"
        # Same-date stop < start across midnight (23:30 +0800 -> 00:30 +0800 with unincremented date)
        '<programme start="20261209233000 +0800" stop="20261209003000 +0800" channel="broken.midnight">'
        "<title>未加日期跨夜档</title></programme>"
        "</tv>"
    ).encode("utf-8")

    svc = LiveEpgService(cache_path=tmp_path / "epg-tz.json", logo_dir=tmp_path / "logos")
    try:
        assert svc.ingest_xmltv_bytes(xml_bytes, feed_key="tz", now_ts=t_after_midnight_utc) == 3

        ch_tw = _channel("tw", name="跨夜新闻台", country="台湾")
        ch_us = _channel("us", name="US Late", country="美国")
        ch_broken = _channel("br", name="Broken Midnight", country="台湾")

        snap_before = svc.get_snapshot(ch_tw, now_ts=t_before_midnight_utc)
        assert snap_before.now_text == "零点跨夜报道"
        assert snap_before.next_playing is not None and snap_before.next_playing.title == "凌晨深评"

        snap_after = svc.get_snapshot(ch_tw, now_ts=t_after_midnight_utc)
        assert snap_after.now_text == "零点跨夜报道"
        assert snap_after.next_playing is not None and snap_after.next_playing.title == "凌晨深评"

        snap_next = svc.get_snapshot(ch_tw, now_ts=t_next_slot_utc)
        assert snap_next.now_text == "凌晨深评"

        assert svc.get_snapshot(ch_us, now_ts=t_after_midnight_utc).now_text == "Midday EST"
        assert svc.get_snapshot(ch_broken, now_ts=t_after_midnight_utc).now_text == "未加日期跨夜档"
    finally:
        svc.shutdown()


def test_epg_atomic_cache_preserves_valid_cache_on_failure_and_exposes_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ts = time.time()
    cache_path = tmp_path / "live-epg-cache.json"
    feed_url = "https://93.184.216.34/guide.xml.gz"

    svc = LiveEpgService(
        cache_path=cache_path,
        logo_dir=tmp_path / "logos",
        guides=(("custom_jp", feed_url),),
    )
    try:
        valid_gz = gzip.compress(_sample_xml(now_ts, title="Valid Live Show"))
        monkeypatch.setattr(svc, "_fetch_feed_bytes", lambda *_a, **_k: valid_gz)
        counts = svc.refresh_feeds_sync(force=True)
        assert counts["custom_jp"] == 1
        assert cache_path.is_file()
        assert list(cache_path.parent.glob("*.tmp")) == []

        status_ok = svc.last_refresh_status()
        assert status_ok.state == "ok"
        assert status_ok.cache_saved is True
        assert status_ok.total_programs >= 2
        assert status_ok.feeds["custom_jp"].state == "ok"

        valid_disk_snapshot = cache_path.read_text("utf-8")

        # 1. Upstream exception must NOT overwrite valid disk cache and must report diagnostic error
        monkeypatch.setattr(svc, "_fetch_feed_bytes", lambda *_a, **_k: (_ for _ in ()).throw(OSError("upstream 503")))
        svc.refresh_feeds_sync(force=True)
        assert cache_path.read_text("utf-8") == valid_disk_snapshot
        st_err = svc.last_refresh_status()
        assert st_err.state == "failed"
        assert st_err.cache_preserved is True
        assert st_err.feeds["custom_jp"].state == "fetch_error"
        assert "upstream 503" in st_err.feeds["custom_jp"].error or st_err.last_error

        # 2. Truncated XML feed must NOT overwrite valid disk cache
        truncated_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><tv>'
            f'<channel id="nhk.jp"><display-name>NHK World</display-name></channel>'
            f'<programme start="{_fmt_utc(now_ts - 600)}" stop="{_fmt_utc(now_ts + 600)}" channel="nhk.jp">'
            "<title>Truncated Show</title></programme><programme start=\"2026"
        ).encode("utf-8")
        monkeypatch.setattr(svc, "_fetch_feed_bytes", lambda *_a, **_k: truncated_xml)
        svc.refresh_feeds_sync(force=True)
        assert cache_path.read_text("utf-8") == valid_disk_snapshot
        st_trunc = svc.last_refresh_status()
        assert st_trunc.cache_preserved is True
        assert st_trunc.feeds["custom_jp"].state in {"truncated", "parse_error"}

        # 3. Gzip bomb must NOT overwrite valid disk cache
        bomb_gz = gzip.compress(b"A" * (128 * 1024))
        monkeypatch.setattr(live_epg, "MAX_EPG_XML_BYTES", 32 * 1024)
        monkeypatch.setattr(svc, "_fetch_feed_bytes", lambda *_a, **_k: bomb_gz)
        svc.refresh_feeds_sync(force=True)
        assert cache_path.read_text("utf-8") == valid_disk_snapshot
        st_bomb = svc.last_refresh_status()
        assert st_bomb.cache_preserved is True
        assert st_bomb.feeds["custom_jp"].state == "decompression_error"

        # 4. Empty save_cache() on a fresh empty service must NOT overwrite existing valid cache file
        empty_svc = LiveEpgService(cache_path=cache_path, logo_dir=tmp_path / "logos")
        try:
            empty_svc.wait_for_cache(timeout=2.0)
            with empty_svc._lock:
                empty_svc._programmes.clear()
                empty_svc._channels.clear()
            saved = empty_svc.save_cache()
            assert saved is False
            assert cache_path.read_text("utf-8") == valid_disk_snapshot
            assert empty_svc.last_refresh_status().cache_preserved is True
        finally:
            empty_svc.shutdown()

        # Reload verifies existing cache is completely intact
        reloaded = LiveEpgService(cache_path=cache_path, logo_dir=tmp_path / "logos")
        try:
            reloaded.wait_for_cache(timeout=2.0)
            snap = reloaded.get_snapshot(_channel(), now_ts=now_ts)
            assert snap.now_text == "Valid Live Show"
        finally:
            reloaded.shutdown()
    finally:
        svc.shutdown()


def test_epg_logo_store_atomic_disk_write(tmp_path: Path) -> None:
    store = live_epg.LiveLogoStore(tmp_path / "logos")
    try:
        url = "https://93.184.216.34/logo.png"
        payload = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        store._put_disk(url, payload)
        assert list((tmp_path / "logos").glob("*.tmp")) == []
        assert store.get_cached_bytes(url) == payload
    finally:
        store.shutdown()


# ---------------------------------------------------------------------------
# 2. live_health: explicit tested_at timestamps & atomic JSON writes
# ---------------------------------------------------------------------------


def test_live_health_tested_at_distinguishes_local_measured_from_unprobed(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    path = tmp_path / "live-health.json"
    store = LiveHealthStore(path)

    # Unprobed default
    unprobed = store.get("ch-unprobed")
    assert unprobed.tested_at == 0.0
    assert unprobed.has_local_latency is False
    assert unprobed.latency_source_label() == UNPROBED_LABEL == "未测速"
    assert unprobed.latency_display() == "未测速"
    assert unprobed.latency_tier() == "unprobed"

    # Explicitly unprobed record (tested_at=0) MUST stay unprobed even with stale latency_ms
    stale_unprobed = LiveHealth(
        key="ch-stale",
        status=LiveHealthStatus.REACHABLE,
        checked_at=now,
        expires_at=now + 600,
        latency_ms=120,
        tested_at=0.0,
    )
    assert stale_unprobed.tested_at == 0.0
    assert stale_unprobed.has_local_latency is False
    assert stale_unprobed.latency_source_label() == "未测速"

    # Probed record via LiveProbeResult.to_health() auto-populates explicit tested_at
    probed = LiveProbeResult(
        key="ch-fast",
        status=LiveHealthStatus.REACHABLE,
        latency_ms=85,
        checked_at=now,
        resolution="1920x1080",
    ).to_health()
    assert probed.tested_at == pytest.approx(now)
    assert probed.has_local_latency is True
    assert probed.latency_source_label() == LOCAL_MEASURED_LABEL == "本机实测"
    assert "本机实测" in probed.latency_display() and "85ms" in probed.latency_display()
    assert probed.latency_tier() == "fast"

    # store.record_probe persists medium & slow tiers with explicit tested_at
    med = store.record_probe("ch-med", status=LiveHealthStatus.REACHABLE, latency_ms=540, tested_at=now + 1)
    slow = store.record_probe("ch-slow", status=LiveHealthStatus.REACHABLE, latency_ms=1450, tested_at=now + 2)
    store.update_many([stale_unprobed, probed])
    assert med.latency_tier() == "medium"
    assert slow.latency_tier() == "slow"

    # Disk JSON contains explicit tested_at and round-trips identically
    raw_json = json.loads(path.read_text("utf-8"))
    assert raw_json["records"]["ch-fast"]["tested_at"] == pytest.approx(now)
    assert raw_json["records"]["ch-stale"]["tested_at"] == 0.0
    assert raw_json["records"]["ch-med"]["tested_at"] == pytest.approx(now + 1)

    reloaded = LiveHealthStore(path)
    assert reloaded.get("ch-fast").has_local_latency is True
    assert reloaded.get("ch-fast").tested_at == pytest.approx(now)
    assert reloaded.get("ch-stale").has_local_latency is False
    assert reloaded.get("ch-stale").latency_source_label() == "未测速"

    # Legacy JSON record missing "tested_at" key MUST NOT fabricate local measurement
    legacy_path = tmp_path / "legacy-health.json"
    legacy_path.write_text(
        json.dumps(
            {
                "version": 1,
                "records": {
                    "legacy-ch": {
                        "key": "legacy-ch",
                        "status": "reachable",
                        "checked_at": now,
                        "expires_at": now + 600,
                        "latency_ms": 60,
                    }
                },
                "favorites": [],
            }
        ),
        encoding="utf-8",
    )
    legacy_store = LiveHealthStore(legacy_path)
    legacy_rec = legacy_store.get("legacy-ch")
    assert legacy_rec.tested_at == 0.0
    assert legacy_rec.has_local_latency is False
    assert legacy_rec.latency_source_label() == "未测速"


def test_live_health_and_prefs_atomic_writes_preserve_previous_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_800_000_000.0
    health_path = tmp_path / "health.json"
    prefs_path = tmp_path / "prefs.json"

    store = LiveHealthStore(health_path)
    store.record_probe("ch-1", status=LiveHealthStatus.VERIFIED, latency_ms=42, tested_at=now)
    save_live_prefs({"last_source_key": "jp", "use_live_proxy": False}, prefs_path)
    before_health = health_path.read_text("utf-8")
    before_prefs = prefs_path.read_text("utf-8")

    # Simulate os.replace failure mid-write: previous valid files stay intact and no .tmp files leak
    def _boom(_src, _dst):
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr(live_health.os, "replace", _boom)
    store.record_probe("ch-2", status=LiveHealthStatus.REACHABLE, latency_ms=99, tested_at=now + 5)
    save_live_prefs({"last_source_key": "tw"}, prefs_path)

    assert health_path.read_text("utf-8") == before_health
    assert prefs_path.read_text("utf-8") == before_prefs
    assert list(tmp_path.glob("*.tmp")) == []
    assert store.last_write_error != ""
    assert load_live_prefs(prefs_path)["last_source_key"] == "jp"


# ---------------------------------------------------------------------------
# 3. live_list_view: 4-theme dynamic binding, WCAG >= 4.5:1, HiDPI metrics, scroll stability
# ---------------------------------------------------------------------------


def test_live_list_view_has_zero_hardcoded_hexes_and_binds_studio_theme(qapp: QApplication) -> None:
    src = inspect.getsource(LiveChannelDelegate)
    assert not re.search(r"#[0-9a-fA-F]{6}\b", src), "LiveChannelDelegate must not contain hardcoded hex colors"

    view = VirtualChannelListView()
    try:
        assert hasattr(view, "apply_theme") and callable(view.apply_theme)
        assert hasattr(view, "_unbind_theme"), "VirtualChannelListView must bind via _bind_theme_changed"

        studio_theme.apply("obsidian", app=qapp)
        qapp.processEvents()
        seen_themes: list[str] = []
        orig_apply = view.apply_theme

        def _spy():
            seen_themes.append(studio_theme.name)
            orig_apply()

        view.apply_theme = _spy  # type: ignore[method-assign]
        for th in ("alabaster", "obsidian"):
            studio_theme.apply(th, app=qapp)
            qapp.processEvents()
        assert set(STUDIO_THEMES) <= set(seen_themes)
    finally:
        studio_theme.apply("obsidian", app=qapp)
        view.close()


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_live_list_delegate_wcag_contrast_across_all_4_themes(qapp: QApplication, theme_name: str) -> None:
    studio_theme.apply(theme_name, app=qapp)
    qapp.processEvents()
    delegate = LiveChannelDelegate()
    pal = delegate.resolved_palette()

    # Check channel name & EPG preview contrast against every row background state
    for bg_key in ("row_bg", "hover_bg", "selected_bg", "active_bg"):
        bg = pal[bg_key]
        assert contrast_ratio(pal["title_fg"], bg) >= 4.5, f"{theme_name} title_fg on {bg_key}"
        assert contrast_ratio(pal["dead_title_fg"], bg) >= 4.5, f"{theme_name} dead_title_fg on {bg_key}"
        assert contrast_ratio(pal["epg_fg"], bg) >= 4.5, f"{theme_name} epg_fg on {bg_key}"
        assert contrast_ratio(pal["epg_empty_fg"], bg) >= 4.5, f"{theme_name} epg_empty_fg on {bg_key}"

    # Check green (fast), amber (medium), red (slow), and unprobed latency badge contrast >= 4.5:1
    now = time.time()
    cases = [
        ("fast", 85, now),
        ("medium", 520, now),
        ("slow", 1450, now),
        ("unprobed", 0, 0.0),
    ]
    badge_fgs: dict[str, QColor] = {}
    for expected_tier, lat, tested in cases:
        row = VirtualChannelRow(
            channel=_channel(f"c-{expected_tier}"),
            status_key="unknown" if expected_tier == "unprobed" else "verified",
            status_label="未检测" if expected_tier == "unprobed" else "可用",
            resolution="1080P",
            is_favorite=False,
            is_active=False,
            tooltip="",
            epg_now="跨夜整点新闻联播",
            latency_ms=lat,
            tested_at=tested,
        )
        spec = delegate.latency_badge_spec(row, pal)
        assert spec is not None
        text, tier, fg, bg = spec
        assert tier == expected_tier
        assert contrast_ratio(fg, bg) >= 4.5, f"{theme_name} {expected_tier} badge contrast < 4.5"
        if expected_tier == "unprobed":
            assert text == "未测速"
        else:
            assert f"{lat}ms" in text
        badge_fgs[expected_tier] = fg

    # Semantic hue checks: green (G > R), amber (R > G > B), red (R > G and R > B)
    g_col, a_col, r_col = badge_fgs["fast"], badge_fgs["medium"], badge_fgs["slow"]
    assert g_col.green() > g_col.red(), f"{theme_name} fast badge should be green: {g_col.name()}"
    assert a_col.red() >= a_col.green() > a_col.blue(), f"{theme_name} medium badge should be amber: {a_col.name()}"
    assert r_col.red() > r_col.green() and r_col.red() > r_col.blue(), f"{theme_name} slow badge should be red: {r_col.name()}"


def test_live_list_hidpi_dynamic_row_height_no_chinese_glyph_clipping(qapp: QApplication) -> None:
    delegate = LiveChannelDelegate()
    heights: list[int] = []
    # Simulate 100%, 125%, 150%, 200% DPI font point sizes
    for scale_pct in (100, 125, 150, 200):
        f = QFont(qapp.font())
        f.setPointSizeF(round(9.5 * scale_pct / 100.0, 2))
        metrics = delegate.compute_metrics(f)
        heights.append(metrics.row_height)

        title_fm = QFontMetrics(metrics.title_font)
        epg_fm = QFontMetrics(metrics.epg_font)
        badge_fm = QFontMetrics(metrics.badge_font)

        # Chinese glyph bounding heights must fit without clipping or overlap
        title_glyph_h = max(title_fm.height(), title_fm.boundingRect("中央电视台综合频道·中国").height())
        epg_glyph_h = max(epg_fm.height(), epg_fm.boundingRect("新闻资讯 · 本机实测 · 跨夜报道").height())
        badge_glyph_h = max(badge_fm.height(), badge_fm.boundingRect("未测速1450ms4K").height())

        assert metrics.title_height >= title_glyph_h, f"{scale_pct}% title clipped"
        assert metrics.epg_height >= epg_glyph_h, f"{scale_pct}% epg clipped"
        assert metrics.badge_height >= badge_glyph_h + 2 * metrics.badge_pad_y, f"{scale_pct}% badge clipped"
        assert metrics.title_top + metrics.top_slot_height <= metrics.epg_top, f"{scale_pct}% title/epg overlap"
        assert metrics.epg_top + metrics.epg_height < metrics.progress_top, f"{scale_pct}% epg/progress overlap"
        assert metrics.progress_top + metrics.progress_height <= metrics.row_height - 2, f"{scale_pct}% bottom clip"

    assert heights[0] < heights[1] < heights[2] < heights[3], f"Expected monotonic HiDPI row heights: {heights}"


def test_live_list_scroll_position_stable_during_probe_refreshes_at_hidpi(qapp: QApplication) -> None:
    view = VirtualChannelListView()
    try:
        # Use 150% font scale so row_height > 48px (tests dynamic row height in restore_scroll_state)
        hidpi_font = QFont(qapp.font())
        hidpi_font.setPointSizeF(14.25)
        view.setFont(hidpi_font)
        view.apply_theme()
        view.resize(380, 480)
        view.show()
        _flush(qapp)

        row_h = view.current_row_height()
        assert row_h > LiveChannelDelegate.ROW_HEIGHT

        now = time.time()
        channels = [_channel(f"ch-{i:03d}", name=f"中文测试台 {i:03d}") for i in range(100)]
        rows = [
            VirtualChannelRow(
                channel=ch,
                status_key="unknown",
                status_label="未检测",
                resolution="",
                is_favorite=False,
                is_active=(i == 2),
                tooltip="",
                epg_now="跨夜整点新闻",
                epg_progress=0.4,
                latency_ms=0,
                tested_at=0.0,
            )
            for i, ch in enumerate(channels)
        ]
        view.set_rows(rows, selected_key=channels[2].key, preserve_scroll=False)
        _flush(qapp)

        vbar = view.verticalScrollBar()
        target_px = min(vbar.maximum(), row_h * 45)
        vbar.setValue(target_px)
        _flush(qapp)

        def _top_key() -> str:
            idx = view.indexAt(QPoint(4, 4))
            r = view.channel_model.row_at(idx.row()) if idx.isValid() else None
            return str(r.channel.key) if r is not None else ""

        anchor_key = _top_key()
        assert anchor_key and anchor_key != channels[2].key

        # Round 1..3: in-place probe refreshes updating latency_ms and tested_at
        for round_i in range(3):
            updated = list(rows)
            idx = 46 + round_i
            updated[idx] = VirtualChannelRow(
                channel=channels[idx],
                status_key="verified",
                status_label="可用",
                resolution="4K",
                is_favorite=False,
                is_active=False,
                tooltip="",
                epg_now="跨夜整点新闻",
                epg_progress=0.45,
                latency_ms=80 + round_i * 450,
                tested_at=now + round_i,
            )
            rows = updated
            view.set_rows(rows, selected_key=channels[2].key, preserve_scroll=True)
            _flush(qapp)
            assert vbar.value() == target_px
            assert _top_key() == anchor_key

        # Round 4: structural reorder (a newly probed channel moves to top of list)
        reordered = [rows[70]] + rows[:70] + rows[71:]
        view.set_rows(reordered, selected_key=channels[2].key, preserve_scroll=True)
        _flush(qapp)
        assert _top_key() == anchor_key, f"Expected scroll anchor {anchor_key}, got {_top_key()}"
    finally:
        view.close()
