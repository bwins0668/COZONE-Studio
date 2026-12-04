"""core.library without any GUI: path-layout parsing, caption parsing, scan / search / stats / remove_missing,
idempotent adds, the caption-retry of the background indexer, thread safety.  Parametrised over FTS5
(trigram) and the plain LIKE fallback so both query paths are exercised.

Fake download tree (built under ``og_tmp``):
    dl/instagram/nasa/20240101_ABC123_1.jpg + _2.mp4 + 20240101_ABC123.txt   (caption: 火箭发射 / Artemis)
    dl/instagram/nasa/20240315_DEF456_1.jpg + 20240315_DEF456.txt            (caption: 月球 / Moon)
    dl/x/elonmusk/20240215_999_1.jpg + 20240215_999.txt                     (caption: 星舰 Starship)
    dl/weibo/某人/20231111_555_1.jpg                                          (no caption)
    dl/bilibili/up主/20230505_BV1xx_标题.jpg + 20230505_BV1xx_标题.txt        (per-file caption stem)
    junk: .part / .part.json / .og_done.txt / a file directly in the platform folder
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from cozone.core import library as L
from cozone.core.library import AsyncIndexer, Library, derive_meta, library_file, parse_caption, parse_stem
from cozone.engines.base import write_caption


def build_tree(root: Path) -> Path:
    dl = root / "dl"
    ig = dl / "instagram" / "nasa"
    ig.mkdir(parents=True)
    (ig / "20240101_ABC123_1.jpg").write_bytes(b"j" * 1000)
    (ig / "20240101_ABC123_2.mp4").write_bytes(b"m" * 5000)
    write_caption(ig, "20240101_ABC123", platform="Instagram", author="@nasa", date="20240101",
                  url="https://www.instagram.com/p/ABC123/", text="火箭发射成功 Artemis launch")
    (ig / "20240315_DEF456_1.jpg").write_bytes(b"j" * 300)
    write_caption(ig, "20240315_DEF456", platform="Instagram", author="@nasa", date="20240315",
                  url="https://www.instagram.com/p/DEF456/", title="月球照片", text="Moon photo of the day")
    x = dl / "x" / "elonmusk"
    x.mkdir(parents=True)
    (x / "20240215_999_1.jpg").write_bytes(b"x" * 200)
    write_caption(x, "20240215_999", platform="x", author="@elonmusk", date="20240215",
                  url="https://x.com/elonmusk/status/999", text="星舰 Starship flight 3")
    wb = dl / "weibo" / "某人"
    wb.mkdir(parents=True)
    (wb / "20231111_555_1.jpg").write_bytes(b"w" * 10)
    bl = dl / "bilibili" / "up主"
    bl.mkdir(parents=True)
    (bl / "20230505_BV1xx_标题.jpg").write_bytes(b"b" * 50)
    write_caption(bl, "20230505_BV1xx_标题", platform="bilibili", author="up主", date="20230505",
                  url="https://www.bilibili.com/video/BV1xx", title="标题", text="")
    # junk that must never be indexed
    (ig / "20240101_ABC123_3.mp4.part").write_bytes(b"p")
    (ig / "20240101_ABC123_3.mp4.part.json").write_text("{}")
    (bl / "20230505_BV1xx_标题.fv.m4v").write_bytes(b"v" * 40)        # DASH halves mid-merge
    (bl / "20230505_BV1xx_标题.fa.m4a").write_bytes(b"a" * 40)
    (bl / ".og_done.txt").write_text("done")
    (dl / "instagram" / "stray.jpg").write_bytes(b"s")          # not inside an author folder
    (ig / "empty.jpg").write_bytes(b"")                           # zero bytes: not a finished download
    return dl


@pytest.fixture(params=["fts", "like"])
def lib(request, og_tmp):
    use_fts = request.param == "fts"
    lb = Library(og_tmp / f"lib_{request.param}.db", fts=None if use_fts else False)
    if use_fts and not lb.fts:
        pytest.skip("this SQLite has no FTS5 trigram support")
    assert lb.fts is use_fts
    yield lb
    lb.close()


# ====================================================================== pure helpers
def test_parse_stem_and_meta(og_tmp):
    assert parse_stem("20240101_ABC123_2") == ("20240101", "ABC123")
    assert parse_stem("20240101_ABC123") == ("20240101", "ABC123")
    assert parse_stem("20231111_555_rt_1") == ("20231111", "555")
    assert parse_stem("20230505_BV1xx_标题") == ("20230505", "BV1xx")
    assert parse_stem("noDate_1") == ("", "noDate")
    assert parse_stem("20240101") == ("20240101", "20240101")
    p = og_tmp / "dl" / "instagram" / "nasa" / "20240101_ABC123_1.jpg"
    m = derive_meta(p, og_tmp / "dl")
    assert (m["platform"], m["author"], m["work_id"], m["date"]) == ("instagram", "nasa", "ABC123", "20240101")
    assert m["folder"] == str(p.parent)
    m2 = derive_meta(p)                       # without a root: grandparent = platform
    assert (m2["platform"], m2["author"]) == ("instagram", "nasa")
    assert L.kind_of("a.JPG") == "image" and L.kind_of("a.mp4") == "video" and L.kind_of("a.m4a") == "audio"
    assert L.is_indexable("20240101_x_1.jpg") and not L.is_indexable("x.mp4.part")
    assert not L.is_indexable(".og_done.txt") and not L.is_indexable("20240101_x.txt")
    # DASH halves written by engines/common.download_dash while merging are temp files, not media
    assert not L.is_indexable("20240101_BV1xx_1.fv.m4v") and not L.is_indexable("20240101_BV1xx_1.fa.m4a")
    assert L.is_indexable("20240101_BV1xx_1.m4v") and L.is_indexable("20240101_x_1.m4a")


def test_parse_caption_matches_write_caption(og_tmp):
    write_caption(og_tmp, "c", platform="微博", author="某人", date="20231111", url="https://weibo.com/1/2",
                  title="标题行", text="正文第一行\n\n第二段", extra={"转发自": "@abc: 转发内容", "空": ""})
    c = parse_caption((og_tmp / "c.txt").read_text("utf-8"))
    assert c["platform"] == "微博" and c["author"] == "某人" and c["date"] == "20231111"
    assert c["url"] == "https://weibo.com/1/2" and c["title"] == "标题行"
    assert c["text"].startswith("正文第一行") and "第二段" in c["text"]
    assert "标题行" in c["caption"] and "转发内容" in c["caption"] and "空:" not in c["caption"]
    # a caption whose body contains "key: value"-looking lines keeps them in the body
    c2 = parse_caption("平台: x\n作者: a\n发布时间: 2024-02-15\n链接: u\n\nNote: this is body\nmore")
    assert c2["text"] == "Note: this is body\nmore" and c2["date"] == "20240215"


def test_library_file_goes_through_settings_app_dir(fresh_appdata):
    f = library_file()
    assert f.name == "library.db" and f.parent == fresh_appdata
    assert str(f).startswith(os.environ["APPDATA"])


# ====================================================================== scan / search
def test_scan_search_stats(lib, og_tmp):
    dl = build_tree(og_tmp)
    seen: list = []
    r = lib.scan(dl, progress_cb=lambda n, p: seen.append(n))
    # 7 checked (empty.jpg rejected); v0.12: nothing moved -> nothing found again elsewhere
    assert r == {"files": 7, "added": 6, "items": 5, "removed": 0, "reattached": 0, "kept": 0}, r
    assert seen and seen[-1] == 7
    st = lib.stats()
    assert (st["items"], st["files"], st["images"], st["videos"]) == (5, 6, 5, 1)
    assert st["size"] == 1000 + 5000 + 300 + 200 + 10 + 50
    assert st["platforms"] == {"instagram": 2, "bilibili": 1, "weibo": 1, "x": 1}
    assert lib.platforms() == ["bilibili", "instagram", "weibo", "x"]
    assert lib.authors() == ["nasa", "elonmusk", "up主", "某人"]         # most posts first, then by name
    assert lib.authors("x") == ["elonmusk"] and lib.authors("none") == []

    ids = lambda rows: [r["work_id"] for r in rows]  # noqa: E731
    # newest first, no filter
    assert ids(lib.search()) == ["DEF456", "999", "ABC123", "555", "BV1xx"]
    # caption words: Chinese substring, English word, title-only word
    assert ids(lib.search("火箭")) == ["ABC123"]
    assert ids(lib.search("Artemis")) == ["ABC123"]
    assert ids(lib.search("月球")) == ["DEF456"]
    assert ids(lib.search("starship")) == ["999"]            # case-insensitive
    # several terms = AND
    assert ids(lib.search("火箭 launch")) == ["ABC123"] and lib.search("火箭 Moon") == []
    # author / work id / url, short terms (LIKE path even with FTS on)
    assert ids(lib.search("nasa")) == ["DEF456", "ABC123"]
    assert ids(lib.search("BV1xx")) == ["BV1xx"] and ids(lib.search("BV")) == ["BV1xx"]
    assert ids(lib.search("x.com/elonmusk")) == ["999"]
    assert lib.search("zzz-nothing") == []
    assert lib.search('"quoted"') == []                      # quotes / LIKE wildcards never break the query
    assert ids(lib.search("%")) == [] and ids(lib.search("_")) == []
    # structured filters
    assert ids(lib.search(platform="instagram")) == ["DEF456", "ABC123"]
    assert ids(lib.search(author="某人")) == ["555"]
    assert ids(lib.search(date_from="20240101", date_to="20240229")) == ["999", "ABC123"]
    assert ids(lib.search(date_from="2024-03-01")) == ["DEF456"]
    assert ids(lib.search(date_to="20231231")) == ["555", "BV1xx"]
    assert ids(lib.search(kind="video")) == ["ABC123"]
    rows = lib.search(kind="image", platform="instagram")
    assert ids(rows) == ["DEF456", "ABC123"] and [r["n_files"] for r in rows] == [1, 1]
    full = lib.search(platform="instagram", text="火箭")
    assert len(full) == 1 and full[0]["n_files"] == 2 and full[0]["size"] == 6000
    assert full[0]["first_file"].endswith("20240101_ABC123_1.jpg") and set(full[0]["kinds"].split(",")) == {"image", "video"}
    # first_image: the thumbnail source for the grid view (an image when the post has one, else None)
    assert full[0]["first_image"] == full[0]["first_file"]
    vid_only = lib.search(kind="video")
    assert len(vid_only) == 1 and vid_only[0]["first_file"].endswith("_2.mp4") and vid_only[0]["first_image"] is None
    assert vid_only[0]["kinds"] == "video"
    assert full[0]["url"] == "https://www.instagram.com/p/ABC123/" and full[0]["folder"] == str(dl / "instagram" / "nasa")
    # count / limit / offset / keyset paging (after = (date, id) of the last row shown)
    assert lib.count() == 5 and lib.count(platform="instagram") == 2 and lib.count("火箭 Moon") == 0
    assert lib.count(kind="video") == 1 and lib.count(kind="image", platform="instagram") == 2
    p1 = lib.search(limit=2)
    assert ids(p1) == ["DEF456", "999"] and ids(lib.search(limit=2, offset=2)) == ["ABC123", "555"]
    p2 = lib.search(limit=2, after=(p1[-1]["date"], p1[-1]["id"]))
    assert p2 == lib.search(limit=2, offset=2)
    p3 = lib.search(limit=2, after=(p2[-1]["date"], p2[-1]["id"]))
    assert ids(p3) == ["BV1xx"] and lib.search(limit=2, after=(p3[-1]["date"], p3[-1]["id"])) == []
    assert ids(lib.search(platform="instagram", limit=1, after=(p1[0]["date"], p1[0]["id"]))) == ["ABC123"]
    files = lib.files_of(full[0]["id"])
    assert [os.path.basename(f["path"]) for f in files] == ["20240101_ABC123_1.jpg", "20240101_ABC123_2.mp4"]
    assert [f["kind"] for f in files] == ["image", "video"]
    # bounded author list + exact-name probe (the dialog's combo shows the top N only)
    assert lib.authors(limit=2) == ["nasa", "elonmusk"] and lib.authors("instagram", limit=5) == ["nasa"]
    assert lib.has_author("某人") and lib.has_author("nasa", "instagram") and not lib.has_author("nasa", "x")
    assert not lib.has_author("") and not lib.has_author("nobody")


def test_usage_and_total_bytes(lib, og_tmp):
    """Storage usage for the maintenance dialog: ``usage(group_by=, platform=, limit=)`` + ``total_bytes()``."""
    dl = build_tree(og_tmp)
    lib.scan(dl)
    total = 1000 + 5000 + 300 + 200 + 10 + 50
    assert lib.total_bytes() == total == lib.stats()["size"]
    by_plat = lib.usage()
    assert [r["name"] for r in by_plat] == ["instagram", "x", "bilibili", "weibo"]          # bytes desc
    assert by_plat[0] == {"name": "instagram", "files": 3, "bytes": 6300, "posts": 2, "last": "20240315"}
    assert by_plat[3] == {"name": "weibo", "files": 1, "bytes": 10, "posts": 1, "last": "20231111"}
    assert set(by_plat[0]) == {"name", "files", "bytes", "posts", "last"}
    assert sum(r["bytes"] for r in by_plat) == total and sum(r["posts"] for r in by_plat) == 5
    by_author = lib.usage(group_by="author")
    assert [r["name"] for r in by_author] == ["nasa", "elonmusk", "up主", "某人"]
    assert lib.usage(group_by="author", platform="instagram") == [by_author[0]]
    assert lib.usage("author", platform="nope") == [] and lib.usage("author", limit=1) == by_author[:1]
    by_kind = lib.usage(group_by="kind")
    assert by_kind == [{"name": "video", "files": 1, "bytes": 5000, "posts": 1, "last": "20240101"},
                       {"name": "image", "files": 5, "bytes": 1560, "posts": 5, "last": "20240315"}]
    assert lib.usage("kind", platform="x") == [{"name": "image", "files": 1, "bytes": 200, "posts": 1, "last": "20240215"}]
    assert lib.usage(group_by="platform", platform="x") == by_plat, "platform= does not narrow platform rows"
    with pytest.raises(ValueError):
        lib.usage("folder")
    # ``files.size`` is NOT NULL DEFAULT 0 since v0.5 (no migration needed); a size of 0 just counts as 0 bytes
    c = lib._conn()
    with c:
        c.execute("UPDATE files SET size=0 WHERE path LIKE '%20231111_555_1.jpg'")
    lib.revision += 1
    assert [r for r in lib.usage() if r["name"] == "weibo"][0]["bytes"] == 0
    assert lib.total_bytes() == total - 10
    # summaries are cached per revision: a write (add_file bumps revision) refreshes them
    q = dl / "x" / "elonmusk" / "20240216_1000_1.jpg"
    q.write_bytes(b"q" * 77)
    lib.add_file(q, root=dl)
    assert lib.total_bytes() == total - 10 + 77 and lib.stats()["files"] == 7
    assert [r for r in lib.usage() if r["name"] == "x"][0] == {"name": "x", "files": 2, "bytes": 277, "posts": 2,
                                                                 "last": "20240216"}
    assert lib.authors(limit=2) == ["elonmusk", "nasa"] and lib.authors("x") == ["elonmusk"]   # 2 posts each: by name
    # a scan() that only commits in batches still invalidates the caches
    (dl / "x" / "elonmusk" / "20240217_1001_1.jpg").write_bytes(b"z" * 5)
    lib.scan(dl)
    assert lib.stats()["files"] == 8 and lib.total_bytes() == total + 77 + 5     # the rescan restores the 10 bytes


def test_scan_is_idempotent_and_add_file_refreshes(lib, og_tmp):
    dl = build_tree(og_tmp)
    lib.scan(dl)
    rev = lib.revision
    r2 = lib.scan(dl)
    assert r2 == {"files": 7, "added": 0, "items": 0, "removed": 0, "reattached": 0, "kept": 0}
    assert lib.stats()["items"] == 5 and lib.stats()["files"] == 6
    p = dl / "instagram" / "nasa" / "20240101_ABC123_1.jpg"
    a = lib.add_file(p, root=dl)
    b = lib.add_file(str(p), root=dl)
    assert a["item_id"] == b["item_id"] and a["file_id"] == b["file_id"]
    assert a["new_item"] is False and a["new_file"] is False and a["caption"] is True
    assert lib.revision > rev
    # the size change of a re-downloaded file is picked up
    p.write_bytes(b"j" * 1500)
    lib.add_file(p, root=dl)
    assert lib.search("ABC123")[0]["size"] == 1500 + 5000
    # junk / missing files are refused
    assert lib.add_file(dl / "instagram" / "nasa" / "20240101_ABC123_3.mp4.part") is None
    assert lib.add_file(dl / "instagram" / "nasa" / "nope.jpg") is None
    assert lib.add_file(dl / "bilibili" / "up主" / ".og_done.txt") is None
    assert lib.add_file(dl / "instagram" / "nasa" / "empty.jpg") is None
    # meta overrides
    q = dl / "x" / "elonmusk" / "20240216_1000_1.jpg"
    q.write_bytes(b"q")
    r = lib.add_file(q, meta={"caption": "手动文案", "url": "https://x.com/e/status/1000"}, root=dl)
    assert r["new_item"] and r["caption"] is False
    row = lib.search("手动文案")[0]
    assert row["work_id"] == "1000" and row["url"] == "https://x.com/e/status/1000" and row["date"] == "20240216"


def test_caption_txt_attaches_later(lib, og_tmp):
    dl = og_tmp / "dl"
    folder = dl / "threads" / "zuck"
    folder.mkdir(parents=True)
    media = folder / "20240501_T1_1.jpg"
    media.write_bytes(b"t" * 20)
    r = lib.add_file(media, root=dl)
    assert r["new_item"] and r["caption"] is False
    assert lib.search("T1")[0]["caption"] == "" and lib.search("Threads 文案") == []
    # the sidecar for an unknown post is ignored, the one for the indexed post is attached
    write_caption(folder, "20240501_OTHER", platform="Threads", author="@zuck", date="20240501",
                  url="https://www.threads.com/@zuck/post/OTHER", text="unrelated")
    assert lib.add_file(folder / "20240501_OTHER.txt", root=dl) is None
    write_caption(folder, "20240501_T1", platform="Threads", author="@zuck", date="20240501",
                  url="https://www.threads.com/@zuck/post/T1", text="Threads 文案 here")
    r2 = lib.add_file(folder / "20240501_T1.txt", root=dl)
    assert r2 and r2["item_id"] == r["item_id"] and r2["caption"] is True
    row = lib.search("Threads 文案")[0]
    assert row["work_id"] == "T1" and row["url"].endswith("/post/T1")
    assert lib.stats()["items"] == 1 and lib.stats()["files"] == 1
    # re-adding the media file now also finds the caption
    assert lib.add_file(media, root=dl)["caption"] is True


def test_remove_missing(lib, og_tmp):
    dl = build_tree(og_tmp)
    lib.scan(dl)
    (dl / "weibo" / "某人" / "20231111_555_1.jpg").unlink()               # whole post gone
    (dl / "instagram" / "nasa" / "20240101_ABC123_2.mp4").unlink()        # one of two files gone
    assert lib.remove_missing() == 3                                       # 2 files + 1 item
    st = lib.stats()
    assert st["items"] == 4 and st["files"] == 4 and st["videos"] == 0
    assert lib.search(author="某人") == [] and lib.search("火箭")[0]["n_files"] == 1
    assert lib.remove_missing() == 0
    # a rescan after deletions reports the removals too
    (dl / "x" / "elonmusk" / "20240215_999_1.jpg").unlink()
    assert lib.scan(dl)["removed"] == 2 and lib.stats()["items"] == 3


def test_async_indexer_retries_for_late_caption(og_tmp):
    lib = Library(og_tmp / "async.db")
    dl = og_tmp / "dl"
    folder = dl / "instagram" / "nasa"
    folder.mkdir(parents=True)
    media = folder / "20240101_ABC123_1.jpg"
    media.write_bytes(b"j" * 10)
    ix = AsyncIndexer(lib, root=lambda: str(dl), retry_after=0.4)
    try:
        ix.push(str(media))
        ix.push(str(folder / "20240101_ABC123_9.mp4.part"))       # ignored, no error
        ix.push(str(folder / "does_not_exist.jpg"))                # ignored, no error
        t0 = time.time()
        while time.time() - t0 < 5 and lib.stats()["items"] == 0:
            time.sleep(0.05)
        assert lib.stats()["items"] == 1 and lib.search("ABC123")[0]["caption"] == ""
        # the worker writes the caption a moment later; the one retry picks it up
        write_caption(folder, "20240101_ABC123", platform="Instagram", author="@nasa", date="20240101",
                      url="https://www.instagram.com/p/ABC123/", text="迟到的文案")
        t0 = time.time()
        while time.time() - t0 < 5 and not lib.search("迟到的文案"):
            time.sleep(0.05)
        assert lib.search("迟到的文案")[0]["work_id"] == "ABC123"
        assert ix.errors == 0 and ix.processed >= 2
    finally:
        ix.stop()
        lib.close()


def test_threads_share_one_library(og_tmp):
    lib = Library(og_tmp / "threads.db")
    dl = og_tmp / "dl"
    folder = dl / "x" / "many"
    folder.mkdir(parents=True)
    errors: list = []

    def worker(k: int):
        try:
            for i in range(25):
                p = folder / f"20240{k + 1:03d}_{k}{i:02d}_1.jpg"
                p.write_bytes(b"x")
                lib.add_file(p, root=dl)
                lib.search("many", limit=5)           # readers interleaved with writers
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not errors, errors
    assert lib.stats() ["items"] == 100 and lib.stats()["files"] == 100
    lib.close()


def test_opening_existing_db_without_fts_still_searches(og_tmp):
    """A database built with FTS is readable when FTS is switched off (LIKE path) and vice versa."""
    dl = build_tree(og_tmp)
    a = Library(og_tmp / "mixed.db")
    a.scan(dl)
    a.close()
    b = Library(og_tmp / "mixed.db", fts=False)
    assert b.fts is False and [r["work_id"] for r in b.search("火箭")] == ["ABC123"]
    b.close()
    c = Library(og_tmp / "mixed.db")
    assert [r["work_id"] for r in c.search("火箭")] == ["ABC123"] and c.stats()["items"] == 5
    c.close()


# ====================================================================== audit2 (docs/audit2/core.md) regressions
def _v06_database(path: Path, folder: Path) -> None:
    """A v0.5 / v0.6 library: same tables, only the two old indexes, user_version 0, stale temp-file rows."""
    import sqlite3

    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE items(id INTEGER PRIMARY KEY, platform TEXT NOT NULL, author TEXT NOT NULL DEFAULT '',
      work_id TEXT NOT NULL DEFAULT '', date TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
      caption TEXT NOT NULL DEFAULT '', folder TEXT NOT NULL, added_at REAL NOT NULL, UNIQUE(platform, work_id, folder));
    CREATE TABLE files(id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
      path TEXT NOT NULL UNIQUE, size INTEGER NOT NULL DEFAULT 0, ext TEXT NOT NULL DEFAULT '',
      kind TEXT NOT NULL DEFAULT 'other', mtime REAL NOT NULL DEFAULT 0);
    CREATE INDEX idx_files_item ON files(item_id);
    CREATE INDEX idx_items_date ON items(date DESC, id DESC);
    """)
    f = str(folder)
    for i, (wid, day) in enumerate((("W0", "20240101"), ("W1", "20240102"), ("W2", "20240103")), start=1):
        c.execute("INSERT INTO items(id, platform, author, work_id, date, folder, added_at) VALUES (?,'threads','nasa',?,?,?,1)",
                  (i, wid, day, f))
    rows = [(1, "20240101_W0_1.fv.m4v", 5), (1, "20240101_W0_1.fa.m4a", 4), (1, "20240101_W0_1.mp4", 100),
            (2, "20240102_W1_1.mp4.part", 7), (2, "20240102_W1_1.mp4.ytdl", 1), (2, "20240102_W1_1.mp4.part-Frag3", 2),
            (3, "20240103_W2_1.jpg", 50), (3, "20240103_W2_2.temp", 9), (3, "20240103_W2_my_part.mp4", 60)]
    for item, name, size in rows:                                        # item 2 holds temp rows only
        c.execute("INSERT INTO files(item_id, path, size, kind) VALUES (?,?,?,'video')", (item, str(folder / name), size))
    c.commit()
    c.close()


