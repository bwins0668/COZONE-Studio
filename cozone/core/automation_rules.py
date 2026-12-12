"""Automation rule engine (download-complete triggers -> unpack/remux/categorize/webhook) & unpack password vault."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit
import uuid

from . import durable
from .archive_extract import (
    collect_candidate_passwords,
    default_extract_dir,
    extract_archive_with_passwords,
    find_extractable_archive,
)
from .post_process import categorize_takeover_subdir, extract_audio_track, remux_to_mp4
from .settings import app_dir

VAULT_FILENAME = "password_vault.json"
RULES_FILENAME = "automation_rules.json"
MAX_VAULT_ENTRIES = 250
MAX_AUTOMATION_RULES = 64
MAX_VAULT_BYTES = 512 * 1024
MAX_VAULT_CANDIDATES = 16
PASSWORD_ENVELOPE_MARKER = "dpapi-v1"

_log = logging.getLogger(__name__)


class VaultError(RuntimeError):
    """解压密码库损坏、无法解密或无法安全加密（绝不静默回退明文）。"""

_VALID_ACTIONS = frozenset({"auto_unpack", "remux_mp4", "extract_audio", "categorize_move", "notify", "webhook"})
_KIND_BY_SUFFIX: tuple[tuple[str, frozenset[str]], ...] = (
    ("archive", frozenset({".zip", ".7z", ".rar", ".tar", ".gz"})),
    ("video", frozenset({".mp4", ".mkv", ".avi", ".mov", ".flv", ".ts", ".webm", ".wmv", ".m4v"})),
    ("audio", frozenset({".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus", ".aac", ".dsf", ".dff", ".ape", ".alac", ".wv", ".cue", ".aiff"})),
    ("image", frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"})),
    ("document", frozenset({".pdf", ".epub", ".mobi", ".azw3", ".txt", ".md", ".docx"})),
)


def detect_file_kind(path_or_name: str | Path) -> str:
    suf = Path(str(path_or_name or "").strip()).suffix.lower()
    for kind, exts in _KIND_BY_SUFFIX:
        if suf in exts:
            return kind
    return "other"


def mask_secret(secret: str) -> str:
    s = str(secret or "")
    if not s:
        return ""
    if len(s) <= 2:
        return "*" * len(s)
    return f"{s[:2]}{'*' * min(8, len(s) - 2)}"


@dataclass(frozen=True)
class PasswordVaultEntry:
    id: str
    password: str
    label: str = ""
    platform: str = ""
    task_id: str = ""
    folder: str = ""
    created_at: float = 0.0
    used_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PasswordVaultEntry":
        if not isinstance(raw, dict):
            raise ValueError("密码库条目必须是对象")
        pwd = str(raw.get("password") or "").strip()
        if not pwd:
            raise ValueError("解压密码不能为空")
        return cls(
            id=str(raw.get("id") or f"pv_{uuid.uuid4().hex[:8]}")[:64],
            password=pwd[:128],
            label=str(raw.get("label") or "")[:120],
            platform=str(raw.get("platform") or "").strip().lower()[:32],
            task_id=str(raw.get("task_id") or "").strip()[:64],
            folder=str(raw.get("folder") or "").strip()[:260],
            created_at=float(raw.get("created_at", 0.0) or 0.0),
            used_count=max(0, int(raw.get("used_count", 0) or 0)),
        )


class _PasswordVaultSecrets:
    """DPAPI current-user envelope for at-rest unpack passwords (purpose-separated entropy)."""

    def __init__(self):
        from .legacy_names import LEGACY_VAULT_ENTROPY
        from .proxy_secrets import DPAPISecrets

        class _VaultSecrets(DPAPISecrets):
            _entropy = b"COZONE/unpack-password-vault/v1"
            _legacy_entropy = LEGACY_VAULT_ENTROPY

        self._impl = _VaultSecrets()

    def protect(self, value: bytes) -> str:
        return self._impl.protect(value)

    def unprotect(self, value: str) -> bytes:
        return self._impl.unprotect(value)


def _decode_vault_password(raw: Any, secrets: _PasswordVaultSecrets) -> tuple[str, bool]:
    """Return (plaintext, legacy_plaintext) for one stored password; never falls back to ciphertext."""
    if isinstance(raw, dict):
        if raw.get("marker") != PASSWORD_ENVELOPE_MARKER:
            raise VaultError("解压密码库密码信封版本不受支持")
        token = raw.get("protected")
        if not isinstance(token, str) or not token:
            raise VaultError("解压密码库密码信封缺少密文")
        try:
            return secrets.unprotect(token).decode("utf-8"), False
        except Exception:
            raise VaultError("无法解密解压密码库（Windows 用户不匹配或数据已损坏）") from None
    if isinstance(raw, str):
        return raw, True
    raise VaultError("解压密码库条目密码格式无效")


def _encode_vault_password(password: str, secrets: _PasswordVaultSecrets) -> dict[str, str]:
    try:
        token = secrets.protect(password.encode("utf-8"))
    except Exception:
        raise VaultError("无法使用 Windows DPAPI 加密解压密码；已拒绝明文写入") from None
    return {"marker": PASSWORD_ENVELOPE_MARKER, "protected": token}


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if *path* is a symlink or Windows reparse point (junction/OneDrive placeholder)."""
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def _is_writable_path(path: Path) -> bool:
    """Return False when an existing file/directory is read-only or lacks write permission."""
    try:
        if not os.path.lexists(path):
            parent = path.parent
            if parent != path and os.path.lexists(parent):
                return os.access(parent, os.W_OK)
            return True
        st = path.lstat()
        if not (st.st_mode & stat.S_IWRITE):
            return False
        return os.access(path, os.W_OK)
    except OSError:
        return False


