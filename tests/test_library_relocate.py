"""v0.12 G1: ★ / 标签 / 「新」 survive a moved folder, offline.

* an author folder renamed and the whole download directory moved: ``relocate.rename_folder`` /
  ``plan_root_move`` + ``apply_root_move`` and a plain 重建索引 (``Library.scan``) both keep ★ / 标签 / 「新」 /
  ``new_src`` / ``added_at`` (v0.11 dropped them all: 2 ★, 4 tags, 1 「新」 became 0)
* 只搬了一部分: only the author folders that exist at the new place are rewritten; the others stay as they were, are
  listed and survive the next 重建索引
* refused renames change nothing (a running task, an existing target, a path reaching 260 characters, another drive,
  a bad name); an error in the middle of the rewrite rolls back (the folder goes back too) and the backup holds the
  old index; two copies that both still exist are never merged
* offscreen: 设置 changes the download directory (moved / partly moved / not moved), right-click 「文件夹改名…」 with
  the thumbnails following, and the 重建索引 summary
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from cozone.core import relocate
from cozone.core.library import AsyncIndexer, Library
from cozone.core.settings import Settings
from cozone.gui import library_dialog as LD
from cozone.gui import mw_dialogs
from cozone.gui import thumbs as T
from cozone.gui.library_dialog import LibraryDialog
from tests import qt_helpers

SRC = "douyin:profile:ms4wljabaaaa_test"
MONTH = 30 * 86400


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def author(root: Path, platform: str = "douyin", name: str = "作者A", base: int = 7000, n: int = 4) -> Path:
    """``<root>/<platform>/<name>``: n posts (one image + a caption each) and the folder's own records."""
    a = root / platform / name
    a.mkdir(parents=True)
    for i in range(n):
        stem = f"2024010{i + 1}_{base + i + 1}"
        (a / f"{stem}_1.jpg").write_bytes(b"x" * (100 + i))
        (a / f"{stem}.txt").write_text(f"平台: {platform}\n作者: {name}\n发布时间: 2024-01-0{i + 1}\n"
                                       f"链接: https://example.com/{base + i + 1}\n\n文案 {i}\n", "utf-8")
    (a / ".og_deleted.txt").write_text(f"20231231_{base}_1.jpg\t2026-11-01 10:00\n", "utf-8")
    (a / ".og_incomplete").write_text(
        f"2026-11-01 10:00 test\nkind: failed\nrounds: 1\nfailed: 2024010{n + 1}_x_1.jpg\n", "utf-8")
    return a


def decorate(lib: Library, base: int = 7000) -> None:
    """2 ★, 4 tag rows, 1 「新」 with its source, and download times a month back."""
    ids = {r["work_id"]: r["id"] for r in lib.search(limit=500)}
    lib.set_favorite([ids[str(base + 1)], ids[str(base + 2)]], True)
    lib.add_tags([ids[str(base + 2)], ids[str(base + 3)]], "猫, 旅行")
    lib.mark_new([ids[str(base + 4)]], src=SRC)
    with lib._wlock, lib._conn() as c:
        c.execute("UPDATE items SET added_at = added_at - ?", (MONTH,))
    lib.revision += 1


def state(lib: Library) -> dict:
    """work id -> (★, tags, 新, new_src, added_at) of every post."""
    out = {}
    for r in lib._conn().execute("SELECT id, work_id, favorite, is_new, new_src, added_at FROM items"):
        out[r["work_id"]] = (r["favorite"], tuple(lib.tags_of(r["id"])), r["is_new"], r["new_src"],
                             round(r["added_at"], 3))
    return out


def totals(lib: Library) -> tuple:
    c = lib._conn()
    return tuple(c.execute(q).fetchone()[0] for q in (
        "SELECT COUNT(*) FROM items WHERE favorite=1", "SELECT COUNT(*) FROM tags",
        "SELECT COUNT(*) FROM items WHERE is_new=1", "SELECT COUNT(*) FROM items"))


@pytest.fixture
def lib(og_tmp):
    lb = Library(og_tmp / "lib.db")
    yield lb
    lb.close()


def _stored_under(lib: Library, folder: Path) -> list[str]:
    return sorted(lib.paths_under(str(folder)))


# ====================================================================== 文件夹改名 (rename_folder)
def test_rename_folder_keeps_stars_tags_new_and_download_times(lib, og_tmp):
    root = og_tmp / "dl"
    a = author(root)
    lib.scan(root)
    decorate(lib)
    before = state(lib)
    assert totals(lib) == (2, 4, 1, 4)
    ok, msg = relocate.rename_folder(lib, a, a.parent / "作者B", running=lambda: [])
    assert ok and msg.startswith("已把文件夹「作者A」改名为「作者B」") and "4 个作品" in msg, msg
    b = root / "douyin" / "作者B"
    assert not a.exists() and (b / ".og_deleted.txt").is_file() and (b / ".og_incomplete").is_file()
    assert state(lib) == before and totals(lib) == (2, 4, 1, 4)
    assert len(_stored_under(lib, b)) == 4 and _stored_under(lib, a) == []
    assert {r["author"] for r in lib.search(limit=10)} == {"作者B"} and lib.authors("douyin") == ["作者B"]
    assert lib.new_counts() == {SRC: 1} and lib.search(text="作者B")                  # (the full-text row too)
    assert list(og_tmp.glob("lib-backup-*.db")), "the index was backed up first"
    r = lib.scan(root)
    assert (r["added"], r["removed"]) == (0, 0) and state(lib) == before, "a rebuild finds everything in place"


