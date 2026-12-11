"""Comic chapters through the ordinary download queue, and back onto the shelf (v0.93).

A chapter is one 「其他网站」 task whose ``folder_hint`` is :data:`HINT`; only such a task gets the fixed folder
``sites/mangadex.org/comic/<chapter id>/0001.png`` (``sites_engine``).  A link the user pastes keeps its old names.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from .comic_local import page_names
from .comic_models import Chapter, ComicError
from .comic_store import ComicStore, Download

HINT = "cozone:comic"
SITE = "mangadex.org"
FOLDER = ("comic", "{chapter_id}")
FILENAME = "{page:>04}.{extension}"
BATCH = 50
_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass(frozen=True)
class State:
    """``state``: none | partial | ready | missing (recorded, but the files are gone)."""

    state: str
    found: int = 0
    pages: int = 0
    folder: str = ""


def chapter_link(chapter_id: str) -> str:
    if not _ID.fullmatch(chapter_id):
        raise ValueError("chapter id")
    return f"https://{SITE}/chapter/{chapter_id}"


def folder(root: str, chapter_id: str) -> Path:
    if not _ID.fullmatch(chapter_id):
        raise ValueError("chapter id")
    return Path(root) / "sites" / SITE / "comic" / chapter_id


def state_for(d: Download | None, chapter_id: str) -> State:
    if d is None:
        return State("none")
    try:
        path = folder(d.root, chapter_id)
    except ValueError:
        return State("none")
    try:
        numbers = {int(n.split(".")[0]) for n in page_names(path) if n.split(".")[0].isdecimal()} if path.is_dir() else set()
    except ComicError:
        numbers = set()
    found = len(numbers & set(range(1, d.pages + 1)))
    kind = "ready" if found == d.pages and d.pages else "partial" if found else "missing"
    return State(kind, found, d.pages, str(path))


def state(store: ComicStore, chapter_id: str) -> State:
    return state_for(store.download(chapter_id), chapter_id)


def spec_for(chapter: Chapter, settings):
    """The task of one chapter; raises ValueError for a chapter that is not readable on MangaDex."""
    from .models import TaskOptions, TaskSpec

    if chapter.external_url or chapter.pages <= 0:
        raise ValueError("外站章节不能下载")
    return TaskSpec(url=chapter_link(chapter.id), platform="sites", kind="single", out_dir=settings.out_dir,
                    proxy=settings.proxy_for("sites"), options=TaskOptions(images=True), folder_hint=HINT)


def enqueue(store: ComicStore, scheduler, settings, comic: str, chapters: list[Chapter]) -> tuple[int, int, int]:
    """(added, already queued or complete, refused)."""
    added = known = refused = 0
    for c in chapters:
        if c.external_url or c.pages <= 0:
            refused += 1
            continue
        if state(store, c.id).state == "ready":
            known += 1
            continue
        spec = spec_for(c, settings)
        # recorded first: a task that ends at once must find its record
        if not store.add_download(Download(c.id, comic, c.title, c.pages, spec.out_dir)):
            refused += 1
            continue
        if scheduler.try_add(spec) is None:
            known += 1
        else:
            added += 1
    return added, known, refused
