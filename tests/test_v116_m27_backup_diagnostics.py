"""COZONE v1.1.6 M27: Anonymized HiFi & Taste Profile Backup Capsule + Diagnostics Health Integration tests.

100% offline: all filesystem, SQLite, and mock WASAPI endpoint state is isolated under ``tmp_path``.
"""
from __future__ import annotations

import errno
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import zipfile

import pytest

from cozone.core import config_backup, diagnostics, hifi_wasapi_engine
from cozone.core.hifi_wasapi_engine import HiFiAudioEndpoint
from cozone.core.legacy_names import LEGACY_APP_NAME
from cozone.core.music_library_store import LocalMusicTrack, MusicLibraryStore
from cozone.core.music_playback import (
    HIFI_DSP_PRESET_IDS,
    HIFI_PREFS_FILENAME,
    HIFI_TRANSPORT_MODES,
    HiFiAudioPrefs,
    load_hifi_audio_prefs,
    save_hifi_audio_prefs,
)
from cozone.core.music_taste_profile import (
    ALL_24_GENRE_IDS,
    TASTE_SUMMARY_SCHEMA,
    TasteProfileStore,
)
from tools import privacy_gate


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_mock_dac_endpoint(
    *,
    device_id: str = "{0.0.0.00000000}.{mock-usb-dac-01}",
    display_name: str = "My Secret USB DAC",
    is_usb_dac: bool = True,
    supports_exclusive: bool = True,
) -> HiFiAudioEndpoint:
    return HiFiAudioEndpoint(
        device_id=device_id,
        display_name=display_name,
        is_default=True,
        is_usb_dac=is_usb_dac,
        native_sample_rates=(44100, 48000, 96000, 192000),
        max_bit_depth=24,
        supports_exclusive=supports_exclusive,
    )


# ====================================================================== 1. HiFi Prefs Backup Capsule