def test_renamed_by_hand_then_rebuild_finds_the_posts_again(lib, og_tmp):
    """e1 case 1: v0.11's 重建索引 dropped 2 ★, 4 tags and 1 「新」."""
    root = og_tmp / "dl"
    a = author(root)
    lib.scan(root)
    decorate(lib)
    before = state(lib)
    os.rename(a, a.parent / "作者B")
    r = lib.scan(root)
    assert (r["reattached"], r["kept"]) == (4, 4) and r["removed"] == 8, r      # 4 file rows + 4 posts gone
    assert state(lib) == before and totals(lib) == (2, 4, 1, 4)
    assert lib.new_counts() == {SRC: 1} and lib.authors("douyin") == ["作者B"]
    assert LD.rebuild_summary(r).endswith("；保留了 4 个作品的收藏 / 标签 / 新")


def test_moved_download_root_relocate_and_rebuild(og_tmp):
    """e1 case 2: the whole download directory moved (to another drive in real life): both ways keep everything."""
    for how in ("relocate", "rebuild"):
        base = og_tmp / how
        root, root2 = base / "root", base / "root2"
        author(root)
        author(root, "weibo", "某人", base=8000)
        lib = Library(base / "lib.db")
        try:
            lib.scan(root)
            decorate(lib)
            decorate(lib, 8000)
            before = state(lib)
            shutil.move(str(root), str(root2))
            if how == "relocate":
                plan = relocate.plan_root_move(lib, root, root2)
                assert [m[2] for m in plan.moves] == [4, 4] and plan.missing == [] and plan.blocked == []
                assert "新的下载目录里已经有 2 个作者文件夹（资料库里共 8 个作品）" in relocate.describe_root_move(plan)
                ok, msg, res = relocate.apply_root_move(lib, plan)
                assert ok and (res["posts"], res["files"]) == (8, 8) and Path(res["backup"]).is_file(), msg
                assert lib.scan(root2)["removed"] == 0
            else:
                r = lib.scan(root2)
                assert (r["reattached"], r["kept"]) == (8, 8)
            assert state(lib) == before and totals(lib) == (4, 8, 2, 8)
            assert all(p.startswith(str(root2)) for p in lib.paths_under(str(root2))) and \
                len(lib.paths_under(str(root2))) == 8 and lib.paths_under(str(root)) == []
        finally:
            lib.close()


def test_partly_moved_root_rewrites_only_what_is_there(lib, og_tmp):
    """Critique 7: only the moved author folder is rewritten; the other stays, is listed, and survives a rebuild of
    the new download directory (its files are still at the old place)."""
    root, root2 = og_tmp / "root", og_tmp / "root2"
    a = author(root)
    w = author(root, "weibo", "某人", base=8000)
    lib.scan(root)
    decorate(lib)
    decorate(lib, 8000)
    before = state(lib)
    (root2 / "douyin").mkdir(parents=True)
    shutil.move(str(a), str(root2 / "douyin" / "作者A"))
    plan = relocate.plan_root_move(lib, root, root2)
    assert [(Path(m[0]).name, m[2]) for m in plan.moves] == [("作者A", 4)]
    assert plan.missing == [(str(w), 4)]
    assert "新目录里没有的作者文件夹保持原样：weibo/某人" in relocate.describe_root_move(plan)
    ok, msg, res = relocate.apply_root_move(lib, plan)
    assert ok and res["posts"] == 4 and "没有搬过去的 1 个作者文件夹保持原样：weibo/某人" in msg, msg
    assert len(lib.paths_under(str(root2 / "douyin" / "作者A"))) == 4 and len(lib.paths_under(str(w))) == 4
    assert lib.scan(root2)["removed"] == 0 and state(lib) == before and totals(lib) == (4, 8, 2, 8)
    # nothing moved at all: nothing to ask, the rows stay
    assert relocate.plan_root_move(lib, root, og_tmp / "elsewhere").moves == []
    assert relocate.apply_root_move(lib, relocate.plan_root_move(lib, root, og_tmp / "elsewhere"))[0] is False


def test_a_download_dir_moved_up_or_down_one_level(lib, og_tmp):
    """Review: the platform folders moved one level up (the new download directory is the folder above the old one)
    are found too; a new directory inside the old one still works and its own folders are never taken as old ones."""
    old = og_tmp / "dl" / "OmniGrab"
    author(old)
    author(old, "weibo", "某人", base=8000)
    lib.scan(old)
    decorate(lib)
    decorate(lib, 8000)
    before = state(lib)
    up = og_tmp / "dl"
    for plat in ("douyin", "weibo"):
        shutil.move(str(old / plat), str(up / plat))
    plan = relocate.plan_root_move(lib, old, up)
    assert sorted(Path(m[1]).relative_to(up).as_posix() for m in plan.moves) == ["douyin/作者A", "weibo/某人"]
    assert plan.missing == [] and plan.blocked == []
    ok, msg, res = relocate.apply_root_move(lib, plan)
    assert ok and res["posts"] == 8, msg
    assert state(lib) == before and lib.paths_under(str(old)) == [] and len(lib.paths_under(str(up / "douyin"))) == 4
    # and back down into a sub-folder: only the folders that are there move
    down = up / "新目录"
    (down / "douyin").mkdir(parents=True)
    shutil.move(str(up / "douyin" / "作者A"), str(down / "douyin" / "作者A"))
    plan = relocate.plan_root_move(lib, up, down)
    assert [Path(m[0]).name for m in plan.moves] == ["作者A"] and [Path(m[0]).name for m in plan.missing] == ["某人"]
    assert relocate.apply_root_move(lib, plan)[0] and state(lib) == before
    assert relocate.plan_root_move(lib, up, down).moves == [], "the folders already at the new place stay put"


