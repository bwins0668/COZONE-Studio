"""Async-safe intent preview engine (short-link expansion + live share probe + L1..L4 readiness + quota check)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import platforms as PF
from . import router
from . import share_extract as se
from . import share_probe as sp
from .netdisk_search_models import (
    VALIDITY_CHALLENGE,
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    NetdiskHit,
    compute_availability_tier,
    format_size_compact,
)


@dataclass(frozen=True)
class IntentPreviewResult:
    raw_text: str
    resolved_url: str
    platform: str
    kind: str
    title: str = ""
    size_text: str = ""
    validity: str = VALIDITY_UNKNOWN
    tier: str = ""
    tier_reason: str = ""
    quota_warning: str = ""
    access_code: str = ""
    unpack_password: str = ""
    dead_alert: bool = False
    resolved_short: bool = False
    is_netdisk: bool = False
    badge_text: str = ""
    badge_tone: str = "accent"
    detail_line: str = ""


def _resolve_proxy(settings_obj, plat: str) -> str | None:
    if settings_obj is None:
        return None
    try:
        return settings_obj.proxy_for(plat)
    except Exception:
        return None


def _resolve_cookie(settings_obj, plat: str):
    if settings_obj is None:
        return None
    try:
        return settings_obj.cookie_spec(plat)
    except Exception:
        return None


def probe_input_intent(
    raw_text: str,
    *,
    settings=None,
    resolve_short_fn: Callable[..., str] | None = None,
    probe_hit_fn: Callable[..., sp.ShareProbeResult] | None = None,
    capability=None,
    stop=None,
) -> IntentPreviewResult | None:
    """Resolve short link + probe netdisk validity/size/quota + classify L1..L4 readiness (off UI thread)."""
    raw = str(raw_text or "").strip()
    if not raw:
        return None
    records = se.extract_share_records(raw)
    if len(records) != 1:
        return None
    rec = records[0]
    url = router.unwrap_share_url(rec.url)
    resolved_short = False
    plat = rec.platform

    if router.is_short_url(url):
        resolver = resolve_short_fn or router.resolve_short
        try:
            expanded = str(resolver(url, proxy=_resolve_proxy(settings, plat), timeout=8.0, stop=stop) or "").strip()
        except Exception:
            expanded = ""
        if expanded and expanded != url:
            url = router.unwrap_share_url(expanded)
            resolved_short = True

    route = router.safe_classify(url)
    plat = route.platform.value
    kind = route.kind.value
    is_netdisk = plat in se._NETDISK_PLATFORMS
    code = rec.access_code
    if not code and is_netdisk:
        from ..engines.netdisk import pwd_from_query
        code = pwd_from_query(url)

    title = ""
    size_text = ""
    validity = VALIDITY_UNKNOWN
    tier = ""
    tier_reason = ""
    quota_warning = ""
    dead_alert = False
    badge_text = "短链已展开" if resolved_short else "链接就绪"
    badge_tone = "ok"

    if is_netdisk:
        probe_fn = probe_hit_fn or sp.probe_netdisk_hit
        hit = NetdiskHit(
            platform=plat,
            title="",
            url=url,
            password=code,
            source_id="intent_probe",
            source_name="OmniBar",
        )
        ck = _resolve_cookie(settings, plat)
        px = _resolve_proxy(settings, plat)
        try:
            probe_res = probe_fn(
                hit,
                proxy=px,
                timeout=7.0,
                cookie_spec=ck,
                stop=stop,
            )
        except Exception:
            probe_res = None

        if probe_res is not None:
            enriched = probe_res.apply_to_hit(hit)
            title = enriched.title or ""
            if enriched.size_bytes:
                size_text = format_size_compact(enriched.size_bytes, "")
            validity = probe_res.validity or VALIDITY_UNKNOWN
            if enriched.password and not code:
                code = enriched.password
            cap = capability if capability is not None else sp.detect_local_capability(
                settings, query_baidu_quota=(plat == "baidu")
            )
            tier, tier_reason = compute_availability_tier(enriched, cap)
            if plat == "baidu" and enriched.size_bytes and cap.baidu_quota_blocked(enriched.size_bytes):
                quota_warning = tier_reason or "百度网盘云端可用容量不足，可能无法转存"

            if validity == VALIDITY_EXPIRED:
                dead_alert = True
                badge_text = "分享已失效 / 取消"
                badge_tone = "err"
            elif validity == VALIDITY_CHALLENGE:
                badge_text = "需人机验证"
                badge_tone = "warn"
            elif quota_warning:
                badge_text = f"{tier} · 容量不足"
                badge_tone = "warn"
            elif validity == VALIDITY_VALID:
                badge_text = f"{tier} 可直下" if tier == "L1" else (tier or "分享有效")
                badge_tone = "ok" if tier in ("L1", "L2") else "warn"

    parts = []
    if resolved_short:
        plat_lbl = PF.label(plat) if PF.is_known(plat) else plat
        parts.append(f"短链已展开 → {plat_lbl}")
    if title:
        parts.append(f"《{title[:36]}》")
    if size_text:
        parts.append(size_text)
    if tier_reason and not dead_alert:
        parts.append(tier_reason)
    if quota_warning and quota_warning not in parts:
        parts.append(f"⚠️ {quota_warning}")
    if rec.unpack_password:
        parts.append(f"解压码: {rec.unpack_password}")
    try:
        from .url_semantics import parse_url_semantics
        sem = parse_url_semantics(url)
        if sem.summary:
            parts.append(sem.summary)
    except Exception:
        pass
    if dead_alert:
        parts.insert(0, "⚠️ 探测到该分享已被取消或失效")

    return IntentPreviewResult(
        raw_text=raw,
        resolved_url=url,
        platform=plat,
        kind=kind,
        title=title,
        size_text=size_text,
        validity=validity,
        tier=tier,
        tier_reason=tier_reason,
        quota_warning=quota_warning,
        access_code=code,
        unpack_password=rec.unpack_password,
        dead_alert=dead_alert,
        resolved_short=resolved_short,
        is_netdisk=is_netdisk,
        badge_text=badge_text,
        badge_tone=badge_tone,
        detail_line="  ·  ".join(parts),
    )
