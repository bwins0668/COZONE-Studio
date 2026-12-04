"""Local-only proxy secrets. Windows DPAPI / macOS Keychain current-user scope; never a plaintext fallback."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import threading

from .legacy_names import LEGACY_PROXY_ENTROPY, PROXY_ENTROPY

if os.name == "nt":
    try:
        from ctypes import wintypes as wt
    except ImportError:  # pragma: no cover - defensive guard for non-Windows runtimes
        wt = None  # type: ignore[assignment]
else:
    wt = None  # type: ignore[assignment]

KEYCHAIN_SECURITY_BIN = "/usr/bin/security"
KEYCHAIN_SERVICE = "com.cozone.secrets.v1"
KEYCHAIN_TIMEOUT_SEC = 5

_DARWIN_MAGIC = b"CZKC1"
_NONCE_LEN = 16
_TAG_LEN = 32
_MASTER_KEY_BYTES = 32
_MASTER_KEY_HEX_LEN = _MASTER_KEY_BYTES * 2
_PBKDF2_ITERATIONS = 10_000
_KEYCHAIN_LOCK = threading.Lock()


class ProxySecretError(RuntimeError):
    pass


if wt is not None:
    class _Blob(ctypes.Structure):
        _fields_ = [("size", wt.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    def _blob(value: bytes):
        buffer = ctypes.create_string_buffer(value)
        return _Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def _keychain_account(entropy: bytes) -> str:
    return hashlib.sha256(entropy).hexdigest()[:24]


def _keychain_run(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=KEYCHAIN_TIMEOUT_SEC,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        # Never chain the underlying subprocess exception (`cmd` / `stdout` / `stderr`
        # must never leak Keychain hex secrets into tracebacks or logs).
        raise ProxySecretError("无法访问 macOS 钥匙串服务；已拒绝明文回退") from None


def _parse_keychain_hex(raw_stdout: str | bytes | None) -> bytes:
    if isinstance(raw_stdout, bytes):
        try:
            text = raw_stdout.decode("ascii")
        except UnicodeDecodeError:
            raise ProxySecretError("macOS 钥匙串中的凭据主密钥格式无效") from None
    elif isinstance(raw_stdout, str):
        text = raw_stdout
    else:
        raise ProxySecretError("macOS 钥匙串未返回有效主密钥")
    cleaned = text.strip()
    if len(cleaned) != _MASTER_KEY_HEX_LEN:
        raise ProxySecretError("macOS 钥匙串中的凭据主密钥无效或已损坏")
    try:
        key = bytes.fromhex(cleaned)
    except ValueError:
        raise ProxySecretError("macOS 钥匙串中的凭据主密钥格式无效") from None
    if len(key) != _MASTER_KEY_BYTES:
        raise ProxySecretError("macOS 钥匙串中的凭据主密钥长度无效")
    return key


def _keychain_master_key(entropy: bytes, *, create_if_missing: bool) -> bytes:
    account = _keychain_account(entropy)
    find_cmd = [
        KEYCHAIN_SECURITY_BIN,
        "find-generic-password",
        "-s",
        KEYCHAIN_SERVICE,
        "-a",
        account,
        "-w",
    ]
    with _KEYCHAIN_LOCK:
        found = _keychain_run(find_cmd)
        if found.returncode == 0:
            return _parse_keychain_hex(found.stdout)
        if not create_if_missing:
            raise ProxySecretError("无法从 macOS 钥匙串读取凭据主密钥（当前用户不匹配或钥匙串条目不存在）")
        master_key = secrets.token_bytes(_MASTER_KEY_BYTES)
        hex_key = master_key.hex()
        try:
            added = _keychain_run(
                [
                    KEYCHAIN_SECURITY_BIN,
                    "add-generic-password",
                    "-U",
                    "-s",
                    KEYCHAIN_SERVICE,
                    "-a",
                    account,
                    "-w",
                    hex_key,
                ]
            )
        finally:
            hex_key = ""
        if added.returncode != 0:
            raise ProxySecretError("无法向 macOS 钥匙串写入凭据主密钥；已拒绝明文回退")
        return master_key


def _derive_aead_subkeys(master_key: bytes, nonce: bytes, entropy: bytes) -> tuple[bytes, bytes]:
    salt = b"cozone-keychain-kdf-v1|" + nonce + b"|" + len(entropy).to_bytes(4, "big") + entropy
    derived = hashlib.pbkdf2_hmac("sha256", master_key, salt, _PBKDF2_ITERATIONS, dklen=64)
    return derived[:32], derived[32:64]


def _xor_keystream(enc_key: bytes, nonce: bytes, payload: bytes) -> bytes:
    length = len(payload)
    if length == 0:
        return b""
    blocks = (length + 31) // 32
    stream = b"".join(
        hmac.digest(enc_key, nonce + counter.to_bytes(8, "big"), "sha256")
        for counter in range(blocks)
    )[:length]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(stream, "big")).to_bytes(length, "big")


def _darwin_transform(value: bytes, decrypt: bool, entropy: bytes) -> bytes:
    aad = len(entropy).to_bytes(4, "big") + entropy
    if decrypt:
        min_len = len(_DARWIN_MAGIC) + _NONCE_LEN + _TAG_LEN
        if len(value) < min_len or not value.startswith(_DARWIN_MAGIC):
            raise ProxySecretError("加密凭据格式无效或已损坏")
        nonce_start = len(_DARWIN_MAGIC)
        ct_start = nonce_start + _NONCE_LEN
        nonce = value[nonce_start:ct_start]
        ciphertext = value[ct_start:-_TAG_LEN]
        tag = value[-_TAG_LEN:]
        master_key = _keychain_master_key(entropy, create_if_missing=False)
        enc_key, mac_key = _derive_aead_subkeys(master_key, nonce, entropy)
        expected_tag = hmac.digest(mac_key, _DARWIN_MAGIC + nonce + aad + ciphertext, "sha256")
        if not hmac.compare_digest(tag, expected_tag):
            raise ProxySecretError("无法解密代理凭据（当前 macOS 钥匙串不匹配或数据已被篡改）")
        return _xor_keystream(enc_key, nonce, ciphertext)

    master_key = _keychain_master_key(entropy, create_if_missing=True)
    nonce = os.urandom(_NONCE_LEN)
    enc_key, mac_key = _derive_aead_subkeys(master_key, nonce, entropy)
    ciphertext = _xor_keystream(enc_key, nonce, value)
    tag = hmac.digest(mac_key, _DARWIN_MAGIC + nonce + aad + ciphertext, "sha256")
    return _DARWIN_MAGIC + nonce + ciphertext + tag


class DPAPISecrets:
    """No machine scope, no prompts, fixed application-purpose entropy."""
    _entropy = PROXY_ENTROPY
    _legacy_entropy: bytes | None = None

    def _transform(self, value: bytes, decrypt: bool, *, entropy_value: bytes | None = None) -> bytes:
        if not isinstance(value, bytes) or len(value) > 8 * 1024 * 1024:
            raise ProxySecretError("凭据数据无效或过大")
        effective_entropy = self._entropy if entropy_value is None else entropy_value
        if not isinstance(effective_entropy, bytes) or not effective_entropy:
            raise ProxySecretError("凭据隔离熵无效")
        if sys.platform == "darwin":
            return _darwin_transform(value, decrypt, effective_entropy)
        if os.name != "nt" or wt is None:
            raise ProxySecretError("代理凭据保护仅支持 Windows DPAPI 或 macOS 钥匙串")
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        source, source_buffer = _blob(value)
        entropy, entropy_buffer = _blob(effective_entropy)
        target = _Blob()
        fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
        fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                       ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_Blob)]
        fn.restype = wt.BOOL
        try:
            if not fn(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 1, ctypes.byref(target)):
                raise ProxySecretError("无法保护或解密代理凭据（当前 Windows 用户不匹配或数据已损坏）")
            return ctypes.string_at(target.data, target.size)
        finally:
            if target.data:
                kernel.LocalFree(target.data)
            ctypes.memset(source_buffer, 0, len(source_buffer))
            ctypes.memset(entropy_buffer, 0, len(entropy_buffer))

    def protect(self, value: bytes) -> str:
        return base64.b64encode(self._transform(value, False)).decode("ascii")

    def unprotect(self, value: str) -> bytes:
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            raise ProxySecretError("加密凭据格式无效") from None
        try:
            return self._transform(raw, True)
        except ProxySecretError:
            previous = LEGACY_PROXY_ENTROPY if self._entropy == PROXY_ENTROPY else self._legacy_entropy
            if previous is None:
                raise
            return self._transform(raw, True, entropy_value=previous)


def _current_sid() -> str:
    if os.name != "nt" or wt is None:
        raise ProxySecretError("Windows SID 仅在 Windows 平台可用")
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wt.HANDLE
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    adv.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    adv.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
    token, length = wt.HANDLE(), wt.DWORD()
    if not adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ProxySecretError("无法确定凭据文件所有者")
    try:
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(length))
        buf = ctypes.create_string_buffer(length.value)
        if not adv.GetTokenInformation(token, 1, buf, length, ctypes.byref(length)):
            raise ProxySecretError("无法读取凭据文件所有者")
        sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        text = wt.LPWSTR()
        if not adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ProxySecretError("无法读取凭据文件所有者")
        try:
            return text.value
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


def _is_link_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = path.lstat()
    except OSError:
        return False
    return bool(stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400))


def restrict_acl(path: Path) -> None:
    """Protected DACL / POSIX mode: only the current user, inheritable for owned directories."""
    try:
        st = path.lstat()
    except OSError as exc:
        raise ProxySecretError("无法读取凭据路径安全属性") from exc
    if path.is_symlink() or stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
        raise ProxySecretError("拒绝凭据路径的链接或重解析点")
    if os.name != "nt" or sys.platform == "darwin":
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ProxySecretError("凭据路径所有者与当前系统用户不匹配")
        mode = 0o700 if stat.S_ISDIR(st.st_mode) else 0o600
        try:
            path.chmod(mode)
        except OSError as exc:
            raise ProxySecretError("无法限制凭据文件权限") from exc
        return
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wt.LPCWSTR, wt.DWORD,
                                                                         ctypes.POINTER(ctypes.c_void_p),
                                                                         ctypes.c_void_p]
    adv.SetFileSecurityW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.c_void_p]
    descriptor = ctypes.c_void_p()
    inherit = "OICI" if stat.S_ISDIR(st.st_mode) else ""
    sddl = f"D:P(A;{inherit};FA;;;{_current_sid()})"
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise ProxySecretError("无法建立仅本用户可读的凭据权限")
    try:
        if not adv.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise ProxySecretError("无法限制凭据文件权限")
    finally:
        kernel.LocalFree(descriptor)


def private_directory(path: Path) -> Path:
    path = Path(path).absolute()
    # Do not traverse caller-controlled reparse directories or symlinks.
    for parent in (path, *path.parents):
        if _is_link_or_reparse(parent):
            raise ProxySecretError("拒绝凭据路径的链接或重解析点")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    restrict_acl(path)
    return path


def private_write(path: Path, data: bytes) -> None:
    """Atomic replace inside a directory secured *before* secret bytes are written."""
    path = Path(path).absolute()
    private_directory(path.parent)
    if _is_link_or_reparse(path):
        raise ProxySecretError("拒绝凭据文件链接")
    temporary = path.parent / (".proxy-" + secrets.token_hex(12))
    try:
        with temporary.open("xb") as stream:
            restrict_acl(temporary)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