def validate_destination_path(raw_target: str | Path, *, anchor_dir: Path | None = None) -> Path:
    """Validate an automation destination directory against ``..`` traversal, UNC/device paths and reparse escapes.

    Raises :class:`ValueError` with an actionable reason when the destination is unsafe.
    """
    raw = str(raw_target or "").strip()
    is_relative = False
    if not raw:
        if anchor_dir is None:
            raise ValueError("目标目录不能为空")
        candidate = Path(anchor_dir)
        is_relative = True
    else:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise ValueError("目标目录包含非法控制字符")
        if raw.startswith("\\\\") or raw.startswith("//"):
            raise ValueError("目标目录不允许使用网络共享或设备路径")
        raw_segments = [seg for seg in re.split(r"[\\/]+", raw) if seg]
        if ".." in raw_segments:
            raise ValueError("目标目录不允许包含上级目录跳转（..）")
        parsed = Path(raw)
        if parsed.drive and not parsed.root:
            raise ValueError("目标目录不支持盘符相对路径，请使用完整目录或相对子目录")
        if parsed.is_absolute():
            candidate = parsed
        else:
            if anchor_dir is None:
                raise ValueError("相对目标目录缺少基准目录")
            candidate = Path(anchor_dir) / parsed
            is_relative = True

    # Reject symlinks / Windows junctions / reparse points along the entire candidate ancestor chain.
    cur = candidate
    while True:
        if os.path.lexists(cur) and _is_reparse_or_symlink(cur):
            raise ValueError("目标目录包含符号链接或重解析点，已拒绝写入")
        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    # Verify the deepest existing ancestor does not redirect via symlink/reparse to a different realpath.
    existing = candidate
    while not os.path.lexists(existing) and existing.parent != existing:
        existing = existing.parent
    if os.path.lexists(existing):
        abs_existing = os.path.normcase(os.path.abspath(str(existing)))
        real_existing = os.path.normcase(os.path.realpath(str(existing)))
        if abs_existing != real_existing:
            raise ValueError("目标目录存在重解析点或符号链接越界，已拒绝写入")

    # Enforce strict containment inside anchor_dir for relative / anchored targets.
    if anchor_dir is not None and is_relative:
        anchor_path = Path(anchor_dir)
        if os.path.lexists(anchor_path) and _is_reparse_or_symlink(anchor_path):
            raise ValueError("基准目录为符号链接或重解析点，已拒绝写入")
        real_anchor = Path(os.path.realpath(str(anchor_path)))
        real_cand = Path(os.path.realpath(str(candidate)))
        try:
            in_anchor = real_cand.is_relative_to(real_anchor)
        except ValueError:
            in_anchor = False
        if not in_anchor:
            raise ValueError("目标目录越出允许基准目录范围，已拒绝写入")

    return candidate


def _allocate_unique_unpack_dir(parent_dir: Path, base_name: str) -> Path:
    """Return a non-existing sibling folder inside *parent_dir* so archive unpack never overwrites existing files."""
    clean_name = Path(str(base_name or "unpacked").strip()).name
    if not clean_name or clean_name in (".", ".."):
        clean_name = "unpacked"
    first = parent_dir / clean_name
    if not os.path.lexists(first):
        return first
    for idx in range(1, 200):
        cand = parent_dir / f"{clean_name}_{idx}"
        if not os.path.lexists(cand):
            return cand
    for _ in range(32):
        cand = parent_dir / f"{clean_name}_{uuid.uuid4().hex[:6]}"
        if not os.path.lexists(cand):
            return cand
    raise FileExistsError("目标目录同名解压目录过多，已取消解压以防覆盖")


