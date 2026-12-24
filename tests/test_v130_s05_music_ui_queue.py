"""v1.3.0 S05 tests: Pure Aggregate Music Downloader 2.0 UI, Batch Toolbar, Templates, Persistent History & Source Latency."""
from __future__ import annotations

import json
from pathlib import Path
import re
from types import SimpleNamespace
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from cozone.core import aggregation_sources as S
from cozone.core import music_downloader as MD
from cozone.core.free_music_hub import FreeMusicTrack
from cozone.core.settings import Settings
from cozone.gui import aggregation_sources_dialog as D
from cozone.gui import qthreads
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_music import (
    MUSIC_NAMING_TEMPLATES,
    MusicDownloadHistoryStore,
    MusicHubPage,
    format_naming_template_preview,
    normalize_naming_template,
)
from cozone.gui.studio.theme import STUDIO_THEMES, TOKENS, studio_theme, wcag_contrast_ratio
from tools.studio_visual_audit import audit_widget_tree

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _flush(app: QApplication, n: int = 4) -> None:
    for _ in range(n):
        app.processEvents()


def _wait_until(app: QApplication, pred, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.012)
    app.processEvents()
    return bool(pred())


def _sample_mixed_tracks() -> tuple[FreeMusicTrack, ...]:
    return (
        FreeMusicTrack("qq:101", "qq", "101", "晴天", "周杰伦", "叶惠美", 269, "", "QQ音乐", "FLAC"),
        FreeMusicTrack("wy:202", "wy", "202", "十年", "陈奕迅", "黑白灰", 205, "", "网易云", "Hi-Res"),
        FreeMusicTrack("kg:303", "kg", "303", "海阔天空", "Beyond", "乐与怒", 326, "", "酷狗", "320k"),
        FreeMusicTrack("kw:404", "kw", "404", "渡口", "蔡琴", "民歌蔡琴", 248, "", "酷我", "DSD"),
        FreeMusicTrack("mg:505", "mg", "505", "红豆", "王菲", "唱游", 255, "", "咪咕", "128k"),
    )


def _make_isolated_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[StudioHost, MusicHubPage, Path]:
    app_root = tmp_path / "app_data"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(PM, "_cozone_app_dir", lambda: app_root)
    opts = Settings(out_dir=str(tmp_path / "dl"))
    host = StudioHost(opts)
    if hasattr(host, "_stop_all_timers"):
        host._stop_all_timers()
    page = MusicHubPage(host)
    page.set_download_dir(tmp_path / "music_out", persist=False)
    return host, page, app_root


# ---------------------------------------------------------------------------
# 1. Pure Aggregate Identity, Zero Hex Literals, LF/No-BOM Hygiene
# ---------------------------------------------------------------------------


def test_pure_aggregate_identity_zero_cnhifi_zero_hex_and_clean_lf() -> None:
    for rel in (
        "cozone/gui/studio/page_music.py",
        "cozone/gui/aggregation_sources_dialog.py",
    ):
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} must not have UTF-8 BOM"
        assert b"\r\n" not in raw, f"{rel} must use pure LF line endings"
        text = raw.decode("utf-8")
        assert re.findall(r"#[0-9a-fA-F]{6}\b", text) == [], f"{rel} contains hardcoded #RRGGBB hex color"

    page_text = (REPO_ROOT / "cozone/gui/studio/page_music.py").read_text(encoding="utf-8")
    assert "cnhifi" not in page_text.lower(), "page_music.py must have ZERO CNHiFi references"
    for forbidden_playback in ("QMediaPlayer", "QAudioOutput", "QVideoWidget", "play_track"):
        assert forbidden_playback not in page_text, f"page_music.py must not contain playback symbol {forbidden_playback}"


# ---------------------------------------------------------------------------
# 2. Compact Batch Selection Toolbar (全选本页 / 仅选无损 / 反选 / 批量下载所选)
# ---------------------------------------------------------------------------