def test_l1_opening_an_old_library_drops_indexed_temp_file_rows(og_tmp):
    """L1: v0.6 indexed the DASH halves; after the upgrade the rows stayed (the files were long deleted)
    until a manual 重新扫描.  Opening the database once must clean them up."""
    import sqlite3

    folder = og_tmp / "dl" / "threads" / "nasa"
    folder.mkdir(parents=True)
    db = og_tmp / "v06.db"
    _v06_database(db, folder)
    lib = Library(db)
    assert lib.revision >= 1, "the migration counts as a write (summary caches are invalidated)"
    paths = sorted(os.path.basename(r["path"]) for r in lib._conn().execute("SELECT path FROM files"))
    assert paths == ["20240101_W0_1.mp4", "20240103_W2_1.jpg", "20240103_W2_my_part.mp4"]
    assert lib.count_files() == 3 and lib.stats() == {"items": 2, "files": 3, "size": 210, "images": 0, "videos": 3,
                                                    "audios": 0, "subtitles": 0, "documents": 0, "other": 0,
                                                    "platforms": {"threads": 2}}
    assert [r["work_id"] for r in lib.search()] == ["W2", "W0"], "the item left with temp rows only is gone"
    assert lib.total_bytes() == 210 and lib.usage("platform")[0]["files"] == 3
    assert int(lib._conn().execute("PRAGMA user_version").fetchone()[0]) == L.SCHEMA_VERSION
    lib.close()
    # a second open is a no-op (no migration, no revision bump); a brand-new library starts at the current version
    lib2 = Library(db)
    assert lib2.revision == 0 and lib2.count_files() == 3
    lib2.close()
    fresh = Library(og_tmp / "fresh.db")
    assert int(fresh._conn().execute("PRAGMA user_version").fetchone()[0]) == L.SCHEMA_VERSION and fresh.revision == 0
    fresh.close()
    # the same database opened without FTS migrates as well
    db2 = og_tmp / "v06_like.db"
    _v06_database(db2, folder)
    lib3 = Library(db2, fts=False)
    assert lib3.count_files() == 3 and lib3.fts is False
    lib3.close()
    c = sqlite3.connect(db2)
    assert c.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2
    c.close()


