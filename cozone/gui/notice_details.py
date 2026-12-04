"""A bounded, literal snapshot of a notice and its original actions."""
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QPlainTextEdit,
                               QPushButton, QScrollArea, QVBoxLayout, QWidget)

MAX_DISPLAY_CHARS = 64000


class NoticeDetailsDialog(QDialog):
    def __init__(self, text, actions, run_action, parent=None):
        super().__init__(parent)
        self.setWindowTitle('通知详情')
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(720, 420)
        self.setMinimumSize(360, 240)
        self.full_text = str(text)
        self._run_action = run_action
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.text.setTabChangesFocus(True)
        self.text.setMinimumHeight(80)
        self.text.setAccessibleName('通知完整文字')
        self.text.setPlainText(self.full_text[:MAX_DISPLAY_CHARS])
        self.truncation = QLabel('内容较长，显示前 64,000 字符；可复制全部文字。')
        self.truncation.setWordWrap(True)
        self.truncation.setVisible(len(self.full_text) > MAX_DISPLAY_CHARS)
        self.copy_button = QPushButton('复制全部文字')
        self.copy_button.clicked.connect(lambda: QApplication.clipboard().setText(self.full_text))
        self.close_button = QPushButton('关闭')
        self.close_button.clicked.connect(self.reject)
        self.action_buttons = []
        self.action_labels = []
        self.action_scroll = QScrollArea()
        self.action_scroll.setWidgetResizable(True)
        self.action_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.action_scroll.setAccessibleDescription('操作按钮聚焦时，可用 PageUp、PageDown、Home、End 阅读完整操作说明')
        self.action_scroll.setMaximumHeight(160)
        content = QWidget()
        rows = QVBoxLayout(content)
        rows.setContentsMargins(6, 4, 6, 4)
        for name, callback in actions:
            label = QLabel(str(name))
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            button = QPushButton('执行')
            button.setAccessibleName('执行：' + str(name))
            label.setBuddy(button)
            button.clicked.connect(lambda _checked=False, cb=callback: self._execute(cb))
            button.installEventFilter(self)
            row = QHBoxLayout()
            row.addWidget(label, 1)
            row.addWidget(button, 0, Qt.AlignVCenter)
            rows.addLayout(row)
            self.action_labels.append(label)
            self.action_buttons.append(button)
        self.action_scroll.setWidget(content)
        self.action_scroll.setMinimumHeight(min(44 * len(self.action_buttons), 132))
        self.action_scroll.setVisible(bool(self.action_buttons))
        footer = QHBoxLayout()
        footer.addWidget(self.copy_button)
        footer.addStretch(1)
        footer.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.text, 1)
        layout.addWidget(self.truncation)
        layout.addWidget(self.action_scroll)
        layout.addLayout(footer)
        previous = self.text
        for button in [self.copy_button, *self.action_buttons, self.close_button]:
            QWidget.setTabOrder(previous, button)
            previous = button

    def _execute(self, callback):
        self.accept()
        self._run_action(callback)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.FocusIn and watched in self.action_buttons:
            self.action_scroll.ensureWidgetVisible(watched, 8, 8)
        elif event.type() == QEvent.KeyPress and watched in self.action_buttons and not event.modifiers():
            bar = self.action_scroll.verticalScrollBar()
            values = {Qt.Key_Home: bar.minimum(), Qt.Key_End: bar.maximum(),
                      Qt.Key_PageUp: bar.value() - bar.pageStep(),
                      Qt.Key_PageDown: bar.value() + bar.pageStep()}
            if event.key() in values:
                bar.setValue(values[event.key()])
                event.accept()
                return True
        return super().eventFilter(watched, event)