def test_hifi_prefs_export_restore_roundtrip_preserves_target_device_id(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_hifi"
    fresh_dst = tmp_path / "fresh_dst"
    existing_dst = tmp_path / "existing_dst"
    src_dir.mkdir()
    existing_dst.mkdir()

    secret_dev_id = "{0.0.0.00000000}.{My Secret USB DAC}"
    custom_prefs = HiFiAudioPrefs(
        transport_mode="wasapi_shared_hifi",
        preferred_device_id=secret_dev_id,
        dop_enabled=False,
        unity_volume_0db=True,
        gapless_enabled=False,
        dsp_preset_id="classical_wide_stage",
        hd490_pad_mode="mixing",
        crossfeed_enabled=True,
        crossfeed_strength=0.42,
        replaygain_enabled=True,
        custom_peq_gains=(1.5, -1.0, 0.5, 0.0, 2.0, -0.5, 0.25, -0.75, 1.0, 0.8),
        preferred_quality="lossless",
    )
    save_hifi_audio_prefs(custom_prefs, src_dir / HIFI_PREFS_FILENAME)

    # Plant extra hardware label fields directly on disk to verify strict scrubbing
    raw_disk = json.loads((src_dir / HIFI_PREFS_FILENAME).read_text(encoding="utf-8"))
    raw_disk["device_name"] = "My Secret USB DAC"
    raw_disk["display_name"] = "2- xDuoo USB Audio"
    raw_disk["device_label"] = "Sennheiser HD 490 PRO"
    (src_dir / HIFI_PREFS_FILENAME).write_text(json.dumps(raw_disk, ensure_ascii=False), encoding="utf-8")

    # Export (both redacted and include_sensitive=True MUST strip device IDs & hardware labels)
    cap_zip = tmp_path / "hifi_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    sens_bundle = config_backup.export_config_bundle(base_dir=src_dir, include_sensitive=True)

    for b in (bundle, sens_bundle):
        assert "hifi_audio_prefs_sanitized.json" in b["files"]
        assert "hifi_audio_prefs.json" not in b["files"]
        hifi_entry = b["files"]["hifi_audio_prefs_sanitized.json"]
        assert "preferred_device_id" not in hifi_entry
        assert hifi_entry["transport_mode"] == "wasapi_shared_hifi"
        assert hifi_entry["dsp_preset_id"] == "classical_wide_stage"
        assert hifi_entry["gapless_enabled"] is False
        assert hifi_entry["crossfeed_enabled"] is True
        assert hifi_entry["crossfeed_strength"] == pytest.approx(0.42)
        assert hifi_entry["replaygain_enabled"] is True
        assert hifi_entry["preferred_quality"] == "lossless"
        assert hifi_entry["custom_peq_gains"] == list(custom_prefs.custom_peq_gains)

    with zipfile.ZipFile(cap_zip, "r") as zf:
        for member in zf.namelist():
            blob = zf.read(member).decode("utf-8")
            for forbidden in (
                "preferred_device_id",
                secret_dev_id,
                "My Secret USB DAC",
                "xDuoo",
                "HD 490 PRO",
            ):
                assert forbidden not in blob, f"{forbidden!r} leaked into backup ZIP member {member}"

    # Inspect counts match restore counts
    info = config_backup.inspect_backup(cap_zip)
    assert info["sections"]["hifi_audio_prefs_sanitized.json"] == len(bundle["files"]["hifi_audio_prefs_sanitized.json"])

    # Restore onto brand-new machine -> preferred_device_id stays empty
    res_fresh = config_backup.restore_backup(cap_zip, base_dir=fresh_dst)
    assert res_fresh["hifi_audio_prefs_sanitized.json"] == info["sections"]["hifi_audio_prefs_sanitized.json"]
    loaded_fresh = load_hifi_audio_prefs(fresh_dst / HIFI_PREFS_FILENAME)
    assert loaded_fresh.preferred_device_id == ""
    assert loaded_fresh.transport_mode == "wasapi_shared_hifi"
    assert loaded_fresh.dsp_preset_id == "classical_wide_stage"
    assert loaded_fresh.custom_peq_gains == custom_prefs.custom_peq_gains
    assert loaded_fresh.crossfeed_enabled is True
    assert loaded_fresh.crossfeed_strength == pytest.approx(0.42)
    assert loaded_fresh.replaygain_enabled is True
    assert loaded_fresh.gapless_enabled is False
    assert loaded_fresh.preferred_quality == "lossless"

    # Restore onto existing machine -> target's local preferred_device_id is preserved
    target_local_dev = "{0.0.0.00000000}.{target-workstation-endpoint-99}"
    save_hifi_audio_prefs(
        HiFiAudioPrefs(
            transport_mode="qt_multimedia",
            preferred_device_id=target_local_dev,
            dsp_preset_id="bit_perfect_bypass",
        ),
        existing_dst / HIFI_PREFS_FILENAME,
    )
    res_existing = config_backup.restore_backup(cap_zip, base_dir=existing_dst)
    assert res_existing["hifi_audio_prefs_sanitized.json"] == info["sections"]["hifi_audio_prefs_sanitized.json"]
    loaded_existing = load_hifi_audio_prefs(existing_dst / HIFI_PREFS_FILENAME)
    assert loaded_existing.preferred_device_id == target_local_dev
    assert loaded_existing.transport_mode == "wasapi_shared_hifi"
    assert loaded_existing.dsp_preset_id == "classical_wide_stage"
    assert loaded_existing.custom_peq_gains == custom_prefs.custom_peq_gains


def test_hifi_prefs_raw_filename_forbidden_and_outbound_device_keys_rejected(tmp_path: Path) -> None:
    assert "browser_bridge.json" in config_backup._FORBIDDEN_EXACT_NAMES
    assert "hifi_audio_prefs.json" in config_backup._FORBIDDEN_EXACT_NAMES

    untouched_dst = tmp_path / "never_created"

    # 1. Raw hifi_audio_prefs.json entry inside ZIP is rejected on inspect & restore
    raw_zip = tmp_path / "raw_hifi_entry.zip"
    with zipfile.ZipFile(raw_zip, "w") as zf:
        zf.writestr(
            "bundle.json",
            json.dumps({"app": "COZONE", "schema": 3, "files": {"settings.json": {"theme": "dark"}}}),
        )
        zf.writestr("hifi_audio_prefs.json", json.dumps({"preferred_device_id": "My Secret USB DAC"}))

    with pytest.raises(ValueError):
        config_backup.inspect_backup(raw_zip)
    with pytest.raises(ValueError):
        config_backup.restore_backup(raw_zip, base_dir=untouched_dst)

    # 2. Raw hifi_audio_prefs.json inside bundle["files"] is rejected both inbound and outbound
    raw_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "hifi_audio_prefs.json": {"preferred_device_id": "My Secret USB DAC"},
        },
    }
    with pytest.raises(ValueError):
        config_backup.validate_export_bundle(raw_bundle)
    with pytest.raises(ValueError):
        config_backup.import_config_bundle(raw_bundle, base_dir=untouched_dst)
    assert not untouched_dst.exists()

    # 3. Outbound validate_export_bundle rejects device keys inside hifi_audio_prefs_sanitized.json
    for bad_key in ("preferred_device_id", "device_name", "display_name", "device_label"):
        bad_export = {
            "app": "COZONE",
            "schema": 3,
            "files": {
                "hifi_audio_prefs_sanitized.json": {
                    "schema_version": 1,
                    "transport_mode": "wasapi_exclusive",
                    bad_key: "My Secret USB DAC",
                }
            },
        }
        with pytest.raises(ValueError):
            config_backup.validate_export_bundle(bad_export)

    # 4. Inbound hand-edited hifi_audio_prefs_sanitized.json with preferred_device_id strips it & keeps local ID
    dst_preserve = tmp_path / "dst_preserve"
    dst_preserve.mkdir()
    local_id = "{0.0.0.00000000}.{local-keep-id}"
    save_hifi_audio_prefs(HiFiAudioPrefs(preferred_device_id=local_id), dst_preserve / HIFI_PREFS_FILENAME)
    inbound_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "hifi_audio_prefs_sanitized.json": {
                "schema_version": 1,
                "transport_mode": "wasapi_exclusive",
                "dsp_preset_id": "audiophile_vocal_intimate",
                "preferred_device_id": "My Secret USB DAC",
                "device_label": "2- xDuoo USB Audio",
            }
        },
    }
    config_backup.import_config_bundle(inbound_bundle, base_dir=dst_preserve)
    after = load_hifi_audio_prefs(dst_preserve / HIFI_PREFS_FILENAME)
    assert after.preferred_device_id == local_id
    assert after.dsp_preset_id == "audiophile_vocal_intimate"


# ====================================================================== 2. Music Taste Summary Backup Capsule


