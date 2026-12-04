"""Draft validator/model tests. Synthetic receipts test parsing, not real support.

Promote beside production module only after review. No Qt, extractor, settings,
platform network, downloaded content or shell execution is required.
"""
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from cozone.core.support_details import (
    KernelSnapshot, OfflineEvidence, SupportValidationError,
    build_support_view, check_routes, kernel_status, load_offline_evidence,
    load_packaged_summary, packaged_support_view, support_fingerprint, validate_declarations,
)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path
    test_path, fixture_path = "tests/test_owned.py", "tests/fixtures/owned/data.json"
    source = b"def test_accept():\n    assert True\n\ndef test_refuse():\n    assert True\n"
    fixture = b'{"recorded":"unit-test-only","items":[1]}'
    for path, data in ((test_path, source), (fixture_path, fixture)):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    base = {"key": "youtube", "label": "YouTube", "summary": "Only synthetic unit evidence",
            "kernels": ["yt-dlp"], "capabilities": ["local-routing"], "cases": []}
    for ident, decision, kind, tab, url in (
        ("accept", "accept", "single", "", "https://www.youtube.com/watch?v=jNQXAC9IVRw"),
        ("refuse", "refuse", "unknown", "搜索", "https://www.youtube.com/results?search_query=unit"),
    ):
        base["cases"].append({"id": ident, "capability": "local-routing", "url": url,
                              "decision": decision, "kind": kind, "tab": tab,
                              "nodeid": f"{test_path}::test_{ident}",
                              "test": {"path": test_path, "sha256": sha(source)},
                              "fixture": {"path": fixture_path, "sha256": sha(fixture)}})
    document = {"schema": 1, "declarations": [base]}
    declaration = validate_declarations(encode(document))[0]
    nodes = [case.nodeid for case in declaration.cases]
    events = [{"event": "configure"}, {"event": "collection", "nodeids": nodes}]
    for node in nodes:
        for stage in ("setup", "call", "teardown"):
            events.extend(({"event": stage, "nodeid": node},
                           {"event": "report", "nodeid": node, "when": stage, "outcome": "passed"}))
    events.extend(({"event": "session_finish", "exitstatus": 0}, {"event": "unconfigure"}))
    report = {"schema": 1, "scope": "offline", "platform": "youtube",
              "declaration_sha256": declaration.sha256, "kernels": {"yt-dlp": "2026.10.26"},
              "cases": [{"id": c.id, "nodeid": c.nodeid, "outcome": "passed"} for c in declaration.cases],
              "run": {"completed": True, "exit_code": 0, "network_policy": "blocked",
                      "events": {"path": "evidence/run.jsonl", "sha256": ""},
                      "trace": {"path": "evidence/run.trace.log", "sha256": ""}}}

    def write(*, changed=None, raw_events=None, trace=b""):
        report_copy = copy.deepcopy(report if changed is None else changed)
        data = b"\n".join(encode(e) for e in (events if raw_events is None else raw_events)) + b"\n"
        (root / "evidence").mkdir(exist_ok=True)
        (root / "evidence/run.jsonl").write_bytes(data)
        (root / "evidence/run.trace.log").write_bytes(trace)
        report_copy["run"]["events"]["sha256"] = sha(data)
        report_copy["run"]["trace"]["sha256"] = sha(trace)
        raw = encode(report_copy)
        (root / "evidence/report.json").write_bytes(raw)
        return sha(raw)

    return SimpleNamespace(root=root, document=document, declaration=declaration, report=report,
                           events=events, write=write)


@pytest.mark.parametrize("mutation", [
    lambda x: x.update(schema=True),
    lambda x: x.update(unknown=True),
    lambda x: x["declarations"][0]["kernels"].append("yt-dlp"),
    lambda x: x["declarations"][0]["cases"].pop(),
    lambda x: x["declarations"][0]["cases"][0].update(url="file:///C:/download.exe"),
    lambda x: x["declarations"][0]["cases"][0].update(url="https://user:password@youtube.com/a"),
    lambda x: x["declarations"][0]["cases"][0]["fixture"].update(path="tests/fixtures/../secret.json"),
    lambda x: x["declarations"][0]["cases"][0]["fixture"].update(path="tests/fixtures/C:\\x.json"),
    lambda x: x["declarations"][0]["cases"][1].update(tab=""),
    lambda x: x["declarations"][0]["cases"][0].update(kind="short"),
])
def test_strict_additive_declaration_rejects_ambiguous_or_unsafe_input(bundle, mutation):
    document = copy.deepcopy(bundle.document)
    mutation(document)
    with pytest.raises(SupportValidationError):
        validate_declarations(encode(document))


