"""Virtual, identity-based view of resource DTOs; all mutations belong to the GUI thread."""
from __future__ import annotations

from dataclasses import replace
from html import escape

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal

from ..core.resource_models import MAX_RESULTS, ResourceHit, SearchOptions

HIT_ROLE = int(Qt.UserRole)
KEY_ROLE = HIT_ROLE + 1
COLUMNS = ("标题", "大小", "日期", "来源", "磁链信息")
SOURCE_STATE_LABELS = {
    "enabled": "已启用", "disabled": "已停用", "idle": "待查询", "queued": "待查询",
    "searching": "查询中", "resolving": "读取磁力中", "paused": "已暂停", "finished": "已完成",
    "cancelled": "已取消", "closed": "已关闭", "error": "失败", "unsupported": "暂不支持",
    "rate_limited": "限流等待", "rate_wait": "限流等待", "needs_proxy": "需要代理",
    "proxy_required": "需要代理",
}


def source_state_text(state: str) -> str:
    """Presentation only: internal controller/catalog state tokens stay untouched."""
    return SOURCE_STATE_LABELS.get(state, f"未知状态（{state}）")


def format_size(hit: ResourceHit) -> str:
    if hit.size_bytes is None:
        return hit.raw_size + "（未解析）" if hit.raw_size else "未知"
    value = float(hit.size_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    return "未知"


class ResourceSearchModel(QAbstractTableModel):
    """No item widgets, per-row animations, network, settings or scheduler access.

    ``loaded_hits`` is distinct from the filtered view. Persistent indexes survive
    only permutations of the same canonical keys; a merge/expansion resets them.
    Owners restore logical selection through unique ``origin_keys`` aliases and
    ``row_for_key``; an ambiguous alias never resolves to an arbitrary first row.
    Append-only batches use a single insert notification.
    """

    sort_requested = Signal(str, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._loaded: tuple[ResourceHit, ...] = ()
        self._hits: tuple[ResourceHit, ...] = ()
        self._keys: tuple[str, ...] = ()
        self._rows: dict[str, int] = {}
        self._alias_rows: dict[str, tuple[int, ...]] = {}
        self._display: tuple[tuple[str, ...], ...] = ()
        self._options = SearchOptions()
        self._keyword = ""
        self._valid_only = False
        self._favorite_only = False
        self._favorites: frozenset[str] = frozenset()

    @property
    def loaded_hits(self) -> tuple[ResourceHit, ...]:
        return self._loaded

    @property
    def hits(self) -> tuple[ResourceHit, ...]:
        return self._hits

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._hits)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < len(COLUMNS):
            return COLUMNS[section]
        if role == Qt.DisplayRole and orientation == Qt.Vertical:
            return section + 1
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._hits):
            return None
        row = index.row()
        hit = self._hits[row]
        if role == HIT_ROLE:
            return hit
        if role == KEY_ROLE:
            return self._keys[row]
        if role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            return self._display[row][index.column()]
        if role == Qt.TextAlignmentRole and index.column() == 1:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ToolTipRole:
            # A table tooltip is plain text; do not pass remote titles to rich QLabel.
            text = (f"{hit.title}\n大小：{format_size(hit)}\n日期：{hit.date_text or '未知'}\n"
                    f"来源：{self._display[row][3]}\n{self._display[row][4]}\n"
                    "已识别的哈希不代表资源在线可用。")
            return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>"
        return None

    def flags(self, index):
        return (Qt.ItemIsEnabled | Qt.ItemIsSelectable) if index.isValid() else Qt.NoItemFlags

    def hit_at(self, row: int) -> ResourceHit | None:
        return self._hits[row] if 0 <= row < len(self._hits) else None

    def rows_for_key(self, key: str) -> tuple[int, ...]:
        if key in self._rows:
            return (self._rows[key],)
        return self._alias_rows.get(key, ())

    def row_for_key(self, key: str) -> int:
        rows = self.rows_for_key(key)
        # An unresolved detail row may expand into several unrelated magnets.
        # Never silently choose the first (or select them all) for an old alias.
        return rows[0] if len(rows) == 1 else -1

    def set_hits(self, hits):
        from ..core.resource_results import merge_hits
        data = tuple(hits)
        if len(data) > MAX_RESULTS or any(not isinstance(h, ResourceHit) for h in data):
            raise ValueError("资源结果不是受限 ResourceHit 列表")
        self._loaded = merge_hits(data)
        self._rebuild()

    def set_filter(self, keyword="", options=None, *, valid_only=False, favorite_only=False):
        if options is not None and not isinstance(options, SearchOptions):
            raise TypeError("需要 SearchOptions")
        if options is not None and options.regex:
            raise ValueError("正则须由后台搜索控制器执行；本地筛选仅使用标题文字")
        previous = (self._keyword, self._options, self._valid_only, self._favorite_only)
        self._keyword = str(keyword)[:512]
        self._options = options or SearchOptions()
        self._valid_only = bool(valid_only)
        self._favorite_only = bool(favorite_only)
        try:
            self._rebuild()
        except Exception:
            self._keyword, self._options, self._valid_only, self._favorite_only = previous
            raise

    def set_favorites(self, keys):
        self._favorites = frozenset(keys)
        self._rebuild()

    def remove_keys(self, keys) -> int:
        targets = {str(k) for k in (keys or ()) if str(k)}
        if not targets or not self._loaded:
            return 0
        kept = tuple(h for h in self._loaded if h.key not in targets)
        removed = len(self._loaded) - len(kept)
        if removed > 0:
            self._loaded = kept
            self._rebuild()
        return removed

    def sort(self, column, order=Qt.AscendingOrder):
        kind = {0: "title", 1: "size", 2: "date"}.get(column)
        if kind is not None:
            self.sort_requested.emit(kind, order == Qt.DescendingOrder)

    def _rebuild(self):
        from ..core.resource_results import filter_hits
        rows = filter_hits(self._loaded, self._keyword, replace(self._options, deduplicate=False))
        if self._valid_only:
            rows = tuple(h for h in rows if h.downloadable)
        if self._favorite_only:
            rows = tuple(h for h in rows if h.key in self._favorites)
        keys = tuple(h.key for h in rows)
        display = tuple((h.title, format_size(h), h.date_text or "未知",
                         "、".join(h.sources) or h.source_name or h.source_id,
                         "已识别磁链" if h.downloadable else "可读取来源详情" if h.detail_url else "暂无磁链") for h in rows)
        old_count = len(self._hits)
        append = len(keys) > old_count and keys[:old_count] == self._keys
        same_keys = keys == self._keys
        reorder = len(keys) == old_count and set(keys) == set(self._keys) and not same_keys
        persistent = []
        if append:
            self.beginInsertRows(QModelIndex(), old_count, len(keys) - 1)
        elif reorder:
            self.layoutAboutToBeChanged.emit()
            persistent = [(i, self._keys[i.row()]) for i in self.persistentIndexList()]
        elif not same_keys:
            self.beginResetModel()
        self._hits, self._keys, self._display = tuple(rows), keys, display
        self._rows = {key: row for row, key in enumerate(keys)}
        aliases = {}
        for row, hit in enumerate(rows):
            for key in hit.origin_keys:
                aliases.setdefault(key, set()).add(row)
        self._alias_rows = {key: tuple(sorted(value)) for key, value in aliases.items()}
        if append:
            self.endInsertRows()
            if old_count:
                self.dataChanged.emit(self.index(0, 0), self.index(old_count - 1, len(COLUMNS) - 1))
        elif reorder:
            self.changePersistentIndexList([i for i, _ in persistent],
                [self.index(self._rows[key], i.column()) for i, key in persistent])
            self.layoutChanged.emit()
        elif not same_keys:
            self.endResetModel()
        if keys and (same_keys or reorder):
            self.dataChanged.emit(self.index(0, 0), self.index(len(keys) - 1, len(COLUMNS) - 1))
