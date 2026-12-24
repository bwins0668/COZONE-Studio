"""Transfers queue virtual model, card delegate & speed sparkline."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractItemView, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QWidget

from ...core import platforms as PF
from ...core.platform_groups import ALL_NETDISK_SET
from ...core.scheduler import CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, QUEUED, RUNNING, TaskState
from ...core.task_display import ACTION_STATUSES, label as status_label, platform_text
from ...core.task_state import (
    _derive_pinned_direct_filename,
    _locate_existing_part_file,
    is_expired_direct_link_task,
    validate_rebind_source_url,
)
from ..task_model import fmt_bytes
from .motion import AnimatedProgressTracker, motion_enabled
from .theme import ensure_wcag_contrast, mono_font, platform_accent, studio_theme
from .widgets import paint_checkbox_indicator

_log = logging.getLogger("cozone.studio.transfers_model")

_EXPIRED_CDN_SIG_RE = re.compile(
    r"(?:(?:http(?:\s+error)?|status(?:\s+code)?|code)\s*[:=]?\s*(?:403|410)\b|\b(?:403|410)\s*(?:forbidden|gone|error|:|：|\b)|"
    r"\b(?:signature\s+expired|expired\s+signature|url\s+expired|gone)\b|"
    r"签名(?:已)?过期|直链(?:签名)?(?:已)?(?:过期|失效))",
    re.I,
)
_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(?:(\d+)-(\d+)|(\*))/(\d+|\*)\s*$", re.I)


def _wcag_fg(fg: str, bg: str) -> str:
    return ensure_wcag_contrast(str(fg), (str(bg),), min_ratio=4.5)


def _alpha_blend_hex(fg_hex: str, alpha_255: int, bg_hex: str) -> str:
    f = QColor(str(fg_hex))
    b = QColor(str(bg_hex))
    a = max(0.0, min(1.0, float(alpha_255) / 255.0))
    return QColor(
        int(round(f.red() * a + b.red() * (1.0 - a))),
        int(round(f.green() * a + b.green() * (1.0 - a))),
        int(round(f.blue() * a + b.blue() * (1.0 - a))),
    ).name()


def is_expired_cdn_signature_task(st: TaskState | None) -> bool:
    """True when *st* is a failed/paused direct HTTP(S) task hitting expired CDN signature (HTTP 403/410)."""
    if st is None or getattr(st, "spec", None) is None:
        return False
    plat = str(getattr(st.spec, "platform", "") or "")
    url = str(getattr(st.spec, "url", "") or "").strip()
    if plat == "bt" or not url.lower().startswith(("http://", "https://")):
        return False
    if st.status not in (FAILED, PAUSED):
        return False
    media = getattr(getattr(st.spec, "options", None), "media", None)
    has_takeover = isinstance(media, dict) and isinstance(media.get("browser_takeover"), dict)
    if plat in ALL_NETDISK_SET and not has_takeover:
        return False
    recent_logs = " ".join(str(m) for _t, _l, m in list(getattr(st, "logs", ()) or ())[-8:])
    blob = " ".join(
        str(x or "")
        for x in (
            getattr(st, "message", ""),
            getattr(st, "error_kind", ""),
            getattr(st, "error_reason", ""),
            recent_logs,
        )
    )
    if _EXPIRED_CDN_SIG_RE.search(blob):
        return True
    return bool(is_expired_direct_link_task(st) and any(k in blob.lower() for k in ("403", "410", "expired", "forbidden", "gone", "签名", "过期")))


@dataclass(frozen=True)
class ParsedContentRange:
    """Strict parsed RFC 9110 ``Content-Range`` byte range."""

    start: int | None
    end: int | None
    total: int | None
    unsatisfied: bool = False

    @property
    def span_length(self) -> int | None:
        if self.start is None or self.end is None:
            return None
        return self.end - self.start + 1


def parse_content_range(header: str | None) -> ParsedContentRange | None:
    """Parse ``Content-Range`` (``bytes start-end/total`` or ``bytes */total``); None if malformed."""
    raw = str(header or "").strip()
    if not raw:
        return None
    m = _CONTENT_RANGE_RE.match(raw)
    if not m:
        return None
    start_s, end_s, star_s, total_s = m.groups()
    total: int | None = None
    if total_s != "*":
        total = int(total_s)
        if total <= 0:
            return None
    if star_s is not None:
        if total is None:
            return None
        return ParsedContentRange(start=None, end=None, total=total, unsatisfied=True)
    start = int(start_s)
    end = int(end_s)
    if start < 0 or end < start:
        return None
    if total is not None and end >= total:
        return None
    return ParsedContentRange(start=start, end=end, total=total, unsatisfied=False)


@dataclass(frozen=True)
class RangeResumeVerdict:
    """Decision from validating an HTTP Range response before appending into an existing ``.part`` file."""

    ok: bool
    action: str  # "append", "write_fresh", "already_complete", "refresh_url", "restart_required", "reject", "abort"
    verified_offset: int
    range_end: int | None = None
    total_bytes: int | None = None
    reason: str = ""


def verify_content_range_for_append(
    status_code: int,
    content_range: str | None,
    expected_offset: int,
    *,
    expected_total: int | None = None,
    content_length: int | None = None,
) -> RangeResumeVerdict:
    """Verify HTTP status + ``Content-Range`` byte-offset alignment before appending to ``.part``."""
    try:
        offset = int(expected_offset)
    except (TypeError, ValueError):
        return RangeResumeVerdict(False, "abort", 0, reason="无效的本地分片偏移量")
    if offset < 0:
        return RangeResumeVerdict(False, "abort", 0, reason="本地分片偏移量不能为负")

    exp_tot: int | None = None
    if expected_total is not None:
        try:
            v = int(expected_total)
            exp_tot = v if v > 0 else None
        except (TypeError, ValueError):
            exp_tot = None

    cl_val: int | None = None
    if content_length is not None and str(content_length).strip() != "":
        try:
            cl_i = int(content_length)
            if cl_i < 0:
                return RangeResumeVerdict(False, "reject", offset, reason="响应 Content-Length 非法")
            cl_val = cl_i
        except (TypeError, ValueError):
            return RangeResumeVerdict(False, "reject", offset, reason="响应 Content-Length 格式无效")

    code = int(status_code)
    if code in (403, 410):
        return RangeResumeVerdict(
            False,
            "refresh_url",
            offset,
            total_bytes=exp_tot,
            reason=f"HTTP {code} 直链签名已过期，请刷新直链（已保留 .part 分片）",
        )

    if code == 416:
        parsed = parse_content_range(content_range)
        if (
            parsed is not None
            and parsed.unsatisfied
            and parsed.total is not None
            and offset > 0
            and parsed.total == offset
            and (exp_tot is None or exp_tot == parsed.total)
        ):
            return RangeResumeVerdict(
                True,
                "already_complete",
                offset,
                range_end=offset - 1,
                total_bytes=parsed.total,
                reason="分片字节数已与服务端总大小一致",
            )
        return RangeResumeVerdict(
            False,
            "reject",
            offset,
            total_bytes=parsed.total if parsed is not None else exp_tot,
            reason="HTTP 416 分片偏移超出服务端范围，保留 .part 未追加",
        )

    if code == 206:
        parsed = parse_content_range(content_range)
        if offset > 0:
            if parsed is None or parsed.unsatisfied or parsed.start is None or parsed.end is None:
                return RangeResumeVerdict(
                    False,
                    "reject",
                    offset,
                    reason="HTTP 206 缺少有效的 Content-Range 响应头，拒绝盲目追加",
                )
            if parsed.start != offset:
                return RangeResumeVerdict(
                    False,
                    "reject",
                    offset,
                    range_end=parsed.end,
                    total_bytes=parsed.total,
                    reason=f"Content-Range 起始偏移不匹配（期望 {offset}，实际 {parsed.start}），保留 .part 未追加",
                )
            if exp_tot is not None and parsed.total is not None and parsed.total != exp_tot:
                return RangeResumeVerdict(
                    False,
                    "reject",
                    offset,
                    range_end=parsed.end,
                    total_bytes=parsed.total,
                    reason=f"服务端文件总大小变化（期望 {exp_tot}，实际 {parsed.total}），拒绝拼接不同文件",
                )
            span = parsed.span_length
            if cl_val is not None and span is not None and cl_val != span:
                return RangeResumeVerdict(
                    False,
                    "reject",
                    offset,
                    range_end=parsed.end,
                    total_bytes=parsed.total,
                    reason=f"Content-Length ({cl_val}) 与 Content-Range 区间长度 ({span}) 不一致",
                )
            return RangeResumeVerdict(
                True,
                "append",
                parsed.start,
                range_end=parsed.end,
                total_bytes=parsed.total if parsed.total is not None else exp_tot,
                reason="Content-Range 偏移校验通过",
            )

        # offset == 0 with 206
        if content_range is not None and str(content_range).strip():
            if parsed is None or parsed.unsatisfied or parsed.start != 0:
                return RangeResumeVerdict(
                    False,
                    "reject",
                    0,
                    reason="HTTP 206 初始分片 Content-Range 起始偏移非 0",
                )
            if exp_tot is not None and parsed.total is not None and parsed.total != exp_tot:
                return RangeResumeVerdict(
                    False,
                    "reject",
                    0,
                    total_bytes=parsed.total,
                    reason=f"服务端文件总大小变化（期望 {exp_tot}，实际 {parsed.total}）",
                )
            if cl_val is not None and parsed.span_length is not None and cl_val != parsed.span_length:
                return RangeResumeVerdict(
                    False,
                    "reject",
                    0,
                    reason="Content-Length 与 Content-Range 区间长度不一致",
                )
            return RangeResumeVerdict(
                True,
                "write_fresh",
                0,
                range_end=parsed.end,
                total_bytes=parsed.total if parsed.total is not None else cl_val,
                reason="初始分片校验通过",
            )
        return RangeResumeVerdict(
            True,
            "write_fresh",
            0,
            total_bytes=cl_val if cl_val is not None else exp_tot,
            reason="初始分片写入",
        )

    if code == 200:
        if offset > 0:
            return RangeResumeVerdict(
                False,
                "restart_required",
                offset,
                total_bytes=cl_val,
                reason="服务端返回 HTTP 200（忽略 Range），禁止向已有 .part 追加全量内容",
            )
        if exp_tot is not None and cl_val is not None and cl_val != exp_tot:
            return RangeResumeVerdict(
                False,
                "reject",
                0,
                total_bytes=cl_val,
                reason=f"服务端文件总大小变化（期望 {exp_tot}，实际 {cl_val}）",
            )
        return RangeResumeVerdict(True, "write_fresh", 0, total_bytes=cl_val if cl_val is not None else exp_tot)

    return RangeResumeVerdict(False, "reject", offset, reason=f"非预期的 HTTP 状态码：{code}")


@dataclass(frozen=True)
class PartResumeSnapshot:
    """Read-only inspection of a task's ``.part`` partial file and target complete file on disk."""

    filename: str
    target_path: Path | None
    part_path: Path | None
    sidecar_path: Path | None
    part_exists: bool
    part_bytes: int
    expected_total: int | None
    complete_file_exists: bool
    complete_file_bytes: int
    is_expired_cdn: bool

    @property
    def can_resume_part(self) -> bool:
        return bool(self.part_exists and self.part_bytes > 0 and not self.complete_file_exists)


