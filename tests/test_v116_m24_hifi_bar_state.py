"""v1.1.6 M24 tests: Bottom player bar HiFi signal-purity pill & atomic HiFi session prefs."""
from __future__ import annotations

import ast
import json
import logging
import os
from pathlib import Path
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from cozone.core import durable as durable_mod
from cozone.core import music_playback as mp
from cozone.core.music_playback import (
    HIFI_DSP_PRESET_IDS,
    HIFI_HD490_PAD_MODES,
    HIFI_PEQ_BAND_COUNT,
    HIFI_PREFS_FILENAME,
    HIFI_PREFS_SCHEMA_VERSION,
    HIFI_QUALITY_PREFERENCES,
    HIFI_TRANSPORT_MODES,
    HiFiAudioPrefs,
    PlaybackError,
    hifi_audio_prefs_path,
    load_hifi_audio_prefs,
    save_hifi_audio_prefs,
    to_anonymized_backup_dict,
)
from cozone.gui.studio.music_hifi_bar_widget import (
    DEFAULT_HIFI_PILL_TOOLTIP,
    IDLE_HIFI_PILL_TEXT,
    STANDBY_HIFI_PILL_TEXT,
    HiFiStatusBarPill,
    format_hifi_pill_state,
    format_rate_depth,
)
from cozone.gui.studio.theme import (
    STUDIO_THEMES,
    resolved_tokens,
    studio_theme,
    wcag_contrast_ratio,
)
from cozone.gui.studio.widgets import StudioCard

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app() -> QApplication:
    inst = QApplication.instance()
    if inst is None:
        inst = QApplication([])
    studio_theme.bootstrap(inst, "obsidian")
    return inst


def _cleanup_widget(widget: QWidget) -> None:
    widget.close()
    widget.deleteLater()
    QApplication.processEvents()


def test_hifi_prefs_defaults_and_backward_compat_exports() -> None:
    expected_legacy = {
        "LEVEL_NAMES",
        "LEVEL_ORDERS",
        "MODES",
        "PLAYABLE_FORMATS",
        "PREFERENCES",
        "PlaybackError",
        "QING_SOURCES",
        "level_label",
        "next_index",
        "option_from_url",
        "option_level",
        "order_for",
        "pick_stream_option",
        "previous_index",
        "resolve_download_option",
        "streamable",
    }
    assert expected_legacy.issubset(set(mp.__all__))
    assert issubclass(PlaybackError, ValueError)

    prefs = HiFiAudioPrefs()
    assert prefs.transport_mode == "wasapi_exclusive"
    assert prefs.preferred_device_id == ""
    assert prefs.dop_enabled is True
    assert prefs.unity_volume_0db is False
    assert prefs.gapless_enabled is True
    assert prefs.dsp_preset_id == "bit_perfect_bypass"
    assert prefs.hd490_pad_mode == "producing"
    assert prefs.crossfeed_enabled is False
    assert prefs.crossfeed_strength == 0.25
    assert prefs.replaygain_enabled is False
    assert prefs.custom_peq_gains == (0.0,) * 10
    assert prefs.preferred_quality == "hires"
    assert prefs.is_bit_perfect_configured() is True


