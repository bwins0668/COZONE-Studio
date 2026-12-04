"""DRAFT: fixed-pin packaged support, one small lazy resource read, then pure views."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json

from ..core import support_details as SD

# Application-reviewed compile-time pin, not read from a customer-side manifest.
# All 15 current records are declared/unknown; this is not an execution receipt.
APP_REVIEWED_SUMMARY_SHA256 = "0a185724df458bbeabbafa639e26e8d1e21661a6c3fa7abe71bd73a7c77f312b"
ALIASES = {"gallery_dl": "gallery-dl", "yt_dlp": "yt-dlp", "yt_dlp_ejs": "yt-dlp-ejs"}


def local_check_policy(platform, registry):
    key = platform.key
    if key not in {row.key for row in registry}:
        return False, "此平台本次未启用；仅可查看公开声明，不运行检查。"
    if key == "sites":
        return True, "只核对 gallery-dl 与 yt-dlp 的实际本地调用；不遍历所有网站或探测网络。"
    if platform.kernel in ("gallery-dl", "yt-dlp"):
        return True, f"只核对 {platform.kernel} 实际本地调用；不验证本站接口、账号、FFmpeg或JS解题器。"
    detail = {
        "threads": "Threads 使用自带引擎；本按钮不调用 Threads API 或登录流程。",
        "weibo": "微博使用自带引擎；本按钮不调用微博 API 或登录流程。",
        "douyin": "抖音使用自带引擎；本按钮不启动签名服务、签名浏览器或登录流程。",
        "xiaohongshu": "小红书使用自带引擎；本按钮不启动浏览器、签名或登录流程。",
        "bt": "内置 BT 下载（v0.44 重新启用，libtorrent）；此按钮不运行 BT 本地接口检查。",
    }.get(key, "此平台使用自带引擎，尚未接入此项本地接口检查。")
    return False, detail + " 可查看应用版本、公开范围和离线证据；此按钮只覆盖 gallery-dl / yt-dlp。"


class PackagedSupportProvider:
    """Registry/settings metadata is supplied, never discovered here.

    Reading one fixed bounded resource is the only lazy IO. Kernel versions are
    cached records, NOT proof of the actually loaded source. '?' never means
    missing. Optional actual snapshots require an already validated owner.
    """
    def __init__(self, registry, *, app_version, versions=None, reader=None):
        self.registry = tuple(registry)
        self.app_version = app_version
        self._reader = reader or SD.read_shipped_summary
        self._loaded = False
        self._summary = None
        self._error = ""
        self._versions = dict(versions or {})
        self._actual = ()
        self._source_epoch = ""
        self._record_sha256 = ""

    def _load(self):
        if not self._loaded:
            self._loaded = True
            try:
                self._summary = self._reader(APP_REVIEWED_SUMMARY_SHA256)
            except Exception as error:
                self._error = type(error).__name__
        return self._summary

    def update_sources(self, versions, *, source_epoch="", record_sha256=""):
        versions = dict(versions)
        if (versions, source_epoch, record_sha256) != (self._versions, self._source_epoch, self._record_sha256):
            self._actual = ()
        self._versions = versions
        self._source_epoch, self._record_sha256 = source_epoch, record_sha256

    def set_actual_snapshots(self, snapshots):
        """Owner must first validate response id/generation/context/source pins."""
        values = tuple(snapshots)
        if any(not isinstance(s, SD.KernelSnapshot) for s in values) or len({s.name for s in values}) != len(values):
            raise ValueError("invalid actual snapshots")
        self._actual = values

    def _snapshots(self, names):
        known = {}
        if self.app_version and self.app_version != "?":
            known["own"] = SD.KernelSnapshot("own", self.app_version, "present", "running_application")
        for key, raw in self._versions.items():
            name = ALIASES.get(key, key)
            if name not in SD.KERNEL_NAMES:
                continue
            version, source = raw[:2] if isinstance(raw, (tuple, list)) and len(raw) >= 2 else ("", "unknown")
            version = version if isinstance(version, str) and version != "?" else ""
            # Keep cached versions visible but not promoted to actually present.
            try:
                known[name] = SD.KernelSnapshot(name, version, "unknown", "recorded:" + str(source)[:96])
            except SD.SupportValidationError:
                known[name] = SD.KernelSnapshot(name, "", "unknown", "invalid_recorded_version")
        known.update((s.name, s) for s in self._actual)
        return tuple(known.get(name, SD.KernelSnapshot(name)) for name in names)

    def identity(self, key):
        summary = self._load()
        record = next((r for r in summary.records if r.key == key), None) if summary is not None else None
        if record is None:
            return dict(declaration_sha256="", evidence_sha256="")
        declaration = record.declaration.sha256 if record.declaration is not None else hashlib.sha256(
            json.dumps(dict(key=record.key, claims=record.public_claims, kernels=record.kernels),
                       sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        # Pin the whole reviewed summary even when no executed evidence exists.
        return dict(declaration_sha256=declaration, evidence_sha256=summary.sha256)

    def __call__(self, key):
        summary = self._load()
        platform = next((p for p in self.registry if p.key == key), None)
        enabled = platform is not None
        record = next((r for r in summary.records if r.key == key), None) if summary is not None else None
        if record is not None:
            snapshots = self._snapshots(record.kernels)
            view = SD.packaged_support_view(summary, key, snapshots=snapshots, enabled=enabled)
            view = replace(view, kernel_version=" / ".join(
                f"{s.name} {s.version or '?'} ({s.source})" for s in snapshots))
        else:
            view = SD.legacy_support_view(platform) if platform is not None else SD.SupportView(
                key, key, "本地能力资料暂未加载", kernel_state="unknown")
            view = replace(view, kernel_state="unknown", kernel_reason="固定资源缺失或校验失败；未确认能力。",
                           evidence=(*view.evidence, SD.SupportEntry("能力摘要", "未能加载",
                               "固定资源未通过校验，不读取旁附文件，不运行测试或扫描内核。")))
        can_check, reason = local_check_policy(platform, self.registry) if platform is not None else (
            False, "此平台本次未启用；不运行本地检查。")
        return replace(view, can_check=can_check, evidence=(*view.evidence,
            SD.SupportEntry("本地检查范围", "可显式检查" if can_check else "此项检查不适用", reason),
            SD.SupportEntry("版本来源", "应用版本与已记录快照",
                "已记录版本不代表实际已加载；? 表示未知而非缺失。显式检查后的实际来源与调用另列。")))
