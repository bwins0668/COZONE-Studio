"""Comics on this machine: folders of pictures, CBZ and ZIP (v0.93).  Read only: nothing is written, moved or unpacked."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import threading
import zipfile
import zlib

from .comic_models import (Cancel, Chapter, ChapterPage, ComicDetail, ComicError, ComicItem, ComicPage, MAX_IMAGE_BYTES,
                           MAX_PAGES, PageRef, image_kind, natural_key, stop_if)

PICTURES = frozenset({".jpg", ".jpeg", ".jfif", ".png", ".webp", ".gif", ".avif", ".bmp"})
BOOKS = frozenset({".cbz", ".zip"})
MAX_DIRECTORY_BYTES = 16 << 20
MAX_CHAPTERS = 2000


def _bad_member(info: zipfile.ZipInfo) -> bool:
    name = info.filename.replace("\\", "/")
    return (name.startswith("/") or ":" in name or ".." in name.split("/") or "\x00" in name
            or stat.S_ISLNK(info.external_attr >> 16))


def _preflight(path: Path) -> None:
    """Read the end record first: ZipFile() would load a directory of any size."""
    size = path.stat().st_size
    with open(path, "rb") as f:
        f.seek(max(0, size - 65557))
        tail = f.read(65557)
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        raise ComicError("压缩包已损坏", "unsupported")
    count = int.from_bytes(tail[at + 10:at + 12], "little")
    length = int.from_bytes(tail[at + 12:at + 16], "little")
    if count == 0xFFFF or length == 0xFFFFFFFF or count > MAX_PAGES or length > MAX_DIRECTORY_BYTES:
        raise ComicError("压缩包内的文件太多", "too_large")


def _open(path: Path) -> zipfile.ZipFile:
    try:
        _preflight(path)
        z = zipfile.ZipFile(path)
    except OSError as e:
        raise ComicError("文件打不开，可能被移动或占用", "missing") from e
    except (zipfile.BadZipFile, ValueError, NotImplementedError) as e:
        raise ComicError("压缩包已损坏", "unsupported") from e
    infos = z.infolist()
    problem = ""
    if len(infos) > MAX_PAGES:
        problem = "压缩包内的文件太多"
    elif any(_bad_member(i) for i in infos):
        problem = "压缩包内含不安全的路径，未打开"
    elif any(i.flag_bits & 1 for i in infos):
        problem = "压缩包有密码，不支持"
    if problem:
        z.close()
        raise ComicError(problem, "unsafe")
    return z


def _is_picture(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    return os.path.splitext(parts[-1])[1].lower() in PICTURES and not any(p.startswith((".", "__MACOSX")) for p in parts)


def _entries(folder: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(folder) as it:
            found = []
            for e in it:
                if e.name.startswith(".") or e.is_symlink() or e.is_junction():
                    continue
                found.append(e)
                if len(found) > MAX_PAGES * 2:
                    raise ComicError("文件夹里的文件太多", "too_large")
    except OSError as e:
        raise ComicError("文件夹打不开，可能被移动了", "missing") from e
    return sorted(found, key=lambda e: natural_key(e.name))


def page_names(path: Path) -> list[str]:
    if path.is_dir():
        names = [e.name for e in _entries(path) if e.is_file(follow_symlinks=False) and _is_picture(e.name)]
    else:
        with _open(path) as z:
            names = sorted((i.filename for i in z.infolist() if not i.is_dir() and _is_picture(i.filename)), key=natural_key)
    if len(names) > MAX_PAGES:
        raise ComicError("页数太多", "too_large")
    return names


class LocalSource:
    key = "local"
    title = "本机"
    online = False

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listed: dict[str, list[str]] = {}

    @staticmethod
    def item(path: str) -> ComicItem:
        p = Path(path)
        return ComicItem("local", str(p), p.stem if p.suffix.lower() in BOOKS else (p.name or str(p)), cover=str(p))

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        return ComicPage()

    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail:
        if not os.path.exists(comic_id):
            raise ComicError("找不到这部漫画，可能被移动了", "missing")
        return ComicDetail(self.item(comic_id), description=comic_id)

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        root = Path(comic_id)
        if not root.is_dir():
            n = len(page_names(root))
            return ChapterPage([Chapter(str(root), self.item(comic_id).title, pages=n)], total=1)
        out: list[Chapter] = []
        own = page_names(root)
        if own:
            out.append(Chapter(str(root), root.name, pages=len(own)))
        for e in _entries(root):
            stop_if(cancel)
            p = Path(e.path)
            if e.is_dir(follow_symlinks=False):
                n = len(page_names(p))
                if n:
                    out.append(Chapter(str(p), e.name, pages=n))
            elif p.suffix.lower() in BOOKS:
                out.append(Chapter(str(p), p.stem))       # (counted when opened: a shelf may hold hundreds of books)
            if len(out) > MAX_CHAPTERS:
                raise ComicError("章节太多，请选择更小的文件夹", "too_large")
        return ChapterPage(out, total=len(out))

    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]:
        names = page_names(Path(chapter_id))
        if not names:
            raise ComicError("这里没有可以看的图片", "missing")
        with self._lock:
            self._listed = {chapter_id: names}
        return [PageRef(chapter_id, i, n) for i, n in enumerate(names)]

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        stop_if(cancel)
        path = Path(page.chapter_id)
        with self._lock:
            names = self._listed.get(page.chapter_id)
        if page.name not in (names if names is not None else page_names(path)):
            raise ComicError("找不到这一页", "missing")
        try:
            if path.is_dir():
                target = path / page.name
                if target.is_symlink():
                    raise ComicError("找不到这一页", "missing")
                with open(target, "rb") as f:
                    data = f.read(MAX_IMAGE_BYTES + 1)
            else:
                with _open(path) as z, z.open(page.name) as f:
                    data = f.read(MAX_IMAGE_BYTES + 1)
        except (OSError, KeyError) as e:
            raise ComicError("这页读不出来，文件可能被移动了", "missing") from e
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError, ValueError) as e:
            if isinstance(e, ComicError):
                raise
            raise ComicError("这页已损坏", "unsupported") from e
        if len(data) > MAX_IMAGE_BYTES:
            raise ComicError("这页太大，无法显示", "too_large")
        if not image_kind(data):
            raise ComicError("这页的格式不支持", "unsupported")
        return data

    def cover(self, comic_id: str, cancel: Cancel) -> bytes:
        """The first page of the first chapter."""
        path = Path(comic_id)
        names = page_names(path) if path.exists() else []
        if not names and path.is_dir():
            for c in self.chapters(comic_id, 1, cancel).chapters[:1]:
                path, names = Path(c.id), page_names(Path(c.id))
        if not names:
            raise ComicError("没有封面", "missing")
        return LocalSource().read(PageRef(str(path), 0, names[0]), cancel)