def _move_file_without_overwrite(src: Path, dest_dir: Path, filename: str) -> Path:
    """Move *src* into *dest_dir* atomically without ever silently overwriting an existing file or symlink."""
    clean_name = Path(str(filename or src.name)).name
    if not clean_name or clean_name in (".", ".."):
        raise ValueError("源文件名无效")
    stem = Path(clean_name).stem
    suffix = Path(clean_name).suffix

    candidates: list[Path] = [dest_dir / clean_name]
    candidates.extend(dest_dir / f"{stem}_{i}{suffix}" for i in range(1, 200))
    candidates.extend(dest_dir / f"{stem}_{uuid.uuid4().hex[:6]}{suffix}" for _ in range(32))

    bin_flag = getattr(os, "O_BINARY", 0)
    for target in candidates:
        if os.path.lexists(target):
            continue
        # Fast path: same-volume hardlink fails atomically with FileExistsError if target appears concurrently.
        try:
            os.link(str(src), str(target))
        except FileExistsError:
            continue
        except OSError:
            pass
        else:
            try:
                os.unlink(str(src))
            except OSError:
                try:
                    os.unlink(str(target))
                except OSError:
                    pass
                raise
            return target

        # Cross-volume / non-hardlink fallback: exclusive create (O_CREAT | O_EXCL) guarantees zero overwrite.
        try:
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | bin_flag, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as dst_fp, open(src, "rb") as src_fp:
                shutil.copyfileobj(src_fp, dst_fp, length=256 * 1024)
                dst_fp.flush()
                try:
                    os.fsync(dst_fp.fileno())
                except OSError:
                    pass
            try:
                shutil.copystat(str(src), str(target))
            except OSError:
                pass
            os.unlink(str(src))
            return target
        except BaseException:
            try:
                os.unlink(str(target))
            except OSError:
                pass
            raise
    raise FileExistsError("目标目录存在过多同名文件，已取消移动以防覆盖")


