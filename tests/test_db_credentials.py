"""L1 tests for cozone/core/db_credentials.py (B2 credentials persistence).

Red lines honored throughout:
- Every credential is a synthetic dummy value; no real account data anywhere.
- No network; no real %LOCALAPPDATA%/default-path writes: every store gets
  ``store_dir=tmp_path`` (A09 P0), and the one default-wiring test monkeypatches
  LOCALAPPDATA into tmp_path.
- Outside the dedicated win32 section, the DPAPI layer is replaced by an
  in-memory fake so all degradation logic is pure and deterministic.
- The plaintext password never lands on disk: blob/roundtrip tests assert the
  raw file bytes do not contain it, and a caplog test asserts it never appears
  in any log record.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

import pytest

from cozone.core import db_credentials, javdb_session
from cozone.core.db_credentials import (
    ENVELOPE_MARKER,
    FILE_NAME,
    SCHEMA_VERSION,
    CredentialStoreError,
    JavdbCredentialStore,
    JavdbCredentials,
    default_credentials_path,
)
from cozone.core.diagnostics import NEVER_NAMES
from cozone.core.javdb_session import JavdbSessionStore
from cozone.core.proxy_secrets import DPAPISecrets, ProxySecretError


def test_credentials_file_registered_in_never_names():
    # B2 doc line 9 promise: the credentials file must never ride along in a diagnostics bundle.
    assert FILE_NAME in NEVER_NAMES

DUMMY_USER = "synthetic_user@example.test"
DUMMY_PASSWORD = "synthetic-pass-7f3a91"
DUMMY_DEVICE_UUID = "synthetic-device-4b7d90f2"

_WIN32_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI required")


class _FakeDPAPISecrets:
    """In-memory stand-in for the DPAPI layer: protect() -> opaque key, unprotect() -> bytes.

    Unknown keys raise (mirrors tampered-ciphertext decryption failure). Injected
    via ``JavdbCredentialStore(store_dir=..., secrets=...)``.
    """

    def __init__(self, *, protect_error: Exception | None = None, unprotect_error: Exception | None = None) -> None:
        self._vault: dict[str, bytes] = {}
        self._counter = 0
        self.protect_error = protect_error
        self.unprotect_error = unprotect_error

    def protect(self, value: bytes) -> str:
        if self.protect_error is not None:
            raise self.protect_error
        self._counter += 1
        key = f"fake-blob-{self._counter}"
        self._vault[key] = bytes(value)
        return key

    def unprotect(self, value: str) -> bytes:
        if self.unprotect_error is not None:
            raise self.unprotect_error
        try:
            return self._vault[value]
        except KeyError:
            raise ProxySecretError("fake unprotect failure: unknown blob") from None


def _fake_store(tmp_path: Path, secrets: _FakeDPAPISecrets | None = None) -> JavdbCredentialStore:
    return JavdbCredentialStore(store_dir=tmp_path, secrets=secrets or _FakeDPAPISecrets())


def _read_disk_json(store: JavdbCredentialStore) -> dict:
    return json.loads(store.path.read_bytes().decode("utf-8"))


def _mutate_disk_json(store: JavdbCredentialStore, mutate) -> None:
    data = _read_disk_json(store)
    mutate(data)
    store.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------- default path


def test_default_credentials_path_under_localappdata(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert default_credentials_path() == tmp_path / "COZONE" / "db-module" / FILE_NAME


def test_default_credentials_path_falls_back_to_appdata(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert default_credentials_path() == tmp_path / "COZONE" / "db-module" / FILE_NAME


def test_default_credentials_path_falls_back_to_home(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert default_credentials_path() == tmp_path / "COZONE" / "db-module" / FILE_NAME


def test_store_dir_override_isolates_tests(monkeypatch, tmp_path):
    # A09 P0: conftest does not redirect %LOCALAPPDATA%; store_dir must keep tests
    # away from the real default location (prove it with a decoy env value).
    decoy = tmp_path / "decoy-localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(decoy))
    store = _fake_store(tmp_path)
    assert store.path == tmp_path / FILE_NAME
    assert store.path != default_credentials_path()

    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID) is True
    assert store.path.exists()
    assert not decoy.exists()


def test_store_dir_accepts_plain_string(tmp_path):
    store = JavdbCredentialStore(store_dir=str(tmp_path), secrets=_FakeDPAPISecrets())
    assert store.path == tmp_path / FILE_NAME
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD) is True
    assert store.load_credentials() is not None


# ------------------------------------------------------- roundtrip & disk shape


def test_remember_roundtrip_with_monkeypatched_dpapi(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID, remember=True)
    loaded = store.load_credentials()
    assert loaded == JavdbCredentials(
        username=DUMMY_USER, password=DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID, remember=True
    )


def test_saved_file_schema_shape(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID)
    data = _read_disk_json(store)
    assert data["schema"] == SCHEMA_VERSION
    assert data["kind"] == "javdb-account-credentials"
    assert data["remember"] is True
    assert data["username"] == DUMMY_USER
    assert isinstance(data["saved_at"], float)
    assert data["device_uuid_blob"]["marker"] == ENVELOPE_MARKER
    assert data["dpapi_password_blob"]["marker"] == ENVELOPE_MARKER


def test_token_field_always_null_on_disk(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID)
    raw = store.path.read_bytes()
    assert b'"token":null' in raw
    data = _read_disk_json(store)
    assert data["token"] is None


def test_blob_never_contains_plaintext_password(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    raw = store.path.read_bytes()
    assert DUMMY_PASSWORD.encode("utf-8") not in raw
    assert DUMMY_PASSWORD.encode("utf-8")[:12] not in raw  # no fragments either


def test_device_uuid_never_plaintext_on_disk(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID)
    raw = store.path.read_bytes()
    assert DUMMY_DEVICE_UUID.encode("utf-8") not in raw


def test_remember_false_username_only(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, remember=False)
    data = _read_disk_json(store)
    assert data["remember"] is False
    assert data["dpapi_password_blob"] is None  # no password envelope written at all

    loaded = store.load_credentials()
    assert loaded == JavdbCredentials(username=DUMMY_USER, password="", device_uuid="", remember=False)
    assert loaded.can_auto_login is False


def test_can_auto_login_matrix():
    assert JavdbCredentials(DUMMY_USER, DUMMY_PASSWORD, remember=True).can_auto_login is True
    assert JavdbCredentials(DUMMY_USER, "", remember=True).can_auto_login is False
    assert JavdbCredentials(DUMMY_USER, DUMMY_PASSWORD, remember=False).can_auto_login is False
    assert JavdbCredentials("", DUMMY_PASSWORD, remember=True).can_auto_login is False


def test_save_overwrite_last_write_wins(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials("first_user@example.test", "first-dummy-pass", remember=True)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID, remember=True)
    loaded = store.load_credentials()
    assert loaded is not None
    assert loaded.username == DUMMY_USER
    assert loaded.password == DUMMY_PASSWORD
    assert loaded.device_uuid == DUMMY_DEVICE_UUID


def test_save_leaves_no_temp_file_behind(tmp_path):
    # Atomic write (temp file + os.replace): after save, the store dir holds
    # exactly the credentials file — no half-written leftovers.
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != FILE_NAME]
    assert leftovers == []


# ------------------------------------------------------------ input validation


def test_save_empty_username_raises(tmp_path):
    store = _fake_store(tmp_path)
    with pytest.raises(ValueError, match="账号不能为空"):
        store.save_credentials("", DUMMY_PASSWORD)


def test_save_whitespace_username_raises(tmp_path):
    store = _fake_store(tmp_path)
    with pytest.raises(ValueError, match="账号不能为空"):
        store.save_credentials("   \t", DUMMY_PASSWORD)


def test_save_non_string_username_rejected(tmp_path):
    store = _fake_store(tmp_path)
    with pytest.raises(ValueError, match="账号不能为空"):
        store.save_credentials(None, DUMMY_PASSWORD)  # type: ignore[arg-type]


def test_save_remember_true_without_password_raises(tmp_path):
    store = _fake_store(tmp_path)
    with pytest.raises(ValueError, match="记住密码时密码不能为空"):
        store.save_credentials(DUMMY_USER, "", remember=True)


def test_save_strips_control_chars_from_username(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(f"{DUMMY_USER}\x00\t\n", DUMMY_PASSWORD)
    loaded = store.load_credentials()
    assert loaded is not None
    assert loaded.username == DUMMY_USER


def test_load_truncates_oversized_fields(tmp_path):
    store = _fake_store(tmp_path)
    long_user = "u" * 300
    long_password = "p" * 300
    long_uuid = "d" * 100
    assert store.save_credentials(long_user, long_password, device_uuid=long_uuid)
    loaded = store.load_credentials()
    assert loaded is not None
    assert loaded.username == "u" * db_credentials.MAX_USERNAME_LEN
    assert loaded.password == "p" * db_credentials.MAX_PASSWORD_LEN
    assert loaded.device_uuid == "d" * db_credentials.MAX_DEVICE_UUID_LEN


# ------------------------------------------------------------- load degradation


def test_load_missing_file_returns_none(tmp_path):
    assert _fake_store(tmp_path).load_credentials() is None


def test_load_bad_json_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    store.path.write_bytes(b"\xff\xfe not json \x00")
    assert store.load_credentials() is None


def test_load_non_dict_json_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    store.path.write_text('["not", "a", "dict"]', encoding="utf-8")
    assert store.load_credentials() is None


def test_load_empty_file_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    store.path.write_bytes(b"")
    assert store.load_credentials() is None


def test_load_oversized_file_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    store.path.write_bytes(b"x" * (db_credentials.MAX_FILE_BYTES + 1))
    assert store.load_credentials() is None


def test_load_directory_instead_of_file_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    store.path.mkdir()
    assert store.load_credentials() is None


def test_load_wrong_schema_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    _mutate_disk_json(store, lambda data: data.__setitem__("schema", SCHEMA_VERSION + 1))
    assert store.load_credentials() is None


def test_load_wrong_kind_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    _mutate_disk_json(store, lambda data: data.__setitem__("kind", "some-other-store"))
    assert store.load_credentials() is None


def test_tampered_password_blob_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    _mutate_disk_json(store, lambda data: data["dpapi_password_blob"].__setitem__("protected", "fake-blob-999"))
    assert store.load_credentials() is None


def test_tampered_device_uuid_blob_degrades_to_empty(tmp_path):
    # Device-uuid envelope corruption must not take the whole credential down:
    # username+password still load, uuid degrades to "".
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID)
    _mutate_disk_json(store, lambda data: data["device_uuid_blob"].__setitem__("protected", "fake-blob-999"))
    loaded = store.load_credentials()
    assert loaded is not None
    assert loaded.username == DUMMY_USER
    assert loaded.password == DUMMY_PASSWORD
    assert loaded.device_uuid == ""


def test_load_remember_true_missing_password_blob_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    _mutate_disk_json(store, lambda data: data.__setitem__("dpapi_password_blob", None))
    assert store.load_credentials() is None


def test_load_remember_false_ignores_password_blob(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, remember=False)
    # A stale/garbage password envelope is never decrypted when remember=false.
    _mutate_disk_json(
        store,
        lambda data: data.__setitem__("dpapi_password_blob", {"marker": ENVELOPE_MARKER, "protected": "fake-blob-999"}),
    )
    loaded = store.load_credentials()
    assert loaded is not None
    assert loaded.password == ""
    assert loaded.remember is False


def test_load_envelope_wrong_marker_ignored(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    _mutate_disk_json(store, lambda data: data["dpapi_password_blob"].__setitem__("marker", "not-dpapi-v1"))
    assert store.load_credentials() is None


def test_unprotect_exception_treated_as_absent(tmp_path):
    # A09 #8: decrypt raising -> treated as no credentials, no crash, no residue.
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    store_with_angry_secrets = JavdbCredentialStore(
        store_dir=tmp_path, secrets=_FakeDPAPISecrets(unprotect_error=ProxySecretError("boom"))
    )
    assert store_with_angry_secrets.load_credentials() is None


def test_load_symlink_rejected_returns_none(tmp_path, monkeypatch):
    # Simulated symlink (A08 §9.1 #12): S_ISLNK forced True on an ordinary file.
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    monkeypatch.setattr(db_credentials.stat, "S_ISLNK", lambda mode: True)
    assert store.load_credentials() is None


# ------------------------------------------- refuse-plaintext on DPAPI failure


def test_protect_failure_raises_credential_store_error(tmp_path):
    store = _fake_store(tmp_path, _FakeDPAPISecrets(protect_error=ProxySecretError("DPAPI down")))
    with pytest.raises(CredentialStoreError, match="拒绝明文写入"):
        store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)


def test_protect_failure_writes_no_file(tmp_path):
    # No plaintext, no half file: disk stays empty when DPAPI is unavailable.
    store = _fake_store(tmp_path, _FakeDPAPISecrets(protect_error=ProxySecretError("DPAPI down")))
    with pytest.raises(CredentialStoreError):
        store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    assert not store.path.exists()
    assert list(tmp_path.iterdir()) == []


def test_private_write_plain_oserror_returns_false(tmp_path, monkeypatch):
    def _disk_full(path, data):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr(db_credentials, "private_write", _disk_full)
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD) is False  # best-effort, no raise


def test_private_write_symlink_rejected_simulated(tmp_path, monkeypatch):
    # Simulated symlink on the write path: private_write raises ProxySecretError,
    # which must surface as CredentialStoreError with no file written.
    monkeypatch.setattr("pathlib.Path.is_symlink", lambda self: True)
    store = _fake_store(tmp_path)
    with pytest.raises(CredentialStoreError):
        store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    assert not store.path.exists()


@_WIN32_ONLY
def test_save_rejects_real_symlink_path(tmp_path):
    target = tmp_path / "target.bin"
    target.write_bytes(b"decoy")
    try:
        os.symlink(target, tmp_path / FILE_NAME)
    except OSError:
        pytest.skip("os.symlink unavailable (needs developer mode / admin)")
    store = JavdbCredentialStore(store_dir=tmp_path)
    with pytest.raises(CredentialStoreError):
        store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    assert target.read_bytes() == b"decoy"  # link target never overwritten with secrets


# ---------------------------------------------------------------------- forget


def test_forget_removes_saved_file(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    assert store.forget() is True
    assert not store.path.exists()
    assert store.load_credentials() is None


def test_forget_idempotent_when_missing(tmp_path):
    store = _fake_store(tmp_path)
    assert store.forget() is True
    assert store.forget() is True  # missing file: still True (missing_ok semantics)
    assert store.forget() is True


def test_load_after_forget_returns_none(tmp_path):
    store = _fake_store(tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
    assert store.forget() is True
    assert store.load_credentials() is None


# ------------------------------------------------------- no-leak guarantees


def test_credentials_repr_scrubbed():
    cred = JavdbCredentials(DUMMY_USER, DUMMY_PASSWORD, DUMMY_DEVICE_UUID, True)
    text = repr(cred)
    assert DUMMY_PASSWORD not in text
    assert DUMMY_DEVICE_UUID not in text
    assert "set" in text and DUMMY_USER in text  # states visible, secrets not
    assert DUMMY_PASSWORD not in str(cred)


def test_password_never_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="cozone.core.db_credentials")
    with caplog.at_level(logging.DEBUG, logger="cozone.core.db_credentials"):
        store = _fake_store(tmp_path)
        assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD)
        assert store.load_credentials() is not None
        # failure paths that log warnings
        assert store.load_credentials() is not None
        store.path.write_bytes(b"garbage")
        assert store.load_credentials() is None
        store.path.write_bytes(b"")
        assert store.load_credentials() is None
    messages = " ".join(caplog.messages)
    assert DUMMY_PASSWORD not in messages
    assert DUMMY_PASSWORD not in caplog.text


def test_entropy_is_purpose_separated():
    # Entropy constants must differ per purpose: credentials vs session vs proxy.
    assert db_credentials._JavdbCredentialSecrets._entropy == b"COZONE/JavDB-account-credentials/v1"
    assert db_credentials._JavdbCredentialSecrets._entropy != DPAPISecrets._entropy
    assert db_credentials._JavdbCredentialSecrets._entropy != javdb_session._DPAPI_ENTROPY


# ------------------------------------------------------- default wiring (safe)


def test_default_store_wiring_with_redirected_localappdata(monkeypatch, tmp_path):
    # Default constructor (no store_dir): path derives from LOCALAPPDATA, which
    # we redirect into tmp_path; DPAPI class is monkeypatched to the fake.
    fake = _FakeDPAPISecrets()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(db_credentials, "_JavdbCredentialSecrets", lambda: fake)
    store = JavdbCredentialStore()
    assert store.path == tmp_path / "COZONE" / "db-module" / FILE_NAME
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID) is True
    loaded = store.load_credentials()
    assert loaded is not None and loaded.password == DUMMY_PASSWORD
    assert store.forget() is True


# ------------------------------------------------- real DPAPI (Windows only)


@_WIN32_ONLY
def test_real_dpapi_roundtrip_windows(tmp_path):
    store = JavdbCredentialStore(store_dir=tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID) is True
    loaded = store.load_credentials()
    assert loaded == JavdbCredentials(
        username=DUMMY_USER, password=DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID, remember=True
    )


@_WIN32_ONLY
def test_real_dpapi_no_plaintext_on_disk(tmp_path):
    store = JavdbCredentialStore(store_dir=tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD, device_uuid=DUMMY_DEVICE_UUID) is True
    raw = store.path.read_bytes()
    assert DUMMY_PASSWORD.encode("utf-8") not in raw
    assert DUMMY_PASSWORD.encode("utf-8")[:12] not in raw
    assert DUMMY_DEVICE_UUID.encode("utf-8") not in raw
    assert b'"token":null' in raw


@_WIN32_ONLY
def test_real_dpapi_tampered_blob_returns_none(tmp_path):
    store = JavdbCredentialStore(store_dir=tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD) is True

    def _flip_first_char(data: dict) -> None:
        token = data["dpapi_password_blob"]["protected"]
        flipped = ("A" if token[0] != "A" else "B") + token[1:]
        data["dpapi_password_blob"]["protected"] = flipped

    _mutate_disk_json(store, _flip_first_char)
    assert store.load_credentials() is None


@_WIN32_ONLY
def test_real_dpapi_cross_entropy_isolation(tmp_path):
    # A blob sealed under the credentials entropy must not open under the
    # session-cookie entropy (A08 appendix B [3]).
    class _SessionEntropySecrets(DPAPISecrets):
        _entropy = b"COZONE-JavDB-Session-v1"

    store = JavdbCredentialStore(store_dir=tmp_path)
    assert store.save_credentials(DUMMY_USER, DUMMY_PASSWORD) is True
    blob = _read_disk_json(store)["dpapi_password_blob"]["protected"]
    with pytest.raises(ProxySecretError):
        _SessionEntropySecrets().unprotect(blob)


# --------------------------------------------- JavdbSessionStore.set_device_uuid


def test_set_device_uuid_sets_value():
    session = JavdbSessionStore()
    session.set_device_uuid(DUMMY_DEVICE_UUID)
    assert session.api_device_uuid() == DUMMY_DEVICE_UUID


def test_set_device_uuid_ignores_empty_and_strips():
    session = JavdbSessionStore()
    session.set_device_uuid(DUMMY_DEVICE_UUID)
    session.set_device_uuid("")  # empty never wipes the primed value
    session.set_device_uuid(None)  # type: ignore[arg-type]
    assert session.api_device_uuid() == DUMMY_DEVICE_UUID
    session.set_device_uuid(f"  {DUMMY_DEVICE_UUID}  ")
    assert session.api_device_uuid() == DUMMY_DEVICE_UUID


def test_set_device_uuid_survives_clear_api_auth():
    # Existing clear_api_auth() semantics: token cleared, uuid kept — unchanged.
    session = JavdbSessionStore()
    session.set_api_auth("synthetic-token", device_uuid=DUMMY_DEVICE_UUID, account_hint="synthetic-hint")
    session.set_device_uuid(DUMMY_DEVICE_UUID)
    session.clear_api_auth()
    assert session.has_api_token() is False
    assert session.api_device_uuid() == DUMMY_DEVICE_UUID


def test_clear_still_wipes_device_uuid():
    # Existing clear() semantics: everything wiped, including the uuid — unchanged.
    session = JavdbSessionStore()
    session.set_api_auth("synthetic-token", device_uuid=DUMMY_DEVICE_UUID, account_hint="synthetic-hint")
    session.clear()
    assert session.has_api_token() is False
    assert session.api_device_uuid() == ""
