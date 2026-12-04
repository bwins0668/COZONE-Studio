"""Non-destructive checks of an already-owned, fixed list of indexed files.

Call on a worker.  This helper neither queries nor changes the index, discovers
new files, opens a desktop handler, writes caches, nor runs video decoders.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass

MAX_ISSUES = 1000


@dataclass(frozen=True)
class PreviewIssue:
    state: str
    item_id: int
    path: str
    reason: str


@dataclass(frozen=True)
class PreviewInspection:
    total: int
    checked: int
    cancelled: bool
    ok: int
    decoded_images: int
    readable_other: int
    issues: tuple[PreviewIssue, ...]
    issues_total: int
    issues_truncated: int


def inspect_library_files(files, *, cancelled=None, progress=None) -> PreviewInspection:
    """Inspect exact supplied indexed paths; cancellation/limits are explicit.

    ``ok`` means readable (and actually decoded for images); readable_other
    explicitly counts videos/other files whose preview was NOT decoded.
    Up to MAX_ISSUES detail rows are retained; all files are still checked.
    """
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtGui import QImageReader

    records = tuple(files)
    total = len(records)
    checked = ok = decoded = readable_other = issue_count = 0
    issues = []
    was_cancelled = False
    for record in records:
        if cancelled is not None and cancelled():
            was_cancelled = True
            break
        path = str(record.get("path") or "")
        item_id = record.get("item_id", 0)
        state = reason = ""
        try:
            if not path or not os.path.isabs(path):
                raise ValueError("indexed file path must be absolute")
            before = os.stat(path)
            if not stat.S_ISREG(before.st_mode):
                state, reason = "unreadable", "路径已不是普通文件"
            else:
                with open(path, "rb") as source:
                    source.read(1)
                if record.get("kind") == "image":
                    reader = QImageReader(path)
                    reader.setAutoTransform(True)
                    size = reader.size()
                    if size.isValid() and max(size.width(), size.height()) > 192:
                        reader.setScaledSize(size.scaled(QSize(192, 192), Qt.KeepAspectRatio))
                    image = reader.read()
                    if image.isNull():
                        state, reason = "decode_failed", "文件可读，但图像解码失败"
                    del reader
                after = os.stat(path)
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    state, reason = "unreadable", "检查期间文件发生变化，请重试"
                if not state:
                    ok += 1
                    if record.get("kind") == "image":
                        decoded += 1
                    else:
                        readable_other += 1
        except FileNotFoundError:
            state, reason = "missing", "文件已缺失；索引与元数据保持不变"
        except (OSError, ValueError, TypeError):
            state, reason = "unreadable", "文件暂不可读取；索引与元数据保持不变"
        if state:
            issue_count += 1
            if len(issues) < MAX_ISSUES:
                issues.append(PreviewIssue(state, item_id, path, reason))
        checked += 1
        if progress is not None:
            progress(checked, total, path)
    return PreviewInspection(total, checked, was_cancelled, ok, decoded, readable_other,
                             tuple(issues), issue_count, max(0, issue_count - len(issues)))