def _read_part_sidecar_total(sidecar: Path | None) -> int | None:
    if sidecar is None:
        return None
    try:
        if not sidecar.is_file():
            return None
        info = json.loads(sidecar.read_text("utf-8"))
        if isinstance(info, dict) and info.get("total"):
            tot = int(info["total"])
            return tot if tot > 0 else None
    except (OSError, ValueError, TypeError):
        _log.debug("读取 .part.json 侧车元数据失败: %s", sidecar, exc_info=True)
    return None


def inspect_task_part_resume(st: TaskState | None) -> PartResumeSnapshot:
    """Inspect existing ``.part`` bytes and complete target file for *st* without mutating disk."""
    if st is None or getattr(st, "spec", None) is None:
        return PartResumeSnapshot("", None, None, None, False, 0, None, False, 0, False)

    url = str(getattr(st.spec, "url", "") or "")
    pinned_fname = _derive_pinned_direct_filename(st, url, url)
    part_path = _locate_existing_part_file(st, pinned_fname)
    if part_path is not None and not pinned_fname and part_path.name.lower().endswith(".part") and len(part_path.name) > 5:
        pinned_fname = part_path.name[:-5]

    target_path: Path | None = None
    if part_path is not None:
        target_path = part_path.with_name(part_path.name[:-5]) if part_path.name.lower().endswith(".part") else None
    elif pinned_fname:
        folder = str(getattr(st, "folder", "") or "").strip()
        out_dir = str(getattr(st.spec, "out_dir", "") or "").strip()
        if folder:
            fp = Path(folder)
            target_path = fp if fp.is_file() else (fp / pinned_fname)
        elif out_dir:
            target_path = Path(os.path.normpath(out_dir)) / "sites" / "media" / pinned_fname
        if target_path is not None:
            part_path = target_path.with_name(target_path.name + ".part")

    sidecar_path = part_path.with_name(part_path.name + ".json") if part_path is not None else None
    part_exists = False
    part_bytes = 0
    if part_path is not None:
        try:
            if part_path.is_file() and not part_path.is_symlink():
                part_exists = True
                part_bytes = max(0, int(part_path.stat().st_size))
        except OSError:
            _log.debug("读取 .part 文件大小失败: %s", part_path, exc_info=True)

    complete_exists = False
    complete_bytes = 0
    if target_path is not None:
        try:
            if target_path.exists() or target_path.is_symlink():
                complete_exists = True
                if target_path.is_file() and not target_path.is_symlink():
                    complete_bytes = max(0, int(target_path.stat().st_size))
        except OSError:
            _log.debug("检查目标完整文件失败: %s", target_path, exc_info=True)

    side_total = _read_part_sidecar_total(sidecar_path)
    state_total = getattr(st, "cur_total", None)
    try:
        state_total_i = int(state_total) if state_total else None
    except (TypeError, ValueError):
        state_total_i = None
    expected_total = side_total or (state_total_i if state_total_i and state_total_i > 0 else None)

    return PartResumeSnapshot(
        filename=pinned_fname,
        target_path=target_path,
        part_path=part_path,
        sidecar_path=sidecar_path,
        part_exists=part_exists,
        part_bytes=part_bytes,
        expected_total=expected_total,
        complete_file_exists=complete_exists,
        complete_file_bytes=complete_bytes,
        is_expired_cdn=is_expired_cdn_signature_task(st),
    )


