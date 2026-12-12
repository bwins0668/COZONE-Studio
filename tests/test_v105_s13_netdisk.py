"""TDD tests for v1.0.5 S13: Netdisk atomic exports/store, preflight idempotent import,
real local probe separation, extraction-code propagation, and 4-theme WCAG contrast."""
from __future__ import annotations

import csv
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from cozone.core import input_analysis as IA
from cozone.core.netdisk_search_adapters import (
    extract_share_code,
    parse_custom_json_response,
    parse_detail_page_html,
    parse_discourse_response,
    parse_github_lanzou_response,
    parse_pansearch_html,
    parse_pansou_response,
    parse_rss_atom_response,
    parse_tg_channel_html,
    parse_wp_json_response,
    strip_code_fragment,
)
from cozone.core.netdisk_search_models import (
    ALL_SEARCH_PLATFORMS,
    VALIDITY_CHALLENGE,
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    NetdiskHit,
    NetdiskSource,
)
from cozone.core.netdisk_search_store import (
    SOURCE_PACK_SCHEMA,
    NetdiskSourceStore,
    atomic_write_validated_text,
    compute_source_pack_checksum,
    export_source_pack,
    preflight_merge_sources_json,
)
from cozone.core.netdisk_source_health import NetdiskSourceCircuitBreaker, NetdiskSourceHealth
from cozone.gui.studio import netdisk_search_widget as NSW
from cozone.gui.studio import netdisk_sources_dialog as NSD
from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget
from cozone.gui.studio.netdisk_sources_dialog import NetdiskHitTableModel, NetdiskSourcesDialog
from cozone.gui.studio.theme import STUDIO_THEMES, resolved_tokens, studio_theme


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _flush(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        app.processEvents()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rel_luminance(color: QColor | str) -> float:
    c = QColor(color) if isinstance(color, str) else color
    rgb = (c.red() / 255.0, c.green() / 255.0, c.blue() / 255.0)
    lin = [ch / 12.92 if ch <= 0.04045 else ((ch + 0.055) / 1.055) ** 2.4 for ch in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


# ====================================================================== 1. Atomic Store & Export Safety
def test_store_save_uses_fsync_and_preserves_bytes_on_enospc_and_permission_error(
    tmp_path: Path, monkeypatch
) -> None:
    store = NetdiskSourceStore(tmp_path)
    src_a = NetdiskSource(id="src_a", name="源A", kind="wp_json", endpoint="https://a.example/wp-json/wp/v2/posts")
    src_b = NetdiskSource(id="src_b", name="源B", kind="wp_json", endpoint="https://b.example/wp-json/wp/v2/posts")

    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)
    assert store.save([src_a], history=["initial"]) is True
    assert len(fsync_calls) >= 1
    assert store.last_error == ""
    orig_bytes = store.path.read_bytes()
    orig_sha = _sha256_file(store.path)
    assert not list(tmp_path.glob("*.tmp"))

    # Simulate ENOSPC on os.fsync
    def _enospc_fsync(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", _enospc_fsync)
    assert store.save([src_a, src_b], history=["updated"]) is False
    assert store.path.read_bytes() == orig_bytes
    assert _sha256_file(store.path) == orig_sha
    assert "磁盘" in store.last_error or "空间" in store.last_error
    assert not list(tmp_path.glob("*.tmp"))

    # Simulate PermissionError on os.replace
    monkeypatch.setattr(os, "fsync", real_fsync)

    def _perm_replace(_src, _dst) -> None:
        raise PermissionError(errno.EACCES, "Access is denied")

    monkeypatch.setattr(os, "replace", _perm_replace)
    assert store.save([src_a, src_b], history=["updated2"]) is False
    assert store.path.read_bytes() == orig_bytes
    assert _sha256_file(store.path) == orig_sha
    assert "权限" in store.last_error or "占用" in store.last_error
    assert not list(tmp_path.glob("*.tmp"))


def test_atomic_write_guards_protected_path_and_hardlink_via_dev_ino(tmp_path: Path) -> None:
    protected = tmp_path / "netdisk_sources.json"
    protected.write_text('{"schema": 4, "sources": []}', encoding="utf-8")
    orig_sha = _sha256_file(protected)

    hardlink = tmp_path / "alias_export.json"
    os.link(protected, hardlink)

    with pytest.raises(PermissionError, match="受保护"):
        atomic_write_validated_text(protected, '{"x": 1}', protected_paths=(protected,))
    with pytest.raises(PermissionError, match="受保护"):
        atomic_write_validated_text(hardlink, '{"x": 1}', protected_paths=(protected,))

    assert _sha256_file(protected) == orig_sha
    assert not list(tmp_path.glob("*.tmp"))


def test_widget_results_export_csv_json_txt_atomic_and_fault_safe(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    store = NetdiskSourceStore(tmp_path / "cfg")
    w = NetdiskSearchWidget(store=store)
    try:
        hits = [
            NetdiskHit(
                platform="quark",
                title="开源文档合集.pdf",
                url="https://pan.quark.cn/s/abc12345#/list/share",
                password="q123",
                size_text="24 MB",
                date_text="2026-12-01",
                source_id="s1",
                source_name="示例源",
            ),
            NetdiskHit(
                platform="baidu",
                title="工具包,含逗号",
                url="https://pan.baidu.com/s/1xyz9876",
                password="bd88",
                size_text="120 MB",
                date_text="2026-12-02",
                source_id="s1",
                source_name="示例源",
            ),
        ]
        w._all_hits = hits
        w._render_table()

        # CSV export
        csv_out = tmp_path / "results.csv"
        w.export_hits_to_file(csv_out, fmt="csv")
        rows = list(csv.reader(io.StringIO(csv_out.read_text(encoding="utf-8"))))
        assert len(rows) == 3
        assert "提取码" in rows[0]
        assert any("q123" in r and "pwd=q123#/list/share" in " ".join(r) for r in rows[1:])

        # JSON export
        json_out = tmp_path / "results.json"
        w.export_hits_to_file(json_out, fmt="json")
        parsed = json.loads(json_out.read_text(encoding="utf-8"))
        assert parsed["count"] == 2
        assert parsed["hits"][0]["password"] == "q123"

        # TXT export via dialog + ENOSPC fault injection preserving original file
        txt_out = tmp_path / "existing.txt"
        txt_out.write_text("SENTINEL-EXISTING-EXPORT-CONTENT\n", encoding="utf-8")
        orig_bytes = txt_out.read_bytes()
        orig_sha = _sha256_file(txt_out)

        alerts: list[tuple] = []
        monkeypatch.setattr(NSW, "studio_alert", lambda *a, **kw: alerts.append((a, kw)))
        monkeypatch.setattr(
            NSW.QFileDialog,
            "getSaveFileName",
            lambda *a, **kw: (str(txt_out), "文本链接 (*.txt)"),
        )
        real_fsync = os.fsync
        monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "disk full")))
        w._export_hits_dialog()
        assert txt_out.read_bytes() == orig_bytes
        assert _sha256_file(txt_out) == orig_sha
        assert alerts and alerts[-1][1].get("level") == "error"
        assert not list(tmp_path.glob("*.tmp"))

        # Restore fsync, then verify guard against overwriting store.path via hardlink
        monkeypatch.setattr(os, "fsync", real_fsync)
        assert store.save(store.load()) is True
        hl = tmp_path / "store_hardlink.json"
        os.link(store.path, hl)
        with pytest.raises(PermissionError, match="受保护"):
            w.export_hits_to_file(hl, fmt="json")
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app)


