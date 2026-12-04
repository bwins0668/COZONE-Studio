"""Automation Rule Manager & Archive Password Vault dialogs for Studio 8.0."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...core.automation_rules import (
    AutomationRule,
    AutomationRuleEngine,
    AutomationRuleStore,
    PasswordVaultStore,
    TaskAutomationContext,
    default_automation_presets,
)
from ...core.settings import app_dir
from .widgets import StatusBadge, StudioCard, polish_studio_dialog, studio_prompt


class PasswordVaultDialog(QDialog):
    """Manage remembered archive unpack passwords safely (masked display by default)."""

    def __init__(self, parent: QWidget | None = None, *, base_dir: Path | None = None):
        super().__init__(parent)
        self._store = PasswordVaultStore(base_dir or app_dir())
        self.setWindowTitle("解压密码库")
        self.resize(560, 400)

        root = QVBoxLayout(self)
        polish_studio_dialog(self, root, "解压密码库", "任务按资源或目录匹配密码")

        head = QLabel("自动记录成功解压的网盘压缩包密码，在同任务或同目录后续压缩包解压时优先自动匹配。", self)
        head.setWordWrap(True)
        head.setProperty("role", "muted")
        root.addWidget(head)

        self.list_widget = QListWidget(self)
        root.addWidget(self.list_widget, 1)

        btn_row = QHBoxLayout()
        self.add_btn = QPushButton("添加密码…", self)
        self.add_btn.setProperty("tier", "primary")
        self.add_btn.clicked.connect(self._add_entry)
        self.del_btn = QPushButton("删除所选", self)
        self.del_btn.setProperty("tier", "danger")
        self.del_btn.clicked.connect(self._remove_selected)
        btn_row.addWidget(self.add_btn)
        btn_row.addWidget(self.del_btn)
        btn_row.addStretch(1)
        root.addLayout(btn_row)

        close_box = QDialogButtonBox(QDialogButtonBox.Close, self)
        close_box.button(QDialogButtonBox.Close).setText("关闭")
        close_box.rejected.connect(self.reject)
        root.addWidget(close_box)
        self.refresh()

    def refresh(self) -> None:
        self.list_widget.clear()
        rows = self._store.redacted_entries()
        if not rows:
            it = QListWidgetItem("暂无已保存的解压密码")
            it.setFlags(Qt.NoItemFlags)
            self.list_widget.addItem(it)
            return
        for row in rows:
            scope = row["label"] or row["folder"] or row["platform"] or "全局通用"
            it = QListWidgetItem(f"{row['masked_password']}  ·  {scope}  (匹配 {row['used_count']} 次)")
            it.setData(Qt.UserRole, row["id"])
            self.list_widget.addItem(it)

    def _add_entry(self) -> None:
        pwd, ok = studio_prompt(self, "添加解压密码", "输入常用或资源对应的解压密码：", password_mode=True)
        if not ok or not pwd.strip():
            return
        label, _ = studio_prompt(self, "可选备注", "资源名称或网盘平台（选填）")
        self._store.remember(pwd.strip(), label=label.strip())
        self.refresh()

    def _remove_selected(self) -> None:
        cur = self.list_widget.currentItem()
        if cur is None:
            return
        eid = cur.data(Qt.UserRole)
        if eid and self._store.remove(str(eid)):
            self.refresh()


class AutomationRulesDialog(QDialog):
    """Configure download-complete automation rules, preset pipelines & safe Dry-Run simulator."""

    def __init__(self, parent: QWidget | None = None, *, base_dir: Path | None = None):
        super().__init__(parent)
        self._base = base_dir or app_dir()
        self._store = AutomationRuleStore(self._base)
        self._engine = AutomationRuleEngine(base_dir=self._base, rule_store=self._store)
        self.setWindowTitle("自动化规则引擎 (任务完成后自动执行)")
        self.resize(700, 480)

        root = QVBoxLayout(self)
        polish_studio_dialog(self, root, "自动化规则引擎", "任务完成后按条件自动解压 / 封装 MP4 / 提取音轨 / 分类归档")

        bar = QHBoxLayout()
        self.preset_btn = QPushButton("导入预设", self)
        self.preset_btn.clicked.connect(self._import_presets)
        self.dryrun_btn = QPushButton("试运行测试 (Dry-Run)", self)
        self.dryrun_btn.clicked.connect(self._run_dry_test)
        self.vault_btn = QPushButton("密码库管理…", self)
        self.vault_btn.clicked.connect(self._open_vault)
        bar.addWidget(self.preset_btn)
        bar.addWidget(self.dryrun_btn)
        bar.addStretch(1)
        bar.addWidget(self.vault_btn)
        root.addLayout(bar)

        # Quick rule builder
        builder = StudioCard(self, padding=(12, 10, 12, 10), spacing=6)
        bl = builder.body_layout()
        brow = QHBoxLayout()
        self.name_edit = QLineEdit(builder)
        self.name_edit.setAccessibleName("规则名称")
        self.kind_combo = QComboBox(builder)
        for lbl, key in (("全部类型", ""), ("压缩包 (.zip/.7z/.rar)", "archive"), ("视频", "video"), ("音频", "audio")):
            self.kind_combo.addItem(lbl, key)
        self.action_combo = QComboBox(builder)
        for lbl, key in (
            ("自动安全解压", "auto_unpack"),
            ("无损封装 MP4", "remux_mp4"),
            ("提取 MP3 音轨", "extract_audio"),
            ("按分类移动子目录", "categorize_move"),
            ("仅桌面通知", "notify"),
        ):
            self.action_combo.addItem(lbl, key)
        add_btn = QPushButton("添加并启用", builder)
        add_btn.setProperty("tier", "primary")
        add_btn.clicked.connect(self._add_rule)
        brow.addWidget(self.name_edit, 1)
        brow.addWidget(self.kind_combo)
        brow.addWidget(self.action_combo)
        brow.addWidget(add_btn)
        bl.addLayout(brow)
        root.addWidget(builder)

        self.rule_list = QListWidget(self)
        self.rule_list.itemChanged.connect(self._on_item_toggled)
        root.addWidget(self.rule_list, 1)

        foot = QHBoxLayout()
        self.dryrun_lbl = QLabel("勾选即可启用对应规则，不会影响未开启规则的普通任务。", self)
        self.dryrun_lbl.setProperty("role", "muted")
        self.dryrun_badge = StatusBadge("就绪", "ok", self)
        del_btn = QPushButton("删除所选规则", self)
        del_btn.setProperty("tier", "danger")
        del_btn.clicked.connect(self._delete_selected)
        foot.addWidget(self.dryrun_badge)
        foot.addWidget(self.dryrun_lbl, 1)
        foot.addWidget(del_btn)
        root.addLayout(foot)

        btns = QDialogButtonBox(QDialogButtonBox.Close, self)
        btns.button(QDialogButtonBox.Close).setText("完成")
        btns.rejected.connect(self.reject)
        root.addWidget(btns)
        self.refresh()

    def refresh(self) -> None:
        self.rule_list.blockSignals(True)
        self.rule_list.clear()
        for r in self._store.load():
            acts = "+".join(r.actions)
            kinds = ",".join(r.file_kinds) or "全类型"
            it = QListWidgetItem(f"{r.name}  [{kinds} → {acts}]")
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if r.enabled else Qt.Unchecked)
            it.setData(Qt.UserRole, r.id)
            self.rule_list.addItem(it)
        self.rule_list.blockSignals(False)

    def _on_item_toggled(self, item: QListWidgetItem) -> None:
        rid = str(item.data(Qt.UserRole) or "")
        if not rid:
            return
        on = item.checkState() == Qt.Checked
        cur = [
            AutomationRule(
                id=r.id,
                name=r.name,
                enabled=on if r.id == rid else r.enabled,
                trigger=r.trigger,
                platforms=r.platforms,
                file_kinds=r.file_kinds,
                keyword_regex=r.keyword_regex,
                min_size_mb=r.min_size_mb,
                actions=r.actions,
                webhook_url=r.webhook_url,
                target_dir=r.target_dir,
                audio_format=r.audio_format,
            )
            for r in self._store.load()
        ]
        self._store.save(cur)

    def _import_presets(self) -> None:
        cur = list(self._store.load())
        existing = {r.id for r in cur}
        added = 0
        for p in default_automation_presets():
            if p.id not in existing:
                cur.append(p)
                added += 1
        self._store.save(cur)
        self.refresh()
        self.dryrun_badge.set_badge("预设导入", "ok")
        self.dryrun_lbl.setText(f"已导入 {added} 条推荐自动化预设（默认关闭，可按需勾选开启）")

    def _add_rule(self) -> None:
        name = self.name_edit.text().strip()
        kind = str(self.kind_combo.currentData() or "")
        act = str(self.action_combo.currentData() or "notify")
        if not name:
            self.dryrun_lbl.setText("请先输入规则名称")
            return
        rule = AutomationRule(
            id=f"ar_{abs(hash(name)) % 100000:05d}",
            name=name,
            enabled=True,
            file_kinds=(kind,) if kind else (),
            actions=(act,),
        )
        self._store.upsert(rule)
        self.name_edit.clear()
        self.refresh()

    def _delete_selected(self) -> None:
        cur = self.rule_list.currentItem()
        if cur is None:
            return
        rid = str(cur.data(Qt.UserRole) or "")
        if rid and self._store.remove(rid):
            self.refresh()

    def _run_dry_test(self) -> None:
        sample = TaskAutomationContext(
            task_id="dry_run_demo",
            platform="lanzou",
            title="StudioTool_v1.0.zip",
            url="https://wwm.lanzn.com/iDemo",
            file_path="StudioTool_v1.0.zip",
        )
        rep = self._engine.execute_task_done(sample, dry_run=True)
        self.dryrun_badge.set_badge(f"命中 {len(rep.matched_rules)} 条", "accent" if rep.matched_rules else "muted")
        self.dryrun_lbl.setText(
            "；".join(r.detail for r in rep.results[:3]) if rep.results else "当前已启用规则未命中示例压缩包任务"
        )

    def _open_vault(self) -> None:
        dlg = PasswordVaultDialog(self, base_dir=self._base)
        dlg.exec()
        dlg.deleteLater()
