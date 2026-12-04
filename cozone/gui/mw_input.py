"""Main-window webpage input and admission; legacy BT hooks reject without I/O."""
from __future__ import annotations

import os
import hashlib
import json
from dataclasses import replace
from urllib.parse import parse_qs, parse_qsl, quote, urlparse

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QGuiApplication, QKeySequence, QTextCursor
from PySide6.QtWidgets import QMessageBox as QMessageBox  # legacy dialog/test hook; receipt replaces mixed-input alerts

from ..core import router as _router
from ..core import sites as _sites
from ..core import torrent_meta as TM
from ..core.input_analysis import (AdmissionItem, AdmissionReceipt, InputAnalysis, InputRow, InputSnapshot,
                                   QueueEntry, SourceRef, analyse_input, candidate_for_route, candidates_from_text)
from ..core.models import KIND_LABELS, PLATFORM_LABELS, LinkKind, Platform, TaskOptions, TaskSpec
from ..core.bt_policy import bt_enabled
from ..core.router import BAD_MAGNET, extract_urls, safe_classify
from ..core.scheduler import root_available as root_available  # legacy probe hook; input no longer calls it
from ..core.subscriptions import is_short_profile_link
from ..core.task_state import DONE, size_text
from .qthreads import FnWorker, release
from .bulk_input import BULK_THRESHOLD, SMALL_CHARS, link_key, mime_link_text, paste_key, preview_source
from .input_controller import InputController, PreparationJob

PREVIEW_SHORT_DELAY_MS = 600      # resolve short links only once the text stopped changing (no request per key)
PREVIEW_SHORT_MAX = 6             # the preview names at most this many links; more: no short link is resolved
# v0.17 the paste / drop / clipboard words
DUP_ONE = "这个链接已经在输入框里了"
DUP_MANY = "已去掉 {n} 个重复的链接"
CLIP_NO_LINK = "剪贴板里没有链接"
FILE_KINDS_ONLY = "只能拖入网页链接、.txt、.csv、.url 或 .webloc 文件"
BT_REMOVED_HINT = "内置 BT 未开启。可在资源搜索开启，或复制磁力交给外部下载工具。"
FILE_LINKS = "从 {name} 读到 {n} 个链接，点「开始下载」"
FILE_NO_LINKS = "{name} 里没有链接"
FILE_TO_BULK = "已交给批量导入：约 {n:,} 行"
FILE_BULK_BUSY = "批量导入没有开始（另一个导入正在进行，或批量队列不可用）：{name} 稍后再拖进来"
FILE_ALL_THERE = "{name} 里的 {n} 个链接都已经在输入框里了"
FILE_UNREADABLE = "读不了 {name}：{why}"
FILE_ONE_AT_A_TIME = "一次只导入一个文件，其余 {n} 个（{names}）请导完后再拖进来"
FILE_OTHERS = "{n} 个文件没有导入（" + FILE_KINDS_ONLY + "）"
LINK_FILES = (".txt", ".csv")
SHORTCUT_FILES = (".url", ".webloc")
SITES_KEPT = "{n} 个其他网站的链接批量导入暂不收，已留在输入框里"
PAST_MARK = "（以前下过，只补新内容）"
PREVIEW_LIST_MAX = 50             # the preview's tooltip lists this many links
SITES_BATCH = 20                  # 其他网站 links judged per background run
MULTI_HEAD = "识别到 {n} 个链接"
BULK_PREVIEW = "识别到 {n:,} 个链接：点「开始下载」转入批量导入（后台整理、去重，可在批量管理暂停）"
BULK_PREVIEW_BIG = "批量输入：约 {n:,} 行；点「开始下载」转入批量导入（后台整理、去重，可在批量管理暂停）"
UNKNOWN_TITLE = "部分链接无法识别"
PAUSED_ADDED = "已添加 {n} 个 {label} 任务；{label} 已暂停，它们会等着"
RESUME_ONE = "继续本平台"


def read_link_file(path, limit: int = SMALL_CHARS) -> str | None:
    """The text of a dropped .txt / .csv of at most ``limit`` bytes - UTF-8 (with or without BOM), UTF-16 with BOM,
    else GBK; None when the file is bigger (the bulk import reads it).  OSError as ``open`` raises it."""
    with open(path, "rb") as f:
        raw = f.read(limit + 1)
    if len(raw) > limit:
        return None
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gbk")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def count_lines(path) -> int:
    """The lines of a file, counted in chunks (a big dropped .txt / .csv: 「约 N 行」)."""
    n, last = 0, b"\n"
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            n += chunk.count(b"\n")
            last = chunk[-1:]
    return n + (last != b"\n")


def csv_cells(text: str) -> str:
    """The cells of a small .csv, one per line (commas and tabs end a link there)."""
    import csv
    import io

    try:
        rows = csv.reader(io.StringIO(text), dialect=csv.excel_tab if "\t" in text and "," not in text else csv.excel)
        return "\n".join(cell for row in rows for cell in row if cell.strip())
    except csv.Error:
        return text


def shortcut_link(path: str) -> str:
    """A bounded InternetShortcut / Apple webloc, without executing anything or resolving its target."""
    from pathlib import Path
    import plistlib

    with open(path, "rb") as f:
        raw = f.read(4097)
    if len(raw) > 4096:
        raise ValueError("快捷方式超过 4 KB")
    if Path(path).suffix.lower() == ".webloc":
        data = plistlib.loads(raw)
        url = data.get("URL", "") if isinstance(data, dict) else ""
    else:
        text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        section, url = "", ""
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].lower()
            elif section == "internetshortcut" and line.lower().startswith("url="):
                url = line[4:].strip()
                break
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise ValueError("快捷方式里没有 http(s) 网页链接")
    return url


def is_parsable(url: str) -> bool:
    """A link with a host ``urlparse`` can read (``http://[x``: no); a 其他网站 task needs one."""
    try:
        s = str(url or "").strip()
        return bool(urlparse(s if "://" in s else "https://" + s).hostname)
    except ValueError:
        return False


def is_builtin_link(url: str) -> bool:
    """A link a built-in platform routes (the clipboard watch takes only these, never 「其他网站」).
    v0.44: a magnet link counts as built-in while the BT policy gate is open."""
    r = safe_classify(url)
    if r.platform == Platform.BT:
        return bt_enabled()
    return r.platform not in (Platform.UNKNOWN, Platform.SITES)
# v0.14
WEB_TORRENT_HINT = BT_REMOVED_HINT
WEB_TORRENT_LABEL = ".torrent 下载链接（" + WEB_TORRENT_HINT + "）"


def _web_torrent_hint() -> str:
    """The web .torrent refusal wording: the retirement hint while the gate is closed, the save-and-drop guidance
    while it is open (the web engines still never fetch a .torrent file itself)."""
    return BT_REMOVED_HINT if not bt_enabled() else ".torrent 下载链接：请用浏览器保存文件后拖入输入框"


def _web_torrent_label() -> str:
    return ".torrent 下载链接（" + _web_torrent_hint() + "）"
BAD_MAGNET_LABEL = f"磁力·{BAD_MAGNET}（没有有效的哈希）"
QUEUED_MARK = "（已在队列中）"
YT_SECTION_MARKS = {"videos": "（只下视频）", "shorts": "（只下 Shorts）", "streams": "（只下直播回放）"}
YT_LIST_IGNORED = "（链接里的播放列表不下）"
BT_DIR_MISSING = "BT 保存位置不可用：{path}"
BAD_MAGNETS_TEXT = "以下磁力链接无效（没有有效的哈希），没有加入："
# v0.14 review ux_docs-2: another tab of a YouTube channel that is queued (one channel folder: one task at a time)
YT_CHANNEL_BUSY = "同一个 YouTube 频道已在队列中（{name}，{what}），完成后再加这个链接"


def is_web_torrent(url: str) -> bool:
    """An http(s) link to a .torrent file on a website (not downloaded: the user saves it with the browser)."""
    try:
        p = urlparse(str(url or ""))
    except ValueError:
        return False
    return p.scheme in ("http", "https") and p.path.lower().endswith(".torrent")


def magnet_size(url: str) -> int:
    """The ``xl`` (exact length) a magnet link may give, 0 when none."""
    s = str(url or "")
    for k, v in parse_qsl(s[8:TM.MAX_MAGNET] if TM.is_magnet(s) else "", keep_blank_values=True):
        if k.strip().lower() == "xl" and v.strip().isdigit():
            return int(v.strip())
    return 0