def test_a_place_the_index_already_has_or_too_long_is_not_rewritten(lib, og_tmp):
    root, root2 = og_tmp / "r1", og_tmp / "r2"
    author(root)
    lib.scan(root)
    shutil.copytree(root, root2)
    lib.scan(root2)                                         # the new place was indexed before (both still there)
    plan = relocate.plan_root_move(lib, root, root2)
    assert plan.moves == [] and plan.blocked and plan.blocked[0][2] == "新位置已有这个文件夹的索引记录"
    tail = len("\\douyin\\作者A")                            # the author folder ends 245 characters long:
    deep = og_tmp / ("深" * (245 - tail - len(str(og_tmp)) - 1))   # its files would reach 260 there
    (deep / "douyin" / "作者A").mkdir(parents=True)
    assert len(str(deep / "douyin" / "作者A")) == 245
    lib2 = Library(og_tmp / "lib2.db")
    try:
        lib2.scan(root)
        plan = relocate.plan_root_move(lib2, root, deep)
        assert plan.moves == [] and "260" in plan.blocked[0][2]
    finally:
        lib2.close()


# ====================================================================== refusals
def test_refused_renames_change_nothing(lib, og_tmp):
    root = og_tmp / "dl"
    a = author(root)
    (root / "douyin" / "已有").mkdir()
    lib.scan(root)
    decorate(lib)
    before, files = state(lib), sorted(p.name for p in a.iterdir())
    other_drive = ("Y:" if str(og_tmp)[:1].upper() != "Y" else "X:") + "\\dl\\douyin\\新名字"
    cases = [
        (a.parent / "新名字", lambda: [("douyin", "")], "还不知道它会保存到哪个文件夹"),
        (a.parent / "新名字", lambda: [("x", ""), ("douyin", str(a / "合集"))], "正在往这个文件夹里保存文件"),
        (a.parent / "新名字", lambda: [("weibo", str(a))], "正在往这个文件夹里保存文件"),
        (a.parent / "新名字", lambda: [("", "")], "还不知道它会保存到哪个文件夹"),
        (a.parent / "新名字", lambda: 1 / 0, "无法确认下载任务的状态"),
        (a.parent / "已有", lambda: [], "目标文件夹已存在：已有"),
        (a.parent / ("长" * 200), lambda: [], "不能达到 260"),
        (Path(other_drive), lambda: [], "只能在同一个磁盘里改名"),
        (f"{a.parent}\\a:b", lambda: [], "不能用作文件夹名"),
        (a.parent / "CON", lambda: [], "不能用作文件夹名"),
        (a.parent / "nul.txt", lambda: [], "不能用作文件夹名"),
        (f"{a.parent}\\名字.", lambda: [], "不能用作文件夹名"),
        (f"{a.parent}\\名字 ", lambda: [], "不能用作文件夹名"),
        (a, lambda: [], "新名字和原来的一样"),
        (a / "子文件夹", lambda: [], "不能把文件夹移到它自己里面"),
        (og_tmp / "nope" / "x", lambda: [], "目标位置不存在"),
        # (review) a fallback name: the engines never look for an author by id there, the next update starts anew
        (a.parent / "其他", lambda: [], "「其他」是程序自己用的文件夹名"),
        (a.parent / "收藏夹", lambda: [], "「收藏夹」是程序自己用的文件夹名"),
    ]
    for new, running, why in cases:
        ok, msg = relocate.rename_folder(lib, a, new, running)
        assert not ok and why in msg, (new, msg)
        assert sorted(p.name for p in a.iterdir()) == files and state(lib) == before
    assert relocate.rename_folder(lib, root / "douyin" / "不存在", root / "douyin" / "x")[1].startswith("文件夹不存在")
    ok, msg = relocate.rename_folder(lib, root / "douyin", root / "douyin2")
    assert not ok and msg == "平台文件夹不能改名"
    assert sorted(p.name for p in (root / "douyin").iterdir()) == ["作者A", "已有"]
    assert not list(og_tmp.glob("lib-backup-*.db")), "a refused rename does not even back up"
    # another platform's task without a folder yet, or one writing elsewhere, does not hold it up
    ok, msg = relocate.rename_folder(lib, a, a.parent / "新名字", lambda: [("weibo", ""), ("douyin", str(root))])
    assert ok, msg
    # a B站 UP主 called 「x」: his 合集 folder waits for B站 tasks (and, to be safe, for X tasks)
    lst = root / "bilibili" / "x" / "合集_a"
    lst.mkdir(parents=True)
    assert relocate.platform_of(lst) == "x"
    for running in ([("bilibili", "")], [("x", "")]):
        ok, msg = relocate.rename_folder(lib, lst, lst.parent / "合集_b", lambda r=running: r)
        assert not ok and "还不知道它会保存到哪个文件夹" in msg
    assert relocate.rename_folder(lib, lst, lst.parent / "合集_b", lambda: [("weibo", "")])[0]
    assert "未知平台" in relocate.busy_reason(og_tmp / "elsewhere" / "f", lambda: [("", "")])


def test_case_only_rename(lib, og_tmp):
    root = og_tmp / "dl"
    a = author(root, "x", "nasa")
    lib.scan(root)
    ok, msg = relocate.rename_folder(lib, a, a.parent / "NASA", lambda: [])
    assert ok, msg
    assert [p.name for p in (root / "x").iterdir()] == ["NASA"] and lib.authors("x") == ["NASA"]


