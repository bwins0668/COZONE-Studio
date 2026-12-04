"""Contract tests for Studio 8.0 Wave 4 P8: Automation Engine, Password Vault, FFmpeg & Keyword Watch."""
from __future__ import annotations

import json
import os
import socket
from types import SimpleNamespace
import zipfile

from PySide6.QtWidgets import QApplication
import pytest

from cozone.core import automation_rules as AR
from cozone.core.automation_rules import (
    AutomationRule,
    AutomationRuleEngine,
    AutomationRuleStore,
    PasswordVaultEntry,
    PasswordVaultStore,
    TaskAutomationContext,
    default_automation_presets,
)
from cozone.core.diagnostics import NEVER_NAMES
from cozone.core.keyword_watch import KeywordWatch, KeywordWatchStore
from cozone.core.netdisk_search_models import NetdiskHit
from cozone.core.post_process import embed_audio_metadata, remux_to_mp4
from cozone.core.settings import Settings
from cozone.gui.studio.automation_dialog import AutomationRulesDialog, PasswordVaultDialog
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_subscriptions import SubscriptionsPage


def _app():
    return QApplication.instance() or QApplication([])


def test_p8_password_vault_masking_matching_and_diag_exclusion(tmp_path) -> None:
    vault = PasswordVaultStore(tmp_path)
    vault.remember("secret9988", label="ArchivePack", platform="lanzou", task_id="t_9", folder=str(tmp_path / "f1"))
    vault.remember("global_1234", label="General")

    redacted = vault.redacted_entries()
    assert len(redacted) == 2
    assert all("secret9988" not in r["masked_password"] for r in redacted)
    assert any(r["masked_password"].startswith("se***") for r in redacted)

    cands = vault.candidates_for(task_id="t_9", folder=str(tmp_path / "f1"), platform="lanzou")
    assert cands[0] == "secret9988"
    assert "global_1234" in cands
    assert "password_vault.json" in NEVER_NAMES


def test_p8_automation_rule_engine_dry_run_unpack_categorize_and_webhook(tmp_path) -> None:
    src_dir = tmp_path / "dl"
    src_dir.mkdir(parents=True, exist_ok=True)
    zp = src_dir / "tool_pkg.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("readme.txt", "studio80")

    sent_hooks = []
    engine = AutomationRuleEngine(
        base_dir=tmp_path,
        webhook_sender=lambda url, payload: (sent_hooks.append((url, payload)), (True, "HTTP 200"))[1],
    )
    presets = default_automation_presets()
    assert len(presets) >= 3

    rule_unpack = AutomationRule(
        id="r_unpack",
        name="Auto Unpack + Hook",
        enabled=True,
        platforms=("lanzou",),
        file_kinds=("archive",),
        actions=("auto_unpack", "webhook", "notify"),
        webhook_url="http://127.0.0.1:9999/hook",
    )
    ctx = TaskAutomationContext(
        task_id="t_zip",
        platform="lanzou",
        title="tool_pkg.zip",
        url="https://wwm.lanzn.com/i123",
        folder=str(src_dir),
        file_path=str(zp),
    )

    dry = engine.execute_task_done(ctx, rules=[rule_unpack], dry_run=True)
    assert dry.dry_run is True
    assert dry.matched_rules == ["r_unpack"]
    assert all(r.status == "dry_run" for r in dry.results)
    assert not sent_hooks

    live = engine.execute_task_done(ctx, rules=[rule_unpack], dry_run=False)
    assert live.matched_rules == ["r_unpack"]
    assert all(r.status == "ok" for r in live.results)
    assert (src_dir / "tool_pkg" / "readme.txt").is_file()
    assert len(sent_hooks) == 1 and sent_hooks[0][1]["task_id"] == "t_zip"

    # Categorize move
    pdf = src_dir / "book.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    rule_cat = AutomationRule(id="r_cat", name="Categorize", enabled=True, actions=("categorize_move",))
    cat_ctx = TaskAutomationContext(task_id="t_pdf", platform="generic", title="book.pdf", url="https://ex.com/b.pdf", file_path=str(pdf))
    cat_rep = engine.execute_task_done(cat_ctx, rules=[rule_cat], dry_run=False)
    assert cat_rep.results[0].status == "ok"
    assert (src_dir / "documents" / "book.pdf").is_file()