def compact_magnet(info: TM.TorrentInfo) -> str:
    """The magnet link of a stored .torrent as it goes into the box: its hashes and name (the trackers stay in the
    stored file the task reads)."""
    parts = [f"xt=urn:btih:{info.btih}"] if info.btih else []
    if info.btmh:
        parts.append(f"xt=urn:btmh:{info.btmh}")
    if info.name:
        parts.append("dn=" + quote(info.name, safe=""))
    return "magnet:?" + "&".join(parts)


def new_platform_key(url: str) -> str:
    """The task key of a YouTube / BT link (another spelling of the same video / torrent gives the same one), ''
    for every other link.  v0.44: a BT key only while the policy gate is open."""
    r = safe_classify(url)
    if r.platform == Platform.YOUTUBE and r.ident:
        return r.key()
    if r.platform == Platform.BT and r.ident and bt_enabled():
        return r.key()
    return ""


class InputMixin:
    """Link input: paste / drag-and-drop / clipboard, per-run options and the 开始下载 action."""

    # ================================================================ input
    def _append_input(self, text: str) -> int:
        """Add the links found in ``text`` to the end of the input box (``LinkInput.paste_at_end``: each on its own
        line, someone editing elsewhere in the box keeps the cursor); returns how many were new.  Only links of a
        built-in platform; v0.14: a YouTube video or a torrent already in the box under another spelling is not added
        again (``task_state._url_key``).  A big text (>= 200 lines or > 64 KB) goes in as it is: its non-empty
        lines are counted."""
        return self._place_at_end(text, builtin_only=True)

    def _place_at_end(self, text: str, *, builtin_only: bool) -> int:
        self._wire_paste_notices()
        t = text or ""
        if builtin_only and not (t.count("\n") >= BULK_THRESHOLD or len(t) > SMALL_CHARS):
            res = self.input.paste_at_end(t, keep=is_builtin_link)
        else:
            res = self.input.paste_at_end(t)
        self._last_paste_result = res
        return res.links

    def _wire_paste_notices(self) -> None:
        """Connect ``LinkInput.pasted`` once (the repeats a paste left out are told for 4 s)."""
        if getattr(self, "_paste_wired", False) or getattr(self, "input", None) is None:
            return
        self._paste_wired = True
        self.input.pasted.connect(self._input_pasted)
        self.input.textChanged.connect(self._reset_empty_clipboard_marker)
        self.input.textChanged.connect(self._invalidate_youtube_subtitles)

    def _reset_empty_clipboard_marker(self):
        if self.input.document().isEmpty():
            self._last_clip = ""

    def _input_document_changed(self):
        self._input_revision = getattr(self, "_input_revision", 0) + 1
        self._input_paste_rows = ()
        controller = getattr(self, "_input_control", None)
        if controller is not None and not getattr(self, '_input_consuming', False):
            controller.invalidate('输入已改变，请再次开始')

    def _input_options_changed(self, *_args):
        self._input_options_generation = getattr(self, '_input_options_generation', 0) + 1
        controller = getattr(self, '_input_control', None)
        if controller is not None:
            controller.invalidate('下载选项已改变，请再次开始')
            self._preview_links()
        if getattr(self, "_v3_enabled", False):
            cap = getattr(self, "_v3_capture", None)
            if cap is not None and hasattr(cap, "refresh_options"):
                cap.refresh_options()

    def _input_controller_obj(self):
        controller = getattr(self, "_input_control", None)
        if controller is None:
            self._input_revision = getattr(self, "_input_revision", 0)
            self.input.document().contentsChanged.connect(self._input_document_changed)
            controller = self._input_control = InputController(
                self._input_snapshot, self._analyse_input_snapshot, self._input_preparation_jobs, self._commit_input,
                resolver=lambda url, proxy, **kw: _router.resolve_short(url, proxy, **kw),
                judge=lambda url: _sites.match(url), parent=self)
            controller.analysis_changed.connect(self._render_input_analysis)
            for checkbox in (self.cb_img, self.cb_vid, self.cb_audio, self.cb_documents,
                             self.cb_incr, self.cb_captions, self.cb_date):
                checkbox.toggled.connect(self._input_options_changed)
            self.max_items.valueChanged.connect(self._input_options_changed)
            self.date_from.dateChanged.connect(self._input_options_changed)
            self.date_to.dateChanged.connect(self._input_options_changed)
        return controller

    def _input_snapshot(self, *, for_start=False):
        document = self.input.document()
        count = document.characterCount()
        if count <= 2 * SMALL_CHARS + 1:
            text = self.input.toPlainText()
            occurrences = _router.extract_link_occurrences(text)
            bulk = len(text) > SMALL_CHARS or len(set(occurrences)) >= BULK_THRESHOLD
            source_count = len(occurrences) if bulk else None
        else:
            text = self.input.toPlainText() if for_start else preview_source(self.input)[0]
            bulk, source_count = True, None
        d0, d1 = self._date_range()
        options = tuple(sorted(dict(images=self.cb_img.isChecked(), videos=self.cb_vid.isChecked(),
                                    audios=self.cb_audio.isChecked(), documents=self.cb_documents.isChecked(),
                                    incremental=self.cb_incr.isChecked(), captions=self.cb_captions.isChecked(),
                                    max_items=self.max_items.value(), date_from=d0, date_to=d1).items()))
        # Source selectors are configuration, not Cookie bytes. Never call cookie_spec/read a Cookie file here.
        settings = {name: getattr(self.s, name, None) for name in (
            'out_dir', 'cookies', 'proxy_policy', 'proxy_custom', 'proxy', 'use_system_proxy',
            'stop_on_existing', 'file_workers', 'chunks_per_file', 'speed_limit_kb', 'quality_cap',
            'max_file_mb', 'sleep')}
        def digest(value):
            return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()
        revision = getattr(self, '_input_revision', 0)
        source_token = digest((revision, document.revision(), count))
        option_token = digest((getattr(self, '_input_options_generation', 0), options))
        return InputSnapshot(revision, source_token, text, option_token, digest(settings), options,
                             (('root', str(self.s.out_dir)),), bulk=bulk, source_count=source_count,
                             physical_lines=document.blockCount() if bulk else None)

    def _input_queue_view(self):
        routes = getattr(self, '_input_queue_routes', None)
        if routes is None:
            routes = self._input_queue_routes = {}
        entries = []
        for task in list(self.sched.tasks.values()):
            url = task.spec.url
            candidate = routes.get(url)
            if candidate is None:
                route = safe_classify(url)
                candidate = routes[url] = candidate_for_route(route, url, SourceRef('queue'), '')
            entries.append(QueueEntry(candidate.runtime_key, candidate.editor_key, task.id, url, task.status,
                                      bool(getattr(task, 'bulk_batch', ''))))
        if len(routes) > 1024:
            self._input_queue_routes = {entry.url: routes[entry.url] for entry in entries}
        return tuple(entries)

    def _analyse_input_snapshot(self, snapshot, targets, errors, sites):
        if snapshot.bulk:
            return InputAnalysis(snapshot.revision, snapshot.source_token, (), snapshot.options_view,
                                 snapshot.destination_view, True, snapshot.source_count, snapshot.physical_lines)
        key = snapshot.source_token, tuple(sorted(targets.items()))
        cached = getattr(self, '_input_candidates_cache', None)
        if cached is None or cached[0] != key:
            candidates = candidates_from_text(snapshot.text, snapshot.revision, resolved_targets=targets)
            self._input_candidates_cache = key, candidates
        else:
            candidates = cached[1]
        verdicts = {item.url: sites.get(item.url) or _sites.match_cached(item.url)
                    for item in candidates if item.platform == 'unknown'}
        queue_view = self._input_queue_view()
        analysis = analyse_input(candidates, queue_view, verdicts, revision=snapshot.revision,
                                 source_token=snapshot.source_token, options_view=snapshot.options_view,
                                 destination_view=snapshot.destination_view, resolution_errors=errors)
        previous = {entry.editor_key for entry in queue_view if entry.status == DONE and not entry.bulk}
        bt_closed = not bt_enabled()
        rows = tuple(replace(row, decision='refused', reason_code='bt_removed', reason=BT_REMOVED_HINT)
                     if bt_closed and (row.candidate.platform == 'bt' or TM.is_magnet(row.candidate.raw_url)
                                       or is_web_torrent(row.candidate.raw_url))
                     else replace(row, reason_code='previous_run', reason='以前下过，只补新内容')
                     if row.decision == 'ready' and row.candidate.editor_key in previous else row for row in analysis.rows)
        return replace(analysis, rows=rows + tuple(getattr(self, '_input_paste_rows', ())))

    def _input_preparation_jobs(self, snapshot, analysis, purpose, selected):
        jobs, seen = [], set()
        for row in analysis.rows:
            item = row.candidate
            if selected and item.id not in selected:
                continue
            if item.raw_url in seen:
                continue
            if row.decision == 'needs_resolution':
                jobs.append(PreparationJob(item.id, item.raw_url, 'short', self.s.proxy_for(item.platform)))
            elif row.decision == 'needs_judgement' and purpose == 'start':
                jobs.append(PreparationJob(item.id, item.url, 'site'))
            seen.add(item.raw_url)
        return jobs

    def _resolve_input_rows(self, candidate_ids):
        return self._input_controller_obj().resolve_selected(candidate_ids)

    def _cancel_input_pending(self, reason='已取消本次准备，原输入已保留'):
        return self._input_controller_obj().cancel_pending(reason)

    def _input_intent_current(self, intent_id):
        controller = self._input_controller_obj()
        return bool(controller._intent and controller._intent.id == intent_id and controller.is_current(controller._intent))

    def _focus_input_row(self, candidate_id):
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("capture")
        analysis = self._input_controller_obj().refresh()
        row = next((row for row in analysis.rows if row.candidate.id == candidate_id), None)
        if row is None or row.candidate.source.source_id != 'input' or row.candidate.source.text_range is None:
            return False
        text = self.input.toPlainText()
        start, end = row.candidate.source.text_range
        cursor = self.input.textCursor()
        u16_start = len(text[:start].encode('utf-16-le')) // 2
        u16_end = len(text[:end].encode('utf-16-le')) // 2
        cursor.setPosition(u16_start)
        cursor.setPosition(u16_end, QTextCursor.KeepAnchor)
        self.input.setTextCursor(cursor)
        v3_edit = getattr(getattr(self, "_v3_capture", None), "edit", None) if getattr(self, "_v3_enabled", False) else None
        if v3_edit is not None:
            vc = v3_edit.textCursor()
            vc.setPosition(min(u16_start, v3_edit.document().characterCount() - 1))
            vc.setPosition(min(u16_end, v3_edit.document().characterCount() - 1), QTextCursor.KeepAnchor)
            v3_edit.setTextCursor(vc)
            v3_edit.setFocus(Qt.OtherFocusReason)
        else:
            self.input.setFocus(Qt.OtherFocusReason)
        return True

    def _remove_input_row(self, candidate_id):
        if not self._focus_input_row(candidate_id):
            return False
        self.input.textCursor().removeSelectedText()
        self._preview_links()
        return True

    def _store_snapshot_choices(self, snapshot):
        options = dict(snapshot.options_view)
        for field in ('images', 'videos', 'audios', 'documents', 'incremental', 'captions'):
            if field in options:
                setattr(self.s, field, options[field])
        self.s.default_max_items = options['max_items']
        self._save_input_choices()

    def _commit_input(self, intent, analysis):
        controller = self._input_controller_obj()
        snapshot = intent.snapshot
        if not controller.is_current(intent):
            return None
        if analysis.bulk:
            # True means an asynchronous import intent, not a successful database admission. G3's real
            # receipt controls clearing/preferences through _input_bulk_receipt below.
            from ..core.bulk_queue import accepts_sites
            text, remainder = snapshot.text, None
            if len(text) <= SMALL_CHARS and not accepts_sites():
                candidates = candidates_from_text(text, snapshot.revision)
                admitted = [item for item in candidates if item.platform not in ('unknown', 'sites')]
                if len(admitted) != len(candidates):
                    if not admitted:
                        reason = SITES_KEPT.format(n=len(candidates))
                        self.notify(reason, level='warn', timeout_ms=10000)
                        return AdmissionReceipt(intent.id, revision=snapshot.revision, state='not_received',
                                                totals=(('accepted', 0), ('rejected', len(candidates))), details=(reason,))
                    remainder = snapshot.text
                    spans = {item.source.text_range for item in admitted if item.source.text_range is not None}
                    for start, end in sorted(spans, reverse=True):
                        remainder = remainder[:start] + remainder[end:]
                    text = '\n'.join(dict.fromkeys(item.raw_url for item in admitted))
            kwargs = dict(force=True, start_when_ready=True, intent_id=intent.id)
            if remainder is not None:
                kwargs.update(source_text=snapshot.text, remaining_text=remainder)
            accepted = self._bulk_add_text(text, **kwargs)
            return AdmissionReceipt(intent.id, revision=snapshot.revision, state='importing' if accepted else 'busy')
        # Re-read only queue/verdict snapshots, using the same candidates/model immediately before admission.
        analysis = self._analyse_input_snapshot(snapshot, controller.targets, controller.resolution_errors, controller.site_verdicts)
        results, consumed, accepted_candidates, task_ids = [], [], set(), []
        self._past_lookup = None
        for row in analysis.rows:
            item = row.candidate
            task_id, status, reason = row.task_id, '', row.reason
            if not bt_enabled() and (item.platform == 'bt' or TM.is_magnet(item.raw_url) or is_web_torrent(item.raw_url)):
                status, reason = 'refused', BT_REMOVED_HINT
            elif row.decision != 'ready':
                status = {'queued_same': 'already_queued', 'queued_other_page': 'busy_other_page',
                          'needs_resolution': 'unresolved', 'needs_judgement': 'unresolved'}.get(row.decision, row.decision)
                if row.decision == 'queued_same' or (row.decision == 'duplicate_input' and row.duplicate_of in accepted_candidates):
                    consumed.append(item)
                    accepted_candidates.add(item.id)
            elif not controller.is_current(intent):
                status, reason = 'cancelled', '输入或选项已改变，原内容已保留'
            else:
                active = self.sched.find_active(item.url)
                if active is not None:
                    if paste_key(active.spec.url) == item.editor_key:
                        status, reason, task_id = 'already_queued', '该链接已经在队列中', active.id
                        consumed.append(item)
                        accepted_candidates.add(item.id)
                    else:
                        status, reason = 'busy_other_page', '同账号的另一页面已在队列中，完成后再加本页'
                else:
                    options = dict(snapshot.options_view)
                    spec = TaskSpec(url=item.url, platform=item.platform, kind=item.kind,
                                    out_dir=self.s.out_dir,
                                    cookies=None if item.platform == 'bt' else self.s.cookie_spec(item.platform),
                                    proxy=self.s.proxy_for(item.platform), options=self._task_options(
                                        item.platform, self.s.stop_on_existing if options['incremental'] else 0))
                    why = ''
                    if item.platform == 'bt':
                        # v0.44: the BT root / options.bt / no proxy as configured now (the gate's component check
                        # included); a missing libtorrent refuses this row only, never the whole admission.
                        from ..core.errors import UnsupportedError
                        from ..core.settings import refresh_bt_spec
                        try:
                            # GUI admission defers target-drive inspection (probe_root=False);
                            # the scheduler hook re-checks the pinned root off the GUI thread.
                            refresh_bt_spec(spec, self.s, probe_root=False)
                        except UnsupportedError as exc:
                            spec, why = None, str(exc)
                    if spec is not None:
                        self._attach_youtube_subtitles(spec)
                    if spec is None:
                        status, reason = ('refused', why) if why else ('cancelled', '已取消文件选择，链接已保留')
                    else:
                        from .resource_admission import admit_prepared

                        status, reason, task_id = admit_prepared(
                            self.sched, spec, past=self._past_task(item.url),
                            intent_id=intent.id, editor_key=item.editor_key)
                        if status in ('added', 'requeued', 'already_queued'):
                            consumed.append(item)
                            accepted_candidates.add(item.id)
            results.append(AdmissionItem(item.id, item.source, item.url if status in ('added', 'requeued') else item.raw_url,
                                          status, reason, task_id))
            if task_id:
                task_ids.append(task_id)
        unique_ids = tuple(dict.fromkeys(task_ids))
        try:
            from ..core.local_wait_view import project
            reasons = project(self.sched.peek_wait_snapshot(unique_ids), unique_ids)
            results = [replace(item, wait_reason='；'.join(reason.text for reason in reasons
                                                        if item.task_id and item.task_id in reason.task_ids))
                       for item in results]
        except (AttributeError, ImportError):
            pass  # the shared wait projection is optional while parallel integration finishes
        if controller.is_current(intent):
            if any(item.status in ('added', 'requeued') for item in results):
                self._store_snapshot_choices(snapshot)
            ranges = [item.source.text_range for item in consumed if item.source.source_id == 'input'
                      and item.source.text_range is not None]
            remaining = snapshot.text
            for start, end in sorted(set(ranges), reverse=True):
                remaining = remaining[:start] + remaining[end:]
            source_items = [row.candidate for row in analysis.rows if row.candidate.source.source_id == 'input']
            consumed_ids = {item.id for item in consumed}
            all_consumed = bool(source_items) and all(item.id in consumed_ids and item.source.text_range is not None
                                                       for item in source_items)
            if ranges:
                self._input_consuming = True
                try:
                    if remaining.strip() and not all_consumed:
                        self.input.setPlainText(remaining)
                    else:
                        self.input.clear()
                finally:
                    self._input_consuming = False
        count = sum(item.status in ('added', 'requeued') for item in results)
        problems = sum(item.status in ('refused', 'unresolved', 'needs_options', 'busy_other_page', 'cancelled') for item in results)
        if count or problems:
            profile_ids = {row.candidate.id for row in analysis.rows if row.candidate.kind == 'profile'}
            hint = (count and not problems and not self._sub_hinted and not len(self.subs)
                    and not any(item.status in ('already_queued', 'duplicate_input', 'duplicate_editor') for item in results)
                    and any(item.candidate_id in profile_ids and item.status in ('added', 'requeued') for item in results))
            if hint:
                self._sub_hinted = True
            text = ("右键主页任务可「加入订阅」，之后用「订阅」补齐新作品" if hint else
                    f'已接收 {count} 个链接' + (f'，{problems} 个仍待处理，原内容已保留' if problems else ''))
            self.notify(text,
                        level='warn' if problems else 'info', timeout_ms=8000)
        else:
            queued_duplicates = sum(item.status == 'already_queued' for item in results)
            if queued_duplicates:
                self.notify(f'跳过 {queued_duplicates} 个已在队列中的链接（同一链接同时只下载一次）', timeout_ms=8000)
        if count and not problems:
            navigate = getattr(self, "set_workspace", None)
            if callable(navigate):
                navigate("downloads")
        return AdmissionReceipt(intent.id, tuple(results), unique_ids, revision=snapshot.revision,
                                state='partial' if count and problems else 'complete')

    @staticmethod
    def _candidate_route(item):
        return _router.Route(item.url, Platform(item.platform), LinkKind(item.kind), item.ident,
                             item.tab, item.list_id, item.section)

    def _input_bulk_receipt(self, data):
        if not isinstance(data, dict):
            return
        controller = self._input_controller_obj()
        intent_id = str(data.get('intent_id') or '')
        intent = controller._intent
        is_file_receipt = data.get('file_results') is not None
        if not is_file_receipt and intent is not None and intent.id == intent_id and controller.is_current(intent) \
                and data.get('state') == 'complete' and int(data.get('accepted') or 0) > 0:
            self._store_snapshot_choices(intent.snapshot)
        batch_ids = tuple(dict.fromkeys(str(value) for value in (data.get('batch_ids') or
                         ((data['receipt_id'],) if data.get('receipt_id') else ())) if value))
        details = []
        file_states = dict(complete='已整理完成', not_received='尚未接收', budget_full='详情容量已满（剩余未接收）',
                           canceled_partial='已取消', interrupted='中断可恢复',
                           source_changed_or_failed='来源改变或读取失败', legacy_modified='旧版整理（详情不完整）')
        for item in tuple(data.get('file_results') or ())[:100]:
            if isinstance(item, dict):
                parts = (item.get('source_name'), file_states.get(item.get('state'), '接收状态待确认'), item.get('reason'))
                details.append('；'.join(str(value)[:500] for value in parts if value))
        receipt = AdmissionReceipt(intent_id, batch_ids=batch_ids,
                                   source_id='files' if is_file_receipt else 'input',
                                   state=str(data.get('state') or 'complete'), totals=tuple((name, int(data.get(name) or 0))
                                   for name in ('accepted', 'duplicates', 'rejected', 'invalid_records', 'warnings', 'undecided')),
                                   details=tuple(details))
        # Durable late imports remain visible in batch management, but cannot take ownership of a
        # newer input receipt (and its Undo scope). Receiving them never implies admission/start.
        if not is_file_receipt and intent_id and (intent is None or intent.id != intent_id):
            return
        controller.receipt = receipt
        controller.receipt_ready.emit(receipt)

    def _input_pasted(self, res) -> None:
        if not res.big and not res.refused:
            revision = getattr(self, '_input_revision', 0)
            rows = []
            for decision in ('duplicate_input', 'duplicate_editor'):
                for i, url in enumerate(getattr(res, decision, ())):
                    source = SourceRef('paste', revision=revision, record_index=i + 1, excerpt=url)
                    candidate = candidate_for_route(safe_classify(url), url, source, f'paste:{revision}:{decision}:{i}')
                    reason = '本次粘贴中重复的链接' if decision == 'duplicate_input' else '该链接已在输入框中'
                    rows.append(InputRow(candidate, decision, decision, reason, ('copy',)))
            self._input_paste_rows = tuple(rows)
        if res.found:
            self._preview_links()              # a completed paste/drop is stable; only typing is debounced
        if not res.dup or getattr(self, "_quiet_paste", False):
            return
        self.notify(DUP_ONE if res.dup == 1 and not res.links else DUP_MANY.format(n=res.dup), timeout_ms=4000)

    def _paste(self):
        """The 粘贴 button: the clipboard's links at the end of the box, the focus in the box.  No link: nothing is
        written, only 「剪贴板里没有链接」.  Files copied in Explorer go the way of a drop."""
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("capture")
        self._wire_paste_notices()
        cb = QGuiApplication.clipboard()
        md = cb.mimeData()
        files = [u.toLocalFile() for u in md.urls() if u.isLocalFile()] if md is not None and md.hasUrls() else []
        if files:
            self._dropped_files(files)
            return
        res = self.input.paste_at_end(mime_link_text(md) if md is not None else cb.text() or "")
        if not res.found:
            self.notify(CLIP_NO_LINK, timeout_ms=4000)
            return
        if res.links:
            self.input.move_to_end()
        v3_edit = getattr(getattr(self, "_v3_capture", None), "edit", None) if getattr(self, "_v3_enabled", False) else None
        if v3_edit is not None:
            if res.links:
                v3_edit.moveCursor(QTextCursor.End)
            v3_edit.setFocus(Qt.OtherFocusReason)
        else:
            self.input.setFocus(Qt.OtherFocusReason)

    def dragEnterEvent(self, e):
        if e.mimeData().hasText() or e.mimeData().hasUrls() or e.mimeData().hasHtml():
            e.acceptProposedAction()

    def dropEvent(self, e):
        cursor = self.input.textCursor()
        cursor.beginEditBlock()
        try:
            self._drop_input_event(e)
        finally:
            cursor.endEditBlock()

    def _drop_input_event(self, e):
        """Accept webpage text and supported link-list files without importing torrents."""
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("capture")
        md = e.mimeData()
        files = [u.toLocalFile() for u in md.urls() if u.isLocalFile()] if md.hasUrls() else []
        text = mime_link_text(md)
        if md.hasUrls():
            present = set(extract_urls(text))
            urls = extract_urls("\n".join(url.toString() for url in md.urls() if not url.isLocalFile()))
            missing = [url for url in urls if url not in present]
            if missing:
                text += ("\n" if text and not text.endswith(("\n", "\r")) else "") + "\n".join(missing)
        e.acceptProposedAction()
        if files:
            self._dropped_files(files)
        if text.strip():
            n = self._place_at_end(text, builtin_only=False)
            # Do not let an empty web-link summary overwrite the torrent/file feedback.
            if n or not files:
                self.notify(f"已添加 {n} 个网页链接" if n else "拖入的内容里没有支持的网页链接", timeout_ms=4000)

    def _dropped_files(self, paths) -> None:
        """Read supported webpage link-list/shortcut files; reject torrents without reading them."""
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("capture")
        paths = [os.path.normpath(str(p)) for p in paths or () if str(p)]
        if not paths:
            return
        torrents = [p for p in paths if p.lower().endswith(".torrent")]
        lists = [p for p in paths if p.lower().endswith(LINK_FILES)]
        shortcuts = [p for p in paths if p.lower().endswith(SHORTCUT_FILES)]
        others = [p for p in paths if p not in torrents and p not in lists and p not in shortcuts]
        if not torrents and not lists and not shortcuts:
            self.notify(FILE_KINDS_ONLY, level="warn", timeout_ms=6000)
            return
        parts: list[str] = []
        warn = False
        shortcut_urls, shortcut_names = [], []
        for path in shortcuts:
            name = os.path.basename(path)
            try:
                shortcut_urls.append(shortcut_link(path))
                shortcut_names.append(name)
            except Exception as exc:  # noqa: BLE001 - malformed local shortcut formats are reported, never executed
                parts.append(FILE_UNREADABLE.format(name=name, why=str(exc)[:120]))
                warn = True
        if shortcut_urls:
            res = self.input.paste_at_end("\n".join(shortcut_urls))
            names = "、".join(shortcut_names[:3]) + (" 等" if len(shortcut_names) > 3 else "")
            parts.append(FILE_LINKS.format(name=names, n=res.links) if res.links
                         else FILE_ALL_THERE.format(name=names, n=res.dup))
        if lists:
            if self._bulk_import_files(lists):
                parts.append(f'正在后台读取 {len(lists)} 个文件，接收后均先暂停，可查看各文件的问题来源')
            else:
                parts.append('正在整理另一批链接，请先等待或取消；本次文件尚未读入')
                warn = True
        if others:
            parts.append(FILE_OTHERS.format(n=len(others)))
        if torrents:
            if bt_enabled():
                added, dup, errors = self._import_torrents(torrents)
                if added:
                    parts.append(f"已添加 {added} 个种子（磁力链接）")
                if dup:
                    parts.append(DUP_ONE if dup == 1 and not added else DUP_MANY.format(n=dup))
                if errors:
                    parts.extend(errors)
                    warn = True
            else:
                parts.append(BT_REMOVED_HINT)
                warn = True
        self.notify("；".join(parts), level="warn" if warn else "info", timeout_ms=8000)

    def _link_file(self, path: str) -> tuple[str, bool]:
        """File selection authorizes background reading only; G3 publishes the real reception receipt."""
        name = os.path.basename(path)
        if not self._bulk_import_file(path):
            return FILE_BULK_BUSY.format(name=name), True
        return f'正在后台读取 {name}，接收结果将在批量管理中显示；尚未开始下载', False

    # ---------------------------------------------------------------- v0.14 .torrent files
    def _import_torrents(self, paths) -> tuple[int, int, list[str]]:
        """v0.44: gate open - a dropped .torrent is read, stored (bt\\torrents) and goes into the box as its compact
        magnet (the trackers stay in the stored file the task reads); gate closed - the historical refusal, nothing
        read.  (added, duplicates, per-file errors)."""
        paths = list(paths or ())
        if not bt_enabled():
            return 0, 0, [f"{os.path.basename(str(path))}：{BT_REMOVED_HINT}" for path in paths]
        added, dup, errors = 0, 0, []
        for path in paths:
            name = os.path.basename(str(path))
            try:
                info = TM.read_torrent(str(path))
                magnet = compact_magnet(info)
                TM.store_torrent(str(path))
                res = self.input.paste_at_end(magnet)
                added += res.links
                dup += res.dup
            except Exception as exc:  # noqa: BLE001 - one unreadable file never stops the others
                errors.append(f"{name}：{str(exc)[:120]}")
        return added, dup, errors

    def _import_torrents_once(self, paths) -> tuple[int, int, list[str]]:
        return self._import_torrents(paths)

    def _torrents_notice(self, added: int, dup: int, errors: list[str], links: int = 0, web: int = 0,
                         extra=()) -> None:
        if not bt_enabled():
            self.notify("；".join((*extra, BT_REMOVED_HINT)), level="warn", timeout_ms=8000)
            return
        parts = list(extra)
        if added:
            parts.append(f"已添加 {added} 个种子（磁力链接）")
        if dup:
            parts.append(DUP_ONE if dup == 1 and not added else DUP_MANY.format(n=dup))
        parts.extend(errors or ())
        self.notify("；".join(parts) if parts else "没有可导入的种子",
                    level="warn" if errors else "info", timeout_ms=8000)

    def _open_torrent_files(self) -> int:
        """v0.44: gate open - the .torrent files go the drop way (read, stored, compact magnet into the box);
        gate closed - the historical notice, no file dialog."""
        if not bt_enabled():
            self.notify(BT_REMOVED_HINT, level="warn", timeout_ms=8000)
            return 0
        from PySide6.QtWidgets import QFileDialog
        paths, _ = QFileDialog.getOpenFileNames(self, "选择种子文件", "", "种子文件 (*.torrent)")
        if not paths:
            return 0
        added, dup, errors = self._import_torrents(paths)
        self._torrents_notice(added, dup, errors)
        return added

    def _date_toggled(self, on: bool):
        self.date_from.setEnabled(on)
        self.date_to.setEnabled(on)
        self._preview_links()

    def _date_range(self) -> tuple[str | None, str | None]:
        """(date_from, date_to) as "YYYYMMDD" for TaskOptions; (None, None) when the box is unchecked."""
        if not self.cb_date.isChecked():
            return None, None
        a, b = self.date_from.date(), self.date_to.date()
        if a > b:
            a, b = b, a
        return a.toString("yyyyMMdd"), b.toString("yyyyMMdd")

    def _schedule_preview(self, *a):
        """Debounce typing without delaying explicit refreshes after dates or background decisions changed."""
        timer = getattr(self, "_preview_timer", None)
        if timer is None:
            timer = self._preview_timer = QTimer(self, singleShot=True, interval=150)
            timer.timeout.connect(lambda: self._preview_links() if not getattr(self, "_exit_saved", False) else None)
        timer.start()

    def _preview_links(self, *a):
        """Render the shared local analysis. This path never authorizes a request or reads Cookies."""
        self._wire_paste_notices()
        self._input_controller_obj().refresh()

    def _render_input_analysis(self, analysis):
        """Both typing and explicit preparation completion render the supplied model, without re-analysis."""
        if analysis.bulk:
            text = (BULK_PREVIEW.format(n=analysis.source_count) if analysis.source_count is not None
                    else BULK_PREVIEW_BIG.format(n=analysis.physical_lines or 0))
            self._set_preview(text)
            return
        rows = analysis.rows
        if not rows:
            self._set_preview("")
            self._apply_capture_guide(())
            return
        labels = [self._input_row_label(row) for row in rows]
        if len(rows) == 1:
            text = "识别到：" + labels[0]
        else:
            counts = analysis.counts
            warnings = [(counts['refused'], '个不支持'), (counts['needs_resolution'], '个短链接待解析'),
                        (counts['needs_judgement'], '个暂未判定'),
                        (counts['queued_same'], '个已在队列中'),
                        (counts['queued_other_page'], '个同账号其他页需稍后加入'),
                        (counts['duplicate_input'] + counts['duplicate_editor'], '个重复会合并'),
                        (sum(row.reason_code == 'previous_run' for row in rows), '个以前下过'),
                        (counts['needs_options'], '个需选择下载内容')]
            notes = [f"{n} {label}" for n, label in warnings if n]
            text = MULTI_HEAD.format(n=len(rows)) + ('（⚠ ' + ' · '.join(notes) + '）' if notes else '')
            groups = {}
            for row in rows:
                if row.decision == 'refused':
                    continue
                platform = Platform(row.candidate.platform)
                name = PLATFORM_LABELS.get(platform, _sites.LABEL)
                groups.setdefault(name, []).append(LinkKind(row.candidate.kind))
            if groups:
                parts = []
                for name, kinds in sorted(groups.items(), key=lambda group: -len(group[1])):
                    if (name not in (_sites.LABEL, PLATFORM_LABELS[Platform.BT]) and len(set(kinds)) == 1
                            and kinds[0] not in (LinkKind.UNKNOWN, LinkKind.SHORT)):
                        name += ' ' + KIND_LABELS[kinds[0]]
                    parts.append(f'{name} {len(kinds)}')
                text += '：' + ' · '.join(parts)
        pacing = self._pacing_preview(rows)
        if pacing:
            text += '；' + pacing
        d0, d1 = self._date_range()
        if d0:
            def date(d):
                return f'{d[:4]}-{d[4:6]}-{d[6:]}'
            text += f' · 日期 {date(d0)} ~ {date(d1)}'
        listing = [f'{label}  {row.candidate.raw_url}' for label, row in zip(labels[:PREVIEW_LIST_MAX], rows)]
        if len(rows) > PREVIEW_LIST_MAX:
            listing.append(f'…还有 {len(rows) - PREVIEW_LIST_MAX} 个')
        self._set_preview(text, text + '\n\n' + '\n'.join(listing) if len(rows) > 1 else text)
        self._apply_capture_guide(rows)
        pending = [row.candidate.url for row in rows if row.decision == 'needs_judgement']
        if pending:
            self._judge_sites(pending)

    def _apply_capture_guide(self, rows) -> None:
        guide = getattr(self, "capture_guide", None)
        if guide is None:
            return
        platforms = {row.candidate.platform for row in rows if row.decision != "refused"}
        mode = guide.apply(platforms)
        options = getattr(self, "options_btn", None)
        workbench = getattr(self, "media_workbench", None)
        if options is not None:
            options.setVisible(mode != "netdisk")
        if workbench is not None:
            workbench.setVisible(mode != "netdisk")
        if getattr(self, "_netdisk_code_sync", False):
            return
        from ..engines.netdisk import text_pwd
        code = text_pwd(self.input.toPlainText())
        if guide.pwd.text() != code:
            guide.pwd.blockSignals(True)
            guide.pwd.setText(code)
            guide.pwd.blockSignals(False)

    def _sync_netdisk_code(self, code: str) -> None:
        if getattr(self, "_netdisk_code_sync", False):
            return
        from .capture_guide import merge_access_code
        current = self.input.toPlainText()
        merged = merge_access_code(current, code)
        if merged == current:
            return
        self._netdisk_code_sync = True
        try:
            self.input.setPlainText(merged)
        finally:
            self._netdisk_code_sync = False

    def _input_row_label(self, row):
        item = row.candidate
        route = self._candidate_route(item)
        if row.reason_code == 'web_torrent':
            return _web_torrent_label()
        if item.platform == 'bt':
            if item.kind != 'single' or not item.ident:
                return BAD_MAGNET_LABEL
            label = self._bt_label(item.raw_url, route)
        elif item.platform == 'youtube':
            label = self._yt_label(item.raw_url, route)
        elif item.platform in ('sites', 'unknown'):
            label = _sites.LABEL + ('·' + _sites.registrable_domain(urlparse(item.url).hostname or '')
                                    if item.platform == 'sites' else '·暂未判定')
        else:
            label = f'{PLATFORM_LABELS[route.platform]}·{KIND_LABELS[route.kind]}'
            if item.tab:
                label = (f'{PLATFORM_LABELS[route.platform]}·{item.tab}（不支持）' if item.kind == 'unknown'
                         else label + f'（{item.tab}，不支持）')
        if row.decision == 'needs_resolution':
            label = f'{PLATFORM_LABELS[route.platform]}·{row.reason}'
        elif row.decision == 'queued_same':
            label += QUEUED_MARK
        elif row.decision in ('duplicate_input', 'duplicate_editor'):
            label += '（重复会合并）'
        elif row.reason and row.decision not in ('ready', 'refused'):
            label += '（' + row.reason + '）'
        elif row.decision == 'refused' and not item.tab:
            label = '⚠ ' + row.reason
        if row.reason_code == 'previous_run':
            label += PAST_MARK
        if item.url != item.raw_url and _router.is_short_url(item.raw_url):
            source = safe_classify(item.raw_url)
            if source.platform != route.platform:
                label = f'{PLATFORM_LABELS[source.platform]}短链接 → ' + label
        return label

    def _pacing_preview(self, rows) -> str:
        n = sum(row.candidate.platform == 'instagram' and row.candidate.kind == 'profile'
                and row.decision != 'refused' for row in rows)
        if n < 20:
            return ""
        try:
            cfg = self.sched.pacing_for("instagram")
            if not cfg or cfg.get("mode") == "off":
                return ""
            if cfg.get("mode") == "after_block":
                recent = self.sched.soft_blocks().get("instagram", {})
                import time

                if not recent or time.time() - float(recent.get("at", 0)) >= float(cfg.get("after_block_h", 24)) * 3600:
                    return ""
            low, high = cfg.get("rest_s", (30, 90))
            import math

            return (f"每个主页之后休息 {low:g}–{high:g} 秒，{n} 个主页至少多用约 "
                    f"{math.ceil((n - 1) * low / 60)}–{math.ceil((n - 1) * high / 60)} 分钟")
        except (AttributeError, TypeError, ValueError):
            return ""

    def _set_preview(self, text: str, tip: str | None = None) -> None:
        self._preview_full = text                 # full text in the tooltip; the label shows an elided copy
        self.preview.setToolTip(text if tip is None else tip)
        self._relayout_preview()

    def _count_preview(self, rows) -> str:
        """「识别到 30 个链接（⚠ 2 个不支持 · 1 个已在队列中 · 3 个重复会合并）：Instagram 主页 8 · X 6 · …」."""
        refused = sum(1 for row in rows if row[4])
        keys: dict[str, int] = {}
        queued = 0
        previous = 0
        groups: dict[str, list] = {}
        for u, r, _label, group, bad, kind in rows:
            if bad:
                continue
            k = link_key(r.url)
            keys[k] = keys.get(k, 0) + 1
            if keys[k] == 1 and self._link_queued(u, r):
                queued += 1
            elif keys[k] == 1 and self._past_task(r.url):
                previous += 1
            groups.setdefault(group, []).append(kind)
        dup = sum(n - 1 for n in keys.values())
        warn = []
        if refused:
            warn.append(f"{refused} 个不支持")
        if queued:
            warn.append(f"{queued} 个已在队列中")
        if dup:
            warn.append(f"{dup} 个重复会合并")
        if previous:
            warn.append(f"{previous} 个以前下过")
        head = MULTI_HEAD.format(n=len(rows)) + ("（⚠ " + " · ".join(warn) + "）" if warn else "")
        parts = []
        for group, kinds in sorted(groups.items(), key=lambda g: -len(g[1])):
            name = group
            if (group not in (_sites.LABEL, PLATFORM_LABELS[Platform.BT]) and len(set(kinds)) == 1
                    and kinds[0] not in (LinkKind.UNKNOWN, LinkKind.SHORT)):
                name += " " + KIND_LABELS[kinds[0]]
            parts.append(f"{name} {len(kinds)}")
        return head + ("：" + " · ".join(parts) if parts else "")

    def _link_queued(self, url: str, r) -> bool:
        try:
            target = r.url if r.platform != Platform.UNKNOWN else url
            return bool(self.sched.find_active(target) or self._bulk_has_active(target))
        except Exception:  # noqa: BLE001 - a hint only
            return False

    def _input_route(self, url: str):
        """Resolved targets use their own platform identity; offline wrappers never require a preview request."""
        target = _router.unwrap_share_url(url)
        r = safe_classify(target)
        if r.kind == LinkKind.SHORT:
            final = self._short_resolved(url) or self._short_resolved(target)
            if final:
                r = safe_classify(_router.unwrap_share_url(final))
        return r

    def _past_task(self, url: str):
        cache = getattr(self, "_past_lookup", None)
        if cache is None:
            cache = self._past_lookup = {}
            try:
                for task in list(self.sched.tasks.values()):
                    if task.status != DONE or getattr(task, "bulk_batch", "") or self._bulk_owns(task.id):
                        continue
                    key = paste_key(task.spec.url)
                    old = cache.get(key)
                    if old is None or (task.ended or 0) >= (old.ended or 0):
                        cache[key] = task
            except (AttributeError, RuntimeError):
                return None
        task = cache.get(paste_key(url))
        return task if task is not None and task.status == DONE else None

    def _link_label(self, u: str, r, resolve: bool) -> tuple:
        """(label, group, refused, waiting for a short link, kind) of one link of the preview; group None: a
        其他网站 link not judged yet; kind: the resolved target's for a short link."""
        unwrapped = _router.unwrap_share_url(u)
        if unwrapped != u:
            target = safe_classify(unwrapped)
            label, group, refused, wait, kind = self._link_label(unwrapped, target, resolve)
            return f"{PLATFORM_LABELS[r.platform]}短链接 → {label}", group, refused, wait, kind
        if r.platform == Platform.BT:
            if not bt_enabled():
                return BT_REMOVED_HINT, "", True, False, r.kind
            label = self._bt_label(u, r)
            bad = label == BAD_MAGNET_LABEL or bool(r.tab)
            return label, PLATFORM_LABELS[r.platform], bad, False, r.kind
        if r.platform == Platform.YOUTUBE:
            label = self._new_platform_label(u, r)
            bad = label == BAD_MAGNET_LABEL or bool(r.tab)
            return label, PLATFORM_LABELS[r.platform], bad, False, r.kind
        if r.platform == Platform.UNKNOWN:
            if is_web_torrent(u):
                return _web_torrent_label(), "", True, False, r.kind
            if not is_parsable(u):
                return f"⚠ {_sites.REASON_BAD_LINK}", "", True, False, r.kind
            m = _sites.match_cached(u)
            if m is None:
                return _sites.LABEL_UNDECIDED, None, False, False, r.kind
            ok = m.verdict in ("ok", "undecided")
            return m.label(), _sites.LABEL if ok else "", not ok, False, r.kind
        plat = PLATFORM_LABELS[r.platform]
        label = f"{plat}·{KIND_LABELS[r.kind]}"
        why = _router.page_refusal(u)
        if why:
            return f"⚠ {plat}·{why}", "", True, False, r.kind
        if r.tab:                             # v0.13: a pasted 喜欢 / 直播 … link, as a short link's target
            # (v0.13 final review: a link that is no profile - a live room - says what it is, not 「未知」)
            label = (f"{plat}·{r.tab}（不支持）" if r.kind == LinkKind.UNKNOWN
                     else label + f"（{r.tab}，不支持）")
        pending, kind, group = False, r.kind, plat
        if r.kind == LinkKind.SHORT and is_short_profile_link(u) and resolve:
            final = self._short_resolved(u)
            if final:
                r2 = safe_classify(final)
                if r2.platform != Platform.UNKNOWN and r2.kind != LinkKind.SHORT:
                    label, group, bad, _wait, kind = self._link_label(final, r2, False)
                    if r2.platform != r.platform:
                        label = f"{plat}短链接 → " + label
                    return label, group, bad, False, kind
                elif r2.platform == Platform.UNKNOWN:
                    why = _sites.match_cached(final)
                    text = getattr(why, "reason", "") or "目标网站无法识别，请直接粘贴展开后的链接"
                    return f"⚠ {plat}短链接 → {text}", "", True, False, r2.kind
            elif u not in self._short_cache_dict():
                label += "（解析中…）"
                pending = True
        if not pending and self._past_task(self._input_route(u).url):
            label += PAST_MARK
        return label, group, bool(r.tab), pending, kind

    # ---------------------------------------------------------------- v0.17 其他网站 in the preview
    def _judge_sites(self, urls) -> None:
        """At most one offline matcher worker; failed/unready URLs do not create an automatic retry loop."""
        worker = getattr(self, '_sites_worker', None)
        if worker is not None and worker.isRunning():
            return
        token = self._input_snapshot().token
        if getattr(self, '_sites_attempt_token', None) != token:
            self._sites_attempt_token, self._sites_attempted = token, set()
        attempted = self._sites_attempted
        todo = tuple(u for u in dict.fromkeys(urls) if u not in attempted)[:SITES_BATCH]
        if not todo:
            return
        attempted.update(todo)
        self._sites_busy = set(todo)
        def work(stop):
            output = []
            for url in todo:
                if stop():
                    break
                try:
                    output.append((url, _sites.match(url)))
                except Exception:
                    output.append((url, None))
            return token, tuple(output)
        worker = self._sites_worker = FnWorker(work)
        worker.done.connect(self._on_sites_judged, Qt.QueuedConnection)
        worker.start()
        release(worker)

    def _on_sites_judged(self, result, error) -> None:
        self._sites_worker = None
        self._sites_busy = set()
        if getattr(self, '_exit_saved', False) or result is None:
            return
        token, rows = result
        self._input_controller_obj().remember_sites(rows)
        if self._input_snapshot().token == token:
            self._preview_links()

    # ---------------------------------------------------------------- v0.14 previews of YouTube / BT links
    def _new_platform_label(self, url: str, r) -> str:
        """「YouTube·主页」「YouTube·单个（链接里的播放列表不下）」「磁力·<名称>（5.9 GB，12 个 Tracker）」
        「种子·<名称> · 5.9 GB · 12 个文件 · 私有种子」 …, with 「（已在队列中）」 for one queued already (another
        spelling of it included)."""
        if r.platform == Platform.BT:
            if not bt_enabled():
                return BT_REMOVED_HINT
            label = self._bt_label(url, r)
        else:
            label = self._yt_label(url, r)
        queued = bool(r.ident) and r.key() in self._queued_new_keys()
        return label + (QUEUED_MARK if queued and not r.tab else "")

    def _queued_new_keys(self) -> set:
        """The keys of the unfinished YouTube / BT tasks (the preview runs on every key press: only those are looked
        at, never the whole list)."""
        try:
            tasks = list(self.sched.tasks.values())
        except Exception:  # noqa: BLE001 - a hint only
            return set()
        return {k for t in tasks if t.unfinished and t.spec.platform in self._queued_new_platforms()
                for k in (new_platform_key(t.spec.url),) if k}

    @staticmethod
    def _queued_new_platforms() -> set:
        platforms = {Platform.YOUTUBE.value}
        if bt_enabled():
            platforms.add(Platform.BT.value)
        return platforms

    @staticmethod
    def _bt_label(url: str, r) -> str:
        """v0.44: 「磁力·<名称>（大小）」 while the gate is open; the retirement hint while it is closed."""
        if not bt_enabled():
            return BT_REMOVED_HINT
        if r.kind == LinkKind.UNKNOWN or not r.ident:
            return BAD_MAGNET_LABEL
        name = TM.parse_magnet(url).name if TM.is_magnet(url) else ""
        label = "磁力·" + (name or KIND_LABELS.get(r.kind, "单个"))
        size = magnet_size(url)
        return label + (f"（{size_text(size)}）" if size else "")

    @staticmethod
    def _yt_label(url: str, r) -> str:
        plat = PLATFORM_LABELS[r.platform]
        kind = "播放列表" if r.kind == LinkKind.COLLECTION else KIND_LABELS[r.kind]
        if r.tab:
            return f"{plat}·{r.tab}（不支持）" if r.kind == LinkKind.UNKNOWN else f"{plat}·{kind}（{r.tab}，不支持）"
        label = f"{plat}·{kind}"
        if r.kind == LinkKind.SINGLE:
            try:
                has_list = "list" in {k.lower() for k in parse_qs(urlparse(url).query)}
            except ValueError:
                has_list = False
            if has_list:
                label += YT_LIST_IGNORED
        elif r.kind == LinkKind.PROFILE:
            label += YT_SECTION_MARKS.get(r.section, "")
        return label

    # ---------------------------------------------------------------- short links (v0.11)
    def _short_cache_dict(self) -> dict:
        """``{short link: final url ('' = could not be resolved)}`` of this session."""
        controller = getattr(self, '_input_control', None)
        if controller is not None:
            return controller._targets
        c = getattr(self, "_short_cache", None)
        if c is None:
            c = self._short_cache = {}
        return c

    def _short_resolved(self, url: str) -> str:
        """The target of a share short link when it was resolved in this session ('' = unknown / failed)."""
        return self._short_cache_dict().get(url) or ""

    def _short_timer_obj(self) -> QTimer:
        t = getattr(self, "_short_timer", None)
        if t is None:
            t = self._short_timer = QTimer(self, singleShot=True, interval=PREVIEW_SHORT_DELAY_MS,
                                           timeout=self._resolve_preview_shorts)
        return t

    def _resolve_preview_shorts(self) -> None:
        """Compatibility for an explicit caller; the preview timer never calls this in v0.19."""
        controller = self._input_controller_obj()
        rows = controller.refresh().rows
        self._resolve_input_rows(tuple(row.candidate.id for row in rows if row.decision == 'needs_resolution'))

    def _on_preview_shorts(self, result, error) -> None:
        cache = self._short_cache_dict()
        busy = getattr(self, "_short_busy", set())
        for u, final in result or []:
            cache[u] = final
            busy.discard(u)
        self._preview_links()

    def _youtube_input_identity(self):
        from ..core.youtube_subtitles import video_id

        urls = extract_urls(self.input.toPlainText())
        if len(urls) != 1:
            raise ValueError("请在输入框保留一个 YouTube 单视频链接，再选择字幕。")
        return video_id(urls[0]), urls[0]

    def _invalidate_youtube_subtitles(self):
        self._youtube_subtitle_choice = None
        dialog = getattr(self, "_youtube_subtitle_dialog", None)
        if dialog is not None:
            dialog.invalidate()
        button = getattr(self, "youtube_subtitles_button", None)
        if button is not None:
            button.setText("选择 YouTube 字幕…")
        self._update_options_summary()

    def _choose_youtube_subtitles(self):
        from .youtube_subtitles_dialog import YouTubeSubtitlesDialog

        try:
            _ident, url = self._youtube_input_identity()
        except ValueError as error:
            self.notify(str(error), level="warn")
            return
        self.options_flyout.dismiss()
        dialog = YouTubeSubtitlesDialog(url, self, selected=getattr(self, "_youtube_subtitle_choice", None),
            current_video=lambda: self._youtube_input_identity()[0], proxy=self.s.proxy_for("youtube"))
        self._youtube_subtitle_dialog = dialog
        try:
            if dialog.exec():
                self._youtube_subtitle_choice = dialog.choice
                count = len(dialog.choice["tracks"]) if dialog.choice else 0
                self.youtube_subtitles_button.setText(f"YouTube 字幕：{count} 项" if count else "YouTube 字幕：不下载")
                self._input_options_changed()
                self._update_options_summary()
        finally:
            self._youtube_subtitle_dialog = None
            dialog.shutdown()
            dialog.deleteLater()

    def _attach_youtube_subtitles(self, spec):
        import copy
        from ..core.youtube_subtitles import video_id

        choice = getattr(self, "_youtube_subtitle_choice", None)
        if choice and spec.platform == "youtube" and spec.kind == "single":
            if video_id(spec.url) == choice["video_id"]:
                spec.options.youtube_subtitles = copy.deepcopy(choice)

    def _task_options(self, platform: str, stop_on_existing: int, images: bool | None = None,
                      videos: bool | None = None) -> TaskOptions:
        """TaskOptions from the input box's controls (pasted links; subscriptions use ``_sub_task_options``)."""
        d0, d1 = self._date_range()
        options = self._options(platform, stop_on_existing,
                             self.cb_img.isChecked() if images is None else images,
                             self.cb_vid.isChecked() if videos is None else videos,
                             max_items=self.max_items.value() or None, captions=self.cb_captions.isChecked(),
                             date_from=d0, date_to=d1)
        options.audios = self.cb_audio.isChecked()
        options.documents = self.cb_documents.isChecked()
        return options

    def _sub_task_options(self, platform: str, sub, images: bool, videos: bool) -> TaskOptions:
        """A subscription update's options (v0.11): every post, no date range, captions as saved in the settings
        (``Settings.captions``) - never the input box's 最多 N 条 / 日期范围 / 保存文案.  The subscription's own
        最多 N 条 / 保存文案 / 画质上限 overrides win; ``images`` / ``videos`` are already resolved by the caller."""
        cap = getattr(sub, "captions", None)
        opts = self._options(platform, self.s.stop_on_existing, images, videos,
                             max_items=getattr(sub, "max_items", None) or None,
                             captions=bool(self.s.captions) if cap is None else bool(cap))
        h = getattr(sub, "max_height", None)
        if h is not None and hasattr(opts, "max_height"):
            opts.max_height = int(h)
        return opts

    def _options(self, platform: str, stop_on_existing: int, images: bool, videos: bool, max_items=None,
                 captions: bool = False, date_from=None, date_to=None) -> TaskOptions:
        kw = dict(max_items=max_items, images=images, videos=videos,
                  file_workers=self.s.file_workers,
                  sleep=float(self.s.sleep.get(platform, 1.0)),
                  stop_on_existing=stop_on_existing,
                  captions=bool(captions),
                  date_from=date_from, date_to=date_to)
        kw["audios"] = bool(getattr(self.s, "audios", True))
        kw["documents"] = bool(getattr(self.s, "documents", True))
        if "chunks" in getattr(TaskOptions, "__dataclass_fields__", {}):   # parallel range-chunks per large file
            kw["chunks"] = max(1, int(self.s.chunks_per_file or 1))
        if "speed_limit_kb" in getattr(TaskOptions, "__dataclass_fields__", {}):  # per-task speed limit (KB/s)
            kw["speed_limit_kb"] = max(0, int(self.s.speed_limit_kb or 0))
        if "max_height" in getattr(TaskOptions, "__dataclass_fields__", {}):      # quality / size caps (v0.8)
            kw["max_height"] = self.s.max_height_for(platform)
            kw["max_file_mb"] = self.s.file_size_cap()
        return TaskOptions(**kw)

    def _add_tasks(self):
        """An explicit start intent: prepare unresolved inputs, then admit once on the GUI thread."""
        controller = self._input_controller_obj()
        return controller.begin_start(self._input_snapshot(for_start=True))

    def _tell_paused_platforms(self, added: dict) -> None:
        """「已添加 3 个 Instagram 任务；Instagram 已暂停，它们会等着」 with [继续本平台] (one paused platform; each its
        own button when there are more)."""
        try:
            paused = set(self.sched.paused_platforms() or {})
        except Exception:  # noqa: BLE001 - a hint only
            return
        hit = [(p, n) for p, n in added.items() if p in paused and n]
        if not hit:
            return
        parts, actions = [], []
        for p, n in hit:
            label = PLATFORM_LABELS.get(Platform(p), p) if p in Platform._value2member_map_ else p
            parts.append(PAUSED_ADDED.format(n=n, label=label))
            actions.append((RESUME_ONE if len(hit) == 1 else f"继续 {label}",
                            lambda p=p: self._resume_platform(p)))
        self.notify("；".join(parts), level="warn", timeout_ms=15000, actions=actions)

    def _save_input_choices(self) -> None:
        """settings.json with the box's choices (图片 / 视频 / 增量 / 文案 / 最多 N 条); a failed write is told by
        ``_write_failed('settings', exc)`` - 开始下载 has done its work already."""
        try:
            self.s.save()
        except Exception as exc:  # noqa: BLE001 - a settings file that cannot be written never undoes 开始下载
            hook = getattr(self, "_write_failed", None)
            if callable(hook):
                try:
                    hook("settings", exc)
                except Exception:  # noqa: BLE001
                    pass
            return
        ok = getattr(self, "_write_ok", None)
        if callable(ok):
            try:
                ok("settings")
            except Exception:  # noqa: BLE001
                pass

    def _store_input_choices(self):
        self.s.images, self.s.videos = self.cb_img.isChecked(), self.cb_vid.isChecked()
        self.s.audios, self.s.documents = self.cb_audio.isChecked(), self.cb_documents.isChecked()
        self.s.incremental = self.cb_incr.isChecked()
        self.s.captions = self.cb_captions.isChecked()
        self.s.default_max_items = self.max_items.value()
        self._save_input_choices()

    def _unknown_line(self, url: str) -> str:
        """A refused link with the 其他网站 matcher's reason (when it gave one)."""
        if not is_parsable(url):
            return f"{url}（{_sites.REASON_BAD_LINK}）"
        r = self._input_route(url)
        why = _router.page_refusal(r.url)
        if why:
            return f"{url}（{PLATFORM_LABELS[r.platform]}：{why}）"
        if r.platform == Platform.UNKNOWN and r.url != url:
            m = _sites.match_cached(r.url)
            why = getattr(m, "reason", "") or "目标网站无法识别，请直接粘贴展开后的链接"
            return f"{url}（{why}；展开后：{r.url}）"
        m = _sites.match_cached(url)
        why = getattr(m, "reason", "") if m is not None and m.verdict not in ("ok", "undecided") else ""
        return f"{url}（{why}）" if why else url

    # ---------------------------------------------------------------- v0.14 BT tasks
    def _bt_links_ready(self, bt_links) -> bool:
        """Retired admission hook; never opens the removed BT notice/settings."""
        return False

    def _bt_task_spec(self, url: str, r) -> tuple:
        return None, BT_REMOVED_HINT

    def _pick_bt_files(self, info, root: str, ask_all: bool = False, selected=None, progress=None,
                       ok_text: str = "选择文件"):
        return None

    def keyPressEvent(self, e):  # noqa: N802 - the window's only override (contract C8)
        """Ctrl+V that no text box took (the focus on the task list, a button, nowhere): the clipboard's links go to
        the end of the link box and the focus into it, as the 粘贴 button does.  A text box keeps its own paste."""
        if e.matches(QKeySequence.Paste) and getattr(self, "input", None) is not None:
            e.accept()
            self._paste()
            return
        super().keyPressEvent(e)

    def _on_clipboard(self):
        """The clipboard watch (v0.17): only links of a built-in platform (never 其他网站), never what COZONE put on
        the clipboard itself (its own copies, Ctrl+C / Ctrl+X in the box), nothing from a text over 64 KB, at the end
        of the box; told only when a link was added."""
        if not self.s.watch_clipboard:
            return
        cb = QGuiApplication.clipboard()
        t = cb.text() or ""
        if t == self._last_clip:
            return
        self._last_clip = t
        if cb.ownsClipboard() or len(t) > SMALL_CHARS:
            return
        self._wire_paste_notices()
        self._quiet_paste = True                  # (a link already in the box: nothing is told)
        try:
            n = self.input.paste_at_end(t, keep=is_builtin_link).links
        finally:
            self._quiet_paste = False
        if n:
            self.notify(f"已从剪贴板添加 {n} 个链接", timeout_ms=4000)