def test_duplicate_json_keys_and_oversized_declarations_are_rejected():
    for data in (b'{"schema":1,"schema":1,"declarations":[]}', b" " * 262145):
        with pytest.raises(SupportValidationError):
            validate_declarations(data)


def test_real_builtin_route_is_checked_without_sites_or_extractor_import(bundle, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "cozone.core.sites", None)
    monkeypatch.setitem(sys.modules, "gallery_dl", None)
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    checks = check_routes(bundle.declaration)
    assert [check.state for check in checks] == ["matched", "matched"]
    assert all(check.reason == "local_route_only" for check in checks)


def test_unknown_and_wrong_platform_do_not_count_as_explicit_refusal(bundle):
    def unknown(_):
        return SimpleNamespace(platform="unknown", kind="unknown", tab="")

    def wrong(_):
        return SimpleNamespace(platform="x", kind="single", tab="")
    assert {c.state for c in check_routes(bundle.declaration, classifier=unknown)} == {"unknown"}
    assert {c.state for c in check_routes(bundle.declaration, classifier=wrong)} == {"mismatch"}


def test_version_model_distinguishes_missing_unknown_mismatch_and_exact_evidence(bundle):
    d = bundle.declaration
    assert kernel_status(d)[0] == "unchecked"
    assert kernel_status(d, [KernelSnapshot("yt-dlp")])[0] == "unknown"
    assert kernel_status(d, [KernelSnapshot("yt-dlp", presence="missing")])[0] == "missing"
    active = [KernelSnapshot("yt-dlp", "2026.10.26", "present", "owned_worker_snapshot")]
    assert kernel_status(d, active)[0] == "unknown"
    # Construction of an unsealed DTO cannot manufacture trusted evidence.
    forged = OfflineEvidence(d.sha256, "a" * 64, (("yt-dlp", "2026.10.26"),), ("accept", "refuse"))
    assert kernel_status(d, active, forged)[0] == "unknown"
    receipt = load_offline_evidence(bundle.root, "evidence/report.json", bundle.write(), d)
    assert kernel_status(d, active, receipt)[0] == "compatible"
    assert kernel_status(d, [KernelSnapshot("yt-dlp", "2026.10.27", "present")], receipt)[0] == "incompatible"


@pytest.mark.parametrize("mutation", [
    lambda r: r.update(scope="online"),
    lambda r: r.update(declaration_sha256="0" * 64),
    lambda r: r["cases"][0].update(outcome="skipped"),
    lambda r: r["cases"][0].update(nodeid="tests/test_owned.py::test_other"),
    lambda r: r["cases"].append(copy.deepcopy(r["cases"][0])),
    lambda r: r["run"].update(completed=False),
    lambda r: r["run"].update(exit_code=False),
    lambda r: r["run"].update(network_policy="unrestricted"),
    lambda r: r["kernels"].update(unexpected="1.0"),
])
def test_self_declared_pass_does_not_override_receipt_identity_and_policy(bundle, mutation):
    report = copy.deepcopy(bundle.report)
    mutation(report)
    pin = bundle.write(changed=report)
    with pytest.raises(SupportValidationError):
        load_offline_evidence(bundle.root, "evidence/report.json", pin, bundle.declaration)


@pytest.mark.parametrize("mode", ["trace", "missing_teardown", "extra_stage", "failed_call", "extra_collection"])
def test_actual_raw_stages_trace_and_outcomes_are_required(bundle, mode):
    events = copy.deepcopy(bundle.events)
    trace = b"timeout" if mode == "trace" else b""
    if mode == "missing_teardown":
        events.pop(7)
    if mode == "extra_stage":
        events.insert(4, copy.deepcopy(events[2]))
    if mode == "failed_call":
        events[5]["outcome"] = "failed"
    if mode == "extra_collection":
        events[1]["nodeids"].append("tests/test_owned.py::test_unrun")
    pin = bundle.write(raw_events=events, trace=trace)
    with pytest.raises(SupportValidationError):
        load_offline_evidence(bundle.root, "evidence/report.json", pin, bundle.declaration)


@pytest.mark.parametrize("artifact", ["test", "fixture", "raw", "report"])
def test_post_pin_content_mutation_is_never_verified(bundle, artifact):
    pin = bundle.write()
    target = {"test": "tests/test_owned.py", "fixture": "tests/fixtures/owned/data.json",
              "raw": "evidence/run.jsonl", "report": "evidence/report.json"}[artifact]
    with (bundle.root / target).open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(SupportValidationError):
        load_offline_evidence(bundle.root, "evidence/report.json", pin, bundle.declaration)