def test_sources_dialog_exports_and_save_atomic_fault_safe(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    store = NetdiskSourceStore(tmp_path / "cfg")
    store.save(store.load())
    dlg = NetdiskSourcesDialog(store)
    try:
        alerts: list[tuple] = []
        monkeypatch.setattr(NSD, "studio_alert", lambda *a, **kw: alerts.append((a, kw)))

        # 1. Happy-path JSON export & Source Pack export
        out_json = tmp_path / "sources_export.json"
        out_pack = tmp_path / "pack_export.json"
        monkeypatch.setattr(NSD.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_json), "JSON (*.json)"))
        dlg._export_json()
        assert json.loads(out_json.read_text(encoding="utf-8"))["sources"]

        monkeypatch.setattr(NSD.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_pack), "JSON (*.json)"))
        dlg._export_source_pack()
        pack_data = json.loads(out_pack.read_text(encoding="utf-8"))
        assert pack_data["schema"] == SOURCE_PACK_SCHEMA
        assert pack_data["sha256"] == compute_source_pack_checksum(pack_data["sources"])

        # 2. Fault-inject PermissionError on _export_json -> existing bytes & SHA-256 preserved
        sentinel_json = tmp_path / "keep_json.json"
        sentinel_json.write_text('{"sentinel": "json_v1"}', encoding="utf-8")
        sha_json = _sha256_file(sentinel_json)
        monkeypatch.setattr(NSD.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(sentinel_json), "JSON (*.json)"))
        monkeypatch.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(PermissionError("locked")))
        dlg._export_json()
        assert _sha256_file(sentinel_json) == sha_json
        assert alerts and "权限" in str(alerts[-1][0][2]) or "占用" in str(alerts[-1][0][2])
        assert not list(tmp_path.glob("*.tmp"))

        # 3. Fault-inject ENOSPC on _export_source_pack -> existing bytes & SHA-256 preserved
        sentinel_pack = tmp_path / "keep_pack.json"
        sentinel_pack.write_text('{"sentinel": "pack_v1"}', encoding="utf-8")
        sha_pack = _sha256_file(sentinel_pack)
        monkeypatch.setattr(NSD.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(sentinel_pack), "JSON (*.json)"))
        monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "no space")))
        alerts.clear()
        dlg._export_source_pack()
        assert _sha256_file(sentinel_pack) == sha_pack
        assert alerts and ("磁盘" in str(alerts[-1][0][2]) or "空间" in str(alerts[-1][0][2]))
        assert not list(tmp_path.glob("*.tmp"))

        # 4. _on_save failure must NOT close/accept dialog
        accepted = []
        monkeypatch.setattr(dlg, "accept", lambda: accepted.append(True))
        alerts.clear()
        dlg._on_save()
        assert accepted == []
        assert alerts and alerts[-1][1].get("level") == "error"
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush(app)


