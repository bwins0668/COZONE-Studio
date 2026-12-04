"""COZONE v1.0.0 tests for macOS Keychain credential encryption & cross-platform db_credentials.

Covers:
1. POSIX / darwin import safety of ``cozone.core.proxy_secrets`` without ``ctypes.wintypes``.
2. Simulated ``darwin`` Keychain master-key lifecycle (``/usr/bin/security`` subprocess contract,
   zero shell, 5s timeout, zero secret leakage in exceptions/logs) + stdlib PBKDF2/HMAC-SHA256
   Encrypt-then-MAC AEAD round-trip across empty, short, and multi-KiB payloads.
3. Tamper detection (header, nonce, ciphertext, MAC tag, wrong entropy even under shared key).
4. Legacy entropy fallback on simulated ``darwin``.
5. Fail-closed refusal (never plaintext!) when Keychain or ``/usr/bin/security`` fails or on
   unsupported POSIX platforms.
6. POSIX ``restrict_acl`` symlink rejection, ``0o700``/``0o600`` modes, and ``os.getuid()`` check.
7. ``db_credentials.default_credentials_path()`` env isolation + macOS/Windows defaults, and
   full ``JavdbCredentialStore`` save/load/tamper/fail-closed on simulated ``darwin``.
8. Real Windows DPAPI round-trip & isolation on ``win32``.
"""
from __future__ import annotations

import base64
import builtins
import hashlib
import importlib.util
import json
import logging
from pathlib import Path
import subprocess
import sys
import traceback

import pytest

from cozone.core import db_credentials, proxy_secrets
from cozone.core.db_credentials import (
    CredentialStoreError,
    FILE_NAME,
    JavdbCredentialStore,
    JavdbCredentials,
    default_credentials_path,
)
from cozone.core.legacy_names import LEGACY_CNHIFI_ENTROPY, LEGACY_PROXY_ENTROPY, PROXY_ENTROPY
from cozone.core.proxy_secrets import (
    DPAPISecrets,
    KEYCHAIN_SECURITY_BIN,
    KEYCHAIN_SERVICE,
    KEYCHAIN_TIMEOUT_SEC,
    ProxySecretError,
    private_write,
    restrict_acl,
)

SYNTHETIC_USER = "macos_user@example.invalid"
SYNTHETIC_PASS = "synthetic-macos-secret-92e4b1"
SYNTHETIC_UUID = "synthetic-device-uuid-81c3a7"