def test_hifi_prefs_atomic_roundtrip_and_default_app_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mp, "app_dir", lambda: tmp_path)
    atomic_calls: list[Path] = []
    real_atomic = durable_mod.atomic_write_json

    def _spy_atomic(path, data, **kwargs):
        atomic_calls.append(Path(path))
        return real_atomic(path, data, **kwargs)

    monkeypatch.setattr(durable_mod, "atomic_write_json", _spy_atomic)

    custom = HiFiAudioPrefs(
        transport_mode="wasapi_shared_hifi",
        preferred_device_id="{0.0.0.00000000}.{demo-dac-01}",
        dop_enabled=False,
        unity_volume_0db=True,
        gapless_enabled=False,
        dsp_preset_id="hd490_ta22_tube_synergy",
        hd490_pad_mode="mixing",
        crossfeed_enabled=True,
        crossfeed_strength=0.38,
        replaygain_enabled=True,
        custom_peq_gains=(2.0, -1.5, 0.5, 0.0, 1.2, -0.8, 0.4, -1.0, 0.7, 1.1),
        preferred_quality="lossless",
    )

    saved_path = save_hifi_audio_prefs(custom)
    expected_path = tmp_path / HIFI_PREFS_FILENAME
    assert saved_path == expected_path
    assert hifi_audio_prefs_path() == expected_path
    assert atomic_calls == [expected_path]
    assert not list(tmp_path.glob("*.tmp"))

    loaded = load_hifi_audio_prefs()
    assert loaded == custom
    assert loaded.is_bit_perfect_configured() is False

    raw = json.loads(expected_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == HIFI_PREFS_SCHEMA_VERSION
    assert raw["custom_peq_gains"] == list(custom.custom_peq_gains)


def test_hifi_prefs_corrupt_json_and_invalid_schema_fallback(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    assert load_hifi_audio_prefs(missing) == HiFiAudioPrefs()

    truncated = tmp_path / "truncated.json"
    truncated.write_text('{"transport_mode": "wasapi_exclusive",', encoding="utf-8")
    assert load_hifi_audio_prefs(truncated) == HiFiAudioPrefs()

    zero_filled = tmp_path / "zero.json"
    zero_filled.write_bytes(b"\x00" * 64)
    assert load_hifi_audio_prefs(zero_filled) == HiFiAudioPrefs()

    wrong_root = tmp_path / "array.json"
    wrong_root.write_text("[1, 2, 3]", encoding="utf-8")
    assert load_hifi_audio_prefs(wrong_root) == HiFiAudioPrefs()

    bad_schema = tmp_path / "future_schema.json"
    bad_schema.write_text(
        json.dumps({"schema_version": 999, "transport_mode": "qt_multimedia"}),
        encoding="utf-8",
    )
    assert load_hifi_audio_prefs(bad_schema) == HiFiAudioPrefs()

    bool_schema = tmp_path / "bool_schema.json"
    bool_schema.write_text(
        json.dumps({"schema_version": True, "transport_mode": "qt_multimedia"}),
        encoding="utf-8",
    )
    assert load_hifi_audio_prefs(bool_schema) == HiFiAudioPrefs()

    mixed_corrupt = tmp_path / "mixed.json"
    mixed_corrupt.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "transport_mode": "totally_invalid",
                "preferred_device_id": 12345,
                "dop_enabled": "yes",
                "unity_volume_0db": True,
                "gapless_enabled": None,
                "dsp_preset_id": "../evil",
                "hd490_pad_mode": "unknown_pad",
                "crossfeed_enabled": 1,
                "crossfeed_strength": 9.5,
                "replaygain_enabled": True,
                "custom_peq_gains": [1.0, 2.0],
                "preferred_quality": "super_ultra",
            }
        ),
        encoding="utf-8",
    )
    recovered = load_hifi_audio_prefs(mixed_corrupt)
    assert recovered.transport_mode == "wasapi_exclusive"
    assert recovered.preferred_device_id == ""
    assert recovered.dop_enabled is True
    assert recovered.unity_volume_0db is True
    assert recovered.gapless_enabled is True
    assert recovered.dsp_preset_id == "bit_perfect_bypass"
    assert recovered.hd490_pad_mode == "producing"
    assert recovered.crossfeed_enabled is False
    assert recovered.crossfeed_strength == 1.0
    assert recovered.replaygain_enabled is True
    assert recovered.custom_peq_gains == (0.0,) * HIFI_PEQ_BAND_COUNT
    assert recovered.preferred_quality == "hires"


def test_hifi_prefs_to_anonymized_backup_dict_strips_device_ids_and_names() -> None:
    secret_id = "{0.0.0.00000000}.{2- xDuoo USB Audio-SECRET}"
    prefs = HiFiAudioPrefs(
        transport_mode="wasapi_exclusive",
        preferred_device_id=secret_id,
        dop_enabled=True,
        unity_volume_0db=True,
        gapless_enabled=True,
        dsp_preset_id="hd490_producing_ref",
        hd490_pad_mode="producing",
        crossfeed_enabled=True,
        crossfeed_strength=0.22,
        replaygain_enabled=False,
        custom_peq_gains=(1.0, 0.0, -1.0, 0.0, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0),
        preferred_quality="hires",
    )

    backup = prefs.to_anonymized_backup_dict()
    assert "preferred_device_id" not in backup
    serialized = json.dumps(backup, ensure_ascii=False)
    assert "xDuoo" not in serialized
    assert secret_id not in serialized
    assert backup["dsp_preset_id"] == "hd490_producing_ref"
    assert backup["unity_volume_0db"] is True
    assert backup["crossfeed_strength"] == 0.22
    assert backup["custom_peq_gains"] == list(prefs.custom_peq_gains)

    # Module-level helper also scrubs raw dicts containing extra hardware display-name fields
    raw_with_names = dict(prefs.to_dict())
    raw_with_names["device_name"] = "2- xDuoo USB Audio"
    raw_with_names["display_name"] = "Sennheiser HD 490 PRO"
    raw_with_names["device_label"] = "xDuoo TA-22"
    scrubbed = to_anonymized_backup_dict(raw_with_names)
    scrubbed_json = json.dumps(scrubbed, ensure_ascii=False)
    for forbidden in ("preferred_device_id", "device_name", "display_name", "device_label", "xDuoo", "TA-22"):
        assert forbidden not in scrubbed_json

    restored = HiFiAudioPrefs.from_dict(scrubbed)
    assert restored.preferred_device_id == ""
    assert restored.dsp_preset_id == "hd490_producing_ref"
    assert restored.unity_volume_0db is True
    assert restored.custom_peq_gains == prefs.custom_peq_gains


