"""JavDB 账号凭据持久层（db-module v0.89，B2；v1.0 跨平台 Windows DPAPI + macOS Keychain）。

只持久化「软件内登录 + 记住密码」所需凭据：username / password / device_uuid。
会话令牌（authorization token）仍只存在于 JavdbSessionStore 的 RAM 中，
退出登录或关闭应用即清空——本模块永不写入 token（schema 仅预留占位）。

安全红线：
- 密码只以 Windows DPAPI（CurrentUser）或 macOS 钥匙串（当前登录用户）密文落盘；不可用即拒绝写入，绝不明文回退；
- 密码永不出现在日志 / 异常消息 / repr / 诊断包（文件名须登记 diagnostics.NEVER_NAMES）；
- 文件经 private_write 原子写入，权限限当前用户，拒绝符号链接 / 重解析点。

测试注入契约（A09 P0）：构造参数 ``store_dir`` 重定向存储目录，
绕开 conftest 未重定向的真实 %LOCALAPPDATA%；``secrets`` 参数替换加密后端。
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .proxy_secrets import DPAPISecrets, ProxySecretError, private_write

_log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
_KIND = "javdb-account-credentials"
ENVELOPE_MARKER = "dpapi-v1"
FILE_NAME = "javdb_credentials.bin"
MAX_FILE_BYTES = 64 * 1024
MAX_USERNAME_LEN = 128
MAX_PASSWORD_LEN = 256
MAX_DEVICE_UUID_LEN = 64
_RE_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class CredentialStoreError(RuntimeError):
    """DPAPI 不可用 / 路径不安全：凭据绝不能明文落盘，必须中止而非降级。"""


class _JavdbCredentialSecrets(DPAPISecrets):
    # 用途隔离熵：凭据 ≠ 会话 cookie（COZONE-JavDB-Session-v1）≠ 代理订阅 ≠ 解压密码库
    _entropy = b"COZONE/JavDB-account-credentials/v1"


@dataclass(frozen=True, slots=True)
class JavdbCredentials:
    username: str
    password: str = ""
    device_uuid: str = ""
    remember: bool = False

    @property
    def can_auto_login(self) -> bool:
        return bool(self.remember and self.username and self.password)

    def __repr__(self) -> str:
        # 红线⑥：密码与设备指纹永不进入 repr/str（断言失败、日志打印均经由这里）。
        pwd_state = "set" if self.password else "empty"
        uuid_state = "set" if self.device_uuid else "empty"
        return (
            f"JavdbCredentials(username={self.username!r}, password=<{pwd_state}>, "
            f"device_uuid=<{uuid_state}>, remember={self.remember!r})"
        )


def default_credentials_path() -> Path:
    env_base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if env_base:
        return Path(env_base) / "COZONE" / "db-module" / FILE_NAME
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "COZONE" / "db-module" / FILE_NAME
    win_local = home / "AppData" / "Local"
    if sys.platform == "win32" and win_local.is_dir():
        return win_local / "COZONE" / "db-module" / FILE_NAME
    return home / "COZONE" / "db-module" / FILE_NAME


def _clean_text(value: Any, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    return _RE_CONTROL.sub("", value).strip()[:max_len]


class JavdbCredentialStore:
    """JavDB 账号凭据的 DPAPI 加密持久层（单账号；测试经 store_dir 注入临时目录）。"""

    def __init__(self, store_dir: Path | str | None = None, *, secrets: Any | None = None) -> None:
        self._path = (Path(store_dir) / FILE_NAME) if store_dir is not None else default_credentials_path()
        self._secrets = secrets if secrets is not None else _JavdbCredentialSecrets()

    @property
    def path(self) -> Path:
        return self._path

    # ------------------------------------------------------------------ 读
    def load_credentials(self) -> JavdbCredentials | None:
        """解密读取；任何失败（缺文件/损坏/换 Windows 用户/超限）一律返回 None，绝不抛错。"""
        try:
            st = self._path.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            _log.warning("凭据文件不是普通文件（疑似链接或重解析点），已忽略")
            return None
        if st.st_size <= 0 or st.st_size > MAX_FILE_BYTES:
            _log.warning("凭据文件大小异常，已忽略")
            return None
        try:
            data = json.loads(self._path.read_bytes().decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            _log.warning("凭据文件无法解析，已忽略")
            return None
        if not isinstance(data, dict):
            return None
        if data.get("schema") != SCHEMA_VERSION or data.get("kind") != _KIND:
            _log.warning("凭据文件 schema 不受支持，已忽略")
            return None
        username = _clean_text(data.get("username"), MAX_USERNAME_LEN)
        remember = data.get("remember") is True
        password = ""
        if remember:
            password = self._unprotect_text(data.get("dpapi_password_blob"), MAX_PASSWORD_LEN)
            if not password:
                _log.warning("记住的密码无法解密（Windows 用户不匹配或数据损坏），已忽略整个凭据")
                return None
        device_uuid = self._unprotect_text(data.get("device_uuid_blob"), MAX_DEVICE_UUID_LEN)
        return JavdbCredentials(
            username=username, password=password, device_uuid=device_uuid, remember=remember
        )

    def _unprotect_text(self, blob: Any, max_len: int) -> str:
        if not isinstance(blob, dict) or blob.get("marker") != ENVELOPE_MARKER:
            return ""
        token = blob.get("protected")
        if not isinstance(token, str) or not token:
            return ""
        try:
            return self._secrets.unprotect(token).decode("utf-8")[:max_len]
        except Exception:
            return ""

    # ------------------------------------------------------------------ 写
    def save_credentials(
        self,
        username: str,
        password: str,
        *,
        device_uuid: str = "",
        remember: bool = True,
    ) -> bool:
        """DPAPI 加密后原子写入（ACL 仅当前用户）。DPAPI 失败抛 CredentialStoreError（拒绝明文）。"""
        user = _clean_text(username, MAX_USERNAME_LEN)
        pwd = password if isinstance(password, str) else ""
        dev = _clean_text(device_uuid, MAX_DEVICE_UUID_LEN)
        if not user:
            raise ValueError("账号不能为空")
        if remember and not pwd:
            raise ValueError("记住密码时密码不能为空")
        payload = {
            "schema": SCHEMA_VERSION,
            "kind": _KIND,
            "remember": bool(remember),
            "username": user,
            "saved_at": time.time(),
            "device_uuid_blob": self._protect_text(dev) if dev else None,
            "dpapi_password_blob": self._protect_text(pwd) if (remember and pwd) else None,
            "token": None,  # 预留：v1 永不写入；将来若启用必须为 dpapi_token_blob 密文信封
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            private_write(self._path, raw)
        except ProxySecretError as exc:
            raise CredentialStoreError(f"凭据路径不安全或无法加密，已拒绝写入：{exc}") from exc
        except OSError:
            _log.warning("凭据文件写入失败（磁盘或权限问题），记住密码未生效")
            return False
        return True

    def _protect_text(self, text: str) -> dict[str, str]:
        try:
            protected = self._secrets.protect(text.encode("utf-8"))
        except Exception as exc:
            backend = "macOS 钥匙串" if sys.platform == "darwin" else "Windows DPAPI"
            raise CredentialStoreError(f"本机无法使用 {backend} 加密凭据；已拒绝明文写入") from exc
        return {"marker": ENVELOPE_MARKER, "protected": protected}

    # ------------------------------------------------------------------ 删
    def forget(self) -> bool:
        """用户显式清除持久凭据：删除文件（RAM 会话由 JavdbSessionStore.clear() 负责）。"""
        try:
            self._path.unlink(missing_ok=True)
            return True
        except OSError:
            _log.warning("凭据文件删除失败")
            return False


__all__ = [
    "JavdbCredentialStore",
    "JavdbCredentials",
    "CredentialStoreError",
    "default_credentials_path",
    "FILE_NAME",
    "SCHEMA_VERSION",
]