def test_p8_ffmpeg_progress_and_metadata_command_construction(tmp_path, monkeypatch) -> None:
    src_vid = tmp_path / "clip.mkv"
    src_vid.write_bytes(b"fake_mkv")
    seen_cmds = []
    pcts = []

    def _fake_popen(cmd, **kwargs):
        seen_cmds.append(cmd)
        # Write expected output file cleanly
        Path_out = cmd[-1]
        with open(Path_out, "wb") as fp:
            fp.write(b"ok")
        return SimpleNamespace(
            stdout=iter(["out_time_us=5000000\n", "progress=end\n"]),
            stderr=SimpleNamespace(read=lambda: ""),
            wait=lambda timeout=None: 0,
            kill=lambda: None,
        )

    monkeypatch.setattr("cozone.core.post_process.subprocess.Popen", _fake_popen)
    dst = remux_to_mp4(src_vid, ffmpeg_bin=__file__, duration_s=10.0, progress_cb=pcts.append)
    assert dst.name == "clip.mp4"
    assert "-progress" in seen_cmds[0]
    assert pcts == [0.5, 1.0]

    aud = tmp_path / "song.mp3"
    aud.write_bytes(b"ID3")
    updated = embed_audio_metadata(aud, title="MySong", artist="OmniArtist", ffmpeg_bin=__file__, progress_cb=pcts.append)
    assert updated == aud
    assert "-metadata" in seen_cmds[1] and "title=MySong" in seen_cmds[1]