class PasswordVaultStore:
    """Bounded local store of archive unpack passwords bound to tasks/folders/platforms.

    Passwords are DPAPI-encrypted per entry; legacy plaintext rows stay readable and are
    rewritten as envelopes by the next successful save.
    """

    def __init__(self, base_dir: Path | None = None):
        self._dir = Path(base_dir) if base_dir is not None else app_dir()
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._dir / VAULT_FILENAME

    @property
    def backup_path(self) -> Path:
        return self._dir / f"{VAULT_FILENAME}.bad"

    def _quarantine_corrupt(self) -> None:
        try:
            raw = self.path.read_bytes()
        except OSError:
            return
        if len(raw) > MAX_VAULT_BYTES * 2:
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        # Preserve the canonical .bad path on first quarantine; never overwrite an existing .bad backup.
        candidates = [
            self.backup_path,
            self._dir / f"{VAULT_FILENAME}.bad-{time.strftime('%Y%m%d-%H%M%S')}",
            self._dir / f"{VAULT_FILENAME}.bad-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
        ]
        for dst in candidates:
            try:
                fd = os.open(str(dst), flags, 0o600)
            except FileExistsError:
                continue
            except OSError:
                return
            try:
                with os.fdopen(fd, "wb") as fp:
                    fp.write(raw)
                return
            except OSError:
                return

    def _read_rows(self) -> list[Any]:
        if not self.path.is_file():
            return []
        try:
            if _is_reparse_or_symlink(self.path):
                raise VaultError("拒绝读取解压密码库的链接或重解析点")
            if self.path.stat().st_size > MAX_VAULT_BYTES:
                raise VaultError("解压密码库文件超出安全大小上限")
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except VaultError:
            raise
        except (OSError, ValueError, UnicodeDecodeError):
            self._quarantine_corrupt()
            raise VaultError("解压密码库已损坏；已保留 .bad 备份且拒绝覆盖") from None
        rows = raw.get("entries") if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            self._quarantine_corrupt()
            raise VaultError("解压密码库结构无效；已保留 .bad 备份且拒绝覆盖")
        return rows

    def load(self) -> tuple[PasswordVaultEntry, ...]:
        with self._lock:
            rows = self._read_rows()
            if not rows:
                return ()
            secrets = _PasswordVaultSecrets()
            out: list[PasswordVaultEntry] = []
            legacy_seen = False
            for row in rows:
                if not isinstance(row, dict):
                    self._quarantine_corrupt()
                    raise VaultError("解压密码库条目结构无效；已保留 .bad 备份且拒绝覆盖")
                try:
                    pwd, legacy = _decode_vault_password(row.get("password"), secrets)
                except VaultError:
                    self._quarantine_corrupt()
                    raise
                legacy_seen = legacy_seen or legacy
                item = dict(row)
                item["password"] = pwd
                try:
                    entry = PasswordVaultEntry.from_dict(item)
                except (ValueError, TypeError):
                    self._quarantine_corrupt()
                    raise VaultError("解压密码库条目无效；已保留 .bad 备份且拒绝覆盖") from None
                out.append(entry)
                if len(out) >= MAX_VAULT_ENTRIES:
                    break
            if legacy_seen:
                _log.info("解压密码库含旧版明文条目，下次保存时自动迁移为 DPAPI 加密")
            return tuple(out)

    def save(self, entries: Iterable[PasswordVaultEntry]) -> bool:
        with self._lock:
            if _is_reparse_or_symlink(self.path):
                raise VaultError("拒绝写入解压密码库的链接或重解析点")
            # Refuse to overwrite an unreadable store: a corrupt vault must never be replaced silently.
            if self.path.is_file():
                self._read_rows()
            items = list(entries)[:MAX_VAULT_ENTRIES]
            secrets = _PasswordVaultSecrets()
            rows: list[dict[str, Any]] = []
            for entry in items:
                row = entry.to_dict()
                row["password"] = _encode_vault_password(entry.password, secrets)
                rows.append(row)
            payload = {"schema": 2, "entries": rows}
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            try:
                self._dir.mkdir(parents=True, exist_ok=True)
                wrote = False
                try:
                    from .proxy_secrets import ProxySecretError, private_write

                    private_write(self.path, text.encode("utf-8"))
                    wrote = True
                except (ProxySecretError, ImportError):
                    wrote = False
                if not wrote:
                    durable.atomic_write_text(self.path, text)
                    if os.name != "nt":
                        try:
                            os.chmod(self.path, 0o600)
                        except OSError:
                            pass
                return True
            except OSError:
                return False

    def remember(
        self,
        password: str,
        *,
        label: str = "",
        platform: str = "",
        task_id: str = "",
        folder: str = "",
    ) -> bool:
        """Remember one password; returns whether the encrypted store was committed."""
        pwd = str(password or "").strip()[:128]
        if not pwd:
            raise ValueError("密码不能为空")
        with self._lock:
            cur = list(self.load())
            norm_plat = str(platform or "").strip().lower()
            norm_folder = str(folder or "").strip()
            norm_tid = str(task_id or "").strip()
            for idx, existing in enumerate(cur):
                if existing.password == pwd and existing.task_id == norm_tid and existing.folder == norm_folder:
                    updated = PasswordVaultEntry(
                        id=existing.id,
                        password=pwd,
                        label=label or existing.label,
                        platform=norm_plat or existing.platform,
                        task_id=norm_tid,
                        folder=norm_folder,
                        created_at=existing.created_at or time.time(),
                        used_count=existing.used_count + 1,
                    )
                    cur.pop(idx)
                    cur.insert(0, updated)
                    return self.save(cur)
            entry = PasswordVaultEntry(
                id=f"pv_{uuid.uuid4().hex[:8]}",
                password=pwd,
                label=str(label or "")[:120],
                platform=norm_plat,
                task_id=norm_tid,
                folder=norm_folder,
                created_at=time.time(),
                used_count=1,
            )
            cur.insert(0, entry)
            return self.save(cur)

    def remove(self, entry_id: str) -> bool:
        with self._lock:
            cur = list(self.load())
            nxt = [e for e in cur if e.id != entry_id]
            if len(nxt) == len(cur):
                return False
            return self.save(nxt)

    def candidates_for(
        self,
        *,
        task_id: str = "",
        folder: str = "",
        platform: str = "",
        title_hint: str = "",
        include_fallbacks: bool = False,
    ) -> list[str]:
        with self._lock:
            try:
                entries = list(self.load())
            except VaultError:
                _log.warning("解压密码库不可用，已跳过密码自动匹配（原始文件未被修改）")
                return []
        scored: list[tuple[int, int, str]] = []
        norm_tid = str(task_id or "").strip()
        norm_folder = os.path.normcase(str(folder or "").strip()) if folder else ""
        norm_plat = str(platform or "").strip().lower()
        norm_hint = str(title_hint or "").strip().lower()

        for idx, e in enumerate(entries):
            tid_hit = bool(norm_tid and e.task_id and e.task_id == norm_tid)
            folder_hit = bool(norm_folder and e.folder and os.path.normcase(e.folder) == norm_folder)
            plat_hit = bool(norm_plat and e.platform and e.platform == norm_plat)
            label_hit = bool(norm_hint and e.label and e.label.lower() in norm_hint)
            matched = tid_hit or folder_hit or plat_hit or label_hit
            is_scoped = bool(e.task_id or e.folder or e.platform)
            if is_scoped and not matched:
                if not include_fallbacks:
                    continue
                # Lower-priority fallback: cross-platform site passwords rank ahead of other-task/folder entries.
                base = -50 if (e.platform and not e.task_id and not e.folder) else -100
                score = base + min(10, e.used_count)
                scored.append((-score, idx, e.password))
                continue
            score = 0
            if tid_hit:
                score += 100
            if folder_hit:
                score += 60
            if plat_hit:
                score += 20
            if label_hit:
                score += 15
            if not is_scoped:
                score += 5
            score += min(10, e.used_count)
            scored.append((-score, idx, e.password))

        scored.sort()
        out: list[str] = []
        for _s, _i, pwd in scored:
            if pwd and pwd not in out:
                out.append(pwd)
                if len(out) >= MAX_VAULT_CANDIDATES:
                    break
        return out

    def probe_health(self) -> tuple[str, str]:
        """Passively inspect vault readability, writability and DPAPI decryption without modifying disk files.

        Returns ``(state, guidance)`` where *state* is ``"ok"``, ``"read_only"``, or ``"decrypt_failed"``.
        """
        with self._lock:
            if not os.path.lexists(self.path):
                if os.path.lexists(self._dir) and not _is_writable_path(self._dir):
                    return (
                        "read_only",
                        "凭据目录处于只读状态，无法保存解压密码；请检查目录写入权限后重试。",
                    )
                return ("ok", "")
            if _is_reparse_or_symlink(self.path):
                return (
                    "decrypt_failed",
                    "解压密码库为符号链接或重解析点，已拒绝读取；请移除异常链接并在备份后重建。",
                )
            read_only = not _is_writable_path(self.path)
            try:
                if self.path.stat().st_size > MAX_VAULT_BYTES:
                    return (
                        "decrypt_failed",
                        "解压密码库文件超出安全大小上限；原文件已保留，请检查备份后重新初始化。",
                    )
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                rows = raw.get("entries") if isinstance(raw, dict) else raw
                if not isinstance(rows, list):
                    raise VaultError("结构无效")
                if rows:
                    secrets = _PasswordVaultSecrets()
                    for row in rows[:MAX_VAULT_ENTRIES]:
                        if not isinstance(row, dict):
                            raise VaultError("条目无效")
                        pwd, _legacy = _decode_vault_password(row.get("password"), secrets)
                        item = dict(row)
                        item["password"] = pwd
                        PasswordVaultEntry.from_dict(item)
            except (VaultError, ValueError, TypeError, UnicodeDecodeError, OSError):
                return (
                    "decrypt_failed",
                    "解压密码库解密校验失败（可能为跨 Windows 用户迁移或文件损坏）；"
                    "原文件未被修改，请使用原账号登录或备份后移除损坏文件以重建。",
                )
            if read_only:
                return (
                    "read_only",
                    "解压密码库文件为只读，无法保存新增或删除操作；请取消文件只读属性后重试。",
                )
            return ("ok", "")

    def redacted_entries(self) -> list[dict[str, Any]]:
        with self._lock:
            try:
                entries = self.load()
            except VaultError:
                _log.warning("解压密码库不可用，脱敏视图已跳过（原始文件未被修改）")
                return []
        return [
            {
                "id": e.id,
                "masked_password": mask_secret(e.password),
                "label": e.label,
                "platform": e.platform,
                "folder": e.folder,
                "used_count": e.used_count,
            }
            for e in entries
        ]