# ====================================================================== 2. Preflight Merge & Real-Probe Separation
def test_sources_dialog_json_import_preflight_isolates_malformed_and_idempotent_merge(
    tmp_path: Path, monkeypatch
) -> None:
    app = _app()
    store = NetdiskSourceStore(tmp_path)
    dlg = NetdiskSourcesDialog(store)
    try:
        orig_count = len(dlg._sources)
        orig_first = dlg._sources[0]
        mixed_payload = {
            "schema": 4,
            "sources": [
                # Valid brand-new source 1
                {
                    "id": "new_wp_1",
                    "name": "新软件站一",
                    "kind": "wp_json",
                    "endpoint": "https://soft1.example.org/wp-json/wp/v2/posts",
                    "enabled": True,
                },
                # Valid brand-new source 2
                {
                    "id": "new_rss_2",
                    "name": "新订阅源二",
                    "kind": "rss_atom_web",
                    "endpoint": "https://feed2.example.org/rss.xml",
                    "enabled": True,
                },
                # Valid update of existing source 0
                {
                    **orig_first.to_dict(),
                    "note": "已通过导入更新备注",
                },
                # Malformed 1: SSRF private IP
                {
                    "id": "evil_ssrf",
                    "name": "内网探测",
                    "kind": "custom_json",
                    "endpoint": "http://127.0.0.1:9999/secret",
                },
                # Malformed 2: unknown kind
                {
                    "id": "bad_kind",
                    "name": "非法类型",
                    "kind": "shell_exec",
                    "endpoint": "https://ok.example.org/api",
                },
                # Malformed 3: non-dict entry
                "not-a-source-object",
            ],
        }
        import_file = tmp_path / "mixed_import.json"
        import_file.write_text(json.dumps(mixed_payload, ensure_ascii=False), encoding="utf-8")

        alerts: list[tuple] = []
        monkeypatch.setattr(NSD, "studio_alert", lambda *a, **kw: alerts.append((a, kw)))
        monkeypatch.setattr(NSD.QFileDialog, "getOpenFileName", lambda *a, **kw: (str(import_file), "JSON (*.json)"))

        # First import: +2 added, 1 updated, 3 rejected; existing sources preserved!
        dlg._import_json()
        assert len(dlg._sources) == orig_count + 2
        assert any(s.id == "new_wp_1" for s in dlg._sources)
        assert any(s.id == "new_rss_2" for s in dlg._sources)
        assert any(s.id == orig_first.id and s.note == "已通过导入更新备注" for s in dlg._sources)
        assert not any(s.id in ("evil_ssrf", "bad_kind") for s in dlg._sources)
        assert "新增 2 / 更新 1 / 拒绝非法 3" in dlg.test_res_lbl.text()

        # Second import (idempotency): 0 added, 0 updated, 3 rejected!
        dlg._import_json()
        assert len(dlg._sources) == orig_count + 2
        assert "新增 0 / 更新 0 / 拒绝非法 3" in dlg.test_res_lbl.text()

        # Source pack import works cleanly without AttributeError
        pack_src = NetdiskSource(
            id="pack_added_1",
            name="校验源包新增源",
            kind="rss_atom_web",
            endpoint="https://pack.example.org/feed.xml",
        )
        pack_file = tmp_path / "valid_pack.json"
        pack_file.write_text(export_source_pack([pack_src]), encoding="utf-8")
        monkeypatch.setattr(NSD.QFileDialog, "getOpenFileName", lambda *a, **kw: (str(pack_file), "JSON (*.json)"))
        dlg._import_source_pack()
        assert any(s.id == "pack_added_1" for s in dlg._sources)

        # Corrupt JSON file must leave existing sources untouched
        before_snap = tuple(dlg._sources)
        bad_file = tmp_path / "broken.json"
        bad_file.write_text("{not valid json", encoding="utf-8")
        monkeypatch.setattr(NSD.QFileDialog, "getOpenFileName", lambda *a, **kw: (str(bad_file), "JSON (*.json)"))
        alerts.clear()
        dlg._import_json()
        assert tuple(dlg._sources) == before_snap
        assert alerts and alerts[-1][1].get("level") == "error"
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush(app)


