"""The paste editor rejects oversized input explicitly instead of truncating it.

v0.17: every paste (Ctrl+V, Shift+Insert, 粘贴 in the context menu, a drop on the box, the 粘贴 button, the clipboard
watch, dropped files) goes through ``LinkInput.place_links``: the links alone, one per line, never splitting a line,
the cursor on a fresh line afterwards, one undo step; repeats (``task_state._url_key``) are left out and counted."""
from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QPlainTextEdit

from ..core.router import extract_link_occurrences, extract_urls, safe_classify
from ..core.task_state import _url_key

MAX_PASTE_LINES = 100_000
MAX_PASTE_CHARS = 32 * 1024 * 1024
BULK_THRESHOLD = 200
SMALL_CHARS = 65_536                # a paste / file up to this size is handled link by link
_LS, _PS = "\u2028", "\u2029"
# v0.17: the words of the link box and of the 粘贴 / 开始下载 buttons next to it (the main window's layout puts them on
# the widgets and re-exports the names).  开始下载 answers Ctrl + the main Enter key and Ctrl + the keypad's Enter
INPUT_PLACEHOLDER = ""
INPUT_TIP = "粘贴链接，Ctrl+Enter 下载"
PASTE_TIP = "粘贴剪贴板里的链接"
GO_TEXT, GO_TIP = "开始下载", "Ctrl+Enter 开始下载"


