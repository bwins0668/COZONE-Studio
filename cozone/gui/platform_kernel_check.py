"""DRAFT: active-call results are separate from offline declaration verification."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
import hashlib
import json

from ..core.local_kernel_check import KernelCheckContext, KernelExpectation


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


VIEW_FIELDS = ("key", "label", "summary", "capabilities", "accepted_links", "refused_links", "evidence",
               "kernel_version", "kernel_state", "kernel_reason", "advice", "can_check")


def context_from_cached(platform, registry, view, versions, app_root, *, record_sha256="", source_epoch="",
                        declaration_sha256="", evidence_sha256=""):
    """No IO/import: bind cached metadata; the helper captures and pins real code separately."""
    def normalize(value):
        if is_dataclass(value):
            return normalize(asdict(value))
        if isinstance(value, Mapping):
            return {str(key): normalize(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [normalize(item) for item in value]
        if value is None or type(value) in (str, bool, int, float):
            return value
        return {name: normalize(_get(value, name)) for name in VIEW_FIELDS if hasattr(value, name)}

    def digest(value):
        return hashlib.sha256(json.dumps(normalize(value), sort_keys=True, ensure_ascii=False,
                                         allow_nan=False, separators=(",", ":")).encode()).hexdigest()

    key, kernel = _get(platform, "key"), _get(platform, "kernel")
    names = ("gallery_dl", "yt_dlp") if key == "sites" else {
        "gallery-dl": ("gallery_dl",), "yt-dlp": ("yt_dlp",)}.get(kernel, ())
    if not names:
        raise ValueError("platform uses built-in logic; this check only covers gallery-dl/yt-dlp APIs")
    expected = []
    for name in names:
        value = versions.get(name, ())
        version, source = (value[0], value[1]) if isinstance(value, (list, tuple)) and len(value) >= 2 else ("", "unknown")
        source = {"内置": "builtin", "已更新": "updated", "builtin": "builtin", "updated": "updated",
                  "frozen": "frozen"}.get(source, "unknown")
        # A frozen built-in is not an updated package; helper resolves its exact
        # origin. Unknown cached source does not masquerade as a known one.
        if source == "builtin":
            source = "unknown"
        expected.append(KernelExpectation(name, str(version or ""), source))
    return KernelCheckContext(key, declaration_sha256 or digest({"platform": platform, "view": view}),
        digest(tuple(registry)), evidence_sha256, digest({"versions": versions, "epoch": source_epoch,
                                                        "record_sha256": record_sha256}),
        str(app_root), tuple(expected), record_sha256)


def snapshots_from_result(response):
    """Pure bridge for an owner-validated result; never an interface-proof flag.

    These four-field snapshots may update the passive version comparison only.
    Keep actual-call evidence in with_active_result, separately from capabilities.
    """
    from ..core.support_details import KernelSnapshot

    if response.state not in {"passed", "failed", "missing"}:
        return ()
    snapshots = []
    for observation in response.observations:
        missing = any(check.state == "missing" for check in observation.checks)
        presence = "present" if observation.version else "missing" if missing else "unknown"
        snapshots.append(KernelSnapshot({"gallery_dl": "gallery-dl", "yt_dlp": "yt-dlp"}[observation.name],
                                        observation.version, presence, observation.source))
    return tuple(snapshots)


def with_active_result(view, response):
    """Never rewrite kernel_state, capabilities or offline evidence to green."""
    value = {name: _get(view, name) for name in VIEW_FIELDS}
    names = {"unchecked": "尚未执行", "passed": "实际本地调用通过", "failed": "本地接口调用失败",
             "missing": "缺少本地组件", "unknown": "来源变化或无法判断", "timeout": "本地检查超时",
             "cancelled": "检查已取消", "error": "检查未能完成"}
    detail = ["不代表站点在线、账号有效、下载成功、JS解题器或FFmpeg已运行。", response.reason]
    for observation in response.observations:
        detail.append(f"{observation.name} {observation.version or '?'} · {observation.source}")
        detail.append("实际来源：" + observation.origin)
        detail.append("来源摘要：" + observation.fingerprint)
        detail.extend(f"{check.name}: {check.state} {check.reason}" for check in observation.checks)
    detail.extend(response.advice)
    entry = dict(name="主动本地接口检查", value=names.get(response.state, "无法判断"), detail="\n".join(detail))
    original = tuple(item for item in (_get(view, "evidence", ()) or ())
                     if _get(item, "name") != "主动本地接口检查")
    value["evidence"] = (*original, entry)
    value["can_check"] = response.state != "unchecked"
    return value


class PlatformKernelBinding:
    """Explicit Python owner for one window's callbacks, with no native resources.

    The controller already delivers on the GUI thread. Avoid a second QObject
    parent/deleteLater lifecycle while the WA_DeleteOnClose window is closing.
    """

    def __init__(self, dialog, controller, *, context_factory, view_factory, on_result=None):
        self.dialog, self.controller = dialog, controller
        self.context_factory, self.view_factory = context_factory, view_factory
        self.on_result = on_result
        self._generation = None
        self._context = None
        self._closed = False
        dialog.check_requested.connect(self.check)
        dialog.closed.connect(self.close)
        controller.result_ready.connect(self._result)

    def refresh_context(self, key):
        """Owner calls this whenever current platform/source/evidence changes."""
        if self._closed:
            return
        context = self.context_factory(key)
        changed = context != self._context
        self.controller.set_context(context)
        self._context = context
        if changed:
            self._generation = None
        view = {name: _get(self.view_factory(key), name) for name in VIEW_FIELDS}
        view["can_check"] = not self.controller.busy
        self.dialog.set_view(view)

    def check(self, key):
        if self._closed or key != self.dialog.platform_key:
            return
        try:
            context = self.context_factory(key)
            self._context = context
            self._generation = self.controller.request(context, check=True)
        except Exception:
            view = {name: _get(self.view_factory(key), name) for name in VIEW_FIELDS}
            entry = dict(name="主动本地接口检查", value="检查未能开始",
                         detail="尚未确认接口状态。请关闭设置后重新打开，刷新本地来源再试。")
            view["evidence"] = (*tuple(view.get("evidence") or ()), entry)
            view["can_check"] = False
            self.dialog.set_view(view)
            return
        # No fake 'compatible': the already-known offline state is unchanged.
        self.dialog.check_button.setEnabled(False)

    def _result(self, response):
        if self._closed or self._context is None or response.generation != self._generation:
            return
        if self.controller.context != self._context or self.dialog.platform_key != self._context.platform_key:
            return
        if response.platform_key != self._context.platform_key or not self.controller.owns_response(response):
            return
        if response.state == "unchecked":
            return
        # Re-read cached metadata only. A source/evidence publication between
        # delivery and its queued callback cannot paint an older result.
        try:
            current = self.context_factory(response.platform_key)
        except Exception:
            self.controller.cancel_if_generation(self._generation)
            self._generation = None
            return
        if current != self._context:
            self.refresh_context(response.platform_key)
            return
        if self.on_result is not None:
            self.on_result(response)  # guarded identity; caller only updates cached DTOs
        self.dialog.set_view(with_active_result(self.view_factory(response.platform_key), response))

    def close(self, _key=""):
        if not self._closed:
            self._closed = True
            if self._generation is not None:
                self.controller.cancel_if_generation(self._generation)
            for signal, slot in ((self.controller.result_ready, self._result),
                                 (self.dialog.check_requested, self.check), (self.dialog.closed, self.close)):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