def test_music_taste_summary_export_restore_roundtrip_and_zero_private_leaks(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_taste"
    dst_dir = tmp_path / "dst_taste"
    src_dir.mkdir()

    secret_title = "Confidential Unreleased Demo Track 991"
    secret_artist = "PrivateSessionArtist_XYZ"
    secret_query = "TOPSECRET_USER_SEARCH_QUERY_8842"
    secret_local_path = r"C:\Users\PrivateAlice\SecretVault\Audio\Confidential_Master_24bit.flac"

    with TasteProfileStore(src_dir / "music_library.db") as taste:
        t0 = 1_795_000_000.0
        taste.record_play_event(
            "qq:t1",
            title=secret_title,
            artist=secret_artist,
            album="Private Vault Album",
            genre_ids=["classical", "chamber_solo"],
            event_type="favorite",
            quality_tier="hires",
            created_at=t0,
        )
        taste.record_play_event(
            "qq:t2",
            title="Blue Note Session",
            artist="SecretJazzPlayer",
            genre_ids=["jazz_blues"],
            played_ms=190_000,
            duration_ms=200_000,
            quality_tier="lossless",
            created_at=t0 + 10.0,
        )
        taste.record_play_event(
            "qq:t3",
            title="Skip Noise",
            artist="SkipArtist",
            genre_ids=["hiphop"],
            played_ms=5_000,
            duration_ms=180_000,
            created_at=t0 + 20.0,
        )
        taste.bootstrap_from_existing_state(
            search_queries=[f"{secret_query} classical"],
            local_tracks=[
                LocalMusicTrack(
                    id="loc_priv_1",
                    path=secret_local_path,
                    title="Private Local Master",
                    artist="LocalPrivateArtist",
                    album="Vault",
                    codec="flac",
                    sample_rate=96000,
                    bit_depth=24,
                    lossless=True,
                )
            ],
            now_ts=t0 + 30.0,
            force=True,
        )
        expected_summary = taste.export_anonymized_summary()

    cap_zip = tmp_path / "taste_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    assert "music_taste_summary.json" in bundle["files"]
    summary = bundle["files"]["music_taste_summary.json"]
    assert summary["schema"] == TASTE_SUMMARY_SCHEMA
    assert set(summary.keys()) == {
        "schema",
        "genre_weights",
        "bandit_stats",
        "acoustic_vector",
        "acoustic_dims",
        "event_count",
        "cold_start",
    }
    assert len(summary["acoustic_vector"]) == 8
    assert summary["event_count"] >= 3
    assert summary["cold_start"] is False
    assert all(gid in ALL_24_GENRE_IDS for gid in summary["genre_weights"])
    assert all(gid in ALL_24_GENRE_IDS for gid in summary["bandit_stats"])
    assert "classical" in summary["bandit_stats"]
    assert "jazz_blues" in summary["bandit_stats"]

    with zipfile.ZipFile(cap_zip, "r") as zf:
        for member in zf.namelist():
            text = zf.read(member).decode("utf-8")
            for leaked in (
                secret_title,
                secret_artist,
                secret_query,
                "PrivateAlice",
                "SecretVault",
                "Confidential_Master_24bit",
                ".flac",
                "C:\\",
                "SecretJazzPlayer",
                "LocalPrivateArtist",
            ):
                assert leaked not in text, f"Private taste datum {leaked!r} leaked in {member}"

    info = config_backup.inspect_backup(cap_zip)
    assert info["sections"]["music_taste_summary.json"] == len(summary["bandit_stats"])

    restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert restored["music_taste_summary.json"] == info["sections"]["music_taste_summary.json"]

    with TasteProfileStore(dst_dir / "music_library.db") as dst_taste:
        dst_snap = dst_taste.compute_taste_snapshot()
        for gid, stats in expected_summary["bandit_stats"].items():
            assert dst_snap.bandit_posteriors[gid][0] == pytest.approx(stats["alpha"], abs=1e-4)
            assert dst_snap.bandit_posteriors[gid][1] == pytest.approx(stats["beta"], abs=1e-4)

    # Re-exporting from restored machine (0 raw events, restored bandit_stats) preserves taste summary
    re_bundle = config_backup.export_config_bundle(base_dir=dst_dir, include_sensitive=False)
    assert "music_taste_summary.json" in re_bundle["files"]
    assert set(re_bundle["files"]["music_taste_summary.json"]["bandit_stats"].keys()) == set(
        expected_summary["bandit_stats"].keys()
    )


def test_music_taste_summary_non_destructive_restore_preserves_existing_music_db(tmp_path: Path) -> None:
    src_dir = tmp_path / "taste_only_src"
    dst_dir = tmp_path / "existing_music_dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    # Source has classical & cpop taste stats only
    with TasteProfileStore(src_dir / "music_library.db") as src_taste:
        src_taste.record_play_event("s1", title="Symphony", artist="Karajan", genre_ids=["classical"], event_type="favorite")
        src_taste.record_play_event("s2", title="Pop Song", artist="Singer", genre_ids=["cpop"], event_type="play_complete")
        src_snap = src_taste.compute_taste_snapshot()

    cap_zip = tmp_path / "taste_only.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)

    # Target already has local library tracks, favorites, prefs, taste events, dislikes, co-occurrence, and jazz_blues stats
    dst_lib = MusicLibraryStore(dst_dir / "music_library.db")
    try:
        dst_lib.upsert_track(
            LocalMusicTrack(
                id="local_keep_1",
                path=str(tmp_path / "keep_local.flac"),
                title="Keep Local FLAC",
                artist="Local Hero",
                album="My Disk",
                codec="flac",
                sample_rate=96000,
                bit_depth=24,
                lossless=True,
            )
        )
        dst_lib.set_preferred_quality("hires")
        dst_lib.toggle_favorite_track({"track_id": "wy:keep_fav", "title": "Keep Fav", "artist": "Fav Artist"})
        with TasteProfileStore(dst_lib) as dst_taste:
            dst_taste.record_play_event("local_ev_1", title="Kind of Blue", artist="Miles Davis", genre_ids=["jazz_blues"], event_type="favorite")
            dst_taste.record_dislike("bad_track_keep", artist="BadNoise", genre_id="podcast")
            dst_taste.record_cooccurrence_session(["local_ev_1", "wy:keep_fav"])
            jazz_before = dst_taste.compute_taste_snapshot().bandit_posteriors["jazz_blues"]
    finally:
        dst_lib.close()

    config_backup.restore_backup(cap_zip, base_dir=dst_dir)

    check_lib = MusicLibraryStore(dst_dir / "music_library.db")
    try:
        assert check_lib.get_track("local_keep_1") is not None
        assert check_lib.is_favorite("wy:keep_fav") is True
        assert check_lib.get_preferred_quality() == "hires"
        with TasteProfileStore(check_lib) as check_taste:
            snap = check_taste.compute_taste_snapshot()
            assert snap.event_count >= 2  # local_ev_1 + dislike event preserved
            assert "bad_track_keep" in snap.disliked_tracks
            assert check_taste.get_cooccurrence_neighbors("local_ev_1").get("wy:keep_fav", 0.0) > 0.0
            assert snap.bandit_posteriors["jazz_blues"] == pytest.approx(jazz_before, abs=1e-4)
            assert snap.bandit_posteriors["classical"] == pytest.approx(src_snap.bandit_posteriors["classical"], abs=1e-4)
            assert snap.bandit_posteriors["cpop"] == pytest.approx(src_snap.bandit_posteriors["cpop"], abs=1e-4)
    finally:
        check_lib.close()


def test_combined_music_library_state_taste_summary_and_hifi_single_ro_snapshot_and_atomic_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "combined_src"
    dst_dir = tmp_path / "combined_dst"
    src_dir.mkdir()

    save_hifi_audio_prefs(
        HiFiAudioPrefs(
            transport_mode="wasapi_exclusive",
            preferred_device_id="{0.0.0.00000000}.{My Secret USB DAC}",
            dsp_preset_id="custom_peq",
            custom_peq_gains=(0.5, 1.0, -0.5, 0.0, 0.0, 0.0, 0.5, 1.0, 0.0, -0.5),
            gapless_enabled=True,
        ),
        src_dir / HIFI_PREFS_FILENAME,
    )

    mstore = MusicLibraryStore(src_dir / "music_library.db")
    try:
        mstore.set_preferred_quality("hires")
        mstore.toggle_favorite_track({"track_id": "wy:901", "title": "Blue Horizon", "artist": "Aurora"})
        with TasteProfileStore(mstore) as taste:
            taste.record_play_event("wy:901", title="Blue Horizon", artist="Aurora", genre_ids=["indie"], event_type="favorite")
            expected_indie = taste.compute_taste_snapshot().bandit_posteriors["indie"]

        # Verify export opens music_library.db ONLY ONCE in mode=ro while writer stays open
        connect_calls: list[tuple[str, bool]] = []
        orig_connect = sqlite3.connect

        def _spy_connect(database, *args, **kwargs):
            connect_calls.append((str(database), bool(kwargs.get("uri", False))))
            return orig_connect(database, *args, **kwargs)

        monkeypatch.setattr(config_backup.sqlite3, "connect", _spy_connect)
        cap_zip = tmp_path / "combined.zip"
        bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
        monkeypatch.setattr(config_backup.sqlite3, "connect", orig_connect)
    finally:
        mstore.close()

    assert len(connect_calls) == 1
    assert connect_calls[0][1] is True and "mode=ro" in connect_calls[0][0]
    assert {
        "hifi_audio_prefs_sanitized.json",
        "music_library_state.json",
        "music_taste_summary.json",
    }.issubset(bundle["files"].keys())

    info = config_backup.inspect_backup(cap_zip)
    restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert restored == info["sections"]

    dst_lib = MusicLibraryStore(dst_dir / "music_library.db")
    try:
        assert dst_lib.is_favorite("wy:901") is True
        assert dst_lib.get_preferred_quality() == "hires"
        with TasteProfileStore(dst_lib) as dst_taste:
            assert dst_taste.compute_taste_snapshot().bandit_posteriors["indie"] == pytest.approx(expected_indie, abs=1e-4)
    finally:
        dst_lib.close()

    dst_hifi = load_hifi_audio_prefs(dst_dir / HIFI_PREFS_FILENAME)
    assert dst_hifi.preferred_device_id == ""
    assert dst_hifi.dsp_preset_id == "custom_peq"
    assert dst_hifi.custom_peq_gains == (0.5, 1.0, -0.5, 0.0, 0.0, 0.0, 0.5, 1.0, 0.0, -0.5)


def test_taste_summary_validation_rejects_bad_schema_and_forbidden_private_keys(tmp_path: Path) -> None:
    untouched = tmp_path / "bad_taste_dst"

    for bad_key in ("search_queries", "file_path", "local_path", "artist_affinity", "recent_seed_titles"):
        bad_export = {
            "app": "COZONE",
            "schema": 3,
            "files": {
                "music_taste_summary.json": {
                    "schema": TASTE_SUMMARY_SCHEMA,
                    "genre_weights": {"cpop": 0.5},
                    "bandit_stats": {"cpop": {"alpha": 2.5, "beta": 1.5, "exposures": 2}},
                    bad_key: "PRIVATE_LEAK",
                }
            },
        }
        with pytest.raises(ValueError):
            config_backup.validate_export_bundle(bad_export)

    bad_schema_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "music_taste_summary.json": {
                "schema": "cozone.music-taste-summary.v999",
                "bandit_stats": {},
            }
        },
    }
    with pytest.raises(ValueError):
        config_backup.import_config_bundle(bad_schema_bundle, base_dir=untouched)
    assert not untouched.exists()

    # Unknown genres & extreme values are strictly filtered/clamped on normalization
    noisy = {
        "schema": TASTE_SUMMARY_SCHEMA,
        "genre_weights": {"classical": 9.9, "evil_custom_path_genre": 0.8},
        "bandit_stats": {
            "classical": {"alpha": 999_999.0, "beta": -5.0, "exposures": 9_999_999},
            "not_a_genre": {"alpha": 5.0, "beta": 1.0, "exposures": 3},
        },
        "acoustic_vector": [-1.0, 2.0, 0.5, 0.5, 0.5, 0.5, 0.5, 0.9],
        "extra_untrusted_field": "DROP_ME",
    }
    clean = config_backup._sanitize_music_taste_summary(noisy, strict=True)
    assert "extra_untrusted_field" not in clean
    assert list(clean["genre_weights"].keys()) == ["classical"]
    assert clean["genre_weights"]["classical"] == 1.0
    assert list(clean["bandit_stats"].keys()) == ["classical"]
    assert clean["bandit_stats"]["classical"] == {"alpha": 10_000.0, "beta": 0.5, "exposures": 1_000_000}
    assert clean["acoustic_vector"][0] == 0.0 and clean["acoustic_vector"][1] == 1.0