class LinkInput(QPlainTextEdit):
    rejected = Signal(str)
    files_dropped = Signal(list)        # v0.17: local files dropped on / pasted into the box (their paths)
    pasted = Signal(object)             # v0.17: the PasteResult of a paste that placed or skipped links

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName("链接或分享文案")

    def accepts_text(self, text: str) -> bool:
        if len(text) > MAX_PASTE_CHARS:
            self.rejected.emit("粘贴内容超过字符上限，请点「批量导入…」导入 TXT/CSV。原内容已保留。")
            return False
        if sum(bool(line.strip()) for line in text.splitlines()) > MAX_PASTE_LINES:
            self.rejected.emit("超过 100,000 行。用「批量导入…」导入 TXT/CSV（最多 1,000,000 行）。"
                               "原内容已保留。")
            return False
        return True

    def append_text(self, text: str) -> bool:
        existing = self.toPlainText().strip()
        candidate = existing + "\n" + text if existing else text
        if not self.accepts_text(candidate):
            return False
        self.setPlainText(candidate.strip())
        return True

    # ---------------------------------------------------------------- v0.17 one way in for every paste
    def place_links(self, text: str, cursor: QTextCursor | None = None, *, keep=None) -> PasteResult:
        """Put the links of ``text`` at ``cursor`` (default: the box's own cursor, which then follows), one per line,
        in order, without the words around them.  A line is never split: after text on the cursor's line the links
        go below it; at the start of a line they go there and the rest moves down; a selection is replaced first.
        The cursor ends at the start of the line after the last link.  Links already in the box, and repeats inside
        ``text``, are left out (``task_state._url_key``, the scheduler's 「已在队列中」 rule).  One undo step.
        A big text (>= 200 lines or > 64 KB) goes in as it is, on its own lines.  ``keep``: only links it accepts
        (then never the as-it-is path).  Nothing changes when ``text`` holds no link (``found`` False)."""
        text = _plain(text)
        c = QTextCursor(cursor if cursor is not None else self.textCursor())
        big = keep is None and is_big_text(text)
        if big:
            chunk = text.strip("\n")
            if not chunk.strip():
                return PasteResult()
            if not self._fits(c, chunk):
                return PasteResult(big=True, refused=True)
            n, dup = sum(1 for ln in chunk.splitlines() if ln.strip()), 0
        else:
            found = links_per_line(text)
            if keep is not None:
                found = [u for u in found if keep(u)]
            if not found:
                return PasteResult()
            seen = set()
            if self.document().blockCount() <= BULK_THRESHOLD:        # (a bigger box: the bulk import dedupes)
                seen = {paste_key(u) for u in links_per_line(self._text_without_selection(c))}
            existing, within = set(seen), set()
            new, duplicates_input, duplicates_editor = [], [], []
            for u in found:
                k = paste_key(u)
                if k in within:
                    duplicates_input.append(u)
                    continue
                within.add(k)
                if k in existing:
                    duplicates_editor.append(u)
                    continue
                seen.add(k)
                new.append(u)
            dup = len(found) - len(new)
            if not new:
                res = PasteResult(dup=dup, duplicate_input=tuple(duplicates_input),
                                  duplicate_editor=tuple(duplicates_editor))
                self.pasted.emit(res)          # (nothing changes in the box; the window says why)
                return res
            chunk, n = "\n".join(new), len(new)
            if not self._fits(c, chunk):
                return PasteResult(dup=dup, refused=True)
        c.beginEditBlock()
        try:
            if c.hasSelection():
                c.removeSelectedText()
            before, after = _around(c)
            if before.strip():                         # never split a line: go below it
                c.movePosition(QTextCursor.EndOfBlock)
                after = ""
            prefix = "\n" if before.strip() else ""
            last = not c.block().next().isValid()
            suffix = "\n" if (after.strip() or last) else ""
            c.insertText(prefix + chunk + suffix)
            if not suffix:
                c.movePosition(QTextCursor.NextBlock)  # (past the line break that was there already)
        finally:
            c.endEditBlock()
        if cursor is None:
            self.setTextCursor(c)
            self.ensureCursorVisible()
        res = PasteResult(links=n, dup=dup, big=big,
                          duplicate_input=tuple(duplicates_input) if not big else (),
                          duplicate_editor=tuple(duplicates_editor) if not big else ())
        self.pasted.emit(res)
        return res

    def paste_at_end(self, text: str, *, keep=None) -> PasteResult:
        """``place_links`` at the end of the box (the 粘贴 button, the clipboard watch, dropped files, the window's
        drops): the box's cursor follows only when it was at the end already (someone editing elsewhere keeps it)."""
        c = QTextCursor(self.document())
        c.movePosition(QTextCursor.End)
        mine = self.textCursor().atEnd() and not self.textCursor().hasSelection()
        res = self.place_links(text, c, keep=keep)
        if res.links and mine:
            self.move_to_end()
        return res

    def move_to_end(self) -> None:
        end = self.textCursor()
        end.movePosition(QTextCursor.End)
        self.setTextCursor(end)
        self.ensureCursorVisible()

    def _fits(self, c: QTextCursor, chunk: str) -> bool:
        """MAX_PASTE_LINES / MAX_PASTE_CHARS of the whole box after the paste (a refusal is told by ``rejected``)."""
        rest = self._text_without_selection(c)
        return self.accepts_text(rest + "\n" + chunk if rest else chunk)

    def _text_without_selection(self, c: QTextCursor) -> str:
        if not c.hasSelection():
            return self.toPlainText()
        a = QTextCursor(self.document())
        a.setPosition(c.selectionStart(), QTextCursor.KeepAnchor)
        b = QTextCursor(self.document())
        b.setPosition(c.selectionEnd())
        b.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        return _plain(a.selectedText() + b.selectedText())

    # ---------------------------------------------------------------- Qt's entry points
    def canInsertFromMimeData(self, source) -> bool:  # noqa: N802
        return source.hasUrls() or source.hasHtml() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):  # noqa: N802
        """Ctrl+V, Shift+Insert, the context menu's 粘贴 (``paste()``) and a drop on the box all end here.  Local
        files are not typed into the box: ``files_dropped`` hands them to the window."""
        if source.hasUrls():
            files = [u.toLocalFile() for u in source.urls() if u.isLocalFile()]
            if files:
                self.files_dropped.emit(files)
                return
        text = mime_link_text(source)
        if not text:
            return super().insertFromMimeData(source)
        res = self.place_links(text)
        if res.found:
            return
        # no link: Qt's own paste (editing a link by hand), within the box's limits
        if self._fits(self.textCursor(), _plain(text)):
            super().insertFromMimeData(source)

    def keyPressEvent(self, e):  # noqa: N802
        # Shift+Enter is a plain line break (Qt's default puts a U+2028 line separator into the text)
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and e.modifiers() & Qt.ShiftModifier \
                and not e.modifiers() & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            self.textCursor().insertText("\n")
            self.ensureCursorVisible()
            e.accept()
            return
        super().keyPressEvent(e)