def test_an_error_in_the_rewrite_rolls_back_and_the_backup_holds_the_old_index(lib, og_tmp):
    root = og_tmp / "dl"
    a = author(root)
    lib.scan(root)
    decorate(lib)
    before = state(lib)
    lib._conn().execute("CREATE TEMP TRIGGER og_boom BEFORE UPDATE OF path ON files WHEN new.path LIKE '%BOOM%' "
                        "BEGIN SELECT RAISE(ABORT, 'boom'); END")
    ok, msg = relocate.rename_folder(lib, a, a.parent / "作者BOOM", lambda: [])
    assert not ok and "文件夹已改回原名" in msg, msg
    assert a.is_dir() and not (a.parent / "作者BOOM").exists() and state(lib) == before
    assert {r["author"] for r in lib.search(limit=10)} == {"作者A"}, "the author rename was rolled back too"
    backup = sorted(og_tmp.glob("lib-backup-*.db"))[-1]
    old = Library(backup)
    try:
        assert state(old) == before and len(old.paths_under(str(a))) == 4
    finally:
        old.close()
    # the download directory: the same, nothing is changed
    root2 = og_tmp / "BOOM2"
    shutil.copytree(root, root2)
    plan = relocate.plan_root_move(lib, root, root2)
    ok, msg, res = relocate.apply_root_move(lib, plan)
    assert not ok and "资料库保持原样" in msg and state(lib) == before and Path(res["backup"]).is_file()
    assert len(lib.paths_under(str(a))) == 4


def test_backups_are_consistent_and_only_the_newest_are_kept(lib, og_tmp):
    root = og_tmp / "dl"
    author(root)
    lib.scan(root)
    made = []
    for i in range(5):
        made.append(lib.backup(og_tmp / f"lib-backup-2026010{i}-000000.db") if i < 4 else lib.backup())
    left = sorted(p.name for p in og_tmp.glob("lib-backup-*.db"))
    assert len(left) == 3 and made[-1].name in left and "lib-backup-20260100-000000.db" not in left
    with sqlite3.connect(made[-1]) as c:
        assert c.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 4
    with pytest.raises(sqlite3.Error):
        Library(":memory:").backup()


# ====================================================================== 重建索引 never merges two live copies
def test_two_copies_that_both_exist_are_never_merged(lib, og_tmp):
    root = og_tmp / "dl"
    a = author(root)
    lib.scan(root)
    decorate(lib)
    shutil.copytree(a, root / "douyin" / "副本")
    r = lib.scan(root)
    assert (r["reattached"], r["kept"]) == (0, 0) and totals(lib) == (2, 4, 1, 8)
    assert {x["author"] for x in lib.search(favorite=True)} == {"作者A"}
    # the original goes: its ★ / tags / 新 go to the one copy left
    shutil.move(str(a), str(og_tmp / "gone"))
    r = lib.scan(root)
    assert (r["reattached"], r["kept"]) == (4, 4) and totals(lib) == (2, 4, 1, 4)
    assert {x["author"] for x in lib.search(favorite=True)} == {"副本"}
    # two copies left when the third goes: ambiguous, nothing is handed over (as v0.11)
    shutil.copytree(root / "douyin" / "副本", root / "douyin" / "副本2")
    shutil.copytree(root / "douyin" / "副本", root / "douyin" / "副本3")
    lib.scan(root)
    ids = {x["work_id"]: x["id"] for x in lib.search(author="副本3", limit=10)}
    lib.set_favorite(list(ids.values()), True)
    shutil.move(str(root / "douyin" / "副本3"), str(og_tmp / "gone3"))
    r = lib.scan(root)
    assert r["reattached"] == 0


def test_split_instagram_ids_need_a_shared_file_name(lib, og_tmp):
    """Instagram / Threads shortcodes with their own ``_`` are cut by ``parse_stem`` (``ABC_x`` and ``ABC_y`` both
    read as ``ABC``): a copy only counts when a file name matches too."""
    root = og_tmp / "dl"
    a = root / "instagram" / "nasa"
    a.mkdir(parents=True)
    (a / "20240101_ABC_x_1.jpg").write_bytes(b"x" * 10)
    lib.scan(root)
    lib.set_favorite([r["id"] for r in lib.search(limit=5)], True)
    b = root / "instagram" / "nasa2"
    b.mkdir()
    (b / "20240101_ABC_y_1.jpg").write_bytes(b"y" * 10)              # another post, same cut id and day
    shutil.move(str(a), str(og_tmp / "gone"))
    r = lib.scan(root)
    assert r["reattached"] == 0 and totals(lib)[0] == 0
    c = root / "instagram" / "nasa3"
    shutil.copytree(og_tmp / "gone", c)                              # the real copy: the same file name
    lib.scan(root)
    lib.set_favorite([x["id"] for x in lib.search(author="nasa3", limit=5)], True)
    os.rename(c, root / "instagram" / "nasa4")
    r = lib.scan(root)
    assert r["reattached"] == 1 and {x["author"] for x in lib.search(favorite=True)} == {"nasa4"}


def test_a_copy_needs_the_same_date_and_a_real_work_id(lib, og_tmp):
    """Review: the re-attach rule's other two conditions - another date, or a work id under 3 characters, is no copy."""
    root = og_tmp / "dl"
    a = root / "douyin" / "甲"
    a.mkdir(parents=True)
    (a / "20240101_W12345_1.jpg").write_bytes(b"x" * 10)
    (a / "20240101_ab_1.jpg").write_bytes(b"y" * 10)
    lib.scan(root)
    lib.set_favorite(lib.item_ids(), True)
    b = root / "douyin" / "乙"
    b.mkdir()
    (b / "20240202_W12345_1.jpg").write_bytes(b"x" * 10)                # the same id, another day
    (b / "20240101_ab_1.jpg").write_bytes(b"y" * 10)                    # the same short id and day
    shutil.move(str(a), str(og_tmp / "gone"))
    r = lib.scan(root)
    assert r["reattached"] == 0 and totals(lib)[0] == 0