@dataclass(frozen=True)
class AutomationRule:
    id: str
    name: str
    enabled: bool = True
    trigger: str = "task_done"
    platforms: tuple[str, ...] = ()
    file_kinds: tuple[str, ...] = ()
    keyword_regex: str = ""
    min_size_mb: float = 0.0
    actions: tuple[str, ...] = ("notify",)
    webhook_url: str = ""
    target_dir: str = ""
    audio_format: str = "mp3"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["platforms"] = list(self.platforms)
        d["file_kinds"] = list(self.file_kinds)
        d["actions"] = list(self.actions)
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AutomationRule":
        if not isinstance(raw, dict):
            raise ValueError("自动化规则必须是对象")
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ValueError("规则名称不能为空")
        acts = tuple(a for a in (raw.get("actions") or ("notify",)) if str(a) in _VALID_ACTIONS)
        return cls(
            id=str(raw.get("id") or f"ar_{uuid.uuid4().hex[:8]}")[:64],
            name=name[:100],
            enabled=bool(raw.get("enabled", True)),
            trigger=str(raw.get("trigger") or "task_done"),
            platforms=tuple(str(p).strip().lower() for p in (raw.get("platforms") or ()) if str(p).strip()),
            file_kinds=tuple(str(k).strip().lower() for k in (raw.get("file_kinds") or ()) if str(k).strip()),
            keyword_regex=str(raw.get("keyword_regex") or "")[:200],
            min_size_mb=max(0.0, float(raw.get("min_size_mb", 0.0) or 0.0)),
            actions=acts or ("notify",),
            webhook_url=str(raw.get("webhook_url") or "").strip()[:500],
            target_dir=str(raw.get("target_dir") or "").strip()[:300],
            audio_format="m4a" if str(raw.get("audio_format") or "").lower() == "m4a" else "mp3",
        )


def default_automation_presets() -> tuple[AutomationRule, ...]:
    """Curated automation presets (disabled by default until opted-in by the user)."""
    return (
        AutomationRule(
            id="preset_auto_unpack",
            name="网盘压缩包完成自动安全解压（联动密码库）",
            enabled=False,
            platforms=("lanzou", "ctfile", "quark", "uc", "baidu", "pan123", "aliyun"),
            file_kinds=("archive",),
            actions=("auto_unpack", "notify"),
        ),
        AutomationRule(
            id="preset_remux_mp4",
            name="非 MP4 视频完成自动无损封装 MP4",
            enabled=False,
            file_kinds=("video",),
            keyword_regex=r"\.(mkv|flv|ts|webm)$",
            actions=("remux_mp4",),
        ),
        AutomationRule(
            id="preset_categorize",
            name="下载完成后按扩展名自动归类整理",
            enabled=False,
            actions=("categorize_move",),
        ),
        AutomationRule(
            id="preset_hires_music",
            name="Hi-Res 无损音乐包自动安全解压与归类（联动密码库）",
            enabled=False,
            platforms=("baidu", "quark", "uc", "aliyun", "pan123", "lanzou", "ctfile"),
            file_kinds=("archive", "audio"),
            keyword_regex=r"(flac|wav|dsd|dsf|dff|hi-?res|24bit|96khz|无损|cnhifi)",
            actions=("auto_unpack", "categorize_move", "notify"),
        ),
    )


