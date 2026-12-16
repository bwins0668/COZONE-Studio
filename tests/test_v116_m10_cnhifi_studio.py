"""v1.1.6 M10 regression suite: CNHiFi spec extraction, 4-tier zero-network filters, HiFi engine handoff & 4-theme UX."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import socket
import struct
from types import SimpleNamespace

import pytest

from cozone.core import cnhifi_music_provider as CMP
from cozone.core import settings as S
from cozone.core.aggregation_models import CatalogItem
from cozone.core.hires_site_template import HiResAlbumDetail, HiResTrack
from cozone.gui.studio import page_cnhifi as PC

REPO_ROOT = Path(__file__).resolve().parents[1]
REQUIRED_HIFI_KEYS = {
    "url",
    "title",
    "artist",
    "album",
    "cover_url",
    "spec_badge",
    "sample_rate",
    "bit_depth",
    "is_dsd",
    "start_ms",
    "end_ms",
}


def _build_flac_header(*, sample_rate: int = 96000, channels: int = 2, bits_per_sample: int = 24, total_samples: int = 96000 * 360) -> bytes:
    block_header = bytes([0x80, 0x00, 0x00, 34])
    sizes = struct.pack(">HH", 4096, 4096) + b"\x00\x00\x00\x00\x00\x00"
    packed = (
        ((sample_rate & 0xFFFFF) << 44)
        | (((channels - 1) & 0x7) << 41)
        | (((bits_per_sample - 1) & 0x1F) << 36)
        | (total_samples & 0xFFFFFFFFF)
    )
    return b"fLaC" + block_header + sizes + packed.to_bytes(8, "big") + (b"\x11" * 16) + (b"\x00" * 256)


def _make_page_and_host(tmp_path: Path, monkeypatch):
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path / "app")
    (tmp_path / "app").mkdir(parents=True, exist_ok=True)
    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(tmp_path / "dl"), proxy_for=lambda _k: "", cookie_spec=lambda _p: None),
        admit_text=lambda *_a, **_kw: None,
        toast_requested=SimpleNamespace(emit=lambda _m: None),
    )
    page = PC.CnHifiStandalonePage(host)
    return app, page, host


def _cleanup_page(page, app) -> None:
    try:
        page.shutdown()
    finally:
        page.hide()
        page.close()
        page.deleteLater()
        app.processEvents()


# ---------------------------------------------------------------------------
# 1. Spec Extraction Helper (DSD64/128/256/512, 24bit Hi-Res, WAV/FLAC CD)
# ---------------------------------------------------------------------------

def test_extract_cnhifi_audio_spec_dsd_tiers():
    d64 = CMP.extract_cnhifi_audio_spec("Kind of Blue (SACD-DSD64 Direct Transfer)", "1bit/2.8MHz DSD")
    assert d64["spec_tier"] == "dsd"
    assert d64["spec_badge"] == "DSD64"
    assert d64["sample_rate_hz"] == 2_822_400
    assert d64["bit_depth"] == 1
    assert d64["is_dsd"] is True

    d128 = CMP.extract_cnhifi_audio_spec("Hotel California (SACD-DSD128 Remaster)", "Elektra / MoFi")
    assert d128["spec_tier"] == "dsd"
    assert d128["spec_badge"] == "DSD128"
    assert d128["sample_rate_hz"] == 5_644_800
    assert d128["bit_depth"] == 1
    assert d128["is_dsd"] is True

    d256 = CMP.extract_cnhifi_audio_spec("Beethoven Symphony No.9 [DSD256 / 11.2MHz]")
    assert d256["spec_tier"] == "dsd"
    assert d256["spec_badge"] == "DSD256"
    assert d256["sample_rate_hz"] == 11_289_600
    assert d256["bit_depth"] == 1
    assert d256["is_dsd"] is True

    d512 = CMP.extract_cnhifi_audio_spec("母带DSD512典藏版", "22.6MHz")
    assert d512["spec_tier"] == "dsd"
    assert d512["spec_badge"] == "DSD512"
    assert d512["sample_rate_hz"] == 22_579_200
    assert d512["is_dsd"] is True

    dsf_mhz = CMP.extract_cnhifi_audio_spec("Jazz at the Pawnshop", "DSF 5.6MHz")
    assert dsf_mhz["spec_tier"] == "dsd"
    assert dsf_mhz["spec_badge"] == "DSD128"
    assert dsf_mhz["sample_rate_hz"] == 5_644_800
    assert dsf_mhz["is_dsd"] is True

    sacd_only = CMP.extract_cnhifi_audio_spec("Classical Reference SACD ISO")
    assert sacd_only["spec_tier"] == "dsd"
    assert sacd_only["spec_badge"] == "DSD64"
    assert sacd_only["is_dsd"] is True

    # Unzip password 'cndsd.com' MUST NOT false-positive as DSD
    not_dsd = CMP.extract_cnhifi_audio_spec("普通专辑 FLAC", "默认解压密码 cndsd.com")
    assert not_dsd["is_dsd"] is False
    assert not_dsd["spec_tier"] == "lossless_cd"
    assert not_dsd["spec_badge"] == "FLAC"


def test_extract_cnhifi_audio_spec_hires_24bit_variants():
    h192 = CMP.extract_cnhifi_audio_spec("渡口 · 蔡琴发烧金曲母带典藏", "FLAC 24bit/192kHz")
    assert h192["spec_tier"] == "hires_24bit"
    assert h192["spec_badge"] == "24bit/192kHz"
    assert h192["sample_rate_hz"] == 192_000
    assert h192["bit_depth"] == 24
    assert h192["is_dsd"] is False

    h96_pipe = CMP.extract_cnhifi_audio_spec("太阳之子", "FLAC|96kHz/24bit")
    assert h96_pipe["spec_tier"] == "hires_24bit"
    assert h96_pipe["spec_badge"] == "24bit/96kHz"
    assert h96_pipe["sample_rate_hz"] == 96_000
    assert h96_pipe["bit_depth"] == 24
    assert h96_pipe["is_dsd"] is False

    h96_compact = CMP.extract_cnhifi_audio_spec("叶惠美 24/96 母带复刻")
    assert h96_compact["spec_tier"] == "hires_24bit"
    assert h96_compact["spec_badge"] == "24bit/96kHz"
    assert h96_compact["sample_rate_hz"] == 96_000
    assert h96_compact["bit_depth"] == 24

    h88 = CMP.extract_cnhifi_audio_spec("Random Access Memories", "WAV 24bit/88.2kHz")
    assert h88["spec_tier"] == "hires_24bit"
    assert h88["spec_badge"] == "24bit/88.2kHz"
    assert h88["sample_rate_hz"] == 88_200
    assert h88["bit_depth"] == 24

    h48_24 = CMP.extract_cnhifi_audio_spec("魔杰座 [SHM-CD]", "WAV|48kHz/24bit")
    assert h48_24["spec_tier"] == "hires_24bit"
    assert h48_24["spec_badge"] == "24bit/48kHz"
    assert h48_24["sample_rate_hz"] == 48_000
    assert h48_24["bit_depth"] == 24

    h32_384 = CMP.extract_cnhifi_audio_spec("Studio Tape 32bit/384kHz WAV")
    assert h32_384["spec_tier"] == "hires_24bit"
    assert h32_384["spec_badge"] == "32bit/384kHz"
    assert h32_384["sample_rate_hz"] == 384_000
    assert h32_384["bit_depth"] == 32

    dxd = CMP.extract_cnhifi_audio_spec("Nordic Sound DXD Master", "FLAC")
    assert dxd["spec_tier"] == "hires_24bit"
    assert dxd["sample_rate_hz"] == 352_800
    assert dxd["bit_depth"] == 24


def test_extract_cnhifi_audio_spec_lossless_cd_and_no_false_positives():
    flac_cd = CMP.extract_cnhifi_audio_spec("民歌蔡琴", "FLAC 16bit/44.1kHz")
    assert flac_cd["spec_tier"] == "lossless_cd"
    assert flac_cd["spec_badge"] == "FLAC"
    assert flac_cd["sample_rate_hz"] == 44_100
    assert flac_cd["bit_depth"] == 16
    assert flac_cd["is_dsd"] is False

    wav_cd = CMP.extract_cnhifi_audio_spec("天空 · 香港首版 WAV 原抓")
    assert wav_cd["spec_tier"] == "lossless_cd"
    assert wav_cd["spec_badge"] == "WAV"
    assert wav_cd["sample_rate_hz"] == 44_100
    assert wav_cd["bit_depth"] == 16
    assert wav_cd["is_dsd"] is False

    # '24/7' MUST NOT be parsed as 24bit, and '256k' MUST NOT be parsed as 256kHz
    radio_flac = CMP.extract_cnhifi_audio_spec("24/7 无损电台 Radio Paradise", "FLAC Lossless")
    assert radio_flac["spec_tier"] == "lossless_cd"
    assert radio_flac["spec_badge"] == "FLAC"
    assert radio_flac["bit_depth"] == 16
    assert radio_flac["sample_rate_hz"] == 44_100

    radio_256k = CMP.extract_cnhifi_audio_spec("SomaFM Groove Salad", "256k Audiophile MP3")
    assert radio_256k["spec_tier"] == "lossless_cd"
    assert radio_256k["sample_rate_hz"] == 44_100
    assert radio_256k["is_dsd"] is False


def test_cnhifi_item_audio_spec_non_breaking_catalog_cards_and_serialization():
    # CatalogItem constructor & to_dict/from_dict roundtrip stay 100% intact
    cat_item = CatalogItem(
        provider_id="cnhifi_music",
        item_id="9001",
        kind="music",
        title="Kind of Blue SACD",
        creators=("Miles Davis",),
        source_url="https://hires.cnhifi.net/show/?id=9001",
        description="DSD128 · VIP 会员专享",
        formats=("DSD128",),
        evidence=("cnhifi:vip_catalog", "cnhifi:spec:DSD128"),
    )
    serialized = cat_item.to_dict()
    rehydrated = CatalogItem.from_dict(serialized)
    assert rehydrated == cat_item

    spec = CMP.cnhifi_item_audio_spec(cat_item)
    assert spec["spec_tier"] == "dsd"
    assert spec["spec_badge"] == "DSD128"
    assert spec["sample_rate_hz"] == 5_644_800
    assert spec["bit_depth"] == 1
    assert spec["is_dsd"] is True
    assert CMP.cnhifi_item_spec_badge(cat_item) == "DSD128"

    # AudiophileRadioStation keeps constructor & to_dict untouched while exposing .audio_spec
    st = CMP.BUILTIN_AUDIOPHILE_RADIOS[0]
    st_dict = st.to_dict()
    assert st_dict["station_id"] == st.station_id
    assert st.audio_spec["spec_tier"] == "lossless_cd"
    assert st.audio_spec["spec_badge"] == "FLAC"
    assert st.audio_spec["is_dsd"] is False

    # parse_search_html attaches spec_tier evidence cleanly without breaking CatalogItem fields
    html_doc = (
        '<html><body><div class="tuijian_row">'
        '<a href="/show/?id=501" class="tuijian_item">'
        '<div class="zhuanji_title">月光奏鸣曲 DSD64 原盘</div>'
        '<div class="zhuanji_zz">贝多芬</div>'
        '<span class="bm">DSD64</span>'
        "</a></div></body></html>"
    ).encode("utf-8")
    parsed_items = CMP.parse_search_html(html_doc, query="贝多芬")
    assert len(parsed_items) == 1
    assert "cnhifi:spec_tier:dsd" in parsed_items[0].evidence
    assert CMP.cnhifi_item_audio_spec(parsed_items[0])["spec_badge"] == "DSD64"

    # extract_detail_metadata includes optional audio_spec key
    detail_html = (
        '<html><body><div class="details_name">交响曲 24bit/192kHz</div>'
        '<div class="biaoshi">FLAC|192kHz/24bit</div></body></html>'
    ).encode("utf-8")
    meta = CMP.extract_detail_metadata(detail_html)
    assert meta["audio_spec"]["spec_tier"] == "hires_24bit"
    assert meta["audio_spec"]["sample_rate_hz"] == 192_000


# ---------------------------------------------------------------------------
# 2. Audiophile Format Quick-Filter Pills & Zero-Network Churn Verification
# ---------------------------------------------------------------------------

def test_spec_filter_pills_exist_and_filter_all_4_tiers_on_showcase(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    try:
        assert PC.CNHIFI_SPEC_FILTERS == (
            ("all", "全部母带"),
            ("dsd", "DSD·SACD"),
            ("hires_24bit", "24bit Hi-Res"),
            ("lossless_cd", "FLAC·WAV 原抓"),
        )
        for key, label in PC.CNHIFI_SPEC_FILTERS:
            assert key in page._spec_filter_buttons
            assert page._spec_filter_buttons[key].text() == label

        total_count = page.album_model.rowCount()
        assert total_count >= 10
        assert page.active_spec_filter() == "all"

        # DSD·SACD
        page._spec_filter_buttons["dsd"].click()
        app.processEvents()
        dsd_items = page.album_model.items()
        assert page.active_spec_filter() == "dsd"
        assert len(dsd_items) >= 2
        assert all(CMP.cnhifi_item_audio_spec(it)["spec_tier"] == "dsd" for it in dsd_items)
        assert f"{len(dsd_items)} / {total_count}" in page.spec_filter_count_lbl.text()

        # 24bit Hi-Res
        page._spec_filter_buttons["hires_24bit"].click()
        app.processEvents()
        hires_items = page.album_model.items()
        assert page.active_spec_filter() == "hires_24bit"
        assert len(hires_items) >= 4
        assert all(CMP.cnhifi_item_audio_spec(it)["spec_tier"] == "hires_24bit" for it in hires_items)

        # FLAC·WAV 原抓
        page._spec_filter_buttons["lossless_cd"].click()
        app.processEvents()
        cd_items = page.album_model.items()
        assert page.active_spec_filter() == "lossless_cd"
        assert len(cd_items) >= 2
        assert all(CMP.cnhifi_item_audio_spec(it)["spec_tier"] == "lossless_cd" for it in cd_items)

        # Partition completeness: DSD + 24bit + CD == Total
        assert len(dsd_items) + len(hires_items) + len(cd_items) == total_count

        # Back to 全部母带
        page._spec_filter_buttons["all"].click()
        app.processEvents()
        assert page.active_spec_filter() == "all"
        assert page.album_model.rowCount() == total_count
    finally:
        _cleanup_page(page, app)


def test_spec_filter_switching_triggers_zero_network_churn_on_loaded_items(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    try:
        loaded_items = [
            CatalogItem("cnhifi_music", "m1", "music", "SACD Classical", formats=("DSD64",)),
            CatalogItem("cnhifi_music", "m2", "music", "Live Concert DSD128", formats=("DSD128",)),
            CatalogItem("cnhifi_music", "m3", "music", "Master Remaster", formats=("FLAC|192kHz/24bit",)),
            CatalogItem("cnhifi_music", "m4", "music", "Soundtrack 24/96", formats=("WAV|96kHz/24bit",)),
            CatalogItem("cnhifi_music", "m5", "music", "Unplugged FLAC 原抓", formats=("FLAC",)),
            CatalogItem("cnhifi_music", "m6", "music", "Acoustic WAV 16bit/44.1kHz", formats=("WAV",)),
        ]
        page._refresh_grid(custom_items=loaded_items)
        app.processEvents()
        assert page.album_model.rowCount() == 6

        # Hard-block all network & async worker spawns while cycling through every filter pill
        def _forbid(*args, **kwargs):
            raise AssertionError(f"Spec filter switch must not trigger network/workers: {args!r}")

        monkeypatch.setattr(socket, "create_connection", _forbid)
        monkeypatch.setattr(socket, "getaddrinfo", _forbid)
        monkeypatch.setattr(page, "_browse_live_async", _forbid)
        monkeypatch.setattr(page, "_search_live_async", _forbid)
        monkeypatch.setattr(page, "_spawn_worker", _forbid)

        gen_before = page._browse_gen

        page.set_spec_filter("dsd")
        assert [it.item_id for it in page.album_model.items()] == ["m1", "m2"]

        page.set_spec_filter("hires_24bit")
        assert [it.item_id for it in page.album_model.items()] == ["m3", "m4"]

        page.set_spec_filter("lossless_cd")
        assert [it.item_id for it in page.album_model.items()] == ["m5", "m6"]

        page.set_spec_filter("all")
        assert [it.item_id for it in page.album_model.items()] == ["m1", "m2", "m3", "m4", "m5", "m6"]

        assert page._browse_gen == gen_before
    finally:
        _cleanup_page(page, app)


def test_spec_filter_visibility_on_radio_and_category_reset(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    try:
        page.show()
        app.processEvents()
        assert not page.spec_filter_bar.isHidden()

        page.set_spec_filter("dsd")
        assert page.active_spec_filter() == "dsd"

        # Switching to radio hides album spec filter bar & preserves all 12+ radio stations
        page.select_category("radio")
        app.processEvents()
        assert page.spec_filter_bar.isHidden()
        assert not page.radio_quick_bar.isHidden()
        assert page.album_model.rowCount() >= 12

        # Switching back to latest restores spec filter bar & resets filter to 'all'
        page.select_category("latest")
        app.processEvents()
        assert not page.spec_filter_bar.isHidden()
        assert page.active_spec_filter() == "all"
        assert page._spec_filter_buttons["all"].isChecked()
    finally:
        _cleanup_page(page, app)


# ---------------------------------------------------------------------------
# 3. play_in_hifi_engine_requested Signal Payload & Existing Callback Parity
# ---------------------------------------------------------------------------

def test_play_in_hifi_engine_requested_emitted_for_cue_virtual_track(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    legacy_events: list[dict] = []
    hifi_events: list[dict] = []
    page.play_stream_requested.connect(legacy_events.append)
    page.play_in_hifi_engine_requested.connect(hifi_events.append)
    try:
        cue_dir = tmp_path / "cue_hifi"
        cue_dir.mkdir()
        flac_p = cue_dir / "master.flac"
        flac_p.write_bytes(_build_flac_header(sample_rate=96000, bits_per_sample=24, total_samples=96000 * 360))
        cue_p = cue_dir / "master.cue"
        cue_p.write_text(
            'PERFORMER "蔡琴"\n'
            'TITLE "渡口 24bit 母带"\n'
            'FILE "master.flac" WAVE\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "渡口"\n'
            '    INDEX 01 00:00:00\n'
            '  TRACK 02 AUDIO\n'
            '    TITLE "被遗忘的时光"\n'
            '    INDEX 01 03:00:00\n',
            encoding="utf-8",
        )
        page.open_local_cue(cue_p)
        app.processEvents()

        # Click Track 2 row -> BOTH legacy play_stream_requested AND play_in_hifi_engine_requested fire!
        page.detail_view._track_rows[1].clicked.emit(1)
        app.processEvents()

        assert len(legacy_events) == 1
        assert len(hifi_events) == 1

        hp = hifi_events[-1]
        assert REQUIRED_HIFI_KEYS.issubset(hp.keys())
        assert hp["title"] == "被遗忘的时光"
        assert hp["artist"] == "蔡琴"
        assert hp["album"] == "渡口 24bit 母带"
        assert hp["url"]
        assert "24bit" in hp["spec_badge"] and "96kHz" in hp["spec_badge"]
        assert hp["sample_rate"] == 96_000
        assert hp["bit_depth"] == 24
        assert hp["is_dsd"] is False
        assert hp["start_ms"] == 180_000
        assert hp["end_ms"] == 360_000
        # Existing callback keeps exact cue fields intact
        assert legacy_events[-1]["cue_start_ms"] == 180_000
        assert legacy_events[-1]["cue_end_ms"] == 360_000
    finally:
        _cleanup_page(page, app)


def test_play_in_hifi_engine_requested_emitted_for_dsd_stream_and_button(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    legacy_events: list[dict] = []
    hifi_events: list[dict] = []
    page.play_stream_requested.connect(legacy_events.append)
    page.play_in_hifi_engine_requested.connect(hifi_events.append)
    try:
        dsd_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="dsd-1008",
            title="Hotel California (SACD-DSD128 Remaster)",
            artist="Eagles",
            cover_url="https://example.invalid/eagles.webp",
            source_url="https://hires.cnhifi.net/show/?id=1008",
            spec_badge="DSD128",
            release_info="Elektra / MoFi · 1bit/5.6MHz DSD",
            tracks=(HiResTrack(index=1, title="Hotel California", duration_sec=391, spec="DSD128"),),
        )
        page.open_album(dsd_detail)
        app.processEvents()

        page._handle_stream_resolved(
            dsd_detail,
            0,
            {
                "mode": "direct_lossless",
                "stream_url": "http://127.0.0.1:45678/stream/hotel.dsf",
                "platform": "baidu",
                "codec": "dsd",
                "sample_rate": 5_644_800,
                "bit_depth": 1,
                "track": {"title": "Hotel California"},
            },
        )
        app.processEvents()

        assert len(legacy_events) == 1
        assert len(hifi_events) == 1
        hp = hifi_events[-1]
        assert REQUIRED_HIFI_KEYS.issubset(hp.keys())
        assert hp["url"] == "http://127.0.0.1:45678/stream/hotel.dsf"
        assert hp["title"] == "Hotel California"
        assert hp["artist"] == "Eagles"
        assert hp["album"] == "Hotel California (SACD-DSD128 Remaster)"
        assert hp["cover_url"] == "https://example.invalid/eagles.webp"
        assert "DSD128" in hp["spec_badge"]
        assert hp["sample_rate"] == 5_644_800
        assert hp["bit_depth"] == 1
        assert hp["is_dsd"] is True
        assert hp["start_ms"] == 0
        assert hp["end_ms"] == 0

        # Also test direct trigger_hifi_engine_playback with explicit URL on detail
        legacy_events.clear()
        hifi_events.clear()
        page.trigger_hifi_engine_playback(dsd_detail, 0, url="http://127.0.0.1:45678/direct.dsf")
        app.processEvents()
        assert len(legacy_events) == 1
        assert len(hifi_events) == 1
        assert hifi_events[-1]["is_dsd"] is True
        assert hifi_events[-1]["sample_rate"] == 5_644_800
        assert hifi_events[-1]["bit_depth"] == 1
    finally:
        _cleanup_page(page, app)


def test_play_in_hifi_engine_requested_for_radio_and_dict_handoff(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    legacy_events: list[dict] = []
    hifi_events: list[dict] = []
    page.play_stream_requested.connect(legacy_events.append)
    page.play_in_hifi_engine_requested.connect(hifi_events.append)
    try:
        page.play_audiophile_radio("rp_main_flac")
        app.processEvents()
        assert len(legacy_events) == 1
        assert len(hifi_events) == 1
        rp = hifi_events[-1]
        assert REQUIRED_HIFI_KEYS.issubset(rp.keys())
        assert rp["url"] == "https://stream.radioparadise.com/flacm"
        assert rp["sample_rate"] == 44_100
        assert rp["bit_depth"] == 16
        assert rp["is_dsd"] is False
        assert rp["start_ms"] == 0 and rp["end_ms"] == 0

        # Direct track dict handoff
        legacy_events.clear()
        hifi_events.clear()
        page.trigger_hifi_engine_playback(
            {
                "url": "file:///music/symphony.flac",
                "title": "Adagio",
                "artist": "Karajan",
                "album": "Mahler No.5",
                "cover_url": "https://example.invalid/mahler.jpg",
                "spec_badge": "FLAC 24bit/192kHz",
                "start_ms": 12_000,
                "end_ms": 240_000,
            }
        )
        app.processEvents()
        assert len(legacy_events) == 1
        assert len(hifi_events) == 1
        dp = hifi_events[-1]
        assert REQUIRED_HIFI_KEYS.issubset(dp.keys())
        assert dp["url"] == "file:///music/symphony.flac"
        assert dp["sample_rate"] == 192_000
        assert dp["bit_depth"] == 24
        assert dp["is_dsd"] is False
        assert dp["start_ms"] == 12_000
        assert dp["end_ms"] == 240_000
    finally:
        _cleanup_page(page, app)


def test_play_in_hifi_engine_audition_preview_does_not_claim_dsd(tmp_path: Path, monkeypatch):
    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    hifi_events: list[dict] = []
    page.play_in_hifi_engine_requested.connect(hifi_events.append)
    try:
        dsd_with_preview = HiResAlbumDetail(
            site_id="cnhires",
            item_id="dsd-aud-1",
            title="Kind of Blue DSD64",
            artist="Miles Davis",
            spec_badge="DSD64",
            audition_url="https://cdn.example.invalid/preview.mp3",
        )
        page._on_detail_audition(dsd_with_preview)
        app.processEvents()
        assert len(hifi_events) == 1
        ap = hifi_events[-1]
        assert ap["url"] == "https://cdn.example.invalid/preview.mp3"
        assert ap["is_dsd"] is False
        assert ap["bit_depth"] == 16
        assert ap["sample_rate"] == 44_100
    finally:
        _cleanup_page(page, app)


# ---------------------------------------------------------------------------
# 4. 4-Theme WCAG >= 4.5:1 Contrast, 940x620 Clean Layout & Offscreen Screenshots
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("theme_name", ["obsidian", "midnight", "alabaster", "paper"])
def test_cnhifi_m10_4theme_wcag_contrast_940x620_and_screenshots(tmp_path: Path, monkeypatch, theme_name: str):
    from PySide6.QtGui import QColor, QImage
    from cozone.gui.studio.theme import studio_theme

    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    prev_theme = studio_theme.name
    try:
        studio_theme.apply(theme_name, app=app)
        page.resize(940, 620)
        page.show()
        app.processEvents()

        # Verify spec filter bar text & pills pass WCAG >= 4.5:1 across all 4 themes
        sf_bg = QColor(studio_theme.token("card"))
        sf_fg = PC._ensure_wcag_fg(QColor(studio_theme.token("text")), sf_bg, min_ratio=4.5)
        sf_muted = PC._ensure_wcag_fg(QColor(studio_theme.token("muted")), sf_bg, min_ratio=4.5)
        assert PC._wcag_contrast_ratio(sf_fg, sf_bg) >= 4.5
        assert PC._wcag_contrast_ratio(sf_muted, sf_bg) >= 4.5

        # Active pill primary button contrast >= 4.5:1
        pri_bg = QColor(studio_theme.token("text"))
        pri_fg = QColor(studio_theme.token("bg") if studio_theme.is_dark else studio_theme.token("card"))
        assert PC._wcag_contrast_ratio(pri_fg, pri_bg) >= 4.5

        # Every spec filter pill and count label must fit inside 940x620 with zero clipping
        for widget in (
            page.spec_filter_caption,
            *page._spec_filter_buttons.values(),
            page.spec_filter_count_lbl,
        ):
            tl = widget.mapTo(page, widget.rect().topLeft())
            assert tl.x() >= 0, f"{widget.objectName()} negative x in {theme_name}"
            assert tl.x() + widget.width() <= 942, f"{widget.objectName()} clipped at 940px in {theme_name}"

        img = QImage(940, 620, QImage.Format_ARGB32)
        img.fill(QColor(studio_theme.token("bg")))
        page.render(img)

        # Verify surface luminance polarity
        lum_sum = 0.0
        samples = 0
        for y in range(250, 560, 20):
            for x in range(40, 900, 40):
                px = img.pixelColor(x, y)
                lum_sum += 0.2126 * px.red() + 0.7152 * px.green() + 0.0722 * px.blue()
                samples += 1
        avg_lum = lum_sum / max(1, samples)
        if theme_name in ("alabaster", "paper"):
            assert avg_lum > 170.0, f"{theme_name} rendered too dark ({avg_lum:.1f})"
        else:
            assert avg_lum < 90.0, f"{theme_name} rendered too bright ({avg_lum:.1f})"

        # Save offscreen screenshots for obsidian and alabaster
        if theme_name in ("obsidian", "alabaster"):
            out_dirs = [Path(r"D:\cozone-build\verify-116\screens")]
            extra_dir = os.environ.get("COZONE_M10_EXTRA_SCREEN_DIR", "").strip()
            if extra_dir:
                out_dirs.append(Path(extra_dir))
            for out_dir in out_dirs:
                if out_dir.parent.exists():
                    out_dir.mkdir(parents=True, exist_ok=True)
                    out_png = out_dir / f"M10_cnhifi_{theme_name}.png"
                    assert img.save(str(out_png), "PNG")
                    assert out_png.is_file() and out_png.stat().st_size > 4096

        # Detail view action bar with HiFi engine button must also stay unclipped at 940px
        page.open_album(page._showcase[0])
        app.processEvents()
        for w in (page.album_spec_pill, page.hifi_engine_btn, page.play_album_btn):
            tl = w.mapTo(page, w.rect().topLeft())
            assert tl.x() >= 0
            assert tl.x() + w.width() <= 942, f"{w.objectName()} clipped at 940px in {theme_name}"
    finally:
        _cleanup_page(page, app)
        studio_theme.apply(prev_theme, app=app)
        app.processEvents()
    from PySide6.QtWidgets import QApplication

    lingering = [
        w for w in QApplication.topLevelWidgets() if isinstance(w, PC.CnHifiStandalonePage) and w.isVisible()
    ]
    assert not lingering, f"Visible CnHifiStandalonePage windows lingered after teardown: {lingering}"


# ---------------------------------------------------------------------------
# 5. Strict Static Hygiene: Zero #hex, Zero Ctrl+F, Tooltips <= 20, UTF-8 LF
# ---------------------------------------------------------------------------

def test_page_cnhifi_strict_guards_zero_hex_ctrl_f_tooltips_and_utf8_lf():
    from tools import privacy_gate

    page_path = Path(PC.__file__).resolve()
    prov_path = Path(CMP.__file__).resolve()
    needles = privacy_gate.words()

    for fp in (page_path, prov_path, Path(__file__).resolve()):
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF line endings in {fp.name}"
        raw.decode("utf-8")
        if needles:
            assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {fp.name}"

    src = page_path.read_text(encoding="utf-8")
    assert "Ctrl+F" not in src, "Literal 'Ctrl+F' forbidden in page_cnhifi.py"

    tree = ast.parse(src)
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    hex_hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if hex_re.search(node.value):
                hex_hits.append(f"line {node.lineno}: {node.value!r}")
    assert not hex_hits, f"Hardcoded #hex literal found in page_cnhifi.py: {hex_hits}"

    # Verify every setToolTip(...) call AND _SPEC_FILTER_TOOLTIPS entries are <= 20 non-whitespace chars
    for key, tip in PC._SPEC_FILTER_TOOLTIPS.items():
        n = len(re.sub(r"\s+", "", tip))
        assert n <= 20, f"_SPEC_FILTER_TOOLTIPS[{key!r}] exceeds 20 chars ({n}): {tip!r}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip" and node.args:
            arg = node.args[-1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                n = len(re.sub(r"\s+", "", arg.value))
                assert n <= 20, f"setToolTip > 20 chars at line {node.lineno}: {arg.value!r} ({n})"