def test_posts_in_a_list_sub_folder_move_with_their_author_folder(lib, og_tmp):
    """Review: a 合集 sub-folder's posts follow a renamed author folder (a few folders: through the file paths) and a
    moved download directory (more than 20 author folders: one pass over every post) - folder column included."""
    root = og_tmp / "dl"
    a = author(root)
    sub = a / "合集_X"
    sub.mkdir()
    (sub / "20240301_9001_1.jpg").write_bytes(b"z" * 10)
    for i in range(21):
        author(root, "weibo", f"作者{i:02d}", base=10000 + i * 10, n=1)
    lib.scan(root)
    decorate(lib)
    before = state(lib)
    ok, msg = relocate.rename_folder(lib, a, a.parent / "作者B", lambda: [])
    assert ok, msg
    b = root / "douyin" / "作者B"
    assert set(lib.folder_posts()) >= {str(b), str(b / "合集_X")} and not any(
        f.startswith(str(a)) for f in lib.folder_posts())
    assert lib.scan(root)["removed"] == 0 and state(lib) == before
    root2 = og_tmp / "dl2"
    shutil.move(str(root), str(root2))
    plan = relocate.plan_root_move(lib, root, root2)
    assert len(plan.moves) == 22
    assert relocate.apply_root_move(lib, plan)[0]
    assert str(root2 / "douyin" / "作者B" / "合集_X") in lib.folder_posts()
    assert not any(f.startswith(str(root) + os.sep) for f in lib.folder_posts())
    assert lib.scan(root2)["removed"] == 0 and state(lib) == before


def test_a_cancelled_rebuild_drops_nothing(lib, og_tmp):
    root = og_tmp / "dl"
    a = author(root)
    lib.scan(root)
    decorate(lib)
    os.rename(a, a.parent / "作者B")
    r = lib.scan(root, stop=lambda: True)
    assert r["removed"] == 0 and totals(lib) == (2, 4, 1, 4), "the moved copy was not reached: keep the rows"
    assert lib.scan(root)["kept"] == 4


def test_async_indexer_pause_holds_the_queue(lib, og_tmp):
    root = og_tmp / "dl"
    a = author(root)
    idx = AsyncIndexer(lib, root=lambda: str(root), retry_after=60)
    try:
        idx.pause()
        assert idx.paused
        idx.push(str(a / "20240101_7001_1.jpg"))
        time.sleep(0.8)
        assert idx.processed == 0 and lib.stats()["files"] == 0
        idx.resume()
        t0 = time.monotonic()
        while idx.processed == 0 and time.monotonic() - t0 < 10:
            time.sleep(0.02)
        assert idx.processed == 1 and not idx.paused
    finally:
        idx.stop()


# ====================================================================== offscreen: 设置 / 文件夹改名 / 重建索引
class _Sched:
    tasks: dict = {}

    def poke(self):
        pass

    def snapshot(self):
        return []


class _Indexer:
    def __init__(self):
        self.calls: list[str] = []

    def pause(self):
        self.calls.append("pause")

    def resume(self):
        self.calls.append("resume")


class _Check:
    def setChecked(self, *_a, **_k):
        return None


class _Motion:
    def set_preferences(self, *_a, **_k):
        return None


class _Win(mw_dialogs.DialogsMixin):
    """The parts of MainWindow ``_open_settings`` / ``_offer_library_move`` use."""

    def __init__(self, s, lib, answer=True):
        self.s, self.library, self.sched = s, lib, _Sched()
        self._indexer, self._lib_dlg = _Indexer(), None
        self.notices: list[tuple[str, str]] = []
        self.asked: list[str] = []
        self.answer = answer
        self.input_commits = 0
        self.motion_policy = _Motion()
        self.cb_audio = _Check()
        self.cb_documents = _Check()

    def _refresh_queued_specs(self):
        pass

    def _input_settings_committed(self):
        self.input_commits += 1

    def notify(self, text, title="", level="info", **kw):
        self.notices.append((level, text))
        self.actions = kw.get("actions") or []

    def _update_status(self):
        pass

    def _ask_library_move(self, text):
        self.asked.append(text)
        return self.answer