@dataclass(frozen=True)
class PartResumeOutcome:
    """Result of executing a verified ``.part``-preserving HTTP Range resume."""

    ok: bool
    status: str  # "completed", "partial", "complete_file_exists", "expired_signature", "range_mismatch", "restart_required", "invalid_url", "io_error"
    target_path: Path
    part_path: Path
    http_status: int | None = None
    part_bytes_before: int = 0
    part_bytes_after: int = 0
    appended_bytes: int = 0
    total_bytes: int | None = None
    reason: str = ""


def _atomic_publish_no_overwrite(part_path: Path, target_path: Path) -> bool:
    """Publish *part_path* to *target_path* without ever silently overwriting an existing complete file."""
    if target_path.exists() or target_path.is_symlink():
        return False
    try:
        os.link(part_path, target_path)
    except FileExistsError:
        return False
    except OSError:
        if target_path.exists() or target_path.is_symlink():
            return False
        try:
            os.rename(part_path, target_path)
            return True
        except FileExistsError:
            return False
    else:
        try:
            os.unlink(part_path)
        except OSError:
            _log.debug("清理已发布的 .part 源文件失败: %s", part_path, exc_info=True)
        return True


def _header_ci(headers, name: str) -> str | None:
    if headers is None:
        return None
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val)
    target = name.lower()
    items = headers.items() if hasattr(headers, "items") else ()
    for k, v in items:
        if str(k).lower() == target:
            return str(v)
    return None


def _write_part_sidecar_atomic(sidecar: Path, *, url: str, total: int | None) -> None:
    payload = {
        "total": int(total) if total and total > 0 else None,
        "host": (urlsplit(url).netloc or "").lower(),
        "etag": None,
        "last_modified": None,
    }
    tmp = sidecar.with_name(sidecar.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, sidecar)
    except OSError:
        _log.debug("写入 .part.json 侧车失败: %s", sidecar, exc_info=True)


def _iter_response_chunks(resp, chunk_size: int):
    if hasattr(resp, "iter_content"):
        for chunk in resp.iter_content(chunk_size=chunk_size):
            if chunk:
                yield bytes(chunk)
        return
    if hasattr(resp, "read"):
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            yield bytes(chunk)
        return
    body = getattr(resp, "content", b"")
    if body:
        yield bytes(body)


