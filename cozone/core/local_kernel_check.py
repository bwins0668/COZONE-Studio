"""DRAFT: strict, bounded wire protocol; no imports of kernels, settings or Qt."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, fields

MAX_WIRE_BYTES = 65536
KERNELS = frozenset({"gallery_dl", "yt_dlp"})
STATES = frozenset({"unchecked", "snapshot", "passed", "failed", "missing", "unknown", "timeout", "cancelled", "error"})
CHECK_STATES = frozenset({"passed", "failed", "missing", "unknown"})


def actual_version_known(value):
    return (isinstance(value, str) and value.casefold() not in {"unknown", "none", "not_installed"}
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.!+_-]{0,95}", value) is not None)


def _text(value, limit=512):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("text")
    value.encode("utf-8")


def _digest(value, optional=False):
    if not isinstance(value, str) or not (optional and value == "" or re.fullmatch(r"[0-9a-f]{64}", value)):
        raise ValueError("digest")


def _object(value, cls):
    if not isinstance(value, dict) or set(value) != {f.name for f in fields(cls)}:
        raise ValueError("fields")


def _wire(value):
    data = json.dumps({"version": 1, **value}, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_WIRE_BYTES:
        raise ValueError("wire size")
    return data


def _read(data):
    if not isinstance(data, bytes) or len(data) > MAX_WIRE_BYTES:
        raise ValueError("wire size")
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict) or type(value.get("version")) is not int or value.pop("version", None) != 1:
        raise ValueError("version")
    return value


@dataclass(frozen=True)
class KernelExpectation:
    name: str
    version: str = ""
    source: str = "unknown"          # builtin/updated/frozen/unknown, never an execution path


@dataclass(frozen=True)
class KernelSourcePin:
    name: str
    origin: str
    fingerprint: str
    source: str


@dataclass(frozen=True)
class KernelCheckContext:
    platform_key: str
    declaration_sha256: str
    registry_sha256: str
    evidence_sha256: str
    source_fingerprint: str           # owner's cached source snapshot identity, not a version claim
    app_root: str                     # helper verifies this against inherited APPDATA/COZONE
    kernels: tuple[KernelExpectation, ...]
    record_sha256: str = ""           # optional cached current.json digest; mismatch is unknown
    pins: tuple[KernelSourcePin, ...] = ()

    def validate(self):
        if not isinstance(self.platform_key, str) or not re.fullmatch(r"[a-z0-9_-]{1,64}", self.platform_key):
            raise ValueError("platform")
        for value in (self.declaration_sha256, self.registry_sha256, self.source_fingerprint):
            _digest(value)
        _digest(self.evidence_sha256, True)
        _digest(self.record_sha256, True)
        _text(self.app_root, 8192)
        if not isinstance(self.kernels, tuple) or not 1 <= len(self.kernels) <= 2:
            raise ValueError("kernel count")
        if any(not isinstance(k, KernelExpectation) for k in self.kernels):
            raise ValueError("kernel")
        if len({k.name for k in self.kernels}) != len(self.kernels):
            raise ValueError("duplicate kernel")
        for item in self.kernels:
            if not isinstance(item, KernelExpectation) or item.name not in KERNELS:
                raise ValueError("kernel")
            _text(item.version, 128)
            if item.source not in {"builtin", "updated", "frozen", "unknown"}:
                raise ValueError("source")
        if not isinstance(self.pins, tuple) or len(self.pins) > 2:
            raise ValueError("pins")
        for pin in self.pins:
            if not isinstance(pin, KernelSourcePin) or pin.name not in {k.name for k in self.kernels}:
                raise ValueError("pin")
            _text(pin.origin, 8192)
            _digest(pin.fingerprint)
            if pin.source not in {"builtin", "updated", "frozen"}:
                raise ValueError("pin source")
        if len({p.name for p in self.pins}) != len(self.pins):
            raise ValueError("duplicate pin")

    def digest(self):
        self.validate()
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class LocalKernelCheckRequest:
    request_id: str
    generation: int
    context: KernelCheckContext
    check: bool = False
    phase: str = "check"

    def to_bytes(self):
        data = _wire(asdict(self))
        self.from_bytes(data)
        return data

    @classmethod
    def from_bytes(cls, data):
        value = _read(data)
        _object(value, cls)
        if not isinstance(value["request_id"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value["request_id"]):
            raise ValueError("request id")
        if type(value["generation"]) is not int or not 0 <= value["generation"] < 2 ** 63:
            raise ValueError("generation")
        if type(value["check"]) is not bool:
            raise ValueError("check")
        if value["phase"] not in ("snapshot", "check"):
            raise ValueError("phase")
        context = value["context"]
        _object(context, KernelCheckContext)
        if not isinstance(context["kernels"], list):
            raise ValueError("kernels")
        for item in context["kernels"]:
            _object(item, KernelExpectation)
        context["kernels"] = tuple(KernelExpectation(**item) for item in context["kernels"])
        if not isinstance(context["pins"], list):
            raise ValueError("pins")
        for item in context["pins"]:
            _object(item, KernelSourcePin)
        context["pins"] = tuple(KernelSourcePin(**item) for item in context["pins"])
        value["context"] = KernelCheckContext(**context)
        value["context"].validate()
        return cls(**value)


@dataclass(frozen=True)
class LocalCallCheck:
    name: str
    state: str
    reason: str = ""


@dataclass(frozen=True)
class KernelObservation:
    name: str
    version: str
    source: str
    origin: str
    fingerprint: str
    checks: tuple[LocalCallCheck, ...]


@dataclass(frozen=True)
class LocalKernelCheckResponse:
    request_id: str
    generation: int
    platform_key: str
    context_digest: str
    state: str = "unchecked"
    reason: str = "not_requested"
    observations: tuple[KernelObservation, ...] = ()
    advice: tuple[str, ...] = ()
    record_sha256: str = ""

    def matches(self, request):
        identity = (self.request_id, self.generation, self.platform_key, self.context_digest) == (
            request.request_id, request.generation, request.context.platform_key, request.context.digest())
        expected = {k.name for k in request.context.kernels}
        actual = {k.name for k in self.observations}
        return identity and actual <= expected and (self.state not in {"passed", "snapshot"} or actual == expected)

    @classmethod
    def failure(cls, request, state, reason):
        advice = ("重试本地检查；若来源或版本已改变，先刷新支持详情。",)
        if state == "timeout":
            advice = ("本地检查未在时限内完成，未确认兼容。关闭仍会回收原进程；稍后可重试。",)
        return cls(request.request_id, request.generation, request.context.platform_key, request.context.digest(),
                   state, reason, advice=advice)

    def to_bytes(self):
        data = _wire(asdict(self))
        self.from_bytes(data)
        return data

    @classmethod
    def from_bytes(cls, data):
        value = _read(data)
        _object(value, cls)
        if not isinstance(value["request_id"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value["request_id"]):
            raise ValueError("request id")
        if type(value["generation"]) is not int or not 0 <= value["generation"] < 2 ** 63:
            raise ValueError("generation")
        if not isinstance(value["platform_key"], str) or not re.fullmatch(r"[a-z0-9_-]{1,64}", value["platform_key"]):
            raise ValueError("platform")
        _digest(value["context_digest"])
        _digest(value["record_sha256"], True)
        if not isinstance(value["state"], str) or value["state"] not in STATES \
                or not isinstance(value["reason"], str) or not re.fullmatch(r"[a-z_]{1,80}", value["reason"]):
            raise ValueError("state/reason")
        if not isinstance(value["advice"], list) or len(value["advice"]) > 8:
            raise ValueError("advice")
        for text in value["advice"]:
            _text(text, 1024)
        value["advice"] = tuple(value["advice"])
        if not isinstance(value["observations"], list) or len(value["observations"]) > 2:
            raise ValueError("observations")
        observations = []
        for item in value["observations"]:
            _object(item, KernelObservation)
            if item["name"] not in KERNELS or item["source"] not in {"builtin", "updated", "frozen", "unknown"}:
                raise ValueError("observation source")
            _text(item["version"], 128)
            _text(item["origin"], 8192)
            _digest(item["fingerprint"], True)
            if not isinstance(item["checks"], list) or not 1 <= len(item["checks"]) <= 16:
                raise ValueError("checks")
            for check in item["checks"]:
                _object(check, LocalCallCheck)
                _text(check["name"], 80)
                _text(check["reason"], 1024)
                if check["state"] not in CHECK_STATES:
                    raise ValueError("check state")
            item["checks"] = tuple(LocalCallCheck(**check) for check in item["checks"])
            observations.append(KernelObservation(**item))
        if len({item.name for item in observations}) != len(observations):
            raise ValueError("duplicate observation")
        value["observations"] = tuple(observations)
        if value["state"] == "snapshot" and (not value["record_sha256"] or not observations or any(
                not obs.fingerprint or obs.source == "unknown" or any(c.state != "passed" for c in obs.checks)
                for obs in observations)):
            raise ValueError("unproved snapshot")
        if value["state"] == "passed" and (not observations or any(
                not actual_version_known(obs.version) or not obs.fingerprint or obs.source == "unknown"
                or any(check.state != "passed" for check in obs.checks)
                for obs in observations)):
            raise ValueError("unproved passed")
        return cls(**value)