@pytest.mark.parametrize("moved", ["all", "part", "none", "declined"])
def test_settings_download_dir_change_offers_the_library_move(lib, og_tmp, monkeypatch, moved):
    root, root2 = og_tmp / "root", og_tmp / "root2"
    a = author(root)
    author(root, "weibo", "某人", base=8000)
    lib.scan(root)
    decorate(lib)
    before = state(lib)
    T.cache_path(a / "20240101_7001_1.jpg").write_bytes(b"jpg")      # a cached thumbnail
    if moved in ("all", "declined"):
        shutil.move(str(root), str(root2))
    elif moved == "part":
        (root2 / "douyin").mkdir(parents=True)
        shutil.move(str(a), str(root2 / "douyin" / "作者A"))
    s = Settings()
    s.out_dir = str(root)

    class _Sig:
        def connect(self, *_a, **_k):
            return None

    class _Dlg:                                                        # 设置: a new download directory, OK
        motion_preferences_changed = _Sig()

        def __init__(self, settings, parent=None):
            self.s = settings

        def exec(self):
            self.s.out_dir = str(root2)
            return 1

        def deleteLater(self):
            pass
    monkeypatch.setattr(mw_dialogs, "SettingsDialog", _Dlg)
    monkeypatch.setattr("cozone.gui.app.apply_theme", lambda theme: None)
    w = _Win(s, lib, answer=moved != "declined")
    w._open_settings()
    assert s.out_dir == str(root2)
    assert w.input_commits == 1
    if moved == "none":
        assert w.asked == [] and w._indexer.calls == []
        assert len(lib.paths_under(str(root))) == 8, "nothing moved: the rows stay"
        # (final review ux-2 / ux-3) ... and a warning says that every author starts anew there, with a way back
        ((level, text),) = w.notices
        assert level == "warn" and "新的下载目录里没有资料库里的作者文件夹（2 个：douyin/作者A、weibo/某人）" in text
        assert relocate.REDOWNLOAD_NOTE in text and [a[0] for a in w.actions] == [mw_dialogs.ACTION_ROOT_BACK]
        w.actions[0][1]()
        assert s.out_dir == str(root) and Settings.load().out_dir == str(root)
        assert w.notices[-1][1] == mw_dialogs.ROOT_BACK_DONE.format(path=str(root))
        return
    assert len(w.asked) == 1 and "把资料库改到新位置？" in w.asked[0]
    if moved == "declined":
        assert w._indexer.calls == [] and len(lib.paths_under(str(root))) == 8
        return
    assert w._indexer.calls == ["pause", "resume"]
    level, text = w.notices[-1]
    assert level == ("warn" if moved == "part" else "info") and text.startswith("资料库已改到新位置")
    assert state(lib) == before
    moved_file = root2 / "douyin" / "作者A" / "20240101_7001_1.jpg"
    assert str(moved_file) in lib.paths_under(str(root2)) and T.cache_path(moved_file).is_file()
    if moved == "part":
        assert "保持原样：weibo/某人" in text and "新目录里没有的作者文件夹保持原样：weibo/某人" in w.asked[0]
        # (final review ux-2) the ones not moved along download everything again there: both texts say so
        assert relocate.REDOWNLOAD_NOTE in w.asked[0] and relocate.REDOWNLOAD_SHORT in text
        assert len(lib.paths_under(str(root / "weibo"))) == 4
    else:
        assert len(lib.paths_under(str(root2))) == 8 and lib.paths_under(str(root)) == []


def test_settings_library_move_that_fails_unexpectedly_says_so(lib, og_tmp, monkeypatch):
    """Review: an unexpected error while the library is rewritten is reported (and the indexer resumes)."""
    root, root2 = og_tmp / "root", og_tmp / "root2"
    author(root)
    lib.scan(root)
    shutil.move(str(root), str(root2))
    real = relocate.plan_root_move
    calls = []

    def flaky(*a, **kw):
        calls.append(1)
        if len(calls) > 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real(*a, **kw)
    monkeypatch.setattr(relocate, "plan_root_move", flaky)
    w = _Win(Settings(), lib)
    res = w._offer_library_move(str(root), str(root2))
    assert res["ok"] is False and w._indexer.calls == ["pause", "resume"]
    assert w.notices[-1][0] == "warn" and "资料库保持原样" in w.notices[-1][1]
    assert len(lib.paths_under(str(root))) == 4


def _dialog(lib, root, running=None):
    dlg = LibraryDialog(lib, lambda: str(root), running=running)
    dlg.show()
    assert dlg.wait_idle(10)
    return dlg


def test_context_menu_rename_folder(lib, og_tmp, fresh_appdata, monkeypatch):
    root = og_tmp / "dl"
    a = author(root)
    xa = author(root, "x", "nasa", base=9000, n=1)
    lib.scan(root)
    decorate(lib)
    before = state(lib)
    tasks: list = [("douyin", "")]
    dlg = _dialog(lib, root, running=lambda: list(tasks))
    try:
        row = next(r for r in dlg.rows if r["author"] == "作者A")
        texts = [x.text() for x in dlg.build_menu([row]).actions()]
        assert "文件夹改名…" in texts and texts.index("文件夹改名…") == texts.index("只看该作者：作者A") + 1
        thumb_old = T.cache_path(a / "20240101_7001_1.jpg")
        thumb_old.write_bytes(b"jpg")
        asked = []
        monkeypatch.setattr(dlg, "_ask_folder_name", lambda cur, note="": asked.append((cur, note)) or "作者B")
        # a 抖音 task that has not saved a file yet: refused, nothing changes
        assert dlg.rename_folder_of(row) is False
        assert "还不知道它会保存到哪个文件夹" in dlg.hint.text() and a.is_dir() and state(lib) == before
        # (final review) a folder without .og_account (v0.11) that no subscription lives in: the question and the
        # result say that the next download of it starts anew
        assert asked == [("作者A", LD.UNMARKED_NOTE)]
        tasks.clear()
        assert dlg.rename_folder_of(row) is True
        b = root / "douyin" / "作者B"
        assert b.is_dir() and not a.exists() and "改名为「作者B」" in dlg.hint.text()
        assert dlg.hint.text().endswith(LD.UNMARKED_TAIL)
        assert state(lib) == before and T.cache_path(b / "20240101_7001_1.jpg").is_file() and not thumb_old.exists()
        assert dlg.wait_idle(10) and {r["author"] for r in dlg.rows} == {"作者B", "nasa"}
        # ... once it records the account (v0.12 updated it) nothing needs saying
        (b / ".og_account").write_text("douyin:MS4wLjABAAAAx\t作者A\n", "utf-8")
        brow = next(r for r in dlg.rows if r["author"] == "作者B")
        assert dlg.rename_folder_of(brow, name="作者B2") is True and LD.UNMARKED_TAIL not in dlg.hint.text()
        assert dlg.wait_idle(10)
        assert dlg.rename_folder_of(next(r for r in dlg.rows if r["author"] == "作者B2"), name="作者B") is True
        assert dlg.wait_idle(10) and {r["author"] for r in dlg.rows} == {"作者B", "nasa"}
        # X names its folders after the handle: the question says what the next update does
        xrow = next(r for r in dlg.rows if r["author"] == "nasa")
        asked.clear()
        monkeypatch.setattr(dlg, "_ask_folder_name", lambda cur, note="": asked.append((cur, note)) or None)
        assert dlg.rename_folder_of(xrow) is False and xa.is_dir()
        assert asked and relocate.HANDLE_NOTE in asked[0][1] and "修改链接" in asked[0][1]
        assert "重新下载一遍" in asked[0][1], "(final review ux-6) it says the account is downloaded again"
        assert dlg.rename_folder_of(xrow, name="  ") is False and dlg.rename_folder_of(xrow, name="nasa") is False
        # (review) not while 重建索引 walks the folders
        dlg._scan = object()
        try:
            act = next(x for x in dlg.build_menu([xrow]).actions() if x.text() == "文件夹改名…")
            assert not act.isEnabled() and dlg.rename_folder_of(xrow, name="NASA2") is False and xa.is_dir()
        finally:
            dlg._scan = None
        assert next(x for x in dlg.build_menu([xrow]).actions() if x.text() == "文件夹改名…").isEnabled()
    finally:
        dlg.close()


