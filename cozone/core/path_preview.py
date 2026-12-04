"""Lexical destination descriptions and bounded helper DTOs. No filesystem access.

A volume's free space is never a proof about a descendant directory or write permission.
This module deliberately imports neither settings/router nor any Qt/engine package.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import ntpath
import re

MAX_PATH_CHARS = 8192
MAX_WIRE_BYTES = 65536
UNVERIFIED = "目录及写入权限尚未检查"


@dataclass(frozen=True)
class PathDescription:
    raw: str
    root: str = ""
    kind: str = "unknown"
    platform_rule: str = ""
    known_folder: str = ""
    directory_state: str = "unchecked"
    writable: None = None
    limitation: str = UNVERIFIED


def describe_path(raw: str, platform_rule: str = "", known_folder: str = "") -> PathDescription:
    """Describe spelling only: no expanduser/resolve/stat/exists/access or normalization by I/O."""
    value = raw if isinstance(raw, str) else ""
    rule = str(platform_rule or "")[:256]
    known = str(known_folder or "")[:MAX_PATH_CHARS]
    if len(value) > MAX_PATH_CHARS:
        return PathDescription(value[:MAX_PATH_CHARS], kind="too_long", platform_rule=rule,
                               limitation="路径过长，未检查", known_folder=known)
    if not value or any(ch in value for ch in ("\0", "\n", "\r")):
        return PathDescription(value, kind="invalid", platform_rule=rule, known_folder=known)
    spelling = value.replace("/", "\\")
    if spelling.startswith(("\\\\?\\", "\\\\.\\", "\\??\\")):
        return PathDescription(value, kind="device", platform_rule=rule, known_folder=known,
                               limitation="设备或扩展路径尚未检查")
    if spelling.startswith("\\\\"):
        drive, _tail = ntpath.splitdrive(spelling)
        return PathDescription(value, root=drive, kind="unc", platform_rule=rule, known_folder=known,
                               limitation="网络路径尚未检查，未连接共享")
    drive, tail = ntpath.splitdrive(spelling)
    if re.fullmatch(r"[A-Za-z]:", drive) and tail.startswith("\\"):
        kind = "drive_root" if not tail.strip("\\") else "drive_path"
        return PathDescription(value, drive.upper() + "\\", kind, rule, known)
    return PathDescription(value, kind="relative", platform_rule=rule, known_folder=known,
                           limitation="相对或无法确认的路径尚未检查")


@dataclass(frozen=True)
class ProbePlan:
    root: str = ""
    allowed_scope: str = "none"
    reason: str = "mapping_unknown"


def classify_probe_target(raw: str, mapping_snapshot: dict | None = None) -> ProbePlan:
    """Pure policy. A mapping is trusted only when supplied by the independent backend.

    Even a proven local drive authorizes ONLY its pinned device-volume root, never raw's tail.
    """
    description = describe_path(raw)
    if description.kind not in ("drive_root", "drive_path"):
        return ProbePlan(reason=description.kind)
    target = (mapping_snapshot or {}).get(description.root[:2], "")
    if not isinstance(target, str) or not re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+", target, re.I):
        return ProbePlan(description.root, reason="mapping_unknown_or_remote")
    return ProbePlan(description.root, "local_volume_root", "directory_unchecked")


@dataclass(frozen=True)
class ProbeRequest:
    request_id: str
    generation: int
    path: str
    inspect_root: bool = False
    platform_rule: str = ""
    known_folder: str = ""

    def description(self) -> PathDescription:
        return describe_path(self.path, self.platform_rule, self.known_folder)

    def to_bytes(self) -> bytes:
        return _wire({"version": 1, **asdict(self)})

    @classmethod
    def from_bytes(cls, data: bytes) -> ProbeRequest:
        if len(data) > MAX_WIRE_BYTES:
            raise ValueError("request too large")
        value = json.loads(data.decode("utf-8"))
        if not isinstance(value, dict) or type(value.get("version")) is not int or value.pop("version", None) != 1:
            raise ValueError("request version")
        if set(value) != set(cls.__dataclass_fields__):
            raise ValueError("request fields")
        _identity(value["request_id"], value["generation"])
        for name, limit in (("path", MAX_PATH_CHARS), ("known_folder", MAX_PATH_CHARS), ("platform_rule", 256)):
            if not isinstance(value[name], str) or len(value[name]) > limit:
                raise ValueError(name)
        if not isinstance(value["inspect_root"], bool):
            raise ValueError("inspect_root")
        return cls(**value)


@dataclass(frozen=True)
class ProbeResult:
    request_id: str
    generation: int
    description: PathDescription
    state: str = "unchecked"
    scope: str = "none"
    checked_at: float | None = None
    free_bytes: int | None = None
    total_bytes: int | None = None
    reason: str = "not_requested"
    limitation: str = UNVERIFIED

    def to_bytes(self) -> bytes:
        return _wire({"version": 1, **asdict(self)})

    @classmethod
    def from_bytes(cls, data: bytes) -> ProbeResult:
        if len(data) > MAX_WIRE_BYTES:
            raise ValueError("response too large")
        value = json.loads(data.decode("utf-8"))
        if not isinstance(value, dict) or type(value.get("version")) is not int or value.pop("version", None) != 1:
            raise ValueError("response version")
        if set(value) != set(cls.__dataclass_fields__):
            raise ValueError("response fields")
        description = value.pop("description")
        if not isinstance(description, dict) or set(description) != set(PathDescription.__dataclass_fields__):
            raise ValueError("description")
        result = cls(description=PathDescription(**description), **value)
        _identity(result.request_id, result.generation)
        if result.description.directory_state != "unchecked" or result.description.writable is not None:
            raise ValueError("helper must not assert directory/write permission")
        if result.description != describe_path(result.description.raw, result.description.platform_rule,
                                               result.description.known_folder):
            raise ValueError("nonlexical description")
        if result.state not in {"unchecked", "volume_metadata", "timeout", "cancelled", "error"}:
            raise ValueError("response state")
        for n in (result.free_bytes, result.total_bytes):
            if n is not None and (isinstance(n, bool) or not isinstance(n, int) or n < 0):
                raise ValueError("space")
        if result.scope not in {"none", "local_volume_root"}:
            raise ValueError("scope")
        for text in (result.reason, result.limitation):
            if not isinstance(text, str) or len(text) > MAX_PATH_CHARS:
                raise ValueError("response text")
        if result.state == "volume_metadata":
            stamp = result.checked_at
            if result.scope != "local_volume_root" or result.description.kind not in {"drive_root", "drive_path"} \
                    or isinstance(stamp, bool) or not isinstance(stamp, (float, int)) or not math.isfinite(stamp) \
                    or stamp < 0 or result.free_bytes is None or result.total_bytes is None \
                    or result.free_bytes > result.total_bytes:
                raise ValueError("incomplete volume metadata")
        elif result.scope != "none" or any(n is not None for n in (
                result.checked_at, result.free_bytes, result.total_bytes)):
            raise ValueError("metadata without local volume observation")
        return result


def _identity(request_id, generation):
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64:
        raise ValueError("request identity")
    if isinstance(generation, bool) or not isinstance(generation, int) or not 0 <= generation <= 2**53:
        raise ValueError("generation")


def _wire(value: dict) -> bytes:
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_WIRE_BYTES:
        raise ValueError("message too large")
    return data
