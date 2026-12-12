"""Unified Discover Hub: Magnet Resource Search + Music Studio + Ebook Discovery."""
from __future__ import annotations

import uuid

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core import bt_policy
from ...core.aggregation_models import CatalogItem, DownloadOption
from ...core.collection_admission import create_collection_spec
from ...core.models import TaskOptions
from ...core.search_history_store import shared_search_history_store, should_record_query
from ...core import settings as _settings
from .discover_admission import AdmissionResults, AdmissionRow
from .motion import FadeSlideStack, ShimmerSkeleton, bind_frame_clock, motion_enabled
from .search_history_bar import SearchHistoryBar
from .theme import studio_theme
from .widgets import PillSegment, StudioCard, StudioPageHeader, _bind_theme_changed

# Failure-message markers that indicate a proxy/network problem worth a contextual CTA.
_PROXY_HINT_MARKERS = ("proxy", "代理", "timeout", "超时", "connect", "连接", "403", "clash", "ssl")


class DiscoverHubPage(QWidget):
    """Unified Discover Center integrating Resource Search, Netdisk Search, Music, and Ebooks."""

    submitted = Signal()
    locate_task_requested = Signal(str)
    open_bt_settings = Signal()
    open_accounts_requested = Signal(str)
    open_in_sniff_requested = Signal(str)
    open_in_sniff_with_code = Signal(str, str)
    inspect_requested = Signal(str, object)  # title, QWidget -> SlideDrawer
    music_state_changed = Signal()
    music_search_requested = Signal(str)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self._proxy_manager = None
        self._proxy_dialog = None
        self._built: dict[str, bool] = {"magnet": False, "netdisk": False, "music": False, "ebooks": False}
        self._widgets: dict[str, QWidget] = {}
        self._controllers: list = []
        self._collection_stores: dict[str, object] = {}
        self._collection_ctrls: dict[str, object] = {}
        self._collection_proxies: dict[str, str | None] = {}
        self._visible_tabs: tuple[str, ...] = ("magnet", "netdisk", "ebooks")
        self._current_tab_key: str = "magnet"
        self._base_tab_labels: dict[str, str] = {
            "magnet": "资源磁力",
            "netdisk": "网盘聚合",
            "music": "音乐工坊",
            "ebooks": "电子书",
        }
        self._tab_counts: dict[str, int | None] = {k: None for k in self._base_tab_labels}
        self._tab_states: dict[str, str] = {k: "idle" for k in self._base_tab_labels}
        self._tab_errors: dict[str, str] = {k: "" for k in self._base_tab_labels}
        # Deferred async failure notes: AggregationController always emits search_finished after
        # failed (with empty pages when everything failed), so the final state is decided there.
        self._tab_failures: dict[str, str] = {k: "" for k in self._base_tab_labels}
        self._last_fed_keyword: str = ""
        self._search_generation: int = 0
        self._syncing_query: bool = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 16)
        lay.setSpacing(12)

        # Unified Page Header + 3-way Pure Acquisition Segment + single primary search bar
        self.seg = PillSegment(
            [(k, self._base_tab_labels[k]) for k in self._visible_tabs],
            self,
        )
        self.seg.changed.connect(self._on_tab_changed)

        self.page_header = StudioPageHeader("全网搜源", segment=self.seg, parent=self)
        self.fed_input = QLineEdit(self)
        self.fed_input.setAccessibleName("搜索磁力、网盘和电子书")
        self.fed_input.setClearButtonEnabled(True)
        self.fed_input.setMinimumWidth(168)
        self.fed_input.setMaximumWidth(240)
        self.fed_input.setFixedHeight(32)
        self.fed_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._fed_search_act = self.fed_input.addAction(
            studio_theme.icon("search", "subtle", 14), QLineEdit.LeadingPosition
        )
        self.fed_input.returnPressed.connect(self._search_current_tab)
        self.fed_input.textChanged.connect(self._on_fed_input_changed)
        self.page_header.add_action(self.fed_input)

        self.search_cur_btn = QPushButton("搜当前", self)
        self.search_cur_btn.setProperty("tier", "primary")
        self.search_cur_btn.setFixedHeight(32)
        self.search_cur_btn.setCursor(Qt.PointingHandCursor)
        self.search_cur_btn.setToolTip("搜索当前选中分区")
        self.search_cur_btn.clicked.connect(self._search_current_tab)
        self.page_header.add_action(self.search_cur_btn)

        self.fed_btn = QPushButton("三源齐搜", self)
        self.fed_btn.setProperty("chrome", "tool")
        self.fed_btn.setProperty("tier", "ghost")
        self.fed_btn.setFixedHeight(28)
        self.fed_btn.setIcon(studio_theme.icon("layers", "muted", 13))
        self.fed_btn.setCursor(Qt.PointingHandCursor)
        self.fed_btn.setToolTip("同时搜索磁力、网盘和电子书")
        self.fed_btn.clicked.connect(lambda: self.search_all_tabs(self.fed_input.text()))
        self.page_header.add_action(self.fed_btn)

        self.retry_search_btn = QPushButton("重试", self)
        self.retry_search_btn.setProperty("chrome", "tool")
        self.retry_search_btn.setProperty("tier", "ghost")
        self.retry_search_btn.setFixedHeight(28)
        self.retry_search_btn.setIcon(studio_theme.icon("sync", "muted", 13))
        self.retry_search_btn.setCursor(Qt.PointingHandCursor)
        self.retry_search_btn.setToolTip("重试失败分区，保留其他结果")
        self.retry_search_btn.clicked.connect(self._retry_current_tab)
        self.retry_search_btn.hide()
        self.page_header.add_action(self.retry_search_btn)

        # Contextual CTA only shown when a source fails with proxy/network error
        self.proxy_hint_btn = QPushButton("搜索代理", self)
        self.proxy_hint_btn.setProperty("chrome", "tool")
        self.proxy_hint_btn.setProperty("tier", "ghost")
        self.proxy_hint_btn.setFixedHeight(28)
        self.proxy_hint_btn.setIcon(studio_theme.icon("globe", "muted", 13))
        self.proxy_hint_btn.setCursor(Qt.PointingHandCursor)
        self.proxy_hint_btn.setToolTip("来源连接受限，可配置搜索代理")
        self.proxy_hint_btn.clicked.connect(self.open_proxy_manager)
        self.proxy_hint_btn.hide()
        self.page_header.add_action(self.proxy_hint_btn)

        self.src_btn = QPushButton("磁力源", self)
        self.src_btn.setProperty("chrome", "tool")
        self.src_btn.setProperty("tier", "ghost")
        self.src_btn.setFixedHeight(28)
        self.src_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
        self.src_btn.setCursor(Qt.PointingHandCursor)
        self.src_btn.setToolTip("管理当前分区的搜索源")
        self.src_btn.clicked.connect(self._open_active_sources)
        self.page_header.add_action(self.src_btn)
        lay.addWidget(self.page_header)

        self.search_history_bar = SearchHistoryBar(self, max_visible=8)
        self.search_history_bar.bind_callbacks(
            load_fn=lambda: shared_search_history_store().list_recent("discover", limit=8),
            on_select=self._select_search_history,
            remove_fn=self._remove_search_history,
            clear_fn=self._clear_search_history,
        )
        lay.addWidget(self.search_history_bar)

        hdr_div = QFrame(self)
        hdr_div.setObjectName("studioDialogDivider")
        hdr_div.setFixedHeight(1)
        lay.addWidget(hdr_div)

        # Borderless workspace host so child tables never sit inside a double outer card border
        self.card = QWidget(self)
        card_lay = QVBoxLayout(self.card)
        card_lay.setContentsMargins(0, 0, 0, 0)
        card_lay.setSpacing(0)
        self.stack = FadeSlideStack(self.card)
        for k in ("magnet", "netdisk", "music", "ebooks"):
            holder = QWidget(self.stack)
            hl = QVBoxLayout(holder)
            hl.setContentsMargins(0, 0, 0, 0)
            skel = ShimmerSkeleton(holder, rows=5, card_height=56)
            hl.addWidget(skel)
            hl.addStretch(1)
            self.stack.addWidget(holder)
        card_lay.addWidget(self.stack, 1)
        lay.addWidget(self.card, 1)
        _bind_theme_changed(self, "_refresh_header_icons")

    def _refresh_header_icons(self, _name: str = "") -> None:
        try:
            if hasattr(self, "_fed_search_act"):
                self._fed_search_act.setIcon(studio_theme.icon("search", "subtle", 14))
            if hasattr(self, "fed_btn"):
                self.fed_btn.setIcon(studio_theme.icon("layers", "muted", 13))
            if hasattr(self, "retry_search_btn"):
                self.retry_search_btn.setIcon(studio_theme.icon("sync", "muted", 13))
            if hasattr(self, "proxy_hint_btn"):
                self.proxy_hint_btn.setIcon(studio_theme.icon("globe", "muted", 13))
            if hasattr(self, "src_btn"):
                self.src_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
        except RuntimeError:
            pass

    def ensure_tab(self, key: str | None = None) -> None:
        target = key if key in ("magnet", "netdisk", "music", "ebooks") else (self.seg.current or "magnet")
        self._current_tab_key = target
        if target in self._visible_tabs:
            self.seg.set_current(target, emit=False)
        self._on_tab_changed(target)
        if hasattr(self, "retry_search_btn"):
            self.retry_search_btn.setVisible(self._tab_states.get(target) == "error")
            self._refresh_proxy_hint()

    def _refresh_proxy_hint(self) -> None:
        """Show the proxy CTA for the current tab only when its recorded failure looks network-ish."""
        if not hasattr(self, "proxy_hint_btn"):
            return
        target = self.current_tab()
        err_txt = (self._tab_errors.get(target) or "").lower()
        need_hint = self._tab_states.get(target) == "error" and any(
            marker in err_txt for marker in _PROXY_HINT_MARKERS
        )
        self.proxy_hint_btn.setVisible(need_hint)

    def _mark_tab_error(self, key: str, message: str) -> None:
        """Record an async source failure (AggregationController.failed) and refresh the UI hints."""
        if key not in self._base_tab_labels:
            return
        self._tab_states[key] = "error"
        self._tab_errors[key] = str(message or "").strip()
        self._tab_counts[key] = None
        if hasattr(self, "_display_counts"):
            self._display_counts.pop(key, None)
        self._sync_tab_badge(key)
        if hasattr(self, "retry_search_btn") and self.current_tab() == key:
            self.retry_search_btn.setVisible(True)
        self._refresh_proxy_hint()

    def _note_collection_failure(self, key: str, message: str) -> None:
        """Stash an async controller failure until its trailing search_finished arrives."""
        if key in self._base_tab_labels:
            self._tab_failures[key] = str(message or "").strip()

    def _on_collection_search_finished(self, key: str, widget: QWidget, controller) -> None:
        """Finalize an async search: only a controller-level failure becomes tab "error"."""
        if getattr(controller, "state", "") == "failed":
            message = self._tab_failures.pop(key, "")
            self._mark_tab_error(key, message or "来源检索失败，可重试或检查网络/代理设置")
            return
        self._tab_failures.pop(key, None)
        if hasattr(widget, "results_table"):
            count = widget.results_table.rowCount()
        else:
            count = len(getattr(widget, "_all_items", ()))
        self._update_tab_count(key, count)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        cur = self.seg.current or "magnet"
        if not self._built.get(cur):
            self.ensure_tab(cur)

    @staticmethod
    def _child_query_box(widget: QWidget | None):
        if widget is None:
            return None
        for attr in ("keyword", "query_edit", "search_box", "query"):
            box = getattr(widget, attr, None)
            if box is not None and hasattr(box, "text") and hasattr(box, "setText"):
                return box
        return None

    def _on_fed_input_changed(self, text: str) -> None:
        if self._syncing_query:
            return
        cur = self.current_tab()
        box = self._child_query_box(self._widgets.get(cur))
        if box is None or box.text() == text:
            return
        self._syncing_query = True
        try:
            box.setText(text)
        finally:
            self._syncing_query = False

    def _on_child_query_changed(self, key: str, text: str) -> None:
        if self._syncing_query or key != self.current_tab():
            return
        if not hasattr(self, "fed_input") or self.fed_input.text() == text:
            return
        self._syncing_query = True
        try:
            self.fed_input.setText(text)
        finally:
            self._syncing_query = False

    def _sync_active_child_query(self, key: str) -> None:
        box = self._child_query_box(self._widgets.get(key))
        if box is None or not hasattr(self, "fed_input"):
            return
        fed_txt = self.fed_input.text()
        child_txt = box.text()
        if fed_txt == child_txt:
            return
        self._syncing_query = True
        try:
            if fed_txt:
                box.setText(fed_txt)
            elif child_txt:
                self.fed_input.setText(child_txt)
        finally:
            self._syncing_query = False

    def _collapse_embedded_search_chrome(self, key: str, w: QWidget) -> None:
        """Hide redundant top primary search controls on embedded tabs while preserving widget attributes & sync."""
        if key == "magnet":
            for attr in ("_keyword_label", "keyword", "start_button"):
                ctl = getattr(w, attr, None)
                if ctl is not None and hasattr(ctl, "hide"):
                    ctl.hide()
            actions_lay = getattr(w, "_actions_layout", None)
            if actions_lay is not None:
                insert_at = max(0, actions_lay.count() - 1)
                for attr in ("pause_button", "next_button"):
                    btn = getattr(w, attr, None)
                    if btn is not None:
                        actions_lay.insertWidget(insert_at, btn)
                        insert_at += 1
        elif key == "netdisk":
            bar = getattr(w, "_search_bar", None)
            if bar is not None and hasattr(bar, "hide"):
                bar.hide()
            else:
                for attr in ("keyword", "search_btn"):
                    ctl = getattr(w, attr, None)
                    if ctl is not None and hasattr(ctl, "hide"):
                        ctl.hide()
        elif key == "ebooks":
            for attr in ("query_edit", "search_button"):
                ctl = getattr(w, attr, None)
                if ctl is not None and hasattr(ctl, "hide"):
                    ctl.hide()

        box = self._child_query_box(w)
        if box is not None and hasattr(box, "textChanged"):
            box.textChanged.connect(lambda txt, k=key: self._on_child_query_changed(k, txt))
            if hasattr(self, "fed_input"):
                fed_txt = self.fed_input.text()
                if fed_txt and box.text() != fed_txt:
                    self._syncing_query = True
                    try:
                        box.setText(fed_txt)
                    finally:
                        self._syncing_query = False

    def _select_search_history(self, query: str) -> None:
        self.fed_input.setText(query)
        self._search_current_tab()

    def _remove_search_history(self, query: str) -> None:
        shared_search_history_store().remove("discover", query)
        self.search_history_bar.refresh()

    def _clear_search_history(self) -> None:
        shared_search_history_store().clear("discover")
        self.search_history_bar.refresh()

    def refresh_search_history(self) -> None:
        if hasattr(self, "search_history_bar"):
            self.search_history_bar.refresh()
        nd = self._widgets.get("netdisk")
        if nd is not None and hasattr(nd, "_refresh_history_chips"):
            try:
                nd._refresh_history_chips()
            except Exception:
                pass

    def _search_current_tab(self) -> None:
        kw = (self.fed_input.text() if hasattr(self, "fed_input") else "").strip()
        if not kw:
            if hasattr(self, "fed_input"):
                self.fed_input.setFocus()
            return
        self.search_keyword(kw, tab=self.current_tab())

    def _on_netdisk_cross_search(self, keyword: str, tab: str) -> None:
        kw = str(keyword or "").strip()
        if not kw:
            return
        if tab == "music":
            self.music_search_requested.emit(kw)
            return
        self.search_keyword(kw, tab=tab)

    def search_keyword(self, keyword: str, tab: str | None = None) -> None:
        target = tab if tab in ("magnet", "netdisk", "music", "ebooks") else (self.seg.current or "magnet")
        self.ensure_tab(target)
        w = self._widgets.get(target)
        if w is None:
            return
        kw = (keyword or "").strip()
        if kw and should_record_query(kw):
            shared_search_history_store().record("discover", kw)
            if hasattr(self, "search_history_bar"):
                self.search_history_bar.refresh()
        self._last_fed_keyword = kw or self._last_fed_keyword
        self._syncing_query = True
        try:
            if hasattr(self, "fed_input"):
                self.fed_input.setText(keyword)
            box = self._child_query_box(w)
            if box is not None:
                box.setText(keyword)
        finally:
            self._syncing_query = False
        self._tab_states[target] = "searching"
        self._tab_errors[target] = ""
        self._tab_failures[target] = ""
        self._sync_tab_badge(target)
        self._refresh_proxy_hint()
        for action in ("start_search", "search"):
            fn = getattr(w, action, None)
            if callable(fn):
                try:
                    fn()
                except Exception as exc:
                    self._mark_tab_error(target, str(exc))
                break

    def _retry_current_tab(self) -> None:
        cur = self.current_tab()
        kw = (self.fed_input.text() if hasattr(self, "fed_input") else "").strip() or self._last_fed_keyword
        w = self._widgets.get(cur)
        if w is not None and not kw:
            for attr in ("keyword", "query_edit", "search_box", "query"):
                box = getattr(w, attr, None)
                if box is not None and hasattr(box, "text"):
                    kw = box.text().strip()
                    if kw:
                        break
        self.search_keyword(kw, tab=cur)

    def search_all_tabs(self, keyword: str) -> None:
        """Broadcast one keyword across Magnet, Netdisk and Ebooks tabs simultaneously."""
        kw = (keyword or "").strip()
        if not kw:
            if hasattr(self, "fed_input"):
                self.fed_input.setFocus()
            return
        if should_record_query(kw):
            shared_search_history_store().record("discover", kw)
            if hasattr(self, "search_history_bar"):
                self.search_history_bar.refresh()
        self._search_generation += 1
        self._last_fed_keyword = kw
        self._syncing_query = True
        try:
            if hasattr(self, "fed_input") and self.fed_input.text() != kw:
                self.fed_input.setText(kw)
        finally:
            self._syncing_query = False
        stack_order = ("magnet", "netdisk", "music", "ebooks")
        active_order = tuple(
            k for k in stack_order if k in self._visible_tabs or (self._built.get(k) and k in self._widgets)
        )
        cur = self.seg.current or "magnet"
        for k in active_order:
            idx = stack_order.index(k)
            if not self._built.get(k):
                self._built[k] = True
                self._init_subview(k, idx)
            self._tab_counts[k] = 0
            self._tab_states[k] = "searching"
            self._tab_errors[k] = ""
            self._tab_failures[k] = ""
            self._sync_tab_badge(k)
            w = self._widgets.get(k)
            if w is None:
                continue
            box = self._child_query_box(w)
            if box is not None:
                self._syncing_query = True
                try:
                    box.setText(kw)
                finally:
                    self._syncing_query = False
            for action in ("start_search", "search"):
                fn = getattr(w, action, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception as exc:
                        self._mark_tab_error(k, str(exc))
                    break
        if cur in self._visible_tabs:
            self.seg.set_current(cur, emit=False)
        if hasattr(self, "retry_search_btn"):
            self.retry_search_btn.setVisible(self._tab_states.get(cur) == "error")
        self._refresh_proxy_hint()
        self._host.toast_requested.emit(f"正在搜索磁力、网盘和电子书：{kw[:24]}")

    def _sync_tab_badge(self, key: str) -> None:
        base = self._base_tab_labels.get(key)
        if not base:
            return
        state = self._tab_states.get(key, "idle")
        if key in self._visible_tabs:
            if state == "searching":
                self.seg.set_label(key, f"{base} · 搜索中…")
            elif state == "error":
                self.seg.set_label(key, f"{base} · 失败")
            else:
                count = self._tab_counts.get(key)
                disp_map = getattr(self, "_display_counts", None)
                shown_count = disp_map.get(key, count) if (isinstance(disp_map, dict) and count is not None) else count
                self.seg.set_label(key, base if shown_count is None else f"{base} ({int(shown_count)})")
        if hasattr(self, "retry_search_btn") and self.current_tab() == key:
            self.retry_search_btn.setVisible(state == "error")

    def _on_count_frame(self, now: float) -> None:
        if not motion_enabled(self) or not getattr(self, "_display_counts", None):
            clk = getattr(self, "_count_clock", None)
            if clk is not None:
                clk.set_active(False)
            return
        animating = False
        for k, target in list(self._tab_counts.items()):
            if target is None or self._tab_states.get(k) != "ok":
                continue
            cur = float(self._display_counts.get(k, target))
            tgt = float(int(target))
            if abs(tgt - cur) < 0.6:
                self._display_counts[k] = int(target)
                self._sync_tab_badge(k)
            else:
                animating = True
                nxt = cur + (tgt - cur) * 0.28
                self._display_counts[k] = nxt
                self._sync_tab_badge(k)
        if not animating:
            clk = getattr(self, "_count_clock", None)
            if clk is not None:
                clk.set_active(False)

    def _update_tab_count(self, key: str, count: int | None) -> None:
        if key not in self._base_tab_labels:
            return
        prev = self._tab_counts.get(key)
        self._tab_counts[key] = count
        if not hasattr(self, "_display_counts"):
            self._display_counts: dict[str, float] = {}
        if count is None:
            self._tab_states[key] = "idle"
            self._tab_errors[key] = ""
            self._display_counts.pop(key, None)
        else:
            self._tab_states[key] = "ok"
            self._tab_errors[key] = ""
            target_i = int(count)
            if motion_enabled(self) and abs(target_i - int(prev or 0)) >= 2:
                self._display_counts[key] = float(prev or 0)
                if not hasattr(self, "_count_clock"):
                    self._count_clock = bind_frame_clock(self, self._on_count_frame)
                self._count_clock.set_active(True)
            else:
                self._display_counts[key] = float(target_i)
        self._sync_tab_badge(key)
        self._refresh_proxy_hint()

    def _on_tab_changed(self, key: str) -> None:
        order = ("magnet", "netdisk", "music", "ebooks")
        self._current_tab_key = key if key in order else "magnet"
        idx = order.index(self._current_tab_key)
        self.stack.setCurrentIndex(idx)
        labels = {
            "magnet": "磁力源",
            "netdisk": "网盘源",
            "music": "音源",
            "ebooks": "书源",
        }
        if hasattr(self, "src_btn"):
            self.src_btn.setText(labels.get(key, "来源管理"))
        if hasattr(self, "retry_search_btn"):
            self.retry_search_btn.setVisible(self._tab_states.get(key) == "error")
        self._refresh_proxy_hint()
        if not self._built.get(key):
            self._built[key] = True
            self._init_subview(key, idx)
        self._sync_active_child_query(self._current_tab_key)
        self.music_state_changed.emit()

    def current_tab(self) -> str:
        return getattr(self, "_current_tab_key", None) or self.seg.current or "magnet"

    def music_workspace(self):
        return self._widgets.get("music")

    def _open_active_sources(self) -> None:
        cur = self.seg.current or "magnet"
        if cur == "magnet":
            w = self._widgets.get("magnet")
            if w is not None:
                for meth in ("open_sources_dialog", "_open_sources", "manage_sources"):
                    fn = getattr(w, meth, None)
                    if callable(fn):
                        fn()
                        return
                btn = getattr(w, "sources_button", None)
                if btn is not None and hasattr(btn, "click"):
                    btn.click()
                    return
            self._host.toast_requested.emit("请在磁力搜索页点击「管理源」配置资源库与 Torznab/RSS")
            return
        if cur == "netdisk":
            w = self._widgets.get("netdisk")
            if w is not None and hasattr(w, "open_sources_dialog"):
                w.open_sources_dialog()
            return
        self._open_collection_sources(cur)

    def _init_subview(self, key: str, idx: int) -> None:
        container = self.stack.widget(idx)
        lay = container.layout()
        while lay.count():
            it = lay.takeAt(0)
            w_old = it.widget()
            if w_old is not None:
                for meth in ("shutdown", "close_workspace"):
                    fn = getattr(w_old, meth, None)
                    if callable(fn):
                        try:
                            fn()
                        except Exception:
                            pass
                if self._widgets.get(key) is w_old:
                    self._widgets.pop(key, None)
                w_old.hide()
                w_old.setParent(None)
                w_old.deleteLater()
        try:
            if key == "magnet":
                w = self._create_magnet_widget(container)
            elif key == "netdisk":
                w = self._create_netdisk_widget(container)
            elif key == "music":
                w = self._create_collection_widget("music", container)
            else:
                w = self._create_collection_widget("ebooks", container)
            lay.addWidget(w, 1)
            self._widgets[key] = w
            if key in self._visible_tabs:
                self._collapse_embedded_search_chrome(key, w)
        except Exception as exc:
            err = QLabel(f"模块初始化失败：{exc}", container)
            err.setAlignment(Qt.AlignCenter)
            err.setProperty("role", "muted")
            lay.addWidget(err)

    def _proxy_manager_obj(self):
        return self._host.proxy_manager()

    def _create_magnet_widget(self, parent: QWidget) -> QWidget:
        from ...core.resource_rules import load_builtin_catalog
        from ...core.resource_store import ResourceStore
        from ..resource_search_controller import ResourceSearchController
        from ..resource_search_dialog import ResourceSearchWidget, reconcile_resource_sources, resource_catalog_state

        store = ResourceStore()
        try:
            saved, prov = resource_catalog_state(store)
            sources, _omitted = reconcile_resource_sources(load_builtin_catalog().sources, saved, prov)
        except Exception:
            sources = load_builtin_catalog().sources
        self._proxy_manager_obj()
        ctrl = ResourceSearchController(sources, parent=parent, proxy_provider=lambda: self._proxy_manager_obj().acquire())
        self._controllers.append(ctrl)
        w = ResourceSearchWidget(parent, store=store, controller=ctrl, embedded_in_discover=True)
        w.proxy_requested.connect(self.open_proxy_manager)
        w.download_requested.connect(self._on_magnet_download)
        w.external_open_selected.connect(self._on_magnet_external)
        if hasattr(w, "model") and w.model is not None:
            w.model.modelReset.connect(lambda m=w.model: self._update_tab_count("magnet", m.rowCount()))
            w.model.rowsInserted.connect(lambda _p, _a, _b, m=w.model: self._update_tab_count("magnet", m.rowCount()))
            w.model.rowsRemoved.connect(lambda _p, _a, _b, m=w.model: self._update_tab_count("magnet", m.rowCount()))
        return w

    def _create_netdisk_widget(self, parent: QWidget) -> QWidget:
        from ...core.netdisk_search_store import NetdiskSourceStore
        from .netdisk_search_widget import NetdiskSearchWidget

        store = NetdiskSourceStore(_settings.app_dir())
        w = NetdiskSearchWidget(
            parent,
            store=store,
            proxy_provider=lambda: self._proxy_manager_obj().acquire(),
            sites_proxy_provider=lambda: self._host.s.proxy_for("sites"),
            embedded_in_discover=True,
        )
        w.download_requested.connect(self._on_netdisk_download)
        w.pick_files_requested.connect(self._on_netdisk_pick_files)
        w.open_in_sniff_requested.connect(self.open_in_sniff_requested)
        w.open_in_sniff_with_code.connect(self.open_in_sniff_with_code)
        w.inspect_group_requested.connect(self._open_netdisk_group_drawer)
        w.proxy_requested.connect(self.open_proxy_manager)
        w.login_requested.connect(self.open_accounts_requested)
        w.cross_search_requested.connect(self._on_netdisk_cross_search)
        w.results_updated.connect(lambda n: self._update_tab_count("netdisk", n))
        w.status_message.connect(lambda msg: self._host.toast_requested.emit(msg))
        return w

    def _open_netdisk_group_drawer(self, grp) -> None:
        from PySide6.QtWidgets import QApplication
        from ...core.netdisk_search_models import LOGIN_FREE_PLATFORMS
        from .theme import mono_font
        from .widgets import StatusBadge

        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        head_lbl = QLabel(str(getattr(grp, "title", "") or "同组多网盘镜像"), panel)
        head_lbl.setProperty("role", "section")
        head_lbl.setWordWrap(True)
        lay.addWidget(head_lbl)

        for hit in getattr(grp, "hits", ()):
            card = StudioCard(panel, padding=(12, 10, 12, 10), spacing=6)
            cl = card.body_layout()
            top = QHBoxLayout()
            is_free = hit.platform in LOGIN_FREE_PLATFORMS
            top.addWidget(StatusBadge(hit.platform_label + (" · 免登" if is_free else ""), "ok" if is_free else "accent", card))
            if hit.password:
                pl = QLabel(f"提取码 {hit.password}", card)
                pl.setFont(mono_font(8.8, bold=True))
                top.addWidget(pl)
            top.addStretch(1)
            src_l = QLabel(hit.source_name, card)
            src_l.setProperty("role", "subtle")
            top.addWidget(src_l)
            cl.addLayout(top)

            url_l = QLabel(hit.url, card)
            url_l.setProperty("role", "muted")
            url_l.setWordWrap(True)
            cl.addWidget(url_l)

            row = QHBoxLayout()
            dl_b = QPushButton("下载此镜像", card)
            dl_b.setProperty("tier", "primary")
            dl_b.clicked.connect(lambda _c=False, h=hit: self._on_netdisk_download((h,)))
            cp_b = QPushButton("复制链+码", card)
            cp_b.clicked.connect(
                lambda _c=False, h=hit: (
                    QApplication.clipboard().setText(h.admit_line()),
                    self._host.toast_requested.emit("已复制该镜像链接与提取码"),
                )
            )
            sn_b = QPushButton("工坊打开", card)
            sn_b.setProperty("tier", "ghost")
            sn_b.clicked.connect(lambda _c=False, h=hit: self.open_in_sniff_with_code.emit(h.url, h.password))
            row.addWidget(dl_b)
            row.addWidget(cp_b)
            row.addWidget(sn_b)
            row.addStretch(1)
            cl.addLayout(row)
            lay.addWidget(card)
        self.inspect_requested.emit(f"同组网盘镜像对比（{len(getattr(grp, 'hits', ()))} 链）", panel)

    def _on_netdisk_pick_files(self, hit) -> None:
        from PySide6.QtWidgets import QDialog
        from .share_picker_dialog import ShareFilePickerDialog

        if hit is None:
            return
        dlg = ShareFilePickerDialog(
            hit.url,
            hit.password or "",
            proxy=self._host.s.proxy_for(hit.platform or "sites"),
            cookie_spec=self._host.s.cookie_spec(hit.platform),
            parent=self,
        )
        accepted = dlg.exec() == QDialog.Accepted
        fids = dlg.selected_fids() if accepted else []
        dlg.deleteLater()
        if not accepted or not fids:
            return
        row, added = self._admit_netdisk_hit(hit, selected_fids=fids)
        if added:
            self._host.toast_requested.emit(f"已加入下载：{len(fids)} 个网盘文件")
            self.submitted.emit()
        self._show_admission_results([row])

    def _show_admission_results(self, rows: list[AdmissionRow]) -> None:
        if not rows:
            return
        panel = AdmissionResults(rows, self)
        panel.locate_requested.connect(self.locate_task_requested)
        self.inspect_requested.emit("逐项入队结果", panel)

    def _admit_netdisk_hit(self, hit, *, selected_fids=None) -> tuple[AdmissionRow, bool]:
        from ...core.netdisk_search_models import NETDISK_LABELS, VALIDITY_EXPIRED
        from ...engines.netdisk import pwd_from_query

        s = self._host.s
        label = NETDISK_LABELS.get(hit.platform, "网盘")
        title = hit.title if hit.title and hit.title != hit.url else f"{label}分享"
        if hit.validity == VALIDITY_EXPIRED:
            return AdmissionRow(title, "失败", "分享已失效，请选择其他来源。"), False
        if ("需要提取码" in hit.validity_reason or "缺少提取码" in hit.validity_reason) and not (
            hit.password or pwd_from_query(hit.url)
        ):
            return AdmissionRow(title, "需提取码", "输入提取码后重新提交"), False
        admissions = []
        try:
            added, _dup, _errs = self._host.admit_text(
                hit.admit_line(), images=True, videos=True, audios=True,
                documents=True, captions=bool(s.captions), selected_fids=selected_fids, admissions=admissions,
            )
        except (ValueError, TypeError, RuntimeError, OSError):
            return AdmissionRow(title, "失败", "无法处理该分享，请检查链接后重新提交。"), False
        if not admissions:
            return AdmissionRow(title, "失败", "没有可入队的下载任务，请检查分享和下载设置。"), False
        task_id = admissions[0].task_id
        if not added:
            return AdmissionRow(title, "已在队列", task_id=task_id), False
        from ...core import cookies as _ck
        from ...core import platforms as PF
        from ...core.platform_groups import CORE_LOGIN_NETDISK_KEYS, LOGIN_PROMPT_NETDISK_KEYS

        needs_login = (
            hit.platform in CORE_LOGIN_NETDISK_KEYS
            or (hit.platform in LOGIN_PROMPT_NETDISK_KEYS and PF.is_known(hit.platform) and PF.info(hit.platform).login)
        )
        has_login = bool(s.cookie_spec(hit.platform)) or (
            s.cookie_choice(hit.platform).mode != "none" and _ck.has_token_login(hit.platform)
        )
        if needs_login and not has_login:
            return AdmissionRow(title, "需登录", f"任务已入队。请在账号中心登录{label}后继续。", task_id), True
        return AdmissionRow(title, "已入队", task_id=task_id), True

    def _on_netdisk_download(self, hits) -> None:
        from PySide6.QtWidgets import QApplication
        hits = tuple(hits or ())
        if not hits:
            return
        rows = []
        added = 0
        for hit in hits:
            if hit.platform == "xunlei" and hit.validity != "expired":
                def open_in_workshop(h=hit):
                    clipboard = QApplication.clipboard()
                    if clipboard is not None:
                        clipboard.setText(h.password or h.url)
                    self.open_in_sniff_with_code.emit(h.url, h.password)

                title = hit.title if hit.title and hit.title != hit.url else "迅雷云盘分享"
                if len(hits) == 1:
                    open_in_workshop()
                    rows.append(AdmissionRow(title, "已转交工坊", "请在网页内开始下载。"))
                else:
                    rows.append(AdmissionRow(title, "需在工坊打开", "在网页内开始下载。", action=open_in_workshop))
                continue
            row, created = self._admit_netdisk_hit(hit)
            rows.append(row)
            added += int(created)
        if added:
            self._host.toast_requested.emit(f"已加入 {added} 条网盘资源下载")
            self.submitted.emit()
        self._show_admission_results(rows)

    def _filtered_inventory(self, kind: str, store):
        try:
            loaded = list(store.load())
            if not loaded:
                return None
            out = []
            for row in loaded:
                if not isinstance(row, dict) or row.get("kind") != kind:
                    continue
                if row.get("deleted") or row.get("status") != "ready":
                    continue
                out.append(row)
            return tuple(out) if out else None
        except Exception:
            return None

    def _create_collection_widget(self, kind: str, parent: QWidget) -> QWidget:
        from ...core.aggregation_sources import SourceRegistry, SourceStore
        from ..aggregation_controller import AggregationController

        store = SourceStore(_settings.app_dir())
        inventory = self._filtered_inventory(kind, store)
        registry = SourceRegistry(kind, sources=inventory)
        proxy = self._host.s.proxy_for("sites")
        ctrl = AggregationController(kind, registry=registry, proxy=proxy, parent=parent,
                                     timeout=45 if kind == "music" else 25)
        self._controllers.append(ctrl)
        self._collection_stores[kind] = store
        self._collection_ctrls[kind] = ctrl
        self._collection_proxies[kind] = proxy

        if kind == "music":
            from ..music_workspace import MusicWorkspace
            cls = MusicWorkspace
        else:
            from ..ebook_workspace import EbookWorkspace
            cls = EbookWorkspace

        w = cls(
            parent,
            controller=ctrl,
            confirm_downloads=lambda sel: True,
            connection_presets=(),
            embedded_in_discover=True,
        )
        w.download_requested.connect(lambda sel, k=kind: self._on_collection_download(k, sel))
        w.status_message.connect(lambda msg: self._host.toast_requested.emit(msg))
        w.manage_sources_requested.connect(lambda k=kind: self._open_collection_sources(k))
        if kind == "music" and hasattr(w, "player") and hasattr(w.player, "track_state_changed"):
            w.player.track_state_changed.connect(self.music_state_changed)
        if kind == "music" and hasattr(w, "cnhifi_account_requested"):
            w.cnhifi_account_requested.connect(self._open_cnhifi_login)
        if kind == "music" and hasattr(w, "netdisk_handoff_requested"):
            w.netdisk_handoff_requested.connect(
                lambda it, opt, pick=False: self._on_collection_netdisk_handoff(it, opt, pick_files=bool(pick))
            )
        if kind == "music" and hasattr(w, "netdisk_lossless_search_requested"):
            w.netdisk_lossless_search_requested.connect(
                lambda kw: self.search_keyword(kw, tab="netdisk")
            )
        if kind == "ebooks" and hasattr(w, "zlib_account_requested"):
            w.zlib_account_requested.connect(self._open_zlib_login)
        if kind == "ebooks" and hasattr(w, "open_ebook_reader_requested"):
            w.open_ebook_reader_requested.connect(self._open_ebook_reader)
        if hasattr(ctrl, "search_finished"):
            ctrl.search_finished.connect(
                lambda _rid, _pages, wk=w, c=ctrl, k=kind: QTimer.singleShot(
                    0, wk, lambda: self._on_collection_search_finished(k, wk, c)
                )
            )
        if hasattr(ctrl, "failed"):
            # Async failures are finalised by the trailing search_finished (the controller emits
            # both), so stash the message now and let _on_collection_search_finished decide the
            # final tab state; otherwise the empty-pages search_finished would clear the error.
            ctrl.failed.connect(
                lambda _rid, msg, k=kind: QTimer.singleShot(
                    0, self, lambda m=msg: self._note_collection_failure(k, m)
                )
            )
        return w

    def refresh_contexts(self, *, reload_sources: bool = False, kinds: tuple[str, ...] = ("music", "ebooks")) -> None:
        """Update music/ebook aggregation controllers and workspaces after source or proxy changes."""
        from ...core.aggregation_sources import SourceRegistry, SourceStore

        proxy = self._host.s.proxy_for("sites")
        for kind in kinds:
            ctrl = self._collection_ctrls.get(kind)
            widget = self._widgets.get(kind)
            if ctrl is None or widget is None:
                continue
            if not reload_sources and proxy == self._collection_proxies.get(kind):
                continue
            store = self._collection_stores.get(kind) or SourceStore(_settings.app_dir())
            try:
                registry = (
                    SourceRegistry(kind, sources=self._filtered_inventory(kind, store))
                    if reload_sources
                    else ctrl.registry
                )
                ctrl.update_context(registry=registry, proxy=proxy)
                self._collection_proxies[kind] = proxy
                if hasattr(widget, "reset_context"):
                    widget.reset_context()
            except Exception as exc:
                self._host.toast_requested.emit(f"刷新来源上下文失败：{exc}")

    def _on_magnet_download(self, hits, cap_kib: int = 256) -> None:
        from .. import bt_notice
        from ..resource_download_controller import admit_hits

        hits = tuple(hits or ())
        if not hits:
            return
        if not bt_policy.bt_enabled():
            self._host.toast_requested.emit(bt_policy.BT_REMOVED_MESSAGE)
            return
        if bt_notice.need_notice(self._host.s):
            choice = bt_notice.ask_notice(self, self._host.s)
            if choice == bt_notice.SETTINGS:
                self.open_bt_settings.emit()
                return
            if choice != bt_notice.GO:
                return
        summary = admit_hits(self._host.sched, self._host.s, hits, cap_kib=cap_kib,
                             intent_id="studio:res:" + uuid.uuid4().hex[:10])
        added = int(summary.get("added") or 0)
        already = int(summary.get("already_queued") or 0)
        busy = int(summary.get("busy") or 0)
        invalid = int(summary.get("invalid") or 0)
        if summary.get("status") == "ok" and added:
            self._host._tasks_dirty = True
            self._host.tasks_updated.emit()
            notes = []
            if already:
                notes.append(f"{already} 条已在队列")
            if busy:
                notes.append(f"{busy} 条同名进行中")
            if invalid:
                notes.append(f"{invalid} 条无有效磁链")
            suffix = f"（{'，'.join(notes)}）" if notes else ""
            self._host.toast_requested.emit(f"已加入 {added} 条 BT 资源下载{suffix}")
            self.submitted.emit()
        else:
            parts = []
            if already:
                parts.append(f"{already} 条已在下载队列中")
            if busy:
                parts.append(f"{busy} 条另有同名任务进行中")
            if invalid:
                parts.append(f"{invalid} 条尚无有效磁链哈希（请先点“补全来源磁链”）")
            msg = summary.get("reason") or "；".join(parts) or "未能加入下载"
            self._host.toast_requested.emit(msg)

    def _on_magnet_external(self, hit) -> None:
        from ...core.resource_handoff import open_external
        magnet = getattr(hit, "magnet", "")
        if not magnet:
            self._host.toast_requested.emit("选中结果尚无有效磁链")
            return
        err = open_external(magnet)
        self._host.toast_requested.emit(f"外部打开失败：{err}" if err else "已交给系统默认 BT 客户端")

    def _on_collection_download(self, kind: str, selection) -> None:
        proxy = self._host.s.proxy_for("sites")
        opts = TaskOptions(
            images=False,
            videos=False,
            audios=(kind == "music"),
            documents=(kind == "ebooks"),
            max_items=1,
            min_free_mb=int(self._host.s.reserve_gb() * 1024),
        )
        opts.date_from = opts.date_to = None
        opts.max_height = 0
        opts.media = {}
        added = 0
        already = 0
        errs: list[str] = []
        for pair in selection or ():
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                continue
            item, opt = pair
            if not isinstance(item, CatalogItem) or not isinstance(opt, DownloadOption):
                continue
            try:
                spec = create_collection_spec(item, opt, str(self._host.s.out_dir), selected=True,
                                              lossless_only=bool(opt.quality and opt.quality.lossless),
                                              options=opts, proxy=proxy)
                res = self._host.sched.admit(spec, intent_id=f"studio:{kind}")
                if res.created:
                    added += 1
                else:
                    already += 1
            except Exception as exc:
                errs.append(str(exc))
                continue
        if added:
            self._host._tasks_dirty = True
            self._host.tasks_updated.emit()
            note = f"（{already} 个已在队列）" if already else ""
            self._host.toast_requested.emit(f"已加入 {added} 个下载任务{note}")
            self.submitted.emit()
        elif already:
            self._host.toast_requested.emit(f"{already} 个所选资源已在下载队列中")
        elif errs:
            self._host.toast_requested.emit(f"未能加入下载：{errs[0]}")

    def open_proxy_manager(self) -> None:
        from ..proxy_manager_dialog import ProxyManagerDialog
        dlg = ProxyManagerDialog(self, manager=self._proxy_manager_obj())
        dlg.exec()
        dlg.deleteLater()

    def _open_collection_sources(self, kind: str | None = None) -> None:
        from ...core.aggregation_sources import SourceStore
        from ..aggregation_sources_dialog import AggregationSourcesDialog

        k = kind if kind in ("music", "ebooks") else (self.seg.current if self.seg.current in ("music", "ebooks") else "music")
        store = self._collection_stores.get(k) or SourceStore(_settings.app_dir())
        common = dict(kind=k, store=store, proxy=self._host.s.proxy_for("sites"))
        try:
            dlg = AggregationSourcesDialog(self, restrict_music_to_qing=False, **common)
        except TypeError as exc:
            if "restrict_music_to_qing" not in str(exc):
                raise
            dlg = AggregationSourcesDialog(self, **common)
        zlib_requested = []
        if hasattr(dlg, "zlib_login_requested"):
            dlg.zlib_login_requested.connect(lambda: zlib_requested.append(True))
        accepted = dlg.exec()
        if hasattr(dlg, "shutdown"):
            try:
                dlg.shutdown()
            except Exception:
                pass
        dlg.deleteLater()
        if zlib_requested:
            self._open_zlib_login()
        if accepted:
            self.refresh_contexts(reload_sources=True, kinds=(k,))

    def _open_ebook_reader(self, keyword: str = "") -> None:
        win = self.window()
        if win is None or not hasattr(win, "switch_workspace"):
            return
        win.switch_workspace("ebook", target_page="ebook_discover")
        kw = str(keyword or "").strip()
        if kw and hasattr(win, "page_ebook"):
            ebook_page = win.page_ebook
            if ebook_page is not None and hasattr(ebook_page, "search_books"):
                ebook_page.search_books(kw)

    def _open_zlib_login(self) -> None:
        from ..zlib_login_dialog import ZlibLoginDialog
        dlg = ZlibLoginDialog(self, proxy=self._host.s.proxy_for("sites"))
        dlg.exec()
        dlg.deleteLater()
        ew = self._widgets.get("ebooks")
        if ew is not None and hasattr(ew, "refresh_account_button"):
            ew.refresh_account_button()

    def _open_cnhifi_login(self) -> None:
        from ..cnhifi_login_dialog import CnhifiLoginDialog
        dlg = CnhifiLoginDialog(self, proxy=self._host.s.proxy_for("sites"))
        dlg.exec()
        dlg.deleteLater()
        mw = self._widgets.get("music")
        if mw is not None and hasattr(mw, "refresh_account_button"):
            mw.refresh_account_button()

    def _on_collection_netdisk_handoff(self, item, option, *, pick_files: bool = False) -> None:
        from ...core.automation_rules import PasswordVaultStore
        from ...core.netdisk_search_models import NetdiskHit
        from ...engines.netdisk import pwd_from_query

        ev_map: dict[str, str] = {}
        for ev in getattr(option, "evidence", ()) or ():
            if ":" in ev:
                k, v = ev.split(":", 1)
                ev_map[k] = v
        plat = ev_map.get("netdisk_platform", "") or "baidu"
        pwd = ev_map.get("netdisk_pwd", "") or pwd_from_query(getattr(option, "url", ""))
        unzip_pwd = ev_map.get("unzip_pwd", "").strip()
        if unzip_pwd:
            try:
                vault = PasswordVaultStore(_settings.app_dir())
                entries = vault.load()
                if not any(e.password == unzip_pwd for e in entries):
                    vault.remember(
                        unzip_pwd,
                        label="CNHiFi 默认解压密码",
                        platform=plat,
                    )
            except Exception:
                pass
        hit = NetdiskHit(
            platform=plat,
            title=getattr(item, "title", "") or getattr(option, "title", "") or "CNHiFi Hi-Res 原盘",
            url=getattr(option, "url", ""),
            password=pwd,
            source_name="CNHiFi Hi-Res",
        )
        if pick_files:
            self._on_netdisk_pick_files(hit)
            return
        row, created = self._admit_netdisk_hit(hit)
        if created:
            extra = f"（已记住解压密码 {unzip_pwd}）" if unzip_pwd else ""
            self._host.toast_requested.emit(f"已将 CNHiFi Hi-Res 网盘原盘加入队列{extra}")
            self.submitted.emit()
        self._show_admission_results([row])

    def shutdown(self) -> None:
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass
        else:
            try:
                studio_theme.theme_changed.disconnect(self._refresh_header_icons)
            except Exception:
                pass
        clk = getattr(self, "_count_clock", None)
        if clk is not None:
            try:
                clk.close()
            except Exception:
                pass
            self._count_clock = None
        for w in self._widgets.values():
            for meth in ("shutdown", "close_workspace"):
                fn = getattr(w, meth, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
            wait_fn = getattr(w, "wait_for_shutdown", None)
            if callable(wait_fn):
                try:
                    wait_fn(1500)
                except Exception:
                    pass
        for ctrl in self._controllers:
            for meth in ("shutdown", "close"):
                fn = getattr(ctrl, meth, None)
                if callable(fn):
                    try:
                        if meth == "shutdown":
                            fn(1500)
                        else:
                            fn()
                    except Exception:
                        pass