def test_declared_source_hash_accepts_only_crlf_to_lf_equivalence_not_content_bom_or_raw_logs(bundle):
    source = bundle.root / "tests/test_owned.py"
    fixture = bundle.root / "tests/fixtures/owned/data.json"
    original_source = source.read_bytes()
    original_fixture = b'{\n  "recorded": "unit-test-only",\n  "items": [1]\n}\n'
    document = copy.deepcopy(bundle.document)
    for case in document["declarations"][0]["cases"]:
        case["fixture"]["sha256"] = sha(original_fixture)
    declaration = validate_declarations(encode(document))[0]
    report = copy.deepcopy(bundle.report)
    report["declaration_sha256"] = declaration.sha256
    pin = bundle.write(changed=report)
    for target, data in ((source, original_source), (fixture, original_fixture)):
        target.write_bytes(data)
    assert load_offline_evidence(bundle.root, "evidence/report.json", pin, declaration)
    for target, data in ((source, original_source), (fixture, original_fixture)):
        target.write_bytes(data.replace(b"\n", b"\r\n"))
    assert load_offline_evidence(bundle.root, "evidence/report.json", pin, declaration)
    for target, data, mutation in ((source, original_source, original_source.replace(b"True", b"False")),
                                   (fixture, original_fixture, original_fixture.replace(b"[1]", b"[2]"))):
        for changed in (mutation, b"\xef\xbb\xbf" + data):
            target.write_bytes(changed)
            with pytest.raises(SupportValidationError, match="source_digest_mismatch"):
                load_offline_evidence(bundle.root, "evidence/report.json", pin, declaration)
        target.write_bytes(data.replace(b"\n", b"\r\n"))
    # Text logs are still exact raw evidence, outside the narrow source rule.
    events = bundle.root / "evidence/run.jsonl"
    events.write_bytes(events.read_bytes().replace(b"\n", b"\r\n"))
    with pytest.raises(SupportValidationError, match="raw_digest_mismatch"):
        load_offline_evidence(bundle.root, "evidence/report.json", pin, declaration)


def test_unc_root_is_rejected_before_any_filesystem_access(bundle, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "lstat", lambda *_: pytest.fail("filesystem touched UNC"))
    with pytest.raises(SupportValidationError, match="network_root_rejected"):
        load_offline_evidence("\\\\server\\share", "evidence/report.json", "a" * 64, bundle.declaration)


def test_rendering_never_stats_and_no_unknown_route_or_evidence_is_green(bundle, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "stat", lambda *_: pytest.fail("rendering stat"))
    monkeypatch.setattr(Path, "lstat", lambda *_: pytest.fail("rendering lstat"))
    view = build_support_view(bundle.declaration)
    assert view.kernel_state == "unchecked" and view.can_check
    assert all(entry.value != "离线已验证" for entry in view.capabilities)
    assert view.evidence[0].value == "未知" and "离线证据未知" in view.accepted_links[0].detail


def test_current_route_drift_suppresses_capability_green_even_with_exact_evidence(bundle):
    pin = bundle.write()
    evidence = load_offline_evidence(bundle.root, "evidence/report.json", pin, bundle.declaration)
    snapshots = [KernelSnapshot("yt-dlp", "2026.10.26", "present")]
    route_drift = check_routes(bundle.declaration,
                              classifier=lambda _: SimpleNamespace(platform="x", kind="single", tab=""))
    view = build_support_view(bundle.declaration, snapshots=snapshots, routes=route_drift, evidence=evidence)
    assert view.kernel_state == "compatible"  # Exact evidence version, independent of route drift.
    assert all(entry.value != "离线已验证" for entry in view.capabilities)
    assert "本地路由=mismatch" in view.accepted_links[0].detail


def test_async_fingerprint_changes_with_actual_version_presence_or_trusted_evidence(bundle):
    d = bundle.declaration
    first = support_fingerprint(d, snapshots=[KernelSnapshot("yt-dlp", "1.0", "present")])
    assert first == support_fingerprint(d, snapshots=[KernelSnapshot("yt-dlp", "1.0", "present")])
    assert first != support_fingerprint(d, snapshots=[KernelSnapshot("yt-dlp", "1.1", "present")])
    assert first != support_fingerprint(d, snapshots=[KernelSnapshot("yt-dlp", presence="missing")])
    evidence = load_offline_evidence(bundle.root, "evidence/report.json", bundle.write(), d)
    assert first != support_fingerprint(d, snapshots=[KernelSnapshot("yt-dlp", "1.0", "present")], evidence=evidence)