def test_hifi_prefs_never_logs_raw_device_names(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    target = tmp_path / HIFI_PREFS_FILENAME
    prefs = HiFiAudioPrefs(preferred_device_id="USB\\VID_20B1\\2- xDuoo USB Audio")
    with caplog.at_level(logging.DEBUG):
        save_hifi_audio_prefs(prefs, target)
        loaded = load_hifi_audio_prefs(target)
        _ = loaded.to_anonymized_backup_dict()
        _ = to_anonymized_backup_dict({"preferred_device_id": "2- xDuoo USB Audio"})

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "xDuoo" not in joined_logs
    assert "VID_20B1" not in joined_logs


def test_hifi_prefs_peq_clamping_and_enum_validation() -> None:
    prefs = HiFiAudioPrefs(
        transport_mode="WASAPI_EXCLUSIVE",
        preferred_device_id="  dev-id\x00\r\n  ",
        dsp_preset_id="CUSTOM_PEQ",
        hd490_pad_mode="MIXING",
        crossfeed_strength=-2.0,
        custom_peq_gains=(30.0, -25.0, float("nan"), float("inf"), True, 1.5, -2.5, 0.0, 12.0, -12.0),  # type: ignore[arg-type]
        preferred_quality="HIRES",
    )
    assert prefs.transport_mode in HIFI_TRANSPORT_MODES
    assert prefs.preferred_device_id == "dev-id"
    assert prefs.dsp_preset_id in HIFI_DSP_PRESET_IDS
    assert prefs.hd490_pad_mode in HIFI_HD490_PAD_MODES
    assert prefs.preferred_quality in HIFI_QUALITY_PREFERENCES
    assert prefs.crossfeed_strength == 0.0
    assert prefs.custom_peq_gains == (15.0, -15.0, 0.0, 0.0, 0.0, 1.5, -2.5, 0.0, 12.0, -12.0)


def test_format_rate_depth_variants() -> None:
    assert format_rate_depth(96000, 24) == "96k/24b"
    assert format_rate_depth(48000, 24) == "48k/24b"
    assert format_rate_depth(44100, 16) == "44.1k/16b"
    assert format_rate_depth(88200, 24) == "88.2k/24b"
    assert format_rate_depth(176400, 24) == "176.4k/24b"
    assert format_rate_depth(192000, 32) == "192k/32b"
    assert format_rate_depth(384000, 32) == "384k/32b"
    assert format_rate_depth(2822400, 1) == "2.8M/1b"
    assert format_rate_depth(96000, 0) == "96k"
    assert format_rate_depth(0, 24) == "24b"
    assert format_rate_depth(0, 0) == ""


def test_pill_state_formatting_bit_perfect_dop_shared_dsp_idle(app: QApplication) -> None:
    pill = HiFiStatusBarPill()
    try:
        # Initial idle state
        assert pill.signal_kind == "idle"
        assert pill.text() == IDLE_HIFI_PILL_TEXT == "HiFi 控制台"

        # Bit-Perfect active
        pill.set_signal_state("wasapi_exclusive", True, sample_rate=96000, bit_depth=24)
        assert pill.signal_kind == "bit_perfect"
        assert pill.text() == "● Bit-Perfect · 96k/24b"

        # Bit-Perfect with explicit bypass label still shows Bit-Perfect
        pill.set_signal_state(
            "wasapi_exclusive",
            True,
            sample_rate=192000,
            bit_depth=24,
            dsp_preset_label="bit_perfect_bypass",
        )
        assert pill.signal_kind == "bit_perfect"
        assert pill.text() == "● Bit-Perfect · 192k/24b"

        # DoP DSD64 / DSD128
        pill.set_signal_state("wasapi_exclusive", True, sample_rate=176400, bit_depth=24, dsd_label="DSD64")
        assert pill.signal_kind == "dop"
        assert pill.text() == "● DoP · DSD64"

        pill.set_signal_state("wasapi_exclusive", True, sample_rate=352800, bit_depth=24, dsd_label="dsd128")
        assert pill.signal_kind == "dop"
        assert pill.text() == "● DoP · DSD128"

        # Shared Hi-Res
        pill.set_signal_state("wasapi_shared_hifi", False, sample_rate=48000, bit_depth=24)
        assert pill.signal_kind == "shared_hires"
        assert pill.text() == "● Hi-Res · 48k/24b"

        # Standard CD PCM
        pill.set_signal_state("qt_multimedia", False, sample_rate=44100, bit_depth=16)
        assert pill.signal_kind == "pcm"
        assert pill.text() == "● PCM · 44.1k/16b"

        # DSP Active
        pill.set_signal_state(
            "wasapi_exclusive",
            False,
            sample_rate=96000,
            bit_depth=24,
            dsp_preset_label="天鹅绒校准",
        )
        assert pill.signal_kind == "dsp"
        assert pill.text() == "● DSP · 天鹅绒校准 · 96k/24b"

        # Long DSP preset label gets clean ellipsis truncation
        kind_long, txt_long = format_hifi_pill_state(
            "wasapi_exclusive",
            False,
            96000,
            24,
            dsp_preset_label="开放式监听天鹅绒耳罩声学校准参考曲线",
        )
        assert kind_long == "dsp"
        assert txt_long.startswith("● DSP · ") and "…" in txt_long and txt_long.endswith("· 96k/24b")

        # Back to Idle
        pill.set_signal_state("idle", False)
        assert pill.signal_kind == "idle"
        assert pill.text() == "HiFi 控制台"
    finally:
        _cleanup_widget(pill)


def test_pill_set_standby_state_and_update_telemetry_clear_stale_bit_perfect(app: QApplication) -> None:
    """Stopping playback, resolving a track, or hitting a playback error immediately clears Bit-Perfect."""
    pill = HiFiStatusBarPill()
    try:
        # 1) Active Bit-Perfect · 44.1k/16b badge
        pill.update_telemetry(
            {
                "transport_mode": "wasapi_exclusive",
                "bit_perfect": True,
                "sample_rate": 44100,
                "bit_depth": 16,
                "active": True,
                "playing": True,
            }
        )
        assert pill.signal_kind == "bit_perfect"
        assert pill.text() == "● Bit-Perfect · 44.1k/16b"
        assert pill.signal_state["bit_perfect"] is True

        # 2) Direct set_standby_state default -> immediately clears Bit-Perfect & sample rate
        pill.set_standby_state()
        assert pill.signal_kind == "standby"
        assert pill.text() == STANDBY_HIFI_PILL_TEXT == "HiFi 待机"
        assert "Bit-Perfect" not in pill.text()
        assert "44.1k" not in pill.text()
        assert pill.signal_state["bit_perfect"] is False
        assert pill.signal_state["sample_rate"] == 0
        assert pill.signal_state["active"] is False

        # 3) Resolving new track state
        pill.set_signal_state("wasapi_exclusive", True, sample_rate=44100, bit_depth=16)
        assert pill.signal_kind == "bit_perfect"
        pill.set_standby_state("音源解析中")
        assert pill.signal_kind == "standby"
        assert pill.text() == "音源解析中"
        assert "Bit-Perfect" not in pill.text()

        # 4) Playback error state -> immediately clears Bit-Perfect and enters calm error tone
        pill.set_signal_state("wasapi_exclusive", True, sample_rate=44100, bit_depth=16)
        pill.set_standby_state("待重试", error=True)
        assert pill.signal_kind == "error"
        assert pill.text() == "待重试"
        assert "Bit-Perfect" not in pill.text()
        assert pill.signal_state["error"] is True
        assert pill.signal_state["bit_perfect"] is False

        # 5) update_telemetry with active=False clears stale Bit-Perfect even if stale rate passed
        pill.set_signal_state("wasapi_exclusive", True, sample_rate=44100, bit_depth=16)
        pill.update_telemetry(
            mode="wasapi_exclusive",
            bit_perfect=True,
            sample_rate=44100,
            bit_depth=16,
            active=False,
        )
        assert pill.signal_kind == "standby"
        assert pill.text() == "HiFi 待机"
        assert "Bit-Perfect" not in pill.text()

        # 6) update_telemetry with playing=False (dict) clears stale Bit-Perfect
        pill.set_signal_state("wasapi_exclusive", True, sample_rate=96000, bit_depth=24)
        pill.update_telemetry(
            {
                "mode": "wasapi_exclusive",
                "bit_perfect": True,
                "sample_rate": 96000,
                "bit_depth": 24,
                "playing": False,
                "standby_text": "音源解析中",
            }
        )
        assert pill.signal_kind == "standby"
        assert pill.text() == "音源解析中"
        assert pill.signal_state["bit_perfect"] is False

        # 7) update_telemetry with bit_perfect=False and no active stream clears stale Bit-Perfect
        pill.set_signal_state("wasapi_exclusive", True, sample_rate=44100, bit_depth=16)
        pill.update_telemetry(bit_perfect=False)
        assert pill.signal_kind == "standby"
        assert pill.text() == "HiFi 待机"
        assert "Bit-Perfect" not in pill.text()

        # 8) update_telemetry with bit_perfect=False + live shared Hi-Res stream transitions cleanly
        pill.update_telemetry(
            mode="wasapi_shared_hifi",
            bit_perfect=False,
            sample_rate=48000,
            bit_depth=24,
            active=True,
        )
        assert pill.signal_kind == "shared_hires"
        assert pill.text() == "● Hi-Res · 48k/24b"

        # 9) update_telemetry with error=True enters retry state
        pill.update_telemetry({"error": True, "text": "待重试"})
        assert pill.signal_kind == "error"
        assert pill.text() == "待重试"
    finally:
        _cleanup_widget(pill)


def test_pill_click_emits_signals(app: QApplication) -> None:
    pill = HiFiStatusBarPill()
    clicks: list[str] = []
    pill.clicked.connect(lambda: clicks.append("clicked"))
    pill.console_requested.connect(lambda: clicks.append("console"))
    try:
        pill.click()
        assert len(clicks) == 2
        assert set(clicks) == {"clicked", "console"}
    finally:
        _cleanup_widget(pill)


def test_pill_four_themes_wcag_contrast_all_states(app: QApplication) -> None:
    states = (
        ("idle", False, 0, 0, "", ""),
        ("wasapi_exclusive", True, 96000, 24, "", ""),
        ("wasapi_exclusive", True, 176400, 24, "DSD64", ""),
        ("wasapi_shared_hifi", False, 48000, 24, "", ""),
        ("wasapi_exclusive", False, 96000, 24, "", "天鹅绒校准"),
        ("qt_multimedia", False, 44100, 16, "", ""),
    )
    pill = HiFiStatusBarPill()
    try:
        for theme_key in STUDIO_THEMES:
            pill.apply_theme(theme_key)
            for mode, bp, sr, bd, dsd, dsp in states:
                pill.set_signal_state(mode, bp, sr, bd, dsd_label=dsd, dsp_preset_label=dsp)
                colors = pill.resolved_colors()
                assert colors["theme"] == theme_key
                bg = colors["bg"]
                fg = colors["fg"]
                dot = colors["dot"]
                hover_bg = colors["hover_bg"]
                pressed_bg = colors["pressed_bg"]

                assert wcag_contrast_ratio(fg, bg) >= 4.5, (theme_key, pill.signal_kind, fg, bg)
                assert wcag_contrast_ratio(fg, hover_bg) >= 4.5, (theme_key, pill.signal_kind, fg, hover_bg)
                assert wcag_contrast_ratio(fg, pressed_bg) >= 4.5, (theme_key, pill.signal_kind, fg, pressed_bg)
                assert wcag_contrast_ratio(dot, bg) >= 4.5, (theme_key, pill.signal_kind, dot, bg)

            # Verify calm standby & error states also pass WCAG >= 4.5:1 across all 4 themes
            for standby_txt, is_err in (("HiFi 待机", False), ("音源解析中", False), ("待重试", True)):
                pill.set_standby_state(standby_txt, error=is_err)
                colors = pill.resolved_colors()
                assert wcag_contrast_ratio(colors["fg"], colors["bg"]) >= 4.5, (theme_key, pill.signal_kind)
                assert wcag_contrast_ratio(colors["fg"], colors["hover_bg"]) >= 4.5, (theme_key, pill.signal_kind)
                assert wcag_contrast_ratio(colors["fg"], colors["pressed_bg"]) >= 4.5, (theme_key, pill.signal_kind)
                assert wcag_contrast_ratio(colors["dot"], colors["bg"]) >= 4.5, (theme_key, pill.signal_kind)
    finally:
        studio_theme.apply("obsidian", app=app)
        _cleanup_widget(pill)


def test_pill_theme_changed_auto_binding_and_override(app: QApplication) -> None:
    studio_theme.apply("obsidian", app=app)
    pill = HiFiStatusBarPill()
    try:
        pill.set_signal_state("wasapi_exclusive", True, 96000, 24)
        studio_theme.apply("alabaster", app=app)
        QApplication.processEvents()
        assert pill.resolved_colors()["theme"] == "alabaster"

        pill.apply_theme("obsidian")
        assert pill.resolved_colors()["theme"] == "obsidian"
        # Updating signal state keeps explicit override until global theme changes
        pill.set_signal_state("wasapi_exclusive", True, 176400, 24, dsd_label="DSD64")
        assert pill.resolved_colors()["theme"] == "obsidian"

        # Global theme change (including legacy alias "midnight" -> "obsidian") clears override & rebinds
        studio_theme.apply("midnight", app=app)
        QApplication.processEvents()
        assert pill.resolved_colors()["theme"] == "obsidian"

        studio_theme.apply("alabaster", app=app)
        QApplication.processEvents()
        assert pill.resolved_colors()["theme"] == "alabaster"
    finally:
        studio_theme.apply("obsidian", app=app)
        _cleanup_widget(pill)


@pytest.mark.parametrize("dpi_label,point_size", [("100%", 9.5), ("150%", 14.5), ("200%", 19.5)])
def test_pill_high_dpi_zero_vertical_clip(
    app: QApplication,
    dpi_label: str,
    point_size: float,
) -> None:
    pill = HiFiStatusBarPill()
    try:
        font = QFont(app.font())
        font.setPointSizeF(point_size)
        font.setWeight(QFont.Weight.DemiBold)
        pill.setFont(font)

        for args in (
            ("idle", False, 0, 0, "", ""),
            ("wasapi_exclusive", True, 96000, 24, "", ""),
            ("wasapi_exclusive", True, 176400, 24, "DSD64", ""),
            ("wasapi_shared_hifi", False, 48000, 24, "", ""),
            ("wasapi_exclusive", False, 96000, 24, "", "天鹅绒校准"),
        ):
            pill.set_signal_state(*args)
            pill.resize(pill.sizeHint())
            pill.show()
            QApplication.processEvents()

            fm = QFontMetrics(pill.font())
            req_h = fm.height() + 10
            checks = pill.verify_no_clip()
            assert all(checks.values()), f"DPI {dpi_label} clip failure: {checks}"
            assert pill.minimumHeight() >= req_h
            assert pill.height() >= req_h
            assert pill.sizeHint().height() >= req_h

        for txt, err in (("HiFi 待机", False), ("音源解析中", False), ("待重试", True)):
            pill.set_standby_state(txt, error=err)
            pill.resize(pill.sizeHint())
            pill.show()
            QApplication.processEvents()
            assert all(pill.verify_no_clip().values()), f"DPI {dpi_label} standby clip failure: {txt}"
    finally:
        _cleanup_widget(pill)


def test_pill_narrow_940px_bottom_bar_zero_clip_and_no_overflow(app: QApplication) -> None:
    studio_theme.apply("obsidian", app=app)
    host = QFrame()
    host.setFixedSize(940, 84)
    row = QHBoxLayout(host)
    row.setContentsMargins(12, 8, 12, 8)
    row.setSpacing(6)

    cover = QLabel("♪", host)
    cover.setFixedSize(46, 46)
    title = QLabel("火花 · LAWA", host)
    title.setMinimumWidth(90)
    play_btn = QPushButton("▶", host)
    play_btn.setFixedSize(40, 40)
    lyric = QLabel("实时同步歌词", host)
    lyric.setMinimumWidth(120)

    pill = HiFiStatusBarPill(host)
    pill.set_compact(True)
    pill.set_signal_state("wasapi_exclusive", True, sample_rate=96000, bit_depth=24)

    quality = QComboBox(host)
    quality.addItems(["Hi-Res 母带", "无损 FLAC"])
    quality.setFixedHeight(32)
    quality.setMinimumWidth(86)

    vol = QSlider(Qt.Horizontal, host)
    vol.setFixedWidth(64)

    for w in (cover, title, play_btn, lyric, pill, quality, vol):
        row.addWidget(w)

    try:
        host.show()
        QApplication.processEvents()
        row.activate()

        fm = QFontMetrics(pill.font())
        assert pill.height() >= fm.height() + 10
        assert pill.width() >= pill.minimumWidth()
        assert host.rect().contains(pill.geometry())
        assert host.rect().contains(vol.geometry())
        assert not pill.geometry().intersects(quality.geometry())
        assert not pill.geometry().intersects(lyric.geometry())

        pm = host.grab()
        assert not pm.isNull() and pm.width() == 940 and pm.height() == 84
    finally:
        _cleanup_widget(host)


def test_zero_hex_literals_and_tooltip_length_guard() -> None:
    widget_path = REPO_ROOT / "cozone" / "gui" / "studio" / "music_hifi_bar_widget.py"
    src = widget_path.read_text(encoding="utf-8")
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    hex_hits = [
        f"{idx}: {line.strip()}"
        for idx, line in enumerate(src.splitlines(), 1)
        if hex_re.search(line)
    ]
    assert not hex_hits, "Hardcoded hex color literals found:\n" + "\n".join(hex_hits)

    tree = ast.parse(src)
    constants = {
        target.id: node.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    found_tooltips: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setToolTip"
            and node.args
        ):
            arg = node.args[-1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found_tooltips.append(arg.value)
            elif isinstance(arg, ast.Name) and arg.id in constants:
                found_tooltips.append(constants[arg.id])
    assert found_tooltips, "Expected at least one setToolTip call"
    for tip in found_tooltips:
        compact = re.sub(r"\s+", "", tip)
        assert len(compact) <= 20, f"Tooltip exceeds 20 non-whitespace chars: {tip!r}"

    assert DEFAULT_HIFI_PILL_TOOLTIP == "打开 HiFi 声学控制台"
    assert len(re.sub(r"\s+", "", DEFAULT_HIFI_PILL_TOOLTIP)) <= 20
    assert not re.search(r"HD\s*490|490\s*PRO|HD490|TA-22|xDuoo", src)


def _build_hifibar_showcase(app: QApplication, theme_key: str) -> QWidget:
    """Build a crisp showcase window displaying the bottom bar with HiFiStatusBarPill + all 5 states."""
    studio_theme.apply(theme_key, app=app)
    tokens = resolved_tokens(theme_key, studio_theme.accent_key)

    root = QFrame()
    root.setFixedSize(980, 340)
    root.setStyleSheet(f"QFrame {{ background-color: {tokens['bg']}; border: none; }}")

    outer = QVBoxLayout(root)
    outer.setContentsMargins(20, 18, 20, 18)
    outer.setSpacing(14)

    hdr = QLabel(f"Bottom Player Bar · HiFi Signal-Purity Telemetry Capsule ({theme_key.title()})", root)
    hdr_font = QFont(app.font())
    hdr_font.setPointSizeF(11.5)
    hdr_font.setWeight(QFont.Weight.DemiBold)
    hdr.setFont(hdr_font)
    hdr.setStyleSheet(f"color: {tokens['text']}; background: transparent; border: none;")
    outer.addWidget(hdr)

    # Row 1: Realistic 940px bottom player bar context
    bar = StudioCard(root, padding=(14, 10, 14, 10), spacing=0)
    bar.setFixedHeight(84)
    brow = QHBoxLayout()
    brow.setSpacing(10)

    cover = QLabel("♪", bar)
    cover.setAlignment(Qt.AlignCenter)
    cover.setFixedSize(46, 46)
    cover.setStyleSheet(
        f"background-color: {tokens['card2']}; color: {tokens['text']}; "
        f"border: 1px solid {tokens['border_strong']}; border-radius: 8px;"
    )
    brow.addWidget(cover)

    meta_col = QVBoxLayout()
    meta_col.setSpacing(2)
    t_lbl = QLabel("火花 (24bit/96kHz)", bar)
    tf = QFont(app.font())
    tf.setBold(True)
    t_lbl.setFont(tf)
    t_lbl.setStyleSheet(f"color: {tokens['text']}; background: transparent; border: none;")
    s_lbl = QLabel("LAWA · WASAPI Exclusive", bar)
    s_lbl.setStyleSheet(f"color: {tokens['muted']}; background: transparent; border: none;")
    meta_col.addWidget(t_lbl)
    meta_col.addWidget(s_lbl)
    brow.addLayout(meta_col, 2)

    ctrl_lbl = QLabel("‹‹   ❚❚   ››   01:42 / 04:18", bar)
    ctrl_lbl.setAlignment(Qt.AlignCenter)
    ctrl_lbl.setStyleSheet(f"color: {tokens['text']}; background: transparent; border: none;")
    brow.addWidget(ctrl_lbl, 2)

    bar_pill = HiFiStatusBarPill(bar)
    bar_pill.set_signal_state("wasapi_exclusive", True, sample_rate=96000, bit_depth=24)
    bar_pill.apply_theme(theme_key)
    brow.addWidget(bar_pill, 0, Qt.AlignVCenter)

    q_combo = QComboBox(bar)
    q_combo.addItems(["Hi-Res 母带", "无损 FLAC", "高品 320k"])
    q_combo.setFixedHeight(32)
    q_combo.setMinimumWidth(106)
    brow.addWidget(q_combo, 0, Qt.AlignVCenter)

    vol = QSlider(Qt.Horizontal, bar)
    vol.setRange(0, 100)
    vol.setValue(100)
    vol.setFixedWidth(64)
    brow.addWidget(vol, 0, Qt.AlignVCenter)

    bar.body_layout().addLayout(brow)
    outer.addWidget(bar)

    # Row 2: All 5 live capsule telemetry states side-by-side
    states_card = StudioCard(root, padding=(14, 12, 14, 12), spacing=8)
    s_title = QLabel("Live Telemetry States (100% DPI)", states_card)
    s_title.setStyleSheet(f"color: {tokens['muted']}; background: transparent; border: none;")
    states_card.body_layout().addWidget(s_title)

    pills_row = QHBoxLayout()
    pills_row.setSpacing(10)
    specs = (
        ("wasapi_exclusive", True, 96000, 24, "", ""),
        ("wasapi_exclusive", True, 176400, 24, "DSD64", ""),
        ("wasapi_shared_hifi", False, 48000, 24, "", ""),
        ("wasapi_exclusive", False, 96000, 24, "", "天鹅绒校准"),
        ("idle", False, 0, 0, "", ""),
    )
    for mode, bp, sr, bd, dsd, dsp in specs:
        p = HiFiStatusBarPill(states_card)
        p.set_signal_state(mode, bp, sr, bd, dsd_label=dsd, dsp_preset_label=dsp)
        p.apply_theme(theme_key)
        pills_row.addWidget(p, 0, Qt.AlignVCenter)
    pills_row.addStretch(1)
    states_card.body_layout().addLayout(pills_row)
    outer.addWidget(states_card)

    # Row 3: 150% DPI Zero-Clip Verification Row
    dpi_card = StudioCard(root, padding=(14, 10, 14, 10), spacing=6)
    d_title = QLabel("High-DPI 150% Scale Zero-Clip Verification", dpi_card)
    d_title.setStyleSheet(f"color: {tokens['muted']}; background: transparent; border: none;")
    dpi_card.body_layout().addWidget(d_title)

    dpi_row = QHBoxLayout()
    dpi_row.setSpacing(12)
    f150 = QFont(app.font())
    f150.setPointSizeF(14.5)
    f150.setWeight(QFont.Weight.DemiBold)
    for mode, bp, sr, bd, dsd, dsp in (
        ("wasapi_exclusive", True, 96000, 24, "", ""),
        ("wasapi_exclusive", True, 176400, 24, "DSD64", ""),
        ("idle", False, 0, 0, "", ""),
    ):
        p = HiFiStatusBarPill(dpi_card)
        p.setFont(f150)
        p.set_signal_state(mode, bp, sr, bd, dsd_label=dsd, dsp_preset_label=dsp)
        p.apply_theme(theme_key)
        dpi_row.addWidget(p, 0, Qt.AlignVCenter)
    dpi_row.addStretch(1)
    dpi_card.body_layout().addLayout(dpi_row)
    outer.addWidget(dpi_card)
    root.setFocusPolicy(Qt.StrongFocus)
    root.setFocus()

    return root


def _image_has_visible_content(img: QImage) -> bool:
    if img.isNull() or img.width() < 200 or img.height() < 100:
        return False
    samples: set[tuple[int, int, int]] = set()
    step_x = max(1, img.width() // 24)
    step_y = max(1, img.height() // 16)
    for y in range(0, img.height(), step_y):
        for x in range(0, img.width(), step_x):
            c = QColor(img.pixel(x, y))
            samples.add((c.red(), c.green(), c.blue()))
    return len(samples) >= 4


def test_render_hifibar_obsidian_and_alabaster_screenshots(
    app: QApplication,
    tmp_path: Path,
) -> None:
    export_dirs: list[Path] = [tmp_path]
    extra_dirs = os.environ.get("COZONE_M24_SCREEN_DIRS", "").strip()
    if extra_dirs:
        for raw_dir in extra_dirs.split(os.pathsep):
            clean = raw_dir.strip()
            if clean:
                d = Path(clean)
                d.mkdir(parents=True, exist_ok=True)
                export_dirs.append(d)

    try:
        for theme_key in ("obsidian", "alabaster"):
            widget = _build_hifibar_showcase(app, theme_key)
            try:
                widget.show()
                QApplication.processEvents()
                pixmap = widget.grab()
                img = pixmap.toImage()
                assert _image_has_visible_content(img), f"Blank screenshot rendered for {theme_key}"

                filename = f"M24_hifibar_{theme_key}.png"
                for out_dir in export_dirs:
                    dest = out_dir / filename
                    assert pixmap.save(str(dest), "PNG"), f"Failed to save {dest}"
                    assert dest.is_file() and dest.stat().st_size > 2048
            finally:
                _cleanup_widget(widget)
    finally:
        studio_theme.apply("obsidian", app=app)
