"""Scene ``input`` (v0.17): the link box of the main window.

Shots, all at 1280×800 on the window ``main`` seeded: three links pasted one after the other (the box grows, the
「识别到」 line under it), thirty links pasted at once (the box at its tallest, the preview for many links), and a
.txt file with three links dropped on the box (through ``LinkInput.files_dropped``, i.e. ``_dropped_files``).  The
links go in the way a paste does (``insertFromMimeData``) - never through the clipboard, which is the real one of this
desktop.  The box is empty again when the scene ends.
"""
from __future__ import annotations

WINDOWS = ("input",)
TITLES = {
    "input_3": "输入框：连着粘贴 3 个链接",
    "input_30": "输入框：一次粘贴 30 个链接（输入框到最高，预览按平台计数）",
    "input_txt": "输入框：拖入一个有 3 个链接的 .txt",
    "input_v018": "输入框：分享链接拆分、跨平台目标与日本语链接",
}
THREE = ("https://www.instagram.com/natgeo/", "https://x.com/nasa/status/1850000000000000001",
         "https://www.bilibili.com/video/BV1xx411c7mD")
TXT_NAME = "links.txt"


def thirty() -> list[str]:
    """Thirty links of six platforms (profiles and single works)."""
    out = [f"https://www.instagram.com/travel_{i:02d}/" for i in range(8)]
    out += [f"https://x.com/space_{i:02d}" for i in range(6)]
    out += [f"https://www.douyin.com/video/74300000000000000{i:02d}" for i in range(5)]
    out += [f"https://www.youtube.com/watch?v=Kx7tR2mP9{i:02d}" for i in range(4)]
    out += [f"https://www.bilibili.com/video/BV1xx411c7{i:02d}" for i in range(4)]
    out += [f"https://www.threads.com/@writer_{i:02d}" for i in range(3)]
    return out


def paste(w, text: str) -> None:
    """``text`` into the link box as a paste puts it there (no clipboard)."""
    from PySide6.QtCore import QMimeData

    md = QMimeData()
    md.setText(text)
    w.input.insertFromMimeData(md)


def shoot(ctx) -> None:
    sh, w = ctx.sh, ctx.w
    if "input" not in ctx.only:
        return
    from pathlib import Path

    from PySide6.QtGui import QTextCursor

    w.resize(*sh.FULL)
    w.input.clear()
    sh.pump(0.1)
    # three links, pasted one after the other (v0.17: each paste ends on a new line by itself)
    for url in THREE:
        w.input.moveCursor(QTextCursor.End)
        paste(w, url)
        sh.pump(0.05)
    sh.pump(0.2)
    ctx.shots.grab(w, "input_3", sh.FULL, toolbar=True)
    # thirty links at once
    w.input.clear()
    paste(w, "\n".join(thirty()))
    sh.pump(0.3)
    ctx.shots.grab(w, "input_30", sh.FULL, toolbar=True)
    # a .txt with three links dropped on the box
    w.input.clear()
    txt = Path(sh.OUT_DIR).parent / TXT_NAME
    txt.write_text("\n".join(THREE) + "\n", "utf-8")
    before = w.notices.current
    w.input.files_dropped.emit([str(txt)])
    sh.pump(0.3)
    ctx.shots.grab(w, "input_txt", sh.FULL, toolbar=True)
    w.input.clear()
    w._short_cache_dict()["https://t.cn/v018-example"] = "https://www.instagram.com/p/AbCdEfGhI/"
    paste(w, "https://www.instagram.com/p/AbC/?igsh=YWJj==https://x.com/a/status/1\n"
          "https://t.cn/v018-example\nhttps://www.pinterest.jp/hanako/お気に入り/")
    sh.pump(0.3)
    ctx.shots.grab(w, "input_v018", sh.FULL, toolbar=True)
    # back to what the next scenes expect: an empty box, the notice of before
    w.input.clear()
    if w.notices.current != before:
        sh.wait_until(lambda: w.notices.current == before, 12)
    sh.pump(0.1)