def test_is_indexable_uses_the_shared_temp_suffix_table():
    from cozone.core import cleanup as C

    for name in ("a.mp4.part", "a.mp4.part.json", "a.fv.m4v", "a.fa.m4a", "a.mp4.temp", "a.txt.tmp", "a.mp4.ytdl",
                 "a.mp4.part-Frag3", "a.mp4.part-Frag3.part", ".og_incomplete", "x.json", "cap.txt", "noext"):
        assert not L.is_indexable(name), name
    for name in ("a.mp4", "a.m4v", "a.m4a", "frag.mp4", "a.part.mp4", "temp.mp4", "photo.jpg"):
        assert L.is_indexable(name), name
    assert set(C.PART_SUFFIXES) <= set(L._SKIP_SUFFIXES)


# ====================================================================== v0.11: orders, 最近下载 / 来自订阅, duplicates
def _set_added(lb: Library, work_id: str, t: float) -> None:
    with lb._wlock:
        c = lb._conn()
        c.execute("UPDATE items SET added_at=? WHERE work_id=?", (t, work_id))
        c.commit()
        lb.revision += 1


def _walk_pages(lb: Library, sort, size: int = 2, **q) -> list[dict]:
    """Every row of a query, page by page with the keyset of ``sort`` (``page_after``)."""
    out, after = [], None
    for _ in range(50):
        page = lb.search(limit=size, sort=sort, after=after, **q)
        if not page:
            return out
        out += page
        after = L.page_after(page[-1], sort)
    raise AssertionError("paging never ended")