def test_empty_taste_and_absent_hifi_omitted_and_legacy_db_safe(tmp_path: Path) -> None:
    # 1. Profile with MusicLibraryStore favorite only (zero taste events) and no hifi_audio_prefs.json
    p1 = tmp_path / "no_taste_no_hifi"
    p1.mkdir()
    lib = MusicLibraryStore(p1 / "music_library.db")
    try:
        lib.toggle_favorite_track({"track_id": "wy:1", "title": "Song", "artist": "Artist"})
    finally:
        lib.close()

    b1 = config_backup.export_config_bundle(base_dir=p1, include_sensitive=False)
    assert "music_library_state.json" in b1["files"]
    assert "music_taste_summary.json" not in b1["files"]
    assert "hifi_audio_prefs_sanitized.json" not in b1["files"]

    # 2. Legacy v1.0 music_library.db lacking the 4 taste tables exports cleanly
    p2 = tmp_path / "legacy_music_db"
    p2.mkdir()
    conn = sqlite3.connect(str(p2 / "music_library.db"))
    try:
        conn.execute("CREATE TABLE music_prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)").close()
        conn.execute("INSERT INTO music_prefs VALUES ('preferred_quality_v086', 'lossless', 1700000000.0)").close()
        conn.commit()
    finally:
        conn.close()

    b2 = config_backup.export_config_bundle(base_dir=p2, include_sensitive=False)
    assert "music_library_state.json" in b2["files"]
    assert "music_taste_summary.json" not in b2["files"]


