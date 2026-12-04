"""Immutable, local input/result contracts. No Qt, account lookup, filesystem or network access.

Input page identity is deliberately separate from the scheduler's frozen runtime identity.
Line/record numbers are one-based; text ranges are zero-based half-open Python character ranges.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, replace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


@dataclass(frozen=True)
class SourceRef:
    source_id: str
    kind: str = "text"
    revision: int = 0
    record_index: int | None = None
    physical_lines: tuple[int, int] | None = None
    text_range: tuple[int, int] | None = None
    excerpt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> SourceRef:
        fields = dict(value)
        for name in ("physical_lines", "text_range"):
            if fields.get(name) is not None:
                fields[name] = tuple(fields[name])
        return cls(**fields)


@dataclass(frozen=True)
class InputCandidate:
    id: str
    source: SourceRef
    raw_url: str
    url: str
    platform: str
    kind: str
    ident: str = ""
    tab: str = ""
    section: str = ""
    editor_key: str = ""
    runtime_key: str = ""
    list_id: str = ""
    unpack_password: str = ""
    restored_from: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class InputRow:
    candidate: InputCandidate
    decision: str
    reason_code: str = ""
    reason: str = ""
    action_codes: tuple[str, ...] = ()
    duplicate_of: str = ""
    target_url: str = ""
    target_state: str = "unresolved"
    task_id: str = ""
    batch_id: str = ""
    wait_reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class InputAnalysis:
    revision: int
    source_token: str
    rows: tuple[InputRow, ...]
    options_view: tuple[tuple[str, object], ...] = ()
    destination_view: tuple[tuple[str, object], ...] = ()
    bulk: bool = False
    source_count: int | None = None
    physical_lines: int | None = None

    @property
    def counts(self) -> dict[str, int | None]:
        values = dict.fromkeys(("ready", "needs_resolution", "needs_judgement", "needs_options", "refused",
                               "duplicate_input", "duplicate_editor", "queued_same", "queued_other_page"), 0)
        values.update(Counter(row.decision for row in self.rows))
        values["total"] = self.source_count if self.bulk else len(self.rows)
        return dict(values)

    def to_dict(self) -> dict:
        return dict(asdict(self), counts=self.counts)


@dataclass(frozen=True)
class AdmissionItem:
    candidate_id: str
    source: SourceRef
    url: str
    status: str
    reason: str = ""
    task_id: str = ""
    batch_id: str = ""
    wait_reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class AdmissionReceipt:
    intent_id: str
    items: tuple[AdmissionItem, ...] = ()
    task_ids: tuple[str, ...] = ()
    batch_ids: tuple[str, ...] = ()
    source_id: str = "input"
    revision: int = 0
    state: str = "complete"
    totals: tuple[tuple[str, int], ...] = ()
    details: tuple[str, ...] = ()

    @property
    def counts(self) -> dict[str, int]:
        return dict(self.totals) if self.totals else dict(Counter(item.status for item in self.items))

    def to_dict(self) -> dict:
        return dict(asdict(self), counts=self.counts)


@dataclass(frozen=True)
class QueueEntry:
    runtime_key: str
    editor_key: str
    task_id: str
    url: str
    status: str
    bulk: bool = False


@dataclass(frozen=True)
class InputSnapshot:
    revision: int
    source_token: str
    text: str
    options_generation: str
    settings_generation: str
    options_view: tuple[tuple[str, object], ...] = ()
    destination_view: tuple[tuple[str, object], ...] = ()
    source_id: str = "input"
    bulk: bool = False
    source_count: int | None = None
    physical_lines: int | None = None

    @property
    def token(self) -> tuple:
        return self.revision, self.source_token, self.options_generation, self.settings_generation


def candidate_for_route(route, raw_url: str, source: SourceRef, candidate_id: str) -> InputCandidate:
    """Use the already computed Route; do not classify again to construct either identity."""
    from . import sites
    platform, kind = route.platform.value, route.kind.value
    runtime = sites.url_key(route.url) if platform in ("unknown", "sites") else route.key()
    page = route.tab or route.section
    if platform == "instagram" and kind == "profile":
        parts = urlsplit(route.url).path.strip("/").split("/")
        if len(parts) > 1 and parts[1].lower() in ("reels", "tagged", "saved"):
            page = parts[1].lower()
    editor = runtime + "|page:" + page if page else runtime
    return InputCandidate(candidate_id, source, raw_url, route.url, platform, kind, route.ident, route.tab,
                          route.section, editor, runtime, route.list_id)


def apply_netdisk_code(url: str, code: str) -> str:
    """Insert or update ``pwd=<code>`` in the query string before any ``#fragment``."""
    code = str(code or "").strip()
    if not code:
        return url
    parts = urlsplit(url)
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "pwd"]
    params.append(("pwd", code))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def candidates_from_text(text: str, revision: int, *, source_id: str = "input", resolved_targets=None) -> tuple:
    from . import router, share_extract
    from .url_semantics import normalize_mirror_and_clean_url

    resolved = resolved_targets or {}
    records = share_extract.extract_share_records(text)
    candidates = []
    for i, rec in enumerate(records):
        source = SourceRef(
            source_id,
            revision=revision,
            record_index=i + 1,
            physical_lines=(rec.line_no, rec.line_no),
            text_range=rec.text_range,
            excerpt=rec.excerpt or rec.url,
        )
        target = normalize_mirror_and_clean_url(router.unwrap_share_url(resolved.get(rec.url) or rec.url))
        route = router.safe_classify(target)
        # v0.47-v0.64: multi-line scoped access code (or #fragment code) joins the link as ?pwd=; explicit URL query wins.
        if route.platform.value in share_extract._NETDISK_PLATFORMS and route.kind.value != "unknown":
            has_q_pwd = any(k.lower() in ("pwd", "pass", "passcode", "password", "code")
                            for k, _v in parse_qsl(urlsplit(target).query, keep_blank_values=False))
            if not has_q_pwd and rec.access_code:
                route = replace(route, url=apply_netdisk_code(target, rec.access_code))
        cand = candidate_for_route(route, rec.url, source, f"{source_id}:{revision}:{i}")
        if rec.unpack_password or rec.restored_from:
            cand = replace(cand, unpack_password=rec.unpack_password, restored_from=rec.restored_from)
        candidates.append(cand)
    return tuple(candidates)


