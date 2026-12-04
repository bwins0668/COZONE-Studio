"""Resource-search direct-download admission (v0.44), GUI-thread only.

Selected search hits become ordinary BT tasks through the same prepared-task
admission as the input editor (``resource_admission.admit_prepared``); the
scheduler still owns the final duplicate race check. The single-point policy
gate (``core.bt_policy``) is asked before any spec is constructed: a closed gate
or a missing libtorrent component is an explicit refusal reason, never a crash
and never a silent drop. Same-identity magnets merge their connection endpoints
with the pure ``torrent_meta`` helpers before admission; nothing here fetches,
probes metadata or starts a transfer.
"""
from __future__ import annotations

import uuid

from ..core import bt_policy
from ..core.errors import UnsupportedError
from ..core.models import TaskOptions, TaskSpec
from ..core.resource_models import MAX_DOWNLOAD_MAGNET, ResourceHit
from ..core.torrent_meta import merge_magnet_endpoints, parse_magnet

MAX_DOWNLOAD_HITS = 64

__all__ = ["MAX_DOWNLOAD_HITS", "bt_gate_reason", "admit_hits"]


def bt_gate_reason() -> str:
    """'' when the built-in BT gate is open; otherwise the explicit retirement message."""
    return "" if bt_policy.bt_enabled() else bt_policy.BT_REMOVED_MESSAGE


def _refused(reason, hits=()):
    return {"status": "refused", "reason": str(reason), "added": 0, "already_queued": 0,
            "busy": 0, "invalid": 0, "merged": 0,
            "items": tuple({"key": getattr(hit, "key", ""), "title": getattr(hit, "title", ""),
                            "status": "refused", "reason": str(reason), "task_id": ""} for hit in hits)}


def _merge_group(hits):
    """One admission candidate per BT identity: the first magnet keeps its intent, later same-claim magnets
    contribute only their endpoints (``merge_magnet_endpoints`` refuses differing complete hash claims)."""
    groups, merged = {}, 0
    for hit in hits:
        try:
            ident = parse_magnet(hit.magnet).ident
        except (TypeError, ValueError):
            ident = ""
        if not ident:
            continue
        if ident not in groups:
            groups[ident] = [hit.magnet, hit]
            continue
        entry = groups[ident]
        combined = merge_magnet_endpoints(entry[0], hit.magnet, max_length=MAX_DOWNLOAD_MAGNET)
        if combined != entry[0]:
            merged += 1
        entry[0] = combined
    return groups, merged


def admit_hits(scheduler, settings, hits, intent_id="", cap_kib=0, *, report_merged=False):
    """Admit selected resource hits as built-in BT tasks; return a plain summary dict.

    ``{"status": "ok"|"refused"|"empty", "reason", "added", "already_queued", "busy", "invalid",
    "merged", "items": ({"key", "title", "status", "reason", "task_id"}, ...)}``

    Refusals are whole-batch and explicit: closed gate (BT_REMOVED_MESSAGE), missing component
    (the install hint), more than MAX_DOWNLOAD_HITS selected, or no valid magnet at all. Invalid
    rows inside an otherwise valid batch are reported per item, never silently dropped.
    """
    hits = tuple(hit for hit in (hits or ()) if isinstance(hit, ResourceHit))
    if not hits:
        return {"status": "empty", "reason": "没有选中的资源", "added": 0, "already_queued": 0,
                "busy": 0, "invalid": 0, "merged": 0, "items": ()}
    reason = bt_gate_reason()
    if reason:
        return _refused(reason, hits)
    try:
        bt_policy.require_bt_available()
    except UnsupportedError as exc:
        return _refused(str(exc), hits)
    if len(hits) > MAX_DOWNLOAD_HITS:
        return _refused(f"一次最多加入 {MAX_DOWNLOAD_HITS} 条磁链，请减少选择后重试", hits)
    groups, merged = _merge_group(hits)
    if not groups:
        return _refused("选中结果尚无有效磁链哈希；有详情的结果可先补全来源磁链", hits)
    intent_id = str(intent_id or "") or uuid.uuid4().hex[:12]
    # Lazy dependency contract: tests may inject the shared admission step.
    from .resource_admission import admit_prepared

    items = []
    representatives = {}
    added = already = busy = invalid = 0
    for hit in hits:
        try:
            ident = parse_magnet(hit.magnet).ident
        except (TypeError, ValueError):
            ident = ""
        if not ident:
            invalid += 1
            items.append({"key": hit.key, "title": hit.title, "status": "invalid",
                          "reason": "无有效磁链哈希；可先补全来源磁链", "task_id": ""})
            continue
        if ident in representatives:
            if report_merged:
                representative = representatives[ident]
                task_id = representative["task_id"]
                status = "merged" if representative["status"] in ("added", "requeued", "already_queued") else representative["status"]
                items.append({"key": hit.key, "title": hit.title, "status": status,
                              "reason": "与同哈希资源合并" if status == "merged" else representative["reason"],
                              "task_id": task_id})
            continue  # same identity: its endpoints already merged into the first representative
        magnet, first = groups[ident]
        spec = TaskSpec(url=magnet, platform="bt", kind="single", out_dir=settings.out_dir,
                        options=TaskOptions(bt={}))
        if cap_kib:
            spec.options.bt["resource_down_kb"] = int(cap_kib)
        try:
            from ..core.settings import refresh_bt_spec

            refresh_bt_spec(spec, settings)
            status, why, task_id = admit_prepared(scheduler, spec, intent_id=intent_id)
        except UnsupportedError as exc:
            status, why, task_id = "refused", str(exc), ""
        except (ValueError, TypeError, RuntimeError, OSError) as exc:
            status, why, task_id = "refused", str(exc)[:200], ""
        if status in ("added", "requeued"):
            added += 1
        elif status == "already_queued":
            already += 1
        elif status == "busy_other_page":
            busy += 1
        item = {"key": first.key, "title": first.title, "status": status, "reason": why, "task_id": task_id}
        representatives[ident] = item
        items.append(item)
    return {"status": "ok", "reason": "", "added": added, "already_queued": already,
            "busy": busy, "invalid": invalid, "merged": merged, "items": tuple(items)}
