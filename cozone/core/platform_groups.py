"""Single source of truth for netdisk & content platform groupings across Studio and Core."""
from __future__ import annotations

from .netdisk_search_models import (
    ALL_NETDISK_FILTER_PLATFORMS,
    ALL_SEARCH_PLATFORMS,
    EXTRA_NETDISK_PLATFORMS,
    LOGIN_FREE_PLATFORMS,
    NETDISK_PLATFORMS,
)

# Original 8 netdisk keys kept for explicit compatibility references
LEGACY_NETDISK_KEYS: tuple[str, ...] = (
    "quark", "uc", "baidu", "pan123", "aliyun", "lanzou", "ctfile", "xunlei",
)

# All 15 supported netdisk keys in deterministic registry order
ALL_NETDISK_KEYS: tuple[str, ...] = ALL_NETDISK_FILTER_PLATFORMS
ALL_NETDISK_SET: frozenset[str] = frozenset(ALL_NETDISK_KEYS)

# Platforms that support share file picking / access-code parameters across Studio capture & clipboard flows
PICKABLE_SHARE_KEYS: frozenset[str] = ALL_NETDISK_SET

# Netdisk platforms where user cookies/login significantly improves reliability or quota
LOGIN_PROMPT_NETDISK_KEYS: frozenset[str] = frozenset(
    {"quark", "uc", "baidu", "pan123", "aliyun", "cloud189", "cloud139", "pikpak", "xunlei"}
)
CORE_LOGIN_NETDISK_KEYS: frozenset[str] = frozenset({"quark", "uc", "baidu", "pan123", "aliyun"})

# Anonymous / low-friction netdisk channels prioritized ahead of strict login clouds
ANONYMOUS_DIRECT_NETDISK_KEYS: frozenset[str] = frozenset(
    (*LOGIN_FREE_PLATFORMS, "gofile", "pixeldrain", "mediafire", "gdrive", "cloud189", "cloud139")
)


def is_netdisk_platform(platform: str | None) -> bool:
    """Return True if *platform* is any of the supported netdisk engines."""
    return bool(platform and str(platform).strip().lower() in ALL_NETDISK_SET)


def needs_login_prompt(platform: str | None) -> bool:
    """Return True if capturing/downloading from *platform* benefits from account login prompt."""
    return bool(platform and str(platform).strip().lower() in LOGIN_PROMPT_NETDISK_KEYS)


def builtin_netdisk_source_count() -> int:
    """Return the exact built-in netdisk search source count from Single Source of Truth."""
    from .netdisk_search_store import default_netdisk_sources

    return len(default_netdisk_sources())


__all__ = [
    "ALL_NETDISK_KEYS",
    "ALL_NETDISK_SET",
    "ALL_SEARCH_PLATFORMS",
    "ANONYMOUS_DIRECT_NETDISK_KEYS",
    "CORE_LOGIN_NETDISK_KEYS",
    "EXTRA_NETDISK_PLATFORMS",
    "LEGACY_NETDISK_KEYS",
    "LOGIN_FREE_PLATFORMS",
    "LOGIN_PROMPT_NETDISK_KEYS",
    "NETDISK_PLATFORMS",
    "PICKABLE_SHARE_KEYS",
    "builtin_netdisk_source_count",
    "is_netdisk_platform",
    "needs_login_prompt",
]