def test_legacy_backup_schemas_1_2_3_4_compatibility_preserved(tmp_path: Path) -> None:
    assert config_backup.BACKUP_SCHEMA == 3
    assert config_backup.SUPPORTED_BACKUP_SCHEMAS == frozenset({1, 2, 3})
    assert config_backup.SUPPORTED_CAPSULE_SCHEMAS == frozenset({1, 2, 3, 4})

    # Pre-seed target with local HiFi prefs & taste stats; legacy Schema 1/2 restore must leave them untouched
    for schema_ver in (1, 2, 3, 4):
        dst = tmp_path / f"dst_schema_{schema_ver}"
        dst.mkdir()
        keep_dev = f"{{0.0.0.00000000}}.{{keep-s{schema_ver}}}"
        save_hifi_audio_prefs(
            HiFiAudioPrefs(preferred_device_id=keep_dev, dsp_preset_id="classical_wide_stage"),
            dst / HIFI_PREFS_FILENAME,
        )

        files: dict[str, object] = {"settings.json": {"theme": f"t_{schema_ver}", "max_tasks": schema_ver}}
        if schema_ver == 2:
            files["live_prefs.json"] = {"region": "jp"}
        if schema_ver >= 3:
            files["hifi_audio_prefs_sanitized.json"] = HiFiAudioPrefs(
                transport_mode="wasapi_exclusive",
                dsp_preset_id="audiophile_vocal_intimate",
                gapless_enabled=True,
            ).to_anonymized_backup_dict()
            files["music_taste_summary.json"] = {
                "schema": TASTE_SUMMARY_SCHEMA,
                "genre_weights": {"classical": 0.7},
                "bandit_stats": {"classical": {"alpha": 3.5, "beta": 1.5, "exposures": 2}},
                "acoustic_vector": [0.2, 0.9, 0.4, 0.9, 0.9, 0.4, 0.7, 0.95],
                "acoustic_dims": [
                    "vocal_intimacy",
                    "soundstage_width",
                    "sub_bass_energy",
                    "instrumental_purity",
                    "dynamic_range",
                    "tempo_energy",
                    "era_warmth",
                    "hires_priority",
                ],
                "event_count": 2,
                "cold_start": False,
            }

        payload: dict[str, object] = {
            "app": LEGACY_APP_NAME if schema_ver == 1 else "COZONE",
            "version": "1.1.6",
            "created_at": 1_800_000_000 + schema_ver,
            "files": files,
        }
        if schema_ver > 1:
            payload["schema"] = schema_ver

        cap_zip = tmp_path / f"legacy_s{schema_ver}.zip"
        with zipfile.ZipFile(cap_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("bundle.json", config_backup.serialize_capsule_json(payload))

        info = config_backup.inspect_backup(cap_zip)
        assert info["schema"] == schema_ver
        restored = config_backup.restore_backup(cap_zip, base_dir=dst)
        assert restored == info["sections"]

        hifi_after = load_hifi_audio_prefs(dst / HIFI_PREFS_FILENAME)
        assert hifi_after.preferred_device_id == keep_dev
        if schema_ver < 3:
            assert hifi_after.dsp_preset_id == "classical_wide_stage"
        else:
            assert hifi_after.dsp_preset_id == "audiophile_vocal_intimate"
            with TasteProfileStore(dst / "music_library.db") as ts:
                assert ts.compute_taste_snapshot().bandit_posteriors["classical"] == pytest.approx((3.5, 1.5), abs=1e-4)


def test_restore_enospc_rolls_back_hifi_prefs_and_music_db_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "enospc_src"
    dst_dir = tmp_path / "enospc_dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    (src_dir / "settings.json").write_text(json.dumps({"theme": "paper"}), encoding="utf-8")
    save_hifi_audio_prefs(
        HiFiAudioPrefs(dsp_preset_id="audiophile_vocal_intimate", gapless_enabled=False),
        src_dir / HIFI_PREFS_FILENAME,
    )
    with TasteProfileStore(src_dir / "music_library.db") as st:
        st.record_play_event("new1", title="New", artist="A", genre_ids=["classical"], event_type="favorite")

    cap_zip = tmp_path / "enospc.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)

    # Seed original target state
    (dst_dir / "settings.json").write_text(json.dumps({"theme": "obsidian"}), encoding="utf-8")
    orig_dev = "{0.0.0.00000000}.{orig-local-dac}"
    save_hifi_audio_prefs(
        HiFiAudioPrefs(preferred_device_id=orig_dev, dsp_preset_id="bit_perfect_bypass", gapless_enabled=True),
        dst_dir / HIFI_PREFS_FILENAME,
    )
    with TasteProfileStore(dst_dir / "music_library.db") as dt:
        dt.record_play_event("old1", title="Old", artist="B", genre_ids=["jazz_blues"], event_type="favorite")

    orig_settings_sha = _sha256(dst_dir / "settings.json")
    orig_hifi_sha = _sha256(dst_dir / HIFI_PREFS_FILENAME)
    orig_db_sha = _sha256(dst_dir / "music_library.db")

    orig_replace = os.replace
    hits = 0

    def _boom_on_third(src, dst):
        nonlocal hits
        dst_p = Path(dst)
        if dst_p.parent == dst_dir and not dst_p.name.endswith(".bak"):
            hits += 1
            if hits == 3:
                raise OSError(errno.ENOSPC, "No space left on device", str(dst))
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _boom_on_third)
    with pytest.raises(OSError) as exc:
        config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert exc.value.errno == errno.ENOSPC
    monkeypatch.setattr(os, "replace", orig_replace)

    assert _sha256(dst_dir / "settings.json") == orig_settings_sha
    assert _sha256(dst_dir / HIFI_PREFS_FILENAME) == orig_hifi_sha
    assert _sha256(dst_dir / "music_library.db") == orig_db_sha
    assert list(dst_dir.glob("*.tmp")) == []
    assert list(dst_dir.glob(".restore-stage.*")) == []