def test_sources_dialog_separates_preset_state_from_real_local_probe_status(
    tmp_path: Path, monkeypatch
) -> None:
    app = _app()
    store = NetdiskSourceStore(tmp_path)
    health = NetdiskSourceHealth(tmp_path)
    cb = NetdiskSourceCircuitBreaker(health=health, fail_threshold=2, cooldown_seconds=300.0)
    dlg = NetdiskSourcesDialog(store, circuit_breaker=cb)
    try:
        # Initially unprobed: preset badge != real probe badge ("未实测")
        assert hasattr(dlg, "preset_state_badge")
        assert hasattr(dlg, "probe_status_badge")
        assert hasattr(dlg, "probe_detail_lbl")
        assert "预设" in dlg.preset_state_badge.text()
        assert dlg.probe_status_badge.text() == "未实测"
        assert dlg.probe_status_badge._role == "muted"
        assert "未实测" in dlg.list_widget.item(0).text()

        # Probe success via offline mocked search_netdisk_sources
        first_id = dlg._sources[0].id
        sample_hit = NetdiskHit(platform="quark", title="测试命中", url="https://pan.quark.cn/s/ok123456")

        def _ok_search(sources, kw, **kwargs):
            sid = sources[0].id
            if kwargs.get("circuit_breaker") is not None:
                kwargs["circuit_breaker"].record_success(sid, latency_ms=42)
            return (sample_hit,), {sid: {"state": "ok", "count": 1, "error": ""}}

        monkeypatch.setattr(NSD, "search_netdisk_sources", _ok_search)
        dlg._test_current_source()
        for _ in range(80):
            time.sleep(0.02)
            _flush(app, 2)
            if not dlg._workers:
                break
        assert dlg.probe_status_badge.text().startswith("本机实测 ")
        assert dlg.probe_status_badge.text().endswith(" ms")
        assert dlg.probe_status_badge._role == "ok"
        assert ":" in dlg.probe_detail_lbl.text()  # timestamp HH:MM:SS
        assert "实测" in dlg.list_widget.item(0).text()

        # Switch to second (unprobed) source -> still "未实测", switch back -> retains real probe result
        dlg.list_widget.setCurrentRow(1)
        assert dlg.probe_status_badge.text() == "未实测"
        dlg.list_widget.setCurrentRow(0)
        assert dlg.probe_status_badge.text().startswith("本机实测 ")

        # Probe failure on second source -> "验证失败" + reason summary + timestamp
        dlg.list_widget.setCurrentRow(1)

        def _fail_search(sources, kw, **kwargs):
            sid = sources[0].id
            err = "HTTP 503 Service Unavailable"
            if kwargs.get("circuit_breaker") is not None:
                kwargs["circuit_breaker"].record_failure(sid, error=err)
            return (), {sid: {"state": "error", "count": 0, "error": err}}

        monkeypatch.setattr(NSD, "search_netdisk_sources", _fail_search)
        dlg._test_current_source()
        for _ in range(80):
            time.sleep(0.02)
            _flush(app, 2)
            if not dlg._workers:
                break
        assert dlg.probe_status_badge.text() == "验证失败"
        assert dlg.probe_status_badge._role == "err"
        assert "HTTP 503" in dlg.probe_detail_lbl.text()
        assert ":" in dlg.probe_detail_lbl.text()
        assert "验证失败" in dlg.list_widget.item(1).text()

        # Reset cooldown returns probe status cleanly to 未实测
        dlg._clear_current_cooldown()
        assert dlg.probe_status_badge.text() == "未实测"
        assert dlg.cb_status_badge._role == "ok"
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush(app)