def test_windows_reparse_segment_is_rejected_before_opening_payload(bundle, monkeypatch):
    from pathlib import Path
    pin = bundle.write()
    original = Path.lstat
    original_open = Path.open

    def lstat(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path.name == "evidence":
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info

    def guarded_open(path, *args, **kwargs):
        if path.name == "report.json":
            pytest.fail("followed a reparse parent")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(Path, "open", guarded_open)
    with pytest.raises(SupportValidationError, match="reparse_path_rejected"):
        load_offline_evidence(bundle.root, "evidence/report.json", pin, bundle.declaration)


def test_receipt_cannot_name_an_absent_test_even_with_matching_source_hash(bundle):
    document = copy.deepcopy(bundle.document)
    document["declarations"][0]["cases"][0]["nodeid"] = "tests/test_owned.py::test_absent"
    declaration = validate_declarations(encode(document))[0]
    report = copy.deepcopy(bundle.report)
    report["declaration_sha256"] = declaration.sha256
    report["cases"][0]["nodeid"] = declaration.cases[0].nodeid
    events = copy.deepcopy(bundle.events)
    old = bundle.declaration.cases[0].nodeid
    new = declaration.cases[0].nodeid
    events[1]["nodeids"][0] = new
    for event in events:
        if event.get("nodeid") == old:
            event["nodeid"] = new
    pin = bundle.write(changed=report, raw_events=events)
    with pytest.raises(SupportValidationError, match="test_not_found"):
        load_offline_evidence(bundle.root, "evidence/report.json", pin, declaration)


def _summary_document(bundle, *, verified=False):
    d = bundle.declaration
    return {"schema": 1, "scope": "reviewed_offline_summary", "source_commit": "a" * 40,
            "declarations": copy.deepcopy(bundle.document),
            "platforms": [{"key": d.key, "label": d.label, "summary": "Only unit model data",
                           "public_claims": "Existing public statement", "kernels": list(d.kernels),
                           "declaration_sha256": d.sha256, "status": "verified" if verified else "declared",
                           "receipt_sha256": "b" * 64 if verified else None,
                           "reviewed_chain_sha256": "c" * 64 if verified else None,
                           "versions": {"yt-dlp": "2026.10.26"} if verified else {},
                           "case_ids": [c.id for c in d.cases] if verified else []}]}


def test_frozen_summary_and_view_need_no_source_tests_fixtures_or_io(bundle, monkeypatch):
    from pathlib import Path
    raw = encode(_summary_document(bundle))
    monkeypatch.setattr(Path, "open", lambda *_a, **_k: pytest.fail("runtime read tests/fixtures"))
    monkeypatch.setattr(Path, "stat", lambda *_a, **_k: pytest.fail("runtime stat tests/fixtures"))
    summary = load_packaged_summary(raw, sha(raw))
    view = packaged_support_view(summary, "youtube")
    assert view.kernel_state == "unchecked" and len(view.accepted_links) == 1 and len(view.refused_links) == 1
    assert all(entry.value != "离线已验证" for entry in view.capabilities)
    assert "tests/test_owned.py::test_accept" in view.accepted_links[0].detail


@pytest.mark.parametrize("mutation", [
    lambda x: x["platforms"][0].update(status="verified"),
    lambda x: x["platforms"][0].update(receipt_sha256="b" * 64),
    lambda x: x["platforms"][0].update(declaration_sha256="b" * 64),
    lambda x: x["platforms"][0].update(kernels=["gallery-dl"]),
    lambda x: x["platforms"].append(copy.deepcopy(x["platforms"][0])),
])
def test_packaged_summary_rejects_unreviewed_or_partial_promotions(bundle, mutation):
    document = _summary_document(bundle)
    mutation(document)
    raw = encode(document)
    with pytest.raises(SupportValidationError):
        load_packaged_summary(raw, sha(raw))


def test_reviewed_summary_version_and_disabled_registry_state_are_independent(bundle):
    raw = encode(_summary_document(bundle, verified=True))
    summary = load_packaged_summary(raw, sha(raw))
    snapshots = [KernelSnapshot("yt-dlp", "2026.10.26", "present")]
    routes = check_routes(bundle.declaration)
    view = packaged_support_view(summary, "youtube", snapshots=snapshots, routes=routes)
    assert view.kernel_state == "compatible" and any(e.value == "离线已验证" for e in view.capabilities)
    disabled = packaged_support_view(summary, "youtube", snapshots=snapshots, routes=routes, enabled=False)
    assert disabled.kernel_state == "unknown" and not disabled.can_check
    assert all(e.value != "离线已验证" for e in disabled.capabilities)