def analyse_input(candidates, queue_view=(), site_verdicts=None, *, revision=0, source_token="",
                  options_view=(), destination_view=(), resolution_errors=None) -> InputAnalysis:
    """A pure projection of explicit snapshots; no account, kernel, filesystem, queue mutation or request."""
    from . import router
    from .bt_policy import BT_REMOVED_MESSAGE, bt_disabled_reason, bt_enabled
    from .media_options import has_selection
    verdicts, errors = site_verdicts or {}, resolution_errors or {}
    options = dict(options_view)
    active = {entry.runtime_key: entry for entry in queue_view if entry.status not in ("done", "failed", "canceled")}
    seen, preparing, rows = {}, {}, []
    for item in candidates:
        decision, reason, code, duplicate, task_id = "ready", "", "", "", ""
        actions = ("edit", "remove", "copy")
        target_state = "resolved" if item.url != item.raw_url else "unresolved"
        refusal = item.tab or (router.page_refusal(item.url) if item.kind in ('unknown', 'profile') else '')
        if bt_disabled_reason(item):
            decision, reason, code = "refused", BT_REMOVED_MESSAGE, "bt_removed"
        elif refusal:
            decision, reason, code = "refused", refusal + "，请改贴支持的主页、作品或合集链接", "unsupported_page"
        elif item.raw_url in errors and item.kind == 'short':
            decision, reason, code = "needs_resolution", errors[item.raw_url], "resolution_failed"
            actions += ("resolve",)
        elif item.kind == "short":
            decision, reason, code = "needs_resolution", "短链接，目标尚未解析", "short_unresolved"
            actions += ("resolve",)
        elif item.platform == "unknown":
            try:
                parsed = urlsplit(item.url)
                valid = parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)
                torrent = parsed.path.lower().endswith(".torrent")
            except ValueError:
                valid, torrent = False, False
            verdict = verdicts.get(item.url)
            if torrent and not bt_enabled():
                decision, reason, code = "refused", BT_REMOVED_MESSAGE, "bt_removed"
            elif not valid:
                decision, reason, code = "refused", "无法解析的链接", "invalid_url"
            elif verdict is None or verdict.verdict == "undecided":
                decision, reason, code = ("needs_judgement", errors.get(item.url) or errors.get(item.raw_url)
                                          or getattr(verdict, "reason", "")
                                          or "暂未判定，请稍后重试或开始时重新判断", "site_pending")
            elif verdict.verdict != "ok":
                decision, reason, code = "refused", verdict.reason or "这个网站暂不支持", "site_refused"
            else:
                kind = verdict.kind if verdict.kind in ('single', 'profile', 'collection') else 'single'
                item = replace(item, platform="sites", kind=kind)
        if decision == "ready" and item.platform != "bt" and not has_selection(options):
            decision, reason, code = "needs_options", "至少选择一种内容类型", "media_unselected"
        if decision != 'refused':
            if item.editor_key in seen:
                decision, reason, code, duplicate = "duplicate_input", "本次输入中重复的链接", "duplicate_input", seen[item.editor_key]
            elif decision == 'ready' and item.runtime_key in active:
                entry = active[item.runtime_key]
                task_id = entry.task_id
                if entry.editor_key == item.editor_key:
                    decision, reason, code = "queued_same", "该链接已经在队列中", "queued_same"
                else:
                    decision, reason, code = "queued_other_page", "同账号的另一页面已在队列中，完成后再加本页", "queued_other_page"
            elif decision == 'ready' and item.runtime_key in preparing and preparing[item.runtime_key] != item.editor_key:
                decision, reason, code = "queued_other_page", "本次已有同账号的另一页面，先完成前一项再加本页", "input_other_page"
            elif decision == 'ready':
                preparing[item.runtime_key] = item.editor_key
            seen[item.editor_key] = item.id
        rows.append(InputRow(item, decision, code, reason, actions, duplicate, item.url, target_state, task_id))
    return InputAnalysis(revision, source_token, tuple(rows), tuple(options_view), tuple(destination_view))