class FakeMacKeychain:
    """In-memory mock for ``/usr/bin/security`` generic-password commands."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[list[str], dict[str, object]]] = []
        self.fail_mode: str | None = None

    def run(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        cmd = list(args)
        self.calls.append((cmd, dict(kwargs)))
        assert cmd[0] == KEYCHAIN_SECURITY_BIN
        assert kwargs.get("shell") is False
        assert kwargs.get("timeout") == KEYCHAIN_TIMEOUT_SEC
        assert kwargs.get("capture_output") is True
        assert kwargs.get("check") is False

        if self.fail_mode == "missing_bin":
            raise FileNotFoundError(2, "No such file or directory", KEYCHAIN_SECURITY_BIN)
        if self.fail_mode == "timeout":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=KEYCHAIN_TIMEOUT_SEC, output="secret-out")
        if self.fail_mode == "locked":
            return subprocess.CompletedProcess(cmd, returncode=36, stdout="", stderr="User interaction is not allowed.")

        subcmd = cmd[1]
        service = cmd[cmd.index("-s") + 1]
        account = cmd[cmd.index("-a") + 1]

        if subcmd == "find-generic-password":
            assert "-w" in cmd
            if (service, account) not in self.items:
                return subprocess.CompletedProcess(cmd, returncode=44, stdout="", stderr="Item not found")
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=self.items[(service, account)] + "\n", stderr="")

        if subcmd == "add-generic-password":
            assert "-U" in cmd
            w_idx = cmd.index("-w")
            hex_secret = cmd[w_idx + 1]
            if self.fail_mode == "write_denied":
                return subprocess.CompletedProcess(cmd, returncode=50, stdout="", stderr="Keychain write denied")
            self.items[(service, account)] = hex_secret
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        raise AssertionError(f"Unexpected security subcommand: {cmd}")


@pytest.fixture
def darwin_keychain(monkeypatch: pytest.MonkeyPatch) -> FakeMacKeychain:
    fake = FakeMacKeychain()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(proxy_secrets.subprocess, "run", fake.run)
    return fake


# ------------------------------------------------------------------ 1. Import guard


def test_import_proxy_secrets_without_wintypes_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Importing proxy_secrets on POSIX without ctypes.wintypes never fails."""
    real_import = builtins.__import__

    def _guarded_import(name: str, globals_=None, locals_=None, fromlist=(), level: int = 0):
        if name == "ctypes.wintypes" or (name == "ctypes" and fromlist and "wintypes" in fromlist):
            raise ImportError("wintypes unavailable on POSIX")
        return real_import(name, globals_, locals_, fromlist, level)

    spec = importlib.util.spec_from_file_location(
        "cozone.core._proxy_secrets_posix_import_check",
        Path(proxy_secrets.__file__),
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "cozone.core"
    monkeypatch.setattr(builtins, "__import__", _guarded_import)
    spec.loader.exec_module(mod)
    assert mod.wt is None


# ------------------------------------------------------------------ 2. Darwin Keychain AEAD round-trip


def test_darwin_keychain_roundtrip_and_cli_contract(darwin_keychain: FakeMacKeychain) -> None:
    backend = DPAPISecrets()
    expected_account = hashlib.sha256(PROXY_ENTROPY).hexdigest()[:24]

    ct1 = backend.protect(b"synthetic-proxy-secret-v100")
    ct2 = backend.protect(b"synthetic-proxy-secret-v100")
    # Random 16-byte nonce guarantees semantic security (distinct ciphertexts for identical plaintext).
    assert ct1 != ct2
    assert "synthetic" not in ct1

    assert (KEYCHAIN_SERVICE, expected_account) in darwin_keychain.items
    stored_hex = darwin_keychain.items[(KEYCHAIN_SERVICE, expected_account)]
    assert len(stored_hex) == 64
    assert len(bytes.fromhex(stored_hex)) == 32

    # First protect: find (miss) + add (store); second protect: find (hit) only!
    subcmds = [call[0][1] for call in darwin_keychain.calls]
    assert subcmds == ["find-generic-password", "add-generic-password", "find-generic-password"]

    assert backend.unprotect(ct1) == b"synthetic-proxy-secret-v100"
    assert backend.unprotect(ct2) == b"synthetic-proxy-secret-v100"


def test_darwin_keychain_empty_and_large_multikb_payloads(darwin_keychain: FakeMacKeychain) -> None:
    backend = DPAPISecrets()
    # Empty bytes round-trip
    empty_tok = backend.protect(b"")
    assert backend.unprotect(empty_tok) == b""

    # 96 KiB payload (far beyond /usr/bin/security -w CLI hex limits, handled by stdlib AEAD stream)
    large_payload = (b'{"node":"trojan://synthetic@example.invalid:443","idx":1}\n' * 1700)
    assert len(large_payload) > 96 * 1024
    large_tok = backend.protect(large_payload)
    assert backend.unprotect(large_tok) == large_payload


# ------------------------------------------------------------------ 3. Tamper & cross-entropy rejection


@pytest.mark.parametrize(
    "byte_offset",
    [
        0,   # magic header byte
        4,   # magic version byte
        7,   # 16-byte nonce byte
        22,  # ciphertext byte
        -1,  # final HMAC-SHA256 tag byte
        -16, # middle HMAC-SHA256 tag byte
    ],
)
def test_darwin_tampered_envelope_rejected(darwin_keychain: FakeMacKeychain, byte_offset: int) -> None:
    backend = DPAPISecrets()
    token = backend.protect(b"tamper-sensitive-payload-0123456789")
    raw = bytearray(base64.b64decode(token))
    idx = byte_offset if byte_offset >= 0 else len(raw) + byte_offset
    raw[idx] ^= 0x01
    mutated = base64.b64encode(bytes(raw)).decode("ascii")
    with pytest.raises(ProxySecretError):
        backend.unprotect(mutated)


def test_darwin_malformed_and_truncated_envelopes_rejected(darwin_keychain: FakeMacKeychain) -> None:
    backend = DPAPISecrets()
    backend.protect(b"seed-keychain")
    with pytest.raises(ProxySecretError):
        backend.unprotect("!!!not-base64!!!")
    with pytest.raises(ProxySecretError):
        backend.unprotect(base64.b64encode(b"short").decode("ascii"))
    with pytest.raises(ProxySecretError):
        backend.unprotect(base64.b64encode(b"WRONG" + b"\x00" * 64).decode("ascii"))


def test_darwin_cross_entropy_rejected_even_if_keychain_returns_same_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if two calls share a master key, PBKDF2 salt + HMAC AAD bind strictly to entropy."""
    fixed_hex = "a5" * 32

    def _constant_key_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, returncode=0, stdout=fixed_hex + "\n", stderr="")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(proxy_secrets.subprocess, "run", _constant_key_run)

    class _OtherPurposeSecrets(DPAPISecrets):
        _entropy = b"COZONE/other-purpose/v1"

    sealed = DPAPISecrets().protect(b"purpose-bound-secret")
    with pytest.raises(ProxySecretError):
        _OtherPurposeSecrets().unprotect(sealed)


# ------------------------------------------------------------------ 4. Legacy entropy fallback


def test_darwin_legacy_entropy_fallback_and_upgrade(darwin_keychain: FakeMacKeychain) -> None:
    class _LegacyProxySecrets(DPAPISecrets):
        _entropy = LEGACY_PROXY_ENTROPY

    class _CurrentCustomSecrets(DPAPISecrets):
        _entropy = b"COZONE/cnhifi-account/v1"
        _legacy_entropy = LEGACY_CNHIFI_ENTROPY

    class _OldCustomSecrets(DPAPISecrets):
        _entropy = LEGACY_CNHIFI_ENTROPY

    # Default proxy entropy legacy -> current
    old_proxy = _LegacyProxySecrets()
    cur_proxy = DPAPISecrets()
    old_blob = old_proxy.protect(b"legacy-proxy-secret")
    assert cur_proxy.unprotect(old_blob) == b"legacy-proxy-secret"
    upgraded_blob = cur_proxy.protect(b"legacy-proxy-secret")
    assert cur_proxy.unprotect(upgraded_blob) == b"legacy-proxy-secret"
    with pytest.raises(ProxySecretError):
        old_proxy.unprotect(upgraded_blob)

    # Subclass _legacy_entropy -> current
    old_custom = _OldCustomSecrets()
    cur_custom = _CurrentCustomSecrets()
    old_custom_blob = old_custom.protect(b"legacy-cnhifi-cookie")
    assert cur_custom.unprotect(old_custom_blob) == b"legacy-cnhifi-cookie"


# ------------------------------------------------------------------ 5. Fail-closed (never plaintext!)


@pytest.mark.parametrize("fail_mode", ["missing_bin", "timeout", "locked", "write_denied"])
def test_darwin_keychain_failures_fail_closed_without_leaking_secrets(
    darwin_keychain: FakeMacKeychain,
    fail_mode: str,
) -> None:
    darwin_keychain.fail_mode = fail_mode
    backend = DPAPISecrets()
    secret_payload = b"never-write-me-in-plaintext"
    with pytest.raises(ProxySecretError) as exc_info:
        backend.protect(secret_payload)

    formatted = "".join(traceback.format_exception(exc_info.type, exc_info.value, exc_info.tb))
    assert exc_info.value.__cause__ is None
    assert "secret-out" not in formatted
    assert secret_payload.decode("ascii") not in str(exc_info.value)
    assert secret_payload.decode("ascii") not in repr(exc_info.value)
    # Ensure no 64-char hex master key was leaked into traceback via TimeoutExpired.cmd
    for call_args, _ in darwin_keychain.calls:
        if "-w" in call_args and call_args.index("-w") + 1 < len(call_args):
            candidate = call_args[call_args.index("-w") + 1]
            if len(candidate) == 64:
                assert candidate not in formatted


def test_darwin_unprotect_missing_keychain_entry_does_not_create_key(darwin_keychain: FakeMacKeychain) -> None:
    valid_looking = base64.b64encode(b"CZKC1" + b"\x11" * 16 + b"\x22" * 8 + b"\x33" * 32).decode("ascii")
    with pytest.raises(ProxySecretError):
        DPAPISecrets().unprotect(valid_looking)
    assert darwin_keychain.items == {}
    # Tries current PROXY_ENTROPY then LEGACY_PROXY_ENTROPY, never calling add-generic-password!
    assert [c[0][1] for c in darwin_keychain.calls] == ["find-generic-password", "find-generic-password"]


def test_darwin_corrupted_keychain_hex_fails_closed(darwin_keychain: FakeMacKeychain) -> None:
    account = hashlib.sha256(PROXY_ENTROPY).hexdigest()[:24]
    darwin_keychain.items[(KEYCHAIN_SERVICE, account)] = "not-valid-hex"
    with pytest.raises(ProxySecretError):
        DPAPISecrets().protect(b"secret")


def test_unsupported_linux_platform_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(proxy_secrets.os, "name", "posix")
    with pytest.raises(ProxySecretError):
        DPAPISecrets().protect(b"secret")


# ------------------------------------------------------------------ 6. POSIX restrict_acl & ownership


def test_posix_restrict_acl_modes_symlink_and_uid_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    recorded_modes: list[tuple[Path, int]] = []
    real_chmod = Path.chmod

    def _spy_chmod(self: Path, mode: int, *, follow_symlinks: bool = True) -> None:
        recorded_modes.append((self, mode))
        real_chmod(self, mode)

    monkeypatch.setattr(Path, "chmod", _spy_chmod)

    target_dir = tmp_path / "secure_dir"
    target_file = target_dir / "cred.bin"
    private_write(target_file, b"encrypted-envelope")
    assert target_file.read_bytes() == b"encrypted-envelope"
    assert any(p == target_dir and mode == 0o700 for p, mode in recorded_modes)
    assert any(mode == 0o600 for _p, mode in recorded_modes)

    # Ownership check when os.getuid is available on POSIX: matching UID passes, mismatch raises!
    actual_uid = target_file.lstat().st_uid
    monkeypatch.setattr(proxy_secrets.os, "getuid", lambda: actual_uid, raising=False)
    restrict_acl(target_file)

    monkeypatch.setattr(proxy_secrets.os, "getuid", lambda: actual_uid + 999, raising=False)
    with pytest.raises(ProxySecretError, match="所有者"):
        restrict_acl(target_file)

    # Symlink rejection
    monkeypatch.setattr(proxy_secrets.os, "getuid", lambda: actual_uid, raising=False)
    monkeypatch.setattr(Path, "is_symlink", lambda _self: True)
    with pytest.raises(ProxySecretError):
        restrict_acl(target_file)


# ------------------------------------------------------------------ 7. db_credentials on simulated darwin


def test_default_credentials_path_cross_platform_and_env_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    # 1. LOCALAPPDATA / APPDATA env overrides always win first (even on darwin) for test isolation.
    monkeypatch.setattr(sys, "platform", "darwin")
    local_override = tmp_path / "iso_local"
    app_override = tmp_path / "iso_app"
    monkeypatch.setenv("LOCALAPPDATA", str(local_override))
    monkeypatch.setenv("APPDATA", str(app_override))
    assert default_credentials_path() == local_override / "COZONE" / "db-module" / FILE_NAME

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert default_credentials_path() == app_override / "COZONE" / "db-module" / FILE_NAME

    # 2. On darwin with env overrides unset -> ~/Library/Application Support/COZONE/db-module/javdb_credentials.bin
    monkeypatch.delenv("APPDATA", raising=False)
    assert default_credentials_path() == (
        fake_home / "Library" / "Application Support" / "COZONE" / "db-module" / FILE_NAME
    )

    # 3. On win32 with AppData/Local present under home -> ~/AppData/Local/COZONE/db-module/javdb_credentials.bin
    monkeypatch.setattr(sys, "platform", "win32")
    (fake_home / "AppData" / "Local").mkdir(parents=True)
    assert default_credentials_path() == (
        fake_home / "AppData" / "Local" / "COZONE" / "db-module" / FILE_NAME
    )


def test_javdb_credential_store_save_load_tamper_and_fail_closed_on_darwin(
    tmp_path: Path,
    darwin_keychain: FakeMacKeychain,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_home = tmp_path / "mac_home"
    fake_home.mkdir()
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    with caplog.at_level(logging.DEBUG):
        store = JavdbCredentialStore()
        assert store.path == fake_home / "Library" / "Application Support" / "COZONE" / "db-module" / FILE_NAME
        assert store.save_credentials(
            SYNTHETIC_USER,
            SYNTHETIC_PASS,
            device_uuid=SYNTHETIC_UUID,
            remember=True,
        ) is True

        raw_disk = store.path.read_bytes()
        assert SYNTHETIC_PASS.encode("utf-8") not in raw_disk
        assert SYNTHETIC_PASS[:10].encode("utf-8") not in raw_disk
        assert SYNTHETIC_UUID.encode("utf-8") not in raw_disk
        assert b'"token":null' in raw_disk

        loaded = store.load_credentials()
        assert loaded == JavdbCredentials(
            username=SYNTHETIC_USER,
            password=SYNTHETIC_PASS,
            device_uuid=SYNTHETIC_UUID,
            remember=True,
        )

        # Purpose-separated Keychain account for JavDB credentials vs proxy subscriptions
        javdb_account = hashlib.sha256(db_credentials._JavdbCredentialSecrets._entropy).hexdigest()[:24]
        assert (KEYCHAIN_SERVICE, javdb_account) in darwin_keychain.items

        # Tampering ciphertext causes load_credentials() to return None cleanly
        doc = json.loads(raw_disk.decode("utf-8"))
        tok_bytes = bytearray(base64.b64decode(doc["dpapi_password_blob"]["protected"]))
        tok_bytes[-1] ^= 0xFF
        doc["dpapi_password_blob"]["protected"] = base64.b64encode(bytes(tok_bytes)).decode("ascii")
        store.path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        assert store.load_credentials() is None

        assert store.forget() is True
        assert not store.path.exists()

    assert SYNTHETIC_PASS not in caplog.text
    assert SYNTHETIC_UUID not in caplog.text

    # Fail-closed when Keychain is locked/broken: raises CredentialStoreError and writes ZERO file!
    fail_dir = tmp_path / "fail_closed_store"
    darwin_keychain.fail_mode = "locked"
    broken_store = JavdbCredentialStore(store_dir=fail_dir)
    with pytest.raises(CredentialStoreError, match="拒绝明文写入"):
        broken_store.save_credentials(SYNTHETIC_USER, SYNTHETIC_PASS)
    assert not broken_store.path.exists()


# ------------------------------------------------------------------ 8. Real Windows DPAPI verification


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows DPAPI check")
def test_real_windows_dpapi_unchanged_and_green(tmp_path: Path) -> None:
    secrets_backend = DPAPISecrets()
    sealed = secrets_backend.protect(b"real-win32-dpapi-roundtrip-v100")
    assert secrets_backend.unprotect(sealed) == b"real-win32-dpapi-roundtrip-v100"

    store = JavdbCredentialStore(store_dir=tmp_path)
    assert store.save_credentials(SYNTHETIC_USER, SYNTHETIC_PASS, device_uuid=SYNTHETIC_UUID) is True
    assert SYNTHETIC_PASS.encode("utf-8") not in store.path.read_bytes()
    loaded = store.load_credentials()
    assert loaded == JavdbCredentials(
        username=SYNTHETIC_USER,
        password=SYNTHETIC_PASS,
        device_uuid=SYNTHETIC_UUID,
        remember=True,
    )