def test_sort_orders_page_with_their_own_keysets(lib, og_tmp):
    lib.scan(build_tree(og_tmp))
    ids = lambda rows: [r["work_id"] for r in rows]  # noqa: E731
    for k, w in enumerate(["555", "DEF456", "BV1xx", "ABC123", "999"]):       # 999 is the newest download
        _set_added(lib, w, 1_700_000_000 + k * 100)
    by_date = ["DEF456", "999", "ABC123", "555", "BV1xx"]
    expect = {
        None: by_date, "date": by_date,
        "added": ["999", "ABC123", "BV1xx", "DEF456", "555"],
        "size": ["ABC123", "DEF456", "999", "BV1xx", "555"],                  # 6000 / 300 / 200 / 50 / 10 bytes
        "author": ["999", "DEF456", "ABC123", "BV1xx", "555"],                # A-Z, newest first
    }
    for sort, want in expect.items():
        assert ids(lib.search(sort=sort)) == want, sort
        assert ids(_walk_pages(lib, sort)) == want, f"keyset paging of {sort}"
        assert ids(_walk_pages(lib, sort, size=1)) == want
        for off in range(0, 5, 2):                                          # same pages as OFFSET
            page = lib.search(limit=2, offset=off, sort=sort)
            if off:
                prev = lib.search(limit=1, offset=off - 1, sort=sort)[0]
                assert lib.search(limit=2, sort=sort, after=L.page_after(prev, sort)) == page
    assert ids(lib.search(sort="bogus")) == by_date and lib.count(sort="size") == 5
    # 大小 counts the files shown: with 类型=图片 the video of ABC123 does not weigh in
    rows = lib.search(sort="size", kind="image")
    assert [r["size"] for r in rows] == [1000, 300, 200, 50, 10] and ids(rows)[0] == "ABC123"
    assert ids(lib.search(sort="size", kind="video")) == ["ABC123"]
    assert ids(_walk_pages(lib, "size", kind="image", size=2)) == ids(rows)
    # filters still apply
    assert ids(lib.search(sort="added", platform="instagram")) == ["ABC123", "DEF456"]
    assert ids(lib.search(sort="author", text="nasa")) == ["DEF456", "ABC123"]
    assert L.page_after({"id": 3, "date": "20240101"}, None) == ("20240101", 3)
    assert L.page_after({"id": 3, "added_at": 5.5}, "added") == (5.5, 3)
    assert L.page_after({"id": 3, "size": 9}, "size") == (9, 3)
    assert L.page_after({"id": 3, "author": "a", "date": "d"}, "author") == ("a", "d", 3)


