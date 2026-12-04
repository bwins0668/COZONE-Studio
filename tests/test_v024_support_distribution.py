"""Draft packaged metadata tests; actual full/lite EXE gates remain release work."""
import hashlib
import json
from pathlib import Path

import pytest

from cozone.core import support_details as SD

RESOURCE = Path(__file__).resolve().parents[1] / "cozone/resources/support-summary.json"
ALL_BUILTINS = {"instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu",
                "youtube", "bt", "bluesky", "niconico", "pinterest", "twitch", "tumblr", "lanzou",
                "quark", "uc", "baidu", "pan123", "aliyun", "sites"}
# v0.47: lanzou (netdisk P2) joins the declared shipped metadata
EXTENSIONS = {"niconico", "pinterest", "twitch", "tumblr"}


def test_shipped_metadata_covers_every_builtin_and_both_cases_of_four_extensions():
    raw = RESOURCE.read_bytes()
    summary = SD.load_packaged_summary(raw, hashlib.sha256(raw).hexdigest())
    assert {r.key for r in summary.records} == ALL_BUILTINS
    for record in summary.records:
        assert record.public_claims and record.label and record.summary
        # Draft declarations are not execution evidence.
        assert record.evidence is None
        view = SD.packaged_support_view(summary, record.key)
        assert all(e.value != "离线已验证" for e in view.capabilities)
        if record.key in EXTENSIONS:
            declaration = record.declaration
            assert declaration is not None
            assert set(declaration.capabilities) == {"local-routing", "offline-engine"}
            for capability in declaration.capabilities:
                assert {c.decision for c in declaration.cases if c.capability == capability} == {"accept", "refuse"}
            assert view.accepted_links and view.refused_links


def test_frozen_shaped_resource_root_with_no_tests_or_cwd_source_opens_capability_views(tmp_path, monkeypatch):
    raw = RESOURCE.read_bytes()
    package = tmp_path / "_internal/cozone"
    (package / "core").mkdir(parents=True)
    (package / "resources").mkdir()
    (package / "resources/support-summary.json").write_bytes(raw)
    monkeypatch.setattr(SD, "__file__", str(package / "core/support_details.py"))
    cwd = tmp_path / "empty-cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    assert not (tmp_path / "tests").exists()
    def no_metadata_probe(*_args, **_kwargs):
        pytest.fail("fixed installed summary reader must not stat, lstat or resolve")
    monkeypatch.setattr(Path, "stat", no_metadata_probe)
    monkeypatch.setattr(Path, "lstat", no_metadata_probe)
    monkeypatch.setattr(Path, "resolve", no_metadata_probe)
    summary = SD.read_shipped_summary(hashlib.sha256(raw).hexdigest())
    for key in ALL_BUILTINS:
        assert SD.packaged_support_view(summary, key).key == key


def test_package_resource_has_no_silent_source_test_or_cwd_fallback(tmp_path, monkeypatch):
    package = tmp_path / "_internal/cozone"
    (package / "core").mkdir(parents=True)
    monkeypatch.setattr(SD, "__file__", str(package / "core/support_details.py"))
    # A copy next to CWD must not satisfy the fixed package resource path.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "support-summary.json").write_text(json.dumps({"schema": 1}), "utf-8")
    with pytest.raises(SD.SupportValidationError, match="artifact_unreadable"):
        SD.read_shipped_summary("a" * 64)