class AutomationRuleStore:
    """Persists user automation rules in %APPDATA%\\COZONE\\automation_rules.json."""

    def __init__(self, base_dir: Path | None = None):
        self._dir = Path(base_dir) if base_dir is not None else app_dir()
        self._lock = threading.RLock()
        self.last_load_source: str = ""
        self.last_load_error: str = ""

    @property
    def path(self) -> Path:
        return self._dir / RULES_FILENAME

    def probe_health(self) -> tuple[str, str]:
        """Passively check whether the rules file is writable or locked."""
        with self._lock:
            if not os.path.lexists(self.path):
                if os.path.lexists(self._dir) and not _is_writable_path(self._dir):
                    return ("read_only", "规则目录为只读，无法保存自动化规则；请检查写入权限。")
                return ("ok", "")
            if _is_reparse_or_symlink(self.path):
                return ("error", "自动化规则文件为符号链接或重解析点，已拒绝写入。")
            if not _is_writable_path(self.path):
                return ("read_only", "自动化规则文件为只读，请取消只读属性后再保存更改。")
            return ("ok", "")

    def load(self) -> tuple[AutomationRule, ...]:
        with self._lock:
            if not os.path.lexists(self.path):
                bak = durable.bak_path(self.path)
                if not os.path.lexists(bak):
                    self.last_load_source = "missing"
                    self.last_load_error = ""
                    return ()
            if os.path.lexists(self.path) and _is_reparse_or_symlink(self.path):
                self.last_load_source = "error"
                self.last_load_error = "拒绝读取自动化规则的符号链接或重解析点"
                return ()
            res = durable.read_json(
                self.path,
                expect=(dict, list),
                retries=durable.GUI_RETRIES,
                max_wait=durable.GUI_MAX_WAIT,
            )
            self.last_load_source = res.source
            self.last_load_error = res.error
            raw = res.data
            if raw is None:
                return ()
            rows = raw.get("rules") if isinstance(raw, dict) else raw
            if not isinstance(rows, list):
                return ()
            out: list[AutomationRule] = []
            seen: set[str] = set()
            for r in rows:
                try:
                    rule = AutomationRule.from_dict(r)
                except (ValueError, TypeError):
                    continue
                if rule.id not in seen:
                    seen.add(rule.id)
                    out.append(rule)
                    if len(out) >= MAX_AUTOMATION_RULES:
                        break
            return tuple(out)

    def save(self, rules: Iterable[AutomationRule]) -> bool:
        """Atomically persist rules via :mod:`cozone.core.durable` and propagate :class:`OSError` cleanly."""
        with self._lock:
            if os.path.lexists(self._dir) and _is_reparse_or_symlink(self._dir):
                raise OSError("拒绝写入自动化规则的符号链接或重解析点目录")
            if os.path.lexists(self.path) and _is_reparse_or_symlink(self.path):
                raise OSError("拒绝写入自动化规则的符号链接或重解析点文件")
            items = list(rules)[:MAX_AUTOMATION_RULES]
            payload = {"schema": 1, "rules": [r.to_dict() for r in items]}
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            durable.atomic_write_text(self.path, text, keep_bak=0)
            return True

    def upsert(self, rule: AutomationRule) -> None:
        with self._lock:
            cur = [r for r in self.load() if r.id != rule.id]
            cur.insert(0, rule)
            self.save(cur)

    def remove(self, rule_id: str) -> bool:
        with self._lock:
            cur = list(self.load())
            nxt = [r for r in cur if r.id != rule_id]
            if len(nxt) == len(cur):
                return False
            return self.save(nxt)


@dataclass(frozen=True)
class TaskAutomationContext:
    task_id: str
    platform: str
    title: str
    url: str
    folder: str = ""
    file_path: str = ""
    file_kind: str = ""
    size_bytes: int = 0
    extra_passwords: tuple[str, ...] = ()

    @property
    def effective_kind(self) -> str:
        if self.file_kind:
            return self.file_kind.lower()
        target = self.file_path or self.title
        return detect_file_kind(target)


@dataclass
class AutomationActionResult:
    rule_id: str
    rule_name: str
    action: str
    status: str  # "ok" | "skipped" | "error" | "dry_run"
    detail: str = ""


@dataclass
class AutomationExecutionReport:
    task_id: str
    dry_run: bool
    matched_rules: list[str] = field(default_factory=list)
    results: list[AutomationActionResult] = field(default_factory=list)
    notifications: list[str] = field(default_factory=list)