def test_rebuild_summary_says_what_was_kept(lib, og_tmp, fresh_appdata):
    root = og_tmp / "dl"
    a = author(root)
    lib.scan(root)
    decorate(lib)
    os.rename(a, a.parent / "作者B")
    dlg = _dialog(lib, root)
    try:
        dlg.rebuild()
        t0 = time.monotonic()
        while dlg._scan is not None and time.monotonic() - t0 < 20:
            QApplication.processEvents()
            time.sleep(0.01)
        assert dlg._scan is None
        text = dlg.hint.text()
        assert text.startswith("索引完成：检查 4 个文件") and text.endswith("；保留了 4 个作品的收藏 / 标签 / 新"), text
        assert LD.REBUILD_TIP in dlg.btn_rebuild.toolTip()
        assert totals(lib) == (2, 4, 1, 4)
    finally:
        dlg.close()
    assert LD.rebuild_summary({"files": 1, "added": 0, "items": 0, "removed": 0}) == \
        "索引完成：检查 1 个文件，新增 0 个文件 / 0 条作品，移除 0 条失效记录"


def test_src_label_of_a_bili_list_key_shows_the_mid_and_the_list():
    """The contracts step's B站 list keys end in the list id: the label names the UP主's mid and the list."""
    bili, dy = LD._label_platform("bilibili"), LD._label_platform("douyin")
    assert LD.src_label("bilibili:collection:528182630:season:111") == f"{bili} · 528182630 · 合集 111"
    assert LD.src_label("bilibili:collection:528182630:fav:9") == f"{bili} · 528182630 · 收藏夹 9"
    assert LD.src_label("douyin:profile:ms4wljabaaaa") == f"{dy} · ms4wljabaaaa"
    assert LD.src_label("bilibili:collection:1:series:2", {"platform": "bilibili", "posts": 3}) == \
        f"{bili} · 1 · 列表 2（3）"
    assert LD.src_label("https://x.com/search?q=nasa") == "https://x.com/search?q=nasa"


# ====================================================================== final regression review (folders / texts)
def test_a_failed_rename_records_no_account(lib, og_tmp, monkeypatch):
    """(final review folders-5) 「文件夹改名…」 records the accounts of a folder not marked yet - only once the rename
    is done: Windows refusing it (a file inside is open) used to leave the keys in the folder that was not renamed."""
    root = og_tmp / "dl"
    a = author(root, "bilibili", "某UP主")
    lib.scan(root)
    seen: list = []

    def prepare(folder):
        seen.append(folder)
        (Path(folder) / ".og_account").write_text("bilibili:list:season:1\n", "utf-8")

    def refused(src, dst):
        raise PermissionError(13, "拒绝访问。")
    monkeypatch.setattr(relocate.os, "rename", refused)
    ok, msg = relocate.rename_folder(lib, str(a), str(a.parent / "改了名"), prepare=prepare)
    assert not ok and msg.startswith("改名失败") and seen == [] and not (a / ".og_account").exists()
    monkeypatch.undo()
    ok, msg = relocate.rename_folder(lib, str(a), str(a.parent / "改了名"), prepare=prepare)
    assert ok and seen == [str(a.parent / "改了名")] and (a.parent / "改了名" / ".og_account").is_file()


