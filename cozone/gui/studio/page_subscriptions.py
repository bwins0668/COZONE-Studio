"""Subscriptions Studio page: unified feed, unseen '新 N' links, and drawer override editor."""
from __future__ import annotations

from pathlib import Path
import time
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...core import platforms as PF, settings as _settings
from ...core.keyword_watch import KeywordWatch, KeywordWatchStore, check_keyword_watch
from ...core.netdisk_search_models import NetdiskHit
from ...core.netdisk_search_store import NetdiskSourceStore
from ...core.settings import QUALITY_HEIGHTS, quality_label
from ...core.subscriptions import export_text, interval_text, parse_import, subscribe_problem
from ..qthreads import FnWorker, disconnect_all, release
from .motion import FadeSlideStack
from .theme import studio_theme
from .widgets import EmptyState, KpiMetricCard, PillSegment, PlatformAvatar, StatusBadge, StudioCard, StudioPageHeader, _bind_theme_changed, studio_confirm


class SubscriptionsPage(QWidget):
    """Replaces the 1368px-wide SubscriptionsDialog with an inline Studio workspace."""

    open_library_new = Signal(str)       # sub_key
    inspect_requested = Signal(str, object)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self._shut = False
        self._filter = "all"
        self._kw_store = KeywordWatchStore(_settings.app_dir())
        self._kw_workers: list[FnWorker] = []
        self._sub_selected_keys: set[str] = set()
        self._sub_checks: dict[str, QCheckBox] = {}
        self._sub_cards: list[QWidget] = []
        self._last_creator_sig: tuple | None = None
        self._creator_cols: int = 2
        self._kw_selected_ids: set[str] = set()
        self._kw_checks: dict[str, QCheckBox] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(12)

        # Unified Studio 3.5 Page Header (decluttered overflow menu for import/export)
        self.mode_seg = PillSegment([("creators", "博主 / 频道订阅"), ("keywords", "网盘关键词追更")], self)
        self.mode_seg.changed.connect(self._on_mode_changed)

        self.page_header = StudioPageHeader(
            "订阅追更",
            segment=self.mode_seg,
            parent=self,
        )
        more_btn = QPushButton("更多", self)
        more_btn.setIcon(studio_theme.icon("more", "muted", 14))
        self._more_btn = more_btn
        more_btn.setProperty("pill", True)
        more_btn.setCursor(Qt.PointingHandCursor)
        more_menu = QMenu(more_btn)
        more_menu.addAction("导入 TXT 订阅列表…", self._import_txt)
        more_menu.addAction("导出订阅列表…", self._export_txt)
        more_btn.setMenu(more_menu)
        self.page_header.add_action(more_btn)

        upd_btn = QPushButton("立即更新全部", self)
        upd_btn.setProperty("tier", "primary")
        upd_btn.setCursor(Qt.PointingHandCursor)
        upd_btn.clicked.connect(self._update_all)
        self.page_header.add_action(upd_btn)
        root.addWidget(self.page_header)

        # Unified KPI Overview Strip (Creators + Keyword Watch; auto-hidden when empty)
        self._kpi_strip = QWidget(self)
        kpi_row = QHBoxLayout(self._kpi_strip)
        kpi_row.setContentsMargins(0, 0, 0, 0)
        kpi_row.setSpacing(10)
        self.kpi_total = KpiMetricCard("订阅", "0 订阅", "0 词条", role="accent", parent=self._kpi_strip)
        self.kpi_unread = KpiMetricCard("未读", "0 条", role="ok", parent=self._kpi_strip)
        self.kpi_unread.setCursor(Qt.PointingHandCursor)
        self.kpi_unread.clicked.connect(lambda: (self.mode_seg.set_current("creators", emit=True), self._set_filter("new")))
        self.kpi_issue = KpiMetricCard("异常", "0 异常", "0 个已暂停", role="warn", parent=self._kpi_strip)
        self.kpi_issue.setCursor(Qt.PointingHandCursor)
        self.kpi_issue.clicked.connect(lambda: (self.mode_seg.set_current("creators", emit=True), self._set_filter("failed")))
        self.kpi_sync = KpiMetricCard("最近检查", "尚未检查", role="accent", parent=self._kpi_strip)
        for card in (self.kpi_total, self.kpi_unread, self.kpi_issue, self.kpi_sync):
            card.setFixedHeight(78)
            kpi_row.addWidget(card, 1)
        self._kpi_strip.hide()
        root.addWidget(self._kpi_strip)

        self.mode_stack = FadeSlideStack(self)
        root.addWidget(self.mode_stack, 1)

        # Page 0: Creator / Channel Subscriptions
        creators_page = QWidget(self.mode_stack)
        cl = QVBoxLayout(creators_page)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(10)

        # Quick add bar + filter pills
        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.add_edit = QLineEdit(creators_page)
        self.add_edit.setAccessibleName("订阅链接")
        self._add_action = self.add_edit.addAction(studio_theme.icon("paste", "muted", 14), QLineEdit.LeadingPosition)
        self.add_edit.returnPressed.connect(self._add_subscription)
        add_btn = QPushButton("加入订阅", creators_page)
        add_btn.setProperty("tier", "primary")
        add_btn.clicked.connect(self._add_subscription)
        add_row.addWidget(self.add_edit, 1)
        add_row.addWidget(add_btn)
        cl.addLayout(add_row)

        f_row = QHBoxLayout()
        f_row.setSpacing(6)
        self._f_btns: dict[str, QPushButton] = {}
        for k, lbl in (("all", "全部"), ("new", "有新作品"), ("failed", "有异常"), ("paused", "已暂停")):
            b = QPushButton(lbl, creators_page)
            b.setProperty("pill", True)
            b.setCheckable(True)
            b.clicked.connect(lambda _c=False, kk=k: self._set_filter(kk))
            f_row.addWidget(b)
            self._f_btns[k] = b
        self._f_btns["all"].setChecked(True)
        f_row.addStretch(1)
        cl.addLayout(f_row)

        # Creators multi-select floating dock strip
        self._sub_batch_bar = QFrame(creators_page)
        self._sub_batch_bar.setObjectName("studioFloatingDock")
        sbl = QHBoxLayout(self._sub_batch_bar)
        sbl.setContentsMargins(12, 7, 12, 7)
        sbl.setSpacing(8)
        self.sub_sel_all_cb = QCheckBox("全选订阅", self._sub_batch_bar)
        self.sub_sel_all_cb.clicked.connect(self._toggle_select_all_subs)
        sbl.addWidget(self.sub_sel_all_cb)
        self.sub_sel_lbl = QLabel("已选 0 个订阅", self._sub_batch_bar)
        self.sub_sel_lbl.setProperty("role", "muted")
        sbl.addWidget(self.sub_sel_lbl)
        sbl.addStretch(1)
        for lbl, fn, tier in (
            ("批量更新", self._update_selected_subs, ""),
            ("批量暂停", lambda: self._pause_selected_subs(True), ""),
            ("批量恢复", lambda: self._pause_selected_subs(False), ""),
            ("删除所选", self._delete_selected_subs, "danger"),
        ):
            b = QPushButton(lbl, self._sub_batch_bar)
            if tier:
                b.setProperty("tier", tier)
            b.clicked.connect(fn)
            sbl.addWidget(b)
        self._sub_batch_bar.hide()
        cl.addWidget(self._sub_batch_bar)

        scroll = QScrollArea(creators_page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self._grid_host = QWidget(scroll)
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(0, 2, 4, 2)
        self._grid.setSpacing(10)
        scroll.setWidget(self._grid_host)
        cl.addWidget(scroll, 1)
        self.mode_stack.addWidget(creators_page)

        # Page 1: Netdisk Keyword Watch (v0.61)
        kw_page = QWidget(self.mode_stack)
        kl = QVBoxLayout(kw_page)
        kl.setContentsMargins(0, 0, 0, 0)
        kl.setSpacing(10)

        kw_bar = QHBoxLayout()
        kw_bar.setSpacing(8)
        self.kw_add_edit = QLineEdit(kw_page)
        self.kw_add_edit.setAccessibleName("网盘追更关键词")
        self._kw_search_action = self.kw_add_edit.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self.kw_add_edit.returnPressed.connect(self._add_keyword_watch)
        self.kw_fmt_combo = QComboBox(kw_page)
        self.kw_fmt_combo.setToolTip("按文件类型筛选")
        for lbl, fkey in (("全部格式", ""), ("仅视频", "video"), ("仅软件", "software"), ("仅电子书", "ebook"), ("仅无损音频", "audio"), ("仅压缩包", "archive")):
            self.kw_fmt_combo.addItem(lbl, fkey)
        self.kw_require_alive_cb = QCheckBox("仅保留可用链接", kw_page)
        self.kw_require_alive_cb.setToolTip("检查分享有效性，过滤取消或失效的链接")
        self.kw_require_alive_cb.setChecked(True)
        self.kw_auto_dl_cb = QCheckBox("自动下载", kw_page)
        self.kw_auto_dl_cb.setToolTip("自动下载优先可用的链接")
        kw_add_btn = QPushButton("添加关键词", kw_page)
        kw_add_btn.setProperty("tier", "primary")
        kw_add_btn.clicked.connect(self._add_keyword_watch)
        self.kw_check_all_btn = QPushButton("检查全部", kw_page)
        self.kw_check_all_btn.clicked.connect(self._check_all_keywords)
        kw_bar.addWidget(self.kw_add_edit, 1)
        kw_bar.addWidget(self.kw_fmt_combo)
        kw_bar.addWidget(self.kw_require_alive_cb)
        kw_bar.addWidget(self.kw_auto_dl_cb)
        kw_bar.addWidget(kw_add_btn)
        kw_bar.addWidget(self.kw_check_all_btn)
        kl.addLayout(kw_bar)

        # Keyword Watch multi-select floating dock strip
        self._kw_batch_bar = QFrame(kw_page)
        self._kw_batch_bar.setObjectName("studioFloatingDock")
        kbl = QHBoxLayout(self._kw_batch_bar)
        kbl.setContentsMargins(12, 7, 12, 7)
        kbl.setSpacing(8)
        self.kw_sel_all_cb = QCheckBox("全选关键词", self._kw_batch_bar)
        self.kw_sel_all_cb.clicked.connect(self._toggle_select_all_keywords)
        kbl.addWidget(self.kw_sel_all_cb)
        self.kw_sel_lbl = QLabel("已选 0 条", self._kw_batch_bar)
        self.kw_sel_lbl.setProperty("role", "muted")
        kbl.addWidget(self.kw_sel_lbl)
        kbl.addStretch(1)
        for lbl, fn, tier in (
            ("批量检查", self._check_selected_keywords, ""),
            ("批量标为已读", self._mark_read_selected_keywords, ""),
            ("删除所选", self._delete_selected_keywords, "danger"),
        ):
            b = QPushButton(lbl, self._kw_batch_bar)
            if tier:
                b.setProperty("tier", tier)
            b.clicked.connect(fn)
            kbl.addWidget(b)
        self._kw_batch_bar.hide()
        kl.addWidget(self._kw_batch_bar)

        kw_scroll = QScrollArea(kw_page)
        kw_scroll.setWidgetResizable(True)
        kw_scroll.setFrameShape(QFrame.NoFrame)
        self._kw_host = QWidget(kw_scroll)
        self._kw_lay = QVBoxLayout(self._kw_host)
        self._kw_lay.setContentsMargins(0, 2, 4, 2)
        self._kw_lay.setSpacing(10)
        kw_scroll.setWidget(self._kw_host)
        kl.addWidget(kw_scroll, 1)
        self.mode_stack.addWidget(kw_page)

        self._host.subscriptions_changed.connect(self.refresh)
        self._host.library_changed.connect(self.refresh)
        _bind_theme_changed(self, "_on_theme_changed")
        self.refresh()

    def _on_theme_changed(self) -> None:
        if self._shut:
            return
        try:
            if hasattr(self, "_more_btn"):
                self._more_btn.setIcon(studio_theme.icon("more", "muted", 14))
            if getattr(self, "_add_action", None) is not None:
                self._add_action.setIcon(studio_theme.icon("paste", "muted", 14))
            if getattr(self, "_kw_search_action", None) is not None:
                self._kw_search_action.setIcon(studio_theme.icon("search", "muted", 14))
            self._last_creator_sig = None
            self.refresh()
            if self.mode_stack.currentIndex() == 1:
                self.refresh_keywords()
        except RuntimeError:
            return

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        unbind_fn = getattr(self, "_unbind_theme", None)
        if callable(unbind_fn):
            unbind_fn()
        workers = list(self._kw_workers)
        self._kw_workers.clear()
        for wk in workers:
            try:
                wk.cancel()
            except Exception:
                pass
            try:
                disconnect_all(wk.done)
            except Exception:
                pass
            try:
                release(wk)
            except Exception:
                pass

    def _on_mode_changed(self, key: str) -> None:
        self.mode_stack.setCurrentIndex(1 if key == "keywords" else 0)
        if key == "keywords":
            self.refresh_keywords()

    def _add_keyword_watch(self) -> None:
        kw = self.kw_add_edit.text().strip()
        if not kw:
            return
        fmt = str(self.kw_fmt_combo.currentData() or "") if hasattr(self, "kw_fmt_combo") else ""
        live_only = bool(self.kw_require_alive_cb.isChecked()) if hasattr(self, "kw_require_alive_cb") else True
        auto_dl = bool(self.kw_auto_dl_cb.isChecked()) if hasattr(self, "kw_auto_dl_cb") else False
        _w, created = self._kw_store.add_keyword(
            kw,
            format_filter=fmt,
            exclude_expired=True,
            require_alive=live_only,
            auto_download=auto_dl,
        )
        self.kw_add_edit.clear()
        self._host.toast_requested.emit(f"已添加关键词追更「{kw}」" if created else f"「{kw}」已在追更列表")
        self.refresh_keywords()

    def _sync_kw_sel_ui(self) -> None:
        valid = set(self._kw_checks.keys())
        self._kw_selected_ids.intersection_update(valid)
        n = len(self._kw_selected_ids)
        self.kw_sel_lbl.setText(f"已选 {n} 条")
        self.kw_sel_all_cb.blockSignals(True)
        self.kw_sel_all_cb.setChecked(bool(valid) and n == len(valid))
        self.kw_sel_all_cb.blockSignals(False)

    def _on_kw_check(self, wid: str, checked: bool) -> None:
        if checked:
            self._kw_selected_ids.add(wid)
        else:
            self._kw_selected_ids.discard(wid)
        self._sync_kw_sel_ui()

    def _toggle_select_all_keywords(self) -> None:
        on = self.kw_sel_all_cb.isChecked()
        for wid, cb in self._kw_checks.items():
            cb.blockSignals(True)
            cb.setChecked(on)
            cb.blockSignals(False)
            if on:
                self._kw_selected_ids.add(wid)
            else:
                self._kw_selected_ids.discard(wid)
        self._sync_kw_sel_ui()

    def _check_selected_keywords(self) -> None:
        ids = set(self._kw_selected_ids)
        if not ids:
            self._host.toast_requested.emit("选择要检查的关键词")
            return
        targets = [w for w in self._kw_store.load() if w.id in ids]
        for w in targets[:8]:
            self._check_one_keyword(w)

    def _mark_read_selected_keywords(self) -> None:
        ids = list(self._kw_selected_ids)
        if not ids:
            self._host.toast_requested.emit("选择要标为已读的关键词")
            return
        n = self._kw_store.mark_read_many(ids)
        self._host.toast_requested.emit(f"已将 {n} 条关键词标为已读" if n else "所选关键词暂无未读资源")
        self.refresh_keywords()

    def _delete_selected_keywords(self) -> None:
        ids = list(self._kw_selected_ids)
        if not ids:
            self._host.toast_requested.emit("选择要删除的关键词")
            return
        n = self._kw_store.remove_many(ids)
        self._kw_selected_ids.difference_update(ids)
        self._host.toast_requested.emit(f"已删除 {n} 条关键词追更" if n else "未删除任何关键词")
        self.refresh_keywords()

    def _refresh_kpis(self) -> None:
        if not hasattr(self, "kpi_total"):
            return
        subs = list(self._host.subs)
        try:
            watches = list(self._kw_store.load())
        except Exception:
            watches = []
        new_counts = {}
        if self._host.library is not None:
            try:
                new_counts = self._host.library.new_counts()
            except Exception:
                pass
        unread_sub = sum(int(new_counts.get(s.key, 0) or 0) for s in subs)
        unread_kw = sum(len(getattr(w, "new_items", ()) or ()) for w in watches)
        unread_total = unread_sub + unread_kw
        fail_n = sum(1 for s in subs if getattr(s, "fail_streak", 0))
        paused_n = sum(1 for s in subs if getattr(s, "paused", False))
        last_ts = max(
            [float(getattr(s, "last_run", 0) or 0) for s in subs]
            + [float(getattr(w, "last_checked", 0) or 0) for w in watches],
            default=0.0,
        )
        sync_txt = time.strftime("%m-%d %H:%M", time.localtime(last_ts)) if last_ts > 0 else "尚未检查"
        self.kpi_total.set_value(f"{len(subs)} 订阅", f"另 {len(watches)} 条关键词追更")
        self.kpi_unread.set_value(f"{unread_total} 条", f"博主 {unread_sub} · 网盘 {unread_kw}", role="err" if unread_total else "ok")
        self.kpi_issue.set_value(f"{fail_n} 异常", f"{paused_n} 个已暂停", role="err" if fail_n else "warn")
        self.kpi_sync.set_value(sync_txt)
        if hasattr(self, "_kpi_strip"):
            self._kpi_strip.setVisible(bool(subs or watches))

    def refresh_keywords(self) -> None:
        if self._shut:
            return
        self._kw_checks.clear()
        while self._kw_lay.count():
            it = self._kw_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        watches = self._kw_store.load()
        self._kw_batch_bar.setVisible(bool(watches))
        if not watches:
            self._kw_selected_ids.clear()
            self._refresh_kpis()
            empty = EmptyState(
                "尚未添加关键词追更",
                "输入关键词，或在网盘搜索结果中选择「追更此词」。",
                icon_name="star",
                parent=self._kw_host,
            )
            self._kw_lay.addWidget(empty)
            self._kw_lay.addStretch(1)
            return
        for w_item in watches:
            card = StudioCard(self._kw_host, padding=(14, 12, 14, 12), spacing=8)
            cl = card.body_layout()
            top = QHBoxLayout()
            top.setSpacing(8)
            cb = QCheckBox(card)
            cb.setChecked(w_item.id in self._kw_selected_ids)
            cb.toggled.connect(lambda checked, wid=w_item.id: self._on_kw_check(wid, checked))
            self._kw_checks[w_item.id] = cb
            top.addWidget(cb)
            star_ico = QLabel(card)
            star_ico.setPixmap(studio_theme.pixmap("star", "warn", 14))
            star_ico.setFixedSize(16, 16)
            star_ico.setAlignment(Qt.AlignCenter)
            top.addWidget(star_ico)
            title_lbl = QLabel(str(w_item.keyword), card)
            title_lbl.setProperty("role", "section")
            top.addWidget(title_lbl, 1)
            cl.addLayout(top)

            meta_parts: list[str] = []
            if w_item.unread_count > 0:
                meta_parts.append(f"新 {w_item.unread_count} 条")
            elif w_item.last_error:
                meta_parts.append("检查异常")
            else:
                meta_parts.append(f"已跟踪 {len(w_item.seen_keys)} 链")
            if getattr(w_item, "format_filter", ""):
                meta_parts.append(w_item.format_filter.upper())
            if getattr(w_item, "min_size_bytes", 0):
                meta_parts.append(f">={w_item.min_size_bytes // (1024 * 1024)}MB")
            if getattr(w_item, "exclude_expired", True):
                meta_parts.append("过滤死链")
            if getattr(w_item, "auto_download", False):
                meta_parts.append("自动入队")
            meta_lbl = QLabel(" · ".join(meta_parts), card)
            meta_lbl.setProperty("role", "muted")
            cl.addWidget(meta_lbl)

            act = QHBoxLayout()
            chk_btn = QPushButton("立即检查新资源", card)
            chk_btn.clicked.connect(lambda _c=False, wi=w_item: self._check_one_keyword(wi))
            act.addWidget(chk_btn)
            if w_item.unread_count > 0:
                view_btn = QPushButton(f"查看 / 下载新资源 ({w_item.unread_count})", card)
                view_btn.setProperty("tier", "primary")
                view_btn.clicked.connect(lambda _c=False, wi=w_item: self._inspect_keyword_hits(wi))
                act.addWidget(view_btn)
                read_btn = QPushButton("标为已读", card)
                read_btn.setProperty("tier", "ghost")
                read_btn.clicked.connect(lambda _c=False, wid=w_item.id: (self._kw_store.mark_read(wid), self.refresh_keywords()))
                act.addWidget(read_btn)
            act.addStretch(1)
            del_btn = QPushButton("删除", card)
            del_btn.setProperty("tier", "ghost")
            del_btn.clicked.connect(lambda _c=False, wid=w_item.id: (self._kw_store.remove(wid), self._kw_selected_ids.discard(wid), self.refresh_keywords()))
            act.addWidget(del_btn)
            cl.addLayout(act)
            self._kw_lay.addWidget(card)
            card.show()
        self._kw_lay.addStretch(1)
        self._sync_kw_sel_ui()
        self._refresh_kpis()

    def _check_one_keyword(self, watch: KeywordWatch) -> None:
        sources = NetdiskSourceStore(_settings.app_dir()).load()
        proxy = self._host.s.proxy_for("sites")
        self._host.toast_requested.emit(f"正在检查「{watch.keyword}」")

        def _work(_stop):
            return check_keyword_watch(watch, sources, proxy=proxy)

        wk = FnWorker(_work)
        self._kw_workers.append(wk)
        wk.done.connect(lambda res, err, w=wk: self._on_kw_checked(w, res, err), Qt.QueuedConnection)
        wk.start()

    def _check_all_keywords(self) -> None:
        watches = [w for w in self._kw_store.load() if w.enabled]
        if not watches:
            self._host.toast_requested.emit("当前没有启用的关键词追更")
            return
        for w in watches[:8]:
            self._check_one_keyword(w)

    def _on_kw_checked(self, worker: FnWorker, res, err) -> None:
        if worker in self._kw_workers:
            self._kw_workers.remove(worker)
        release(worker)
        if self._shut:
            return
        try:
            if err or not res:
                self._host.toast_requested.emit(f"关键词追更检查失败：{err}")
                return
            updated, added_n = res
            self._kw_store.upsert(updated)
            self.refresh_keywords()
            if added_n > 0:
                if getattr(updated, "auto_download", False) and updated.new_hits:
                    try:
                        best = NetdiskHit.from_dict(updated.new_hits[0])
                        admitted, _dup, _e = self._host.admit_text(best.admit_line())
                        if admitted:
                            self._host.toast_requested.emit(f"「{updated.keyword}」新增 {added_n} 条资源，已自动安排下载")
                            return
                    except Exception:
                        pass
                self._host.toast_requested.emit(f"「{updated.keyword}」新增 {added_n} 条资源")
            else:
                self._host.toast_requested.emit(f"追更「{updated.keyword}」暂无新增资源")
        except RuntimeError:
            return

    def _inspect_keyword_hits(self, watch: KeywordWatch) -> None:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addWidget(QLabel(f"「{watch.keyword}」本次发现 {len(watch.new_hits)} 条新网盘资源：", panel))
        for raw in watch.new_hits[:20]:
            try:
                hit = NetdiskHit.from_dict(raw)
            except ValueError:
                continue
            c = StudioCard(panel, padding=(10, 8, 10, 8), spacing=4)
            cl = c.body_layout()
            cl.addWidget(QLabel(f"[{hit.platform_label}] {hit.title}", c))
            row = QHBoxLayout()
            pwd_lbl = QLabel(f"提取码：{hit.password or '无'}", c)
            pwd_lbl.setProperty("role", "muted")
            row.addWidget(pwd_lbl, 1)
            dl_b = QPushButton("立即下载", c)
            dl_b.setProperty("tier", "primary")
            dl_b.clicked.connect(lambda _c=False, line=hit.admit_line(): self._admit_kw_line(line))
            row.addWidget(dl_b)
            cl.addLayout(row)
            lay.addWidget(c)
        lay.addStretch(1)
        self.inspect_requested.emit(f"追更新资源 · {watch.keyword}", panel)

    def _admit_kw_line(self, line: str) -> None:
        added, dup, errs = self._host.admit_text(line)
        if added:
            self._host.toast_requested.emit("已加入下载队列")
        elif dup:
            self._host.toast_requested.emit("该资源已在下载队列中")
        elif errs:
            self._host.toast_requested.emit(errs[0])

    def _set_filter(self, k: str) -> None:
        self._filter = k
        for key, b in self._f_btns.items():
            b.setChecked(key == k)
        self.refresh()

    def _sync_sub_sel_ui(self) -> None:
        valid = set(self._sub_checks.keys())
        self._sub_selected_keys.intersection_update(valid)
        n = len(self._sub_selected_keys)
        self.sub_sel_lbl.setText(f"已选 {n} 个订阅")
        self.sub_sel_all_cb.blockSignals(True)
        self.sub_sel_all_cb.setChecked(bool(valid) and n == len(valid))
        self.sub_sel_all_cb.blockSignals(False)

    def _on_sub_check(self, key: str, checked: bool) -> None:
        if checked:
            self._sub_selected_keys.add(key)
        else:
            self._sub_selected_keys.discard(key)
        self._sync_sub_sel_ui()

    def _toggle_select_all_subs(self) -> None:
        on = self.sub_sel_all_cb.isChecked()
        for key, cb in self._sub_checks.items():
            cb.blockSignals(True)
            cb.setChecked(on)
            cb.blockSignals(False)
            if on:
                self._sub_selected_keys.add(key)
            else:
                self._sub_selected_keys.discard(key)
        self._sync_sub_sel_ui()

    def _update_selected_subs(self) -> None:
        keys = list(self._sub_selected_keys)
        if not keys:
            self._host.toast_requested.emit("选择要更新的订阅")
            return
        n = self._host.run_subscriptions_update(keys, auto=False)
        self._host.toast_requested.emit(f"已将 {n} 个选中订阅加入更新队列" if n else "所选订阅已在队列中")

    def _pause_selected_subs(self, paused: bool) -> None:
        keys = list(self._sub_selected_keys)
        if not keys:
            self._host.toast_requested.emit("选择要操作的订阅")
            return
        n = self._host.subs.set_paused(keys, paused)
        if n:
            self._host.subs.save()
        self._host.subscriptions_changed.emit()
        self._host.toast_requested.emit(f"已{'暂停' if paused else '恢复'} {n} 个订阅")

    def _remove_sub_keys(self, keys: list[str], *, confirm_multi: bool = True) -> None:
        targets = [k for k in (keys or ()) if k]
        if not targets:
            self._host.toast_requested.emit("选择要删除的订阅")
            return
        if confirm_multi and len(targets) > 1:
            if not studio_confirm(
                self,
                "批量移除订阅",
                f"确定移除选中的 {len(targets)} 个订阅？（不会删除本地已下载作品）",
                ok_text="确认移除",
                cancel_text="取消",
                danger=True,
                default_ok=False,
            ):
                return
        n = self._host.subs.remove(targets)
        self._sub_selected_keys.difference_update(targets)
        self._host.subscriptions_changed.emit()
        self._host.toast_requested.emit(f"已移除 {n} 个订阅" if n else "未移除任何订阅")

    def _delete_selected_subs(self) -> None:
        self._remove_sub_keys(list(self._sub_selected_keys), confirm_multi=True)

    def _on_sub_card_menu(self, card: QWidget, s, pos) -> None:
        m = QMenu(card)
        m.addAction("立即更新", lambda: self._update_one(s.key))
        m.addAction("单独配置 / 换链", lambda: self._open_sub_drawer(s))
        m.addAction(
            "恢复自动检查" if s.paused else "暂停自动检查",
            lambda: (self._host.subs.set_paused([s.key], not s.paused), self._host.subs.save(), self._host.subscriptions_changed.emit()),
        )
        m.addSeparator()
        m.addAction("移除此订阅", lambda: self._remove_sub_keys([s.key], confirm_multi=False))
        m.exec(card.mapToGlobal(pos))
        m.deleteLater()

    def _grid_cols(self) -> int:
        w = max(self.width(), self._grid_host.width())
        if w >= 1460:
            return 4
        if w >= 1060:
            return 3
        return 2

    def _reflow_grid_cards(self, cols: int) -> None:
        if not self._sub_cards:
            return
        while self._grid.count():
            self._grid.takeAt(0)
        for r in range(self._grid.rowCount()):
            self._grid.setRowStretch(r, 0)
        for idx, card in enumerate(self._sub_cards):
            self._grid.addWidget(card, idx // cols, idx % cols)
            card.show()
        rows_n = (len(self._sub_cards) + cols - 1) // cols
        self._grid.setRowStretch(rows_n, 1)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        cols = self._grid_cols()
        if cols != self._creator_cols and self._sub_cards:
            self._creator_cols = cols
            self._reflow_grid_cards(cols)

    def refresh(self) -> None:
        if self._shut:
            return
        new_counts = {}
        if self._host.library is not None:
            try:
                new_counts = self._host.library.new_counts()
            except Exception:
                pass

        subs = list(self._host.subs)
        shown = []
        sig_items = []
        for s in subs:
            n_new = int(new_counts.get(s.key, 0) or 0)
            if self._filter == "new" and n_new <= 0:
                continue
            if self._filter == "failed" and not s.fail_streak:
                continue
            if self._filter == "paused" and not s.paused:
                continue
            shown.append((s, n_new))
            sig_items.append((
                s.key,
                s.name or s.ident or s.url,
                n_new,
                bool(s.paused),
                int(getattr(s, "fail_streak", 0) or 0),
                float(getattr(s, "last_run", 0) or 0),
                str(getattr(s, "last_error", "") or ""),
                int(getattr(s, "interval_hours", 0) or 0),
                s.override_text() if hasattr(s, "override_text") else "",
            ))

        cols = self._grid_cols()
        cur_sig = (self._filter, tuple(sig_items))
        if cur_sig == self._last_creator_sig and self._sub_cards and shown:
            if cols != self._creator_cols:
                self._creator_cols = cols
                self._reflow_grid_cards(cols)
            self._sync_sub_sel_ui()
            self._refresh_kpis()
            return

        self._last_creator_sig = cur_sig
        self._creator_cols = cols
        self._sub_checks.clear()
        self._sub_cards.clear()
        while self._grid.count():
            it = self._grid.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        self._sub_batch_bar.setVisible(bool(shown))
        if not shown:
            self._sub_selected_keys.clear()
            empty = EmptyState(
                "暂无匹配的订阅",
                "粘贴创作者主页或播放列表链接以订阅更新。",
                icon_name="sync",
                action_text="输入订阅链接",
                on_action=self.add_edit.setFocus,
                secondary_text="从 TXT 导入",
                on_secondary=self._import_txt,
                parent=self._grid_host,
            )
            self._grid.addWidget(empty, 0, 0, 1, cols)
            empty.show()
            self._refresh_kpis()
            return

        for idx, (s, n_new) in enumerate(shown):
            card = self._build_sub_card(s, n_new)
            self._sub_cards.append(card)
        self._reflow_grid_cards(cols)
        self._sync_sub_sel_ui()
        self._refresh_kpis()

    def _build_sub_card(self, s, n_new: int) -> QFrame:
        card = StudioCard(self._grid_host, padding=(14, 12, 14, 12), spacing=8)
        card.setContextMenuPolicy(Qt.CustomContextMenu)
        card.customContextMenuRequested.connect(lambda pos, c=card, sub=s: self._on_sub_card_menu(c, sub, pos))
        cl = card.body_layout()

        top = QHBoxLayout()
        top.setSpacing(10)
        cb = QCheckBox(card)
        cb.setChecked(s.key in self._sub_selected_keys)
        cb.toggled.connect(lambda checked, k=s.key: self._on_sub_check(k, checked))
        self._sub_checks[s.key] = cb
        top.addWidget(cb)
        plat_short = PF.short(s.platform) if PF.is_known(s.platform) else s.platform[:2]
        top.addWidget(PlatformAvatar(s.platform, plat_short, card, size=34))

        info = QVBoxLayout()
        info.setSpacing(2)
        nr = QHBoxLayout()
        nr.setSpacing(6)
        name_lbl = QLabel(s.name or s.ident or s.url, card)
        nf = QFont(name_lbl.font())
        nf.setWeight(QFont.Weight.DemiBold)
        name_lbl.setFont(nf)
        nr.addWidget(name_lbl)
        if n_new > 0:
            nb = QPushButton(f"新 {n_new}", card)
            nb.setProperty("tier", "danger")
            nb.setCursor(Qt.PointingHandCursor)
            nb.clicked.connect(lambda _c=False, k=s.key: self.open_library_new.emit(k))
            nr.addWidget(nb)
        if s.paused:
            nr.addWidget(StatusBadge("已暂停", "warn", card))
        elif s.fail_streak:
            nr.addWidget(StatusBadge(f"异常 ×{s.fail_streak}", "err", card))
        nr.addStretch(1)
        info.addLayout(nr)

        iv = interval_text(int(getattr(s, "interval_hours", 0) or 0))
        last_str = time.strftime("%m-%d %H:%M", time.localtime(s.last_run)) if s.last_run else "尚未更新"
        parts = [f"{PF.label(s.platform) if PF.is_known(s.platform) else s.platform}", f"周期：{iv}", f"上次：{last_str}"]
        ov = s.override_text() if hasattr(s, "override_text") else ""
        if ov:
            parts.append(ov)
        if s.last_error:
            parts.append(f"异常：{s.last_error[:36]}")
        sub_lbl = QLabel(" · ".join(parts), card)
        sub_lbl.setProperty("role", "muted")
        info.addWidget(sub_lbl)
        top.addLayout(info, 1)
        cl.addLayout(top)

        foot = QHBoxLayout()
        upd = QPushButton("立即更新", card)
        upd.setProperty("pill", True)
        upd.setCursor(Qt.PointingHandCursor)
        upd.clicked.connect(lambda _c=False, k=s.key: self._update_one(k))
        cfg = QPushButton("单独配置 / 换链", card)
        cfg.setProperty("tier", "ghost")
        cfg.clicked.connect(lambda _c=False, sub=s: self._open_sub_drawer(sub))
        rm = QPushButton("删除", card)
        rm.setProperty("tier", "ghost")
        rm.clicked.connect(lambda _c=False, k=s.key: self._remove_sub_keys([k], confirm_multi=False))
        foot.addWidget(rm)
        foot.addStretch(1)
        foot.addWidget(cfg)
        foot.addWidget(upd)
        cl.addLayout(foot)
        return card

    def _add_subscription(self) -> None:
        url = self.add_edit.text().strip()
        if not url:
            return
        why = subscribe_problem(url)
        if why:
            self._host.toast_requested.emit(f"无法订阅：{why}")
            return
        sub, created = self._host.subs.add(url)
        if sub is None:
            self._host.toast_requested.emit("仅支持创作者主页 / 播放列表 / 合集链接")
            return
        self.add_edit.clear()
        self._host.subscriptions_changed.emit()
        self._host.toast_requested.emit(f"已加入订阅：{sub.name}" if created else "该主页已在订阅列表中")

    def _update_one(self, key: str) -> None:
        n = self._host.run_subscriptions_update([key], auto=False)
        self._host.toast_requested.emit("已加入更新队列" if n else "该订阅已在队列中")

    def _update_all(self) -> None:
        n = self._host.run_subscriptions_update(None, auto=False)
        self._host.toast_requested.emit(f"已提交 {n} 个订阅进入更新队列" if n else "所有有效订阅已在队列中")

    def _import_txt(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入订阅链接文本", "", "文本文件 (*.txt)")
        if not path:
            return
        try:
            text = open(path, encoding="utf-8-sig", errors="replace").read()
            items = parse_import(text)
            added = 0
            for url, name in items:
                _s, ok = self._host.subs.add(url, name=name, save=False)
                if ok:
                    added += 1
            self._host.subs.save()
            self._host.subscriptions_changed.emit()
            self._host.toast_requested.emit(f"成功导入 {added} 条订阅")
        except Exception as exc:
            self._host.toast_requested.emit(f"导入失败：{exc}")

    def _export_txt(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出订阅列表", "subscriptions.txt", "文本文件 (*.txt)")
        if not path:
            return
        try:
            Path(path).write_text(export_text(list(self._host.subs)), encoding="utf-8")
            self._host.toast_requested.emit("订阅已导出")
        except Exception as exc:
            self._host.toast_requested.emit(f"导出失败：{exc}")

    def _open_sub_drawer(self, s) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        name_edit = QLineEdit(s.name or "", w)
        lay.addWidget(QLabel("自定义名称", w))
        lay.addWidget(name_edit)

        relink_edit = QLineEdit(s.url, w)
        lay.addWidget(QLabel("订阅链接（失效时可更换）", w))
        lay.addWidget(relink_edit)

        iv_spin = QSpinBox(w)
        iv_spin.setRange(0, 168)
        iv_spin.setValue(int(getattr(s, "interval_hours", 0) or 0))
        lay.addWidget(QLabel("检查周期（小时，0 为跟随全局）", w))
        lay.addWidget(iv_spin)

        def _tri_combo(cur_val: bool | None) -> QComboBox:
            cb = QComboBox(w)
            cb.addItem("跟随全局设置", None)
            cb.addItem("开启", True)
            cb.addItem("关闭", False)
            cb.setCurrentIndex(1 if cur_val is True else (2 if cur_val is False else 0))
            return cb

        lay.addWidget(QLabel("此订阅的下载设置", w))
        img_cb = _tri_combo(s.images)
        vid_cb = _tri_combo(s.videos)
        cap_cb = _tri_combo(s.captions)
        ov_row = QHBoxLayout()
        ov_row.addWidget(QLabel("图片:", w))
        ov_row.addWidget(img_cb, 1)
        ov_row.addWidget(QLabel("视频:", w))
        ov_row.addWidget(vid_cb, 1)
        lay.addLayout(ov_row)

        qh_cb = QComboBox(w)
        qh_cb.addItem("画质跟随全局", None)
        for qh in QUALITY_HEIGHTS:
            qh_cb.addItem(quality_label(qh), qh)
        if s.max_height is not None:
            idx = qh_cb.findData(int(s.max_height))
            if idx >= 0:
                qh_cb.setCurrentIndex(idx)
        max_spin = QSpinBox(w)
        max_spin.setRange(0, 5000)
        max_spin.setSpecialValueText("全部 (不限)")
        max_spin.setValue(int(s.max_items or 0))
        ov2 = QHBoxLayout()
        ov2.addWidget(qh_cb, 1)
        ov2.addWidget(QLabel("最多:", w))
        ov2.addWidget(max_spin)
        lay.addLayout(ov2)

        cap_row = QHBoxLayout()
        cap_row.addWidget(QLabel("保存文案:", w))
        cap_row.addWidget(cap_cb, 1)
        lay.addLayout(cap_row)

        cb_paused = QCheckBox("暂停本订阅的自动检查", w)
        cb_paused.setChecked(bool(s.paused))
        lay.addWidget(cb_paused)

        cb_notify = QCheckBox("失败或发现新内容时发送托盘/弹窗提醒", w)
        cb_notify.setChecked(bool(getattr(s, "notify", True)))
        lay.addWidget(cb_notify)

        save_btn = QPushButton("保存修改", w)
        save_btn.setProperty("tier", "primary")
        def _save():
            s.name = name_edit.text().strip() or s.name
            new_url = relink_edit.text().strip()
            if new_url and new_url != s.url:
                old_key, err = self._host.subs.relink(s, new_url, save=False)
                if err:
                    self._host.toast_requested.emit(f"换链失败：{err}")
                    return
                if old_key and old_key != s.key and self._host.library is not None:
                    try:
                        self._host.library.rename_src(old_key, s.key)
                    except Exception:
                        pass
            self._host.subs.set_override(
                [s.key],
                img_cb.currentData(),
                vid_cb.currentData(),
                qh_cb.currentData(),
                max_items=int(max_spin.value()) or None,
                captions=cap_cb.currentData(),
            )
            self._host.subs.set_interval([s.key], iv_spin.value())
            self._host.subs.set_paused([s.key], cb_paused.isChecked())
            self._host.subs.set_notify([s.key], cb_notify.isChecked())
            self._host.subs.save()
            self._host.subscriptions_changed.emit()
            self._host.toast_requested.emit("订阅设置已更新")

        save_btn.clicked.connect(_save)
        lay.addWidget(save_btn)

        del_btn = QPushButton("移除此订阅", w)
        del_btn.setProperty("tier", "danger")
        def _remove():
            self._host.subs.remove([s.key])
            win = self.window()
            if hasattr(win, "drawer"):
                win.drawer.dismiss()
                win.drawer.clear_body()
            self._host.subscriptions_changed.emit()
            self._host.toast_requested.emit("已移除订阅")

        del_btn.clicked.connect(_remove)
        lay.addWidget(del_btn)
        self.inspect_requested.emit(f"订阅配置 · {s.name or s.ident}", w)
