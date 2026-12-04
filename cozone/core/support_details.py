"""v0.24 additive draft. Metadata/local routing only; no extractor import or network.

An evidence SHA is an application-owned, independently reviewed trust pin, not a
digest supplied beside an arbitrary downloaded report. File existence and a
passing route never establish offline engine compatibility or online health.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

MAX_JSON_BYTES = 262144
MAX_ARTIFACT_BYTES = 16777216
MAX_CASES = 256
SCHEMA = 1  # A NEW document family, unrelated to existing platform schemas.
KERNEL_NAMES = ("own", "gallery-dl", "yt-dlp", "libtorrent", "ffmpeg", "deno", "yt-dlp-ejs")
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.!+_-]{0,95}\Z")
_SEAL = object()


class SupportValidationError(ValueError):
    """Stable reason only: do not echo report contents, URL credentials or paths."""


def _need(ok, reason):
    if not ok:
        raise SupportValidationError(reason)


def _text(value, maximum=2048, *, empty=False):
    _need(isinstance(value, str), "invalid_text")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as error:
        raise SupportValidationError("invalid_text") from error
    _need((empty or bool(value)) and size <= maximum, "invalid_text")
    _need(not any(ord(c) < 32 or ord(c) == 127 for c in value), "invalid_text")
    return value


def _keys(value, keys):
    _need(type(value) is dict and set(value) == set(keys), "invalid_fields")


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        _need(key not in out, "duplicate_key")
        out[key] = value
    return out


def _json(data):
    _need(type(data) is bytes and len(data) <= MAX_JSON_BYTES, "invalid_size")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: _need(False, "invalid_number"))
    except SupportValidationError:
        raise
    except (UnicodeError, ValueError, RecursionError) as error:
        raise SupportValidationError("invalid_json") from error


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _version(value):
    _need(isinstance(value, str) and bool(_VERSION.fullmatch(value)), "invalid_version")
    return value


def _path(value, prefix):
    _text(value, 512)
    p = PurePosixPath(value)
    _need(not p.is_absolute() and "\\" not in value and ":" not in value
          and all(s not in ("", ".", "..") for s in value.split("/"))
          and value.startswith(prefix), "invalid_artifact_path")
    return value


def _read(root, relative, maximum=MAX_ARTIFACT_BYTES):
    """Approved local bundle root only. Resolving rejects symlink/junction escape.

    This is a point-in-time read, not an atomic lease against hostile OS mutation.
    No URL, UNC root or arbitrary user-selected directory is accepted by the UI.
    """
    try:
        # Reject network syntax BEFORE any resolve/stat. Every local path segment
        # is lstat'ed from its anchor, rejecting symlinks AND Windows junctions.
        # This prevents following a report's junction into UNC during validation.
        raw_root = str(root)
        _need(not raw_root.startswith(("\\\\", "//")) and "://" not in raw_root,
              "network_root_rejected")
        base = Path(root)
        _need(base.is_absolute() and ".." not in base.parts, "invalid_root")
        target = base / relative
        segments = tuple(reversed(target.parents)) + (target,)
        for segment in segments:
            info = segment.lstat()
            _need(not stat.S_ISLNK(info.st_mode)
                  and not getattr(info, "st_file_attributes", 0) & 0x400,
                  "reparse_path_rejected")
        _need(stat.S_ISREG(info.st_mode), "artifact_not_file")
        with target.open("rb") as stream:
            data = stream.read(maximum + 1)
        _need(len(data) <= maximum, "artifact_too_large")
        return data
    except OSError as error:
        raise SupportValidationError("artifact_unreadable") from error


@dataclass(frozen=True)
class SupportEntry:
    name: str
    value: str
    detail: str


@dataclass(frozen=True)
class SupportView:
    key: str
    label: str
    summary: str
    capabilities: tuple[SupportEntry, ...] = ()
    accepted_links: tuple[SupportEntry, ...] = ()
    refused_links: tuple[SupportEntry, ...] = ()
    evidence: tuple[SupportEntry, ...] = ()
    kernel_version: str = "?"
    kernel_state: str = "unchecked"
    kernel_reason: str = "尚未检查"
    advice: tuple[str, ...] = ()
    can_check: bool = True


@dataclass(frozen=True)
class SourceRef:
    """SHA of declared test/JSON fixture bytes with CRLF converted to LF only.

    Report, event, trace and packaged-summary pins remain exact raw-byte SHA.
    BOMs, bare CR, whitespace and every other byte remain significant.
    """
    path: str
    sha256: str


@dataclass(frozen=True)
class SupportCase:
    id: str
    capability: str
    url: str
    decision: str  # accept | refuse (UNKNOWN is not an explicit refusal)
    kind: str
    tab: str
    nodeid: str
    test: SourceRef
    fixture: SourceRef


@dataclass(frozen=True)
class SupportDeclaration:
    key: str
    label: str
    summary: str
    kernels: tuple[str, ...]
    capabilities: tuple[str, ...]
    cases: tuple[SupportCase, ...]
    sha256: str


@dataclass(frozen=True)
class RouteCheck:
    case_id: str
    state: str  # matched | mismatch | unknown | error
    reason: str


@dataclass(frozen=True)
class KernelSnapshot:
    name: str
    version: str = ""
    presence: str = "unknown"  # present | missing | unknown
    source: str = "not_checked"

    def __post_init__(self):
        _need(self.presence in ("present", "missing", "unknown"), "invalid_presence")
        _need(self.name in KERNEL_NAMES, "invalid_kernel")
        _text(self.source, 128)
        if self.version:
            _version(self.version)
        _need(self.presence != "missing" or not self.version, "missing_with_version")


@dataclass(frozen=True)
class OfflineEvidence:
    declaration_sha256: str
    report_sha256: str
    versions: tuple[tuple[str, str], ...]
    case_ids: tuple[str, ...]
    _seal: object = field(default=None, repr=False, compare=False)


def _source(value, prefix):
    _keys(value, ("path", "sha256"))
    _path(value["path"], prefix)
    _need(isinstance(value["sha256"], str) and bool(_HEX.fullmatch(value["sha256"])),
          "invalid_sha256")
    return SourceRef(value["path"], value["sha256"])


def validate_declarations(data: bytes) -> tuple[SupportDeclaration, ...]:
    obj = _json(data)
    _keys(obj, ("schema", "declarations"))
    _need(type(obj["schema"]) is int and obj["schema"] == SCHEMA, "invalid_schema")
    _need(type(obj["declarations"]) is list and 0 < len(obj["declarations"]) <= 64,
          "invalid_declarations")
    result, keys = [], set()
    for item in obj["declarations"]:
        _keys(item, ("key", "label", "summary", "kernels", "capabilities", "cases"))
        key = item["key"]
        _need(isinstance(key, str) and bool(_ID.fullmatch(key)) and key not in keys,
              "duplicate_or_invalid_platform")
        keys.add(key)
        label, summary = _text(item["label"], 128), _text(item["summary"])
        kernels, caps = item["kernels"], item["capabilities"]
        _need(type(kernels) is list and 0 < len(kernels) <= 4
              and all(k in KERNEL_NAMES for k in kernels)
              and len(set(kernels)) == len(kernels), "invalid_kernels")
        _need(type(caps) is list and 0 < len(caps) <= 32, "invalid_capabilities")
        for cap in caps:
            _need(isinstance(cap, str) and bool(_ID.fullmatch(cap)), "invalid_capability")
        _need(len(set(caps)) == len(caps), "duplicate_capability")
        _need(type(item["cases"]) is list and 0 < len(item["cases"]) <= MAX_CASES,
              "invalid_cases")
        cases, ids = [], set()
        for case in item["cases"]:
            _keys(case, ("id", "capability", "url", "decision", "kind", "tab", "nodeid", "test", "fixture"))
            ident = case["id"]
            _need(isinstance(ident, str) and bool(_ID.fullmatch(ident)) and ident not in ids,
                  "duplicate_or_invalid_case")
            ids.add(ident)
            _need(case["capability"] in caps, "unknown_capability")
            url = _text(case["url"], 2048)
            try:
                parts = urlsplit(url)
                safe = parts.scheme in ("http", "https", "magnet") and not parts.username and not parts.password
                safe = safe and (parts.scheme == "magnet" or bool(parts.hostname))
                if parts.port is not None:
                    safe = safe and parts.scheme in ("http", "https") and parts.port in (80, 443)
                _need(safe, "invalid_example_url")
            except ValueError as error:
                raise SupportValidationError("invalid_example_url") from error
            _need(case["decision"] in ("accept", "refuse"), "invalid_decision")
            _need(case["kind"] in ("single", "profile", "collection", "short", "unknown"), "invalid_kind")
            tab = _text(case["tab"], 128, empty=True)
            _need(bool(tab) == (case["decision"] == "refuse"), "refusal_requires_named_tab")
            _need(case["decision"] != "accept" or case["kind"] in ("single", "profile", "collection"),
                  "unresolved_example")
            node = _text(case["nodeid"], 1024)
            test, fixture = _source(case["test"], "tests/test_"), _source(case["fixture"], "tests/fixtures/")
            _need(test.path.endswith(".py") and fixture.path.endswith(".json"), "invalid_artifact_type")
            _need(node.startswith(test.path + "::test_") and node.count("::") == 1,
                  "invalid_nodeid")
            function = node.split("::")[1].split("[", 1)[0]
            _need(re.fullmatch(r"test_[A-Za-z0-9_]+", function) is not None, "invalid_nodeid")
            cases.append(SupportCase(ident, case["capability"], url, case["decision"], case["kind"],
                                     tab, node, test, fixture))
        # Every displayed capability needs both a support example and an explicit refusal.
        for cap in caps:
            _need({c.decision for c in cases if c.capability == cap} == {"accept", "refuse"},
                  "incomplete_capability_examples")
        canonical = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        result.append(SupportDeclaration(key, label, summary, tuple(kernels), tuple(caps), tuple(cases), _digest(canonical)))
    return tuple(result)


def check_routes(declaration: SupportDeclaration, *, classifier=None) -> tuple[RouteCheck, ...]:
    """Local built-in routing, never sites.match (which loads extractors).

    An unowned/unknown route cannot prove the download entry point refuses a URL.
    Generic 'sites' requires a separate approved offline engine case; no heuristic
    host acceptance substitutes for its extractor ownership policy.
    """
    if classifier is None:
        from .router import safe_classify
        classifier = safe_classify
    result = []
    for case in declaration.cases:
        try:
            route = classifier(case.url)
            platform = getattr(route.platform, "value", route.platform)
            kind = getattr(route.kind, "value", route.kind)
            if platform in ("unknown", "sites") or kind == "unknown" and not route.tab:
                state, reason = "unknown", "not_a_builtin_decision"
            elif (platform, kind, route.tab) != (declaration.key, case.kind, case.tab):
                state, reason = "mismatch", "route_changed"
            else:
                state, reason = "matched", "local_route_only"
            result.append(RouteCheck(case.id, state, reason))
        except Exception:
            result.append(RouteCheck(case.id, "error", "route_check_failed"))
    return tuple(result)


def _verify_sources(root, declaration):
    for case in declaration.cases:
        for ref in (case.test, case.fixture):
            data = _read(root, ref.path)
            # Git's LF checkout/archive and a Windows CRLF text checkout must
            # bind the same declared source. This rule is confined to these
            # explicit source families, never receipt/log/resource raw pins.
            if ((ref.path.startswith("tests/test_") and ref.path.endswith(".py"))
                    or (ref.path.startswith("tests/fixtures/") and ref.path.endswith(".json"))):
                data = data.replace(b"\r\n", b"\n")
            _need(_digest(data) == ref.sha256, "source_digest_mismatch")
        try:
            tree = ast.parse(_read(root, case.test.path).decode("utf-8-sig"))
            name = case.nodeid.split("::")[1].split("[", 1)[0]
            _need(any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
                      for n in tree.body), "test_not_found")
            fixture = _read(root, case.fixture.path, MAX_JSON_BYTES)
            _json(fixture)
        except (SyntaxError, UnicodeError) as error:
            raise SupportValidationError("invalid_source") from error


def load_offline_evidence(root, report_path: str, expected_sha256: str,
                          declaration: SupportDeclaration) -> OfflineEvidence:
    """Read an application-approved offline receipt; never execute tests or fixtures.

    The trust pin must originate in reviewed release metadata. A passing log does
    not independently prove network isolation; that assertion belongs to the
    approved runner. Pinning one's own arbitrary JSON is NOT a trust authority.
    """
    _need(isinstance(expected_sha256, str) and bool(_HEX.fullmatch(expected_sha256)), "invalid_trust_pin")
    _path(report_path, "evidence/")
    raw = _read(root, report_path, MAX_JSON_BYTES)
    _need(_digest(raw) == expected_sha256, "report_digest_mismatch")
    obj = _json(raw)
    _keys(obj, ("schema", "scope", "platform", "declaration_sha256", "kernels", "cases", "run"))
    _need(type(obj["schema"]) is int and obj["schema"] == SCHEMA, "invalid_schema")
    _need(obj["scope"] == "offline" and obj["platform"] == declaration.key
          and obj["declaration_sha256"] == declaration.sha256, "evidence_identity_mismatch")
    versions = obj["kernels"]
    _need(type(versions) is dict and set(versions) == set(declaration.kernels), "kernel_set_mismatch")
    for value in versions.values():
        _version(value)
    _need(type(obj["cases"]) is list and len(obj["cases"]) == len(declaration.cases), "case_set_mismatch")
    expected = {c.id: c for c in declaration.cases}
    seen = set()
    for row in obj["cases"]:
        _keys(row, ("id", "nodeid", "outcome"))
        ident = row["id"]
        _need(isinstance(ident, str) and ident in expected and ident not in seen,
              "case_set_mismatch")
        seen.add(ident)
        _need(row["nodeid"] == expected[ident].nodeid and row["outcome"] == "passed", "case_not_passed")
    run = obj["run"]
    _keys(run, ("completed", "exit_code", "network_policy", "events", "trace"))
    _need(run["completed"] is True and type(run["exit_code"]) is int and run["exit_code"] == 0
          and run["network_policy"] == "blocked", "incomplete_or_unisolated_run")
    events_ref, trace_ref = _source(run["events"], "evidence/"), _source(run["trace"], "evidence/")
    events_raw, trace = _read(root, events_ref.path), _read(root, trace_ref.path)
    _need(_digest(events_raw) == events_ref.sha256 and _digest(trace) == trace_ref.sha256,
          "raw_digest_mismatch")
    _need(not trace, "nonempty_trace")
    try:
        events = [_json(line) for line in events_raw.splitlines() if line.strip()]
    except SupportValidationError as error:
        raise SupportValidationError("invalid_events") from error
    _need(len(events) >= 4 and all(type(e) is dict for e in events), "invalid_events")
    _need(events[0].get("event") == "configure" and events[-1].get("event") == "unconfigure",
          "incomplete_events")
    _need(sum(e.get("event") == "configure" for e in events) == 1
          and sum(e.get("event") == "unconfigure" for e in events) == 1, "incomplete_events")
    finish = [e for e in events if e.get("event") == "session_finish"]
    _need(len(finish) == 1 and type(finish[0].get("exitstatus")) is int
          and finish[0]["exitstatus"] == 0 and events[-2] is finish[0], "incomplete_events")
    collections = [e for e in events if e.get("event") == "collection"]
    _need(len(collections) == 1 and type(collections[0].get("nodeids")) is list,
          "missing_collection")
    wanted_nodes = {case.nodeid for case in declaration.cases}
    collected = collections[0]["nodeids"]
    _need(all(isinstance(n, str) for n in collected)
          and len(set(collected)) == len(collected) and wanted_nodes == set(collected),
          "missing_or_extra_collection")
    _need(events[1] is collections[0], "invalid_event_order")
    sequences = {}
    for event in events:
        typ, node = event.get("event"), event.get("nodeid")
        _need(typ in ("configure", "collection", "setup", "call", "teardown", "report",
                      "session_finish", "unconfigure"), "unexpected_event")
        if typ == "report":
            _need(event.get("outcome") == "passed" and "failure" not in event
                  and "wasxfail" not in event, "raw_case_not_passed")
        if typ in ("setup", "call", "teardown", "report"):
            _need(isinstance(node, str) and node in wanted_nodes, "unexpected_case")
            sequences.setdefault(node, []).append(
                (typ, event.get("when")) if typ == "report" else (typ, None))
    for node in wanted_nodes:
        _need(sequences.get(node) == [("setup", None), ("report", "setup"),
                                    ("call", None), ("report", "call"),
                                    ("teardown", None), ("report", "teardown")],
              "incomplete_case_stages")
    _verify_sources(root, declaration)
    return OfflineEvidence(declaration.sha256, expected_sha256, tuple(sorted(versions.items())),
                           tuple(sorted(seen)), _SEAL)


def kernel_status(declaration, snapshots=(), evidence=None):
    """Return state, reason. Version equality is exact; no guessed minimum range."""
    snapshots = tuple(snapshots)
    _need(all(isinstance(s, KernelSnapshot) for s in snapshots)
          and len({s.name for s in snapshots}) == len(snapshots), "invalid_snapshots")
    active = {s.name: s for s in snapshots}
    if not active:
        return "unchecked", "尚未检查实际内核版本"
    required = [active.get(k) for k in declaration.kernels]
    if any(s is not None and s.presence == "missing" for s in required):
        return "missing", "实际内核缺失；不会自动安装或更新"
    if any(s is None or s.presence != "present" or not s.version for s in required):
        return "unknown", "实际内核版本未知；记录中的 ? 不表示缺包"
    if not isinstance(evidence, OfflineEvidence) or evidence._seal is not _SEAL \
            or evidence.declaration_sha256 != declaration.sha256:
        return "unknown", "没有与本声明绑定的可信离线执行证据"
    versions = dict(evidence.versions)
    if any(versions.get(s.name) != s.version for s in required):
        return "incompatible", "实际版本与离线证据不匹配；未证明内核本身不可用"
    return "compatible", "离线证据版本匹配；不表示站点在线可用"


def support_fingerprint(declaration, *, snapshots=(), evidence=None):
    """Opaque identity for an async owner to compare BEFORE applying a result.

    Include key/generation/request identity separately in the controller. A stale
    kernel check may not turn a changed declaration/version/evidence green.
    This function neither probes installed packages nor reads saved settings.
    """
    snapshots = tuple(snapshots)
    kernel_status(declaration, snapshots, evidence)  # Validate snapshot identity.
    trusted = (isinstance(evidence, OfflineEvidence) and evidence._seal is _SEAL
               and evidence.declaration_sha256 == declaration.sha256)
    payload = {"key": declaration.key, "declaration": declaration.sha256,
               "kernels": sorted((s.name, s.version, s.presence, s.source) for s in snapshots),
               "evidence": evidence.report_sha256 if trusted else None}
    return _digest(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def build_support_view(declaration, *, snapshots=(), routes=(), evidence=None):
    """Pure rendering: no stat, settings, updater, extractor or network calls."""
    snapshots, routes = tuple(snapshots), tuple(routes)
    state, reason = kernel_status(declaration, snapshots, evidence)
    checks = {row.case_id: row for row in routes}
    evidence_ok = (isinstance(evidence, OfflineEvidence) and evidence._seal is _SEAL
                   and evidence.declaration_sha256 == declaration.sha256)
    entries = {"accept": [], "refuse": []}
    for case in declaration.cases:
        check = checks.get(case.id)
        local = check.state if check else "unchecked"
        offline = "可信离线用例通过" if evidence_ok and case.id in evidence.case_ids else "离线证据未知"
        detail = f"声明={case.decision}；本地路由={local}；{offline}；{case.nodeid}；fixture={case.fixture.path}"
        entries[case.decision].append(SupportEntry(case.id, case.url, detail))
    caps = []
    for cap in declaration.capabilities:
        cases = [case for case in declaration.cases if case.capability == cap]
        proven = (evidence_ok and state == "compatible"
                  and all(checks.get(c.id) is not None and checks[c.id].state == "matched"
                          and c.id in evidence.case_ids for c in cases))
        caps.append(SupportEntry(cap, "离线已验证" if proven else "声明；尚未完整验证",
                                 "仅限列出的支持/拒绝例；不证明所有同类链接、真实账号或平台网络可用"))
    ev = (SupportEntry("离线证据", "已校验" if evidence_ok else "未知",
                       evidence.report_sha256 if evidence_ok else "未提供应用信任的完整离线执行回执"),)
    version = " / ".join(f"{s.name} {s.version or '?'}" for s in snapshots) or "?"
    return SupportView(declaration.key, declaration.label, declaration.summary, tuple(caps),
                       tuple(entries["accept"]), tuple(entries["refuse"]), ev, version, state, reason,
                       ("当前详情不发送平台请求；缺失、版本不匹配和证据未知分别处理。",), True)


def legacy_support_view(platform):
    """All existing rows remain visible before curated cases become available."""
    return SupportView(platform.key, platform.label, "原有平台声明；尚未附加可信离线能力证据",
                       capabilities=(SupportEntry("原有声明", platform.links or "未提供", "未验证"),),
                       kernel_state="unknown", kernel_reason="没有本声明的可信离线执行证据")


@dataclass(frozen=True)
class PackagedSupportRecord:
    key: str
    label: str
    summary: str
    public_claims: str
    kernels: tuple[str, ...]
    declaration: SupportDeclaration | None
    evidence: OfflineEvidence | None
    reviewed_chain_sha256: str


@dataclass(frozen=True)
class PackagedSupportSummary:
    source_commit: str
    sha256: str
    records: tuple[PackagedSupportRecord, ...]
    _seal: object = field(default=None, repr=False, compare=False)


def load_packaged_summary(data: bytes, expected_sha256: str) -> PackagedSupportSummary:
    """Parse shipped, reviewed metadata ONLY. Never open tests/fixtures/reports.

    Pin comes from reviewed application code/release metadata. The compact
    summary is derived AFTER independent full-chain verification; it is not a
    replacement for that contribution/release gate. No user-supplied pin is a
    trust authority. Source citations remain strings in the frozen distribution.
    """
    _need(isinstance(expected_sha256, str) and bool(_HEX.fullmatch(expected_sha256)), "invalid_trust_pin")
    _need(type(data) is bytes and len(data) <= MAX_JSON_BYTES, "invalid_size")
    _need(_digest(data) == expected_sha256, "summary_digest_mismatch")
    obj = _json(data)
    _keys(obj, ("schema", "scope", "source_commit", "declarations", "platforms"))
    _need(type(obj["schema"]) is int and obj["schema"] == SCHEMA
          and obj["scope"] == "reviewed_offline_summary", "invalid_summary_schema")
    _need(isinstance(obj["source_commit"], str)
          and re.fullmatch(r"[0-9a-f]{40}", obj["source_commit"]) is not None,
          "invalid_source_commit")
    declarations_raw = json.dumps(obj["declarations"], ensure_ascii=False).encode("utf-8")
    declarations = {d.key: d for d in validate_declarations(declarations_raw)}
    _need(type(obj["platforms"]) is list and 0 < len(obj["platforms"]) <= 64, "invalid_platforms")
    records, keys = [], set()
    for row in obj["platforms"]:
        _keys(row, ("key", "label", "summary", "public_claims", "kernels", "declaration_sha256",
                    "status", "receipt_sha256", "reviewed_chain_sha256", "versions", "case_ids"))
        key = row["key"]
        _need(isinstance(key, str) and bool(_ID.fullmatch(key)) and key not in keys,
              "duplicate_or_invalid_platform")
        keys.add(key)
        label, summary, claims = _text(row["label"], 128), _text(row["summary"]), _text(row["public_claims"])
        kernels = row["kernels"]
        _need(type(kernels) is list and 0 < len(kernels) <= 4
              and all(k in KERNEL_NAMES for k in kernels)
              and len(set(kernels)) == len(kernels), "invalid_kernels")
        d = declarations.get(key)
        _need(row["declaration_sha256"] == (d.sha256 if d else None), "summary_declaration_mismatch")
        if d is not None:
            _need(label == d.label and tuple(kernels) == d.kernels, "summary_declaration_mismatch")
        _need(row["status"] in ("declared", "verified"), "invalid_summary_status")
        evidence = None
        if row["status"] == "declared":
            _need(row["receipt_sha256"] is None and row["reviewed_chain_sha256"] is None
                  and row["versions"] == {} and row["case_ids"] == [], "unverified_summary_claim")
        else:
            _need(d is not None, "verified_without_examples")
            for field_name in ("receipt_sha256", "reviewed_chain_sha256"):
                _need(isinstance(row[field_name], str) and bool(_HEX.fullmatch(row[field_name])),
                      "invalid_sha256")
            versions, ids = row["versions"], row["case_ids"]
            _need(type(versions) is dict and set(versions) == set(kernels), "kernel_set_mismatch")
            for version in versions.values():
                _version(version)
            _need(type(ids) is list and all(isinstance(ident, str) for ident in ids)
                  and len(ids) == len(set(ids)) and set(ids) == {c.id for c in d.cases},
                  "case_set_mismatch")
            evidence = OfflineEvidence(d.sha256, row["receipt_sha256"], tuple(sorted(versions.items())),
                                       tuple(sorted(ids)), _SEAL)
        records.append(PackagedSupportRecord(key, label, summary, claims, tuple(kernels), d, evidence,
                                            row["reviewed_chain_sha256"] or ""))
    _need(set(declarations) <= keys, "orphan_declaration")
    return PackagedSupportSummary(obj["source_commit"], expected_sha256, tuple(records), _SEAL)


def packaged_support_view(summary: PackagedSupportSummary, key: str, *, snapshots=(), routes=(), enabled=True):
    """Frozen-capable provider: citations are displayed, never resolved on disk."""
    _need(isinstance(summary, PackagedSupportSummary) and summary._seal is _SEAL, "untrusted_summary")
    record = next((r for r in summary.records if r.key == key), None)
    _need(record is not None, "platform_not_in_summary")
    if record.declaration is None:
        view = SupportView(record.key, record.label, record.summary,
                           capabilities=(SupportEntry("原有公开声明", record.public_claims, "仅公开声明；尚无审核的逐例证据"),),
                           kernel_state="unknown", kernel_reason="没有本声明的可信离线执行证据")
    else:
        view = build_support_view(record.declaration, snapshots=snapshots, routes=routes, evidence=record.evidence)
        view = replace(view, summary=record.summary,
                       capabilities=(SupportEntry("原有公开声明", record.public_claims, "不扩大到未列举的链接或在线状态"),)
                       + view.capabilities)
    if not enabled:
        view = replace(view, kernel_state="unknown", kernel_reason="此平台本次未启用；未执行检查", can_check=False,
                       capabilities=tuple(SupportEntry(e.name, e.value if e.name == "原有公开声明" else "本次未启用",
                                                        e.detail) for e in view.capabilities))
    return view


def read_shipped_summary(expected_sha256: str) -> PackagedSupportSummary:
    """One fixed product data path, same in source and PyInstaller full/lite.

    PyInstaller sets __file__ inside _internal/cozone/core; the spec must ship
    this resource to _internal/cozone/resources. No CWD or tests fallback.
    A malformed/missing resource is an explicit error; caller may show a muted
    legacy view, but must never call the contribution validator as a fallback.
    """
    _need(isinstance(expected_sha256, str) and bool(_HEX.fullmatch(expected_sha256)), "invalid_trust_pin")
    path = Path(__file__).parent.parent / "resources/support-summary.json"
    try:
        # Fixed installed product path, never a user-selected evidence root. Keep
        # default GUI metadata loading to one bounded read; no ancestor walk,
        # directory scan, resolve, stat, lstat, imports or package probing.
        with path.open("rb") as stream:
            data = stream.read(MAX_JSON_BYTES + 1)
    except OSError as error:
        raise SupportValidationError("artifact_unreadable") from error
    return load_packaged_summary(data, expected_sha256)
