"""Embedded manager for login-free Cinema VOD / Catalog sources v2.0.

Adds:
- Role filter pills (All / Catalog Sites / VOD Resolvers).
- Colored health & latency indicators (green <800ms, amber 800-2500ms, red failed/slow).
- One-click 'Sort by Speed' & 'Disable Dead Sources'.
- Remote JSON subscription URL sync (TVBox / MoonTV / LibreTV / COZONE pack).
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import weakref

from PySide6.QtCore import SIGNAL, QObject, Qt, Signal
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_models import CINEMA_SOURCE_KIND_LABELS, CINEMA_SOURCE_KINDS, CinemaSource
from ...core.cinema_providers import clear_cinema_caches, collect_cinema_diagnostics, probe_cinema_source
from ...core.cinema_sources import (
    CinemaSourceStore,
    default_cinema_sources,
    fetch_remote_vod_subscription,
    parse_imported_vod_json,
    validate_cinema_endpoint,
)
from ...core.settings import app_dir
from ..qthreads import FnWorker, release
from .theme import studio_theme
from .widgets import StudioCard


class CinemaSourcesPanel(QWidget):
    """Inline management view for adding, toggling, testing, ranking & subscribing login-free VOD sources."""

    sources_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self._store = CinemaSourceStore(app_dir())
        self._sources: list[CinemaSource] = self._store.load()
        self._subscriptions: list[str] = self._store.load_subscriptions()
        self._probe_workers: list[FnWorker] = []
        self._probe_results: dict[str, tuple[bool, int, str]] = {}
        self._role_filter = "all"  # all | catalog | vod
        self._shut = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # Header + toolbar
        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        t_lbl = QLabel("片源与测速", self)
        t_lbl.setProperty("role", "title")
        hdr.addWidget(t_lbl, 1)

        self.probe_btn = QPushButton("全部测速", self)
        self.probe_btn.setProperty("tier", "primary")
        self.probe_btn.setCursor(Qt.PointingHandCursor)
        self.probe_btn.clicked.connect(self._probe_all)
        hdr.addWidget(self.probe_btn)

        self.sort_speed_btn = QPushButton("按速度排序", self)
        self.sort_speed_btn.setProperty("pill", True)
        self.sort_speed_btn.setCursor(Qt.PointingHandCursor)
        self.sort_speed_btn.clicked.connect(self._sort_by_speed)
        hdr.addWidget(self.sort_speed_btn)

        self.toggle_add_btn = QPushButton("添加 / 导入片源", self)
        self.toggle_add_btn.setProperty("pill", True)
        self.toggle_add_btn.setCheckable(True)
        self.toggle_add_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_add_btn.toggled.connect(self._toggle_add_drawer)
        hdr.addWidget(self.toggle_add_btn)

        self.more_btn = QPushButton("更多", self)
        self.more_btn.setIcon(studio_theme.icon("chevron_down", "muted", 13))
        self.more_btn.setProperty("pill", True)
        self.more_btn.setCursor(Qt.PointingHandCursor)
        self.more_btn.clicked.connect(self._open_more_menu)
        hdr.addWidget(self.more_btn)
        root.addLayout(hdr)

        # Role filter bar
        flt_row = QHBoxLayout()
        flt_row.setSpacing(6)
        self._filter_btns: dict[str, QPushButton] = {}
        for key, label in (("all", "全部片源"), ("catalog", "片单站"), ("vod", "播放源")):
            b = QPushButton(label, self)
            b.setProperty("pill", True)
            b.setCheckable(True)
            b.setChecked(key == "all")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _c=False, k=key: self._set_role_filter(k))
            self._filter_btns[key] = b
            flt_row.addWidget(b)
        flt_row.addStretch(1)
        self.summary_lbl = QLabel("", self)
        self.summary_lbl.setProperty("role", "muted")
        flt_row.addWidget(self.summary_lbl)
        root.addLayout(flt_row)

        # Source table
        self.table = QTableWidget(0, 6, self)
        self.table.setHorizontalHeaderLabels(["启用", "片源名称", "协议类型", "接口地址", "状态 / 延迟", "操作"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.Interactive)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        hh.setSectionResizeMode(4, QHeaderView.Interactive)
        hh.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self.table.setColumnWidth(1, 220)
        self.table.setColumnWidth(4, 210)
        root.addWidget(self.table, 1)

        # Collapsible Add / Subscription / Paste JSON drawer (hidden by default to keep UI spacious & clear!)
        add_card = StudioCard(self, padding=(12, 10, 12, 10), spacing=8)
        self._add_card = add_card
        al = add_card.body_layout()

        # Remote subscription URL sync row
        sub_row = QHBoxLayout()
        sub_row.setSpacing(8)
        self.sub_url_edit = QLineEdit(add_card)
        self.sub_url_edit.setAccessibleName("远程片源 JSON 订阅地址")
        self._sub_paste_action = self.sub_url_edit.addAction(
            studio_theme.icon("paste", "subtle", 15), QLineEdit.LeadingPosition
        )
        if self._subscriptions:
            self.sub_url_edit.setText(self._subscriptions[0])
        self.sync_sub_btn = QPushButton("同步远程订阅", add_card)
        self.sync_sub_btn.setProperty("tier", "primary")
        self.sync_sub_btn.setCursor(Qt.PointingHandCursor)
        self.sync_sub_btn.clicked.connect(self._sync_remote_subscription)
        sub_row.addWidget(QLabel("远程订阅", add_card))
        sub_row.addWidget(self.sub_url_edit, 1)
        sub_row.addWidget(self.sync_sub_btn)
        al.addLayout(sub_row)

        # Single source add row
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.name_edit = QLineEdit(add_card)
        self.name_edit.setPlaceholderText("片源名称")
        self.kind_combo = QComboBox(add_card)
        for k in CINEMA_SOURCE_KINDS:
            self.kind_combo.addItem(CINEMA_SOURCE_KIND_LABELS.get(k, k), k)
        self.endpoint_edit = QLineEdit(add_card)
        self.endpoint_edit.setPlaceholderText("接口地址（HTTP(S)）")
        self.proxy_chk = QCheckBox("走代理", add_card)
        add_btn = QPushButton("添加并启用", add_card)
        add_btn.setProperty("pill", True)
        add_btn.setCursor(Qt.PointingHandCursor)
        add_btn.clicked.connect(self._add_single_source)
        row1.addWidget(self.name_edit, 2)
        row1.addWidget(self.kind_combo, 2)
        row1.addWidget(self.endpoint_edit, 4)
        row1.addWidget(self.proxy_chk)
        row1.addWidget(add_btn)
        al.addLayout(row1)

        # Quick paste JSON batch import
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.json_edit = QPlainTextEdit(add_card)
        self.json_edit.setAccessibleName("粘贴片源 JSON")
        self.json_edit.setAccessibleDescription("支持 sources、sites、api_site 和数组格式")
        self.json_edit.setFixedHeight(54)
        self._imp_paste_btn = QPushButton("粘贴导入 JSON", add_card)
        self._imp_paste_btn.setIcon(studio_theme.icon("paste", "subtle", 15))
        self._imp_paste_btn.setProperty("pill", True)
        self._imp_paste_btn.setCursor(Qt.PointingHandCursor)
        self._imp_paste_btn.clicked.connect(self._import_from_paste)
        row2.addWidget(self.json_edit, 1)
        row2.addWidget(self._imp_paste_btn)
        al.addLayout(row2)
        add_card.hide()
        root.addWidget(add_card)

        self._render_table()
        self._bind_theme_changed()

    def _bind_theme_changed(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(*_args) -> None:
            w = ref()
            if w is None or getattr(w, "_shut", False):
                _unbind()
                return
            try:
                from shiboken6 import isValid

                if not isValid(w):
                    _unbind()
                    return
            except (ImportError, TypeError):
                pass
            try:
                w._on_theme_changed()
            except RuntimeError:
                _unbind()

        self._unbind_theme = _unbind
        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _on_theme_changed(self, *_args) -> None:
        if getattr(self, "_shut", False):
            return
        try:
            self.more_btn.setIcon(studio_theme.icon("chevron_down", "muted", 13))
            self._sub_paste_action.setIcon(studio_theme.icon("paste", "subtle", 15))
            self._imp_paste_btn.setIcon(studio_theme.icon("paste", "subtle", 15))
            self._render_table()
        except RuntimeError:
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()

    def _toggle_add_drawer(self, checked: bool) -> None:
        self._add_card.setVisible(bool(checked))

    def _open_more_menu(self) -> None:
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        menu.addAction("导入 JSON 文件…").triggered.connect(self._import_from_file)
        menu.addAction("导出片源订阅包…").triggered.connect(self._export_to_file)
        menu.addSeparator()
        menu.addAction("禁用失效片源").triggered.connect(self._disable_dead_sources)
        menu.addAction("影院诊断与清理缓存").triggered.connect(self._open_diagnostics)
        menu.addSeparator()
        menu.addAction("恢复默认片源").triggered.connect(self._reset_defaults)
        menu.exec(self.more_btn.mapToGlobal(QPoint(0, self.more_btn.height())))

    def current_sources(self) -> list[CinemaSource]:
        return list(self._sources)

    def reload(self) -> None:
        self._sources = self._store.load()
        self._subscriptions = self._store.load_subscriptions()
        self._render_table()

    def _save_and_notify(self) -> None:
        self._store.save(self._sources, subscriptions=self._subscriptions)
        self.sources_changed.emit()

    def _set_role_filter(self, key: str) -> None:
        self._role_filter = key
        for k, b in self._filter_btns.items():
            b.setChecked(k == key)
        self._render_table()

    def _visible_sources(self) -> list[CinemaSource]:
        if self._role_filter == "catalog":
            return [s for s in self._sources if s.role == "catalog"]
        if self._role_filter == "vod":
            return [s for s in self._sources if s.role in ("resolver", "both")]
        return list(self._sources)

    def _apply_status_cell_style(self, cell: QTableWidgetItem, src: CinemaSource) -> None:
        pr = self._probe_results.get(src.id)
        if pr is None:
            if src.enabled:
                cell.setText("已启用")
                cell.setIcon(studio_theme.icon("check", "ok", 13))
                cell.setForeground(QColor(studio_theme.token("ok")))
            else:
                cell.setText("未启用")
                cell.setIcon(QIcon())
                cell.setForeground(QColor(studio_theme.token("subtle")))
            return
        ok, ms, text = pr
        if ok:
            tail = text.split("·", 1)[-1].strip() if "·" in text else ""
            suffix = f" · {tail}" if tail else ""
            if ms < 800:
                cell.setText(f"较快 {ms}ms{suffix}")
                cell.setIcon(studio_theme.icon("check", "ok", 13))
                cell.setForeground(QColor(studio_theme.token("ok")))
            elif ms < 2500:
                cell.setText(f"良好 {ms}ms{suffix}")
                cell.setIcon(studio_theme.icon("check", "warn", 13))
                cell.setForeground(QColor(studio_theme.token("warn")))
            else:
                cell.setText(f"偏慢 {ms}ms")
                cell.setIcon(studio_theme.icon("info", "muted", 13))
                cell.setForeground(QColor(studio_theme.token("muted")))
        else:
            clean_err = text if str(text).startswith("失败") else f"失败 · {text}"
            cell.setText(clean_err)
            cell.setIcon(studio_theme.icon("alert", "err", 13))
            cell.setForeground(QColor(studio_theme.token("err")))

    def _render_table(self) -> None:
        vis = self._visible_sources()
        enabled_n = sum(1 for s in self._sources if s.enabled)
        self.summary_lbl.setText(f"共 {len(self._sources)} 个片源 · 已启用 {enabled_n} 个")
        self.table.setRowCount(0)
        for idx, src in enumerate(vis):
            self.table.insertRow(idx)
            chk = QCheckBox(self.table)
            chk.setChecked(bool(src.enabled))
            chk.toggled.connect(lambda checked, sid=src.id: self._toggle_source(sid, checked))
            wrap = QWidget(self.table)
            wl = QHBoxLayout(wrap)
            wl.setContentsMargins(8, 0, 8, 0)
            wl.setAlignment(Qt.AlignCenter)
            wl.addWidget(chk)
            self.table.setCellWidget(idx, 0, wrap)

            name_it = QTableWidgetItem(src.name)
            name_it.setToolTip(src.note or src.name)
            self.table.setItem(idx, 1, name_it)
            self.table.setItem(idx, 2, QTableWidgetItem(CINEMA_SOURCE_KIND_LABELS.get(src.kind, src.kind).split("（")[0]))
            self.table.setItem(idx, 3, QTableWidgetItem(src.endpoint))

            st_it = QTableWidgetItem()
            self._apply_status_cell_style(st_it, src)
            self.table.setItem(idx, 4, st_it)

            act_w = QWidget(self.table)
            al = QHBoxLayout(act_w)
            al.setContentsMargins(4, 2, 4, 2)
            al.setSpacing(4)
            test_b = QPushButton("测速", act_w)
            test_b.setProperty("tier", "ghost")
            test_b.setCursor(Qt.PointingHandCursor)
            test_b.clicked.connect(lambda _c=False, sid=src.id: self._probe_one(sid))
            al.addWidget(test_b)
            if not src.is_builtin:
                del_b = QPushButton("删除", act_w)
                del_b.setProperty("tier", "ghost")
                del_b.setCursor(Qt.PointingHandCursor)
                del_b.clicked.connect(lambda _c=False, sid=src.id: self._delete_source(sid))
                al.addWidget(del_b)
            self.table.setCellWidget(idx, 5, act_w)

    def _toggle_source(self, sid: str, enabled: bool) -> None:
        for i, src in enumerate(self._sources):
            if src.id == sid:
                self._sources[i] = replace(src, enabled=bool(enabled))
                break
        self._save_and_notify()
        self._render_table()

    def _delete_source(self, sid: str) -> None:
        self._sources = [s for s in self._sources if s.id != sid]
        self._probe_results.pop(sid, None)
        self._save_and_notify()
        self._render_table()
        self.toast_requested.emit("已移除片源")

    def _add_single_source(self) -> None:
        name = self.name_edit.text().strip()
        endpoint = self.endpoint_edit.text().strip()
        kind = str(self.kind_combo.currentData() or "maccms_json")
        ok, why = validate_cinema_endpoint(endpoint)
        if not ok:
            self.toast_requested.emit(f"添加失败：{why}")
            return
        if not name:
            name = endpoint.split("//", 1)[-1].split("/", 1)[0]
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_")[:28] or "vod"
        sid = f"user_{slug}_{abs(hash(endpoint)) % 100000}"
        new_src = CinemaSource(
            id=sid,
            name=name,
            kind=kind,
            endpoint=endpoint,
            enabled=True,
            needs_proxy=self.proxy_chk.isChecked(),
            note="用户手动添加",
            is_builtin=False,
        )
        self._sources = [s for s in self._sources if s.id != sid] + [new_src]
        self.name_edit.clear()
        self.endpoint_edit.clear()
        self._save_and_notify()
        self._render_table()
        self.toast_requested.emit(f"已添加并启用片源：{name}")

    def _merge_imported(self, imported: list[CinemaSource], errs: list[str]) -> None:
        if not imported:
            self.toast_requested.emit(errs[0] if errs else "未解析到可用片源")
            return
        existing_eps = {s.endpoint.rstrip("/").lower() for s in self._sources}
        added = 0
        for src in imported:
            ep_k = src.endpoint.rstrip("/").lower()
            if ep_k in existing_eps:
                continue
            existing_eps.add(ep_k)
            self._sources.append(src)
            added += 1
        self._save_and_notify()
        self._render_table()
        msg = f"成功导入 {added} 个片源" + (f"（跳过 {len(errs)} 条无效项）" if errs else "")
        self.toast_requested.emit(msg)

    def _sync_remote_subscription(self) -> None:
        url = self.sub_url_edit.text().strip()
        ok, why = validate_cinema_endpoint(url)
        if not ok:
            self.toast_requested.emit(f"订阅同步失败：{why}")
            return
        if url not in self._subscriptions:
            self._subscriptions.insert(0, url)
            self._subscriptions = self._subscriptions[:10]
            self._store.save(self._sources, subscriptions=self._subscriptions)
        proxy = self._proxy_addr()
        self.sync_sub_btn.setEnabled(False)
        self.toast_requested.emit("正在拉取远程片源订阅…")
        w = FnWorker(lambda _stop: fetch_remote_vod_subscription(url, proxy=proxy, timeout=10.0))
        self._probe_workers.append(w)

        def _done(res, err, wk=w):
            if wk in self._probe_workers:
                self._probe_workers.remove(wk)
            release(wk)
            if getattr(self, "_shut", False):
                return
            self.sync_sub_btn.setEnabled(True)
            if err or res is None:
                self.toast_requested.emit(f"订阅拉取失败：{err}")
                return
            imported, errs = res
            self._merge_imported(imported, errs)

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _import_from_paste(self) -> None:
        raw = self.json_edit.toPlainText().strip()
        imported, errs = parse_imported_vod_json(raw)
        self._merge_imported(imported, errs)
        if imported:
            self.json_edit.clear()

    def _import_from_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择片源 JSON 文件", "", "JSON 文件 (*.json);;所有文件 (*)")
        if not path:
            return
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except Exception as exc:
            self.toast_requested.emit(f"读取文件失败：{exc}")
            return
        imported, errs = parse_imported_vod_json(raw)
        self._merge_imported(imported, errs)

    def _export_to_file(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出片源订阅包", "cozone-cinema-sources.json", "JSON 文件 (*.json)")
        if not path:
            return
        try:
            Path(path).write_text(self._store.export_pack_json(self._sources), encoding="utf-8")
            self.toast_requested.emit("片源订阅包已导出")
        except Exception as exc:
            self.toast_requested.emit(f"导出失败：{exc}")

    def _open_diagnostics(self) -> None:
        from .widgets import StatusBadge, polish_studio_dialog, style_dialog_buttons

        diag = collect_cinema_diagnostics(self._sources, self._store._dir)
        top_lines = [
            f"  · {n['name']}：{n['latency_ms']}ms" if n["latency_ms"] > 0 else f"  · {n['name']}：待测速"
            for n in diag["top_nodes"]
        ]
        body = (
            f"已启用片源：{diag['enabled_sources']} / {diag['total_sources']}\n"
            f"海报磁盘缓存：{diag['poster_files']} 张（{diag['poster_mb']} MB）\n"
            f"片单解析缓存：{diag['resolve_kb']} KB\n"
            f"追剧与历史库：{diag['db_kb']} KB（SQLite WAL）\n\n"
            "当前健康度前 6 播放节点：\n" + ("\n".join(top_lines) if top_lines else "  （暂无）")
        )
        dlg = QDialog(self)
        dlg.setWindowTitle("在线影院健康诊断")
        dlg.setMinimumWidth(440)
        dlg.setMaximumWidth(560)
        lay = QVBoxLayout(dlg)
        hdr = polish_studio_dialog(
            dlg,
            lay,
            "在线影院健康诊断",
            f"已启用 {diag['enabled_sources']} / {diag['total_sources']} 个片源",
            margins=(20, 18, 20, 18),
            spacing=12,
        )
        hdr.add_action(StatusBadge("诊断", "accent", hdr))

        info_lbl = QLabel(body, dlg)
        info_lbl.setTextFormat(Qt.PlainText)
        info_lbl.setWordWrap(True)
        info_lbl.setProperty("role", "muted")
        lay.addWidget(info_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        clear_requested = [False]
        clear_btn = QPushButton("清理海报与解析缓存", dlg)
        clear_btn.clicked.connect(lambda: (clear_requested.__setitem__(0, True), dlg.accept()))
        close_btn = QPushButton("关闭", dlg)
        close_btn.setDefault(True)
        close_btn.clicked.connect(dlg.reject)
        style_dialog_buttons(pill=(clear_btn,), primary=(close_btn,))
        btn_row.addWidget(clear_btn)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()
        if clear_requested[0]:
            cnt, freed = clear_cinema_caches(self._store._dir)
            self.toast_requested.emit(f"已清理 {cnt} 个缓存文件，释放 {freed:.2f} MB 磁盘空间")

    def _reset_defaults(self) -> None:
        self._sources = list(default_cinema_sources())
        self._probe_results.clear()
        self._save_and_notify()
        self._render_table()
        self.toast_requested.emit("已恢复默认片源")

    def _sort_by_speed(self) -> None:
        if not self._probe_results:
            self.toast_requested.emit("完成全部测速后可排序")
            return

        def _sort_key(pair: tuple[int, CinemaSource]) -> tuple[int, int, int]:
            idx, s = pair
            if s.id == "rrdynb_catalog":
                return (0, 0, idx)
            if s.kind == "hot_aggregator":
                return (0, 1, idx)
            pr = self._probe_results.get(s.id)
            if pr is None:
                return (2, 99999, idx)
            ok, ms, _txt = pr
            return (1 if ok else 3, ms if ok else 99999, idx)

        self._sources = [s for _i, s in sorted(enumerate(self._sources), key=_sort_key)]
        self._save_and_notify()
        self._render_table()
        self.toast_requested.emit("已按测速延迟从快到慢重新排序")

    def _disable_dead_sources(self) -> None:
        if not self._probe_results:
            self.toast_requested.emit("完成全部测速后可禁用失效片源")
            return
        disabled = 0
        updated: list[CinemaSource] = []
        for s in self._sources:
            pr = self._probe_results.get(s.id)
            if pr is not None and not pr[0] and s.enabled and s.id != "rrdynb_catalog":
                updated.append(replace(s, enabled=False))
                disabled += 1
            else:
                updated.append(s)
        self._sources = updated
        if disabled > 0:
            self._save_and_notify()
            self._render_table()
            self.toast_requested.emit(f"已自动禁用 {disabled} 个当前不可用片源")
        else:
            self.toast_requested.emit("未发现需要禁用的失效片源")

    def _proxy_addr(self) -> str | None:
        if self._host is not None and hasattr(self._host, "s"):
            try:
                return self._host.s.proxy_for("sites") or None
            except Exception:
                return None
        return None

    def _probe_one(self, sid: str) -> None:
        src = next((s for s in self._sources if s.id == sid), None)
        if src is None:
            return
        vis = self._visible_sources()
        for r_idx, vs in enumerate(vis):
            if vs.id == sid:
                cell = self.table.item(r_idx, 4)
                if cell is not None:
                    cell.setIcon(QIcon())
                    cell.setText("测速中…")
                    cell.setForeground(QColor(studio_theme.token("subtle")))
                break
        proxy = self._proxy_addr()
        w = FnWorker(lambda _stop, s=src, p=proxy: probe_cinema_source(s, proxy=p, timeout=8.0))
        self._probe_workers.append(w)

        def _done(res, err, wk=w, target_sid=sid):
            if wk in self._probe_workers:
                self._probe_workers.remove(wk)
            release(wk)
            if getattr(self, "_shut", False):
                return
            if err or res is None:
                self._probe_results[target_sid] = (False, 9999, f"失败：{str(err)[:40]}")
            else:
                self._probe_results[target_sid] = res
            vis_now = self._visible_sources()
            for r_idx, s_obj in enumerate(vis_now):
                if s_obj.id == target_sid:
                    cell = self.table.item(r_idx, 4)
                    if cell is not None:
                        self._apply_status_cell_style(cell, s_obj)
                    break

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _probe_all(self) -> None:
        for src in self._sources:
            if src.enabled:
                self._probe_one(src.id)

    def shutdown(self) -> None:
        self._shut = True
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        for w in list(self._probe_workers):
            release(w)
        self._probe_workers.clear()