def test_rename_results_say_the_right_thing_and_never_widen_the_window(lib, og_tmp, fresh_appdata, monkeypatch):
    """(final review folders-7 / ui-6 / ui-10) An X folder renamed only in case (nasa -> NASA) is the same folder for
    Windows: no 「重新下载一遍」 tail (and never nested parentheses); the long tails stay inside the window (the hint
    used to widen it past 1366 px for good); the rename question is broken into short lines."""
    root = og_tmp / "dl"
    author(root, "x", "nasa", base=9000, n=1)
    long = "这是一个名字特别长的微博作者文件夹名称"
    author(root, "weibo", long, base=8000, n=1)
    lib.scan(root)
    dlg = _dialog(lib, root)
    try:
        width = dlg.width()
        asked: list = []
        monkeypatch.setattr(dlg, "_ask_folder_name", lambda cur, note="": asked.append(note) or None)
        xrow = next(r for r in dlg.rows if r["author"] == "nasa")
        assert dlg.rename_folder_of(xrow) is False
        assert asked and max(len(line) for line in asked[0].splitlines()) <= 45, asked[0]
        assert dlg.rename_folder_of(xrow, name="NASA") is True
        assert relocate.HANDLE_NOTE not in dlg.hint.text() and "重新下载" not in dlg.hint.text(), dlg.hint.text()
        assert dlg.wait_idle(10)
        xrow = next(r for r in dlg.rows if r["author"] == "NASA")
        assert dlg.rename_folder_of(xrow, name="nasa_old") is True
        assert dlg.hint.text().endswith("；" + relocate.HANDLE_NOTE) and "）（" not in dlg.hint.text()
        assert dlg.hint.text().count("（") == dlg.hint.text().count("）") == 1
        assert dlg.wait_idle(10)
        asked.clear()
        wrow = next(r for r in dlg.rows if r["author"] == long)
        assert dlg.rename_folder_of(wrow) is False
        assert asked == [LD.UNMARKED_NOTE] and max(len(line) for line in LD.UNMARKED_NOTE.splitlines()) <= 45
        assert "也没有订阅用着它" not in LD.UNMARKED_NOTE, "(it may have one: a typed name, a B站 list)"
        assert dlg.rename_folder_of(wrow, name=long + "（改名后的新名字也很长）") is True
        QApplication.processEvents()
        assert dlg.hint.text().endswith(LD.UNMARKED_TAIL)
        assert dlg.width() == width and dlg.minimumSizeHint().width() <= width, (dlg.width(), width)
        assert QLabel.text(dlg.hint).endswith("…") and dlg.hint.toolTip() == dlg.hint.text()
    finally:
        dlg.close()


def test_a_rename_whose_account_record_could_not_be_written_says_so(lib, og_tmp, fresh_appdata, monkeypatch):
    """(final review regr2 folders-5) The folder is renamed, but its account record cannot be written right after it (a
    full drive, no write permission): the result said 「…跟着改好了」 and nothing else, and a typed-name subscription
    then downloaded the whole author again into a new folder.  It says that the next download may start anew; a record
    that is written says nothing."""
    root = og_tmp / "dl"
    a = author(root, "bilibili", "某UP主")
    lib.scan(root)
    refuse = {"on": True}
    real_add = LD.accounts.add_key
    monkeypatch.setattr(LD.accounts, "add_key",
                        lambda folder, key, name="": False if refuse["on"] else real_add(folder, key, name))
    dlg = LibraryDialog(lib, lambda: str(root), owners=lambda platform, folder: (["bilibili:123456"], None))
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        row = next(r for r in dlg.rows if r["author"] == "某UP主")
        assert dlg.rename_folder_of(row, name="某UP主的文件夹") is True
        b = a.parent / "某UP主的文件夹"
        assert b.is_dir() and not (b / ".og_account").exists()
        assert dlg.hint.text().endswith(LD.UNMARKED_TAIL), dlg.hint.text()
        refuse["on"] = False
        assert dlg.wait_idle(10)
        row = next(r for r in dlg.rows if r["author"] == "某UP主的文件夹")
        assert dlg.rename_folder_of(row, name="某UP主") is True
        assert LD.UNMARKED_TAIL not in dlg.hint.text() and LD.accounts.folder_keys(a) == {"bilibili:123456"}
    finally:
        dlg.close()


def test_a_result_with_failures_shows_in_full_at_the_default_width(lib, og_tmp, fresh_appdata):
    """(final review regr2 ui-1) The hint took 2/3 of its row only (status 1 : hint 2): at the default 1020 px an export
    with skips and one failure (some 850 px in the Windows font) was cut before 「1 个失败」, and the tooltip - the
    failure list only - showed the full text nowhere.  The hint takes what the count leaves of its row now (a text of
    90 % of that fits; measured in the font the test runs with), and the window still never widens; a text that is
    cut shows in full at the start of its tooltip."""
    root = og_tmp / "dl"
    author(root)
    lib.scan(root)
    dlg = _dialog(lib, root)
    try:
        dlg.resize(1020, dlg.height())
        QApplication.processEvents()
        free = dlg.width() - dlg.status.sizeHint().width()
        fm = dlg.hint.fontMetrics()
        tail = "；1 个失败（悬停查看原因）"
        text = tail
        while fm.horizontalAdvance("x" + text) <= 0.9 * free:
            text = "x" + text
        tip = dlg._failures_tip([(r"D:\备份\a.mp4", "磁盘已满")])
        dlg._flash(text, 0, tip)
        QApplication.processEvents()
        assert QLabel.text(dlg.hint) == text, (dlg.hint.width(), free)
        assert dlg.width() == 1020 and dlg.hint.toolTip() == tip == "a.mp4 — 磁盘已满"
        long = text + text
        dlg._flash(long, 0, tip)
        QApplication.processEvents()
        assert dlg.width() == 1020 and QLabel.text(dlg.hint).endswith("…")
        assert dlg.hint.toolTip() == f"{long}\n\n{tip}", "the full text, then the reasons"
        dlg._flash(long, 0)                                   # no tooltip of its own: the full text
        assert dlg.hint.toolTip() == long
    finally:
        dlg.close()


def test_the_missing_folders_warning_counts_them_once():
    """(final review ui-10) More than 8 folders: 「…等 12 个」 once (it read 「（12 个：…等 12 个）」)."""
    plan = relocate.RootMove(r"D:\og", r"E:\og", missing=[(rf"D:\og\bilibili\作者{i}", 3) for i in range(12)])
    text = relocate.describe_missing(plan)
    assert "作者7 等 12 个）" in text and "12 个：" not in text
    plan.missing = plan.missing[:2]
    assert "（2 个：bilibili/作者0、bilibili/作者1）" in relocate.describe_missing(plan)
