"""电子书：搜索 → 结果 → 右侧下载，下载时列出各格式及其条件（原始文件优先；EPUB > PDF > MOBI/AZW3 > TXT > DjVu）。"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QTableWidgetItem, QWidget

from ..core.collection_admission import resolve_collection_format
from .simple_collection import MAX_MENU_ROWS, Choice, SimpleCollectionWorkspace, condition_text, size_text

_ORDER = {'epub': 0, 'pdf': 1, 'mobi': 2, 'azw3': 2, 'txt': 3, 'djvu': 4}


def _book_label(option, item, repeated):
    fmt = resolve_collection_format(option) or option.format
    parts = [fmt.upper() if fmt else '文件', size_text(option.size_bytes),
             '原始文件' if option.is_original else '来源转换']
    name = option.title.strip()
    if repeated and name and name != item.title:    # 同一格式有多个文件时用文件名区分
        parts.append(name[:48])
    return ' · '.join(part for part in parts if part)


class EbookWorkspace(SimpleCollectionWorkspace):
    zlib_account_requested = Signal()
    open_ebook_reader_requested = Signal(str)
    KIND = 'ebooks'
    OBJECT_NAME = 'ebookWorkspace'
    PLACEHOLDER = '搜索书名或作者'
    COLUMNS = ('书名', '作者', '年份', '来源')
    V3_TITLE = '电子书'
    V3_DESC = ''
    EMPTY_ICON = 'book'
    EMPTY_TITLE = '搜索书名、作者或 ISBN'
    EMPTY_SUB = '搜索公版书源，结果按选定格式优先显示。'
    ACTION = '下载'
    ACTION_HINT = '：选择格式下载'
    NOISE_WORDS = ('判决书', '裁定书', '决定书', '调解书', '有限公司', '纠纷')
    DROP_WORDS = ('判决书', '裁定书', '决定书', '调解书', '纠纷', '人民法院', '人民检察院',
                  '公安局', '行政复议', '著作权', '商标', '专利', '有限公司', '股份有限公司')

    def _build_ui(self):
        super()._build_ui()
        bar = QWidget(self)
        bar.setObjectName('ebookFormatBar')
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        label = QLabel('优先格式', bar)
        self.format_combo = QComboBox(bar)
        self.format_combo.setObjectName('ebookFormatPreference')
        self.format_combo.setToolTip('优先列出所选格式，否则显示可用格式')
        for text, value in (('全部格式', ''), ('EPUB', 'epub'), ('PDF', 'pdf'), ('MOBI', 'mobi'),
                            ('AZW3', 'azw3'), ('TXT', 'txt'), ('DjVu', 'djvu')):
            self.format_combo.addItem(text, value)
        row.addWidget(label)
        row.addWidget(self.format_combo)
        row.addStretch(1)
        self.reader_hub_button = QPushButton('打开电子书架', bar)
        self.reader_hub_button.setObjectName('ebookOpenHub')
        self.reader_hub_button.setToolTip('打开电子书阅读与导出')
        self.reader_hub_button.clicked.connect(
            lambda: self.open_ebook_reader_requested.emit(
                self.query_edit.text().strip() if hasattr(self, 'query_edit') else ''
            )
        )
        row.addWidget(self.reader_hub_button)
        self.account_button = QPushButton('Z-Library 账号', bar)
        self.account_button.setObjectName('ebookZlibAccount')
        self.account_button.clicked.connect(lambda: self.zlib_account_requested.emit())
        row.addWidget(self.account_button)
        self.layout().insertWidget(1, bar)
        self.results_table.setHorizontalHeaderItem(len(self.COLUMNS), QTableWidgetItem('下载'))
        self.results_table.setAlternatingRowColors(False)
        self.results_table.setProperty('chromeless', True)
        if self._embedded:
            label.setProperty('role', 'muted')
            self.format_combo.setFixedHeight(30)
            for btn in (self.reader_hub_button, self.account_button):
                btn.setProperty('chrome', 'tool')
                btn.setProperty('tier', 'ghost')
                btn.setFixedHeight(28)
                btn.setCursor(Qt.PointingHandCursor)
                btn.style().unpolish(btn)
                btn.style().polish(btn)
        self.refresh_account_button()

    def refresh_account_button(self):
        from ..core import zlib_account

        account = zlib_account.active_account()
        logged = account is not None and account.logged_in
        self.account_button.setText('Z-Library 已登录' if logged else 'Z-Library 账号')
        self.account_button.setToolTip(
            '可重新登录或退出' if logged and account.email
            else '本人登录后可下载已授权书籍，不保存密码。')

    def _accept(self, item):
        return not any(word in item.title for word in self.DROP_WORDS)

    def _row_values(self, item, provider_name):
        return item.title, '、'.join(item.creators), item.year[:4], provider_name

    def _rank(self, item):
        # 关联度相同时，聚合书目和中文原著优先于宽泛的档案库。
        return {'archive_books': 2, 'wikisource': 1}.get(item.provider_id, 0)

    def _choices(self, item, options):
        rows = []
        for index, option in enumerate(options):
            fmt = resolve_collection_format(option)
            if option.downloadable and fmt in _ORDER:
                rows.append((not option.is_original, _ORDER[fmt], index, option))
        preferred = self.format_combo.currentData() if hasattr(self, 'format_combo') else ''
        filtered = False
        if preferred:
            matching = [row for row in rows if resolve_collection_format(row[3]) == preferred]
            if matching:                # 用户选了优先格式：只列该格式，避免误点
                rows = matching
                filtered = True
        rows.sort(key=lambda row: row[:3])
        formats = [resolve_collection_format(row[3]) for row in rows]
        choices = []
        for number, row in enumerate(rows[:MAX_MENU_ROWS]):
            option = row[3]
            repeated = formats.count(resolve_collection_format(option)) > 1
            mark = '（推荐）' if number == 0 and len(rows) > 1 else ''
            choices.append(Choice(_book_label(option, item, repeated) + mark, (option,)))
        saveable = {id(row[3]) for row in rows}
        seen = set()
        for option in options:          # 不能下载的版本：说明条件
            if id(option) in saveable:
                continue
            fmt = resolve_collection_format(option) or option.format
            if filtered and fmt != preferred:
                continue
            supported = fmt in _ORDER
            label = ((fmt.upper() + ' — ') if fmt else '') + (
                condition_text(option, supported=supported) if fmt or not option.note
                else option.note.strip()[:60])
            if label not in seen and len(seen) < 8:
                seen.add(label)
                choices.append(Choice(label))
        return choices


__all__ = ['EbookWorkspace']