def _is_loopback_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _validate_webhook_url(raw_url: str) -> str:
    """Only http(s) webhooks to this machine's loopback interface are allowed (no SSRF)."""
    u = str(raw_url or "").strip()
    if not u:
        raise ValueError("Webhook URL 为空")
    sp = urlsplit(u)
    if sp.scheme not in ("http", "https"):
        raise ValueError("Webhook 仅支持 http/https 协议")
    if sp.username is not None or sp.password is not None:
        raise ValueError("Webhook URL 不允许包含用户名或密码")
    host = (sp.hostname or "").strip()
    if not host:
        raise ValueError("Webhook 缺少主机名")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError:
            raise ValueError(f"Webhook 主机无法解析：{host}") from None
        targets: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for info in infos:
            addr = str(info[4][0]).split("%", 1)[0]
            try:
                targets.append(ipaddress.ip_address(addr))
            except ValueError:
                raise ValueError(f"Webhook 主机解析结果无效：{host}") from None
        if not targets:
            raise ValueError(f"Webhook 主机无法解析：{host}")
    else:
        targets = [literal]
    for ip in targets:
        if not _is_loopback_address(ip):
            raise ValueError("Webhook 仅允许本机回环地址（127.0.0.0/8 或 ::1）")
    return u


def _default_webhook_sender(url: str, payload: dict[str, Any]) -> tuple[bool, str]:
    import requests

    with requests.Session() as sess:
        sess.trust_env = False
        # No redirects: a 30x would bypass the loopback-only validation above.
        resp = sess.post(url, json=payload, timeout=5.0, allow_redirects=False)
        if 200 <= resp.status_code < 300:
            return True, f"HTTP {resp.status_code}"
        return False, f"HTTP {resp.status_code}"