# ====================================================================== 3. Extraction Code Propagation
@pytest.mark.parametrize(
    ("raw_url", "context", "expected_code", "expected_clean"),
    [
        ("https://pan.baidu.com/s/1abc#提取码:x9y2", "", "x9y2", "https://pan.baidu.com/s/1abc"),
        ("https://pan.quark.cn/s/xyz#提取码=q1w2", "", "q1w2", "https://pan.quark.cn/s/xyz"),
        ("https://pan.quark.cn/s/xyz#提取码：ab34", "", "ab34", "https://pan.quark.cn/s/xyz"),
        ("https://pan.quark.cn/s/xyz#提取码cd56", "", "cd56", "https://pan.quark.cn/s/xyz"),
        ("https://pan.baidu.com/s/1abc?PWD=Mn78", "", "Mn78", "https://pan.baidu.com/s/1abc?PWD=Mn78"),
        ("https://pan.quark.cn/s/abc#/list/share?pwd=k9m2", "", "k9m2", "https://pan.quark.cn/s/abc#/list/share"),
        ("https://www.123pan.com/s/ab-cd#pwd=123456", "", "123456", "https://www.123pan.com/s/ab-cd"),
        ("https://pan.baidu.com/s/1abc", "链接分享 #提取码: 7788", "7788", "https://pan.baidu.com/s/1abc"),
    ],
)
def test_extract_share_code_and_strip_code_fragment(raw_url: str, context: str, expected_code: str, expected_clean: str) -> None:
    assert extract_share_code(raw_url, context) == expected_code
    assert strip_code_fragment(raw_url) == expected_clean


def test_all_adapters_propagate_hash_and_query_extraction_codes_without_cross_leak() -> None:
    src = NetdiskSource(id="test_src", name="测试源", kind="pansou_api", endpoint="https://example.org/api")

    # PanSou with #提取码 in URL and empty password field
    ps_hits = parse_pansou_response(
        {"data": {"merged_by_type": {"baidu": [{"url": "https://pan.baidu.com/s/1ps999#提取码:ps12", "password": "", "note": "资料"}]}}},
        src,
    )
    assert len(ps_hits) == 1
    assert ps_hits[0].password == "ps12"
    assert "#提取码" not in ps_hits[0].url

    # PanSearch __NEXT_DATA__ with #提取码
    nd_html = (
        '<script id="__NEXT_DATA__">'
        + json.dumps({
            "props": {"pageProps": {"data": {"data": [
                {"pan": "quark", "content": "名称：电子书\nhttps://pan.quark.cn/s/qk7788#提取码=qk88"}
            ]}}}
        })
        + "</script>"
    )
    nd_hits = parse_pansearch_html(nd_html, src)
    assert len(nd_hits) == 1 and nd_hits[0].password == "qk88" and "#提取码" not in nd_hits[0].url

    # WP JSON + Detail HTML + RSS + GitHub + Custom JSON
    wp_hits = parse_wp_json_response(
        [{"title": {"rendered": "工具"}, "content": {"rendered": '<a href="https://pan.baidu.com/s/1wp111#提取码:wp22">下载</a>'}}],
        src,
    )
    assert len(wp_hits) == 1 and wp_hits[0].password == "wp22" and "#提取码" not in wp_hits[0].url

    dt_hits = parse_detail_page_html(
        '<h1>详情页</h1><a href="https://pan.quark.cn/s/dt111#/list/share?pwd=dt33">链接</a>',
        src,
    )
    assert len(dt_hits) == 1 and dt_hits[0].password == "dt33" and dt_hits[0].url.endswith("#/list/share")

    tg_html = (
        '<div class="tgme_widget_message_wrap"><div class="tgme_widget_message_text">'
        'TG分享<br/>https://pan.baidu.com/s/1tg111#提取码=tg44</div></div>'
    )
    tg_hits = parse_tg_channel_html(tg_html, "chan", src)
    assert len(tg_hits) == 1 and tg_hits[0].password == "tg44" and "#提取码" not in tg_hits[0].url

    gh_hits = parse_github_lanzou_response(
        {"items": [{"full_name": "a/b", "description": "下载 https://wwa.lanzoum.com/iGh11#提取码:gh55"}]},
        src,
    )
    assert len(gh_hits) == 1 and gh_hits[0].password == "gh55" and "#提取码" not in gh_hits[0].url

    cj_hits = parse_custom_json_response(
        [{"url": "https://pan.quark.cn/s/cj11#提取码：cj66", "title": "自定义"}],
        src,
    )
    assert len(cj_hits) == 1 and cj_hits[0].password == "cj66" and "#提取码" not in cj_hits[0].url

    rss_xml = (
        "<rss><channel><item><title>RSS包</title>"
        "<description>https://pan.baidu.com/s/1rss11#提取码:rs77</description>"
        "</item></channel></rss>"
    )
    rss_hits = parse_rss_atom_response(rss_xml, src)
    assert len(rss_hits) == 1 and rss_hits[0].password == "rs77" and "#提取码" not in rss_hits[0].url

    # Discourse multi-link post must scope extraction codes per link (no cross-contamination!)
    disc_payload = {
        "topics": [{"id": 1, "title": "多网盘贴"}],
        "posts": [{
            "topic_id": 1,
            "cooked": (
                '<p>夸克：<a href="https://pan.quark.cn/s/d111">点此</a> 提取码：aa11</p>'
                '<p>百度：<a href="https://pan.baidu.com/s/1d222">点此</a> 密码：bb22</p>'
                '<p>阿里：<a href="https://www.alipan.com/s/d333">点此</a> 无需提取码</p>'
            ),
        }],
    }
    disc_hits = parse_discourse_response(disc_payload, src)
    by_p = {h.platform: h for h in disc_hits}
    assert by_p["quark"].password == "aa11"
    assert by_p["baidu"].password == "bb22"
    assert by_p["aliyun"].password == ""