def test_batch_selection_toolbar_actions_and_selective_download(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracks = _sample_mixed_tracks()

    def _fake_search(q_or_src, q=None, *, on_first_wave=None, **_kw):
        query = q if q is not None else q_or_src
        if callable(on_first_wave):
            on_first_wave(tracks[:2])
        return MD.MusicSearchResult(
            source="aggregate",
            query=query,
            tracks=tracks,
            source_counts={"qq": 1, "wy": 1, "kg": 1, "kw": 1, "mg": 1},
        )

    enqueued_ids: list[str] = []

    monkeypatch.setattr(MD, "search_music", _fake_search)
    host, page, _app_root = _make_isolated_page(tmp_path, monkeypatch)
    monkeypatch.setattr(
        page._queue,
        "enqueue",
        lambda tr, **kw: enqueued_ids.append(tr.track_id) or f"task_{tr.track_id}",
    )
    try:
        page.resize(1160, 740)
        page.show()
        _flush(qapp)
        assert page.batch_toolbar.isHidden()

        page.search_keyword("华语精选")
        assert _wait_until(qapp, lambda: len(page._track_rows) == 5, timeout_s=3.0)
        assert not page.batch_toolbar.isHidden()
        assert page.select_all_btn.text() == "全选本页"
        assert page.select_lossless_btn.text() == "仅选无损"
        assert page.invert_select_btn.text() == "反选"
        assert page.batch_dl_btn.text() == "批量下载所选"

        # 1. 全选本页 -> selects all 5
        page.select_all_btn.click()
        _flush(qapp)
        assert set(page.selected_track_ids()) == {"qq:101", "wy:202", "kg:303", "kw:404", "mg:505"}
        assert page.select_all_btn.text() == "取消全选"
        assert "批量下载 (5)" in page.batch_dl_btn.text()

        # 2. 仅选无损 -> selects only FLAC / Hi-Res / DSD (3 tracks)
        page.select_lossless_btn.click()
        _flush(qapp)
        assert set(page.selected_track_ids()) == {"qq:101", "wy:202", "kw:404"}
        assert "批量下载 (3)" in page.batch_dl_btn.text()

        # 3. 反选 -> inverts to only lossy 320k / 128k (2 tracks)
        page.invert_select_btn.click()
        _flush(qapp)
        assert set(page.selected_track_ids()) == {"kg:303", "mg:505"}
        assert "批量下载 (2)" in page.batch_dl_btn.text()

        # 4. 批量下载所选 -> enqueues ONLY the 2 selected tracks
        page.batch_dl_btn.click()
        _flush(qapp)
        assert enqueued_ids == ["kg:303", "mg:505"]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 3. Naming Templates & Lyrics Prefs Atomic Persistence + Wave-2 Hook
# ---------------------------------------------------------------------------


def test_naming_template_and_lyrics_prefs_persist_across_restart_and_wave2_hook(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert tuple(k for k, _ in MUSIC_NAMING_TEMPLATES) == (
        "artist_title",
        "title_artist",
        "album_numbered",
    )
    assert normalize_naming_template("unknown") == "artist_title"

    tr = _sample_mixed_tracks()[0]
    assert format_naming_template_preview(tr, "artist_title") == "周杰伦 - 晴天.flac"
    assert format_naming_template_preview(tr, "title_artist") == "晴天 - 周杰伦.flac"
    assert format_naming_template_preview(tr, "album_numbered", track_number=3) == "周杰伦/叶惠美/03 - 晴天.flac"

    host1, page1, app_root = _make_isolated_page(tmp_path, monkeypatch)
    try:
        assert page1.template_combo.count() == 3
        assert page1.naming_template() == "artist_title"
        assert page1.save_lrc_sidecar() is False
        assert page1.embed_lyrics() is True

        # Change prefs via UI controls
        idx = page1.template_combo.findData("album_numbered")
        assert idx >= 0
        page1.template_combo.setCurrentIndex(idx)
        page1.lrc_sidecar_chk.setChecked(True)
        page1.embed_lyrics_chk.setChecked(False)
        _flush(qapp)

        prefs_file = app_root / "music_downloader_prefs.json"
        assert prefs_file.is_file()
        assert list(app_root.glob("*.tmp")) == [], "Atomic write must leave zero temp files"
        saved = json.loads(prefs_file.read_text(encoding="utf-8"))
        assert saved["naming_template"] == "album_numbered"
        assert saved["save_lrc_sidecar"] is True
        assert saved["embed_lyrics"] is False

        # Verify Wave-2 graceful kwargs forwarding when enqueue accepts **kwargs
        captured: dict[str, object] = {}

        def _wave2_enqueue(track, **kw):
            captured["track"] = track
            captured.update(kw)
            return "w2_task_1"

        monkeypatch.setattr(page1._queue, "enqueue", _wave2_enqueue)
        tid = page1._enqueue_track(tr, "lossless", track_number=4)
        assert tid == "w2_task_1"
        assert captured["naming_template"] == "album_numbered"
        assert captured["track_number"] == 4
        assert captured["save_lrc_sidecar"] is True
        assert captured["embed_lyrics"] is False
    finally:
        page1.shutdown()
        page1.close()
        page1.deleteLater()
        host1.shutdown()
        _flush(qapp)

    # Restart simulation: brand-new MusicHubPage loads saved prefs cleanly
    host2, page2, _ = _make_isolated_page(tmp_path, monkeypatch)
    try:
        assert page2.naming_template() == "album_numbered"
        assert page2.template_combo.currentData() == "album_numbered"
        assert page2.save_lrc_sidecar() is True
        assert page2.lrc_sidecar_chk.isChecked() is True
        assert page2.embed_lyrics() is False
        assert page2.embed_lyrics_chk.isChecked() is False
    finally:
        page2.shutdown()
        page2.close()
        page2.deleteLater()
        host2.shutdown()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. Collapsible Download Queue & Persistent History (200 Cap, Restart, Actions)
# ---------------------------------------------------------------------------


def test_history_store_atomic_write_and_200_item_cap(tmp_path: Path) -> None:
    hist_path = tmp_path / "music_download_history.json"
    store = MusicDownloadHistoryStore(lambda: hist_path, max_items=200)
    for i in range(215):
        store.upsert(
            {
                "record_id": f"rec_{i:03d}",
                "track_id": f"qq:{i}",
                "title": f"曲目 {i}",
                "artist": "歌手",
                "state": "completed" if i % 3 == 0 else ("failed" if i % 3 == 1 else "pending"),
                "saved_path": str(tmp_path / f"song_{i}.flac") if i % 3 == 0 else "",
            },
            persist=(i == 214),
        )
    assert len(store.records()) == 200
    assert store.records()[0]["record_id"] == "rec_214"
    assert store.records()[-1]["record_id"] == "rec_015"
    assert hist_path.is_file()
    assert list(tmp_path.glob("*.tmp")) == []

    reloaded = MusicDownloadHistoryStore(lambda: hist_path, max_items=200)
    assert len(reloaded.records()) == 200
    assert reloaded.records()[0]["record_id"] == "rec_214"


def test_persistent_history_survives_restart_with_retry_clear_and_locate(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracks = _sample_mixed_tracks()[:3]
    fail_once = {"kg:303": True}

    def _fake_download(track: FreeMusicTrack, *, dest_dir: Path, quality: str = "lossless", **_kw):
        if track.track_id == "kg:303" and fail_once["kg:303"]:
            fail_once["kg:303"] = False
            return MD.MusicDownloadResult(
                ok=False,
                source="aggregate",
                title=track.title,
                dest_dir=dest_dir,
                requested_quality=quality,
                error="上游节点临时超时",
            )
        out = Path(dest_dir) / f"{track.artist} - {track.title}.flac"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fLaC" + b"\x00" * 64)
        return MD.MusicDownloadResult(
            ok=True,
            source="aggregate",
            title=f"{track.artist} - {track.title}",
            saved_paths=(out,),
            dest_dir=dest_dir,
            requested_quality=quality,
            actual_quality=quality,
            quality_label="FLAC",
            codec="flac",
            source_label=track.source_label,
            total_bytes=out.stat().st_size,
        )

    monkeypatch.setattr(MD, "download_aggregated_track", _fake_download)

    # Session 1: 2 completed, 1 failed, plus 1 pending record persisted
    host1, page1, app_root = _make_isolated_page(tmp_path, monkeypatch)
    try:
        for idx, tr in enumerate(tracks):
            page1._enqueue_track(tr, "lossless", track_number=idx + 1)
        assert _wait_until(
            qapp,
            lambda: page1._queue.summary().done == 2 and page1._queue.summary().failed == 1,
            timeout_s=5.0,
        )
        # Also persist a pending interrupted record to verify all 3 states survive restart
        page1._history_store.upsert(
            {
                "record_id": "pending_interrupted_1",
                "track_id": "kw:404",
                "source": "kw",
                "rid": "404",
                "title": "渡口",
                "artist": "蔡琴",
                "album": "民歌蔡琴",
                "state": "pending",
                "stage_text": "等待恢复",
                "dest_dir": str(tmp_path / "music_out"),
            },
            persist=True,
        )
        hist_file = app_root / "music_download_history.json"
        assert hist_file.is_file()
        assert list(app_root.glob("*.tmp")) == []
    finally:
        page1.shutdown()
        page1.close()
        page1.deleteLater()
        host1.shutdown()
        _flush(qapp)

    # Session 2 (restart): records restored from disk; test toggle, locate, retry failed, clear completed
    revealed: list[Path] = []
    monkeypatch.setattr(PM, "_reveal_file_in_explorer", lambda p: revealed.append(Path(p)))

    host2, page2, _ = _make_isolated_page(tmp_path, monkeypatch)
    try:
        page2.resize(1160, 740)
        page2.show()
        _flush(qapp)

        recs = page2.history_records()
        states = {r["track_id"]: r["state"] for r in recs}
        assert states == {"qq:101": "completed", "wy:202": "completed", "kg:303": "failed", "kw:404": "pending"}
        assert not page2.queue_dock.isHidden()
        assert page2.history_panel.isHidden()

        # Toggle collapsible panel open & closed
        page2.history_toggle_btn.click()
        _flush(qapp)
        assert page2.is_history_panel_expanded() is True
        assert not page2.history_panel.isHidden()
        assert len(page2._history_rows) == 4

        # One-click 「定位文件」
        assert not page2.locate_latest_btn.isHidden()
        page2.locate_latest_btn.click()
        _flush(qapp)
        assert len(revealed) == 1 and revealed[0].exists()

        # One-click 「重试失败」 retries persisted failed kg:303 across restart!
        assert not page2.retry_failed_btn.isHidden()
        page2.retry_failed_btn.click()
        assert _wait_until(
            qapp,
            lambda: any(r["track_id"] == "kg:303" and r["state"] == "completed" for r in page2.history_records()),
            timeout_s=5.0,
        )

        # One-click 「清空已完成」 removes all 3 completed records, keeps pending record
        assert not page2.clear_completed_btn.isHidden()
        page2.clear_completed_btn.click()
        _flush(qapp)
        remaining = page2.history_records()
        assert len(remaining) == 1
        assert remaining[0]["track_id"] == "kw:404" and remaining[0]["state"] == "pending"

        # Collapse panel cleanly
        page2.queue_toggle_btn.click()
        _flush(qapp)
        assert page2.is_history_panel_expanded() is False
        assert page2.history_panel.isHidden()
    finally:
        page2.shutdown()
        page2.close()
        page2.deleteLater()
        host2.shutdown()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 5. Dual-Theme WCAG >= 4.5:1 Contrast & Zero Text Clipping (940x620 + 150%/200% DPI)
# ---------------------------------------------------------------------------


def test_music_page_wcag_contrast_and_zero_clipping_across_themes_sizes_and_dpi(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 5a. Static token-pair WCAG >= 4.5:1 check for both themes
    for theme_name in STUDIO_THEMES:
        tok = TOKENS[theme_name]
        pairs = (
            ("text", "bg"),
            ("text", "card"),
            ("text", "card2"),
            ("text", "input"),
            ("muted", "card"),
            ("muted", "card2"),
            ("accent", "accent_bg"),
            ("accent", "card"),
            ("accent_fg", "accent"),
            ("ok", "ok_bg"),
            ("ok", "card"),
            ("warn", "card"),
            ("warn", "card2"),
            ("err", "err_bg"),
            ("err", "card"),
            ("accent_fg", "ok"),
            ("accent_fg", "err"),
        )
        for fg_k, bg_k in pairs:
            ratio = wcag_contrast_ratio(tok[fg_k], tok[bg_k])
            assert ratio >= 4.5, f"{theme_name}: {fg_k}({tok[fg_k]}) on {bg_k}({tok[bg_k]}) = {ratio:.2f} < 4.5"

    # 5b. Live widget-tree audit across obsidian & alabaster at 940x620 & 1260x830 and 150%/200% DPI fonts
    host, page, _ = _make_isolated_page(tmp_path, monkeypatch)
    orig_font = QFont(qapp.font())
    try:
        tracks = _sample_mixed_tracks()
        page._all_tracks = list(tracks)
        page._recompute_source_counts()
        page._rebuild_visible_rows()
        page._history_store.upsert(
            {
                "record_id": "h1",
                "track_id": "qq:101",
                "title": "晴天",
                "artist": "周杰伦",
                "state": "completed",
                "quality_label": "FLAC",
                "stage_text": "已完成 FLAC · 28.4 MB",
                "saved_path": str(tmp_path / "晴天.flac"),
            },
            persist=True,
        )
        page._history_store.upsert(
            {
                "record_id": "h2",
                "track_id": "kg:303",
                "title": "海阔天空",
                "artist": "Beyond",
                "state": "failed",
                "quality_label": "320k",
                "stage_text": "节点响应超时",
            },
            persist=True,
        )
        page._refresh_history_ui()
        page.set_history_panel_expanded(True)
        page.show()

        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
            for w_px, h_px, dpi_scale in (
                (940, 620, 1.0),
                (940, 620, 1.5),
                (940, 620, 2.0),
                (1260, 830, 1.0),
            ):
                base_pt = orig_font.pointSizeF() if orig_font.pointSizeF() > 0 else 9.0
                # Simulate scaled font height proportional to 150%/200% DPI typography
                scaled_font = QFont(orig_font)
                scaled_font.setPointSizeF(round(base_pt * (1.0 if dpi_scale <= 1.0 else (1.15 if dpi_scale <= 1.5 else 1.25)), 1))
                qapp.setFont(scaled_font)
                page.resize(w_px, h_px)
                _flush(qapp, 6)

                report = audit_widget_tree(
                    page,
                    page="music",
                    theme=theme_name,
                    theme_mode="dark" if theme_name == "obsidian" else "light",
                    size_label=f"{w_px}x{h_px}",
                    dpi_scale=dpi_scale,
                )
                assert report["clip_violations"] == [], f"{theme_name} {w_px}x{h_px}@{dpi_scale}: {report['clip_violations']}"
                assert report["overlap_violations"] == [], f"{theme_name} {w_px}x{h_px}@{dpi_scale}: {report['overlap_violations']}"
                assert report["left_edge_clip_violations"] == [], (
                    f"{theme_name} {w_px}x{h_px}@{dpi_scale}: {report['left_edge_clip_violations']}"
                )
                assert report["contrast_violations"] == [], (
                    f"{theme_name} {w_px}x{h_px}@{dpi_scale}: {report['contrast_violations']}"
                )
    finally:
        qapp.setFont(orig_font)
        studio_theme.apply("obsidian", app=qapp)
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 6. AggregationSourcesDialog Latency Probe Badges & QingMusic music.json Feedback
# ---------------------------------------------------------------------------


def _row_for_id(dialog: D.AggregationSourcesDialog, source_id: str) -> int:
    for r in range(dialog.source_table.rowCount()):
        key = dialog.source_table.item(r, 0).data(Qt.UserRole)
        if isinstance(key, (tuple, list)) and len(key) == 2 and key[1] == source_id:
            return r
    raise AssertionError(f"Row not found for source_id={source_id}")


def test_aggregation_sources_dialog_latency_badges_and_qingmusic_import_feedback(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    store = S.SourceStore(tmp_path / "source-store")
    ok_src = S.validate_source(
        {
            "id": "custom_fast_api",
            "name": "快速公开音乐源",
            "kind": "music",
            "provider": "json",
            "enabled": True,
            "config": {
                "search_url": "https://fast.example.test/search?q={query}",
                "detail_url": "https://fast.example.test/detail/{id}",
            },
        },
        kind="music",
    )
    timeout_src = S.validate_source(
        {
            "id": "custom_timeout_api",
            "name": "超时测试音乐源",
            "kind": "music",
            "provider": "json",
            "enabled": True,
            "config": {
                "search_url": "https://slow.example.test/search?q={query}",
                "detail_url": "https://slow.example.test/detail/{id}",
            },
        },
        kind="music",
    )
    store.save(S.merge_sources(store.load(), [ok_src, timeout_src]))

    qing_payload = json.dumps(
        {
            "lines": [
                {
                    "id": "tx",
                    "name": "小Q源",
                    "enabled": True,
                    "searchApi": "searchMusic",
                    "detailApi": "musicDetail",
                    "levels": ["lossless", "hires"],
                },
                {
                    "id": "demo_extra",
                    "name": "待接入扩展源",
                    "enabled": True,
                    "searchApi": "searchMusic",
                    "detailApi": "musicDetail",
                    "levels": ["lossless"],
                },
            ]
        },
        ensure_ascii=False,
    ).encode("utf-8")

    def _fetch(url: str, **_kw):
        if "music.json" in url:
            return SimpleNamespace(url=url, body=qing_payload, content_type="application/json")
        if "slow.example.test" in url:
            raise TimeoutError("连接超时 timed out")
        if "fast.example.test/search" in url:
            body = json.dumps(
                {"items": [{"id": "t1", "title": "测试曲目", "creators": ["测试歌手"]}]},
                ensure_ascii=False,
            ).encode("utf-8")
            return SimpleNamespace(url=url, body=body, content_type="application/json")
        if "fast.example.test/detail/" in url:
            body = json.dumps(
                {
                    "options": [
                        {
                            "id": "opt1",
                            "url": "https://cdn.example.test/t1.flac",
                            "format": "flac",
                            "mime": "audio/flac",
                            "availability": "public",
                        }
                    ]
                },
                ensure_ascii=False,
            ).encode("utf-8")
            return SimpleNamespace(url=url, body=body, content_type="application/json")
        raise AssertionError(f"unexpected URL: {url}")

    dialog = D.AggregationSourcesDialog(None, kind="music", store=store, fetch=_fetch)
    results: list[object] = []
    dialog.check_finished.connect(results.append)
    try:
        # 1. Default latency badge is "未实测"
        assert dialog.source_table.columnCount() == 6
        assert dialog.source_table.horizontalHeaderItem(5).text() == "延迟"
        fast_row = _row_for_id(dialog, "custom_fast_api")
        slow_row = _row_for_id(dialog, "custom_timeout_api")
        assert dialog.source_table.item(fast_row, 5).text() == "未实测"
        assert dialog.source_table.item(slow_row, 5).text() == "未实测"
        assert dialog.latency_badge_for("custom_fast_api") == "未实测"

        # 2. Probe fast source -> "XX ms"
        dialog.probe_query_edit.setText("测试")
        dialog.source_table.selectRow(fast_row)
        dialog.check_button.click()
        assert _wait_until(qapp, lambda: len(results) == 1 and dialog._worker is None, timeout_s=4.0)
        fast_badge = dialog.source_table.item(fast_row, 5).text()
        assert re.fullmatch(r"\d+ ms", fast_badge), f"Expected 'XX ms', got {fast_badge!r}"
        assert dialog.latency_badge_for("custom_fast_api") == fast_badge
        assert fast_badge in dialog.selection_help_label.text()

        # 3. Probe timeout source -> "超时"
        dialog.source_table.selectRow(slow_row)
        dialog.check_button.click()
        assert _wait_until(qapp, lambda: len(results) == 2 and dialog._worker is None, timeout_s=4.0)
        slow_badge = dialog.source_table.item(slow_row, 5).text()
        assert slow_badge == "超时"
        assert dialog.latency_badge_for("custom_timeout_api") == "超时"
        assert "超时" in dialog.status_label.text()

        # 4. QingMusic music.json import preview & apply feedback
        dialog.url_edit.setText("https://sources.example.test/QingMusic/music.json")
        dialog.fetch_button.click()
        assert _wait_until(qapp, lambda: dialog._worker is None and dialog.pending_preview is not None, timeout_s=4.0)
        assert "青听 music.json" in dialog.preview_label.text()
        assert "已接通 1" in dialog.preview_label.text()
        assert "需配置 1" in dialog.preview_label.text()
        assert "青听 music.json" in dialog.status_label.text()

        dialog.apply_preview_button.click()
        _flush(qapp)
        assert dialog.has_unsaved_changes is True
        assert "青听 music.json" in dialog.status_label.text()
        assert "加入 1 条线路" in dialog.status_label.text()
    finally:
        dialog.reject()
        dialog.deleteLater()
        _wait_until(qapp, lambda: qthreads.orphans() == 0, timeout_s=4.0)
