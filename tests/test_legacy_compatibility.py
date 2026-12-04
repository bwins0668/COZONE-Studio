"""Read legacy identifiers while writing the current identifiers."""
import json
import os
from types import SimpleNamespace

import pytest

from cozone.core import autostart, config_backup, data_migration, netdisk_search_store
from cozone.core.automation_rules import _PasswordVaultSecrets
from cozone.core.cnhifi_account import _Secrets as CnhifiSecrets
from cozone.core.legacy_names import (
    LEGACY_APP_NAME, LEGACY_CNHIFI_ENTROPY, LEGACY_PROXY_ENTROPY, LEGACY_RUN_VALUE,
    LEGACY_TRANSFER_ROOT, LEGACY_VAULT_ENTROPY, LEGACY_ZLIB_ENTROPY, TRANSFER_ROOT, legacy_schema,
)
from cozone.core.proxy_secrets import DPAPISecrets, ProxySecretError
from cozone.core.zlib_account import _Secrets as ZlibSecrets
from cozone.engines.baidu import BaiduResolver
from cozone.engines.quark import QuarkFamilyResolver
from cozone.gui import app


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
@pytest.mark.parametrize(("factory", "previous"), [(DPAPISecrets, LEGACY_PROXY_ENTROPY),
     (_PasswordVaultSecrets, LEGACY_VAULT_ENTROPY), (CnhifiSecrets, LEGACY_CNHIFI_ENTROPY),
     (ZlibSecrets, LEGACY_ZLIB_ENTROPY)])
def test_dpapi_reads_old_entropy_and_writes_new_entropy(factory, previous, tmp_path):
    class OldSecrets(DPAPISecrets):
        _entropy = previous

    legacy, current = OldSecrets(), factory()
    plaintext = b"isolated synthetic secret"
    encrypted = legacy.protect(plaintext)
    source = tmp_path / "legacy.dpapi"
    source.write_text(encrypted, encoding="ascii")
    assert current.unprotect(source.read_text(encoding="ascii")) == plaintext
    assert source.read_text(encoding="ascii") == encrypted
    rewritten = current.protect(plaintext)
    assert current.unprotect(rewritten) == plaintext
    with pytest.raises(ProxySecretError):
        legacy.unprotect(rewritten)


def test_old_backup_app_is_accepted_and_current_backup_uses_new_app(tmp_path):
    legacy = {"app": LEGACY_APP_NAME, "files": {"settings.json": {"max_tasks": 7}}}
    assert config_backup.import_config_bundle(legacy, tmp_path) == {"settings.json": 1}
    new = config_backup.export_config_bundle(tmp_path)
    assert new["app"] == "COZONE"
    assert new["files"]["settings.json"]["max_tasks"] == 7
    with pytest.raises(ValueError, match="无效"):
        config_backup.import_config_bundle({**legacy, "app": LEGACY_APP_NAME + "2"}, tmp_path)


def test_old_netdisk_source_schema_keeps_existing_validation():
    schema = netdisk_search_store.SOURCE_PACK_SCHEMA
    entry = {"id": "src_legacy", "name": "Legacy", "kind": "custom_json",
             "endpoint": "https://api.example.org/search?q={keyword}"}
    raw = json.dumps({"schema": legacy_schema(schema), "sources": [entry]}, ensure_ascii=False)
    result = netdisk_search_store.import_source_pack(raw)
    assert [source.id for source in result.sources] == ["src_legacy"]
    with pytest.raises(ValueError, match="schema"):
        netdisk_search_store.import_source_pack(raw.replace(legacy_schema(schema), schema + "-invalid"))


def test_remote_folder_cleanup_matches_exact_names(monkeypatch):
    baidu = BaiduResolver.__new__(BaiduResolver)
    paths = []
    monkeypatch.setattr(baidu, "_delete", lambda path, _: paths.append(path))
    baidu.purge_temp_root("fake")
    assert paths == ["/" + TRANSFER_ROOT, "/" + LEGACY_TRANSFER_ROOT]

    quark = QuarkFamilyResolver.__new__(QuarkFamilyResolver)
    ids = []
    monkeypatch.setattr(quark, "cleanup", ids.append)
    monkeypatch.setattr(quark, "_root_directories", lambda: iter([
        (LEGACY_TRANSFER_ROOT + "2", "similar"), (LEGACY_TRANSFER_ROOT, "old"), (TRANSFER_ROOT, "new"),
        (TRANSFER_ROOT + " backup", "user"),
    ]))
    assert quark._transfer_root() == "new"
    quark.purge_temp_root()
    assert ids == ["new", "old"]
    monkeypatch.setattr(quark, "_root_directories", lambda: iter([(LEGACY_TRANSFER_ROOT, "old")]))
    monkeypatch.setattr(quark, "_mkdir", lambda parent, name: (parent, name))
    assert quark._transfer_root() == ("0", TRANSFER_ROOT)


@pytest.mark.parametrize("same_program", [True, False])
def test_autostart_removes_legacy_value_only_from_this_program(monkeypatch, tmp_path, same_program):
    from test_autostart import FakeWinreg

    registry = FakeWinreg()
    monkeypatch.setattr(autostart, "winreg", registry)
    monkeypatch.setattr(autostart.sys, "frozen", True, raising=False)
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    new = tmp_path / "app" / "COZONE.exe"
    monkeypatch.setattr(autostart.sys, "executable", str(new))
    owner = new if same_program else tmp_path / "unrelated" / "other.exe"
    with registry.CreateKeyEx(registry.HKEY_CURRENT_USER, autostart.RUN_KEY, 0, registry.KEY_SET_VALUE) as key:
        registry.SetValueEx(key, LEGACY_RUN_VALUE, 0, registry.REG_SZ, f'"{owner}" --tray')
    assert autostart.set_enabled(True)
    assert autostart.current_command() == f'"{new}" --tray'
    assert bool(autostart._registered(LEGACY_RUN_VALUE)) is not same_program


@pytest.mark.parametrize("signal", ["pipe", "lock", "mutex"])
def test_old_instance_refusal_prevents_migration(monkeypatch, signal):
    calls = []

    def record(name, result=None):
        def call(*_args):
            calls.append(name)
            return result
        return call

    legacy = SimpleNamespace(
        probe=record("pipe", {"answered": True} if signal == "pipe" else None),
        _lease=SimpleNamespace(lock_process=record("lock", 12 if signal == "lock" else 0),
                               mutex_exists=record("mutex", signal == "mutex")),
        send=record("show"),
    )
    monkeypatch.setattr(app, "SingleInstance", lambda *_: legacy)
    monkeypatch.setattr(app, "_ask_takeover", record("ask", False))
    monkeypatch.setattr(data_migration, "migrate_profile", record("copy"))
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    assert not app._prepare_profile(None, SimpleNamespace())
    assert calls == ["pipe", "lock", "mutex", "ask", "show"]


def test_external_profile_skips_all_migration_probes(monkeypatch):
    def forbidden(*_args):
        pytest.fail("an isolated external profile tried to migrate")

    monkeypatch.setenv("OG_EXTERNAL_TEST_PROFILE", "1")
    monkeypatch.setattr(app, "SingleInstance", forbidden)
    monkeypatch.setattr(data_migration, "migrate_profile", forbidden)
    assert app._prepare_profile(None, SimpleNamespace())
