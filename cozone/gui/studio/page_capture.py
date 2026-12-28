"""Capture Studio page: full-width 2-column Bento workbench uniting capture, pre-flight, live queue, and recent dock."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib
import inspect
import ipaddress
import os
import re
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from PySide6.QtCore import QObject, QSettings, SIGNAL, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFontMetrics, QGuiApplication, QImage, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core import platforms as PF
from ...core.bt_policy import bt_enabled
from ...core.path_preview import describe_path
from ...core.platform_groups import (
    ALL_NETDISK_SET,
    ANONYMOUS_DIRECT_NETDISK_KEYS,
    CORE_LOGIN_NETDISK_KEYS,
    LOGIN_FREE_PLATFORMS,
    LOGIN_PROMPT_NETDISK_KEYS,
)
from ...core.scheduler import CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, QUEUED, RUNNING
from ...core import settings as _settings
from ...core.netdisk_pwd import pwd_from_query, text_pwd
from ...core.settings import QUALITY_HEIGHTS, quality_label
from ...core.task_display import label as status_label
from .motion import CollapsibleSection, FadeSlideStack, ShimmerSkeleton
from .qt_utils import fmt_bytes, is_qt_valid
from .theme import mono_font, studio_theme
from .transfers_model import _human_task_title
from .widgets import FlowLayout, PillSegment, StatusBadge, StudioCard, _bind_theme_changed

_STATUS_ROLE_MAP: dict[str, str] = {
    DONE: "ok",
    RUNNING: "accent",
    QUEUED: "muted",
    PAUSED: "warn",
    FAILED: "err",
    NEED_LOGIN: "err",
    NEED_VERIFY: "warn",
    CANCELED: "muted",
}

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "IMAGE_EXTENSIONS": ("...core.qr_decode", "IMAGE_EXTENSIONS"),
    "decode_qr_image": ("...core.qr_decode", "decode_qr_image"),
    "extract_qr_payloads_from_files": ("...core.qr_decode", "extract_qr_payloads_from_files"),
    "is_image_file": ("...core.qr_decode", "is_image_file"),
}

_LAZY_CAPTURE_ATTRS: frozenset[str] = frozenset({
    "bulk_w",
    "_bulk_w",
    "tor_w",
    "_tor_w",
    "_bt_desc_lbl",
    "_pick_tor_btn",
})


def _resolve_lazy_export(name: str) -> Any:
    g = globals()
    if name in g and g[name] is not None:
        return g[name]
    spec = _LAZY_EXPORTS.get(name)
    if spec is not None:
        mod_name, attr_name = spec
        mod = importlib.import_module(mod_name, __package__)
        return getattr(mod, attr_name) if attr_name else mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __getattr__(name: str) -> Any:
    return _resolve_lazy_export(name)


_QUEUE_STATUS_ORDER = {
    RUNNING: 0,
    QUEUED: 1,
    PAUSED: 2,
    NEED_LOGIN: 3,
    NEED_VERIFY: 4,
    FAILED: 5,
    DONE: 6,
    CANCELED: 7,
}

_MAGNET_CODE_KEYS = frozenset({"bt", "github", "huggingface", "sites"})
_MAX_CLIPBOARD_WATCH_CHARS = 65_536

_NOISE_STOP = (
    r"(?:https?://|magnet:\?|ed2k://|thunder://|flashget://|qqdl://|"
    r"提取码|访问码|提取密码|访问密码|密码|口令|pwd\s*=|code\s*=)"
)
_NOISE_TAIL = rf"(?:(?!{_NOISE_STOP})[^\n\r，。！？,!])"
_NOISE_SPAN = rf"(?:(?!{_NOISE_STOP})[^\n\r])"
_SHARE_COPY_NOISE_RE = re.compile(
    rf"(?:"
    rf"(?:长按)?复制(?:这段|此段|本段|以上|上面|下面|此)?(?:话|内容|文字|条消息|消息|链接|口令)"
    rf"{_NOISE_SPAN}{{0,48}}?打开{_NOISE_TAIL}{{0,36}}"
    rf"(?:[，,\s]*(?:操作更方便哦?|即可查看|直接观看|点击链接即可保存)[！!。]?)?"
    rf"|(?:长按)?复制(?:这段|此段|本段|此)(?:话|内容|文字|条消息|消息|链接|口令){_NOISE_TAIL}{{0,36}}"
    rf"|--+\s*来自{_NOISE_SPAN}{{1,40}}?(?:网盘|App|APP|分享){_NOISE_TAIL}{{0,20}}"
    rf"|打开(?:「[^」\n\r]{{1,20}}」|【[^】\n\r]{{1,20}}】|{_NOISE_TAIL}{{1,16}}?(?:App|APP|客户端))"
    rf"{_NOISE_TAIL}{{0,24}}?(?:即可查看|直接观看|搜索|操作更方便哦?){_NOISE_TAIL}{{0,16}}"
    rf"|点击链接即可保存[。！!？?]?"
    rf"|通过网盘分享的文件[：:]{_NOISE_TAIL}{{0,80}}"
    rf"|我用{_NOISE_TAIL}{{1,16}}?网盘分享了{_NOISE_TAIL}{{1,48}}"
    rf")",
    re.IGNORECASE,
)


def _has_share_copy_noise(raw_text: str) -> bool:
    return bool(_SHARE_COPY_NOISE_RE.search(str(raw_text or "")))


def _strip_share_copy_noise(raw_text: str) -> str:
    """Strip social/chat share copy boilerplate while preserving every URL and passcode."""
    text = str(raw_text or "")
    if not text.strip():
        return ""
    stripped = _SHARE_COPY_NOISE_RE.sub(" ", text)
    cleaned_lines: list[str] = []
    for ln in stripped.splitlines():
        compact = ln.strip(" \t\r，。！？,!；;")
        if compact:
            cleaned_lines.append(compact)
    return "\n".join(cleaned_lines)


def extract_smart_paste_links(raw_text: str) -> list[tuple[str, str]]:
    """Strip chat/social copy noise and pair each extracted URL with its share passcode."""
    raw = str(raw_text or "")
    if not raw.strip():
        return []
    cleaned = _strip_share_copy_noise(raw)
    if not cleaned.strip():
        return []

    from ...core.share_extract import deobfuscate_share_text, extract_share_records

    norm = deobfuscate_share_text(cleaned)
    records = extract_share_records(cleaned)
    if not records:
        return []

    ranges: list[tuple[int, int]] = [
        rec.text_range if rec.text_range is not None else (0, 0) for rec in records
    ]
    dedup_index: dict[str, int] = {}
    out: list[tuple[str, str]] = []
    consumed_gaps: set[int] = set()

    for idx, rec in enumerate(records):
        url = str(rec.url or "").strip()
        if not url:
            continue
        s_i, e_i = ranges[idx]
        has_next = idx + 1 < len(ranges) and ranges[idx + 1][0] >= e_i
        next_s = ranges[idx + 1][0] if has_next else len(norm)
        prev_e = ranges[idx - 1][1] if idx > 0 and ranges[idx - 1][1] <= s_i else 0

        pwd = pwd_from_query(url) or pwd_from_query(rec.raw_url)
        if not pwd and e_i <= next_s:
            tail = norm[e_i:next_s]
            if has_next and "\n" in tail:
                # Keep text on the next URL's own line reserved for that next URL
                tail = tail.rsplit("\n", 1)[0]
            tail_lines = tail.splitlines()
            scoped_tail = "\n".join(tail_lines[:3]) if tail_lines else tail
            tail_pwd = text_pwd(scoped_tail)
            if tail_pwd:
                pwd = tail_pwd
                consumed_gaps.add(idx)

        if not pwd and prev_e <= s_i:
            pre = norm[prev_e:s_i]
            if idx > 0 and (idx - 1) in consumed_gaps:
                pre = pre.rsplit("\n", 1)[-1] if "\n" in pre else ""
            else:
                pre_lines = pre.splitlines()
                pre = "\n".join(pre_lines[-2:]) if pre_lines else pre
            pre_pwd = text_pwd(pre)
            if pre_pwd:
                pwd = pre_pwd

        if not pwd and len(records) == 1 and rec.access_code:
            pwd = str(rec.access_code).strip()

        if url in dedup_index:
            prev_i = dedup_index[url]
            if pwd and not out[prev_i][1]:
                out[prev_i] = (url, pwd)
            continue
        dedup_index[url] = len(out)
        out.append((url, pwd))
    return out


def format_smart_paste_links(pairs: list[tuple[str, str]]) -> str:
    """Format extracted (url, passcode) pairs into clean paste lines."""
    lines: list[str] = []
    for url, pwd in pairs:
        u = str(url or "").strip()
        p = str(pwd or "").strip()
        if not u:
            continue
        if p and not pwd_from_query(u):
            lines.append(f"{u} 提取码: {p}")
        else:
            lines.append(u)
    return "\n".join(lines)


_MAGNET_XT_RE = re.compile(
    r"(?:^|[?&])xt=urn:(?:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})|btmh:([0-9a-fA-F]{8,}))(?=$|[&#])",
    re.I,
)
_BATCH_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.I)
_PWD_QUERY_KEYS = frozenset({"pwd", "pass", "passcode", "password", "code"})
_NON_CODE_PLATFORMS = frozenset({
    "bilibili",
    "youtube",
    "douyin",
    "tiktok",
    "x",
    "instagram",
    "weibo",
    "xiaohongshu",
    "github",
    "huggingface",
    "bt",
})
_BATCH_TRAILING_PUNCT = "。，！？；：、.,;\"'<>“”‘’"
_BATCH_CLOSER_MAP = {")": "(", "]": "[", "}": "{", "）": "（", "】": "【", "」": "「", "』": "『", "》": "《"}
_HASH_CODE_FRAG_RE = re.compile(r"^(?:pwd=)?[A-Za-z0-9]{4}$")


class ParsedBatchUrl(NamedTuple):
    """Deduplicated HTTP/HTTPS/magnet URL paired with an optional adjacent extraction code."""

    url: str
    access_code: str = ""

    @property
    def resolved_url(self) -> str:
        """Return URL with ``?pwd=<code>`` applied when an extraction code is paired."""
        if self.access_code and self.url.lower().startswith(("http://", "https://")):
            from ...core.input_analysis import apply_netdisk_code

            if not pwd_from_query(self.url):
                return apply_netdisk_code(self.url, self.access_code)
        return self.url

    def to_paste_line(self) -> str:
        """Format this entry as a clean single paste line."""
        if self.access_code and not pwd_from_query(self.url):
            return f"{self.url} 提取码: {self.access_code}"
        return self.url


@dataclass(frozen=True)
class BatchUrlPreview:
    """Crisp pre-enqueue summary of parsed mixed-prose batch URLs."""

    items: tuple[ParsedBatchUrl, ...]
    raw_count: int
    unique_count: int
    duplicate_count: int
    paired_code_count: int
    http_count: int
    magnet_count: int

    @property
    def badge_text(self) -> str:
        if self.unique_count <= 0:
            return ""
        parts = [f"待入队 {self.unique_count} 条"]
        if self.paired_code_count > 0:
            parts.append(f"{self.paired_code_count} 码")
        if self.duplicate_count > 0:
            parts.append(f"去重 {self.duplicate_count}")
        return " · ".join(parts)


def _clean_batch_url(raw_url: str) -> str:
    s = str(raw_url or "").strip()
    while s:
        ch = s[-1]
        if ch in _BATCH_TRAILING_PUNCT:
            s = s[:-1]
            continue
        opener = _BATCH_CLOSER_MAP.get(ch)
        if opener is not None and s.count(ch) > s.count(opener):
            s = s[:-1]
            continue
        break
    return s


def _is_valid_batch_url(url: str) -> bool:
    s = str(url or "").strip()
    if not s or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in s):
        return False
    low = s.lower()
    if low.startswith("magnet:?"):
        return bool(_MAGNET_XT_RE.search(s[7:]))
    if not low.startswith(("http://", "https://")):
        return False
    try:
        parsed = urlsplit(s)
        port = parsed.port
    except ValueError:
        return False
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False
    labels = ascii_host.split(".")
    if len(ascii_host) > 253 or len(labels) < 2:
        return False
    if any(not _BATCH_HOST_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return False
    if labels[-1].isdigit():
        return False
    return True


def _batch_url_dedup_key(url: str) -> str:
    s = str(url or "").strip()
    low = s.lower()
    if low.startswith("magnet:?"):
        m = _MAGNET_XT_RE.search(s[7:])
        if m:
            if m.group(1):
                return f"magnet:btih:{m.group(1).lower()}"
            if m.group(2):
                return f"magnet:btmh:{m.group(2).lower()}"
        return low
    try:
        parsed = urlsplit(s)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        port = parsed.port
        if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
            port = None
        if ":" in host and not host.startswith("["):
            host_fmt = f"[{host}]"
        else:
            host_fmt = host
        netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
        path = parsed.path.rstrip("/")
        q_pairs = sorted(
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in _PWD_QUERY_KEYS
        )
        frag = (parsed.fragment or "").strip()
        if _HASH_CODE_FRAG_RE.fullmatch(frag):
            frag = ""
        return urlunsplit((scheme, netloc, path, urlencode(q_pairs), frag))
    except ValueError:
        return low


def summarize_mixed_batch_urls(text: str) -> BatchUrlPreview:
    """Extract valid HTTP/HTTPS/magnet URLs from mixed multi-line prose, pair adjacent codes, and deduplicate."""
    raw = str(text or "")
    if not raw.strip():
        return BatchUrlPreview((), 0, 0, 0, 0, 0, 0)

    cleaned = _strip_share_copy_noise(raw)
    if not cleaned.strip():
        return BatchUrlPreview((), 0, 0, 0, 0, 0, 0)

    from ...core.share_extract import deobfuscate_share_text, extract_share_records

    norm = deobfuscate_share_text(cleaned)
    raw_records = extract_share_records(cleaned)
    if not raw_records:
        return BatchUrlPreview((), 0, 0, 0, 0, 0, 0)

    valid_records = []
    for rec in raw_records:
        # Exclude bare unlabeled 40-char hex strings (e.g. git SHAs in prose); keep explicit magnet:? and HTTP(S) URLs.
        if rec.restored_from == "infohash" and not str(rec.raw_url or "").lower().startswith("magnet:?"):
            continue
        url = _clean_batch_url(rec.url)
        if not _is_valid_batch_url(url):
            continue
        valid_records.append((rec, url))

    if not valid_records:
        return BatchUrlPreview((), 0, 0, 0, 0, 0, 0)

    ranges: list[tuple[int, int]] = [
        rec.text_range if rec.text_range is not None else (0, 0) for rec, _u in valid_records
    ]
    dedup_index: dict[str, int] = {}
    out: list[ParsedBatchUrl] = []
    consumed_gap_end: dict[int, int] = {}
    raw_count = 0
    duplicate_count = 0

    for idx, (rec, url) in enumerate(valid_records):
        raw_count += 1
        s_i, e_i = ranges[idx]
        has_next = idx + 1 < len(ranges) and ranges[idx + 1][0] >= e_i
        next_s = ranges[idx + 1][0] if has_next else len(norm)
        prev_e = ranges[idx - 1][1] if idx > 0 and ranges[idx - 1][1] <= s_i else 0

        is_magnet = url.lower().startswith("magnet:?")
        forbid_prose_code = is_magnet or (rec.platform in _NON_CODE_PLATFORMS)
        pwd = "" if is_magnet else (pwd_from_query(url) or pwd_from_query(rec.raw_url))

        if not pwd and not forbid_prose_code and e_i <= next_s:
            tail = norm[e_i:next_s]
            if has_next and "\n" in tail:
                tail = tail.rsplit("\n", 1)[0]
            tail_lines = tail.splitlines()
            scoped_tail = "\n".join(tail_lines[:3]) if tail_lines else tail
            tail_pwd = text_pwd(scoped_tail)
            if tail_pwd:
                pwd = tail_pwd
                pwd_pos = scoped_tail.find(tail_pwd)
                consumed_gap_end[idx] = e_i + (pwd_pos + len(tail_pwd) if pwd_pos >= 0 else len(scoped_tail))

        if not pwd and not forbid_prose_code and prev_e <= s_i:
            pre_start = max(prev_e, consumed_gap_end.get(idx - 1, prev_e))
            pre = norm[pre_start:s_i]
            pre_lines = pre.splitlines()
            pre = "\n".join(pre_lines[-2:]) if pre_lines else pre
            pre_pwd = text_pwd(pre)
            if pre_pwd:
                pwd = pre_pwd

        if not pwd and not forbid_prose_code and len(valid_records) == 1 and rec.access_code:
            pwd = str(rec.access_code).strip()

        key = _batch_url_dedup_key(url)
        if key in dedup_index:
            duplicate_count += 1
            prev_i = dedup_index[key]
            prev_item = out[prev_i]
            merged_url = prev_item.url
            merged_pwd = prev_item.access_code
            if pwd and not merged_pwd:
                merged_pwd = pwd
            if is_magnet and "dn=" not in merged_url.lower() and "dn=" in url.lower():
                merged_url = url
            elif not is_magnet and pwd_from_query(url) and not pwd_from_query(merged_url) and merged_pwd == pwd:
                merged_url = url
            out[prev_i] = ParsedBatchUrl(merged_url, merged_pwd)
            continue

        dedup_index[key] = len(out)
        out.append(ParsedBatchUrl(url, pwd))

    items_t = tuple(out)
    paired_codes = sum(1 for item in items_t if item.access_code)
    magnet_n = sum(1 for item in items_t if item.url.lower().startswith("magnet:?"))
    http_n = len(items_t) - magnet_n
    return BatchUrlPreview(
        items=items_t,
        raw_count=raw_count,
        unique_count=len(items_t),
        duplicate_count=duplicate_count,
        paired_code_count=paired_codes,
        http_count=http_n,
        magnet_count=magnet_n,
    )


def parse_mixed_batch_urls(text: str) -> list[ParsedBatchUrl]:
    """Extract valid HTTP/HTTPS/magnet URLs from pasted multi-line mixed prose with paired codes & dedup."""
    return list(summarize_mixed_batch_urls(text).items)


class _DropTextEdit(QPlainTextEdit):
    """Drag-and-drop & paste box forwarding local files and clipboard/dropped images (QR decode)."""

    files_dropped = Signal(object)
    image_dropped = Signal(object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._drag_over = False
        self.setProperty("captureDragOver", False)

    def _set_drag_over(self, active: bool) -> None:
        target = bool(active)
        if self._drag_over is target and bool(self.property("captureDragOver")) is target:
            return
        self._drag_over = target
        self.setProperty("captureDragOver", target)
        style = self.style()
        if style is not None and is_qt_valid(style):
            style.unpolish(self)
            style.polish(self)
        self.update()

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        md = event.mimeData()
        if md is not None and (md.hasUrls() or md.hasImage() or md.hasText() or md.hasHtml()):
            self._set_drag_over(True)
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._set_drag_over(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        self._set_drag_over(False)
        md = event.mimeData()
        files = [u.toLocalFile() for u in md.urls() if u.isLocalFile()] if md is not None and md.hasUrls() else []
        if files:
            event.acceptProposedAction()
            self.files_dropped.emit(files)
            return
        if md is not None and md.hasImage():
            img = md.imageData()
            if isinstance(img, QImage) and not img.isNull():
                event.acceptProposedAction()
                self.image_dropped.emit(img)
                return
        super().dropEvent(event)

    def canInsertFromMimeData(self, source) -> bool:  # noqa: N802
        if source is not None and (source.hasImage() or source.hasUrls()):
            return True
        return super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source) -> None:  # noqa: N802
        if source is not None and source.hasUrls():
            files = [u.toLocalFile() for u in source.urls() if u.isLocalFile()]
            _is_img = _resolve_lazy_export("is_image_file")
            if files and any(_is_img(f) or str(f).lower().endswith((".torrent", ".txt", ".csv")) for f in files):
                self.files_dropped.emit(files)
                return
        if source is not None and source.hasImage():
            img = source.imageData()
            if isinstance(img, QImage) and not img.isNull():
                self.image_dropped.emit(img)
                return
        super().insertFromMimeData(source)


class CapturePage(QWidget):
    """Full-width 2-column Bento Capture Studio uniting link capture, pre-flight inspection, live queue, and recent dock."""

    submitted = Signal()
    open_accounts_requested = Signal(str)
    open_bulk_batches_requested = Signal()
    open_bt_settings = Signal()
    scrape_web_requested = Signal(str)

    def __init__(self, host_obj, parent: QWidget | None = None, *, probe_fn=None, batch_probe_fn=None):
        super().__init__(parent)
        self._host = host_obj
        self._probe_fn = probe_fn
        self._batch_probe_fn = batch_probe_fn
        self._probe_gen: int = 0
        self._probe_worker = None
        self._probe_target: str = ""
        self._batch_probe_gen: int = 0
        self._batch_probe_worker = None
        self._batch_probe_results: dict[str, object] = {}
        self._batch_probe_hits: list = []
        self._batch_probe_entries: list[dict] = []
        self._applying_batch_edit: bool = False
        self._shut: bool = False
        self._dock_dirty: bool = True
        self._probe_timer = QTimer(self, singleShot=True, interval=420, timeout=self._start_intent_probe)
        self._queue_refresh_timer = QTimer(self, singleShot=True, interval=120, timeout=self._refresh_right_dock)
        self._last_clip: bytes = b""
        self._last_clip_sig: tuple[tuple[str, str], ...] = ()
        self._seen_clip_sigs: set[tuple[tuple[str, str], ...]] = set()
        self._dup_scan_gen: int = 0
        self._dup_scan_worker = None
        self._submit_dup_workers: set = set()
        self._qr_workers: set = set()
        self._dismissed_inline_noise_sig: str = ""
        self._pending_smart_paste: list[tuple[str, str]] = []
        self._pending_smart_mode: str = ""
        self._smart_paste_raw_backup: str = ""
        self._smart_paste_prompt_count: int = 0
        self._yt_sub_choice = None
        self._yt_sub_url = ""
        self._auto_pwd = ""
        self._queue_bars: list[QProgressBar] = []
        self._queue_row_slots: list[dict] = []
        self._queue_idle_card: QFrame | None = None
        self._queue_idle_icon: QLabel | None = None
        self._last_live_header_sig: tuple | None = None
        self._last_live_queue_sig: tuple | None = None
        self._recent_row_slots: list[dict] = []
        self._recent_empty_lbl: QLabel | None = None
        self._last_recent_done_sig: tuple | None = None
        self._last_batch_preview: BatchUrlPreview = BatchUrlPreview((), 0, 0, 0, 0, 0, 0)
        self._bulk_built: bool = False
        self._tor_built: bool = False
        self._lazy_building_capture: bool = False

        outer = QScrollArea(self)
        outer.setWidgetResizable(True)
        outer.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        outer.setWidget(body)

        page_lay = QVBoxLayout(self)
        page_lay.setContentsMargins(0, 0, 0, 0)
        page_lay.addWidget(outer)

        lay = QVBoxLayout(body)
        lay.setContentsMargins(22, 16, 22, 18)
        lay.setSpacing(14)

        # Full-width responsive container (up to 1680px)
        wrap_row = QHBoxLayout()
        wrap_row.setContentsMargins(0, 0, 0, 0)
        wrap_row.setSpacing(0)

        wrap = QWidget(body)
        wrap.setMaximumWidth(1680)
        wrap.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bento = QHBoxLayout(wrap)
        bento.setContentsMargins(0, 0, 0, 0)
        bento.setSpacing(16)
        wrap_row.addWidget(wrap, 1)
        lay.addLayout(wrap_row, 1)

        # ------------------------------------------------------------------
        # LEFT COLUMN (60%) — Smart Capture & Pre-Flight Console
        # ------------------------------------------------------------------
        left_col = QWidget(wrap)
        left_col.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        left_lay = QVBoxLayout(left_col)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(14)

        # Compact single-row header
        head = QHBoxLayout()
        head.setSpacing(10)
        title = QLabel("采集", left_col)
        title.setProperty("role", "title")
        head.addWidget(title)
        head.addStretch(1)

        self.mode_seg = PillSegment([("links", "链接 / 网盘"), ("bulk", "批量导入"), ("torrent", "种子文件")], left_col)
        self.mode_seg.changed.connect(self._on_mode)
        head.addWidget(self.mode_seg, 0, Qt.AlignVCenter)
        left_lay.addLayout(head)

        # Elevated Hero Capture Card
        card = StudioCard(left_col, padding=(20, 16, 20, 16), spacing=12)
        card.setObjectName("studioHeroCard")
        cl = card.body_layout()
        self.sub_stack = FadeSlideStack(card)

        # Mode 0: Links & Netdisk
        links_w = QWidget()
        ll = QVBoxLayout(links_w)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(10)

        # Input caption row with live batch preview & multi-link line counter badges
        input_meta = QHBoxLayout()
        input_meta.setSpacing(8)
        input_hint = QLabel("粘贴链接或拖入文件", links_w)
        input_hint.setProperty("role", "muted")
        self.batch_preview_badge = StatusBadge("", "accent", links_w)
        self.batch_preview_badge.setObjectName("captureBatchPreviewBadge")
        self.batch_preview_badge.setToolTip("批量链接预览计数")
        self.batch_preview_badge.hide()
        self.line_count_badge = StatusBadge("0 行", "muted", links_w)
        input_meta.addWidget(input_hint, 1)
        input_meta.addWidget(self.batch_preview_badge)
        input_meta.addWidget(self.line_count_badge)
        ll.addLayout(input_meta)

        self.link_edit = _DropTextEdit(links_w)
        self.link_edit.setMinimumHeight(148)
        self.link_edit.setAccessibleName("粘贴下载链接")
        self.link_edit.setAccessibleDescription("可粘贴多行链接和网盘提取码，按 Ctrl+Enter 提交")
        self.link_edit.files_dropped.connect(self.handle_dropped_files)
        self.link_edit.image_dropped.connect(self.handle_dropped_image)
        self._preview_timer = QTimer(self, singleShot=True, interval=180, timeout=self._refresh_analysis)
        self.link_edit.textChanged.connect(self._on_link_text_changed)
        QShortcut(QKeySequence("Ctrl+Return"), self.link_edit, self.submit_capture, context=Qt.WidgetShortcut)
        ll.addWidget(self.link_edit)

        # Non-intrusive inline chip confirmation bar for cleaned share-text extraction
        self.smart_paste_bar = QFrame(links_w)
        self.smart_paste_bar.setObjectName("smartPasteChipBar")
        self.smart_paste_bar.setFrameShape(QFrame.NoFrame)
        sp_lay = QHBoxLayout(self.smart_paste_bar)
        sp_lay.setContentsMargins(2, 2, 2, 2)
        sp_lay.setSpacing(6)
        self.smart_paste_badge = StatusBadge("剪贴板提取", "accent", self.smart_paste_bar)
        self.smart_paste_lbl = QLabel("", self.smart_paste_bar)
        self.smart_paste_lbl.setProperty("role", "muted")
        self.smart_paste_lbl.setWordWrap(True)
        self.smart_paste_apply_btn = QPushButton("填入链接", self.smart_paste_bar)
        self.smart_paste_apply_btn.setProperty("tier", "primary")
        self.smart_paste_apply_btn.setProperty("pill", True)
        self.smart_paste_apply_btn.setFixedHeight(26)
        self.smart_paste_apply_btn.setCursor(Qt.PointingHandCursor)
        self.smart_paste_apply_btn.setToolTip("填入清理后的链接与提取码")
        self.smart_paste_apply_btn.clicked.connect(self.apply_smart_paste)
        self.smart_paste_restore_btn = QPushButton("还原原文", self.smart_paste_bar)
        self.smart_paste_restore_btn.setProperty("tier", "ghost")
        self.smart_paste_restore_btn.setProperty("pill", True)
        self.smart_paste_restore_btn.setFixedHeight(26)
        self.smart_paste_restore_btn.setCursor(Qt.PointingHandCursor)
        self.smart_paste_restore_btn.setToolTip("恢复未清理的原始粘贴内容")
        self.smart_paste_restore_btn.clicked.connect(self.restore_smart_paste_raw)
        self.smart_paste_restore_btn.hide()
        self.smart_paste_dismiss_btn = QPushButton("忽略", self.smart_paste_bar)
        self.smart_paste_dismiss_btn.setProperty("tier", "ghost")
        self.smart_paste_dismiss_btn.setProperty("pill", True)
        self.smart_paste_dismiss_btn.setFixedHeight(26)
        self.smart_paste_dismiss_btn.setCursor(Qt.PointingHandCursor)
        self.smart_paste_dismiss_btn.setToolTip("收起本次提取确认条")
        self.smart_paste_dismiss_btn.clicked.connect(self.dismiss_smart_paste)
        sp_lay.addWidget(self.smart_paste_badge, 0, Qt.AlignVCenter)
        sp_lay.addWidget(self.smart_paste_lbl, 1, Qt.AlignVCenter)
        sp_lay.addWidget(self.smart_paste_apply_btn, 0, Qt.AlignVCenter)
        sp_lay.addWidget(self.smart_paste_restore_btn, 0, Qt.AlignVCenter)
        sp_lay.addWidget(self.smart_paste_dismiss_btn, 0, Qt.AlignVCenter)
        self.smart_paste_bar.hide()
        ll.addWidget(self.smart_paste_bar)

        # Enhanced Live Link Pre-Flight Inspector (flat hairline section, zero nested box border)
        self.recog_frame = QFrame(links_w)
        self.recog_frame.setFrameShape(QFrame.NoFrame)
        rf_outer = QVBoxLayout(self.recog_frame)
        rf_outer.setContentsMargins(0, 0, 0, 0)
        rf_outer.setSpacing(7)
        rf_div = QFrame(self.recog_frame)
        rf_div.setObjectName("studioDialogDivider")
        rf_div.setFixedHeight(1)
        rf_outer.addWidget(rf_div)

        rf_top = QHBoxLayout()
        rf_top.setContentsMargins(2, 4, 2, 0)
        rf_top.setSpacing(8)
        self.recog_badge = StatusBadge("就绪", "accent", self.recog_frame)
        self.preadmit_badge = StatusBadge("", "warn", self.recog_frame)
        self.preadmit_badge.hide()
        self.recog_lbl = QLabel("", self.recog_frame)
        self.recog_lbl.setWordWrap(True)
        self.probe_detail_lbl = QLabel("", self.recog_frame)
        self.probe_detail_lbl.setWordWrap(True)
        self.probe_detail_lbl.setProperty("role", "muted")
        self.probe_detail_lbl.hide()

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        text_col.addWidget(self.recog_lbl)
        text_col.addWidget(self.probe_detail_lbl)
        rf_top.addWidget(self.recog_badge, 0, Qt.AlignTop)
        rf_top.addWidget(self.preadmit_badge, 0, Qt.AlignTop)
        rf_top.addLayout(text_col, 1)
        rf_outer.addLayout(rf_top)

        self.probe_loading_row = QFrame(self.recog_frame)
        self.probe_loading_row.setFrameShape(QFrame.NoFrame)
        pl_lay = QHBoxLayout(self.probe_loading_row)
        pl_lay.setContentsMargins(2, 2, 2, 2)
        pl_lay.setSpacing(8)
        self.probe_skeleton = ShimmerSkeleton(self.probe_loading_row, rows=1, card_height=36)
        self.probe_skeleton.setMinimumHeight(46)
        self.probe_skeleton.setMaximumHeight(50)
        self.probe_skeleton.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.cancel_probe_btn = QPushButton("取消探测", self.probe_loading_row)
        self.cancel_probe_btn.setProperty("tier", "ghost")
        self.cancel_probe_btn.setProperty("chrome", "tool")
        self.cancel_probe_btn.setFixedHeight(28)
        self.cancel_probe_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_probe_btn.setToolTip("停止当前链接探测")
        self.cancel_probe_btn.clicked.connect(self.cancel_active_probe)
        pl_lay.addWidget(self.probe_skeleton, 1)
        pl_lay.addWidget(self.cancel_probe_btn, 0, Qt.AlignVCenter)
        self.probe_loading_row.hide()
        rf_outer.addWidget(self.probe_loading_row)

        rf_actions = QHBoxLayout()
        rf_actions.setContentsMargins(2, 0, 2, 2)
        rf_actions.setSpacing(6)
        self.pwd_edit = QLineEdit(self.recog_frame)
        self.pwd_edit.setAccessibleName("网盘提取码")
        self.pwd_edit.setPlaceholderText("网盘提取码")
        self.pwd_edit.setFixedWidth(128)
        self.pwd_edit.hide()
        self.login_btn = QPushButton("去登录", self.recog_frame)
        self.login_btn.setProperty("tier", "ghost")
        self.login_btn.setProperty("chrome", "tool")
        self.login_btn.setFixedHeight(28)
        self.login_btn.setCursor(Qt.PointingHandCursor)
        self.login_btn.hide()
        self._login_plat = ""
        self.login_btn.clicked.connect(lambda: self.open_accounts_requested.emit(self._login_plat))
        self.yt_sub_btn = QPushButton("YouTube 字幕…", self.recog_frame)
        self.yt_sub_btn.setProperty("tier", "ghost")
        self.yt_sub_btn.setProperty("chrome", "tool")
        self.yt_sub_btn.setFixedHeight(28)
        self.yt_sub_btn.setCursor(Qt.PointingHandCursor)
        self.yt_sub_btn.hide()
        self.yt_sub_btn.clicked.connect(self._choose_yt_subtitles)
        self.pick_files_btn = QPushButton("目录选文件…", self.recog_frame)
        self.pick_files_btn.setProperty("tier", "subtle")
        self.pick_files_btn.setFixedHeight(28)
        self.pick_files_btn.setCursor(Qt.PointingHandCursor)
        self.pick_files_btn.setToolTip("无需登录，勾选分享目录中的文件下载")
        self.pick_files_btn.hide()
        self.pick_files_btn.clicked.connect(self._pick_netdisk_files)
        self._pick_share_url = ""
        self._picked_fids: list[str] = []

        self.keep_free_btn = QPushButton("仅保留免登直下", self.recog_frame)
        self.keep_free_btn.setProperty("tier", "subtle")
        self.keep_free_btn.setFixedHeight(28)
        self.keep_free_btn.setCursor(Qt.PointingHandCursor)
        self.keep_free_btn.setToolTip("只保留蓝奏和城通的免登录链接")
        self.keep_free_btn.hide()
        self.keep_free_btn.clicked.connect(self._keep_only_login_free_links)

        self.batch_probe_btn = QPushButton("批量验活排雷", self.recog_frame)
        self.batch_probe_btn.setProperty("tier", "subtle")
        self.batch_probe_btn.setFixedHeight(28)
        self.batch_probe_btn.setCursor(Qt.PointingHandCursor)
        self.batch_probe_btn.setToolTip("批量检测分享有效性并识别广告")
        self.batch_probe_btn.hide()
        self.batch_probe_btn.clicked.connect(self.start_batch_preflight_probe)

        self.scrape_web_btn = QPushButton("提取网页分享…", self.recog_frame)
        self.scrape_web_btn.setProperty("tier", "subtle")
        self.scrape_web_btn.setFixedHeight(28)
        self.scrape_web_btn.setCursor(Qt.PointingHandCursor)
        self.scrape_web_btn.setToolTip("提取网盘、磁力及密码，过滤失效分享")
        self._scrape_target = ""
        self.scrape_web_btn.hide()
        self.scrape_web_btn.clicked.connect(
            lambda: self.scrape_web_requested.emit(self._scrape_target) if self._scrape_target else None
        )

        rf_actions.addWidget(self.pwd_edit)
        rf_actions.addWidget(self.scrape_web_btn)
        rf_actions.addWidget(self.batch_probe_btn)
        rf_actions.addWidget(self.keep_free_btn)
        rf_actions.addWidget(self.pick_files_btn)
        rf_actions.addWidget(self.login_btn)
        rf_actions.addWidget(self.yt_sub_btn)
        rf_actions.addStretch(1)
        rf_outer.addLayout(rf_actions)

        self.batch_probe_bar = QFrame(self.recog_frame)
        self.batch_probe_bar.setFrameShape(QFrame.NoFrame)
        bpl = QHBoxLayout(self.batch_probe_bar)
        bpl.setContentsMargins(2, 2, 2, 2)
        bpl.setSpacing(8)
        self.batch_summary_lbl = QLabel("", self.batch_probe_bar)
        self.batch_summary_lbl.setProperty("role", "muted")
        self.batch_summary_lbl.setWordWrap(True)
        bpl.addWidget(self.batch_summary_lbl, 1)
        self.prune_dead_btn = QPushButton("移除失效与引流链接", self.batch_probe_bar)
        self.prune_dead_btn.setProperty("tier", "subtle")
        self.prune_dead_btn.setFixedHeight(26)
        self.prune_dead_btn.setCursor(Qt.PointingHandCursor)
        self.prune_dead_btn.setToolTip("移除失效和疑似广告链接")
        self.prune_dead_btn.hide()
        self.prune_dead_btn.clicked.connect(self.prune_dead_and_ad_links)
        bpl.addWidget(self.prune_dead_btn)
        self.dedup_best_btn = QPushButton("同资源仅留最优盘", self.batch_probe_bar)
        self.dedup_best_btn.setProperty("tier", "subtle")
        self.dedup_best_btn.setFixedHeight(26)
        self.dedup_best_btn.setCursor(Qt.PointingHandCursor)
        self.dedup_best_btn.setToolTip("同资源保留免登和有效镜像")
        self.dedup_best_btn.hide()
        self.dedup_best_btn.clicked.connect(self.dedup_keep_best_mirror)
        bpl.addWidget(self.dedup_best_btn)
        self.batch_probe_bar.hide()
        rf_outer.addWidget(self.batch_probe_bar)

        self.recog_collapsible = CollapsibleSection(self.recog_frame, links_w, expanded=False)
        self.recog_frame.hide()
        ll.addWidget(self.recog_collapsible)

        # Consolidated Single Utility & Preset Tool Row (28px borderless tool buttons)
        self._recent_inputs: list[str] = self._load_recent_inputs()
        util_row = QHBoxLayout()
        util_row.setContentsMargins(0, 0, 0, 0)
        util_row.setSpacing(4)
        paste_btn = QPushButton("粘贴", links_w)
        paste_btn.setIcon(studio_theme.icon("paste", "muted", 14))
        paste_btn.setProperty("chrome", "tool")
        paste_btn.setProperty("tier", "ghost")
        paste_btn.setFixedHeight(28)
        paste_btn.setCursor(Qt.PointingHandCursor)
        paste_btn.setToolTip("从剪贴板粘贴链接")
        paste_btn.clicked.connect(self.paste_clipboard)
        self._paste_btn = paste_btn

        qr_btn = QPushButton("二维码", links_w)
        qr_btn.setIcon(studio_theme.icon("qr", "muted", 14))
        qr_btn.setProperty("chrome", "tool")
        qr_btn.setProperty("tier", "ghost")
        qr_btn.setFixedHeight(28)
        qr_btn.setCursor(Qt.PointingHandCursor)
        qr_btn.setToolTip("离线识别二维码图片，不上传")
        qr_btn.clicked.connect(self.pick_qr_images)
        self._qr_btn = qr_btn

        clear_btn = QPushButton("清空", links_w)
        clear_btn.setProperty("chrome", "tool")
        clear_btn.setProperty("tier", "ghost")
        clear_btn.setFixedHeight(28)
        clear_btn.setCursor(Qt.PointingHandCursor)
        clear_btn.setToolTip("清空输入框")
        clear_btn.clicked.connect(self.link_edit.clear)

        self.clip_watch_cb = QPushButton("监听剪贴板", links_w)
        self.clip_watch_cb.setIcon(studio_theme.icon("link", "muted", 13))
        self.clip_watch_cb.setProperty("chrome", "tool")
        self.clip_watch_cb.setProperty("tier", "ghost")
        self.clip_watch_cb.setCheckable(True)
        self.clip_watch_cb.setFixedHeight(28)
        self.clip_watch_cb.setCursor(Qt.PointingHandCursor)
        self.clip_watch_cb.setToolTip("自动监听剪贴板链接")
        self.clip_watch_cb.setChecked(bool(getattr(self._host.s, "watch_clipboard", False)))
        self.clip_watch_cb.toggled.connect(self._toggle_clipboard_watch)

        self.preset_btn = QPushButton("预设", links_w)
        self.preset_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
        self.preset_btn.setProperty("chrome", "tool")
        self.preset_btn.setProperty("tier", "ghost")
        self.preset_btn.setFixedHeight(28)
        self.preset_btn.setCursor(Qt.PointingHandCursor)
        self.preset_btn.setToolTip("应用常用下载预设")
        preset_menu = QMenu(self.preset_btn)
        preset_menu.addAction("最高画质视频", lambda: self._apply_preset("hd"))
        preset_menu.addAction("仅提取无损音频", lambda: self._apply_preset("audio"))
        preset_menu.addAction("文档与字幕", lambda: self._apply_preset("docs"))
        self.preset_btn.setMenu(preset_menu)

        self.recent_toggle_btn = QPushButton("最近 (0)", links_w)
        self.recent_toggle_btn.setProperty("chrome", "tool")
        self.recent_toggle_btn.setProperty("tier", "ghost")
        self.recent_toggle_btn.setFixedHeight(28)
        self.recent_toggle_btn.setIcon(studio_theme.icon("list", "muted", 13))
        self.recent_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.recent_toggle_btn.setToolTip("展开最近提交的链接")
        self.recent_toggle_btn.clicked.connect(self._toggle_recent_drawer)

        util_row.addWidget(paste_btn)
        util_row.addWidget(qr_btn)
        util_row.addWidget(clear_btn)
        util_row.addWidget(self.clip_watch_cb)
        util_row.addStretch(1)
        util_row.addWidget(self.preset_btn)
        util_row.addWidget(self.recent_toggle_btn)
        ll.addLayout(util_row)

        self.recent_panel = QFrame(links_w)
        self.recent_panel.setFrameShape(QFrame.NoFrame)
        rpl = QVBoxLayout(self.recent_panel)
        rpl.setContentsMargins(0, 0, 0, 0)
        rpl.setSpacing(6)
        rp_div = QFrame(self.recent_panel)
        rp_div.setObjectName("studioDialogDivider")
        rp_div.setFixedHeight(1)
        rpl.addWidget(rp_div)
        r_head = QHBoxLayout()
        r_head.setContentsMargins(2, 4, 2, 0)
        r_title = QLabel("点击链接填回输入框", self.recent_panel)
        r_title.setProperty("role", "muted")
        r_clr = QPushButton("清空历史", self.recent_panel)
        r_clr.setProperty("chrome", "tool")
        r_clr.setProperty("tier", "ghost")
        r_clr.setFixedHeight(26)
        r_clr.setCursor(Qt.PointingHandCursor)
        r_clr.clicked.connect(self._clear_recent_inputs)
        r_head.addWidget(r_title, 1)
        r_head.addWidget(r_clr)
        rpl.addLayout(r_head)
        recent_flow_host = QWidget(self.recent_panel)
        self._recent_flow = FlowLayout(recent_flow_host, margin=0, spacing=6)
        rpl.addWidget(recent_flow_host)
        self.recent_collapsible = CollapsibleSection(self.recent_panel, links_w, expanded=False)
        ll.addWidget(self.recent_collapsible)

        # Action Row 2: Media Option Pills + Quality + Primary Pearl-White CTA
        opt_row = QHBoxLayout()
        opt_row.setSpacing(8)
        pills_wrap = QWidget(links_w)
        pills_flow = FlowLayout(pills_wrap, margin=0, spacing=5)
        self.pill_vid = self._opt_pill("视频", bool(getattr(self._host.s, "videos", True)), pills_wrap)
        self.pill_img = self._opt_pill("图片 / 图文", bool(getattr(self._host.s, "images", True)), pills_wrap)
        self.pill_aud = self._opt_pill("音频", bool(getattr(self._host.s, "audios", True)), pills_wrap)
        self.pill_doc = self._opt_pill("文档", bool(getattr(self._host.s, "documents", True)), pills_wrap)
        self.pill_cap = self._opt_pill("保存文案", bool(getattr(self._host.s, "captions", False)), pills_wrap)
        self.pill_incr = self._opt_pill("仅补新内容", bool(getattr(self._host.s, "incremental", True)), pills_wrap)
        for pb in (self.pill_vid, self.pill_img, self.pill_aud, self.pill_doc, self.pill_cap, self.pill_incr):
            pills_flow.addWidget(pb)
        opt_row.addWidget(pills_wrap, 1)

        self.quality_combo = QComboBox(links_w)
        self.quality_combo.addItem("跟随全局画质", -1)
        for qh in QUALITY_HEIGHTS:
            self.quality_combo.addItem(quality_label(qh), qh)
        opt_row.addWidget(self.quality_combo)

        self.start_btn = QPushButton("开始下载", links_w)
        self.start_btn.setProperty("tier", "primary")
        self.start_btn.setMinimumWidth(128)
        self.start_btn.setMinimumHeight(36)
        self.start_btn.setCursor(Qt.PointingHandCursor)
        self.start_btn.clicked.connect(self.submit_capture)
        opt_row.addWidget(self.start_btn)
        ll.addLayout(opt_row)
        self.sub_stack.addWidget(links_w)

        # Mode 1 & Mode 2: lazily built placeholders to keep CapturePage startup fast
        self._bulk_placeholder = QWidget(self.sub_stack)
        self.sub_stack.addWidget(self._bulk_placeholder)
        self._tor_placeholder = QWidget(self.sub_stack)
        self.sub_stack.addWidget(self._tor_placeholder)

        cl.addWidget(self.sub_stack)
        left_lay.addWidget(card)

        # Compact Grouped Supported Platforms & Login-Free Channels Card
        plat_card = StudioCard(left_col, padding=(18, 14, 18, 14), spacing=10)
        pcl = plat_card.body_layout()
        p_head = QHBoxLayout()
        p_head.setSpacing(8)
        p_lbl = QLabel("支持平台", plat_card)
        p_lbl.setProperty("role", "section")
        p_sub = QLabel(f"共 {len(PF.REGISTRY)} 个", plat_card)
        p_sub.setProperty("role", "subtle")
        p_head.addWidget(p_lbl)
        p_head.addWidget(p_sub)
        p_head.addStretch(1)
        self.toggle_plats_btn = QPushButton("展开全部", plat_card)
        self.toggle_plats_btn.setIcon(studio_theme.icon("chevron_down", "muted", 14))
        self.toggle_plats_btn.setProperty("chrome", "tool")
        self.toggle_plats_btn.setProperty("tier", "ghost")
        self.toggle_plats_btn.setFixedHeight(28)
        self.toggle_plats_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_plats_btn.clicked.connect(self._toggle_platforms_panel)
        p_head.addWidget(self.toggle_plats_btn)
        pcl.addLayout(p_head)

        # Flat hairline-divided platform overview rows (zero nested card borders)
        grouped = self._classify_platforms()
        overview_list = QVBoxLayout()
        overview_list.setContentsMargins(0, 0, 0, 0)
        overview_list.setSpacing(0)
        group_specs = [
            ("免登直下网盘", grouped["login_free"], "无需登录"),
            ("视频与社交", grouped["video_social"], "支持部分主页批量下载"),
            ("网盘", grouped["netdisk_matrix"], "支持部分分享直接选文件"),
            ("磁力与代码仓库", grouped["magnet_code"], "BT 种子 · GitHub / 直链"),
        ]
        for idx, (g_title, g_items, g_hint) in enumerate(group_specs):
            if idx > 0:
                div = QFrame(plat_card)
                div.setObjectName("studioDialogDivider")
                div.setFixedHeight(1)
                overview_list.addWidget(div)
            row_w = QWidget(plat_card)
            tl_box = QVBoxLayout(row_w)
            tl_box.setContentsMargins(2, 8, 2, 8)
            tl_box.setSpacing(3)
            th = QHBoxLayout()
            th.setContentsMargins(0, 0, 0, 0)
            th.setSpacing(8)
            t_name = QLabel(g_title, row_w)
            t_name.setProperty("role", "strong")
            t_meta = QLabel(g_hint, row_w)
            t_meta.setProperty("role", "subtle")
            t_cnt = QLabel(f"{len(g_items)}", row_w)
            t_cnt.setFont(mono_font(8.5, bold=True))
            t_cnt.setProperty("role", "muted")
            th.addWidget(t_name)
            th.addWidget(t_meta)
            th.addStretch(1)
            th.addWidget(t_cnt)
            tl_box.addLayout(th)
            preview_names = " · ".join(p.label for p in g_items[:6])
            if len(g_items) > 6:
                preview_names += f" 等 {len(g_items)} 项"
            t_list = QLabel(preview_names or g_hint, row_w)
            t_list.setProperty("role", "muted")
            t_list.setWordWrap(True)
            tl_box.addWidget(t_list)
            overview_list.addWidget(row_w)
        pcl.addLayout(overview_list)

        # Collapsible full registry chips (lazily built on first expand to avoid cold-start widget overhead)
        flow_host = QWidget(plat_card)
        flow_outer = QVBoxLayout(flow_host)
        flow_outer.setContentsMargins(0, 4, 0, 0)
        flow_outer.setSpacing(8)
        self._plat_flow_host = flow_host
        self._plat_flow_outer = flow_outer
        self._plat_group_specs = [(g_title, list(g_items)) for g_title, g_items, _g_hint in group_specs]
        self._plat_chips: list[QLabel] = []
        self._plat_chip_keys: list[str] = []
        self._plat_chips_built: bool = False

        self.plats_collapsible = CollapsibleSection(flow_host, plat_card, expanded=False)
        _orig_plats_set_expanded = self.plats_collapsible.set_expanded

        def _lazy_set_expanded(expanded: bool, *, animate: bool = True) -> None:
            if expanded:
                self._ensure_platform_chips_built()
            _orig_plats_set_expanded(expanded, animate=animate)

        self.plats_collapsible.set_expanded = _lazy_set_expanded
        pcl.addWidget(self.plats_collapsible)
        left_lay.addWidget(plat_card)
        left_lay.addStretch(1)

        # ------------------------------------------------------------------
        # RIGHT COLUMN (40%) — Live Transfer Queue & Recent Completions Dock
        # ------------------------------------------------------------------
        right_col = QWidget(wrap)
        right_col.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        right_lay = QVBoxLayout(right_col)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(14)

        # Top Card: Live Transfer Queue
        self.live_queue_card = StudioCard(right_col, padding=(18, 14, 18, 14), spacing=10)
        ql = self.live_queue_card.body_layout()

        q_head = QHBoxLayout()
        q_head.setSpacing(8)
        q_title = QLabel("下载队列", self.live_queue_card)
        q_title.setProperty("role", "section")
        self.queue_count_badge = StatusBadge("空闲", "muted", self.live_queue_card)
        self.open_transfers_btn = QPushButton("打开传输", self.live_queue_card)
        self.open_transfers_btn.setProperty("chrome", "tool")
        self.open_transfers_btn.setProperty("tier", "ghost")
        self.open_transfers_btn.setFixedHeight(28)
        self.open_transfers_btn.setCursor(Qt.PointingHandCursor)
        self.open_transfers_btn.clicked.connect(self.submitted.emit)
        q_head.addWidget(q_title)
        q_head.addWidget(self.queue_count_badge)
        q_head.addStretch(1)
        q_head.addWidget(self.open_transfers_btn)
        ql.addLayout(q_head)

        q_ctrl = QHBoxLayout()
        q_ctrl.setSpacing(4)
        self.queue_pause_btn = QPushButton("全部暂停", self.live_queue_card)
        self.queue_pause_btn.setProperty("chrome", "tool")
        self.queue_pause_btn.setProperty("tier", "ghost")
        self.queue_pause_btn.setFixedHeight(28)
        self.queue_pause_btn.setIcon(studio_theme.icon("pause", "muted", 13))
        self.queue_pause_btn.setCursor(Qt.PointingHandCursor)
        self.queue_pause_btn.clicked.connect(self._toggle_global_pause)

        self.queue_retry_btn = QPushButton("重试失败", self.live_queue_card)
        self.queue_retry_btn.setProperty("chrome", "tool")
        self.queue_retry_btn.setProperty("tier", "ghost")
        self.queue_retry_btn.setFixedHeight(28)
        self.queue_retry_btn.setIcon(studio_theme.icon("sync", "muted", 13))
        self.queue_retry_btn.setCursor(Qt.PointingHandCursor)
        self.queue_retry_btn.clicked.connect(self._retry_failed_tasks)

        self.queue_speed_lbl = QLabel("0 B/s", self.live_queue_card)
        self.queue_speed_lbl.setFont(mono_font(8.8, bold=True))
        self.queue_speed_lbl.setProperty("role", "muted")
        q_ctrl.addWidget(self.queue_pause_btn)
        q_ctrl.addWidget(self.queue_retry_btn)
        q_ctrl.addStretch(1)
        q_ctrl.addWidget(self.queue_speed_lbl)
        ql.addLayout(q_ctrl)

        self._queue_rows_host = QWidget(self.live_queue_card)
        self._queue_rows_lay = QVBoxLayout(self._queue_rows_host)
        self._queue_rows_lay.setContentsMargins(0, 0, 0, 0)
        self._queue_rows_lay.setSpacing(0)
        ql.addWidget(self._queue_rows_host)
        right_lay.addWidget(self.live_queue_card)

        # Bottom Card: Recent Completions & Capture Submissions
        self.recent_done_card = StudioCard(right_col, padding=(18, 14, 18, 14), spacing=10)
        rdl = self.recent_done_card.body_layout()

        rd_head = QHBoxLayout()
        rd_head.setSpacing(8)
        rd_title = QLabel("最近下载与链接", self.recent_done_card)
        rd_title.setProperty("role", "section")
        self.recent_done_badge = StatusBadge("0 条", "muted", self.recent_done_card)
        self.open_out_dir_btn = QPushButton("打开目录", self.recent_done_card)
        self.open_out_dir_btn.setProperty("chrome", "tool")
        self.open_out_dir_btn.setProperty("tier", "ghost")
        self.open_out_dir_btn.setFixedHeight(28)
        self.open_out_dir_btn.setIcon(studio_theme.icon("folder", "muted", 13))
        self.open_out_dir_btn.setCursor(Qt.PointingHandCursor)
        self.open_out_dir_btn.clicked.connect(lambda: self._open_folder(str(getattr(self._host.s, "out_dir", "") or "")))
        rd_head.addWidget(rd_title)
        rd_head.addWidget(self.recent_done_badge)
        rd_head.addStretch(1)
        rd_head.addWidget(self.open_out_dir_btn)
        rdl.addLayout(rd_head)

        self._recent_done_host = QWidget(self.recent_done_card)
        self._recent_done_lay = QVBoxLayout(self._recent_done_host)
        self._recent_done_lay.setContentsMargins(0, 0, 0, 0)
        self._recent_done_lay.setSpacing(0)
        rdl.addWidget(self._recent_done_host)
        right_lay.addWidget(self.recent_done_card)
        right_lay.addStretch(1)

        # 6 : 4 Bento split
        bento.addWidget(left_col, 6)
        bento.addWidget(right_col, 4)

        # Initial data hydration & signal wiring
        self._rebuild_recent_strip()
        self._refresh_chip_styles()
        self._refresh_right_dock()

        _bind_theme_changed(self, "_refresh_chip_styles")
        if hasattr(self._host, "tasks_updated"):
            self._host.tasks_updated.connect(self._schedule_right_dock_refresh)
        if hasattr(self._host, "status_changed"):
            self._host.status_changed.connect(self._schedule_right_dock_refresh)
        QGuiApplication.clipboard().dataChanged.connect(self._on_clipboard_changed)

    # ------------------------------------------------------------------ Platform Grouping
    def _classify_platforms(self) -> dict[str, list]:
        login_free: list = []
        netdisk_matrix: list = []
        magnet_code: list = []
        video_social: list = []
        for p in PF.REGISTRY:
            if p.key in LOGIN_FREE_PLATFORMS or p.key in ANONYMOUS_DIRECT_NETDISK_KEYS:
                login_free.append(p)
            if p.key in ALL_NETDISK_SET:
                netdisk_matrix.append(p)
            elif p.key in _MAGNET_CODE_KEYS:
                magnet_code.append(p)
            else:
                video_social.append(p)
        return {
            "login_free": login_free,
            "video_social": video_social,
            "netdisk_matrix": netdisk_matrix,
            "magnet_code": magnet_code,
        }

    def _ensure_platform_chips_built(self) -> None:
        if self._plat_chips_built:
            return
        self._plat_chips_built = True
        flow_host = self._plat_flow_host
        flow_outer = self._plat_flow_outer
        seen_keys: set[str] = set()
        for g_title, g_items in self._plat_group_specs:
            uniq = [p for p in g_items if p.key not in seen_keys]
            if not uniq:
                continue
            gh_lbl = QLabel(g_title, flow_host)
            gh_lbl.setProperty("role", "subtle")
            flow_outer.addWidget(gh_lbl)
            sub_host = QWidget(flow_host)
            sub_flow = FlowLayout(sub_host, margin=0, spacing=6)
            for p in uniq:
                seen_keys.add(p.key)
                chip = QLabel(p.label, sub_host)
                chip.setObjectName("studioPlatformChip")
                chip.setToolTip(p.links)
                sub_flow.addWidget(chip)
                self._plat_chips.append(chip)
                self._plat_chip_keys.append(p.key)
            flow_outer.addWidget(sub_host)
        remaining = [p for p in PF.REGISTRY if p.key not in seen_keys]
        if remaining:
            rem_host = QWidget(flow_host)
            rem_flow = FlowLayout(rem_host, margin=0, spacing=6)
            for p in remaining:
                chip = QLabel(p.label, rem_host)
                chip.setObjectName("studioPlatformChip")
                chip.setToolTip(p.links)
                rem_flow.addWidget(chip)
                self._plat_chips.append(chip)
                self._plat_chip_keys.append(p.key)
            flow_outer.addWidget(rem_host)
        flow_host.adjustSize()
        flow_host.updateGeometry()

    def _toggle_platforms_panel(self) -> None:
        exp = not self.plats_collapsible.is_expanded
        if exp:
            self._ensure_platform_chips_built()
        self.plats_collapsible.set_expanded(exp, animate=True)
        self.toggle_plats_btn.setText("收起列表" if exp else "展开全部")
        self.toggle_plats_btn.setIcon(studio_theme.icon("chevron_up" if exp else "chevron_down", "muted", 14))

    def _progress_bar_qss(self) -> str:
        track = studio_theme.token("track")
        accent = studio_theme.token("accent")
        return (
            f"QProgressBar {{ background: {track}; border: none; border-radius: 2px; max-height: 4px; min-height: 4px; }}"
            f"QProgressBar::chunk {{ background: {accent}; border-radius: 2px; }}"
        )

    def _refresh_chip_styles(self, _name: str = "") -> None:
        if hasattr(self, "_paste_btn"):
            self._paste_btn.setIcon(studio_theme.icon("paste", "muted", 14))
        if hasattr(self, "_qr_btn"):
            self._qr_btn.setIcon(studio_theme.icon("qr", "muted", 14))
        if hasattr(self, "clip_watch_cb"):
            self.clip_watch_cb.setIcon(studio_theme.icon("link", "muted", 13))
        if hasattr(self, "preset_btn"):
            self.preset_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
        if hasattr(self, "recent_toggle_btn"):
            self.recent_toggle_btn.setIcon(studio_theme.icon("list", "muted", 13))
        if hasattr(self, "toggle_plats_btn") and hasattr(self, "plats_collapsible"):
            exp = self.plats_collapsible.is_expanded
            self.toggle_plats_btn.setIcon(studio_theme.icon("chevron_up" if exp else "chevron_down", "muted", 14))
        if hasattr(self, "queue_retry_btn"):
            self.queue_retry_btn.setIcon(studio_theme.icon("sync", "muted", 13))
        if hasattr(self, "open_out_dir_btn"):
            self.open_out_dir_btn.setIcon(studio_theme.icon("folder", "muted", 13))
        pb_qss = self._progress_bar_qss()
        for bar in list(self._queue_bars):
            try:
                bar.setStyleSheet(pb_qss)
            except RuntimeError:
                pass
        if getattr(self, "_queue_idle_icon", None) is not None:
            try:
                self._queue_idle_icon.setPixmap(studio_theme.pixmap("inbox", "muted", 18))
            except RuntimeError:
                pass
        for attr in (
            "batch_preview_badge",
            "line_count_badge",
            "smart_paste_bar",
            "smart_paste_badge",
            "smart_paste_apply_btn",
            "smart_paste_restore_btn",
            "smart_paste_dismiss_btn",
        ):
            w = getattr(self, attr, None)
            if w is not None:
                st = w.style()
                if st is not None:
                    st.unpolish(w)
                    st.polish(w)
                w.update()
        self._sync_pause_btn_icon()

    def _sync_pause_btn_icon(self) -> None:
        if not hasattr(self, "queue_pause_btn"):
            return
        sched = getattr(self._host, "sched", None)
        paused = bool(getattr(sched, "paused", False)) if sched is not None else False
        self.queue_pause_btn.setText("全部继续" if paused else "全部暂停")
        self.queue_pause_btn.setIcon(studio_theme.icon("play" if paused else "pause", "muted", 13))

    def _opt_pill(self, text: str, checked: bool, parent: QWidget) -> QPushButton:
        btn = QPushButton(text, parent)
        btn.setProperty("tier", "subtle")
        btn.setFixedHeight(28)
        btn.setCheckable(True)
        btn.setChecked(checked)
        btn.setCursor(Qt.PointingHandCursor)
        return btn

    def _ensure_bulk_built(self) -> QWidget | None:
        if self.__dict__.get("_bulk_built"):
            return self.__dict__.get("bulk_w")
        if self.__dict__.get("_shut") or self.__dict__.get("_lazy_building_capture"):
            return None
        if "sub_stack" not in self.__dict__:
            return None
        self._lazy_building_capture = True
        try:
            bulk_w = QWidget(self.sub_stack)
            bl = QVBoxLayout(bulk_w)
            bl.setContentsMargins(16, 28, 16, 28)
            bl.setSpacing(12)
            bl.setAlignment(Qt.AlignCenter)
            bt = QLabel("批量导入链接", bulk_w)
            bt.setProperty("role", "section")
            bt.setAlignment(Qt.AlignCenter)
            bd = QLabel("TXT / CSV 最多 100 万行", bulk_w)
            bd.setProperty("role", "muted")
            bd.setAlignment(Qt.AlignCenter)
            b_row = QHBoxLayout()
            pick_bulk = QPushButton("选择 TXT / CSV 文件…", bulk_w)
            pick_bulk.setProperty("tier", "primary")
            pick_bulk.setCursor(Qt.PointingHandCursor)
            pick_bulk.clicked.connect(self.pick_bulk_file)
            view_bulk = QPushButton("查看批次", bulk_w)
            view_bulk.setCursor(Qt.PointingHandCursor)
            view_bulk.clicked.connect(self.open_bulk_batches_requested)
            b_row.addStretch(1)
            b_row.addWidget(pick_bulk)
            b_row.addWidget(view_bulk)
            b_row.addStretch(1)
            bl.addWidget(bt)
            bl.addWidget(bd)
            bl.addLayout(b_row)
            cur_idx = self.sub_stack.currentIndex()
            old = self.sub_stack.widget(1)
            if old is not None:
                self.sub_stack.removeWidget(old)
                old.hide()
                old.deleteLater()
            self.sub_stack.insertWidget(1, bulk_w)
            if cur_idx >= 0:
                self.sub_stack.setCurrentIndex(cur_idx)
            self.bulk_w = bulk_w
            self._bulk_w = bulk_w
            self._bulk_built = True
            return bulk_w
        finally:
            self._lazy_building_capture = False

    def _ensure_tor_built(self) -> QWidget | None:
        if self.__dict__.get("_tor_built"):
            return self.__dict__.get("tor_w")
        if self.__dict__.get("_shut") or self.__dict__.get("_lazy_building_capture"):
            return None
        if "sub_stack" not in self.__dict__:
            return None
        self._lazy_building_capture = True
        try:
            tor_w = QWidget(self.sub_stack)
            tl = QVBoxLayout(tor_w)
            tl.setContentsMargins(16, 28, 16, 28)
            tl.setSpacing(12)
            tl.setAlignment(Qt.AlignCenter)
            tt = QLabel("导入种子", tor_w)
            tt.setProperty("role", "section")
            tt.setAlignment(Qt.AlignCenter)
            td = QLabel("", tor_w)
            td.setProperty("role", "muted")
            td.setAlignment(Qt.AlignCenter)
            self._bt_desc_lbl = td
            pick_tor = QPushButton("选择 .torrent 种子文件…", tor_w)
            pick_tor.setProperty("tier", "primary")
            pick_tor.setCursor(Qt.PointingHandCursor)
            pick_tor.clicked.connect(self.pick_torrent_files)
            self._pick_tor_btn = pick_tor
            tl.addWidget(tt)
            tl.addWidget(td)
            tl.addWidget(pick_tor, 0, Qt.AlignCenter)
            cur_idx = self.sub_stack.currentIndex()
            old = self.sub_stack.widget(2)
            if old is not None:
                self.sub_stack.removeWidget(old)
                old.hide()
                old.deleteLater()
            self.sub_stack.insertWidget(2, tor_w)
            if cur_idx >= 0:
                self.sub_stack.setCurrentIndex(cur_idx)
            self.tor_w = tor_w
            self._tor_w = tor_w
            self._tor_built = True
            self.refresh_bt_state()
            return tor_w
        finally:
            self._lazy_building_capture = False

    def __getattr__(self, name: str) -> Any:
        if (
            name in _LAZY_CAPTURE_ATTRS
            and not self.__dict__.get("_shut", False)
            and not self.__dict__.get("_lazy_building_capture", False)
            and "sub_stack" in self.__dict__
        ):
            if name in ("tor_w", "_tor_w", "_bt_desc_lbl", "_pick_tor_btn"):
                self._ensure_tor_built()
            else:
                self._ensure_bulk_built()
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def refresh_bt_state(self) -> None:
        if "_bt_desc_lbl" not in self.__dict__ and "_pick_tor_btn" not in self.__dict__:
            return
        on = bool(bt_enabled())
        desc_lbl = self.__dict__.get("_bt_desc_lbl")
        if desc_lbl is not None and is_qt_valid(desc_lbl):
            desc_lbl.setText(
                "已启用 BT，导入种子后加入下载。"
                if on else "BT 未开启，可在控制中心开启，或复制磁力给外部客户端。"
            )
        pick_btn = self.__dict__.get("_pick_tor_btn")
        if pick_btn is not None and is_qt_valid(pick_btn):
            pick_btn.setEnabled(on)

    # ------------------------------------------------------------------ Right Column Live Queue & Recent Dock
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._dock_dirty and not self._shut:
            self._refresh_right_dock()

    def hideEvent(self, event) -> None:  # noqa: N802
        if self._probe_worker is not None or self._probe_timer.isActive():
            self._cancel_intent_probe()
        if self._batch_probe_worker is not None:
            self._cancel_batch_probe()
        if self._queue_refresh_timer.isActive():
            self._queue_refresh_timer.stop()
            self._dock_dirty = True
        super().hideEvent(event)

    def _schedule_right_dock_refresh(self) -> None:
        if self._shut:
            return
        if not self.isVisible():
            self._dock_dirty = True
            if self._queue_refresh_timer.isActive():
                self._queue_refresh_timer.stop()
            return
        if not self._queue_refresh_timer.isActive():
            self._queue_refresh_timer.start()

    def _clear_layout(self, lay: QVBoxLayout) -> None:
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _toggle_global_pause(self) -> None:
        sched = getattr(self._host, "sched", None)
        if sched is not None and hasattr(sched, "pause_all"):
            if bool(getattr(sched, "paused", False)):
                info = sched.resume_all()
                if hasattr(self._host, "set_paused"):
                    self._host.set_paused(False)
                self._host.toast_requested.emit(sched.format_resume_all_message(info))
            else:
                info = sched.pause_all()
                if hasattr(self._host, "set_paused"):
                    self._host.set_paused(True)
                self._host.toast_requested.emit(sched.format_pause_all_message(info))
        elif hasattr(self._host, "toggle_paused"):
            paused = self._host.toggle_paused()
            self._host.toast_requested.emit("已暂停排队调度" if paused else "已恢复排队调度")
        self._refresh_right_dock()

    def _retry_failed_tasks(self) -> None:
        if hasattr(self._host, "retry_all_failed"):
            n = int(self._host.retry_all_failed() or 0)
            if n:
                self._host.toast_requested.emit(f"已重试 {n} 个任务")
            else:
                self._host.toast_requested.emit("没有待重试的任务")
        self._refresh_right_dock()

    def _open_folder(self, folder: str) -> None:
        target = str(folder or "").strip()
        if not target:
            target = str(getattr(self._host.s, "out_dir", "") or "").strip()
        if not target:
            return
        if os.path.isfile(target):
            target = os.path.dirname(target)
        if not os.path.exists(target):
            try:
                os.makedirs(target, exist_ok=True)
            except OSError:
                pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _refresh_right_dock(self) -> None:
        if self._shut or not hasattr(self, "_queue_rows_lay"):
            return
        if not self.isVisible():
            self._dock_dirty = True
            return
        self._dock_dirty = False
        self._refresh_live_queue_card()
        self._refresh_recent_done_card()

    def _create_queue_row_slot(self) -> dict:
        row = QFrame(self._queue_rows_host)
        row.setFrameShape(QFrame.NoFrame)
        outer = QVBoxLayout(row)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        div = QFrame(row)
        div.setObjectName("studioDialogDivider")
        div.setFixedHeight(1)
        outer.addWidget(div)

        rl = QVBoxLayout()
        rl.setContentsMargins(2, 9, 2, 9)
        rl.setSpacing(5)

        top = QHBoxLayout()
        top.setSpacing(6)
        t_lbl = QLabel(row)
        t_lbl.setTextFormat(Qt.PlainText)
        st_badge = StatusBadge("", "muted", row)
        top.addWidget(t_lbl, 1)
        top.addWidget(st_badge)
        rl.addLayout(top)

        bar = QProgressBar(row)
        bar.setRange(0, 100)
        bar.setValue(0)
        bar.setTextVisible(False)
        bar.setStyleSheet(self._progress_bar_qss())
        self._queue_bars.append(bar)
        rl.addWidget(bar)

        bot = QHBoxLayout()
        bot.setSpacing(8)
        l_lbl = QLabel("", row)
        l_lbl.setTextFormat(Qt.PlainText)
        l_lbl.setProperty("role", "muted")
        r_lbl = QLabel("", row)
        r_lbl.setTextFormat(Qt.PlainText)
        r_lbl.setFont(mono_font(8.5, bold=True))
        r_lbl.setProperty("role", "muted")
        bot.addWidget(l_lbl, 1)
        bot.addWidget(r_lbl)
        rl.addLayout(bot)
        outer.addLayout(rl)

        self._queue_rows_lay.addWidget(row)
        return {
            "frame": row,
            "divider": div,
            "title_lbl": t_lbl,
            "badge": st_badge,
            "bar": bar,
            "left_lbl": l_lbl,
            "right_lbl": r_lbl,
            "last_sig": None,
            "last_role": "muted",
            "last_title": None,
            "last_tip": None,
            "last_badge": None,
            "last_pct": -1,
            "last_left": None,
            "last_right": None,
        }

    def _refresh_live_queue_card(self) -> None:
        sched = getattr(self._host, "sched", None)
        paused = bool(getattr(sched, "paused", False)) if sched is not None else False
        tasks = list(getattr(sched, "tasks", {}).values()) if sched is not None else []
        running_n = sum(1 for t in tasks if getattr(t, "status", "") == RUNNING)
        queued_n = sum(1 for t in tasks if getattr(t, "status", "") == QUEUED)
        failed_n = sum(
            1 for t in tasks
            if getattr(t, "status", "") in (FAILED, NEED_LOGIN, NEED_VERIFY)
        )
        total_fn = getattr(sched, "total_speed", None) if sched is not None else None
        total_speed = float(total_fn()) if callable(total_fn) else sum(
            float(getattr(t, "speed", 0) or 0) for t in tasks if getattr(t, "status", "") == RUNNING
        )
        header_sig = (paused, running_n, queued_n, failed_n, len(tasks), int(total_speed))

        # Prioritize active/queued/paused/failed, then recent done; cap at 8 rows
        ranked = sorted(
            tasks,
            key=lambda t: (
                _QUEUE_STATUS_ORDER.get(getattr(t, "status", ""), 9),
                -float(getattr(t, "ended", 0.0) or getattr(t, "started", 0.0) or getattr(t, "order", 0) or 0),
            ),
        )
        visible_tasks = ranked[:8]

        row_entries: list[tuple] = []
        for st in visible_tasks:
            st_code = getattr(st, "status", QUEUED)
            st_role = _STATUS_ROLE_MAP.get(st_code, "muted")
            st_badge_txt = status_label(st) or str(st_code)
            title_raw = _human_task_title(st)
            url_tip = str(getattr(getattr(st, "spec", None), "url", "") or "")

            cur_done = int(getattr(st, "cur_done", 0) or 0)
            cur_total = int(getattr(st, "cur_total", 0) or 0)
            items_done = int(getattr(st, "done", 0) or 0)
            items_total = int(getattr(st, "total", 0) or 0)
            pct = 0
            if st_code == DONE:
                pct = 100
            elif cur_total > 0:
                pct = max(0, min(100, int(cur_done * 100 / cur_total)))
            elif items_total > 0:
                pct = max(0, min(100, int(items_done * 100 / items_total)))

            spd = float(getattr(st, "speed", 0) or 0)
            msg = str(getattr(st, "message", "") or "").strip()
            if st_code == RUNNING:
                detail_parts = []
                if cur_total > 0:
                    detail_parts.append(f"{fmt_bytes(cur_done)} / {fmt_bytes(cur_total)}")
                elif items_total > 0:
                    detail_parts.append(f"{items_done}/{items_total} 项")
                if spd > 0:
                    detail_parts.append(f"{fmt_bytes(int(spd))}/s")
                left_raw = " · ".join(detail_parts) or "下载中"
                right_txt = f"{pct}%"
                elide_left = False
            elif st_code == DONE:
                left_raw = msg or "已完成"
                right_txt = "100%"
                elide_left = False
            elif st_code in (FAILED, NEED_LOGIN, NEED_VERIFY):
                left_raw = msg or "下载失败，可重试或在传输中查看原因"
                right_txt = ""
                elide_left = True
            else:
                left_raw = msg or ("排队中" if st_code == QUEUED else "已暂停")
                right_txt = f"{pct}%" if pct > 0 else ""
                elide_left = False

            left_role = "err_strong" if st_code in (FAILED, NEED_LOGIN) else "muted"
            row_entries.append((
                getattr(st, "id", ""),
                title_raw,
                url_tip,
                st_badge_txt,
                st_role,
                pct,
                left_raw,
                elide_left,
                right_txt,
                left_role,
            ))

        live_sig = (header_sig, tuple(row_entries))
        if live_sig == self._last_live_queue_sig:
            return
        self._last_live_queue_sig = live_sig

        if header_sig != self._last_live_header_sig:
            self._last_live_header_sig = header_sig
            self._sync_pause_btn_icon()
            if running_n or queued_n:
                parts = []
                if running_n:
                    parts.append(f"{running_n} 进行中")
                if queued_n:
                    parts.append(f"{queued_n} 排队")
                self.queue_count_badge.set_badge(" · ".join(parts), "accent")
            elif failed_n:
                self.queue_count_badge.set_badge(f"{failed_n} 项待处理", "err")
            elif tasks:
                self.queue_count_badge.set_badge(f"{len(tasks)} 项记录", "ok")
            else:
                self.queue_count_badge.set_badge("空闲", "muted")

            self.queue_retry_btn.setText(f"重试失败 ({failed_n})" if failed_n else "重试失败")
            self.queue_retry_btn.setEnabled(failed_n > 0)
            self.queue_speed_lbl.setText(f"{fmt_bytes(int(total_speed))}/s" if total_speed > 0 else "0 B/s")

        if not row_entries:
            for slot in self._queue_row_slots:
                slot["frame"].hide()
            self._build_queue_idle_state()
            return

        if self._queue_idle_card is not None:
            self._queue_idle_card.hide()

        fm = QFontMetrics(self.font())
        while len(self._queue_row_slots) < len(row_entries):
            self._queue_row_slots.append(self._create_queue_row_slot())

        for idx, entry in enumerate(row_entries):
            slot = self._queue_row_slots[idx]
            slot["divider"].setVisible(idx > 0)
            slot["frame"].show()
            if slot["last_sig"] == entry:
                continue
            slot["last_sig"] = entry
            _tid, title_raw, url_tip, st_badge_txt, st_role, pct, left_raw, elide_left, right_txt, left_role = entry
            if slot["last_title"] != title_raw:
                slot["last_title"] = title_raw
                slot["title_lbl"].setText(fm.elidedText(title_raw, Qt.ElideRight, 240))
            if slot["last_tip"] != url_tip:
                slot["last_tip"] = url_tip
                slot["title_lbl"].setToolTip(url_tip)
            badge_key = (st_badge_txt, st_role)
            if slot["last_badge"] != badge_key:
                slot["last_badge"] = badge_key
                slot["badge"].set_badge(st_badge_txt, st_role)
            if slot["last_pct"] != pct:
                slot["last_pct"] = pct
                slot["bar"].setValue(pct)
            left_txt = fm.elidedText(left_raw, Qt.ElideRight, 240) if elide_left else left_raw
            if slot["last_left"] != left_txt:
                slot["last_left"] = left_txt
                slot["left_lbl"].setText(left_txt)
            if slot["last_role"] != left_role:
                slot["last_role"] = left_role
                slot["left_lbl"].setProperty("role", left_role)
                slot["left_lbl"].style().unpolish(slot["left_lbl"])
                slot["left_lbl"].style().polish(slot["left_lbl"])
            if slot["last_right"] != right_txt:
                slot["last_right"] = right_txt
                slot["right_lbl"].setText(right_txt)
                slot["right_lbl"].setVisible(bool(right_txt))

        for idx in range(len(row_entries), len(self._queue_row_slots)):
            self._queue_row_slots[idx]["frame"].hide()

    def _build_queue_idle_state(self) -> None:
        if self._queue_idle_card is not None:
            self._queue_idle_card.show()
            return
        idle = QFrame(self._queue_rows_host)
        idle.setFrameShape(QFrame.NoFrame)
        il = QHBoxLayout(idle)
        il.setContentsMargins(4, 18, 4, 18)
        il.setSpacing(8)
        il.setAlignment(Qt.AlignCenter)

        icon_lbl = QLabel(idle)
        icon_lbl.setPixmap(studio_theme.pixmap("inbox", "muted", 18))
        self._queue_idle_icon = icon_lbl
        h_t = QLabel("暂无运行中的任务", idle)
        h_t.setProperty("role", "muted")
        il.addWidget(icon_lbl)
        il.addWidget(h_t)

        self._queue_idle_card = idle
        self._queue_rows_lay.addWidget(idle)

    def _create_recent_row_slot(self) -> dict:
        row = QFrame(self._recent_done_host)
        row.setFrameShape(QFrame.NoFrame)
        outer = QVBoxLayout(row)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        div = QFrame(row)
        div.setObjectName("studioDialogDivider")
        div.setFixedHeight(1)
        outer.addWidget(div)

        rl = QHBoxLayout()
        rl.setContentsMargins(2, 8, 2, 8)
        rl.setSpacing(6)

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(1)
        t_lbl = QLabel("", row)
        t_lbl.setTextFormat(Qt.PlainText)
        sub_lbl = QLabel("", row)
        sub_lbl.setTextFormat(Qt.PlainText)
        sub_lbl.setProperty("role", "subtle")
        info_col.addWidget(t_lbl)
        info_col.addWidget(sub_lbl)
        rl.addLayout(info_col, 1)

        act_btn = QPushButton("填回链接", row)
        act_btn.setProperty("chrome", "tool")
        act_btn.setProperty("tier", "ghost")
        act_btn.setFixedHeight(26)
        act_btn.setCursor(Qt.PointingHandCursor)
        rl.addWidget(act_btn)
        outer.addLayout(rl)

        slot = {
            "frame": row,
            "divider": div,
            "title_lbl": t_lbl,
            "sub_lbl": sub_lbl,
            "act_btn": act_btn,
            "action_kind": "refill",
            "action_payload": "",
            "last_entry": None,
            "title_role": "",
        }

        def _on_action(_checked=False, s=slot) -> None:
            if s["action_kind"] == "refill" and s["action_payload"]:
                self._refill_recent(s["action_payload"])
            elif s["action_kind"] == "folder" and s["action_payload"]:
                self._open_folder(s["action_payload"])

        act_btn.clicked.connect(_on_action)
        self._recent_done_lay.addWidget(row)
        return slot

    def _refresh_recent_done_card(self) -> None:
        if not hasattr(self, "_recent_done_lay"):
            return

        sched = getattr(self._host, "sched", None)
        tasks = list(getattr(sched, "tasks", {}).values()) if sched is not None else []
        done_tasks = sorted(
            [t for t in tasks if getattr(t, "status", "") == DONE],
            key=lambda t: -float(getattr(t, "ended", 0.0) or getattr(t, "started", 0.0) or getattr(t, "order", 0) or 0),
        )[:4]

        total_items = len(done_tasks) + len(self._recent_inputs)
        entries: list[tuple] = []
        shown_urls: set[str] = set()
        for st in done_tasks:
            url = str(getattr(getattr(st, "spec", None), "url", "") or "").strip()
            if url:
                shown_urls.add(url)
            folder = str(getattr(st, "folder", "") or getattr(getattr(st, "spec", None), "out_dir", "") or "")
            plat_key = str(getattr(getattr(st, "spec", None), "platform", "") or "")
            plat_lbl = PF.label(plat_key) if PF.is_known(plat_key) else (plat_key or "已完成")
            entries.append(("done", _human_task_title(st), url, folder, plat_lbl))

        slots_left = max(0, 6 - len(done_tasks))
        for item in self._recent_inputs:
            if slots_left <= 0:
                break
            if item in shown_urls:
                continue
            slots_left -= 1
            entries.append(("input", item))

        recent_sig = (len(done_tasks), total_items, tuple(entries))
        if recent_sig == self._last_recent_done_sig:
            return
        self._last_recent_done_sig = recent_sig

        self.recent_done_badge.set_badge(f"{total_items} 条", "ok" if done_tasks else "muted")

        if total_items == 0:
            for slot in self._recent_row_slots:
                slot["frame"].hide()
            if self._recent_empty_lbl is None:
                empty_lbl = QLabel("暂无下载或链接记录", self._recent_done_host)
                empty_lbl.setProperty("role", "subtle")
                empty_lbl.setWordWrap(True)
                self._recent_empty_lbl = empty_lbl
                self._recent_done_lay.addWidget(empty_lbl)
            self._recent_empty_lbl.show()
            return

        if self._recent_empty_lbl is not None:
            self._recent_empty_lbl.hide()

        fm = QFontMetrics(self.font())
        while len(self._recent_row_slots) < len(entries):
            self._recent_row_slots.append(self._create_recent_row_slot())

        for idx, entry in enumerate(entries):
            slot = self._recent_row_slots[idx]
            slot["divider"].setVisible(idx > 0)
            slot["frame"].show()
            if slot["last_entry"] == entry:
                continue
            slot["last_entry"] = entry
            t_lbl = slot["title_lbl"]
            sub_lbl = slot["sub_lbl"]
            act_btn = slot["act_btn"]
            if entry[0] == "done":
                _kind, title_raw, url, folder, plat_lbl = entry
                t_lbl.setText(fm.elidedText(title_raw, Qt.ElideRight, 230))
                t_lbl.setToolTip(url or folder)
                if slot["title_role"] != "":
                    slot["title_role"] = ""
                    t_lbl.setProperty("role", "")
                    t_lbl.style().unpolish(t_lbl)
                    t_lbl.style().polish(t_lbl)
                sub_lbl.setText(f"{plat_lbl} · 已完成")
                sub_lbl.show()
                if url:
                    slot["action_kind"] = "refill"
                    slot["action_payload"] = url
                    act_btn.setText("填回链接")
                    act_btn.show()
                elif folder:
                    slot["action_kind"] = "folder"
                    slot["action_payload"] = folder
                    act_btn.setText("定位位置")
                    act_btn.show()
                else:
                    slot["action_kind"] = ""
                    slot["action_payload"] = ""
                    act_btn.hide()
            else:
                _kind, item = entry
                t_lbl.setText(fm.elidedText(item, Qt.ElideRight, 230))
                t_lbl.setToolTip(item)
                if slot["title_role"] != "muted":
                    slot["title_role"] = "muted"
                    t_lbl.setProperty("role", "muted")
                    t_lbl.style().unpolish(t_lbl)
                    t_lbl.style().polish(t_lbl)
                sub_lbl.hide()
                slot["action_kind"] = "refill"
                slot["action_payload"] = item
                act_btn.setText("填回链接")
                act_btn.show()

        for idx in range(len(entries), len(self._recent_row_slots)):
            self._recent_row_slots[idx]["frame"].hide()

    # ------------------------------------------------------------------ Live Link Input & Intent Probe
    @property
    def is_probing(self) -> bool:
        return bool(
            not self._shut
            and (
                self._probe_worker is not None
                or self._probe_timer.isActive()
                or self._batch_probe_worker is not None
            )
        )

    def _sync_probe_loading_ui(self) -> None:
        row = getattr(self, "probe_loading_row", None)
        if row is None:
            return
        if self.is_probing:
            row.show()
        else:
            row.hide()

    def cancel_active_probe(self) -> None:
        was_single = self._probe_worker is not None or self._probe_timer.isActive()
        was_batch = self._batch_probe_worker is not None
        self._cancel_intent_probe()
        self._cancel_batch_probe()
        if was_single and not self._shut:
            self.probe_detail_lbl.setProperty("role", "muted")
            self.probe_detail_lbl.style().unpolish(self.probe_detail_lbl)
            self.probe_detail_lbl.style().polish(self.probe_detail_lbl)
            self.probe_detail_lbl.setText("已取消链接探测")
            self.probe_detail_lbl.show()
        if was_batch and not self._shut:
            self.batch_summary_lbl.setText("已取消批量验活")
            self.batch_probe_bar.show()

    def _on_link_text_changed(self) -> None:
        if not self._applying_batch_edit:
            if self._probe_worker is not None or self._probe_timer.isActive():
                self._cancel_intent_probe()
            if self._batch_probe_worker is not None:
                self._cancel_batch_probe()
            if self._pending_smart_mode == "pasted":
                self._pending_smart_paste = []
                self._pending_smart_mode = ""
                self._smart_paste_raw_backup = ""
                self.smart_paste_bar.hide()
        if len(self.link_edit.toPlainText()) <= 16_384:
            self._update_line_count_badge()
        self._preview_timer.start()

    def batch_preview(self) -> BatchUrlPreview:
        """Return the latest mixed-prose batch URL preview snapshot."""
        return self._last_batch_preview

    def _update_line_count_badge(self, link_count: int | None = None) -> None:
        raw = self.link_edit.toPlainText()
        non_empty = [ln for ln in raw.splitlines() if ln.strip()]
        n_lines = len(non_empty)
        preview = summarize_mixed_batch_urls(raw)
        self._last_batch_preview = preview
        if hasattr(self, "batch_preview_badge"):
            if preview.unique_count > 0:
                role = "ok" if preview.duplicate_count == 0 else "accent"
                self.batch_preview_badge.set_badge(preview.badge_text, role)
                self.batch_preview_badge.show()
            else:
                self.batch_preview_badge.setText("")
                self.batch_preview_badge.hide()
        eff_count = preview.unique_count if preview.unique_count > 0 else link_count
        if n_lines == 0:
            self.line_count_badge.set_badge("0 行", "muted")
        elif eff_count is not None and eff_count > 0:
            self.line_count_badge.set_badge(f"{n_lines} 行 · {eff_count} 链接", "ok")
        else:
            self.line_count_badge.set_badge(f"{n_lines} 行", "accent")

    def _cancel_intent_probe(self) -> None:
        self._probe_timer.stop()
        self._probe_gen += 1
        self._probe_target = ""
        probe_wk = self._probe_worker
        self._probe_worker = None
        if probe_wk is not None:
            from ..qthreads import disconnect_all, release

            probe_wk.cancel()
            disconnect_all(probe_wk.done)
            release(probe_wk)
        self._sync_probe_loading_ui()

    def _reset_probe_detail(self) -> None:
        self.probe_detail_lbl.clear()
        self.probe_detail_lbl.setProperty("role", "muted")
        self.probe_detail_lbl.style().unpolish(self.probe_detail_lbl)
        self.probe_detail_lbl.style().polish(self.probe_detail_lbl)
        self.probe_detail_lbl.hide()

    def start_intent_probe_now(self) -> int:
        """Start link metadata probing immediately and return the active generation token."""
        if self._shut:
            return self._probe_gen
        raw = self.link_edit.toPlainText().strip()
        if not raw:
            return self._probe_gen
        self._probe_timer.stop()
        self._probe_target = raw
        self.recog_frame.show()
        self.recog_collapsible.set_expanded(True)
        self._start_intent_probe()
        return self._probe_gen

    def _start_intent_probe(self) -> None:
        if self._shut:
            self._sync_probe_loading_ui()
            return
        target = self._probe_target
        if not target or target != self.link_edit.toPlainText().strip():
            self._sync_probe_loading_ui()
            return
        from ..qthreads import FnWorker

        self._probe_gen += 1
        gen = self._probe_gen
        settings_obj = getattr(self._host, "s", None)
        custom_fn = self._probe_fn

        def _run(stop):
            if custom_fn is not None:
                try:
                    sig = inspect.signature(custom_fn)
                    kwargs = {}
                    if "settings" in sig.parameters:
                        kwargs["settings"] = settings_obj
                    if "stop" in sig.parameters:
                        kwargs["stop"] = stop
                    return custom_fn(target, **kwargs)
                except (TypeError, ValueError):
                    return custom_fn(target)
            from ...core.intent_probe import probe_input_intent

            return probe_input_intent(target, settings=settings_obj, stop=stop)

        probe_wk = FnWorker(_run, abandon=True)
        self._probe_worker = probe_wk
        self._sync_probe_loading_ui()
        QObject.connect(
            probe_wk,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, t=target, wk=probe_wk: self._on_intent_probe_done(g, t, res, err, wk),
            Qt.QueuedConnection,
        )
        probe_wk.start()

    def _on_intent_probe_done(self, gen: int, target: str, res: object, err: object, probe_wk) -> None:
        from ..qthreads import release

        release(probe_wk)
        if not is_qt_valid(self):
            return
        if self._probe_worker is probe_wk:
            self._probe_worker = None
        self._sync_probe_loading_ui()
        if self._shut or gen != self._probe_gen or target != self.link_edit.toPlainText().strip():
            return
        if err or res is None:
            self._reset_probe_detail()
            return
        badge_text = str(getattr(res, "badge_text", "") or "")
        badge_tone = str(getattr(res, "badge_tone", "") or "ok")
        if badge_text:
            self.recog_badge.set_badge(badge_text, badge_tone)

        dead_alert = bool(getattr(res, "dead_alert", False))
        quota_warning = str(getattr(res, "quota_warning", "") or "")
        detail = str(getattr(res, "detail_line", "") or "")
        if dead_alert and not detail:
            detail = "该分享已被取消或失效"
        elif quota_warning and not detail:
            detail = f"{quota_warning}"
        role = "danger" if dead_alert else ("warn" if quota_warning else "muted")
        self.probe_detail_lbl.setProperty("role", role)
        self.probe_detail_lbl.style().unpolish(self.probe_detail_lbl)
        self.probe_detail_lbl.style().polish(self.probe_detail_lbl)
        if detail:
            self.probe_detail_lbl.setText(detail)
            self.probe_detail_lbl.show()
        else:
            self.probe_detail_lbl.hide()

        if getattr(res, "is_netdisk", False):
            plat = str(getattr(res, "platform", "") or "")
            resolved_url = str(getattr(res, "resolved_url", "") or "")
            code = str(getattr(res, "access_code", "") or "").strip()
            if plat in ALL_NETDISK_SET:
                self.pwd_edit.show()
                if resolved_url and not self._pick_share_url:
                    self._pick_share_url = resolved_url
                    self.pick_files_btn.setText("预览选文件…")
                    self.pick_files_btn.show()
                if plat in CORE_LOGIN_NETDISK_KEYS or (plat in LOGIN_PROMPT_NETDISK_KEYS and PF.is_known(plat) and PF.info(plat).login):
                    self._login_plat = plat
                    has_ck = self._platform_has_login(plat)
                    lbl = PF.label(plat) if PF.is_known(plat) else plat
                    self.login_btn.setText("已登录" if has_ck else f"登录 {lbl}")
                    self.login_btn.show()
            if code and (not self.pwd_edit.text().strip() or self.pwd_edit.text().strip() == self._auto_pwd):
                self._auto_pwd = code
                self.pwd_edit.setText(code)

    def _platform_has_login(self, plat: str) -> bool:
        from ...core import cookies as _ck

        s = self._host.s
        if s.cookie_spec(plat):
            return True
        choice = s.cookie_choice(plat) if hasattr(s, "cookie_choice") else None
        mode = getattr(choice, "mode", "") if choice is not None else ""
        return mode != "none" and _ck.has_token_login(plat)

    @staticmethod
    def _friendly_platform_label(plat: str) -> str:
        if plat == "unknown":
            return "网页链接"
        return PF.label(plat) if PF.is_known(plat) else plat

    def _cancel_dup_scan_worker(self) -> None:
        self._dup_scan_gen += 1
        wk = self._dup_scan_worker
        self._dup_scan_worker = None
        if wk is not None:
            from ..qthreads import disconnect_all, release

            wk.cancel()
            disconnect_all(wk.done)
            release(wk)

    def shutdown(self) -> None:
        self._shut = True
        self._cancel_intent_probe()
        self._cancel_batch_probe()
        self._cancel_dup_scan_worker()
        for wk_set in (self._submit_dup_workers, self._qr_workers):
            for wk in list(wk_set):
                wk_set.discard(wk)
                try:
                    from ..qthreads import disconnect_all, release

                    wk.cancel()
                    disconnect_all(wk.done)
                    release(wk)
                except Exception:
                    pass
        self._queue_refresh_timer.stop()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass
        else:
            try:
                studio_theme.theme_changed.disconnect(self._refresh_chip_styles)
            except Exception:
                pass
        try:
            if hasattr(self._host, "tasks_updated"):
                self._host.tasks_updated.disconnect(self._schedule_right_dock_refresh)
            if hasattr(self._host, "status_changed"):
                self._host.status_changed.disconnect(self._schedule_right_dock_refresh)
        except Exception:
            pass
        try:
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.dataChanged.disconnect(self._on_clipboard_changed)
        except Exception:
            pass

    def _choose_yt_subtitles(self) -> None:
        if not self._yt_sub_url:
            return
        from ...core.youtube_subtitles import video_id
        from ..youtube_subtitles_dialog import YouTubeSubtitlesDialog

        vid = video_id(self._yt_sub_url)
        dlg = YouTubeSubtitlesDialog(
            self._yt_sub_url,
            self,
            selected=self._yt_sub_choice,
            current_video=lambda: vid,
            proxy=self._host.s.proxy_for("youtube"),
        )
        if dlg.exec():
            self._yt_sub_choice = dlg.choice
            n = len(dlg.choice["tracks"]) if dlg.choice else 0
            self.yt_sub_btn.setText(f"YouTube 字幕：{n} 项" if n else "YouTube 字幕：不下载")
        dlg.shutdown()
        dlg.deleteLater()

    def _on_mode(self, key: str) -> None:
        idx = {"links": 0, "bulk": 1, "torrent": 2}.get(key, 0)
        if idx == 1:
            self._ensure_bulk_built()
        elif idx == 2:
            self._ensure_tor_built()
        self.sub_stack.setCurrentIndex(idx)

    def _toggle_clipboard_watch(self, on: bool) -> None:
        self._host.s.watch_clipboard = bool(on)
        try:
            self._host.s.save()
        except Exception:
            pass

    def _surface_smart_paste_chip(
        self,
        pairs: list[tuple[str, str]],
        *,
        mode: str,
        raw_backup: str = "",
    ) -> None:
        if not pairs or self._shut:
            return
        n_links = len(pairs)
        n_pwds = sum(1 for _u, p in pairs if p)
        pwd_note = f" · 含 {n_pwds} 个提取码" if n_pwds else ""
        if mode == "clipboard":
            self.smart_paste_badge.set_badge("剪贴板提取", "accent")
            self.smart_paste_lbl.setText(f"检测到 {n_links} 条分享链接{pwd_note}")
            self.smart_paste_apply_btn.setText("填入链接")
            self.smart_paste_apply_btn.show()
            self.smart_paste_restore_btn.hide()
            self.smart_paste_dismiss_btn.setText("忽略")
        elif mode == "cleanup":
            self.smart_paste_badge.set_badge("提取确认", "accent")
            self.smart_paste_lbl.setText(f"已从分享文案提取 {n_links} 条链接{pwd_note}")
            self.smart_paste_apply_btn.setText("清理并填入")
            self.smart_paste_apply_btn.show()
            self.smart_paste_restore_btn.hide()
            self.smart_paste_dismiss_btn.setText("忽略")
        else:
            self.smart_paste_badge.set_badge("已清理粘贴", "ok")
            self.smart_paste_lbl.setText(f"已提取 {n_links} 条链接{pwd_note}")
            self.smart_paste_apply_btn.hide()
            self.smart_paste_restore_btn.setVisible(bool(raw_backup))
            self.smart_paste_dismiss_btn.setText("收起")
        self._pending_smart_paste = list(pairs)
        self._pending_smart_mode = mode
        self._smart_paste_raw_backup = raw_backup
        self._smart_paste_prompt_count += 1
        self.smart_paste_bar.show()

    def apply_smart_paste(self) -> int:
        """Apply pending smart-extracted (url, passcode) pairs into link_edit without modal popups."""
        pairs = list(self._pending_smart_paste)
        mode = self._pending_smart_mode
        if not pairs:
            self.smart_paste_bar.hide()
            return 0
        if mode == "cleanup":
            block = format_smart_paste_links(pairs)
            self._pending_smart_paste = []
            self._pending_smart_mode = ""
            self._smart_paste_raw_backup = ""
            self.smart_paste_bar.hide()
            self.link_edit.setPlainText(block)
            self._refresh_analysis()
            return len(pairs)
        cur = self.link_edit.toPlainText().strip()
        fresh = [(u, p) for u, p in pairs if u not in cur]
        block = format_smart_paste_links(fresh)
        self._pending_smart_paste = []
        self._pending_smart_mode = ""
        self._smart_paste_raw_backup = ""
        self.smart_paste_bar.hide()
        if block:
            self.link_edit.setPlainText((cur + "\n" + block).strip() if cur else block)
            self._refresh_analysis()
            self._host.toast_requested.emit(f"已填入 {len(fresh)} 条提取链接")
            return len(fresh)
        return 0

    def restore_smart_paste_raw(self) -> None:
        raw_backup = self._smart_paste_raw_backup
        self._pending_smart_paste = []
        self._pending_smart_mode = ""
        self._smart_paste_raw_backup = ""
        self.smart_paste_bar.hide()
        if raw_backup:
            self._dismissed_inline_noise_sig = raw_backup.strip()
            self.link_edit.setPlainText(raw_backup)
            self._refresh_analysis()

    def dismiss_smart_paste(self) -> None:
        if self._pending_smart_mode == "clipboard" and self._pending_smart_paste:
            sig = tuple(self._pending_smart_paste)
            self._last_clip_sig = sig
            self._seen_clip_sigs.add(sig)
        elif self._pending_smart_mode == "cleanup":
            self._dismissed_inline_noise_sig = self.link_edit.toPlainText().strip()
        self._pending_smart_paste = []
        self._pending_smart_mode = ""
        self._smart_paste_raw_backup = ""
        self.smart_paste_bar.hide()

    @staticmethod
    def _clip_digest(text: str) -> bytes:
        return hashlib.blake2s(text.encode("utf-8", errors="replace"), digest_size=16).digest()

    def _on_clipboard_changed(self) -> None:
        if self._shut or not self.clip_watch_cb.isChecked():
            return
        cb = QGuiApplication.clipboard()
        if cb is None:
            return
        md = cb.mimeData()
        if md is None or not md.hasText():
            return
        raw_text = md.text() or ""
        if len(raw_text) > _MAX_CLIPBOARD_WATCH_CHARS:
            return
        text = raw_text.strip()
        if not text:
            return
        digest = self._clip_digest(text)
        if digest == self._last_clip:
            return
        pairs = extract_smart_paste_links(text)
        if not pairs:
            self._last_clip = digest
            return
        sig = tuple(pairs)
        if sig == self._last_clip_sig or sig in self._seen_clip_sigs:
            self._last_clip = digest
            return
        self._last_clip = digest
        self._last_clip_sig = sig
        if len(self._seen_clip_sigs) >= 64:
            self._seen_clip_sigs.clear()
        self._seen_clip_sigs.add(sig)
        cur = self.link_edit.toPlainText()
        fresh = [(u, p) for u, p in pairs if u not in cur]
        if not fresh:
            return
        self._surface_smart_paste_chip(fresh, mode="clipboard")

    def paste_clipboard(self) -> None:
        cb = QGuiApplication.clipboard()
        md = cb.mimeData()
        files = [u.toLocalFile() for u in md.urls() if u.isLocalFile()] if md is not None and md.hasUrls() else []
        if files:
            self.handle_dropped_files(files)
            return
        if md is not None and md.hasImage():
            img = md.imageData()
            if isinstance(img, QImage) and not img.isNull():
                self.handle_dropped_image(img)
                return
        txt = (cb.text() or "").strip()
        if not txt:
            self._host.toast_requested.emit("剪贴板没有可用的文本、链接或二维码")
            return
        cur = self.link_edit.toPlainText().strip()
        pairs = extract_smart_paste_links(txt)
        if pairs and _has_share_copy_noise(txt):
            clean_block = format_smart_paste_links(pairs)
            raw_backup = (cur + "\n" + txt).strip() if cur else txt
            merged = (cur + "\n" + clean_block).strip() if cur else clean_block
            self._last_clip = self._clip_digest(txt)
            self._last_clip_sig = tuple(pairs)
            self._seen_clip_sigs.add(self._last_clip_sig)
            self._dismissed_inline_noise_sig = ""
            self.link_edit.setPlainText(merged)
            self._surface_smart_paste_chip(pairs, mode="pasted", raw_backup=raw_backup)
            return
        self.link_edit.setPlainText((cur + "\n" + txt).strip() if cur else txt)

    def _on_submit_dups_done(self, wk_or_res: object, res_or_err: object, err_or_wk: object = None) -> None:
        from PySide6.QtCore import QThread
        from ..qthreads import release

        if isinstance(err_or_wk, QThread) and not isinstance(wk_or_res, QThread):
            res, err, w = wk_or_res, res_or_err, err_or_wk
        else:
            w, res, err = wk_or_res, res_or_err, err_or_wk
        release(w)  # type: ignore[arg-type]
        if not is_qt_valid(self):
            return
        self._submit_dup_workers.discard(w)
        if self._shut or err or not res:
            return
        if is_qt_valid(getattr(self, "_host", None)):
            first = res[0] if isinstance(res, (list, tuple)) and res else None
            if first is not None:
                self._host.toast_requested.emit(f"下载目录已有同名文件「{first.name}」，任务仍已加入")

    def _on_qr_image_decoded(self, wk, res: object, err: object) -> None:
        from ..qthreads import release

        release(wk)
        if not is_qt_valid(self):
            return
        self._qr_workers.discard(wk)
        if self._shut or not is_qt_valid(getattr(self, "link_edit", None)):
            return
        payloads = tuple(res or ()) if not err else ()
        if not payloads:
            if is_qt_valid(getattr(self, "_host", None)):
                self._host.toast_requested.emit("图片中没有可识别的二维码")
            return
        block = "\n".join(payloads)
        cur = self.link_edit.toPlainText().strip()
        self.link_edit.setPlainText((cur + "\n" + block).strip() if cur else block)
        if is_qt_valid(getattr(self, "_host", None)):
            self._host.toast_requested.emit(f"离线识别到 {len(payloads)} 条二维码链接")

    def _on_qr_files_decoded(self, wk, image_count: int, res: object, err: object) -> None:
        from ..qthreads import release

        release(wk)
        if not is_qt_valid(self):
            return
        self._qr_workers.discard(wk)
        if self._shut or not is_qt_valid(getattr(self, "link_edit", None)):
            return
        payloads = tuple(res or ()) if not err else ()
        if payloads:
            block = "\n".join(payloads)
            cur = self.link_edit.toPlainText().strip()
            self.link_edit.setPlainText((cur + "\n" + block).strip() if cur else block)
            if is_qt_valid(getattr(self, "_host", None)):
                self._host.toast_requested.emit(f"已从 {image_count} 张图片中离线识别 {len(payloads)} 条链接")
        elif is_qt_valid(getattr(self, "_host", None)):
            self._host.toast_requested.emit("图片中未识别出有效二维码")

    def handle_dropped_image(self, image) -> int:
        if self._shut:
            return 0
        if isinstance(image, QImage):
            if image.isNull():
                self._host.toast_requested.emit("图片中没有可识别的二维码")
                return 0
            img_arg: object = image
        elif isinstance(image, (bytes, bytearray, str)):
            img_arg = bytes(image) if isinstance(image, bytearray) else image
        else:
            self._host.toast_requested.emit("图片中没有可识别的二维码")
            return 0
        payloads = _resolve_lazy_export("decode_qr_image")(img_arg)
        if not payloads:
            self._host.toast_requested.emit("图片中未识别出有效二维码")
            return 0
        cur = self.link_edit.toPlainText().strip()
        block = "\n".join(payloads)
        self.link_edit.setPlainText((cur + "\n" + block).strip() if cur else block)
        self._host.toast_requested.emit(f"已从图片中离线识别 {len(payloads)} 条链接")
        return len(payloads)

    def handle_dropped_files(self, paths: list[str]) -> None:
        torrents = [p for p in paths if str(p).lower().endswith(".torrent")]
        lists = [p for p in paths if str(p).lower().endswith((".txt", ".csv"))]
        images = [p for p in paths if _resolve_lazy_export("is_image_file")(p)]
        if torrents:
            a, d, errs = self._host.import_torrents(torrents)
            self._host.toast_requested.emit(f"种子导入：新增 {a}，重复 {d}" + (f"（{errs[0]}）" if errs else ""))
            if a:
                self.submitted.emit()
        if lists:
            n = self._host.import_bulk_files(lists)
            if n:
                self.open_bulk_batches_requested.emit()
        if images and not self._shut:
            from ..qthreads import FnWorker

            img_paths = list(images)

            def _work(_stop):
                return _resolve_lazy_export("extract_qr_payloads_from_files")(img_paths)

            wk = FnWorker(_work, abandon=True)
            self._qr_workers.add(wk)
            QObject.connect(
                wk,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda res, err, w=wk, n_imgs=len(img_paths): self._on_qr_files_decoded(w, n_imgs, res, err),
                Qt.QueuedConnection,
            )
            wk.start()

    def pick_qr_images(self) -> None:
        ext_pat = " ".join(f"*{ext}" for ext in sorted(_resolve_lazy_export("IMAGE_EXTENSIONS")))
        paths, _ = QFileDialog.getOpenFileNames(self, "选择包含分享二维码的图片", "", f"图片文件 ({ext_pat})")
        if paths:
            self.handle_dropped_files(paths)

    def pick_bulk_file(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择链接列表文件", "", "链接文件 (*.txt *.csv)")
        if paths:
            self.handle_dropped_files(paths)

    def pick_torrent_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择种子文件", "", "种子文件 (*.torrent)")
        if paths:
            self.handle_dropped_files(paths)

    def _show_no_url_format_guidance(self, *, emit_toast: bool = False) -> None:
        self.preadmit_badge.hide()
        self.recog_badge.set_badge("格式提示", "warn")
        self.recog_lbl.setText(
            "未检测到有效链接：请每行粘贴 https://… 网址或 magnet:?… 磁力链接（网盘可附提取码）"
        )
        self.probe_detail_lbl.hide()
        self.pwd_edit.hide()
        self.login_btn.hide()
        self.pick_files_btn.hide()
        self.keep_free_btn.hide()
        self.batch_probe_btn.hide()
        self.scrape_web_btn.hide()
        self._scrape_target = ""
        self._pick_share_url = ""
        self._picked_fids = []
        self._yt_sub_url = ""
        self._yt_sub_choice = None
        self.yt_sub_btn.hide()
        self.recog_frame.show()
        self.recog_collapsible.set_expanded(True)
        if emit_toast:
            self._host.toast_requested.emit("未检测到有效链接，请粘贴 https:// 网址或磁力链接")

    def _refresh_analysis(self) -> None:
        self._cancel_intent_probe()
        self._reset_probe_detail()
        if not self._applying_batch_edit:
            self._reset_batch_probe_ui()
        text = self.link_edit.toPlainText().strip()
        if not text:
            self._update_line_count_badge(0)
            self.preadmit_badge.hide()
            self.batch_probe_btn.hide()
            self._reset_batch_probe_ui()
            if self._pending_smart_mode != "clipboard":
                self._pending_smart_paste = []
                self._pending_smart_mode = ""
                self._smart_paste_raw_backup = ""
                self.smart_paste_bar.hide()
            self.recog_collapsible.set_expanded(False)
            if not self.recog_collapsible.isVisible():
                self.recog_frame.hide()
            self._yt_sub_url = ""
            self._yt_sub_choice = None
            self.yt_sub_btn.hide()
            return
        info = self._host.analyse_text(text)
        count = int(info.get("count", 0))
        self._update_line_count_badge(count)
        plats = list(info.get("platforms") or ())
        cands = list(info.get("candidates") or ())
        if count == 0:
            self._show_no_url_format_guidance(emit_toast=False)
            return
        else:
            p0 = plats[0]
            label = self._friendly_platform_label(p0)
            unknown_cands = [c for c in cands if c.platform in ("unknown", "sites")]
            known_cands = [c for c in cands if c.platform not in ("unknown", "sites")]
            rule = PF.info(p0).naming if PF.is_known(p0) else ""
            desc = describe_path(str(self._host.s.out_dir or ""), rule)
            upwds = tuple(info.get("unpack_passwords") or ())
            up_hint = f" · 解压码: {', '.join(upwds[:2])}" if upwds else ""
            sem_s = str(info.get("semantic_summary") or "")
            sem_hint = f" · {sem_s}" if sem_s else ""
            if unknown_cands and not known_cands:
                self.recog_badge.set_badge(f"未知平台 · {count} 条", "warn")
                self.recog_lbl.setText(
                    f"未知平台网址（{count} 条网页链接）：非内置专配站点，将单独按通用网页媒体规则探测（动态页面可点「用网页嗅探」）"
                    f" · 保存模板：{desc.platform_rule or desc.raw}{up_hint}"
                )
            else:
                known_plats = [p for p in plats if p not in ("unknown", "sites")] or plats
                plat_labels = [self._friendly_platform_label(p) for p in known_plats[:4]]
                plat_summary = " / ".join(plat_labels) + (
                    f" 等 {len(known_plats)} 平台" if len(known_plats) > 4 else ""
                )
                unk_note = (
                    f"（另含 {len(unknown_cands)} 条未知平台网址单独按通用网页探测）"
                    if unknown_cands
                    else ""
                )
                self.recog_badge.set_badge(f"{count} 个链接", "ok")
                self.recog_lbl.setText(
                    f"识别平台：{plat_summary}{unk_note} · 保存模板：{desc.platform_rule or desc.raw}{up_hint}{sem_hint}"
                )
            scrape_url = next(
                (
                    c.url
                    for c in cands
                    if c.platform in ("unknown", "sites")
                    and str(getattr(c, "url", "") or "").lower().startswith(("http://", "https://"))
                ),
                "",
            )
            self._scrape_target = scrape_url
            self.scrape_web_btn.setVisible(bool(scrape_url))
            netdisk_cands = [c for c in cands if c.platform in ALL_NETDISK_SET]
            free_cands = [c for c in netdisk_cands if c.platform in LOGIN_FREE_PLATFORMS]
            login_cands = [c for c in netdisk_cands if c.platform not in LOGIN_FREE_PLATFORMS]
            self.keep_free_btn.setVisible(bool(free_cands and login_cands))
            self.batch_probe_btn.setVisible(len(netdisk_cands) >= 2)
            if info.get("needs_netdisk_code"):
                self.pwd_edit.show()
                if len(netdisk_cands) == 1:
                    self.pwd_edit.setPlaceholderText("网盘提取码")
                    c_nd = netdisk_cands[0]
                    c_excerpt = getattr(getattr(c_nd, "source", None), "excerpt", "") or ""
                    pwd = (
                        pwd_from_query(c_nd.url)
                        or pwd_from_query(c_nd.raw_url)
                        or text_pwd(c_excerpt)
                    )
                    cur_pwd = self.pwd_edit.text().strip()
                    if pwd and (not cur_pwd or cur_pwd == self._auto_pwd):
                        self._auto_pwd = pwd
                        self.pwd_edit.setText(pwd)
                    elif not pwd and self._auto_pwd and cur_pwd == self._auto_pwd:
                        self.pwd_edit.clear()
                        self._auto_pwd = ""
                    if netdisk_cands[0].url != self._pick_share_url:
                        self._pick_share_url = netdisk_cands[0].url
                        self._picked_fids = []
                        self.pick_files_btn.setText("预览选文件…")
                    self.pick_files_btn.show()
                else:
                    self.pwd_edit.setPlaceholderText("默认提取码（选填）")
                    if self._auto_pwd and self.pwd_edit.text().strip() == self._auto_pwd:
                        self.pwd_edit.clear()
                    self._auto_pwd = ""
                    self._pick_share_url = ""
                    self._picked_fids = []
                    self.pick_files_btn.hide()
                if p0 in CORE_LOGIN_NETDISK_KEYS or (p0 in LOGIN_PROMPT_NETDISK_KEYS and PF.is_known(p0) and PF.info(p0).login):
                    self._login_plat = p0
                    has_ck = self._platform_has_login(p0)
                    self.login_btn.setText("已登录" if has_ck else f"登录 {label}")
                    self.login_btn.show()
                else:
                    self.login_btn.hide()
            else:
                self.pwd_edit.hide()
                self.login_btn.hide()
                self.pick_files_btn.hide()
                self.keep_free_btn.hide()
                self._pick_share_url = ""
                self._picked_fids = []
                self._auto_pwd = ""

            if count == 1 and len(cands) == 1 and cands[0].platform == "youtube" and cands[0].kind == "single":
                from ...core.youtube_subtitles import video_id
                target_u = cands[0].url
                if video_id(target_u) != (self._yt_sub_choice or {}).get("video_id"):
                    self._yt_sub_choice = None
                    self.yt_sub_btn.setText("YouTube 字幕…")
                self._yt_sub_url = target_u
                self.yt_sub_btn.show()
            else:
                self._yt_sub_url = ""
                self._yt_sub_choice = None
                self.yt_sub_btn.hide()
            if count == 1 and len(cands) == 1 and not self._shut:
                from ...core import router as _router
                from ...core.share_extract import _NETDISK_PLATFORMS

                c0 = cands[0]
                eligible = (c0.platform in _NETDISK_PLATFORMS) or _router.is_short_url(c0.url)
                auto_ok = (
                    (self._probe_fn is not None)
                    or (os.environ.get("OG_INTENT_PROBE", "") == "1")
                    or (not os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("OG_INTENT_PROBE", "1") != "0")
                )
                if eligible and auto_ok:
                    self._probe_target = text
                    self.probe_detail_lbl.setText("正在检查链接和剩余空间")
                    self.probe_detail_lbl.show()
                    self._probe_timer.start()
                    self._sync_probe_loading_ui()
            self._refresh_preadmit_health(cands)
            if (
                _has_share_copy_noise(text)
                and text != self._dismissed_inline_noise_sig
                and self._pending_smart_mode not in ("clipboard", "pasted")
            ):
                pairs = extract_smart_paste_links(text)
                if pairs and format_smart_paste_links(pairs) != text:
                    if not (
                        self._pending_smart_mode == "cleanup"
                        and self._pending_smart_paste == pairs
                        and not self.smart_paste_bar.isHidden()
                    ):
                        self._surface_smart_paste_chip(pairs, mode="cleanup")
            elif self._pending_smart_mode == "cleanup" and not _has_share_copy_noise(text):
                self._pending_smart_paste = []
                self._pending_smart_mode = ""
                self.smart_paste_bar.hide()
        self.recog_frame.show()
        self.recog_collapsible.set_expanded(True)

    def _on_preadmit_dup_scan_done(self, gen: int, wk, res: object, err: object) -> None:
        from ..qthreads import release

        release(wk)
        if not is_qt_valid(self):
            return
        if self._dup_scan_worker is wk:
            self._dup_scan_worker = None
        if self._shut or gen != self._dup_scan_gen:
            return
        if err:
            return
        dup_n = int(res or 0)
        if dup_n > 0:
            self.preadmit_badge.set_badge(f"目录同名 ×{dup_n}", "warn")
            self.preadmit_badge.setToolTip("下载目录内已存在同名文件")
            self.preadmit_badge.show()

    def _refresh_preadmit_health(self, cands: list) -> None:
        """Pre-admission health/dedup check against active queue, paused platforms & async local dir scan."""
        self._cancel_dup_scan_worker()
        if not cands:
            self.preadmit_badge.hide()
            return
        sched = getattr(self._host, "sched", None)
        active_urls: set[str] = set()
        paused_plats: set[str] = set()
        if sched is not None:
            for st in list(getattr(sched, "tasks", {}).values()):
                if getattr(st, "status", "") in ("queued", "running", "paused"):
                    u = str(getattr(getattr(st, "spec", None), "url", "") or "").strip().rstrip("/")
                    if u:
                        active_urls.add(u)
            try:
                paused_plats = set((sched.paused_platforms() or {}).keys())
            except Exception:
                paused_plats = set()

        in_queue = sum(1 for c in cands if str(getattr(c, "url", "") or "").strip().rstrip("/") in active_urls)
        paused_hits = [PF.label(c.platform) if PF.is_known(c.platform) else c.platform for c in cands if getattr(c, "platform", "") in paused_plats]

        if paused_hits:
            self.preadmit_badge.set_badge("平台已暂停", "warn")
            self.preadmit_badge.setToolTip(f"{paused_hits[0]} 已暂停，可在入队后恢复")
            self.preadmit_badge.show()
            return
        if in_queue:
            self.preadmit_badge.set_badge(f"队列已有 ×{in_queue}", "accent")
            self.preadmit_badge.setToolTip("提交时跳过相同链接")
            self.preadmit_badge.show()
            return

        self.preadmit_badge.setToolTip("")
        self.preadmit_badge.hide()

        out_dir = str(getattr(self._host.s, "out_dir", "") or "").strip()
        if not out_dir or self._shut:
            return
        try:
            from urllib.parse import unquote as _unquote, urlsplit as _urlsplit

            fnames = [
                os.path.basename(_unquote(_urlsplit(c.url).path))
                for c in cands
                if "." in os.path.basename(_urlsplit(c.url).path)
            ]
        except Exception:
            fnames = []
        if not fnames:
            return

        from ..qthreads import FnWorker

        self._dup_scan_gen += 1
        gen = self._dup_scan_gen

        def _scan_dups(stop):
            if stop():
                return 0
            from ...core.archive_extract import find_local_duplicates

            return len(find_local_duplicates(out_dir, fnames))

        wk = FnWorker(_scan_dups, abandon=True)
        self._dup_scan_worker = wk
        QObject.connect(
            wk,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, w=wk: self._on_preadmit_dup_scan_done(g, w, res, err),
            Qt.QueuedConnection,
        )
        wk.start()

    def _cancel_batch_probe(self) -> None:
        self._batch_probe_gen += 1
        batch_wk = self._batch_probe_worker
        self._batch_probe_worker = None
        if batch_wk is not None:
            from ..qthreads import disconnect_all, release

            batch_wk.cancel()
            disconnect_all(batch_wk.done)
            release(batch_wk)
        if hasattr(self, "batch_probe_btn"):
            self.batch_probe_btn.setEnabled(True)
        self._sync_probe_loading_ui()

    def _reset_batch_probe_ui(self) -> None:
        self._cancel_batch_probe()
        self._batch_probe_results = {}
        self._batch_probe_hits = []
        self._batch_probe_entries = []
        if hasattr(self, "batch_summary_lbl"):
            self.batch_summary_lbl.clear()
        if hasattr(self, "prune_dead_btn"):
            self.prune_dead_btn.hide()
        if hasattr(self, "dedup_best_btn"):
            self.dedup_best_btn.hide()
        if hasattr(self, "batch_probe_bar"):
            self.batch_probe_bar.hide()

    def _build_batch_netdisk_entries(self, raw_text: str) -> list[dict]:
        import re as _re
        from ...core.netdisk_search_models import NetdiskHit
        from ...core.share_extract import extract_share_records

        recs = extract_share_records(raw_text)
        entries: list[dict] = []
        for idx, rec in enumerate(recs):
            if rec.platform not in ALL_NETDISK_SET:
                continue
            first_ln = rec.excerpt.splitlines()[0].strip() if rec.excerpt else ""
            prose_title = first_ln.replace(rec.raw_url, "").replace(rec.url, "")
            prose_title = _re.sub(r"(?:提取码|访问码|密码|pwd|code)\s*[：:=\s]*[A-Za-z0-9]{3,8}", "", prose_title, flags=_re.I)
            prose_title = prose_title.strip(" -·|:：[]【】()")
            hit = NetdiskHit(
                platform=rec.platform,
                title=rec.url,
                url=rec.url,
                password=rec.access_code,
                source_id=f"paste_{idx}",
                source_name="粘贴",
            )
            entries.append({
                "index": idx,
                "hit": hit,
                "prose_title": prose_title[:200],
                "url": rec.url,
                "raw_url": rec.raw_url,
                "platform": rec.platform,
                "access_code": rec.access_code,
                "unpack_password": rec.unpack_password,
                "line_no": rec.line_no,
            })
        return entries

    def start_batch_preflight_probe(self) -> None:
        if self._shut:
            return
        raw = self.link_edit.toPlainText().strip()
        entries = self._build_batch_netdisk_entries(raw)
        if len(entries) < 2:
            self._host.toast_requested.emit("至少粘贴 2 条网盘分享链接才能批量验活")
            return
        self._cancel_batch_probe()
        self._batch_probe_entries = entries
        self._batch_probe_hits = [e["hit"] for e in entries]
        self._batch_probe_results = {}
        self._batch_probe_gen += 1
        gen = self._batch_probe_gen

        self.batch_probe_btn.setEnabled(False)
        self.prune_dead_btn.hide()
        self.dedup_best_btn.hide()
        self.batch_summary_lbl.setText(f"正在批量验活 {len(entries)} 条网盘链接…")
        self.batch_probe_bar.show()

        hits_snap = list(self._batch_probe_hits)
        proxy = self._host.s.proxy_for("sites") if hasattr(self._host.s, "proxy_for") else None
        custom_fn = self._batch_probe_fn

        def _run_batch(stop):
            if custom_fn is not None:
                try:
                    sig = inspect.signature(custom_fn)
                    kwargs = {}
                    if "proxy" in sig.parameters:
                        kwargs["proxy"] = proxy
                    if "stop" in sig.parameters:
                        kwargs["stop"] = stop
                    return custom_fn(hits_snap, **kwargs)
                except (TypeError, ValueError):
                    return custom_fn(hits_snap)
            from ...core.share_probe import ShareProbeCache, probe_netdisk_batch

            cache = ShareProbeCache(_settings.app_dir())
            return probe_netdisk_batch(
                hits_snap,
                proxy=proxy,
                cache=cache,
                stop=stop,
                enable_engine_probe=True,
            )

        from ..qthreads import FnWorker

        batch_wk = FnWorker(_run_batch, abandon=True)
        self._batch_probe_worker = batch_wk
        self._sync_probe_loading_ui()
        QObject.connect(
            batch_wk,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=batch_wk: self._on_batch_probe_done(g, wk, res, err),
            Qt.QueuedConnection,
        )
        batch_wk.start()

    def _on_batch_probe_done(self, gen: int, batch_wk, res: object, err: object) -> None:
        from ..qthreads import release

        release(batch_wk)
        if not is_qt_valid(self):
            return
        if self._batch_probe_worker is batch_wk:
            self._batch_probe_worker = None
        self._sync_probe_loading_ui()
        if self._shut or gen != self._batch_probe_gen:
            return
        self.batch_probe_btn.setEnabled(True)
        if err or not isinstance(res, dict):
            self.batch_summary_lbl.setText(f"批量验活失败：{err or '未知错误'}")
            self.batch_probe_bar.show()
            return

        from dataclasses import replace as _dc_replace
        from ...core.netdisk_search_models import VALIDITY_EXPIRED, VALIDITY_VALID
        from ...core.input_analysis import apply_netdisk_code

        self._batch_probe_results = dict(res)
        valid_n = 0
        dead_n = 0
        ad_n = 0
        free_n = 0
        healed_entries: list[tuple[dict, str]] = []

        for entry in self._batch_probe_entries:
            hit = entry["hit"]
            pr = res.get(hit.key)
            if pr is not None:
                applied = pr.apply_to_hit(hit)
                if applied.title == applied.url and entry.get("prose_title"):
                    applied = _dc_replace(applied, title=entry["prose_title"])
                entry["hit"] = applied
                if getattr(pr, "suspected_ad", False):
                    ad_n += 1
                elif getattr(pr, "validity", "") == VALIDITY_EXPIRED:
                    dead_n += 1
                elif getattr(pr, "validity", "") == VALIDITY_VALID:
                    valid_n += 1
                rec_pwd = str(getattr(pr, "password", "") or "").strip()
                if rec_pwd and rec_pwd != entry["access_code"]:
                    healed_entries.append((entry, rec_pwd))
                    entry["access_code"] = rec_pwd
                if entry["platform"] in LOGIN_FREE_PLATFORMS and getattr(pr, "validity", "") != VALIDITY_EXPIRED and not getattr(pr, "suspected_ad", False):
                    free_n += 1
            else:
                if hit.title == hit.url and entry.get("prose_title"):
                    entry["hit"] = _dc_replace(hit, title=entry["prose_title"])
                if entry["platform"] in LOGIN_FREE_PLATFORMS:
                    free_n += 1

        healed_n = 0
        if healed_entries:
            lines = self.link_edit.toPlainText().splitlines()
            updated_lines: list[str] = []
            for ln in lines:
                new_ln = ln
                for entry, pwd in healed_entries:
                    raw_u = entry["raw_url"]
                    target_u = entry["url"]
                    if (raw_u and raw_u in new_ln) or (target_u and target_u in new_ln):
                        if raw_u and raw_u in new_ln and raw_u.lower().startswith(("http://", "https://")):
                            patched = apply_netdisk_code(raw_u, pwd)
                            if patched != raw_u:
                                new_ln = new_ln.replace(raw_u, patched, 1)
                                entry["raw_url"] = patched
                                healed_n += 1
                                break
                        if pwd not in new_ln:
                            new_ln = f"{new_ln.rstrip()} 提取码: {pwd}"
                            healed_n += 1
                            break
                updated_lines.append(new_ln)
            if healed_n:
                self._applying_batch_edit = True
                try:
                    self.link_edit.setPlainText("\n".join(updated_lines))
                    self._preview_timer.stop()
                finally:
                    self._applying_batch_edit = False

        summary = f"验活结果：有效 {valid_n} · 失效 {dead_n} · 引流疑似 {ad_n} · 免登直下 {free_n}"
        if healed_n:
            summary += f" · 已自动补填 {healed_n} 个提取码"
        self.batch_summary_lbl.setText(summary)
        self.prune_dead_btn.setVisible((dead_n + ad_n) > 0)
        self.dedup_best_btn.setVisible(len(self._batch_probe_entries) >= 2)
        self.batch_probe_bar.show()

    def _rewrite_link_edit_excluding(self, drop_entries: list[dict]) -> int:
        if not drop_entries:
            return 0
        raw_lines = self.link_edit.toPlainText().splitlines()
        drop_tokens = []
        for e in drop_entries:
            toks = [t for t in (e.get("raw_url"), e.get("url")) if t]
            drop_tokens.append((e.get("line_no", 0), toks))
        drop_line_indices: set[int] = set()
        for ln_no, toks in drop_tokens:
            # Prefer exact line match first, then first line containing the link token
            idx0 = ln_no - 1
            if 0 <= idx0 < len(raw_lines) and idx0 not in drop_line_indices and any(t in raw_lines[idx0] for t in toks):
                drop_line_indices.add(idx0)
                continue
            for idx, line in enumerate(raw_lines):
                if idx not in drop_line_indices and any(t in line for t in toks):
                    drop_line_indices.add(idx)
                    break
        if not drop_line_indices:
            return 0
        kept = [ln for idx, ln in enumerate(raw_lines) if idx not in drop_line_indices]
        self._applying_batch_edit = True
        try:
            self.link_edit.setPlainText("\n".join(kept).strip())
            self._preview_timer.stop()
        finally:
            self._applying_batch_edit = False
        return len(drop_line_indices)

    def prune_dead_and_ad_links(self) -> int:
        from ...core.netdisk_search_models import VALIDITY_EXPIRED

        drop: list[dict] = []
        keep: list[dict] = []
        for entry in self._batch_probe_entries:
            pr = self._batch_probe_results.get(entry["hit"].key)
            is_bad = bool(
                pr is not None
                and (getattr(pr, "validity", "") == VALIDITY_EXPIRED or getattr(pr, "suspected_ad", False))
            )
            if is_bad:
                drop.append(entry)
            else:
                keep.append(entry)
        removed = self._rewrite_link_edit_excluding(drop)
        self._batch_probe_entries = keep
        self._batch_probe_hits = [e["hit"] for e in keep]
        self.prune_dead_btn.hide()
        self.dedup_best_btn.setVisible(len(keep) >= 2)
        self._host.toast_requested.emit(
            f"已移除 {removed} 条失效或疑似引流链接" if removed else "未发现可移除的失效或引流链接"
        )
        self._update_line_count_badge()
        return removed

    def dedup_keep_best_mirror(self) -> int:
        from ...core.netdisk_search_models import rank_netdisk_hits
        from ...core.netdisk_source_health import group_netdisk_hits
        from ...core.share_probe import detect_local_capability

        entries = list(self._batch_probe_entries)
        if len(entries) < 2:
            return 0
        cap = detect_local_capability(getattr(self._host, "s", None), query_baidu_quota=False)
        hit_to_entries: dict[str, list[dict]] = {}
        ordered_hits = []
        for e in entries:
            h = e["hit"]
            k = h.key
            if k not in hit_to_entries:
                hit_to_entries[k] = [e]
                ordered_hits.append(h)
            else:
                hit_to_entries[k].append(e)

        ranked_hits = rank_netdisk_hits(ordered_hits, capability=cap)
        groups = group_netdisk_hits(ranked_hits)
        winning_entry_ids: set[int] = set()
        for grp in groups:
            if not grp.hits:
                continue
            best_hit = grp.hits[0]
            cands_for_key = hit_to_entries.get(best_hit.key) or []
            if cands_for_key:
                winning_entry_ids.add(id(cands_for_key[0]))

        drop = [e for e in entries if id(e) not in winning_entry_ids]
        keep = [e for e in entries if id(e) in winning_entry_ids]
        if not drop:
            self._host.toast_requested.emit("当前链接分属不同资源，无可合并重复镜像")
            return 0
        removed = self._rewrite_link_edit_excluding(drop)
        self._batch_probe_entries = keep
        self._batch_probe_hits = [e["hit"] for e in keep]
        self.dedup_best_btn.setVisible(len(keep) >= 2)
        self._host.toast_requested.emit(f"已同资源去重：保留 {len(keep)} 条最优网盘链接，移除 {removed} 条")
        self._update_line_count_badge()
        return removed

    def _keep_only_login_free_links(self) -> None:
        """Keep only login-free netdisk lines (Lanzou/CtFile) with their access codes from multi-mirror text."""
        raw = self.link_edit.toPlainText().strip()
        if not raw:
            return
        info = self._host.analyse_text(raw)
        cands = list(info.get("candidates") or ())
        raw_free_urls = [c.raw_url for c in cands if c.platform in ("lanzou", "ctfile")]
        norm_free_urls = [c.url for c in cands if c.platform in ("lanzou", "ctfile")]
        if not norm_free_urls:
            return
        kept_lines: list[str] = []
        for line in raw.splitlines():
            if any(u in line for u in raw_free_urls) or any(u in line for u in norm_free_urls):
                kept_lines.append(line.strip())
        if not kept_lines:
            kept_lines = norm_free_urls
        self.link_edit.setPlainText("\n".join(kept_lines))
        self._host.toast_requested.emit(f"保留 {len(norm_free_urls)} 条免登录链接（蓝奏、城通）")

    def _format_receipt_lines(self, receipts: list[dict]) -> str:
        status_map = {"added": "新增", "duplicate": "重复", "failed": "失败"}
        rows: list[str] = []
        for item in receipts[:6]:
            ln = item.get("line_no", "?")
            st_lbl = status_map.get(str(item.get("status") or ""), str(item.get("status") or ""))
            raw_first = str(item.get("raw_block") or "").splitlines()[0] if item.get("raw_block") else ""
            if hasattr(self._host, "redact_capture_error"):
                raw_first = self._host.redact_capture_error(raw_first)
            reason = str(item.get("reason") or "")
            snippet = raw_first[:44] + ("…" if len(raw_first) > 44 else "")
            rows.append(f"第 {ln} 行 [{st_lbl}] {snippet}" + (f" — {reason}" if reason else ""))
        if len(receipts) > 6:
            rows.append(f"… 共 {len(receipts)} 条记录")
        return "\n".join(rows)

    def submit_capture(self) -> None:
        import re as _re

        raw_full = self.link_edit.toPlainText()
        raw = raw_full.strip()
        if not raw:
            self._show_no_url_format_guidance(emit_toast=True)
            self.link_edit.setFocus()
            return
        info = self._host.analyse_text(raw)
        has_any_scheme = bool(_re.search(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*://|magnet:\?)", raw, _re.I))
        if int(info.get("count", 0)) == 0 and not info.get("ed2k_links") and not has_any_scheme:
            self._show_no_url_format_guidance(emit_toast=True)
            self.link_edit.setFocus()
            return

        # Non-blocking async local duplicate check for direct filename URLs
        try:
            import os as _os
            from urllib.parse import unquote as _unquote, urlsplit as _urlsplit

            cands = list(info.get("candidates") or ())
            fnames = [
                _os.path.basename(_unquote(_urlsplit(c.url).path))
                for c in cands
                if "." in _os.path.basename(_urlsplit(c.url).path)
            ]
            out_dir = str(getattr(self._host.s, "out_dir", "") or "").strip()
            if fnames and out_dir and not self._shut:
                from ..qthreads import FnWorker

                def _scan_submit_dups(stop, _dir=out_dir, _names=list(fnames)):
                    if stop():
                        return []
                    from ...core.archive_extract import find_local_duplicates

                    return find_local_duplicates(_dir, _names)

                swk = FnWorker(_scan_submit_dups, abandon=True)
                self._submit_dup_workers.add(swk)
                QObject.connect(
                    swk,
                    SIGNAL("done(PyObject,PyObject)"),
                    self,
                    lambda res, err, w=swk: self._on_submit_dups_done(w, res, err),
                    Qt.QueuedConnection,
                )
                swk.start()
        except Exception:
            pass
        if info.get("has_bt") and bt_enabled():
            from .. import bt_notice

            if bt_notice.need_notice(self._host.s):
                choice = bt_notice.ask_notice(self, self._host.s)
                if choice == bt_notice.SETTINGS:
                    self.open_bt_settings.emit()
                    return
                if choice != bt_notice.GO:
                    return
        qh = int(self.quality_combo.currentData())
        admit_kwargs = dict(
            images=self.pill_img.isChecked(),
            videos=self.pill_vid.isChecked(),
            audios=self.pill_aud.isChecked(),
            documents=self.pill_doc.isChecked(),
            captions=self.pill_cap.isChecked(),
            stop_on_existing=max(1, int(getattr(self._host.s, "stop_on_existing", 10) or 10))
            if self.pill_incr.isChecked()
            else 0,
            max_items=int(getattr(self._host.s, "default_max_items", 0) or 0),
            max_height=None if qh < 0 else qh,
            access_code=self.pwd_edit.text().strip() if not self.pwd_edit.isHidden() else "",
            youtube_subtitles=self._yt_sub_choice,
            selected_fids=self._picked_fids or None,
        )
        host_dict = getattr(self._host, "__dict__", {})
        if "admit_text" not in host_dict and hasattr(self._host, "admit_text_detailed"):
            report = self._host.admit_text_detailed(raw_full, **admit_kwargs)
        else:
            a_raw, d_raw, errs_raw = self._host.admit_text(raw_full, **admit_kwargs)
            report = {
                "added": int(a_raw),
                "duplicates": int(d_raw),
                "failed": len(errs_raw),
                "errors": list(errs_raw),
                "line_receipts": [],
                "failed_blocks": [raw_full] if errs_raw else [],
                "no_valid_url": False,
            }
        self._last_submit_receipt = report
        a = int(report.get("added", 0))
        d = int(report.get("duplicates", 0))
        f_cnt = int(report.get("failed", 0))
        errs = list(report.get("errors") or [])
        failed_blocks = list(report.get("failed_blocks") or [])
        line_receipts = list(report.get("line_receipts") or [])

        if a > 0:
            self._host.s.videos = bool(self.pill_vid.isChecked())
            self._host.s.images = bool(self.pill_img.isChecked())
            self._host.s.audios = bool(self.pill_aud.isChecked())
            self._host.s.documents = bool(self.pill_doc.isChecked())
            self._host.s.captions = bool(self.pill_cap.isChecked())
            self._host.s.incremental = bool(self.pill_incr.isChecked())
            try:
                self._host.s.save()
            except Exception:
                pass
            self._record_recent_input(raw)

        if a > 0 and f_cnt == 0:
            self.link_edit.clear()
            self.pwd_edit.clear()
            self._auto_pwd = ""
            self._pick_share_url = ""
            self._picked_fids = []
            self.pick_files_btn.setText("预览选文件…")
            self.pick_files_btn.hide()
            self._yt_sub_choice = None
            self._yt_sub_url = ""
            self.yt_sub_btn.hide()
            self._cancel_intent_probe()
            self._reset_probe_detail()
            self._reset_batch_probe_ui()
            self._pending_smart_paste = []
            self._pending_smart_mode = ""
            self._smart_paste_raw_backup = ""
            self._dismissed_inline_noise_sig = ""
            self.smart_paste_bar.hide()
            self.recog_frame.hide()
            self._refresh_right_dock()
            self._host.toast_requested.emit(
                f"已加入下载：{a} 个任务" + (f"（跳过 {d} 个重复）" if d else "")
            )
            self.submitted.emit()
        elif a > 0 and f_cnt > 0:
            preserved = "\n".join(b for b in failed_blocks if b.strip())
            self.link_edit.setPlainText(preserved)
            self._preview_timer.stop()
            self._update_line_count_badge(0)
            self._refresh_right_dock()
            summary = f"入队回执：新增 {a} 条、重复 {d} 条、失败 {f_cnt} 条（已保留失败行及提取码，修改后可重试）"
            self.recog_badge.set_badge(f"部分完成 · 失败 {f_cnt}", "warn")
            self.recog_lbl.setText(summary)
            detail_txt = self._format_receipt_lines(line_receipts)
            if detail_txt:
                self.probe_detail_lbl.setText(detail_txt)
                self.probe_detail_lbl.show()
            self.recog_frame.show()
            self.recog_collapsible.set_expanded(True)
            self.link_edit.setFocus()
            toast_msg = f"新增 {a} 条、跳过重复 {d} 条、失败 {f_cnt} 条"
            if errs:
                toast_msg += f"：{errs[0]}"
            self._host.toast_requested.emit(toast_msg)
        elif d > 0 and f_cnt == 0:
            self._record_recent_input(raw)
            self.recog_badge.set_badge(f"全部重复 · {d} 条", "warn")
            self.recog_lbl.setText(f"入队回执：新增 0 条、重复 {d} 条、失败 0 条（链接均已在队列中）")
            detail_txt = self._format_receipt_lines(line_receipts)
            if detail_txt:
                self.probe_detail_lbl.setText(detail_txt)
                self.probe_detail_lbl.show()
            self.recog_frame.show()
            self.recog_collapsible.set_expanded(True)
            self.link_edit.setFocus()
            self._host.toast_requested.emit(f"{d} 个链接均已在队列中（新增 0 条）")
        else:
            if d > 0 and failed_blocks:
                preserved = "\n".join(b for b in failed_blocks if b.strip())
                self.link_edit.setPlainText(preserved)
                self._preview_timer.stop()
            summary = f"入队回执：新增 0 条、重复 {d} 条、失败 {f_cnt} 条"
            if errs:
                summary_with_err = f"{summary}：{errs[0]}"
            else:
                summary_with_err = summary
            self.recog_badge.set_badge(f"入队失败 · {max(1, f_cnt)} 条", "err" if d == 0 else "warn")
            self.recog_lbl.setText(summary_with_err)
            detail_txt = self._format_receipt_lines(line_receipts)
            if detail_txt:
                self.probe_detail_lbl.setText(detail_txt)
                self.probe_detail_lbl.show()
            self.recog_frame.show()
            self.recog_collapsible.set_expanded(True)
            self.link_edit.setFocus()
            self._host.toast_requested.emit(summary_with_err)

    def _recent_settings(self) -> QSettings | None:
        try:
            return QSettings(str(_settings.app_dir() / "ui_state.ini"), QSettings.IniFormat)
        except Exception:
            return None

    def _load_recent_inputs(self) -> list[str]:
        st = self._recent_settings()
        if st is None:
            return []
        try:
            raw = st.value("studio_capture/recent_inputs", [])
            if isinstance(raw, str):
                items = [raw] if raw.strip() else []
            elif isinstance(raw, (list, tuple)):
                items = [str(x).strip() for x in raw if str(x).strip()]
            else:
                items = []
            return items[:10]
        except Exception:
            return []

    def _save_recent_inputs(self) -> None:
        st = self._recent_settings()
        if st is not None:
            try:
                st.setValue("studio_capture/recent_inputs", self._recent_inputs[:10])
                st.sync()
            except Exception:
                pass

    def _record_recent_input(self, raw: str) -> None:
        entry = " ".join(str(raw or "").split())[:512]
        if not entry:
            return
        self._recent_inputs = [entry] + [x for x in self._recent_inputs if x != entry]
        self._recent_inputs = self._recent_inputs[:10]
        self._save_recent_inputs()
        self._rebuild_recent_strip()
        self._refresh_recent_done_card()

    def _clear_recent_inputs(self) -> None:
        self._recent_inputs = []
        self._save_recent_inputs()
        self._rebuild_recent_strip()
        self._refresh_recent_done_card()
        self.recent_collapsible.set_expanded(False)

    def _toggle_recent_drawer(self) -> None:
        if not self._recent_inputs:
            self._host.toast_requested.emit("暂无提交记录")
            return
        self.recent_collapsible.set_expanded(not self.recent_collapsible.is_expanded)

    def _apply_preset(self, kind: str) -> None:
        if kind == "hd":
            self.pill_vid.setChecked(True)
            self.pill_img.setChecked(False)
            self.pill_aud.setChecked(False)
            self.pill_doc.setChecked(False)
            if QUALITY_HEIGHTS:
                idx = self.quality_combo.findData(max(QUALITY_HEIGHTS))
                if idx >= 0:
                    self.quality_combo.setCurrentIndex(idx)
            self._host.toast_requested.emit("已选最高画质视频")
        elif kind == "audio":
            self.pill_vid.setChecked(False)
            self.pill_img.setChecked(False)
            self.pill_aud.setChecked(True)
            self.pill_doc.setChecked(False)
            self._host.toast_requested.emit("已选无损音频")
        elif kind == "docs":
            self.pill_vid.setChecked(False)
            self.pill_img.setChecked(False)
            self.pill_aud.setChecked(False)
            self.pill_doc.setChecked(True)
            self.pill_cap.setChecked(True)
            self._host.toast_requested.emit("已选文档与字幕")

    def _rebuild_recent_strip(self) -> None:
        if not hasattr(self, "_recent_flow"):
            return
        while self._recent_flow.count():
            it = self._recent_flow.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        n = len(self._recent_inputs)
        self.recent_toggle_btn.setText(f"最近 ({n})")
        self.recent_toggle_btn.setEnabled(n > 0)
        fm = QFontMetrics(self.recent_toggle_btn.font())
        for item in self._recent_inputs:
            short = fm.elidedText(item, Qt.ElideRight, 240)
            btn = QPushButton(short, self.recent_panel)
            btn.setProperty("tier", "subtle")
            btn.setFixedHeight(26)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(f"填回输入框\n{item}")
            btn.clicked.connect(lambda _c=False, txt=item: self._refill_recent(txt))
            self._recent_flow.addWidget(btn)
            btn.show()
        if n == 0 and hasattr(self, "recent_collapsible") and self.recent_collapsible.is_expanded:
            self.recent_collapsible.set_expanded(False, animate=False)

    def _refill_recent(self, text: str) -> None:
        self.link_edit.setPlainText(text)
        self.link_edit.setFocus()
        self._refresh_analysis()

    def _pick_netdisk_files(self) -> None:
        if not self._pick_share_url:
            return
        from PySide6.QtWidgets import QDialog
        from ...core import router as _router
        from .share_picker_dialog import ShareFilePickerDialog

        cands = list((self._host.analyse_text(self.link_edit.toPlainText()).get("candidates")) or ())
        plat_entry = next((c.platform for c in cands if c.url == self._pick_share_url), "")
        if not plat_entry or plat_entry not in ALL_NETDISK_SET:
            route = _router.safe_classify(_router.unwrap_share_url(self._pick_share_url))
            if route.platform.value in ALL_NETDISK_SET:
                plat_entry = route.platform.value
        cookie_spec = self._host.s.cookie_spec(plat_entry) if plat_entry else None
        pwd = self.pwd_edit.text().strip() if not self.pwd_edit.isHidden() else ""
        dlg = ShareFilePickerDialog(
            self._pick_share_url,
            pwd,
            proxy=self._host.s.proxy_for(plat_entry or "sites"),
            cookie_spec=cookie_spec,
            parent=self,
        )
        if dlg.exec() == QDialog.Accepted:
            fids = dlg.selected_fids()
            self._picked_fids = fids
            self.pick_files_btn.setText(f"已选 {len(fids)} 个文件" if fids else "预览选文件…")
        dlg.deleteLater()
