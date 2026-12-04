"""Legacy 13-module table and override storage for 聚合视频 (vhub).

Upgraded in v0.95.0:
  * Replaces v0.94's mistaken ``insav`` key hard-lock with real URL-level
    compliance and SSRF validation via :func:`cozone.core.vhub_models.validate_vhub_url`
    (blocking ``instagram.com``, ``cdninstagram.com``, ``instagr.am``, ``.onion``,
    forbidden site tokens, non-HTTP(S) schemes, and private/loopback IPs on every
    module key and every custom URL).
  * Reflects live probe results: 3 of the original 13 modules (``missav``, ``p91``,
    ``mw``) are active playable built-in sources, while the 10 unreachable legacy
    entries remain archived for optional custom public URL revival in 「源管理」.
  * Preserves :func:`default_modules`, :func:`load_modules`, :func:`save_override`,
    and :func:`module_label` for backwards compatibility while delegating active
    multi-site management to :mod:`cozone.core.vhub_registry`.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import logging
from pathlib import Path

from .settings import app_dir
from .vhub_models import validate_vhub_url

logger = logging.getLogger(__name__)

LEVEL_FULL = "full"
LEVEL_BROWSER = "browser"
LEVEL_OFF = "off"

OVERRIDE_FILENAME = "vhub_modules.json"

#: Key-level hard-lock retired in v0.95.0 in favor of real URL compliance validation
#: (validate_vhub_url blocks instagram.com / .onion / forbidden tokens / SSRF on every URL).
LOCKED_OFF_KEYS: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ModuleSpec:
    key: str
    title: str
    level: str
    entry_url: str = ""
    reason: str = ""

    @property
    def label(self) -> str:
        if self.level == LEVEL_FULL:
            return "完整"
        if self.level == LEVEL_BROWSER:
            return "浏览器"
        return "停用"


#: Historical 13-module inventory preserved for archive revival in 源管理 & legacy helpers.
_DEFAULT_MODULES: tuple[ModuleSpec, ...] = (
    ModuleSpec("missav", "MissAV", LEVEL_FULL, "https://missav.live/", "公开网页源：静态解包直连 + 站点验证回退，独立播放器播放"),
    ModuleSpec("p91", "91porn", LEVEL_FULL, "https://91porn.com/", "公开网页源：静态解析公开分区 MP4，独立播放器播放"),
    ModuleSpec("av91", "91AV", LEVEL_OFF, "", "历史归档：原公开域名失效或仅为空跳转页；可在「源管理」绑定合规公开地址"),
    ModuleSpec("dsp91", "91短视频", LEVEL_OFF, "", "历史归档：原域名连接重置，无公开匿名网页入口；可绑定合规公开地址"),
    ModuleSpec(
        "insav",
        "InsAV",
        LEVEL_OFF,
        "",
        "历史归档：独立站点 insav.tv（与 Instagram 无关），但使用私有加密 API，不支持模拟；可绑定公开网页或 MacCMS 接口",
    ),
    ModuleSpec("mmav", "MMAV", LEVEL_OFF, "", "历史归档：第三方混淆外链托管页（反无头跳转），无清洁直链；可绑定合规公开地址"),
    ModuleSpec("mw", "麻豆社", LEVEL_FULL, "https://madou.club/", "公开网页源：静态解析目录与 HLS 媒体流，独立播放器播放"),
    ModuleSpec("yhub", "YHub", LEVEL_OFF, "", "历史归档：私有 App 接口且原域名无法解析；可绑定合规公开地址"),
    ModuleSpec(
        "mdtv",
        "MDTV",
        LEVEL_OFF,
        "",
        "历史归档：原域名 madou.tv 离线（相关片库已由「麻豆社」源接入）；可绑定合规公开地址",
    ),
    ModuleSpec("djr", "DJR", LEVEL_OFF, "", "历史归档：私有 App 接口且原域名无法解析；可绑定合规公开地址"),
    ModuleSpec("aijav", "AIJAV", LEVEL_OFF, "", "历史归档：站点接口使用私有加密协议，不支持模拟；可绑定合规公开地址"),
    ModuleSpec("one", "ONE", LEVEL_OFF, "", "历史归档：仅提供种子页且受人机校验限制，无匿名公开视频流；可绑定合规公开地址"),
    ModuleSpec("txvlog", "TxVlog", LEVEL_OFF, "", "历史归档：私有 App 接口且原域名连接重置；可绑定合规公开地址"),
)

_BY_KEY: dict[str, ModuleSpec] = {m.key: m for m in _DEFAULT_MODULES}

#: The 10 unreachable legacy module entries exposed in 「源管理」 for optional custom URL revival.
ARCHIVED_LEGACY_MODULES: tuple[ModuleSpec, ...] = tuple(m for m in _DEFAULT_MODULES if m.level == LEVEL_OFF)


def default_modules() -> list[ModuleSpec]:
    """The built-in legacy table (no overrides applied), in order."""
    return list(_DEFAULT_MODULES)


def override_path() -> Path:
    return app_dir() / OVERRIDE_FILENAME


def _load_overrides() -> dict[str, dict]:
    try:
        raw = override_path().read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001 - a broken override file must not kill the section
        logger.exception("vhub_modules: unreadable override file ignored: %s", override_path())
        return {}
    return data if isinstance(data, dict) else {}


def _apply_override(mod: ModuleSpec, over: dict) -> ModuleSpec:
    if not isinstance(over, dict) or mod.key in LOCKED_OFF_KEYS:
        return mod
    entry = str(over.get("entry_url", "") or "").strip()
    enabled = over.get("enabled", True)
    note = str(over.get("note", "") or "").strip()
    if enabled is False:
        return replace(mod, level=LEVEL_OFF, entry_url="", reason=note or "已由用户停用")
    if entry:
        try:
            safe_entry = validate_vhub_url(entry)
        except ValueError:
            return replace(mod, level=LEVEL_OFF, entry_url="", reason=note or "入口地址不符合安全或合规规则")
        return replace(mod, level=LEVEL_BROWSER, entry_url=safe_entry, reason=note or "用户提供的公开入口")
    if note:
        return replace(mod, reason=note)
    return mod


def load_modules() -> list[ModuleSpec]:
    """Built-in table merged with the user override file, enforcing URL compliance."""
    overrides = _load_overrides()
    return [_apply_override(m, overrides.get(m.key, {})) for m in _DEFAULT_MODULES]


def save_override(
    key: str,
    *,
    entry_url: str | None = None,
    enabled: bool | None = None,
    note: str | None = None,
    allow_loopback_for_tests: bool = False,
) -> None:
    """Merge one module override into ``vhub_modules.json`` after compliance validation.

    Refuses unknown keys and any URL rejected by :func:`validate_vhub_url`.
    """
    if key not in _BY_KEY:
        raise KeyError(f"vhub_modules: unknown module key {key!r}")
    if key in LOCKED_OFF_KEYS:
        raise ValueError(f"vhub_modules: module {key!r} is locked off by project constraints")

    cleaned_entry: str | None = None
    if entry_url is not None:
        stripped = str(entry_url).strip()
        cleaned_entry = (
            validate_vhub_url(stripped, allow_loopback_for_tests=allow_loopback_for_tests) if stripped else ""
        )

    data = _load_overrides()
    slot = data.get(key)
    if not isinstance(slot, dict):
        slot = {}
    if cleaned_entry is not None:
        slot["entry_url"] = cleaned_entry
    if enabled is not None:
        slot["enabled"] = bool(enabled)
    if note is not None:
        slot["note"] = str(note).strip()
    data[key] = slot
    path = override_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def module_label(key: str) -> str:
    mod = _BY_KEY.get(key)
    return mod.title if mod else key


__all__ = [
    "ARCHIVED_LEGACY_MODULES",
    "LEVEL_BROWSER",
    "LEVEL_FULL",
    "LEVEL_OFF",
    "LOCKED_OFF_KEYS",
    "ModuleSpec",
    "OVERRIDE_FILENAME",
    "default_modules",
    "load_modules",
    "module_label",
    "override_path",
    "save_override",
]