def test_gc_disabled_export_and_restore_with_hifi_and_taste_releases_windows_handles(tmp_path: Path) -> None:
    src_dir = tmp_path / "gc_m27_src"
    dst_dir = tmp_path / "gc_m27_dst"
    src_dir.mkdir()

    save_hifi_audio_prefs(
        HiFiAudioPrefs(preferred_device_id="My Secret USB DAC", dsp_preset_id="classical_wide_stage"),
        src_dir / HIFI_PREFS_FILENAME,
    )
    with TasteProfileStore(src_dir / "music_library.db") as st:
        st.record_play_event("gc_1", title="Aria", artist="Artist", genre_ids=["classical"], event_type="favorite")

    cap_zip = tmp_path / "gc_m27.zip"
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
        restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
        assert restored["hifi_audio_prefs_sanitized.json"] > 0
        assert restored["music_taste_summary.json"] >= 1

        shutil.rmtree(src_dir)
        shutil.rmtree(dst_dir)
        assert not src_dir.exists()
        assert not dst_dir.exists()
    finally:
        if was_enabled:
            gc.enable()


# ====================================================================== 3. Diagnostics Privacy & HiFi Health Summary


def test_diagnostics_never_names_blocks_hifi_audio_prefs_and_all_derivatives() -> None:
    assert "hifi_audio_prefs.json" in diagnostics.NEVER_NAMES
    assert "browser_bridge.json" in diagnostics.NEVER_NAMES
    assert "source_health_telemetry.json" in diagnostics.NEVER_NAMES

    for blocked in (
        "hifi_audio_prefs.json",
        "HIFI_AUDIO_PREFS.JSON",
        "nested/hifi_audio_prefs.json",
        r"captures\demo\hifi_audio_prefs.json",
        "logs/2026-12-16/hifi_audio_prefs.json",
        "hifi_audio_prefs.json.bak",
        "hifi_audio_prefs.json.bad",
        "hifi_audio_prefs.json.bad-20261216-120000",
        "hifi_audio_prefs.json.corrupt-20261216",
        "hifi_audio_prefs.json.1234.5678.tmp",
        "hifi_audio_prefs.json-wal",
        "hifi_audio_prefs.json-shm",
        "hifi_audio_prefs.json-journal",
    ):
        assert diagnostics.never_bundled(blocked) is True, blocked

    assert diagnostics.never_bundled("subsystem_health.json") is False


def test_diagnostics_bundle_blocks_raw_hifi_prefs_and_scrubs_secret_device_name_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "diag_app"
    cap_dir = app / "captures" / "demo"
    log_day = app / "logs" / "2026-12-16"
    for folder in (app, cap_dir, log_day):
        folder.mkdir(parents=True, exist_ok=True)

    secret_dev_id = "{0.0.0.00000000}.{secret-endpoint-9988}"
    secret_headset = "My Secret USB DAC"
    raw_hifi = {
        "schema_version": 1,
        "transport_mode": "wasapi_exclusive",
        "preferred_device_id": secret_dev_id,
        "device_label": secret_headset,
        "dsp_preset_id": "classical_wide_stage",
        "gapless_enabled": True,
        "dop_enabled": True,
        "crossfeed_enabled": False,
        "replaygain_enabled": False,
        "preferred_quality": "hires",
    }
    raw_hifi_text = json.dumps(raw_hifi, ensure_ascii=False)
    for folder in (app, cap_dir, log_day):
        (folder / "hifi_audio_prefs.json").write_text(raw_hifi_text, encoding="utf-8")
        (folder / "hifi_audio_prefs.json.bak").write_text(raw_hifi_text, encoding="utf-8")

    # Seed app.log accidentally mentioning preferred_device_id and secret headset label
    (app / "logs" / "app.log").write_text(
        f"12:00:00 [info] endpoint open id={secret_dev_id} label={secret_headset}\n",
        encoding="utf-8",
    )

    # Seed healthy music_library.db with taste tables
    with TasteProfileStore(app / "music_library.db") as st:
        st.record_play_event("diag_t1", title="Secret Song", artist="Secret Artist", genre_ids=["classical"])

    mock_endpoints = [
        _make_mock_dac_endpoint(
            device_id=secret_dev_id,
            display_name=secret_headset,
            is_usb_dac=True,
            supports_exclusive=True,
        ),
        _make_mock_dac_endpoint(
            device_id="{0.0.0.00000000}.{second-dac}",
            display_name="2- xDuoo USB Audio / Sennheiser HD 490 PRO",
            is_usb_dac=True,
            supports_exclusive=True,
        ),
    ]
    monkeypatch.setattr(hifi_wasapi_engine, "enumerate_hifi_endpoints", lambda **_kw: mock_endpoints)

    bundle_zip = diagnostics.build_bundle(
        tmp_path / "diag_out",
        app_dir=app,
        settings_dict={},
        now=1_797_422_400.0,  # 2026-12-16
    )

    with zipfile.ZipFile(bundle_zip, "r") as zf:
        names = zf.namelist()
        assert "subsystem_health.json" in names
        assert not any("hifi_audio_prefs" in n.lower() for n in names)
        for n in names:
            assert not diagnostics.never_bundled(n), f"Forbidden file bundled: {n}"
            raw_bytes = zf.read(n)
            for forbidden in (
                secret_dev_id,
                secret_headset,
                "xDuoo",
                "HD 490 PRO",
                "preferred_device_id",
            ):
                assert forbidden.encode("utf-8") not in raw_bytes, f"{forbidden!r} leaked in diagnostic member {n}"

        sub_health = json.loads(zf.read("subsystem_health.json").decode("utf-8"))
        hifi_sum = sub_health["hifi_audio_summary"]
        assert hifi_sum["wasapi_supported"] is True
        assert hifi_sum["usb_dac_present"] is True
        assert hifi_sum["transport_mode"] == "wasapi_exclusive"
        assert hifi_sum["dsp_preset_id"] == "classical_wide_stage"
        assert hifi_sum["gapless_enabled"] is True
        assert hifi_sum["music_taste_tables_ok"] is True

        app_log = zf.read("logs/app.log").decode("utf-8")
        assert "<音频设备>" in app_log