def resume_part_with_verified_range(
    url: str,
    target_path: Path | str,
    *,
    fetcher=None,
    headers: dict[str, str] | None = None,
    expected_total: int | None = None,
    allow_overwrite: bool = False,
    chunk_size: int = 65536,
    timeout: float = 30.0,
) -> PartResumeOutcome:
    """Resume a ``.part`` download from a refreshed CDN URL with strict ``Content-Range`` verification.

    Guarantees:
    - Public HTTP(S) validation via ``validate_rebind_source_url`` (rejects SSRF / BT / private IPs).
    - Existing complete files at *target_path* are NEVER silently overwritten (unless ``allow_overwrite=True``).
    - Existing ``.part`` bytes are preserved intact on HTTP 403/410, ``Content-Range`` offset mismatch,
      unexpected HTTP 200 full-body response, or file collision.
    """
    target = Path(target_path)
    part = target.with_name(target.name + ".part")
    sidecar = part.with_name(part.name + ".json")

    have = 0
    try:
        if part.is_file() and not part.is_symlink():
            have = max(0, int(part.stat().st_size))
    except OSError as exc:
        return PartResumeOutcome(False, "io_error", target, part, reason=f"无法读取 .part 文件：{exc}")

    try:
        clean_url = validate_rebind_source_url(url)
    except ValueError as exc:
        return PartResumeOutcome(
            False,
            "invalid_url",
            target,
            part,
            part_bytes_before=have,
            part_bytes_after=have,
            reason=str(exc),
        )

    if not allow_overwrite and (target.exists() or target.is_symlink()):
        return PartResumeOutcome(
            False,
            "complete_file_exists",
            target,
            part,
            part_bytes_before=have,
            part_bytes_after=have,
            reason="目标完整文件已存在，已保护原文件未覆盖",
        )

    eff_expected_total = expected_total if (expected_total and expected_total > 0) else _read_part_sidecar_total(sidecar)
    req_headers = dict(headers or {})
    if have > 0:
        req_headers["Range"] = f"bytes={have}-"

    own_session = None
    try:
        if fetcher is None:
            import requests

            own_session = requests.Session()
            own_session.trust_env = False
            resp_obj = own_session.get(clean_url, headers=req_headers, stream=True, timeout=timeout)
        elif hasattr(fetcher, "get"):
            resp_obj = fetcher.get(clean_url, headers=req_headers, stream=True, timeout=timeout)
        else:
            resp_obj = fetcher(clean_url, req_headers)
    except (OSError, ValueError, RuntimeError) as exc:
        if own_session is not None:
            own_session.close()
        return PartResumeOutcome(
            False,
            "io_error",
            target,
            part,
            part_bytes_before=have,
            part_bytes_after=have,
            total_bytes=eff_expected_total,
            reason=f"请求刷新直链失败：{exc}",
        )

    try:
        status_code = int(getattr(resp_obj, "status_code", 0) or 0)
        resp_headers = getattr(resp_obj, "headers", None)
        cr_raw = _header_ci(resp_headers, "Content-Range")
        cl_raw = _header_ci(resp_headers, "Content-Length")
        cl_int: int | None = None
        if cl_raw is not None and cl_raw.strip():
            try:
                cl_int = int(cl_raw.strip())
            except ValueError:
                cl_int = -1

        verdict = verify_content_range_for_append(
            status_code,
            cr_raw,
            have,
            expected_total=eff_expected_total,
            content_length=cl_int,
        )

        if not verdict.ok:
            status_tag = {
                "refresh_url": "expired_signature",
                "restart_required": "restart_required",
            }.get(verdict.action, "range_mismatch")
            return PartResumeOutcome(
                False,
                status_tag,
                target,
                part,
                http_status=status_code,
                part_bytes_before=have,
                part_bytes_after=have,
                appended_bytes=0,
                total_bytes=verdict.total_bytes,
                reason=verdict.reason,
            )

        if verdict.action == "already_complete":
            if allow_overwrite:
                os.replace(part, target)
            elif not _atomic_publish_no_overwrite(part, target):
                return PartResumeOutcome(
                    False,
                    "complete_file_exists",
                    target,
                    part,
                    http_status=status_code,
                    part_bytes_before=have,
                    part_bytes_after=have,
                    total_bytes=verdict.total_bytes,
                    reason="目标完整文件已存在，已保护原文件未覆盖",
                )
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                _log.debug("清理 .part.json 侧车失败: %s", sidecar, exc_info=True)
            return PartResumeOutcome(
                True,
                "completed",
                target,
                part,
                http_status=status_code,
                part_bytes_before=have,
                part_bytes_after=have,
                appended_bytes=0,
                total_bytes=verdict.total_bytes,
                reason="分片已完整，已原子发布目标文件",
            )

        target.parent.mkdir(parents=True, exist_ok=True)
        write_mode = "ab" if verdict.action == "append" else "wb"
        if write_mode == "ab":
            cur_disk = part.stat().st_size if part.is_file() else 0
            if cur_disk != have:
                return PartResumeOutcome(
                    False,
                    "range_mismatch",
                    target,
                    part,
                    http_status=status_code,
                    part_bytes_before=have,
                    part_bytes_after=cur_disk,
                    reason=f"追加前 .part 偏移发生变化（期望 {have}，实际 {cur_disk}）",
                )

        appended = 0
        with open(part, write_mode) as fh:
            for chunk in _iter_response_chunks(resp_obj, chunk_size):
                fh.write(chunk)
                appended += len(chunk)
            fh.flush()

        after_size = part.stat().st_size if part.is_file() else 0
        final_total = verdict.total_bytes
        _write_part_sidecar_atomic(sidecar, url=clean_url, total=final_total)

        expected_span = (
            (verdict.range_end - verdict.verified_offset + 1)
            if verdict.range_end is not None
            else None
        )
        is_complete = False
        if final_total is not None:
            is_complete = after_size == final_total
        elif expected_span is not None:
            is_complete = appended == expected_span
        elif verdict.action == "write_fresh" and appended > 0:
            is_complete = True

        if not is_complete:
            return PartResumeOutcome(
                False,
                "partial",
                target,
                part,
                http_status=status_code,
                part_bytes_before=have,
                part_bytes_after=after_size,
                appended_bytes=appended,
                total_bytes=final_total,
                reason=f"续传未完整结束（已保留 {after_size} 字节分片）",
            )

        if allow_overwrite:
            os.replace(part, target)
        elif not _atomic_publish_no_overwrite(part, target):
            return PartResumeOutcome(
                False,
                "complete_file_exists",
                target,
                part,
                http_status=status_code,
                part_bytes_before=have,
                part_bytes_after=after_size,
                appended_bytes=appended,
                total_bytes=final_total,
                reason="发布阶段检测到目标完整文件已存在，已保护原文件未覆盖",
            )

        try:
            sidecar.unlink(missing_ok=True)
        except OSError:
            _log.debug("清理 .part.json 侧车失败: %s", sidecar, exc_info=True)
        return PartResumeOutcome(
            True,
            "completed",
            target,
            part,
            http_status=status_code,
            part_bytes_before=have,
            part_bytes_after=after_size,
            appended_bytes=appended,
            total_bytes=final_total,
            reason="已验证 Content-Range 偏移并完成续传",
        )
    except OSError as exc:
        cur_after = part.stat().st_size if part.is_file() else have
        return PartResumeOutcome(
            False,
            "io_error",
            target,
            part,
            part_bytes_before=have,
            part_bytes_after=cur_after,
            total_bytes=eff_expected_total,
            reason=f"写入分片失败：{exc}",
        )
    finally:
        close_fn = getattr(resp_obj, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except (OSError, RuntimeError):
                _log.debug("关闭 HTTP 响应流失败", exc_info=True)
        if own_session is not None:
            try:
                own_session.close()
            except (OSError, RuntimeError):
                _log.debug("关闭临时 HTTP 会话失败", exc_info=True)


def _human_task_title(st: TaskState) -> str:
    """Format a clean human-readable primary title instead of dumping raw 90-char URLs as headlines."""
    cur = str(getattr(st, "cur_name", "") or "").strip()
    if cur and not cur.lower().startswith(("http://", "https://")):
        return cur
    folder = str(getattr(st, "folder", "") or "").strip().rstrip("\\/")
    if folder:
        leaf = os.path.basename(folder)
        if leaf and leaf.lower() not in ("downloads", "cozone", "out"):
            return leaf
    url = str(getattr(st.spec, "url", "") or "").strip()
    if not url:
        return platform_text(st)
    if url.lower().startswith("magnet:?"):
        from urllib.parse import parse_qs, urlsplit
        dn = (parse_qs(urlsplit(url).query).get("dn") or [""])[0]
        return dn.strip() or f"磁力资源 · {url[20:32]}"
    try:
        from urllib.parse import unquote, urlsplit
        sp = urlsplit(url if "://" in url else "https://" + url)
        host = (sp.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        segs = [unquote(s) for s in sp.path.split("/") if s]
        tail = segs[-1] if segs else host
        if len(tail) > 28:
            tail = tail[:24] + "…"
        plat_lbl = platform_text(st)
        if plat_lbl and plat_lbl != "其他网站":
            return f"{plat_lbl} · {tail}" if tail and tail != host else f"{plat_lbl} 分享资源"
        return f"{host}/{tail}" if tail and tail != host else (host or url)
    except Exception:
        return url


_STATUS_ROLE_MAP = {
    DONE: "ok",
    RUNNING: "accent",
    QUEUED: "muted",
    PAUSED: "warn",
    FAILED: "err",
    NEED_LOGIN: "err",
    NEED_VERIFY: "warn",
    CANCELED: "muted",
}


def _primary_action_info(st: TaskState, paused_platforms: dict | None = None) -> tuple[str, str]:
    """Return (action_key, button_label) for inline row CTA."""
    if st.login_problem == NEED_LOGIN or st.status == NEED_LOGIN:
        return "login", "登录并续传"
    if st.login_problem == NEED_VERIFY or st.status == NEED_VERIFY:
        return "verify", "处理验证"
    if st.spec.platform in ALL_NETDISK_SET and st.status == FAILED:
        msg_raw = st.message or ""
        msg = msg_raw.lower()
        if any(k in msg_raw for k in ("工坊接管", "未开放免登录", "验证", "免费普通通道", "浏览器")) or "captcha" in msg:
            return "sniff_takeover", "网页嗅探"
        if "提取码" in msg_raw or "pwd" in msg or "密码" in msg_raw:
            return "code", "填提取码"
        if "登录" in msg_raw or "cookie" in msg or "bduss" in msg or "stoken" in msg:
            return "login", "检查登录"
        return "retry", "重试"
    if st.status in (QUEUED, PAUSED) and paused_platforms and st.spec.platform in paused_platforms:
        return "resume_platform", "恢复平台"
    if st.status == FAILED:
        if is_expired_cdn_signature_task(st):
            return "rebind_url", "刷新续传"
        if st.spec.url.startswith(("http://", "https://")) and any(k in (st.message or "") for k in ("验证", "浏览器", "不支持")):
            return "sniff_takeover", "网页嗅探"
        return "retry", "重试"
    if st.status == DONE:
        return "folder", "打开目录"
    if st.status == PAUSED:
        return "resume", "继续"
    if st.status in (RUNNING, QUEUED):
        return "pause", "暂停"
    return "retry", "重试"


def _channel_badge_text(st: TaskState) -> str:
    """Short acceleration/channel tag rendered on active/completed cards."""
    opts = getattr(st.spec, "options", None)
    media = getattr(opts, "media", None) if opts is not None else None
    if isinstance(media, dict) and isinstance(media.get("browser_takeover"), dict):
        hdrs = media["browser_takeover"].get("headers") or {}
        return "会话接管" if hdrs.get("Cookie") else "网页接管"
    plat = str(getattr(st.spec, "platform", "") or "")
    if plat in ("lanzou", "ctfile"):
        return "免登直下"
    if plat == "baidu":
        return "滚动下载"
    if plat == "pan123":
        return "分段下载"
    if is_expired_cdn_signature_task(st) or int(getattr(st, "_rebind_part_bytes", 0) or 0) > 0:
        return "分片续传"
    return ""


class SpeedSparkline(QWidget):
    """Compact 48-sample real-time total download speed sparkline with soft gradient fill & live breathing dot."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._samples: list[float] = [0.0] * 32
        self._peak_bps: float = 0.0
        self._pulse_phase: float = 0.0
        self.setFixedSize(98, 26)
        self.setToolTip("下载速度")

    def set_pulse_phase(self, phase: float) -> None:
        self._pulse_phase = float(phase) % 1.0
        if self._samples and self._samples[-1] > 0:
            self.update()

    def push_speed(self, bps: float) -> None:
        v = max(0.0, float(bps or 0.0))
        self._samples.append(v)
        if len(self._samples) > 48:
            self._samples = self._samples[-48:]
        self._peak_bps = max(self._samples)
        self.setToolTip(f"当前 {fmt_bytes(v)}/s · 峰值 {fmt_bytes(self._peak_bps)}/s")
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(2.0, 4.0, -3.0, -3.0)
        p.setBrush(QColor(studio_theme.token("card2")))
        p.setPen(QPen(QColor(studio_theme.token("border")), 1.0))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 7.0, 7.0)
        peak = max(1024.0, max(self._samples))
        n = len(self._samples)
        if n < 2:
            p.end()
            return
        step = r.width() / float(n - 1)
        pts = [QPointF(r.left() + i * step, r.bottom() - (val / peak) * r.height()) for i, val in enumerate(self._samples)]
        line = QPainterPath(pts[0])
        area = QPainterPath()
        area.moveTo(pts[0].x(), r.bottom())
        area.lineTo(pts[0])
        for i in range(1, n):
            p0, p1 = pts[i - 1], pts[i]
            mx = (p0.x() + p1.x()) * 0.5
            line.cubicTo(QPointF(mx, p0.y()), QPointF(mx, p1.y()), p1)
            area.cubicTo(QPointF(mx, p0.y()), QPointF(mx, p1.y()), p1)
        last_pt = pts[-1]
        area.lineTo(last_pt.x(), r.bottom())
        area.closeSubpath()

        # Subtle horizontal mid guide
        guide = QColor(studio_theme.token("border"))
        guide.setAlpha(110)
        p.setPen(QPen(guide, 0.8, Qt.DashLine))
        p.drawLine(QPointF(r.left(), r.center().y()), QPointF(r.right(), r.center().y()))

        acc = QColor(studio_theme.token("accent"))
        grad = QLinearGradient(0.0, r.top(), 0.0, r.bottom())
        c_top = QColor(acc)
        c_top.setAlpha(105)
        c_bot = QColor(acc)
        c_bot.setAlpha(6)
        grad.setColorAt(0.0, c_top)
        grad.setColorAt(1.0, c_bot)
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawPath(area)

        p.setPen(QPen(acc, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawPath(line)

        if self._samples[-1] > 0:
            import math as _math
            pulse = 0.5 + 0.5 * _math.sin(self._pulse_phase * _math.tau)
            glow = QColor(acc)
            glow.setAlpha(int(round(48 + 46 * pulse)))
            p.setBrush(glow)
            p.setPen(Qt.NoPen)
            p.drawEllipse(last_pt, 4.6 + 2.2 * pulse, 4.6 + 2.2 * pulse)
            p.setBrush(acc)
            p.setPen(QPen(QColor(studio_theme.token("card")), 1.2))
            p.drawEllipse(last_pt, 2.8, 2.8)
        p.end()


class StudioTransferModel(QAbstractListModel):
    """Virtual filtered model over live Scheduler tasks for 60fps large-queue scrolling."""

    def __init__(self, host_obj, parent=None):
        super().__init__(parent)
        self._host = host_obj
        self._filter = "all"
        self._search = ""
        self._rows: list[TaskState] = []
        self._row_sigs: dict[str, tuple] = {}

    @staticmethod
    def _task_sig(st: TaskState) -> tuple:
        return (
            st.status,
            int(getattr(st, "ok", 0) or 0),
            int(getattr(st, "fail", 0) or 0),
            int(getattr(st, "skip", 0) or 0),
            int(getattr(st, "total", 0) or 0),
            str(getattr(st, "message", "") or ""),
            str(getattr(st, "cur_name", "") or ""),
            int(getattr(st, "cur_done", 0) or 0),
            int(getattr(st, "cur_total", 0) or 0),
            round(float(getattr(st, "speed", 0.0) or 0.0), 1),
            str(getattr(st, "login_problem", "") or ""),
            str(getattr(st, "folder", "") or ""),
            int(getattr(st, "order", 0) or 0),
        )

    def set_filter(self, key: str) -> None:
        self._filter = key
        self.rebuild()

    def set_search(self, text: str) -> None:
        self._search = (text or "").strip().lower()
        self.rebuild()

    def _emit_changed_rows(self, prev_sigs: dict[str, tuple], new_sigs: dict[str, tuple]) -> None:
        run_start: int | None = None
        for row_idx, st in enumerate(self._rows):
            tid = st.id
            if prev_sigs.get(tid) != new_sigs.get(tid):
                if run_start is None:
                    run_start = row_idx
            elif run_start is not None:
                self.dataChanged.emit(self.index(run_start, 0), self.index(row_idx - 1, 0))
                run_start = None
        if run_start is not None and self._rows:
            self.dataChanged.emit(self.index(run_start, 0), self.index(len(self._rows) - 1, 0))

    def rebuild(self) -> bool:
        """Incrementally sync task rows; returns True only when a full model reset occurred."""
        tasks = list(self._host.sched.tasks.values())
        out: list[TaskState] = []
        for st in tasks:
            if not self._matches_filter(st):
                continue
            if self._search and not self._matches_search(st):
                continue
            out.append(st)

        # Prioritize actionable failures / attention items first, then active running, then queued (by order), then done
        def _rank(s: TaskState) -> tuple[int, float, float]:
            ord_v = float(getattr(s, "order", 0) or 0)
            if s.status in ACTION_STATUSES or s.login_problem in (NEED_LOGIN, NEED_VERIFY):
                return (0, -float(getattr(s, "ended", 0) or 0), ord_v)
            if s.status == RUNNING:
                return (1, ord_v, -float(getattr(s, "started", 0) or 0))
            if s.status in (QUEUED, PAUSED):
                created_v = float(getattr(s, "created", 0) or 0)
                return (2, ord_v, created_v)
            return (3, -float(getattr(s, "ended", 0) or 0), ord_v)

        out.sort(key=_rank)
        old_ids = [t.id for t in self._rows]
        new_ids = [t.id for t in out]
        new_sigs = {t.id: self._task_sig(t) for t in out}
        prev_sigs = self._row_sigs

        # Fast path 1: identical ID order -> surgical dataChanged only on changed rows
        if old_ids == new_ids:
            self._rows = out
            self._row_sigs = new_sigs
            if old_ids:
                self._emit_changed_rows(prev_sigs, new_sigs)
            return False

        # Fast path 2: same ID set reordered -> layoutChanged preserving persistent selections
        if len(old_ids) == len(new_ids) and set(old_ids) == set(new_ids) and old_ids:
            new_pos = {tid: i for i, tid in enumerate(new_ids)}
            self.layoutAboutToBeChanged.emit()
            old_persistent = self.persistentIndexList()
            for idx in old_persistent:
                if idx.isValid() and 0 <= idx.row() < len(old_ids):
                    tid = old_ids[idx.row()]
                    target_r = new_pos.get(tid)
                    if target_r is not None:
                        self.changePersistentIndex(idx, self.index(target_r, idx.column()))
            self._rows = out
            self._row_sigs = new_sigs
            self.layoutChanged.emit()
            self._emit_changed_rows(prev_sigs, new_sigs)
            return False

        # Fast path 3: pure insert/remove preserving relative order of surviving rows
        if old_ids and new_ids:
            old_set = set(old_ids)
            new_set = set(new_ids)
            if [tid for tid in old_ids if tid in new_set] == [tid for tid in new_ids if tid in old_set]:
                rem_runs: list[tuple[int, int]] = []
                i = 0
                while i < len(old_ids):
                    if old_ids[i] not in new_set:
                        j = i
                        while j + 1 < len(old_ids) and old_ids[j + 1] not in new_set:
                            j += 1
                        rem_runs.append((i, j))
                        i = j + 1
                    else:
                        i += 1
                ins_runs: list[tuple[int, int]] = []
                i = 0
                while i < len(new_ids):
                    if new_ids[i] not in old_set:
                        j = i
                        while j + 1 < len(new_ids) and new_ids[j + 1] not in old_set:
                            j += 1
                        ins_runs.append((i, j))
                        i = j + 1
                    else:
                        i += 1
                if len(rem_runs) + len(ins_runs) <= 16:
                    for first, last in reversed(rem_runs):
                        self.beginRemoveRows(QModelIndex(), first, last)
                        del self._rows[first : last + 1]
                        self.endRemoveRows()
                    for first, last in ins_runs:
                        self.beginInsertRows(QModelIndex(), first, last)
                        self._rows[first:first] = out[first : last + 1]
                        self.endInsertRows()
                    self._rows = out
                    self._row_sigs = new_sigs
                    self._emit_changed_rows(prev_sigs, new_sigs)
                    return False

        self.beginResetModel()
        self._rows = out
        self._row_sigs = new_sigs
        self.endResetModel()
        return True

    def _matches_filter(self, st: TaskState) -> bool:
        f = self._filter
        if f == "all":
            return True
        if f == "attention":
            return st.status in ACTION_STATUSES or st.login_problem in (NEED_LOGIN, NEED_VERIFY)
        if f == "running":
            return st.status == RUNNING
        if f == "queued":
            return st.status in (QUEUED, PAUSED)
        if f == "done":
            return st.status in (DONE, CANCELED)
        return True

    def _matches_search(self, st: TaskState) -> bool:
        q = self._search
        p = st.spec.platform
        named = PF.info(p).named if PF.is_known(p) else ""
        hay = (
            st.spec.url,
            getattr(st, "cur_name", "") or "",
            getattr(st, "folder", "") or "",
            p,
            platform_text(st),
            named,
            status_label(st),
            st.message or "",
        )
        return any(q in str(v).lower() for v in hay if v)

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def task_at(self, row: int) -> TaskState | None:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        st = self.task_at(index.row())
        if st is None:
            return None
        if role == Qt.UserRole:
            return st
        if role == Qt.DisplayRole:
            return st.cur_name or st.spec.url
        return None


class StudioTaskDelegate(QStyledItemDelegate):
    """Paints a modern card row with multi-select checkbox, platform badge, progress track, CTA, inspector & delete."""

    action_triggered = Signal(object, str)  # TaskState, action_key
    folder_triggered = Signal(object)       # TaskState
    inspect_triggered = Signal(object)      # TaskState
    remove_triggered = Signal(object)       # TaskState
    toggle_select_triggered = Signal(object)  # QModelIndex

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hover_row = -1
        self._hover_zone = ""
        self._multi_select = False
        self._shimmer_phase = 0.0
        self._progress_tracker = AnimatedProgressTracker(0.24)

    def set_shimmer_phase(self, phase: float) -> None:
        self._shimmer_phase = float(phase) % 1.0

    def set_multi_select(self, on: bool) -> None:
        self._multi_select = bool(on)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        return QSize(max(400, option.rect.width()), studio_theme.metric("task_row_h"))

    @staticmethod
    def _has_folder_btn(st: TaskState) -> bool:
        return st.status in (DONE, FAILED, CANCELED, PAUSED) and bool(
            getattr(st, "folder", "") or getattr(st.spec, "out_dir", "")
        )

    def _check_rect(self, card: QRectF) -> QRectF:
        return QRectF(card.left() + 12, card.center().y() - 9, 18, 18)

    def _folder_rect(self, card: QRectF) -> QRectF:
        return QRectF(card.right() - 220, card.center().y() - 14, 28, 28)

    def _cta_rect(self, card: QRectF) -> QRectF:
        return QRectF(card.right() - 186, card.center().y() - 14, 92, 28)

    def _log_rect(self, card: QRectF) -> QRectF:
        return QRectF(card.right() - 88, card.center().y() - 14, 44, 28)

    def _del_rect(self, card: QRectF) -> QRectF:
        return QRectF(card.right() - 38, card.center().y() - 14, 28, 28)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        st: TaskState | None = index.data(Qt.UserRole)
        if st is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        card = QRectF(option.rect).adjusted(6, 4, -6, -4)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        bg_hex = studio_theme.token("sel" if selected else ("hover" if hovered else "card"))
        bg = QColor(bg_hex)
        border = QColor(studio_theme.token("accent" if selected else ("border_strong" if hovered else "border")))
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.3 if selected else 1.0))
        painter.drawRoundedRect(card, 12.0, 12.0)

        # Subtle Linear top specular edge on dark surfaces
        if studio_theme.is_dark:
            hi = QColor(255, 255, 255, 22 if hovered else 13)
            painter.setPen(QPen(hi, 1.0))
            painter.drawLine(QPointF(card.left() + 12.0, card.top() + 0.8), QPointF(card.right() - 12.0, card.top() + 0.8))

        # Left semantic status bar (3px Linear accent stripe)
        st_role_bar = _STATUS_ROLE_MAP.get(st.status, "muted")
        if st.login_problem in (NEED_LOGIN, NEED_VERIFY):
            st_role_bar = "err" if st.login_problem == NEED_LOGIN else "warn"
        bar_col = QColor(studio_theme.token({"ok": "ok", "warn": "warn", "err": "err", "accent": "accent"}.get(st_role_bar, "border_strong")))
        if st_role_bar == "muted":
            bar_col.setAlpha(130)
        painter.setPen(Qt.NoPen)
        painter.setBrush(bar_col)
        painter.drawRoundedRect(QRectF(card.left() + 2.5, card.top() + 13.0, 3.0, max(18.0, card.height() - 26.0)), 1.5, 1.5)

        # Left Multi-Select Checkbox
        chk_r = self._check_rect(card)
        paint_checkbox_indicator(painter, chk_r, checked=selected, hovered=hovered)

        # Platform Avatar
        plat = st.spec.platform
        p_hex = platform_accent(plat, studio_theme.name)
        av = QRectF(chk_r.right() + 10, card.center().y() - 18, 36, 36)
        av_fill = QColor(p_hex)
        av_fill.setAlpha(34)
        av_edge = QColor(p_hex)
        av_edge.setAlpha(95)
        painter.setBrush(av_fill)
        painter.setPen(QPen(av_edge, 1.0))
        painter.drawRoundedRect(av, 10.0, 10.0)
        f_av = QFont(option.font)
        f_av.setPointSizeF(9.0)
        f_av.setWeight(QFont.Weight.DemiBold)
        painter.setFont(f_av)
        av_blended_bg = _alpha_blend_hex(p_hex, 34, bg_hex)
        painter.setPen(QColor(_wcag_fg(p_hex, av_blended_bg)))
        short = PF.short(plat) if PF.is_known(plat) else plat[:2].upper()
        painter.drawText(av, Qt.AlignCenter, short[:2])

        # File-type micro icon badge anchored at bottom-right corner of platform avatar
        kind_s = str(getattr(st.spec, "kind", "") or "").lower()
        kind_ico_name = (
            "music" if "music" in kind_s or "audio" in kind_s else
            ("book" if "book" in kind_s or "doc" in kind_s else
             ("magnet" if "magnet" in kind_s or plat == "bt" else
              ("play" if "video" in kind_s else "download")))
        )
        kind_badge = QRectF(av.right() - 12.0, av.bottom() - 12.0, 14.0, 14.0)
        painter.setBrush(QColor(studio_theme.token("card")))
        painter.setPen(QPen(QColor(studio_theme.token("border_strong")), 1.0))
        painter.drawEllipse(kind_badge)
        k_pix = studio_theme.pixmap(kind_ico_name, "accent" if st.status == RUNNING else "muted", 9)
        if not k_pix.isNull():
            painter.drawPixmap(
                int(round(kind_badge.center().x() - 4.5)),
                int(round(kind_badge.center().y() - 4.5)),
                9,
                9,
                k_pix,
            )

        # Center text block
        has_folder = self._has_folder_btn(st)
        text_left = av.right() + 12
        text_right = (self._folder_rect(card).left() - 10) if has_folder else (self._cta_rect(card).left() - 12)
        avail_w = max(80.0, text_right - text_left)

        # Status badge inline (compute width using badge font first so title/pill never clip)
        mdl_host = getattr(index.model(), "_host", None)
        sched = getattr(mdl_host, "sched", None)
        paused_map = sched.paused_platforms() if sched is not None else {}
        is_plat_paused = st.status in (QUEUED, PAUSED) and st.spec.platform in paused_map
        badge_txt = status_label(st)
        if is_plat_paused:
            badge_txt = "平台已暂停"
        elif st.status == RUNNING:
            if getattr(st, "speed", 0) > 0:
                badge_txt = f"↓ {fmt_bytes(st.speed)}/s"
            else:
                msg_now = st.message or ""
                if "转存" in msg_now:
                    badge_txt = "转存与取链"
                elif "清理" in msg_now:
                    badge_txt = "清理临时目录"
                elif "解析" in msg_now or "列表" in msg_now or not getattr(st, "cur_total", 0):
                    badge_txt = "解析分享中"
                else:
                    badge_txt = "准备传输"
        role = _STATUS_ROLE_MAP.get(st.status, "muted")
        if is_plat_paused:
            role = "warn"
        if st.login_problem in (NEED_LOGIN, NEED_VERIFY):
            role = "err" if st.login_problem == NEED_LOGIN else "warn"
        bg_pill_hex = studio_theme.token({"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg"}.get(role, "card2"))
        raw_fg_hex = studio_theme.token({"ok": "ok", "warn": "warn", "err": "err", "accent": "accent"}.get(role, "muted"))
        fg = QColor(_wcag_fg(raw_fg_hex, bg_pill_hex))
        bg_pill = QColor(bg_pill_hex)
        f_b = mono_font(8.3, bold=True) if (st.status == RUNNING and getattr(st, "speed", 0) > 0) else QFont(option.font)
        if not (st.status == RUNNING and getattr(st, "speed", 0) > 0):
            f_b.setPointSizeF(8.5)
            f_b.setWeight(QFont.Weight.DemiBold)
        badge_w = min(176.0, max(52.0, float(QFontMetrics(f_b).horizontalAdvance(badge_txt) + 20)))

        title = _human_task_title(st)
        f_title = QFont(option.font)
        f_title.setPointSizeF(10.0)
        f_title.setWeight(QFont.Weight.DemiBold)
        painter.setFont(f_title)
        painter.setPen(QColor(_wcag_fg(studio_theme.token("text"), bg_hex)))
        fm_title = QFontMetrics(f_title)
        title_max_w = max(60.0, avail_w - badge_w - 14.0)
        elided_title = fm_title.elidedText(str(title), Qt.ElideRight, int(title_max_w))
        painter.drawText(QRectF(text_left, card.top() + 10, title_max_w, 20), Qt.AlignVCenter | Qt.AlignLeft, elided_title)

        badge_r = QRectF(text_right - badge_w, card.top() + 10, badge_w, 20)
        painter.setBrush(bg_pill)
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(badge_r, 10.0, 10.0)
        painter.setFont(f_b)
        painter.setPen(fg)
        painter.drawText(badge_r, Qt.AlignCenter, badge_txt)

        # Second line: dedicated tinted channel tag pill + crisp metadata
        cur_done = float(getattr(st, "cur_done", 0) or 0)
        cur_tot = float(getattr(st, "cur_total", 0) or 0)
        tot_ok = float(getattr(st, "ok", 0) or 0)
        tot_n = float(getattr(st, "total", 0) or 0)
        if st.status == DONE:
            raw_pct = 100.0
        elif cur_tot > 0:
            raw_pct = max(0.0, min(100.0, 100.0 * cur_done / cur_tot))
        elif tot_n > 0:
            raw_pct = max(0.0, min(100.0, 100.0 * tot_ok / tot_n))
        else:
            raw_pct = max(0.0, min(100.0, float(getattr(st, "pct", 0.0) or 0.0)))
        pct = self._progress_tracker.value_for(
            str(getattr(st, "id", "") or id(st)),
            raw_pct,
            animate=(st.status == RUNNING and motion_enabled(self.parent() if isinstance(self.parent(), QWidget) else None)),
        )

        meta_x = text_left
        meta_y = card.top() + 34
        ch_tag = _channel_badge_text(st)
        if ch_tag:
            f_ch = QFont(option.font)
            f_ch.setPointSizeF(7.8)
            f_ch.setWeight(QFont.Weight.DemiBold)
            ch_w = min(132.0, float(QFontMetrics(f_ch).horizontalAdvance(ch_tag) + 14))
            ch_r = QRectF(meta_x, meta_y + 1, ch_w, 16.0)
            painter.setBrush(QColor(studio_theme.token("accent_bg")))
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(ch_r, 6.0, 6.0)
            painter.setFont(f_ch)
            painter.setPen(QColor(studio_theme.token("accent")))
            painter.drawText(ch_r, Qt.AlignCenter, ch_tag)
            meta_x = ch_r.right() + 8.0

        base_meta = st.message or f"{platform_text(st)} · 完成 {st.ok} 个文件"
        if is_plat_paused:
            base_meta = f"{platform_text(st)} 当前全局暂停 · 点击右侧「恢复平台」开始下载"
        pct_txt = f"{int(pct)}%" if (st.status == RUNNING or pct > 0) else ""
        pct_w = 0.0
        if pct_txt:
            f_pct = mono_font(8.2, bold=True)
            pct_w = float(QFontMetrics(f_pct).horizontalAdvance(pct_txt) + 6)
            painter.setFont(f_pct)
            painter.setPen(QColor(studio_theme.token("muted")))
            painter.drawText(QRectF(text_right - pct_w, meta_y, pct_w, 18), Qt.AlignVCenter | Qt.AlignRight, pct_txt)

        painter.setFont(option.font)
        painter.setPen(QColor(studio_theme.token("muted")))
        meta_r = QRectF(meta_x, meta_y, max(40.0, text_right - meta_x - pct_w - 6.0), 18)
        painter.drawText(meta_r, Qt.AlignVCenter | Qt.AlignLeft,
                         QFontMetrics(option.font).elidedText(str(base_meta), Qt.ElideRight, int(meta_r.width())))

        # Full-width sleek bottom progress rail across card base
        track = QRectF(card.left() + 14.0, card.bottom() - 8.5, max(60.0, card.width() - 28.0), 3.6)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(studio_theme.token("track")))
        painter.drawRoundedRect(track, 1.8, 1.8)
        if pct > 0:
            fill_w = max(5.0, track.width() * pct / 100.0)
            fill_r = QRectF(track.left(), track.top(), fill_w, track.height())
            base_bar = fg if st.status in (DONE, FAILED, NEED_LOGIN, NEED_VERIFY) else QColor(studio_theme.token("accent"))
            painter.setBrush(base_bar)
            painter.drawRoundedRect(fill_r, 1.8, 1.8)
            if st.status == RUNNING and fill_w > 24.0:
                sx = fill_r.left() + self._shimmer_phase * (fill_w + 48.0) - 24.0
                sh_grad = QLinearGradient(sx - 24.0, 0.0, sx + 24.0, 0.0)
                sh_grad.setColorAt(0.0, QColor(255, 255, 255, 0))
                sh_grad.setColorAt(0.5, QColor(255, 255, 255, 130))
                sh_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.save()
                clip_p = QPainterPath()
                clip_p.addRoundedRect(fill_r, 1.8, 1.8)
                painter.setClipPath(clip_p)
                painter.setBrush(sh_grad)
                painter.drawRect(fill_r)
                painter.restore()

        # Right Action Buttons: borderless hover-revealed subtle actions; only recovery CTAs visibly framed
        zone = self._hover_zone if (hovered and self._hover_row == index.row()) else ""
        show_subtle = hovered or selected

        if has_folder and show_subtle:
            f_r = self._folder_rect(card)
            painter.save()
            f_hov = zone == "folder"
            if f_hov:
                painter.setBrush(QColor(studio_theme.token("hover")))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(f_r, 8.0, 8.0)
            f_pix = studio_theme.pixmap("folder", "accent" if f_hov else "muted", 14)
            if not f_pix.isNull():
                painter.drawPixmap(int(round(f_r.center().x() - 7)), int(round(f_r.center().y() - 7)), 14, 14, f_pix)
            painter.restore()

        act_key, act_lbl = _primary_action_info(st, paused_map)
        cta = self._cta_rect(card)
        is_primary = act_key in ("login", "verify", "code", "resume_platform", "sniff_takeover", "rebind_url")
        is_framed_recovery = is_primary or act_key == "retry"
        cta_hov = zone == "cta"
        f_btn = QFont(option.font)
        f_btn.setPointSizeF(8.9)
        f_btn.setWeight(QFont.Weight.DemiBold if is_framed_recovery else QFont.Weight.Medium)
        painter.setFont(f_btn)
        if is_primary:
            cta_bg = studio_theme.token("accent_hover" if cta_hov else "accent")
            painter.setBrush(QColor(cta_bg))
            painter.setPen(QPen(QColor(studio_theme.token("accent")), 1.0))
            painter.drawRoundedRect(cta, 8.0, 8.0)
            painter.setPen(QColor(_wcag_fg(studio_theme.token("accent_fg"), cta_bg)))
            painter.drawText(cta, Qt.AlignCenter, act_lbl)
        elif is_framed_recovery:
            cta_bg = studio_theme.token("hover" if cta_hov else "card2")
            cta_edge = studio_theme.token("accent" if cta_hov else "border_strong")
            painter.setBrush(QColor(cta_bg))
            painter.setPen(QPen(QColor(cta_edge), 1.0))
            painter.drawRoundedRect(cta, 8.0, 8.0)
            painter.setPen(QColor(_wcag_fg(studio_theme.token("text"), cta_bg)))
            painter.drawText(cta, Qt.AlignCenter, act_lbl)
        else:
            if cta_hov:
                sub_bg = studio_theme.token("hover")
                painter.setBrush(QColor(sub_bg))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(cta, 8.0, 8.0)
            elif show_subtle:
                sub_bg = studio_theme.token("card2")
                painter.setBrush(QColor(sub_bg))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(cta, 8.0, 8.0)
            else:
                sub_bg = bg_hex
            painter.setPen(QColor(_wcag_fg(studio_theme.token("accent" if cta_hov else ("text" if show_subtle else "muted")), sub_bg)))
            painter.drawText(cta, Qt.AlignCenter, act_lbl)

        if show_subtle:
            painter.save()
            log_r = self._log_rect(card)
            log_hov = zone == "log"
            if log_hov:
                painter.setBrush(QColor(studio_theme.token("hover")))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(log_r, 8.0, 8.0)
            painter.setPen(QColor(studio_theme.token("accent" if log_hov else "muted")))
            painter.drawText(log_r, Qt.AlignCenter, "详情")

            del_r = self._del_rect(card)
            del_hov = zone == "del"
            if del_hov:
                painter.setBrush(QColor(studio_theme.token("err_bg")))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(del_r, 7.0, 7.0)
            cx, cy = del_r.center().x(), del_r.center().y()
            d = max(3.5, min(del_r.width(), del_r.height()) * 0.19)
            painter.setPen(QPen(QColor(studio_theme.token("err" if del_hov else "muted")), 1.6, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(int(round(cx - d)), int(round(cy - d)), int(round(cx + d)), int(round(cy + d)))
            painter.drawLine(int(round(cx + d)), int(round(cy - d)), int(round(cx - d)), int(round(cy + d)))
            painter.restore()

        painter.restore()

    def editorEvent(self, event, model, option: QStyleOptionViewItem, index: QModelIndex) -> bool:  # noqa: N802
        ev_type = event.type()
        st = index.data(Qt.UserRole)
        if ev_type == QEvent.Type.MouseMove:
            card = QRectF(option.rect).adjusted(6, 4, -6, -4)
            pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
            zone = ""
            if st is not None and self._has_folder_btn(st) and self._folder_rect(card).contains(pos):
                zone = "folder"
            elif self._cta_rect(card).contains(pos):
                zone = "cta"
            elif self._log_rect(card).contains(pos):
                zone = "log"
            elif self._del_rect(card).contains(pos):
                zone = "del"
            row = index.row()
            if row != self._hover_row or zone != self._hover_zone:
                self._hover_row = row
                self._hover_zone = zone
                if hasattr(option, "widget") and isinstance(option.widget, QAbstractItemView):
                    option.widget.viewport().update(option.rect)
            return False
        if ev_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease) and event.button() == Qt.LeftButton:
            if st is None:
                return False
            card = QRectF(option.rect).adjusted(6, 4, -6, -4)
            pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
            chk_hit = self._check_rect(card).adjusted(-6.0, -10.0, 6.0, 10.0)
            has_folder = self._has_folder_btn(st)
            in_action = (
                (has_folder and self._folder_rect(card).contains(pos))
                or self._cta_rect(card).contains(pos)
                or self._log_rect(card).contains(pos)
                or self._del_rect(card).contains(pos)
            )
            if chk_hit.contains(pos) or (self._multi_select and not in_action):
                if ev_type == QEvent.Type.MouseButtonPress:
                    self.toggle_select_triggered.emit(index)
                return True
            if ev_type == QEvent.Type.MouseButtonRelease:
                if has_folder and self._folder_rect(card).contains(pos):
                    self.folder_triggered.emit(st)
                    return True
                if self._cta_rect(card).contains(pos):
                    paused_map = model._host.sched.paused_platforms() if hasattr(model, "_host") else {}
                    key, _lbl = _primary_action_info(st, paused_map)
                    self.action_triggered.emit(st, key)
                    return True
                if self._log_rect(card).contains(pos):
                    self.inspect_triggered.emit(st)
                    return True
                if self._del_rect(card).contains(pos):
                    self.remove_triggered.emit(st)
                    return True
        return super().editorEvent(event, model, option, index)