def test_p8_dialogs_and_keyword_watch_auto_download(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    dlg = AutomationRulesDialog(base_dir=tmp_path)
    dlg._import_presets()
    assert dlg.rule_list.count() == len(default_automation_presets())
    dlg.name_edit.setText("ArchiveAuto")
    dlg._add_rule()
    assert len(AutomationRuleStore(tmp_path).load()) == len(default_automation_presets()) + 1
    dlg._run_dry_test()
    assert dlg.dryrun_badge.text()
    dlg.close()
    dlg.deleteLater()

    vdlg = PasswordVaultDialog(base_dir=tmp_path)
    assert vdlg.list_widget.count() == 1
    vdlg.close()
    vdlg.deleteLater()

    # KeywordWatch auto_download persistence & auto-admit on hit
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    host.set_paused(True)
    try:
        sub_page = SubscriptionsPage(host)
        sub_page._kw_store = KeywordWatchStore(tmp_path)
        w, created = sub_page._kw_store.add_keyword("StudioAutoPkg", auto_download=True)
        assert created and w.auto_download is True
        hit = NetdiskHit(platform="lanzou", title="StudioAutoPkg v2", url="https://wwm.lanzn.com/iauto1", source_name="local")
        updated = KeywordWatch(id=w.id, keyword=w.keyword, auto_download=True, new_hits=(hit.to_dict(),), seen_keys=(hit.key,))
        admitted = []
        monkeypatch.setattr(host, "admit_text", lambda line: (admitted.append(line), (1, 0, []))[1])
        sub_page._on_kw_checked(None, (updated, 1), None)
        assert admitted and "https://wwm.lanzn.com/iauto1" in admitted[0]
        sub_page.close()
        sub_page.deleteLater()
    finally:
        host.shutdown()
    assert os.path.basename(__file__)

def test_p8_password_vault_dpapi_envelope_roundtrip_and_legacy_migration(tmp_path) -> None:
    vault = PasswordVaultStore(tmp_path)
    assert vault.remember("secret_plain_77", label="Pack", platform="lanzou", task_id="t_enc", folder=str(tmp_path / "f1"))
    raw = (tmp_path / "password_vault.json").read_bytes()
    assert b"secret_plain_77" not in raw
    assert b'"marker": "dpapi-v1"' in raw
    loaded = vault.load()
    assert [e.password for e in loaded] == ["secret_plain_77"]

    legacy_payload = {
        "schema": 1,
        "entries": [{"id": "pv_legacy", "password": "legacy_plain_42", "label": "旧条目", "platform": "quark"}],
    }
    (tmp_path / "password_vault.json").write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")
    assert [e.password for e in vault.load()] == ["legacy_plain_42"]
    assert b"legacy_plain_42" in (tmp_path / "password_vault.json").read_bytes()  # legacy stays readable until saved

    assert vault.remember("brand_new_9", label="New")
    migrated = (tmp_path / "password_vault.json").read_bytes()
    assert b"legacy_plain_42" not in migrated and b"brand_new_9" not in migrated
    assert {e.password for e in vault.load()} == {"legacy_plain_42", "brand_new_9"}


def test_p8_password_vault_corrupt_store_is_quarantined_and_never_overwritten(tmp_path) -> None:
    path = tmp_path / "password_vault.json"
    path.write_text("{not valid json", encoding="utf-8")
    vault = PasswordVaultStore(tmp_path)
    with pytest.raises(AR.VaultError):
        vault.load()
    backup = tmp_path / "password_vault.json.bad"
    assert backup.is_file() and backup.read_text(encoding="utf-8") == "{not valid json"
    with pytest.raises(AR.VaultError):
        vault.remember("must_not_overwrite_1")
    assert path.read_text(encoding="utf-8") == "{not valid json"
    assert vault.redacted_entries() == []
    assert vault.candidates_for(task_id="t_any") == []


def test_p8_password_vault_remember_returns_save_result(tmp_path, monkeypatch) -> None:
    vault = PasswordVaultStore(tmp_path)
    monkeypatch.setattr(vault, "save", lambda entries: False)
    assert vault.remember("save_fail_pw") is False
    assert vault.remove("missing") is False


def test_p8_password_vault_candidates_are_scoped_and_bounded(tmp_path) -> None:
    vault = PasswordVaultStore(tmp_path)
    assert vault.remember("task_pw", task_id="t_hit")
    assert vault.remember("other_pw", task_id="t_other")
    assert vault.remember("folder_pw", folder=str(tmp_path / "f2"))
    assert vault.remember("plat_pw", platform="lanzou")
    assert vault.remember("global_pw")

    cands = vault.candidates_for(task_id="t_hit", folder=str(tmp_path / "f1"), platform="quark")
    assert "task_pw" in cands and "global_pw" in cands
    assert "other_pw" not in cands and "folder_pw" not in cands and "plat_pw" not in cands
    assert len(cands) <= AR.MAX_VAULT_CANDIDATES

    for idx in range(40):
        assert vault.remember(f"bulk_pw_{idx:03d}", task_id="t_hit")
    assert len(vault.candidates_for(task_id="t_hit")) <= AR.MAX_VAULT_CANDIDATES


def test_p8_password_vault_refuses_plaintext_when_dpapi_unavailable(tmp_path, monkeypatch) -> None:
    class _BrokenSecrets:
        def protect(self, value: bytes) -> str:
            raise RuntimeError("dpapi unavailable")

        def unprotect(self, value: str) -> bytes:
            raise RuntimeError("dpapi unavailable")

    monkeypatch.setattr(AR, "_PasswordVaultSecrets", _BrokenSecrets)
    vault = PasswordVaultStore(tmp_path)
    with pytest.raises(AR.VaultError):
        vault.save([PasswordVaultEntry(id="pv_x", password="plain_42")])
    assert not (tmp_path / "password_vault.json").exists()


def test_p8_password_vault_tampered_envelope_never_falls_back_to_ciphertext(tmp_path) -> None:
    path = tmp_path / "password_vault.json"
    path.write_text(json.dumps({
        "schema": 2,
        "entries": [{"id": "pv_x", "password": {"marker": "dpapi-v1", "protected": "AAAA"}}],
    }), encoding="utf-8")
    vault = PasswordVaultStore(tmp_path)
    with pytest.raises(AR.VaultError):
        vault.load()
    assert (tmp_path / "password_vault.json.bad").is_file()


def test_p8_webhook_validation_is_loopback_only(tmp_path, monkeypatch) -> None:
    def _fake_getaddrinfo(host, port, **kwargs):
        table = {
            "example.com": ("93.184.216.34",),
            "mixed.test": ("127.0.0.1", "10.0.0.5"),
            "localhost": ("127.0.0.1", "::1"),
        }
        if host not in table:
            raise socket.gaierror("name not resolved")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)) for ip in table[host]]

    monkeypatch.setattr(AR.socket, "getaddrinfo", _fake_getaddrinfo)
    for url in (
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0:8000/hook",
        "http://224.0.0.1/hook",
        "http://192.168.1.10/hook",
        "http://10.1.2.3/hook",
        "http://example.com/hook",
        "http://mixed.test/hook",
        "http://unresolvable.test/hook",
    ):
        with pytest.raises(ValueError):
            AR._validate_webhook_url(url)
    assert AR._validate_webhook_url("http://127.0.0.1:9999/hook") == "http://127.0.0.1:9999/hook"
    assert AR._validate_webhook_url("http://127.5.6.7:1/hook")
    assert AR._validate_webhook_url("http://[::1]:9999/hook")
    assert AR._validate_webhook_url("http://localhost:9999/hook")

    called: list[str] = []
    engine = AutomationRuleEngine(
        base_dir=tmp_path,
        webhook_sender=lambda url, payload: called.append(url) or (True, "HTTP 200"),
    )
    rule = AutomationRule(id="r_hook", name="Hook", enabled=True, actions=("webhook",), webhook_url="http://169.254.169.254/hook")
    ctx = TaskAutomationContext(task_id="t_hook", platform="generic", title="x", url="https://example.com/x")
    rep = engine.execute_task_done(ctx, rules=[rule])
    assert rep.results[0].status == "error" and not called


def test_p8_webhook_sender_disables_redirects(monkeypatch) -> None:
    calls: dict[str, object] = {}

    class _FakeSession:
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, **kwargs):
            calls.update(kwargs)
            calls["url"] = url
            return SimpleNamespace(status_code=204)

    import requests as _requests

    monkeypatch.setattr(_requests, "Session", lambda: _FakeSession())
    ok, msg = AR._default_webhook_sender("http://127.0.0.1:9/hook", {"event": "task_done"})
    assert ok is True and msg == "HTTP 204"
    assert calls.get("allow_redirects") is False