def test_widget_copy_cell_click_sniff_and_capture_handoff_preserve_extraction_code(tmp_path: Path) -> None:
    app = _app()
    store = NetdiskSourceStore(tmp_path)
    w = NetdiskSearchWidget(store=store)
    try:
        hit_spa = NetdiskHit(
            platform="quark",
            title="SPA分片分享",
            url="https://pan.quark.cn/s/abc999#/list/share",
            password="q789",
            source_id="s1",
            source_name="源1",
        )
        hit_hash = NetdiskHit(
            platform="baidu",
            title="哈希码分享",
            url="https://pan.baidu.com/s/1hash888#提取码:bd56",
            password="",
            source_id="s1",
            source_name="源1",
        )
        w._all_hits = [hit_spa, hit_hash]
        w._render_table()

        # Table resolves and displays both codes
        codes = {w.table.item(r, 2).text() for r in range(w.table.rowCount())}
        assert codes == {"q789", "bd56"}

        # Click cell (col 2) copies resolved code even for hash-embedded hit
        hash_row = next(r for r in range(w.table.rowCount()) if w.table.item(r, 2).text() == "bd56")
        w._on_cell_clicked(hash_row, 2)
        assert QApplication.clipboard().text() == "bd56"

        # Copy selected lines round-trip through Capture (candidates_from_text) preserving fragment-safe ?pwd=
        w.table.selectAll()
        w._copy_selected()
        copied = QApplication.clipboard().text()
        assert "https://pan.quark.cn/s/abc999?pwd=q789#/list/share" in copied
        assert "提取码: q789" in copied
        assert "https://pan.baidu.com/s/1hash888?pwd=bd56" in copied
        assert "#提取码" not in copied
        cands = IA.candidates_from_text(copied, 1)
        cand_urls = {c.url for c in cands}
        assert "https://pan.quark.cn/s/abc999?pwd=q789#/list/share" in cand_urls
        assert "https://pan.baidu.com/s/1hash888?pwd=bd56" in cand_urls

        # Sniff handoff emits both signals with ?pwd= before fragment and code copied
        sniff_code_ev: list[tuple[str, str]] = []
        sniff_url_ev: list[str] = []
        w.open_in_sniff_with_code.connect(lambda u, p: sniff_code_ev.append((u, p)))
        w.open_in_sniff_requested.connect(lambda u: sniff_url_ev.append(u))

        spa_row = next(r for r in range(w.table.rowCount()) if w.table.item(r, 2).text() == "q789")
        w.table.clearSelection()
        w.table.selectRow(spa_row)
        w._open_selected_in_sniff()
        assert sniff_code_ev == [("https://pan.quark.cn/s/abc999?pwd=q789#/list/share", "q789")]
        assert sniff_url_ev == ["https://pan.quark.cn/s/abc999?pwd=q789#/list/share"]
        assert QApplication.clipboard().text() == "q789"

        # Download & Pick handoff normalize hash-embedded code into clean URL + password
        dl_ev: list[tuple] = []
        pick_ev: list[NetdiskHit] = []
        w.download_requested.connect(lambda items: dl_ev.append(items))
        w.pick_files_requested.connect(lambda h: pick_ev.append(h))

        w.table.clearSelection()
        w.table.selectRow(hash_row)
        w._download_selected()
        w._pick_selected_files()
        assert dl_ev and dl_ev[-1][0].password == "bd56"
        assert dl_ev[-1][0].url == "https://pan.baidu.com/s/1hash888?pwd=bd56"
        assert pick_ev and pick_ev[-1].password == "bd56"
        assert pick_ev[-1].url == "https://pan.baidu.com/s/1hash888?pwd=bd56"
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app)