def test_recent_downloads_and_subscription_source_filters(lib, og_tmp):
    lib.scan(build_tree(og_tmp))
    ids = lambda rows: [r["work_id"] for r in rows]  # noqa: E731
    now = time.time()
    _set_added(lib, "555", now - 10 * 86400)
    _set_added(lib, "BV1xx", now - 3 * 86400)
    assert ids(lib.search(added_since=now - 86400)) == ["DEF456", "999", "ABC123"]
    assert lib.count(added_since=now - 5 * 86400) == 4 and lib.count(added_since=now + 60) == 0
    # 来自订阅: the posts a subscription's automatic update brought (new_src), seen or not
    r = {x["work_id"]: x["id"] for x in lib.search()}
    lib.mark_new([r["ABC123"], r["DEF456"]], src="instagram:profile:nasa")
    lib.mark_new([r["999"]], src="x:profile:elonmusk")
    lib.mark_seen([r["DEF456"]])
    assert ids(lib.search(src="instagram:profile:nasa")) == ["DEF456", "ABC123"], "a seen post still came from it"
    assert ids(lib.search(src="instagram:profile:nasa", new=True)) == ["ABC123"]
    assert lib.count(src="x:profile:elonmusk") == 1 and lib.search(src="nope") == [] and lib.count(src="nope") == 0
    src = [(s["src"], s["posts"], s["new"], s["author"], s["platform"]) for s in lib.subscription_sources()]
    assert src == [("instagram:profile:nasa", 2, 1, "nasa", "instagram"), ("x:profile:elonmusk", 1, 1, "elonmusk", "x")]
    p = lib.search(src="instagram:profile:nasa", sort="size", limit=1)
    assert ids(p) == ["ABC123"]
    assert ids(lib.search(src="instagram:profile:nasa", sort="size", limit=1,
                          after=L.page_after(p[0], "size"))) == ["DEF456"]
    names = {x[0] for x in lib._conn().execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_items_added", "idx_items_src"} <= names
    plan = " ".join(str(x[-1]) for x in lib._conn().execute(
        "EXPLAIN QUERY PLAN SELECT id FROM items i WHERE i.new_src = 'a' ORDER BY i.date DESC, i.id DESC LIMIT 5"))
    assert "idx_items_src" in plan, plan
    # a database the v0.9 migration could not alter: the filter finds nothing, no source list
    lib.has_new = False
    assert lib.search(src="instagram:profile:nasa") == [] and lib.subscription_sources() == []


def test_duplicate_groups_find_the_same_work_in_several_folders(lib, og_tmp):
    dl = build_tree(og_tmp)
    ig = dl / "instagram"
    renamed = ig / "nasa_new"                       # the author renamed: two old posts again + one of its own
    renamed.mkdir()
    (renamed / "20240101_ABC123_1.jpg").write_bytes(b"j" * 1000)
    (renamed / "20240101_ABC123_2.mp4").write_bytes(b"m" * 5000)
    (renamed / "20240315_DEF456_1.jpg").write_bytes(b"j" * 300)
    (renamed / "20240501_NEW1_1.jpg").write_bytes(b"n" * 30)
    copy = ig / "nasa - 副本"                         # a manual copy of one file
    copy.mkdir()
    (copy / "20240101_ABC123_1.jpg").write_bytes(b"j" * 1000)
    (dl / "x" / "elonmusk" / "20240101_ABC123_1.jpg").write_bytes(b"x" * 5)   # same id, other platform: not one
    (ig / "nasa" / "cover.jpg").write_bytes(b"c")                              # no date: never a duplicate
    (renamed / "cover.jpg").write_bytes(b"c")
    lib.scan(dl)
    now = time.time()
    for folder, t in (("nasa", now - 3000), ("nasa - 副本", now - 2000), ("nasa_new", now - 1000)):
        with lib._wlock:
            lib._conn().execute("UPDATE items SET added_at=? WHERE folder=?", (t, str(ig / folder)))
            lib._conn().commit()
    groups = lib.duplicate_groups()
    keyed = {(g[0]["platform"], g[0]["work_id"]): g for g in groups}
    assert set(keyed) == {("instagram", "ABC123"), ("instagram", "DEF456")}
    abc = keyed[("instagram", "ABC123")]
    assert [os.path.basename(c["folder"]) for c in abc] == ["nasa_new", "nasa - 副本", "nasa"], "newest download first"
    assert [(c["n_files"], c["size"]) for c in abc] == [(2, 6000), (1, 1000), (2, 6000)]
    assert all(c["first_file"] and c["date"] == "20240101" for c in abc)
    assert [os.path.basename(c["folder"]) for c in keyed[("instagram", "DEF456")]] == ["nasa_new", "nasa"]
    assert len(lib.duplicate_groups(limit=1)) == 1
    assert {os.path.basename(f) for f in lib.folders()} >= {"nasa", "nasa_new", "nasa - 副本", "elonmusk"}


def test_duplicate_groups_never_join_different_posts(lib, og_tmp):
    """An Instagram / Threads shortcode with its own "_" is cut short by parse_stem, so different posts of
    different authors can share a work id: such copies are one work only when they share a file name; a work id
    under 3 characters or another date never groups (「把多余副本移到回收站」 must not take another post)."""
    dl = og_tmp / "dl"
    a, b, c = (dl / "instagram" / n for n in ("author_a", "author_b", "author_c"))
    th, th_old = dl / "threads" / "zuck", dl / "threads" / "zuck_old"
    for d in (a, b, c, th, th_old):
        d.mkdir(parents=True)
    (a / "20240101_C_abcdefghi_1.jpg").write_bytes(b"a" * 10)       # work id "C": two different posts
    (b / "20240305_C_zzzzzzzzz_1.jpg").write_bytes(b"b" * 10)
    (a / "20240707_Cxy_abcdefg_1.jpg").write_bytes(b"a" * 10)       # "Cxy" on the same day: still two posts ...
    (b / "20240707_Cxy_qqqqqqq_1.jpg").write_bytes(b"b" * 10)
    (c / "20240707_Cxy_abcdefg_1.jpg").write_bytes(b"a" * 10)       # ... and a real copy of a's
    (a / "20240808_ZZZ999_1.jpg").write_bytes(b"z")                 # the same id on another date: not one work
    (b / "20240809_ZZZ999_1.jpg").write_bytes(b"z")
    (th / "20240909_Dk_u9abc_1.jpg").write_bytes(b"t")              # a 2-character id never groups
    (th_old / "20240909_Dk_u9abc_1.jpg").write_bytes(b"t")
    lib.scan(dl)
    got = sorted([g[0]["platform"], g[0]["work_id"], *sorted(os.path.basename(x["folder"]) for x in g)]
                 for g in lib.duplicate_groups())
    assert got == [["instagram", "Cxy", "author_a", "author_c"]], got
    assert all("names" not in x and "paths" not in x for g in lib.duplicate_groups() for x in g)


def test_v013_user_data_queries_and_duplicate_file_names(lib, og_tmp):
    """v0.13: duplicate_groups(names=True) keeps each copy's file names (lower case; 「重复作品」 checks the copy in use
    has them all); user_data() lists the posts with a ★, a tag or 「新」 with their file names; quick_check() is
    "ok"."""
    dl = build_tree(og_tmp)
    renamed = dl / "instagram" / "nasa_new"
    renamed.mkdir()
    (renamed / "20240101_ABC123_1.jpg").write_bytes(b"j" * 1000)
    lib.scan(dl)
    g = lib.duplicate_groups(names=True)
    assert len(g) == 1 and {os.path.basename(c["folder"]): c["names"] for c in g[0]} == {
        "nasa_new": {"20240101_abc123_1.jpg"}, "nasa": {"20240101_abc123_1.jpg", "20240101_abc123_2.mp4"}}
    assert all("names" not in c for c in lib.duplicate_groups()[0])
    assert lib.quick_check() == "ok" and lib.user_data() == []
    ids = {r["work_id"]: r["id"] for r in lib.search() if "nasa_new" not in r["folder"]}
    lib.set_favorite([ids["ABC123"]], True)
    lib.add_tags([ids["999"]], "风景, 旅行")
    lib.mark_new([ids["555"]], src="weibo:profile:1")
    got = {d["work_id"]: d for d in lib.user_data()}
    assert set(got) == {"ABC123", "999", "555"}
    assert got["ABC123"]["favorite"] == 1
    assert got["ABC123"]["names"] == ["20240101_ABC123_1.jpg", "20240101_ABC123_2.mp4"]
    assert got["999"]["tags"] == ["旅行", "风景"]
    assert got["555"]["is_new"] == 1 and got["555"]["new_src"] == "weibo:profile:1"


def test_v013_sources_by_folder_is_sources_in_of_every_folder_from_one_read(lib, og_tmp):
    """(integration) 「重复作品」 asks who lives in thousands of folders: ``sources_by_folder()`` answers for all of
    them from one read, exactly what ``sources_in`` says per folder (seen posts included, '' left out), and writes
    nothing."""
    dl = build_tree(og_tmp)
    lib.scan(dl)
    r = {x["work_id"]: x["id"] for x in lib.search()}
    lib.mark_new([r["ABC123"]], src="instagram:profile:nasa")
    lib.mark_new([r["DEF456"]], src="instagram:profile:nasa2")              # (two sources in one folder)
    lib.mark_new([r["999"]], src="x:profile:elonmusk")
    lib.mark_seen([r["999"]])
    rev = lib.revision
    by = lib.sources_by_folder()
    folders = {str(x[0]) for x in lib._conn().execute("SELECT DISTINCT folder FROM items")}
    assert len(folders) == 4
    for f in folders:
        assert sorted(by.get(f, [])) == sorted(lib.sources_in(f)), f
    assert {os.path.basename(f): v for f, v in by.items()} == {
        "nasa": ["instagram:profile:nasa", "instagram:profile:nasa2"], "elonmusk": ["x:profile:elonmusk"]}
    assert lib.revision == rev, "read only"
    lib.has_new = False
    assert lib.sources_by_folder() == {} and lib.sources_in(str(dl / "x" / "elonmusk")) == []


def test_v013_a_folder_reached_in_another_case_is_the_same_post(lib, og_tmp):
    """(final integration) Windows folder names have no case, the index keys them as written: a link may spell an
    @name otherwise than the platform does (x.com/photob, PhotoB) - gallery-dl paths, Instagram single posts, a folder
    renamed only in case.  The same physical files reached through a second spelling stay one post with one file row
    each (重复作品 showed them as two copies, and its trash button would bin the only copy); a new file or a caption
    of that post reached so joins it, in the index's spelling."""
    root = og_tmp / "dl"
    d = root / "x" / "photob"
    d.mkdir(parents=True)
    (d / "20240101_111_1.jpg").write_bytes(b"j" * 100)
    first = lib.add_file(d / "20240101_111_1.jpg", root=root, new=True, src="x:profile:photob")
    other = root / "x" / "PhotoB"                                   # (the same folder for Windows)
    again = lib.add_file(other / "20240101_111_1.jpg", root=root, new=True)
    assert (again["item_id"], again["file_id"]) == (first["item_id"], first["file_id"])
    assert not again["new_item"] and not again["new_file"]
    upper = lib.add_file(other / "20240101_111_1.JPG", root=root)  # (the name in another case: the same file too)
    assert (upper["item_id"], upper["file_id"], upper["new_file"]) == (first["item_id"], first["file_id"], False)
    (d / "20240101_111_2.jpg").write_bytes(b"k" * 50)
    two = lib.add_file(other / "20240101_111_2.jpg", root=root)
    assert two["item_id"] == first["item_id"] and two["new_file"]
    write_caption(d, "20240101_111", platform="X", author="@PhotoB", date="20240101",
                  url="https://x.com/PhotoB/status/111", text="引用的原作")
    cap = lib.add_file(other / "20240101_111.txt", root=root)
    assert cap is not None and cap["item_id"] == first["item_id"]
    c = lib._conn()
    assert [r[0] for r in c.execute("SELECT folder FROM items")] == [str(d)]
    assert sorted(r[0] for r in c.execute("SELECT path FROM files")) == [str(d / "20240101_111_1.jpg"),
                                                                       str(d / "20240101_111_2.jpg")]
    assert [x["caption"] for x in lib.search()] == ["引用的原作"]
    assert lib.duplicate_groups() == [] and lib.duplicate_groups(names=True) == []
    assert lib.sources_in(str(d)) == ["x:profile:photob"]
    lib.scan(root)                                                  # (重建索引 walks the spelling on disk)
    assert c.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2


def test_v013_copies_in_one_folder_spelt_in_two_cases_are_one_copy(lib, og_tmp):
    """(final integration) An index written before the fix above may hold one post twice, under x\\photob and
    x\\PhotoB - the same folder and the same files on Windows.  「重复作品」 must never offer them as two copies
    (「移到回收站」 of one would bin the only files, and record the work as deleted): one copy, the one with more file
    rows, with the file names of both; a real copy in another folder still makes a group."""
    root = og_tmp / "dl"
    d = root / "x" / "photob"
    d.mkdir(parents=True)
    for n in ("20240101_111_1.jpg", "20240101_111_2.jpg"):
        (d / n).write_bytes(b"j" * 10)
    c = lib._conn()
    now = time.time()
    with lib._wlock, c:
        for iid, folder, names in ((1, str(d), ["20240101_111_1.jpg"]),
                                   (2, str(root / "x" / "PhotoB"), ["20240101_111_1.jpg", "20240101_111_2.jpg"]),
                                   (3, str(root / "x" / "PHOTOB"), ["20240101_111_2.jpg"])):
            c.execute("INSERT INTO items(id, platform, author, work_id, date, folder, added_at) VALUES (?,?,?,?,?,?,?)",
                      (iid, "x", os.path.basename(folder), "111", "20240101", folder, now + iid))
            for n in names:
                c.execute("INSERT INTO files(item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?)",
                          (iid, os.path.join(folder, n), 10, ".jpg", "image", now))
    lib.revision += 1
    assert lib.duplicate_groups() == [] and lib.duplicate_groups(names=True) == []
    other = root / "x" / "photob_备份"                               # (a real copy, in another folder)
    other.mkdir()
    (other / "20240101_111_1.jpg").write_bytes(b"j" * 10)
    lib.add_file(other / "20240101_111_1.jpg", root=root)
    groups = lib.duplicate_groups(names=True)
    assert len(groups) == 1 and len(groups[0]) == 2, groups
    here = [x for x in groups[0] if os.path.normcase(x["folder"]) == os.path.normcase(str(d))]
    assert len(here) == 1 and here[0]["id"] == 2, "the one with more file rows"
    assert here[0]["names"] == {"20240101_111_1.jpg", "20240101_111_2.jpg"} and here[0]["n_files"] == 2


def test_v013_an_index_that_cannot_be_opened_leaves_no_connection_open(og_tmp):
    """(final integration) library.db is no database: ``Library()`` fails and keeps no file handle - not until a
    garbage collection runs (an sqlite3 connection is in a reference cycle) - so 一键恢复 can rename it at once."""
    import gc
    import sqlite3

    db = og_tmp / "bad" / "library.db"
    db.parent.mkdir()
    db.write_bytes(b"\x00 garbage, not a database " * 400)
    odd = og_tmp / "bad" / "odd.db"                                # (a database, but not ours: the schema step fails)
    c = sqlite3.connect(str(odd))
    c.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, other TEXT)")
    c.commit()
    c.close()
    gc.collect()
    gc.disable()
    try:
        for f in (db, odd):
            for _ in range(3):
                with pytest.raises(sqlite3.DatabaseError):
                    Library(f)
            moved = f.with_name(f"damaged-{f.name}")
            os.rename(f, moved)                                    # (WinError 32 while a handle is left open)
        assert (og_tmp / "bad" / "damaged-library.db").read_bytes().startswith(b"\x00 garbage")
    finally:
        gc.enable()
