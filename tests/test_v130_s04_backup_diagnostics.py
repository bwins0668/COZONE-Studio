"""COZONE Studio v1.3.0 S04: Config Backup Capsule, Diagnostics Matrix & Control Center Alignment tests.

100% offline: all filesystem/env state is isolated under ``tmp_path``.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QWidget
import pytest

from cozone.core import config_backup, diagnostics, settings as _settings_mod
from cozone.core.aggregation_sources import SCHEMA as AGG_SCHEMA, SourceStore, builtin_sources
from cozone.core.legacy_names import LEGACY_APP_NAME
from cozone.core.settings import Settings
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_control_center import ControlCenterPage
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.widgets import StatusBadge
from tools import privacy_gate
from tools.release_gate import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_PROD_FILES = (
    REPO_ROOT / "cozone" / "core" / "config_backup.py",
    REPO_ROOT / "cozone" / "core" / "diagnostics.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "page_control_center.py",
)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, rounds: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(rounds):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _create_wal_db(db_path: Path, payload: str = "row_ok") -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS s04_probe (id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute("INSERT OR REPLACE INTO s04_probe VALUES (1, ?)", (payload,))
        conn.commit()
    finally:
        conn.close()


def _make_isolated_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[StudioHost, Path, Path, Path]:
    app_root = tmp_path / "roaming" / "COZONE"
    cache_root = tmp_path / "local" / "COZONE"
    out_root = tmp_path / "downloads"
    for d in (app_root, cache_root, out_root):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(_settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(_settings_mod, "cache_dir", lambda: cache_root)
    s = Settings(out_dir=str(out_root), auto_update_kernel=False, motion_mode="reduced")
    s.check_updates = False
    s.health_probe = False
    host = StudioHost(s)
    host.set_paused(True)
    return host, app_root, cache_root, out_root


# ====================================================================== 1. Config Backup Capsule (Music Prefs & Sources)


def test_music_downloader_prefs_and_custom_sources_roundtrip_and_sanitization(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_profile"
    dst_dir = tmp_path / "dst_profile"
    src_dir.mkdir(parents=True)
    dst_dir.mkdir(parents=True)

    high_entropy_tok = "xK9pQ2mR7vL4nW8zB3cF6hJ1tY5sD0gA"
    jwt_tok = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiJtdXNpY191c2VyIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )

    # Seed music_downloader_prefs.json with valid preferences + secrets + private absolute path
    (src_dir / "music_downloader_prefs.json").write_text(
        json.dumps(
            {
                "download_dir": r"C:\Users\alice_private\Downloads\COZONE\Music",
                "default_quality": "hires",
                "quality_tier": "dsd_master",
                "naming_template": "album_numbered",
                "concurrency": 4,
                "organize_by_artist": True,
                "write_lrc": True,
                "embed_lyrics": True,
                "platform_filter": "qq",
                "enabled_sources": ["qing_wy", "qing_tx", "custom_open_flac"],
                "source_priority": ["qing_tx", "qing_wy"],
                "custom_sources": [
                    {
                        "id": "custom_open_flac",
                        "name": "Open FLAC Mirror",
                        "url": f"https://user:pass@music.example.org/search?q={{keyword}}&token={high_entropy_tok}",
                        "enabled": True,
                        "headers": {
                            "Authorization": f"Bearer {high_entropy_tok}",
                            "Cookie": "MUSIC_U=SECRET_MUSIC_COOKIE",
                            "User-Agent": "COZONE",
                        },
                        "api_key": "SECRET_MUSIC_APIKEY",
                        "local_path": r"D:\PrivateAudio\secret.flac",
                    }
                ],
                "auth_token": high_entropy_tok,
                "jwt_note": jwt_tok,
                "cookies": "MUSIC_U=SECRET_COOKIE_TOP",
                "proxy": "http://u:SECRET_PROXY@127.0.0.1:7890",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Seed custom_music_sources.json with URL template + secrets
    (src_dir / "custom_music_sources.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "sources": [
                    {
                        "id": "my_json_music",
                        "name": "My Public Music API",
                        "url": "https://admin:SECRET_PW@api.example.net/v1/songs?q={query}&apikey=DROP_KEY&fmt=flac",
                        "enabled": True,
                        "headers": {"X-Api-Key": "DROP_HDR_KEY", "Accept": "application/json"},
                        "token": high_entropy_tok,
                    }
                ],
                "enabled": {"my_json_music": True, "old_line": False},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Seed aggregation_sources.json with realistic builtin music rows + custom JSON source with tainted query/token
    music_builtins = list(builtin_sources("music"))[:3]
    music_builtins.append(
        {
            "id": "open_json_line",
            "name": "Open JSON Line",
            "kind": "music",
            "provider": "json",
            "enabled": True,
            "deleted": False,
            "builtin": False,
            "status": "ready",
            "source_url": "https://user:pw@catalog.example.org/music.json?token=DROP_AGG_TOK",
            "homepage": "https://catalog.example.org/",
            "description": "Public test source",
            "config": {
                "search_url": "https://catalog.example.org/api/search?q={query}&sig=DROP_SIG",
                "items_path": "data.items",
                "item_fields": {"item_id": "id", "title": "title"},
                "public_acquisition": True,
            },
            "issue": "",
        }
    )
    (src_dir / "aggregation_sources.json").write_text(
        json.dumps({"schema": AGG_SCHEMA, "sources": music_builtins}, ensure_ascii=False),
        encoding="utf-8",
    )

    # Plant forbidden secret files that MUST stay excluded
    (src_dir / "browser_bridge.json").write_text(json.dumps({"token": secrets.token_urlsafe(24)}), encoding="utf-8")
    (src_dir / "db_cache_state.json").write_text(json.dumps({"cached": ["PRIVATE_CACHE_SECRET"]}), encoding="utf-8")

    cap_zip = tmp_path / "s04_music_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)

    files = bundle["files"]
    assert config_backup.MUSIC_DOWNLOADER_PREFS_FILENAME in files
    assert config_backup.CUSTOM_MUSIC_SOURCES_FILENAME in files
    assert "aggregation_sources.json" in files
    assert "browser_bridge.json" not in files
    assert "db_cache_state.json" not in files

    serialized = json.dumps(bundle, ensure_ascii=False)
    for leaked in (
        "alice_private",
        r"C:\Users",
        "PrivateAudio",
        high_entropy_tok,
        jwt_tok,
        "SECRET_MUSIC_COOKIE",
        "SECRET_MUSIC_APIKEY",
        "SECRET_COOKIE_TOP",
        "SECRET_PROXY",
        "SECRET_PW",
        "DROP_KEY",
        "DROP_HDR_KEY",
        "DROP_AGG_TOK",
        "DROP_SIG",
        "PRIVATE_CACHE_SECRET",
    ):
        assert leaked not in serialized, f"Leaked sensitive data in capsule: {leaked}"

    prefs_out = files["music_downloader_prefs.json"]
    assert "download_dir" not in prefs_out
    assert prefs_out["default_quality"] == "hires"
    assert prefs_out["quality_tier"] == "dsd_master"
    assert prefs_out["naming_template"] == "album_numbered"
    assert prefs_out["concurrency"] == 4
    assert prefs_out["organize_by_artist"] is True
    assert prefs_out["write_lrc"] is True
    assert prefs_out["embed_lyrics"] is True
    assert prefs_out["platform_filter"] == "qq"
    assert prefs_out["enabled_sources"] == ["qing_wy", "qing_tx", "custom_open_flac"]
    assert prefs_out["custom_sources"][0]["url"] == "https://music.example.org/search?q={keyword}"
    assert prefs_out["custom_sources"][0]["headers"] == {"User-Agent": "COZONE"}

    custom_out = files["custom_music_sources.json"]
    assert custom_out["sources"][0]["url"] == "https://api.example.net/v1/songs?q={query}&fmt=flac"
    assert custom_out["sources"][0]["headers"] == {"Accept": "application/json"}
    assert custom_out["enabled"] == {"my_json_music": True, "old_line": False}

    agg_out = files["aggregation_sources.json"]
    custom_agg = [r for r in agg_out["sources"] if r["id"] == "open_json_line"][0]
    assert custom_agg["source_url"] == "https://catalog.example.org/music.json"
    assert custom_agg["config"]["search_url"] == "https://catalog.example.org/api/search?q={query}"
    assert custom_agg["config"]["items_path"] == "data.items"

    # Destination already has a local machine download_dir -> restore MUST preserve it when overwrite_local_paths=False
    local_dir = str(tmp_path / "local_music_vault")
    (dst_dir / "music_downloader_prefs.json").write_text(
        json.dumps({"download_dir": local_dir, "default_quality": "standard"}, ensure_ascii=False),
        encoding="utf-8",
    )

    info = config_backup.inspect_backup_capsule(cap_zip)
    assert info["sections"]["music_downloader_prefs.json"] == len(prefs_out)
    assert info["sections"]["custom_music_sources.json"] == 1
    assert info["sections"]["aggregation_sources.json"] == len(music_builtins)

    restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert restored == info["sections"]

    dst_prefs = json.loads((dst_dir / "music_downloader_prefs.json").read_text(encoding="utf-8"))
    assert dst_prefs["download_dir"] == local_dir
    assert dst_prefs["default_quality"] == "hires"
    assert dst_prefs["quality_tier"] == "dsd_master"
    assert dst_prefs["naming_template"] == "album_numbered"
    assert dst_prefs["concurrency"] == 4
    assert dst_prefs["write_lrc"] is True

    # Restored aggregation_sources.json loads cleanly via SourceStore
    loaded_agg = SourceStore(dst_dir).load()
    assert any(r["id"] == "open_json_line" and r["kind"] == "music" for r in loaded_agg)


def test_music_downloader_prefs_portable_relative_dir_and_validation_guards(tmp_path: Path) -> None:
    src_dir = tmp_path / "rel_src"
    dst_dir = tmp_path / "rel_dst"
    src_dir.mkdir()

    # Relative portable subdir is kept cleanly; path traversal naming_template is dropped; concurrency clamped
    (src_dir / "music_downloader_prefs.json").write_text(
        json.dumps(
            {
                "download_dir": "Music/HiRes",
                "naming_template": "../../evil_escape",
                "concurrency": 99,
                "default_quality": "lossless",
            }
        ),
        encoding="utf-8",
    )
    bundle = config_backup.export_config_bundle(src_dir, include_sensitive=False)
    mp = bundle["files"]["music_downloader_prefs.json"]
    assert mp["download_dir"] == "Music/HiRes"
    assert "naming_template" not in mp
    assert mp["concurrency"] == 16
    assert mp["default_quality"] == "lossless"

    # Outbound redacted bundle with private absolute download_dir is rejected by validate_export_bundle
    tainted_path_bundle = {
        "app": "COZONE",
        "schema": 3,
        "redacted": True,
        "files": {
            "music_downloader_prefs.json": {
                "download_dir": r"C:\Users\bob\Music",
                "default_quality": "lossless",
            }
        },
    }
    with pytest.raises(ValueError, match="绝对路径"):
        config_backup.validate_export_bundle(tainted_path_bundle)

    # Inbound restore with overwrite_local_paths=False strips foreign absolute download_dir
    res = config_backup.import_config_bundle(tainted_path_bundle, base_dir=dst_dir, overwrite_local_paths=False)
    assert res == {"music_downloader_prefs.json": 2}
    restored_mp = json.loads((dst_dir / "music_downloader_prefs.json").read_text(encoding="utf-8"))
    assert "download_dir" not in restored_mp
    assert restored_mp["default_quality"] == "lossless"

    # Forbidden files & schema v1-v3 compatibility stay intact
    for bad_name in ("browser_bridge.json", "db_cache_state.json", "cnhifi_account.bin"):
        with pytest.raises(ValueError):
            config_backup.import_config_bundle(
                {"app": "COZONE", "schema": 3, "files": {bad_name: {"x": 1}}},
                tmp_path / "never_created",
            )
    assert not (tmp_path / "never_created").exists()

    for schema_ver in (1, 2, 3):
        b = {
            "app": LEGACY_APP_NAME if schema_ver == 1 else "COZONE",
            "files": {"settings.json": {"theme": "obsidian"}},
        }
        if schema_ver > 1:
            b["schema"] = schema_ver
        out_dir = tmp_path / f"compat_v{schema_ver}"
        assert config_backup.import_config_bundle(b, base_dir=out_dir) == {"settings.json": 1}


# ====================================================================== 2. Diagnostics Legacy-Optional music_library.db


def test_diagnostics_fresh_v126_profile_treats_music_library_db_as_legacy_optional(tmp_path: Path) -> None:
    app = tmp_path / "fresh_v130_profile"
    app.mkdir()

    # Fresh v1.2.6+ / v1.3.0 profile: active DBs exist, retired music_library.db does NOT exist
    active_dbs = (
        "library.db",
        "cinema_state.db",
        "comic_state.db",
        "ebook_library.db",
        "resource_results.sqlite3",
        "bulk_queue.sqlite3",
    )
    for fname in active_dbs:
        _create_wal_db(app / fname, f"ok_{fname}")

    # Seed music_downloader_prefs.json with private dir & music_download_history.json (must never be bundled)
    private_dl_dir = r"D:\PrivateMusicVault\LosslessCollection"
    (app / "music_downloader_prefs.json").write_text(
        json.dumps({"download_dir": private_dl_dir, "default_quality": "hires"}),
        encoding="utf-8",
    )
    (app / "music_download_history.json").write_text(
        json.dumps([{"title": "SECRET_HISTORY_TRACK_999"}]),
        encoding="utf-8",
    )
    (app / "logs").mkdir()
    (app / "logs" / "app.log").write_text(
        f"12:00:00 [info] saved track to {private_dl_dir}\\song.flac\n",
        encoding="utf-8",
    )
    (app / "logs" / "music_download_history.json").write_text('{"secret":"SECRET_HISTORY_TRACK_999"}', encoding="utf-8")

    health = diagnostics.collect_subsystem_health(app)

    # Read-only guarantee: must NEVER create music_library.db on fresh profile
    assert not (app / "music_library.db").exists()

    assert "music_library.db" in diagnostics.NEVER_NAMES
    assert "music_download_history.json" in diagnostics.NEVER_NAMES
    assert diagnostics.never_bundled("music_library.db") is True
    assert diagnostics.never_bundled("music_library.db-wal") is True
    assert diagnostics.never_bundled("music_download_history.json") is True

    assert health["existing_count"] == 6
    assert health["healthy_count"] == 6
    assert health["unhealthy_count"] == 0
    assert health["active_subsystem_count"] == 6
    assert health["legacy_optional_dbs"] == ["music_library.db"]
    assert health["legacy_optional_present_count"] == 0
    assert health["legacy_optional_absent_count"] == 1

    music_entry = health["databases"]["music_library.db"]
    assert music_entry["exists"] is False
    assert music_entry["ok"] is True
    assert music_entry["legacy_optional"] is True
    assert music_entry["retired"] is True
    assert music_entry["status"] == "legacy_optional"
    assert music_entry["quick_check"] == "legacy_optional"

    # Active DBs keep legacy_optional=False
    for fname in active_dbs:
        assert health["databases"][fname]["legacy_optional"] is False
        assert health["databases"][fname]["status"] == "ok"

    # Diagnostics bundle includes clean subsystem_health.json and scrubs private download_dir & history
    bundle_zip = diagnostics.build_bundle(tmp_path / "diag_out", app_dir=app, settings_dict={})
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        names = zf.namelist()
        assert "subsystem_health.json" in names
        assert not any("music_library.db" in n.lower() for n in names)
        assert not any("music_download_history" in n.lower() for n in names)
        for n in names:
            blob = zf.read(n)
            assert b"SECRET_HISTORY_TRACK_999" not in blob
            assert b"PrivateMusicVault" not in blob
        sub = json.loads(zf.read("subsystem_health.json").decode("utf-8"))
        assert sub["databases"]["music_library.db"]["status"] == "legacy_optional"
        assert sub["unhealthy_count"] == 0


def test_diagnostics_legacy_profile_checks_present_music_library_db_readonly(tmp_path: Path) -> None:
    app = tmp_path / "legacy_profile"
    app.mkdir()
    music_db = app / "music_library.db"
    _create_wal_db(music_db, "SECRET_LEGACY_TRACK_777")

    before_stat = music_db.stat()
    health = diagnostics.collect_subsystem_health(app)
    after_stat = music_db.stat()
    assert (after_stat.st_mtime_ns, after_stat.st_size) == (before_stat.st_mtime_ns, before_stat.st_size)

    m_ok = health["databases"]["music_library.db"]
    assert m_ok["exists"] is True
    assert m_ok["ok"] is True
    assert m_ok["quick_check"] == "ok"
    assert m_ok["status"] == "legacy_ok"
    assert m_ok["legacy_optional"] is True
    assert health["legacy_optional_present_count"] == 1
    assert health["legacy_optional_absent_count"] == 0
    assert "SECRET_LEGACY_TRACK_777" not in json.dumps(health, ensure_ascii=False)

    # Corrupt legacy music_library.db is detected read-only without modifying bytes
    music_db.write_bytes(b"CORRUPT_LEGACY_MUSIC_DB_" * 16)
    corrupt_snapshot = music_db.read_bytes()
    health_bad = diagnostics.collect_subsystem_health(app)
    m_bad = health_bad["databases"]["music_library.db"]
    assert m_bad["exists"] is True
    assert m_bad["ok"] is False
    assert m_bad["quick_check"].startswith("error:")
    assert m_bad["status"] == "legacy_error"
    assert health_bad["unhealthy_count"] == 1
    assert music_db.read_bytes() == corrupt_snapshot


# ====================================================================== 3. Control Center Alignment & Dual-Theme Audit


def test_control_center_removes_stale_4theme_and_retired_music_player_copy() -> None:
    pcc_path = REPO_ROOT / "cozone" / "gui" / "studio" / "page_control_center.py"
    src = pcc_path.read_text(encoding="utf-8")

    # Zero stale 4-theme keys or retired CNHiFi / music-player copy
    for stale in ("midnight", "warm_paper", "cnhifi", "音乐收藏", "收藏歌单", "音乐队列"):
        assert stale not in src.lower(), f"Stale copy {stale!r} still in page_control_center.py"
    assert not re.search(r'["\']paper["\']', src), "Stale 'paper' theme literal still in page_control_center.py"

    # Backup section labels expose new music downloader prefs & custom sources
    assert "music_downloader_prefs.json" in ControlCenterPage._BACKUP_SECTION_LABELS
    assert "custom_music_sources.json" in ControlCenterPage._BACKUP_SECTION_LABELS
    assert ControlCenterPage._SUBSYSTEM_DB_LABELS["music_library.db"] == "旧版音乐库"


def test_control_center_static_hygiene_and_tooltips_at_most_20_chars() -> None:
    needles = privacy_gate.words()
    for path in (*OWNED_PROD_FILES, Path(__file__).resolve()):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF in {path.name}"
        src = raw.decode("utf-8")
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {path.name}"

    pcc_src = (REPO_ROOT / "cozone" / "gui" / "studio" / "page_control_center.py").read_text(encoding="utf-8")
    assert FORBIDDEN_DISCLOSURE_RE.findall(pcc_src) == []
    assert re.findall(r"#[0-9a-fA-F]{3,8}\b", pcc_src) == []

    tree = ast.parse(pcc_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip" and node.args:
            arg = node.args[-1]
            cands: list[str] = []
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                cands.append(arg.value)
            elif isinstance(arg, ast.IfExp):
                for branch in (arg.body, arg.orelse):
                    if isinstance(branch, ast.Constant) and isinstance(branch.value, str):
                        cands.append(branch.value)
            for tip in cands:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip > 20 chars at L{node.lineno}: {tip!r}"


def test_control_center_dual_theme_layout_legacy_optional_badge_and_wcag_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app()
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import studio_visual_audit  # type: ignore[import-not-found]

    host, app_root, _cache_root, _out_root = _make_isolated_host(tmp_path, monkeypatch)
    studio_theme.apply("obsidian", app=app, accent="cobalt", reduced_motion=True, motion_feel="reduced")
    # Seed active DBs only (fresh v1.2.6+ profile: NO music_library.db)
    for fname in ("library.db", "cinema_state.db", "ebook_library.db"):
        _create_wal_db(app_root / fname, "active_ok")

    cc = ControlCenterPage(host)
    try:
        assert [sw.theme_val for sw in cc._theme_swatches] == ["system", "dark", "light"]
        assert [cc.theme_combo.itemData(i) for i in range(cc.theme_combo.count())] == ["system", "dark", "light"]

        # Legacy theme normalization still maps cleanly to 2-theme swatches
        for legacy_val, want in (("midnight", "dark"), ("obsidian", "dark"), ("paper", "light"), ("soft_sand", "light")):
            s = Settings()
            s.theme = legacy_val
            cc._populate_widgets_from(s)
            assert cc.theme_combo.currentData() == want

        cc.resize(1260, 830)
        cc.show()
        cc.select_tab("health")
        import time as _time
        h_deadline = _time.perf_counter() + 5.0
        while _time.perf_counter() < h_deadline:
            _flush(app, 2)
            if cc._health_worker is None and "正在" not in cc.subsystem_health_lbl.text():
                break
            _time.sleep(0.01)

        # Fresh profile displays legacy-optional badge cleanly (never degraded/error)
        badges = [b.text() for b in cc.findChildren(StatusBadge)]
        assert "旧版音乐库 · 旧版可选" in badges
        assert "异常" not in cc.subsystem_health_lbl.text()

        # Verify every live widget tooltip on ControlCenterPage is <= 20 non-whitespace chars
        for w in cc.findChildren(QWidget):
            tip = (w.toolTip() or "").strip()
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Runtime tooltip > 20 chars on {w.objectName()}: {tip!r}"

        # Dual-theme WCAG >= 4.5:1 contrast, zero overlap, zero clip audit at 1260x830
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True, motion_feel="reduced")
            for tab_key in ("general", "health"):
                cc.select_tab(tab_key)
                _flush(app, 5)
                res = studio_visual_audit.audit_widget_tree(
                    cc,
                    page=f"control:{tab_key}",
                    theme=theme_name,
                    theme_mode="hot_switch",
                    size_label="1260x830",
                    dpi_scale=1.0,
                )
                assert res["contrast_violations"] == [], f"{theme_name}/{tab_key}: {res['contrast_violations']}"
                assert res["overlap_violations"] == [], f"{theme_name}/{tab_key}: {res['overlap_violations']}"
                assert res["clip_violations"] == [], f"{theme_name}/{tab_key}: {res['clip_violations']}"
    finally:
        studio_theme.apply("obsidian", app=app, accent="cobalt")
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        host.shutdown()
        _flush(app)