# ====================================================================== 4. 4-Theme WCAG Contrast >= 4.5:1
def test_four_theme_wcag_contrast_and_apply_theme_binding(tmp_path: Path) -> None:
    app = _app()
    store = NetdiskSourceStore(tmp_path)
    store.record_history("开源工具")
    w = NetdiskSearchWidget(store=store)
    dlg = NetdiskSourcesDialog(store)
    orig_theme = studio_theme.name
    try:
        assert hasattr(w, "apply_theme") and callable(w.apply_theme)
        assert hasattr(dlg, "apply_theme") and callable(dlg.apply_theme)

        sample_hits = [
            NetdiskHit(
                platform=plat,
                title=f"测试资源 {plat}",
                url=f"https://example.org/{plat}/1",
                password="ab12" if idx % 2 == 0 else "",
                validity=(VALIDITY_VALID, VALIDITY_EXPIRED, VALIDITY_CHALLENGE, VALIDITY_UNKNOWN)[idx % 4],
                availability_tier=("L1", "L2", "L3", "L4")[idx % 4],
                source_id="s1",
                source_name="示例源",
            )
            for idx, plat in enumerate(ALL_SEARCH_PLATFORMS)
        ]
        model = NetdiskHitTableModel()
        model.set_entries(sample_hits, [], grouped=False)

        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            _flush(app, 2)
            toks = resolved_tokens(th, studio_theme.accent_key)
            row_bgs = (toks["surface"], toks["card"], toks["card2"])

            # Check every foreground color returned by NetdiskHitTableModel across all 16 platforms & states
            for row in range(model.rowCount()):
                for col in (0, 2, 5, 8):
                    fg = model.data(model.index(row, col), Qt.ForegroundRole)
                    if isinstance(fg, QColor):
                        for bg in row_bgs:
                            ratio = _contrast_ratio(fg, bg)
                            assert ratio >= 4.5, (
                                f"theme={th} row={row} ({sample_hits[row].platform}) col={col} "
                                f"fg={fg.name()} on bg={bg} contrast={ratio:.2f} < 4.5"
                            )

            # Check history chip button contrast on card2
            for btn_name in ("netdiskHistoryPickBtn", "netdiskHistoryDelBtn"):
                btn = w._history_bar.findChild(type(w.search_btn), btn_name)
                assert btn is not None
                qss = btn.styleSheet()
                assert toks["subtle"] not in qss, f"theme={th} {btn_name} still uses low-contrast subtle token"

            # Check NetdiskSourcesDialog list items foreground contrast on surface/card
            for row in range(dlg.list_widget.count()):
                it = dlg.list_widget.item(row)
                fg_col = it.foreground().color()
                for bg in (toks["surface"], toks["card"]):
                    ratio = _contrast_ratio(fg_col, bg)
                    assert ratio >= 4.5, f"theme={th} sources list row={row} fg={fg_col.name()} on {bg} contrast={ratio:.2f}"
    finally:
        studio_theme.apply(orig_theme, app=app)
        dlg.close()
        dlg.deleteLater()
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app)