class AutomationRuleEngine:
    """Matches completed tasks against AutomationRules and runs safe post-download pipelines."""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        rule_store: AutomationRuleStore | None = None,
        vault: PasswordVaultStore | None = None,
        ffmpeg_bin: str | None = None,
        webhook_sender: Callable[[str, dict[str, Any]], tuple[bool, str]] | None = None,
    ):
        root = Path(base_dir) if base_dir is not None else app_dir()
        self.rule_store = rule_store or AutomationRuleStore(root)
        self.vault = vault or PasswordVaultStore(root)
        self._ffmpeg_bin = ffmpeg_bin
        self._webhook_sender = webhook_sender or _default_webhook_sender

    @staticmethod
    def matches(rule: AutomationRule, ctx: TaskAutomationContext) -> bool:
        if not rule.enabled:
            return False
        if rule.platforms and ctx.platform.lower() not in rule.platforms:
            return False
        if rule.file_kinds and ctx.effective_kind not in rule.file_kinds:
            return False
        if rule.min_size_mb > 0 and ctx.size_bytes < int(rule.min_size_mb * 1024 * 1024):
            return False
        if rule.keyword_regex:
            try:
                pat = re.compile(rule.keyword_regex, re.I)
            except re.error:
                return False
            haystack = " ".join((ctx.title, ctx.file_path, ctx.url))
            if not pat.search(haystack):
                return False
        return True

    def execute_task_done(
        self,
        ctx: TaskAutomationContext,
        *,
        rules: Iterable[AutomationRule] | None = None,
        dry_run: bool = False,
    ) -> AutomationExecutionReport:
        report = AutomationExecutionReport(task_id=ctx.task_id, dry_run=dry_run)
        rule_list = list(rules) if rules is not None else list(self.rule_store.load())

        for rule in rule_list:
            if not self.matches(rule, ctx):
                continue
            report.matched_rules.append(rule.id)
            for act in rule.actions:
                if dry_run:
                    report.results.append(
                        AutomationActionResult(
                            rule_id=rule.id,
                            rule_name=rule.name,
                            action=act,
                            status="dry_run",
                            detail=f"将对 {ctx.title or ctx.task_id} 执行 {act}",
                        )
                    )
                    continue
                res = self._run_action(rule, act, ctx)
                report.results.append(res)
                if res.status == "ok" and res.detail:
                    report.notifications.append(res.detail)
        return report

    def _run_action(self, rule: AutomationRule, action: str, ctx: TaskAutomationContext) -> AutomationActionResult:
        if action == "auto_unpack":
            arc = Path(ctx.file_path) if ctx.file_path and Path(ctx.file_path).is_file() else None
            if arc is None or not str(arc).lower().endswith((".zip", ".7z", ".rar")):
                arc = find_extractable_archive(ctx.folder, ctx.title)
            if arc is None or not arc.is_file():
                return AutomationActionResult(rule.id, rule.name, action, "skipped", "未发现可解压压缩包")
            if _is_reparse_or_symlink(arc):
                return AutomationActionResult(rule.id, rule.name, action, "error", "拒绝解压符号链接或重解析点压缩包")
            try:
                unpack_root = (
                    validate_destination_path(rule.target_dir, anchor_dir=arc.parent)
                    if rule.target_dir
                    else validate_destination_path(arc.parent)
                )
                unpack_root.mkdir(parents=True, exist_ok=True)
                unpack_root = (
                    validate_destination_path(rule.target_dir, anchor_dir=arc.parent)
                    if rule.target_dir
                    else validate_destination_path(arc.parent)
                )
                base_folder = default_extract_dir(arc).name
                dest_target = _allocate_unique_unpack_dir(unpack_root, base_folder)
            except (ValueError, OSError) as exc:
                return AutomationActionResult(rule.id, rule.name, action, "error", str(exc))
            vault_pwds = self.vault.candidates_for(
                task_id=ctx.task_id,
                folder=ctx.folder or str(arc.parent),
                platform=ctx.platform,
                title_hint=ctx.title or arc.name,
                include_fallbacks=True,
            )
            cand_pwds = collect_candidate_passwords(
                arc.parent,
                extra_passwords=ctx.extra_passwords,
                vault_passwords=vault_pwds,
            )
            try:
                dest, cnt, used = extract_archive_with_passwords(arc, dest_dir=dest_target, passwords=cand_pwds)
                if used:
                    self.vault.remember(used, label=arc.name, platform=ctx.platform, task_id=ctx.task_id, folder=str(arc.parent))
                return AutomationActionResult(rule.id, rule.name, action, "ok", f"已自动解压 {cnt} 个文件到 {dest.name}")
            except Exception as exc:
                return AutomationActionResult(rule.id, rule.name, action, "error", str(exc))

        if action == "remux_mp4":
            fp = Path(ctx.file_path) if ctx.file_path else None
            if fp is None or not fp.is_file() or fp.suffix.lower() == ".mp4":
                return AutomationActionResult(rule.id, rule.name, action, "skipped", "非可封装非 MP4 视频文件")
            try:
                dst = remux_to_mp4(fp, ffmpeg_bin=self._ffmpeg_bin)
                return AutomationActionResult(rule.id, rule.name, action, "ok", f"已自动无损封装 MP4：{dst.name}")
            except Exception as exc:
                return AutomationActionResult(rule.id, rule.name, action, "error", str(exc))

        if action == "extract_audio":
            fp = Path(ctx.file_path) if ctx.file_path else None
            if fp is None or not fp.is_file() or detect_file_kind(fp) not in ("video", "audio"):
                return AutomationActionResult(rule.id, rule.name, action, "skipped", "无有效视频/音频输入")
            try:
                dst = extract_audio_track(fp, fmt=rule.audio_format, ffmpeg_bin=self._ffmpeg_bin)
                return AutomationActionResult(rule.id, rule.name, action, "ok", f"已提取音轨：{dst.name}")
            except Exception as exc:
                return AutomationActionResult(rule.id, rule.name, action, "error", str(exc))

        if action == "categorize_move":
            fp = Path(ctx.file_path) if ctx.file_path else None
            if fp is None or not fp.is_file():
                return AutomationActionResult(rule.id, rule.name, action, "skipped", "目标文件不存在")
            if _is_reparse_or_symlink(fp):
                return AutomationActionResult(rule.id, rule.name, action, "error", "拒绝移动符号链接或重解析点文件")
            sub = categorize_takeover_subdir(fp.name)
            try:
                base_root = (
                    validate_destination_path(rule.target_dir, anchor_dir=fp.parent)
                    if rule.target_dir
                    else validate_destination_path(fp.parent)
                )
                dest_dir = validate_destination_path(sub, anchor_dir=base_root)
            except ValueError as exc:
                return AutomationActionResult(rule.id, rule.name, action, "error", str(exc))
            if os.path.normcase(os.path.realpath(str(dest_dir))) == os.path.normcase(os.path.realpath(str(fp.parent))):
                return AutomationActionResult(rule.id, rule.name, action, "skipped", "已在目标分类目录内")
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_dir = validate_destination_path(sub, anchor_dir=base_root)
                target = _move_file_without_overwrite(fp, dest_dir, fp.name)
                return AutomationActionResult(rule.id, rule.name, action, "ok", f"已归类移动到 {sub}/{target.name}")
            except (OSError, ValueError) as exc:
                return AutomationActionResult(rule.id, rule.name, action, "error", str(exc))

        if action == "notify":
            return AutomationActionResult(rule.id, rule.name, action, "ok", f"规则「{rule.name}」已触发：{ctx.title or ctx.task_id}")

        if action == "webhook":
            try:
                safe_url = _validate_webhook_url(rule.webhook_url)
                ok, msg = self._webhook_sender(
                    safe_url,
                    {
                        "event": "task_done",
                        "task_id": ctx.task_id,
                        "platform": ctx.platform,
                        "title": ctx.title,
                        "kind": ctx.effective_kind,
                        "folder": ctx.folder,
                    },
                )
                return AutomationActionResult(rule.id, rule.name, action, "ok" if ok else "error", f"Webhook: {msg}")
            except Exception as exc:
                return AutomationActionResult(rule.id, rule.name, action, "error", str(exc))

        return AutomationActionResult(rule.id, rule.name, action, "skipped", f"未知动作 {action}")