def test_collect_hifi_audio_summary_returns_sanitized_telemetry_with_mock_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_hifi_audio_prefs(
        HiFiAudioPrefs(
            transport_mode="wasapi_shared_hifi",
            preferred_device_id="{0.0.0.00000000}.{My Secret USB DAC}",
            dsp_preset_id="audiophile_vocal_intimate",
            gapless_enabled=False,
            dop_enabled=False,
            crossfeed_enabled=True,
            replaygain_enabled=True,
            preferred_quality="lossless",
        ),
        tmp_path / HIFI_PREFS_FILENAME,
    )

    # Case 1: USB DAC present with personal hardware name
    ep_dac = _make_mock_dac_endpoint(
        device_id="{0.0.0.00000000}.{personal-dac}",
        display_name="My Secret USB DAC (xDuoo / HD 490 PRO)",
        is_usb_dac=True,
        supports_exclusive=True,
    )
    summary_dac = diagnostics.collect_hifi_audio_summary(tmp_path, endpoints=[ep_dac])
    assert summary_dac["wasapi_supported"] is True
    assert summary_dac["usb_dac_present"] is True
    assert summary_dac["prefs_present"] is True
    assert summary_dac["transport_mode"] == "wasapi_shared_hifi"
    assert summary_dac["dsp_preset_id"] == "audiophile_vocal_intimate"
    assert summary_dac["gapless_enabled"] is False
    assert summary_dac["dop_enabled"] is False
    assert summary_dac["crossfeed_enabled"] is True
    assert summary_dac["replaygain_enabled"] is True
    assert summary_dac["preferred_quality"] == "lossless"
    assert summary_dac["bit_perfect_configured"] is False
    assert summary_dac["music_taste_tables_ok"] is False

    serialized = json.dumps(summary_dac, ensure_ascii=False)
    for forbidden in ("My Secret USB DAC", "xDuoo", "HD 490 PRO", "personal-dac", "preferred_device_id"):
        assert forbidden not in serialized

    # Case 2: Non-DAC integrated audio endpoint & unavailable WASAPI backend
    class _NoBackend:
        is_available = False

    monkeypatch.setattr(hifi_wasapi_engine, "Win32WasapiBackend", _NoBackend)
    ep_plain = _make_mock_dac_endpoint(
        device_id="{0.0.0.00000000}.{builtin-spk}",
        display_name="Realtek Built-in Speakers",
        is_usb_dac=False,
        supports_exclusive=False,
    )
    summary_plain = diagnostics.collect_hifi_audio_summary(tmp_path, endpoints=[ep_plain])
    assert summary_plain["wasapi_supported"] is False
    assert summary_plain["usb_dac_present"] is False
    assert "Realtek" not in json.dumps(summary_plain, ensure_ascii=False)


def test_collect_hifi_audio_summary_music_taste_tables_ok_states_readonly(tmp_path: Path) -> None:
    # 1. Missing DB -> False
    assert diagnostics.collect_hifi_audio_summary(tmp_path, endpoints=[])["music_taste_tables_ok"] is False

    # 2. Legacy DB without taste tables -> False
    db_path = tmp_path / "music_library.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE music_prefs (key TEXT PRIMARY KEY, value TEXT)").close()
        conn.commit()
    finally:
        conn.close()
    assert diagnostics.collect_hifi_audio_summary(tmp_path, endpoints=[])["music_taste_tables_ok"] is False

    # 3. Healthy DB with all 4 taste tables + live uncheckpointed WAL writer -> True without mutating DB
    db_path.unlink()
    lib = MusicLibraryStore(db_path)
    try:
        with TasteProfileStore(lib) as taste:
            taste.record_play_event("wal_1", title="Live", artist="Artist", genre_ids=["cpop"])
            before_stat = db_path.stat()
            summary = diagnostics.collect_hifi_audio_summary(tmp_path, endpoints=[])
            after_stat = db_path.stat()
            assert summary["music_taste_tables_ok"] is True
            assert (after_stat.st_mtime_ns, after_stat.st_size) == (before_stat.st_mtime_ns, before_stat.st_size)
    finally:
        lib.close()

    # 4. Corrupt DB -> False without mutating corrupt bytes
    for suf in ("-wal", "-shm", "-journal"):
        side = Path(f"{db_path}{suf}")
        if side.exists():
            side.unlink()
    corrupt_payload = b"NOT_A_VALID_SQLITE_FILE_" * 16
    db_path.write_bytes(corrupt_payload)
    assert diagnostics.collect_hifi_audio_summary(tmp_path, endpoints=[])["music_taste_tables_ok"] is False
    assert db_path.read_bytes() == corrupt_payload