@dataclass(frozen=True)
class PasteResult:
    """What one paste did: ``links`` placed (lines, for a big text), ``dup`` repeats left out, ``big`` (inserted
    as it is), ``refused`` (over the box's limits: nothing changed, ``rejected`` told why)."""
    links: int = 0
    dup: int = 0
    big: bool = False
    refused: bool = False
    duplicate_input: tuple[str, ...] = ()
    duplicate_editor: tuple[str, ...] = ()

    @property
    def found(self) -> bool:
        """The text held a link (or was a big text): False means nothing was done."""
        return bool(self.links or self.dup or self.big or self.refused)


def _plain(text) -> str:
    """Line breaks as ``\\n`` (CRLF from chats, Qt's paragraph / line separators)."""
    return (str(text or "").replace("\r\n", "\n").replace("\r", "\n")
            .replace(_PS, "\n").replace(_LS, "\n"))


def _around(c: QTextCursor) -> tuple[str, str]:
    """The text of the cursor's line before and after it."""
    a = QTextCursor(c)
    a.movePosition(QTextCursor.StartOfBlock, QTextCursor.KeepAnchor)
    b = QTextCursor(c)
    b.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
    return a.selectedText().rsplit(_LS, 1)[-1], b.selectedText().split(_LS, 1)[0]


def is_big_text(text: str) -> bool:
    """A paste that goes in as it is (no work per line on the GUI thread)."""
    return text.count("\n") >= BULK_THRESHOLD or len(text) > SMALL_CHARS


def links_per_line(text: str) -> list[str]:
    """Every link of ``text`` in order (``router.extract_urls`` line by line: a link repeated on another line too)."""
    return [u for line in _plain(text).split("\n") if line.strip() for u in extract_link_occurrences(line)]


def mime_link_text(source) -> str:
    """Prefer real plain-text links; HTML-only copies contribute bounded anchor hrefs, never scripts or images.
    Clipboard monitoring calls place_links with plain text directly and never takes this path.
    """
    text = source.text() if source.hasText() else ""
    if len(text) > SMALL_CHARS:
        return text
    if extract_urls(text):
        return text
    if source.hasUrls():
        urls = "\n".join(u.toString() for u in source.urls() if not u.isLocalFile())
        if urls:
            return urls
    if source.hasHtml():
        html = source.html()
        if len(html) <= 1_048_576:
            parser = _AnchorLinks()
            try:
                parser.feed(html)
            except (ValueError, RecursionError):
                return text
            if parser.links:
                return "\n".join(parser.links)
    return text


class _AnchorLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "a" or len(self.links) >= 200:
            return
        href = dict(attrs).get("href") or ""
        if href.lower().startswith(("https://", "http://", "magnet:?")):
            self.links.extend(extract_urls(href)[:200 - len(self.links)])


def link_key(url: str) -> str:
    """The identity of a link (``task_state._url_key``); a link the router cannot read is its own spelling."""
    try:
        return _url_key(url)
    except Exception:  # noqa: BLE001 - a malformed link is only compared by its text
        return str(url or "").strip().rstrip("/").lower()


def paste_key(url: str) -> str:
    """An editor identity: preserve distinct account pages while task/Route identity remains unchanged."""
    route = safe_classify(url)
    page = str(route.tab or route.section or "")
    if route.platform.value == "instagram" and route.kind.value == "profile":
        parts = urlsplit(route.url).path.strip("/").split("/")
        if len(parts) > 1 and parts[1].lower() in ("reels", "tagged", "saved"):
            page = parts[1].lower()
    key = link_key(url)
    return key + "|page:" + page if page else key


def goes_to_bulk(text: str) -> bool:
    """开始下载 hands the box to the bulk import (and the preview says so first): >= 200 links, or more than 64 KB."""
    return len(text) > SMALL_CHARS or len(extract_urls(text)) >= BULK_THRESHOLD


def preview_source(editor) -> tuple[str, int]:
    """Read only the visible preview's first few blocks for a large document."""
    count = editor.document().blockCount()
    # Qt counts UTF-16 code units; Python's input boundary counts Unicode characters. Read a bounded
    # possible-small document before deciding, including many comment/empty lines and surrogate pairs.
    if editor.document().characterCount() <= 2 * SMALL_CHARS + 1:
        text = editor.toPlainText()
        if len(text) <= 65_536:
            return text, 0
        return text[:16_384], count
    block = editor.document().firstBlock()
    lines = []
    while block.isValid() and len(lines) < 6:
        lines.append(block.text()[:4096])
        block = block.next()
    return "\n".join(lines), count
