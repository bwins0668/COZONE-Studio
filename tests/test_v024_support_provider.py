"""Fixed shipped-summary provider; no live platform or installed-kernel probes."""
from dataclasses import replace
from pathlib import Path

from cozone.core import platforms as PF
from cozone.core import support_details as SD
from cozone.gui.platform_support_provider import APP_REVIEWED_SUMMARY_SHA256, PackagedSupportProvider, local_check_policy


def test_default_provider_reads_fixed_resource_once_without_stat_or_kernel_scan(monkeypatch):
    calls = []
    read = SD.read_shipped_summary
    def reader(pin):
        calls.append(pin)
        return read(pin)
    provider = PackagedSupportProvider(PF.REGISTRY, app_version="0.24.0", versions={
        "yt_dlp": ("2026.11.12", "内置"), "gallery_dl": ("1.31.0", "已更新")}, reader=reader)
    def forbidden(*_args, **_kwargs):
        raise AssertionError("fixed summary provider must not scan or stat")
    with monkeypatch.context() as patch:
        for name in ("stat", "lstat", "resolve"):
            patch.setattr(Path, name, forbidden)
        youtube = provider("youtube")
        again = provider("youtube")
        threads = provider("threads")
    assert calls == [APP_REVIEWED_SUMMARY_SHA256]
    assert youtube == again and youtube.accepted_links and youtube.refused_links
    assert "2026.11.12" in youtube.kernel_version and youtube.kernel_state == "unknown"
    assert any("已记录" in item.detail for item in youtube.evidence)
    assert "0.24.0" in threads.kernel_version and not threads.can_check
    assert all(item.value != "离线已验证" for item in youtube.capabilities)


def test_packaged_provider_preserves_all_registry_claims_and_own_platform_boundaries():
    provider = PackagedSupportProvider(PF.REGISTRY, app_version="0.24.0")
    for platform in PF.REGISTRY:
        view = provider(platform.key)
        assert view.key == platform.key and view.label == platform.label
        assert any(item.value == platform.links for item in view.capabilities)
        assert view.kernel_state == "unknown"
        allowed, reason = local_check_policy(platform, PF.REGISTRY)
        assert view.can_check == allowed
        assert reason and any(item.detail == reason for item in view.evidence)
        if platform.kernel == "own" and platform.key != "sites":
            assert not allowed
            if view.kernel_version == "?":
                from tests.tools.studio70_legacy_platforms import ROWS
                assert platform.key in ROWS, "an original own kernel lost its reviewed summary"
                assert view.kernel_reason == "固定资源缺失或校验失败；未确认能力。"
            else:
                assert "0.24.0" in view.kernel_version
    assert "libtorrent" in local_check_policy(PF.info("bt"), PF.REGISTRY)[1]
    assert "签名" in local_check_policy(PF.info("douyin"), PF.REGISTRY)[1]


def test_disabled_platform_is_visible_as_declaration_but_cannot_start_a_check():
    platform = PF.info("youtube")
    enabled = tuple(row for row in PF.REGISTRY if row.key != platform.key)
    provider = PackagedSupportProvider(enabled, app_version="0.24.0")
    view = provider(platform.key)
    assert view.accepted_links and view.refused_links and not view.can_check
    assert view.kernel_state == "unknown" and "未启用" in view.kernel_reason
    assert not local_check_policy(platform, enabled)[0]


def test_bad_summary_fails_closed_once_preserving_original_claim(monkeypatch):
    calls = []
    def reader(pin):
        calls.append(pin)
        raise SD.SupportValidationError("summary_digest_mismatch")
    provider = PackagedSupportProvider(PF.REGISTRY, app_version="0.24.0", reader=reader)
    for _ in range(2):
        view = provider("youtube")
        assert view.kernel_state == "unknown" and "校验失败" in view.kernel_reason
        assert any(item.value == PF.info("youtube").links for item in view.capabilities)
    assert calls == [APP_REVIEWED_SUMMARY_SHA256]
    assert provider.identity("youtube") == dict(declaration_sha256="", evidence_sha256="")


def test_cached_unknown_is_not_missing_and_source_publication_invalidates_actual_snapshots():
    provider = PackagedSupportProvider(PF.REGISTRY, app_version="0.24.0", versions={"yt_dlp": ("?", "内置")})
    view = provider("youtube")
    assert view.kernel_state == "unknown" and "yt-dlp ?" in view.kernel_version
    provider.set_actual_snapshots((SD.KernelSnapshot("yt-dlp", "2026.11.12", "present", "frozen"),))
    view = provider("youtube")
    assert "2026.11.12 (frozen)" in view.kernel_version
    assert view.kernel_state == "unknown", "actual API calls do not create trusted offline evidence"
    provider.update_sources({"yt_dlp": ("?", "内置")}, source_epoch="new-source")
    assert "2026.11.12" not in provider("youtube").kernel_version
    identity = provider.identity("youtube")
    assert identity["evidence_sha256"] == APP_REVIEWED_SUMMARY_SHA256
    assert len(identity["declaration_sha256"]) == 64


def test_actual_observation_private_names_bridge_to_core_public_kernel_names(og_tmp):
    from cozone.core.local_kernel_check import KernelObservation, LocalCallCheck, LocalKernelCheckResponse
    from cozone.gui.platform_kernel_check import snapshots_from_result

    response = LocalKernelCheckResponse("bridge", 1, "youtube", "a" * 64, "passed", "local_calls", (
        KernelObservation("yt_dlp", "2026.11.12", "frozen", "owned-origin", "b" * 64,
                          (LocalCallCheck("local_fixture", "passed"),)),))
    assert snapshots_from_result(response) == (SD.KernelSnapshot("yt-dlp", "2026.11.12", "present", "frozen"),)
    assert snapshots_from_result(replace(response, state="unknown", reason="source_changed")) == ()