def test_collect_hifi_audio_summary_handles_corrupt_prefs_and_enum_error_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Malicious / invalid enum strings written to hifi_audio_prefs.json must never leak through
    (tmp_path / HIFI_PREFS_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "transport_mode": "My Secret USB DAC",
                "dsp_preset_id": "2- xDuoo USB Audio",
                "preferred_device_id": "Sennheiser HD 490 PRO",
                "gapless_enabled": "not-a-bool",
            }
        ),
        encoding="utf-8",
    )

    def _boom_enum(**_kw):
        raise RuntimeError("COM failure on My Secret USB DAC")

    monkeypatch.setattr(hifi_wasapi_engine, "enumerate_hifi_endpoints", _boom_enum)
    summary = diagnostics.collect_hifi_audio_summary(tmp_path)
    assert summary["transport_mode"] in HIFI_TRANSPORT_MODES
    assert summary["dsp_preset_id"] in HIFI_DSP_PRESET_IDS
    assert summary["transport_mode"] == "wasapi_exclusive"
    assert summary["dsp_preset_id"] == "bit_perfect_bypass"
    assert summary["gapless_enabled"] is True
    assert summary["wasapi_supported"] is False
    assert summary["usb_dac_present"] is False

    serialized = json.dumps(summary, ensure_ascii=False)
    for forbidden in ("My Secret USB DAC", "xDuoo", "HD 490 PRO"):
        assert forbidden not in serialized


def test_backup_capsule_deterministic_serialization_with_hifi_and_taste(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_backup.time, "time", lambda: 1_800_555_000.0)

    p_a = tmp_path / "det_a"
    p_b = tmp_path / "det_b"
    p_a.mkdir()
    p_b.mkdir()

    # Identical logical HiFi prefs written in opposite JSON key orders + different local device IDs
    d_a = {
        "schema_version": 1,
        "preferred_device_id": "Machine-A-Device-ID",
        "transport_mode": "wasapi_exclusive",
        "dsp_preset_id": "classical_wide_stage",
        "gapless_enabled": True,
        "preferred_quality": "hires",
    }
    d_b = {
        "preferred_quality": "hires",
        "gapless_enabled": True,
        "dsp_preset_id": "classical_wide_stage",
        "transport_mode": "wasapi_exclusive",
        "preferred_device_id": "Machine-B-Different-Device-ID",
        "schema_version": 1,
    }
    (p_a / HIFI_PREFS_FILENAME).write_text(json.dumps(d_a), encoding="utf-8")
    (p_b / HIFI_PREFS_FILENAME).write_text(json.dumps(d_b), encoding="utf-8")

    for prof in (p_a, p_b):
        with TasteProfileStore(prof / "music_library.db") as st:
            st.record_play_event(
                "det_t1",
                title="Track",
                artist="Artist",
                genre_ids=["classical"],
                event_type="favorite",
                created_at=1_800_550_000.0,
            )

    zip_a = tmp_path / "det_a.zip"
    zip_b = tmp_path / "det_b.zip"
    config_backup.export_migration_capsule(zip_a, base_dir=p_a, include_sensitive=False)
    config_backup.export_migration_capsule(zip_b, base_dir=p_b, include_sensitive=False)

    with zipfile.ZipFile(zip_a, "r") as za, zipfile.ZipFile(zip_b, "r") as zb:
        assert za.read("bundle.json") == zb.read("bundle.json")
        assert za.read("manifest.json") == zb.read("manifest.json")


def test_hifi_prefs_universal_aliases_backup_restore_and_diagnostics_compat(tmp_path: Path) -> None:
    src_dir = tmp_path / "alias_src"
    dst_dir = tmp_path / "alias_dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    # Seed disk with clean universal alias keys/values plus sensitive hardware device ID
    (src_dir / HIFI_PREFS_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "transport_mode": "wasapi_exclusive",
                "preferred_device_id": "{0.0.0.00000000}.{alias-secret-dac}",
                "dsp_preset_id": "open_fabric_studio",
                "earpad_mode": "fabric",
                "gapless_enabled": True,
                "preferred_quality": "hires",
            }
        ),
        encoding="utf-8",
    )

    # Diagnostics summary normalizes universal alias to canonical closed enum without leaking device ID
    summary = diagnostics.collect_hifi_audio_summary(src_dir, endpoints=[])
    assert summary["dsp_preset_id"] in HIFI_DSP_PRESET_IDS
    assert summary["dsp_preset_id"] == "hd490_mixing_pleasure"
    assert "alias-secret-dac" not in json.dumps(summary, ensure_ascii=False)

    # Export and restore capsule preserving target local device ID
    local_dev = "{0.0.0.00000000}.{target-keep-alias}"
    save_hifi_audio_prefs(HiFiAudioPrefs(preferred_device_id=local_dev), dst_dir / HIFI_PREFS_FILENAME)

    cap_zip = tmp_path / "alias_capsule.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    config_backup.restore_backup(cap_zip, base_dir=dst_dir)

    restored = load_hifi_audio_prefs(dst_dir / HIFI_PREFS_FILENAME)
    assert restored.preferred_device_id == local_dev
    assert restored.dsp_preset_id == "hd490_mixing_pleasure"
    assert restored.earpad_mode == "mixing"
    assert restored.hd490_pad_mode == "mixing"


def test_m27_whitelist_files_utf8_lf_zero_bom_and_zero_privacy_hits() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    needles = privacy_gate.words()
    files = [
        repo_root / "cozone" / "core" / "config_backup.py",
        repo_root / "cozone" / "core" / "diagnostics.py",
        Path(__file__).resolve(),
    ]
    for path in files:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF forbidden in {path.name}"
        raw.decode("utf-8")
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {path.name}"
