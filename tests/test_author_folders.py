"""v0.12 G1: author and list folders found by the account id (engines/accounts.py), offline.

* the claim order 1-6 of the accounts.py docstring step by step, and its edges: a dry run / ``create=False`` only read,
  same-name accounts share a folder, a copied ``.og_account`` (the current name wins), unreadable / unwritable files
  (v0.11 behaviour), fallback names and handle-named platforms are never marked, ``folder_hint`` (「作者 / 列表」 split;
  a hand-renamed subscription passes none), and the library scan / cleanup / recycle bin leave ``.og_account`` alone
* the engines on the replay doubles of the G2 test modules (imported, never edited): an author who renamed - or whose
  name could not be read - keeps the folder, downloads nothing again and deleted works stay away; a 合集 whose title
  changed keeps its sub-folder (first tried in the v0.12 planning probes)
* lookup cost over 2000 synthetic author folders and the index falling back to
  a scan when it is stale
* which router ids are the ids the folders record
"""
from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path

import pytest

import test_dy_login_listing as TDL
import test_dy_scroll as TDS
import test_engine_parsers as TEP
import test_xhs_engine as TXE
from cozone.core import cleanup, trash
from cozone.core import relocate
from cozone.core.library import Library
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.router import classify
from cozone.engines import accounts, base
from cozone.engines import bilibili_engine as BLE
from cozone.engines.accounts import ACCOUNT_FILE

bl, wb, dy, run = TEP.bl, TEP.wb, TEP.dy, TXE.run
_no_sleep = TEP._no_sleep                       # (autouse: no real sleeps, fresh FakeDownloader list)
service, _no_network = TDL.service, TDL._no_network
FakeResponse = TEP.FakeResponse

REAL_SLEEP = time.sleep                         # (_no_sleep patches the time module itself)
BILI_URL = "https://space.bilibili.com/528182630"
MID = "528182630"
UP = "叨叨冯聊音乐"                              # tests/fixtures/bilibili/card.json
SEC = "MS4wLjABAAAAtest"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    accounts._reset_for_tests()
    yield
    accounts._reset_for_tests()


class Em:
    """Collects the task log lines ``accounts`` writes through the caller's ``em``."""

    def __init__(self):
        self.logs: list[tuple[str, str]] = []

    def log(self, msg, level="info"):
        self.logs.append((level, str(msg)))

    def text(self) -> str:
        return "\n".join(m for _lv, m in self.logs)


def spec_for(out: Path, platform: str = "douyin", hint: str = "", dry: bool = False) -> TaskSpec:
    return TaskSpec(url="u", platform=platform, kind="profile", out_dir=str(out), options=TaskOptions(dry_run=dry),
                    folder_hint=hint)


def folder_for(spec: TaskSpec, user: str, account: str = "", create: bool = True) -> tuple[Path | None, Em]:
    em = Em()                                    # (accounts finds the caller's ``em``, as it finds an engine's)
    return accounts.author_folder(spec, user, account, create), em


def mark(folder: Path, *keys: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ACCOUNT_FILE).write_text("".join(k + "\n" for k in keys), "utf-8")
    return folder


def keys(folder: Path):
    return accounts.folder_keys(folder)


def names(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


# ====================================================================== the claim order
def test_1_current_name_folder_listing_the_id(og_tmp):
    spec = spec_for(og_tmp)
    mark(og_tmp / "douyin" / "作者", f"douyin:{SEC}")
    mark(og_tmp / "douyin" / "别人", "douyin:OTHER")
    got, em = folder_for(spec, "作者", SEC)
    assert got == og_tmp / "douyin" / "作者" and em.logs == []
    assert names(og_tmp / "douyin") == ["作者", "别人"]


def test_2_a_renamed_author_keeps_the_folder_and_the_log_says_so(og_tmp):
    spec = spec_for(og_tmp)
    old = mark(og_tmp / "douyin" / "旧昵称", f"douyin:{SEC}")
    got, em = folder_for(spec, "新昵称", SEC)
    assert got == old and not (og_tmp / "douyin" / "新昵称").exists()
    assert "作者已改名为 新昵称，继续使用原文件夹 旧昵称" in em.text()
    got, em = folder_for(spec, SEC, SEC)                          # the name could not be read (the id stands in)
    assert got == old and "没有读到作者昵称，按账号继续使用原文件夹 旧昵称" in em.text()
    assert folder_for(spec, "新昵称", SEC, create=False)[0] == old   # the B站 incremental lookup finds it too


def test_2_runs_although_an_unmarked_folder_of_the_current_name_exists(og_tmp):
    """Critique 4: a same-name folder without ``.og_account`` and, elsewhere, the folder that lists the id -> the
    latter; the former is not touched."""
    spec = spec_for(og_tmp)
    plat = og_tmp / "douyin"
    same = plat / "同名"
    same.mkdir(parents=True)
    (same / "20240101_1_1.jpg").write_bytes(b"other person's work")
    mine = mark(plat / "原来的名字", f"douyin:{SEC}")
    got, _ = folder_for(spec, "同名", SEC)
    assert got == mine
    assert names(same) == ["20240101_1_1.jpg"], "the unmarked folder of the current name stays as it was"


def test_2_with_several_folders_the_current_name_then_the_newest_wins(og_tmp):
    """A copied ``.og_account``: the current-name folder first, otherwise the most recently written one."""
    spec = spec_for(og_tmp)
    plat = og_tmp / "douyin"
    a = mark(plat / "甲", f"douyin:{SEC}")
    b = mark(plat / "乙", f"douyin:{SEC}")
    now = time.time()
    os.utime(a, (now - 1000, now - 1000))
    os.utime(b, (now, now))
    assert folder_for(spec, "甲", SEC)[0] == a                    # 1: the current name
    assert folder_for(spec, "丙", SEC)[0] == b                    # 2: the newest
    os.utime(a, (now + 50, now + 50))
    assert folder_for(spec, "丙", SEC)[0] == a


def test_3_folder_hint_claims_an_unmarked_old_folder(og_tmp):
    plat = og_tmp / "douyin"
    old = plat / "旧名字"
    old.mkdir(parents=True)                                       # a v0.11 folder: no .og_account
    taken = mark(plat / "别人的", "douyin:OTHER")
    # an automatic subscription name 「作者 / 列表」: the author part is the folder
    got, em = folder_for(spec_for(og_tmp, hint="旧名字 / 合集_某个合集"), "新名字", SEC)
    assert got == old and keys(old) == {f"douyin:{SEC}"} and not (plat / "新名字").exists()
    assert "按订阅名称认回原来的作者文件夹：旧名字" in em.text()
    # a hint naming a folder that belongs to another account is not taken
    got, _ = folder_for(spec_for(og_tmp, hint="别人的"), "第三个", "SEC3")
    assert got == plat / "第三个" and keys(taken) == {"douyin:OTHER"}
    # a hand-renamed subscription passes no hint: a v0.11 folder of an old name is not found (a new one is made)
    (plat / "更旧的名字").mkdir()
    got, _ = folder_for(spec_for(og_tmp), "又一个名字", "SEC4")
    assert got == plat / "又一个名字" and keys(plat / "更旧的名字") == frozenset()
    # hints that are no plain folder name are ignored
    for bad in ("..", "a\\b", "未知UP主", " / 列表", "x/y"):
        assert accounts.hint_parts(bad)[0] == ""
    assert accounts.hint_parts("作者 / 合集_标题") == ("作者", "合集_标题")
    assert accounts.hint_parts("作者") == ("作者", "")


def test_4_an_unmarked_current_name_folder_is_claimed(og_tmp):
    spec = spec_for(og_tmp, "weibo")
    old = og_tmp / "weibo" / "人民日报"
    old.mkdir(parents=True)
    (old / "20240101_1_1.jpg").write_bytes(b"x")
    assert folder_for(spec, "人民日报", "2803301701")[0] == old
    assert keys(old) == {"weibo:2803301701"}
    text = (old / ACCOUNT_FILE).read_text("utf-8")
    assert text.startswith("# 账号或合集标记") and "请保留" in text and "weibo:2803301701\t人民日报" in text


def test_5_same_name_accounts_share_a_folder(og_tmp):
    spec = spec_for(og_tmp, "bilibili")
    folder = mark(og_tmp / "bilibili" / "小明", "bilibili:1")
    assert folder_for(spec, "小明", "2")[0] == folder
    assert keys(folder) == {"bilibili:1", "bilibili:2"}
    assert folder_for(spec, "小明", "1")[0] == folder and folder_for(spec, "小明", "2")[0] == folder


def test_6_a_new_folder_is_made_and_marked(og_tmp):
    spec = spec_for(og_tmp, "xiaohongshu")
    got, em = folder_for(spec, "新作者", "6537BF67000000000400A948")
    assert got == og_tmp / "xiaohongshu" / "新作者" and got.is_dir() and em.logs == []
    assert keys(got) == {"xiaohongshu:6537bf67000000000400a948"}, "小红书 ids are compared in lower case"


def test_renamed_folder_with_the_old_path_made_again_empty(og_tmp):
    """Critique 4: after a rename the old path came back as an empty folder (someone made it): the next run still
    goes by the id."""
    spec = spec_for(og_tmp)
    plat = og_tmp / "douyin"
    first, _ = folder_for(spec, "作者", SEC)
    (first / "20240101_1_1.jpg").write_bytes(b"x")
    os.rename(first, plat / "我改的名字")
    (plat / "作者").mkdir()
    got, _ = folder_for(spec, "作者", SEC)
    assert got == plat / "我改的名字" and names(plat / "作者") == []


def test_a_dry_run_and_create_false_only_read(og_tmp):
    plat = og_tmp / "douyin"
    old = plat / "v011"
    old.mkdir(parents=True)
    renamed = mark(plat / "改过名", f"douyin:{SEC}")
    index = accounts._index_file(plat)
    for spec, create in ((spec_for(og_tmp, dry=True), True), (spec_for(og_tmp), False)):
        assert folder_for(spec, "v011", "SEC2", create)[0] == old and keys(old) == frozenset()
        assert folder_for(spec, "新的", SEC, create)[0] == renamed
        assert folder_for(spec, "没有", "SEC3", create)[0] == (plat / "没有" if create else None)
        assert names(plat) == ["v011", "改过名"], "no .og_account written, no folder made"
        # a dry run writes nothing at all; a lookup (create=False) may refresh the index cache in %APPDATA%
        assert index.exists() is (not create)
    parent = renamed
    for spec, create in ((spec_for(og_tmp, dry=True), True), (spec_for(og_tmp), False)):
        got = accounts.list_folder(spec, parent, "合集A", "9", create=create)
        assert got == (parent / "合集A" if create else None) and not (parent / "合集A").exists()


def test_read_and_write_errors_fall_back_to_v011(og_tmp, monkeypatch):
    spec = spec_for(og_tmp)
    plat = og_tmp / "douyin"
    # an unreadable .og_account (here: a folder of that name) -> the current-name folder, as in v0.11
    (plat / "作者" / ACCOUNT_FILE).mkdir(parents=True)
    mark(plat / "旧名", f"douyin:{SEC}")
    got, em = folder_for(spec, "作者", SEC)
    assert got == plat / "作者" and "按账号查找作者文件夹失败" in em.text()
    # nothing can be written: a new folder is still made (unmarked), a hint folder is not taken
    real_replace = os.replace

    def refuse(src, dst):
        if str(dst).endswith(ACCOUNT_FILE):
            raise PermissionError(13, "denied")
        return real_replace(src, dst)
    monkeypatch.setattr(accounts.os, "replace", refuse)
    got, _ = folder_for(spec, "全新", "SEC5")
    assert got == plat / "全新" and got.is_dir() and keys(got) == frozenset()
    assert [p.name for p in got.iterdir()] == [], "no temp file is left behind"
    (plat / "提示的").mkdir()
    got, _ = folder_for(spec_for(og_tmp, hint="提示的"), "当前名", "SEC6")
    assert got == plat / "当前名" and keys(plat / "提示的") == frozenset()


def test_fallback_names_are_never_claimed(og_tmp):
    spec = spec_for(og_tmp, "bilibili")
    for name in relocate_fallbacks():
        got, _ = folder_for(spec, name, "123")
        assert got == og_tmp / "bilibili" / name and got.is_dir() and keys(got) == frozenset()
    # a folder of that author that lists the id is still found
    own = mark(og_tmp / "bilibili" / "真名字", "bilibili:123")
    assert folder_for(spec, "未知UP主", "123")[0] == own
    # ... and a fallback folder is never the one found by id, even with a copied .og_account
    mark(og_tmp / "bilibili" / "其他", "bilibili:777")
    assert folder_for(spec, "某人", "777")[0] == og_tmp / "bilibili" / "某人"


def test_the_douyin_placeholder_folder_is_never_claimed(og_tmp):
    """Review: 抖音 names a 合集 / scrolled work without a nickname 「douyin」 (the engine's placeholder, shared by
    every nameless author as in v0.11): never marked, never found by id; the author's own folder is still found."""
    spec = spec_for(og_tmp, "douyin")
    got, _ = folder_for(spec, "douyin", SEC)
    assert got == og_tmp / "douyin" / "douyin" and got.is_dir() and keys(got) == frozenset()
    own = mark(og_tmp / "douyin" / "作者", f"douyin:{SEC}")
    assert folder_for(spec, "douyin", SEC)[0] == own
    mark(og_tmp / "douyin" / "douyin", "douyin:COPIED")                 # a copied .og_account
    assert folder_for(spec, "某人", "COPIED")[0] == og_tmp / "douyin" / "某人"


def relocate_fallbacks() -> tuple:
    from cozone.core.subscriptions import FALLBACK_AUTHORS
    return FALLBACK_AUTHORS


@pytest.mark.parametrize("platform", ["x", "tiktok", "instagram", "threads"])
def test_handle_named_platforms_get_no_og_account(og_tmp, platform):
    spec = spec_for(og_tmp, platform)
    got, _ = folder_for(spec, "nasa", "11939300")
    assert got == og_tmp / platform / "nasa" and keys(got) == frozenset()
    assert accounts.account_key(platform, "11939300") == "" and accounts.list_key(platform, "1") == ""


def test_junk_in_og_account_is_tolerated(og_tmp):
    folder = og_tmp / "douyin" / "作者"
    folder.mkdir(parents=True)
    raw = ("﻿# 注释\r\n\r\ndouyin:A\t作者\r\n这不是一行记录\r\nDOUYIN:B\r\ndouyin:\r\n:x\r\n  douyin:C  \r\n"
           "douyin:D extra words\n").encode("utf-8") + b"\xff\xfe\x00binary\n"
    (folder / ACCOUNT_FILE).write_bytes(raw)
    assert keys(folder) == {"douyin:A", "douyin:C"}
    assert accounts.add_key(folder, "douyin:E", "名字\t带\n换行")
    text = (folder / ACCOUNT_FILE).read_text("utf-8")
    assert keys(folder) == {"douyin:A", "douyin:C", "douyin:E"} and "这不是" not in text
    assert "douyin:E\t名字 带 换行\n" in text
    assert accounts.add_key(folder, "douyin:A") and keys(folder) == {"douyin:A", "douyin:C", "douyin:E"}
    assert (folder / ACCOUNT_FILE).read_text("utf-8") == text, "a key already there is not written again"
    (folder / ACCOUNT_FILE).write_bytes(b"x" * (accounts.MAX_READ * 3))          # a giant junk file: no key, no crash
    assert keys(folder) == frozenset()


def test_list_folders_follow_the_list_id(og_tmp):
    spec = spec_for(og_tmp, "bilibili")
    parent = mark(og_tmp / "bilibili" / UP, f"bilibili:{MID}")
    first = accounts.list_folder(spec, parent, "合集_旧标题", "season:1")
    assert first == parent / "合集_旧标题" and keys(first) == {"bilibili:list:season:1"}
    em = Em()                                   # (the notes below land here: the caller's ``em``)
    assert accounts.list_folder(spec, parent, "合集_新标题", "season:1") == first
    assert not (parent / "合集_新标题").exists()
    assert "合集 / 列表标题已改为「合集_新标题」，继续使用原文件夹 合集_旧标题" in em.text()
    # another list (another id) of the same title shares the folder, a third gets its own
    assert accounts.list_folder(spec, parent, "合集_旧标题", "series:2") == first
    assert keys(first) == {"bilibili:list:season:1", "bilibili:list:series:2"}
    assert accounts.list_folder(spec, parent, "收藏_默认", "fav:3") == parent / "收藏_默认"
    # the list part of a 「作者 / 列表」 hint claims an unmarked v0.11 list folder
    v011 = parent / "合集_更早的标题"
    v011.mkdir()
    hinted = spec_for(og_tmp, "bilibili", hint=f"{UP} / 合集_更早的标题")
    assert accounts.list_folder(hinted, parent, "合集_现在的标题", "season:4") == v011
    assert keys(v011) == {"bilibili:list:season:4"}
    assert "按订阅名称认回原来的合集文件夹：合集_更早的标题" in em.text()


def test_a_list_hint_never_takes_another_lists_folder_over_its_own(og_tmp):
    """Review: v0.11 kept every B站 list of one UP主 under one subscription, so a manual run of list B renamed list A's
    subscription to 「作者 / 合集_B」.  List A's own unmarked folder of the current title wins over that hint; the hint
    still finds a list whose title changed."""
    spec = spec_for(og_tmp, "bilibili", hint=f"{UP} / 合集_B")
    parent = mark(og_tmp / "bilibili" / UP, f"bilibili:{MID}")
    a, b = parent / "合集_A", parent / "合集_B"
    for d in (a, b):
        d.mkdir()
        (d / "20240101_BV1xx_x.mp4").write_bytes(b"x")
    assert accounts.list_folder(spec, parent, "合集_A", "season:1") == a
    assert keys(a) == {"bilibili:list:season:1"} and keys(b) == frozenset()
    # the title of list C changed since v0.11 (no folder of the new title): its hint finds the old folder
    c = parent / "合集_C"
    c.mkdir()
    hinted = spec_for(og_tmp, "bilibili", hint=f"{UP} / 合集_C")
    assert accounts.list_folder(hinted, parent, "合集_C新标题", "season:3") == c
    assert keys(c) == {"bilibili:list:season:3"}


def test_a_list_hint_must_be_a_folder_of_this_list(og_tmp):
    """(final review upgrade-1) A B站 list whose title changed before its first v0.12 run, and whose v0.11
    subscription name is another list's (「UP / 列表_列表B」 for 合集A): the hint folder is no folder of this list -
    another list type, or no videos of this list (the engine's ``owns``) - and is left alone; the unmarked sub-folder
    that holds this list's videos is claimed instead.  A folder the user renamed without the 合集_ prefix is taken by
    its videos."""
    parent = mark(og_tmp / "bilibili" / UP, f"bilibili:{MID}")
    a_items = [{"bvid": f"BV1aaaaaa{i:03d}"} for i in range(3)]
    folders = {"合集_合集A": [it["bvid"] for it in a_items], "列表_列表B": ["BV1bbbbbb000", "BV1bbbbbb001"],
               "合集_合集C": ["BV1cccccc000"]}
    for name, ids in folders.items():
        d = parent / name
        d.mkdir()
        for b in ids:
            (d / f"20250101_{b}_标题.mp4").write_bytes(b"x")
    owns = BLE.list_owner(a_items)
    em = Em()
    for hint in ("列表_列表B", "合集_合集C"):                    # another list type / no video of 合集A
        accounts._reset_for_tests()
        spec = spec_for(og_tmp, "bilibili", hint=f"{UP} / {hint}")
        got = accounts.list_folder(spec, parent, "合集_合集A（新版）", "season:111", owns=owns)
        assert got == parent / "合集_合集A", hint
        assert keys(parent / hint) == frozenset() and keys(got) == {"bilibili:list:season:111"}
        (got / ACCOUNT_FILE).unlink()
    assert "合集文件夹：列表_列表B" not in em.text() and "合集文件夹：合集_合集C" not in em.text()
    assert "按合集里已下载的视频认回原来的合集文件夹：合集_合集A" in em.text()
    assert not (parent / "合集_合集A（新版）").exists()
    # renamed by the user without the prefix: the hint (the subscription's name followed it) is taken by its videos
    os.rename(parent / "合集_合集A", parent / "我的合集")
    spec = spec_for(og_tmp, "bilibili", hint=f"{UP} / 我的合集")
    assert accounts.list_folder(spec, parent, "合集_合集A（新版）", "season:111", owns=owns) == parent / "我的合集"
    # the engine's check: half of the folder's videos (or of the list's) are this list's
    assert owns(parent / "我的合集") and not owns(parent / "列表_列表B") and not owns(parent / "合集_合集C")
    shared = parent / "列表_共享"
    shared.mkdir()
    for b in ["BV1aaaaaa000"] + [f"BV1dddddd{i:03d}" for i in range(5)]:
        (shared / f"20250101_{b}_x.mp4").write_bytes(b"x")
    assert not owns(shared), "one shared video of six is no folder of this list"


def test_a_new_list_never_takes_another_lists_folder_by_shared_videos(og_tmp):
    """(final review folders-2) 列表 and 收藏夹 share videos: a new 列表「全部视频」 (a superset of 列表B) or a new
    收藏B (half of its videos also saved in 收藏A) on its first run - no hint, no folder of its title - took the other
    list's unmarked v0.11 folder and recorded its id there.  Only a 合集 is found by its videos (one video is in one
    合集 at most)."""
    parent = mark(og_tmp / "bilibili" / UP, f"bilibili:{MID}")

    def folder(name: str, ids: list[str]) -> Path:
        d = parent / name
        d.mkdir()
        for b in ids:
            (d / f"20250101_{b}_x.mp4").write_bytes(b"x")
        return d

    every = [f"BV1llllll{i:03d}" for i in range(4)]
    lb = folder("列表_列表B", every[:2])
    fav_a = ["BV1ffffff000", "BV1ffffff001", "BV1ffffff002"]
    fa = folder("收藏_收藏A", fav_a)
    spec = spec_for(og_tmp, "bilibili")                         # a new subscription's first run / a pasted link
    em = Em()
    got = accounts.list_folder(spec, parent, "列表_全部视频", "series:333",
                               owns=BLE.list_owner([{"bvid": b} for b in every]))
    assert got == parent / "列表_全部视频" and keys(got) == {"bilibili:list:series:333"} and keys(lb) == frozenset()
    fav_b = [{"bvid": b} for b in fav_a[:2] + ["BV1gggggg000", "BV1gggggg001"]]
    got = accounts.list_folder(spec, parent, "收藏_收藏B", "fav:555", owns=BLE.list_owner(fav_b))
    assert got == parent / "收藏_收藏B" and keys(fa) == frozenset()
    assert "已下载的视频认回" not in em.text()
    # a 合集 retitled since v0.11 still is
    season = [f"BV1ssssss{i:03d}" for i in range(3)]
    sa = folder("合集_合集A", season)
    got = accounts.list_folder(spec, parent, "合集_合集A（新版）", "season:111",
                               owns=BLE.list_owner([{"bvid": b} for b in season + ["BV1ssssss009"]]))
    assert got == sa and keys(sa) == {"bilibili:list:season:111"}
    assert "按合集里已下载的视频认回原来的合集文件夹：合集_合集A" in em.text()


def test_a_new_season_never_takes_a_folder_renamed_without_its_prefix(og_tmp):
    """(final review regr2 folders-2) A v0.11 列表「全部视频」 folder renamed in the library to 「我的全部视频」 (no
    prefix; 「文件夹改名…」 records no B站 list id, so it stays unmarked) holds the videos of a 合集 of the same UP主
    as well.  The 合集's first run - a new subscription, a pasted link: no hint - took it by those videos and recorded
    its id there; the 列表's next update then downloaded everything again into a new folder.  The search by videos only
    looks at 合集_ folders; a 合集 folder renamed without the prefix is found by its subscription's name."""
    parent = mark(og_tmp / "bilibili" / UP, f"bilibili:{MID}")
    every = [f"BV1aaaaaa{i:03d}" for i in range(6)]
    renamed = parent / "我的全部视频"
    renamed.mkdir()
    for b in every:
        (renamed / f"20250101_{b}_x.mp4").write_bytes(b"x")
    owns = BLE.list_owner([{"bvid": b} for b in every[:3]])          # the 合集甲: 3 of the 列表's videos
    assert owns(renamed), "(the 合集's videos are all there)"
    em = Em()
    got = accounts.list_folder(spec_for(og_tmp, "bilibili"), parent, "合集_合集甲", "season:111", owns=owns)
    assert got == parent / "合集_合集甲" and keys(renamed) == frozenset() and "已下载的视频认回" not in em.text()
    # a 合集 folder the user renamed so: its subscription's name (followed to the new name) finds it
    (got / ACCOUNT_FILE).unlink()
    got.rmdir()
    mine = parent / "我的合集"
    mine.mkdir()
    for b in every[:3]:
        (mine / f"20250101_{b}_x.mp4").write_bytes(b"x")
    hinted = spec_for(og_tmp, "bilibili", hint=f"{UP} / 我的合集")
    assert accounts.list_folder(hinted, parent, "合集_合集甲", "season:111", owns=owns) == mine
    assert keys(mine) == {"bilibili:list:season:111"} and keys(renamed) == frozenset()


def _whole_season(title: str, newest_first: bool = False):
    """A 合集 of every video of the archives fixture (oldest first, or newest first)."""
    arcs = [{"bvid": a["bvid"], "title": a["title"], "pubdate": a["pubdate"], "pic": a["pic"]}
            for a in sorted(TEP.load("bilibili", "space_archives_page1")["archives"], key=lambda a: a["pubdate"])]
    if newest_first:                                            # (a 合集 the UP sorts 倒序)
        arcs.reverse()
    s = TEP.bl_session()
    s.route("/x/polymer/web-space/seasons_archives_list", FakeResponse(200, body={"code": 0, "data": {
        "meta": {"title": title}, "archives": arcs, "page": {"total": len(arcs)}}}))
    return s, arcs


@pytest.mark.parametrize("cut", ["dated", "max_items"])
def test_a_run_of_part_of_a_retitled_list_keeps_its_v011_folder(bl, og_tmp, cut):
    """(final review folders-4) A 合集 retitled since v0.11 whose subscription's name names its v0.11 folder: a run
    that selects part of it - a date range, or 最多 N 个 on a 合集 listed newest first - judged the folder by the new
    videos it selected only (none of them in the folder), refused the hint, marked a new folder of the current title,
    and the next full update downloaded the whole 合集 again into it.  The whole listing decides now, and a listing cut
    at 最多 N 个 that shares no video with the hint folder cannot tell: the hint is taken."""
    s, arcs = _whole_season("合集A（新版）", newest_first=cut == "max_items")
    oldest = sorted(arcs, key=lambda a: a["pubdate"])
    up = mark(og_tmp / "bilibili" / UP, f"bilibili:{MID}")
    old = up / "合集_合集A"                                     # v0.11: the 3 older videos, no .og_account
    old.mkdir()
    for a in oldest[:3]:
        (old / f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4").write_bytes(b"x")
    (old / BLE.DONE_FILE).write_text("".join(f"{a['bvid']} 1\n" for a in oldest[:3]), "utf-8")
    url = f"https://space.bilibili.com/{MID}/lists/111?type=season"
    opts = {"date_from": BLE._date(oldest[3]["pubdate"])} if cut == "dated" else {"max_items": 2}
    eng, spec, em, grabs = bl(og_tmp, url, sess=s, kind="collection", **opts)
    spec.folder_hint = f"{UP} / 合集_合集A"
    eng.run(spec, em)
    assert keys(old) == {"bilibili:list:season:111"} and not (up / "合集_合集A（新版）").exists(), em.text()
    assert len(grabs) == 2
    s, _arcs = _whole_season("合集A（新版）", newest_first=cut == "max_items")
    eng, spec, em, grabs = bl(og_tmp, url, sess=s, kind="collection")      # the next full update
    eng.run(spec, em)
    assert not (up / "合集_合集A（新版）").exists()
    assert not [g for g in grabs if any(a["bvid"] in g for a in oldest[:3])], "the 3 v0.11 videos came again"


@pytest.mark.parametrize("case", ["never", "retitled", "own"])
def test_a_cut_list_run_lists_the_whole_list_before_it_takes_a_hint_folder(bl, og_tmp, case):
    """(final review regr2 folders-4) v0.11 named 列表甲's subscription after 列表乙 (「UP / 列表_列表乙」: one key for
    every list of an UP主) and 列表甲 has no folder of its current title.  A 最多 2 run lists 2 videos, none of them in
    列表乙's folder: it 'could not tell', took the hint and recorded 列表甲's id there for good (the next full update
    put all of 列表甲 into 列表乙's folder).  The whole list is listed once to tell now: 列表乙's folder stays alone.  A
    hint naming 列表甲's own retitled v0.11 folder is still taken."""
    arcs = [{"bvid": a["bvid"], "title": a["title"], "pubdate": a["pubdate"], "pic": a["pic"]}
            for a in TEP.load("bilibili", "space_archives_page1")["archives"]]         # newest first (sort desc)
    s = TEP.bl_session()
    s.route("/x/series/series", FakeResponse(200, body={"code": 0, "data": {"meta": {"name": "甲新标题"}}}))
    s.route("/x/series/archives", lambda m, u, kw: FakeResponse(200, body={"code": 0, "data": {
        "archives": arcs, "page": {"total": len(arcs)}}}))
    up = mark(og_tmp / "bilibili" / UP, f"bilibili:{MID}")
    other = up / "列表_列表乙"                                    # v0.11: 列表乙's 5 videos, no .og_account
    other.mkdir()
    for i in range(5):
        (other / f"20250101_BV1yi{i:07d}_乙.mp4").write_bytes(b"x")
    own = up / "列表_甲旧标题"                                    # v0.11: 列表甲's 3 oldest videos, no .og_account
    if case != "never":
        own.mkdir()
        for a in arcs[2:]:
            (own / f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4").write_bytes(b"x")
    url = f"https://space.bilibili.com/{MID}/lists/222?type=series"
    eng, spec, em, grabs = bl(og_tmp, url, sess=s, kind="collection", max_items=2)
    spec.folder_hint = f"{UP} / {own.name if case == 'own' else other.name}"
    eng.run(spec, em)
    assert keys(other) == frozenset() and sorted(p.name for p in other.iterdir()) == [
        f"20250101_BV1yi{i:07d}_乙.mp4" for i in range(5)], em.text()
    assert "完整列出一次列表" in em.text()
    assert sum("/x/series/archives" in c[1] for c in s.calls) == 2, "the whole list once, on top of the cut one"
    if case == "own":
        assert keys(own) == {"bilibili:list:series:222"} and not (up / "列表_甲新标题").exists(), em.text()
        assert "按订阅名称认回原来的列表文件夹：列表_甲旧标题" in em.text(), "(a 列表, not a 合集)"
    else:
        assert keys(up / "列表_甲新标题") == {"bilibili:list:series:222"}, em.text()


def test_a_name_that_could_not_be_read_marks_no_folder(og_tmp):
    """(final review downloads-1) A B站 合集 task whose name card was refused saves under bilibili/<mid> - unmarked,
    so it never takes the UP主 away from the unmarked v0.11 folder of the nickname: the next run that reads the name
    uses and marks that one (it used to find the marked <mid> folder first and download the whole UP主 again)."""
    spec = spec_for(og_tmp, "bilibili")
    plat = og_tmp / "bilibili"
    nick = plat / UP                                            # v0.11: files, no .og_account
    nick.mkdir(parents=True)
    (nick / "20250101_BV1xxxxxx001_x.mp4").write_bytes(b"x")
    idf, _ = folder_for(spec, MID, MID)                         # the name card refused: the id stands in
    assert idf == plat / MID and idf.is_dir() and keys(idf) == frozenset()
    lst = accounts.list_folder(spec, idf, "合集_标题", "season:7")
    assert keys(lst) == {"bilibili:list:season:7"}, "(the list folder itself is marked)"
    got, _ = folder_for(spec, UP, MID)                          # the profile, the name read
    assert got == nick and keys(nick) == {f"bilibili:{MID}"} and keys(idf) == frozenset()
    # without a nickname folder the id folder is claimed once the name can be read (README: it is kept)
    other = og_tmp / "o2"
    s2 = spec_for(other, "bilibili")
    first, _ = folder_for(s2, MID, MID)
    assert keys(first) == frozenset()
    accounts._reset_for_tests()
    assert folder_for(s2, UP, MID)[0] == first and keys(first) == {f"bilibili:{MID}"}


def test_a_folder_renamed_by_hand_is_not_reported_as_a_renamed_author(og_tmp):
    """Review: after 文件夹改名… (or a rename in Explorer) the author still has the name the folder was claimed with:
    the log says the folder was renamed, not 「作者已改名为」 at every update."""
    spec = spec_for(og_tmp)
    plat = og_tmp / "douyin"
    first, _ = folder_for(spec, "作者", SEC)
    os.rename(first, plat / "我起的名字")
    em = Em()
    assert accounts.author_folder(spec, "作者", SEC) == plat / "我起的名字"
    assert "作者文件夹已改名为「我起的名字」，按账号继续使用" in em.text() and "作者已改名为" not in em.text()
    accounts._reset_for_tests()
    em = Em()
    assert accounts.author_folder(spec, "作者的新昵称", SEC) == plat / "我起的名字"
    assert "作者已改名为 作者的新昵称，继续使用原文件夹 我起的名字" in em.text()
    # a list folder renamed by hand
    lst = accounts.list_folder(spec, plat / "我起的名字", "合集甲", "77")
    os.rename(lst, lst.parent / "我的合集")
    accounts._reset_for_tests()
    em = Em()
    assert accounts.list_folder(spec, plat / "我起的名字", "合集甲", "77") == lst.parent / "我的合集"
    assert "合集 / 列表文件夹已改名为「我的合集」，按合集 id 继续使用" in em.text()
    # a folder claimed through the hint records its own name: the new name of the author is still news
    old = plat / "旧名字"
    old.mkdir()
    accounts._reset_for_tests()
    assert folder_for(spec_for(og_tmp, hint="旧名字"), "新名字", "SEC9")[0] == old
    assert accounts.recorded_name(old, "douyin:SEC9") == "旧名字"
    accounts._reset_for_tests()
    em = Em()
    assert accounts.author_folder(spec, "新名字", "SEC9") == old
    assert "作者已改名为 新名字，继续使用原文件夹 旧名字" in em.text()


# ====================================================================== the library, cleanup and the recycle bin
def test_scan_cleanup_and_recycle_bin_leave_og_account_alone(og_tmp, monkeypatch):
    dl = og_tmp / "dl"
    spec = spec_for(dl)
    folder = accounts.author_folder(spec, "作者", SEC)
    sub = accounts.list_folder(spec, folder, "合集A", "9")
    (folder / "20240101_7001_1.jpg").write_bytes(b"x" * 10)
    (sub / "20240102_7002_1.jpg").write_bytes(b"y" * 10)
    old = time.time() - 400 * 86400
    for f in (folder / ACCOUNT_FILE, sub / ACCOUNT_FILE):
        os.utime(f, (old, old))
    lib = Library(og_tmp / "lib.db")
    try:
        r = lib.scan(dl)
        assert (r["files"], r["items"]) == (2, 2)
        assert not any(ACCOUNT_FILE in p for p in lib.paths_under(str(folder)))
        plan = cleanup.scan(dl, og_tmp / "app")
        assert not any(ACCOUNT_FILE in it.path for c in plan.categories for it in c.items)
        moved: list[str] = []

        def fake_bin(paths):
            for p in paths:
                moved.append(os.path.basename(p))
                os.replace(p, og_tmp / f"bin_{len(moved)}")
            return 0
        monkeypatch.setattr(trash, "_shell_recycle", fake_bin)
        monkeypatch.setattr(trash, "recycle_guard", lambda path, size=None, _cache=None: None)
        res = trash.trash_posts(lib, lib.item_ids())
        assert res["posts"] == 2 and ACCOUNT_FILE not in moved
        assert keys(folder) == {f"douyin:{SEC}"} and keys(sub) == {"douyin:list:9"}
        recs = trash.deleted_records([str(folder), str(sub)])
        assert all(ACCOUNT_FILE not in n for r in recs for n in r["names"])
        assert lib.duplicate_groups() == [] and lib.scan(dl)["files"] == 0
    finally:
        lib.close()


# ====================================================================== the engines (replay doubles)
def _place(folder: Path, arch) -> None:
    for a in arch:
        (folder / f"{BLE._date(a['pubdate'])}_{a['bvid']}_x.mp4").write_bytes(b"x")


def test_bili_up_renamed_next_update_downloads_nothing(bl, og_tmp):
    """test_e2_rename: v0.11 made a new folder and downloaded the whole listing again (5/5), the deleted video
    included."""
    arch = TEP.load("bilibili", "space_archives_page1")["archives"]
    eng, spec, em, grabs = bl(og_tmp, BILI_URL, kind="profile")
    eng.run(spec, em)
    old = og_tmp / "bilibili" / UP
    assert len(grabs) == len(arch) and keys(old) == {f"bilibili:{MID}"}
    _place(old, arch)
    gone = old / f"{BLE._date(arch[0]['pubdate'])}_{arch[0]['bvid']}_x.mp4"
    trash.record_deleted([str(gone)])
    gone.unlink()
    eng, spec, em, grabs = bl(og_tmp, BILI_URL, kind="profile", stop_on_existing=2)
    eng.run(spec, em)
    assert grabs == []
    card = dict(TEP.load("bilibili", "card"), name=UP + "_新名字")
    eng, spec, em, grabs = bl(og_tmp, BILI_URL, kind="profile", stop_on_existing=2, sess=TEP.bl_session(card=card))
    eng.run(spec, em)
    assert grabs == [], "nothing downloaded again, the deleted video included"
    assert names(og_tmp / "bilibili") == [UP] and (old / BLE.DONE_FILE).exists()
    assert f"作者已改名为 {card['name']}，继续使用原文件夹 {UP}" in em.text()
    assert "停止获取更早的投稿" in em.text(), "the incremental stop worked in the original folder"


def test_bili_card_refused_finds_the_folder_by_mid(bl, og_tmp):
    """test_e5: the name card answers -412 and the uploads come from recArchivesByKeywords (no author): v0.11 made
    bilibili/<mid> and listed everything again."""
    arch = TEP.load("bilibili", "space_archives_page1")["archives"]
    eng, spec, em, grabs = bl(og_tmp, BILI_URL, kind="profile")
    eng.run(spec, em)
    old = og_tmp / "bilibili" / UP
    _place(old, arch)
    eng, spec, em, grabs = bl(og_tmp, BILI_URL, kind="profile", stop_on_existing=2,
                              sess=TEP.bl_session(card_code=-412))
    eng.run(spec, em)
    assert grabs == [] and "停止获取更早的投稿" in em.text()
    assert names(og_tmp / "bilibili") == [UP], "no bilibili/<mid> folder"
    assert f"没有读到作者昵称，按账号继续使用原文件夹 {UP}" in em.text()


def _season_session(title: str):
    arch = TEP.load("bilibili", "space_archives_page1")["archives"][:2]
    arcs = [{"bvid": a["bvid"], "title": a["title"], "pubdate": a["pubdate"], "pic": a["pic"]} for a in arch]
    s = TEP.bl_session()
    s.route("/x/polymer/web-space/seasons_archives_list", FakeResponse(200, body={"code": 0, "data": {
        "meta": {"title": title}, "archives": arcs, "page": {"total": len(arcs)}}}))
    return s, arch


def test_bili_collection_title_change_keeps_its_sub_folder(bl, og_tmp):
    url = "https://space.bilibili.com/528182630/lists/111?type=season"
    s, arch = _season_session("合集标题")
    eng, spec, em, grabs = bl(og_tmp, url, sess=s, kind="collection")
    eng.run(spec, em)
    first = og_tmp / "bilibili" / UP / "合集_合集标题"
    assert len(grabs) == 2 and keys(first) == {"bilibili:list:season:111"}
    _place(first, arch)
    s, _ = _season_session("改过的标题")
    eng, spec, em, grabs = bl(og_tmp, url, sess=s, kind="collection")
    eng.run(spec, em)
    assert grabs == [] and names(og_tmp / "bilibili" / UP) == [ACCOUNT_FILE, "合集_合集标题"]
    assert "继续使用原文件夹 合集_合集标题" in em.text()


def test_weibo_renamed_or_nameless_author_keeps_the_folder(wb, og_tmp):
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/u/2803301701", "profile")
    eng.run(spec, em)
    folder = og_tmp / "weibo" / "人民日报"
    assert keys(folder) == {"weibo:2803301701"}
    info = copy.deepcopy(TEP.load("weibo", "profile_info"))
    info["data"]["user"]["screen_name"] = "人民日报新名字"
    show = copy.deepcopy(TEP.load("weibo", "status_show"))
    show["user"]["screen_name"] = "人民日报新名字"
    for url, kind, sess in (("https://weibo.com/u/2803301701", "profile", TEP.wb_session(info=info)),
                            (f"https://weibo.com/2803301701/{show['mblogid']}", "single", TEP.wb_session(show=show)),
                            ("https://weibo.com/u/2803301701", "profile", TEP.wb_session(info={"ok": 0}))):
        eng, spec, em, _ = wb(og_tmp, url, kind, sess=sess)
        eng.run(spec, em)
        dl = TEP.FakeDownloader.instances[-1]
        assert dl.files and {p.parent for _, p, _ in dl.files} == {folder}, (kind, sess)
    assert names(og_tmp / "weibo") == ["人民日报"]


def test_xiaohongshu_renamed_or_nameless_author_keeps_the_folder(run, og_tmp):
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    em, err, _, _ = run(TXE.note_url(TXE.IMG_ID), TXE.pages(h5=TXE.load("h5_note_images")))
    assert err is None and keys(folder) == {f"xiaohongshu:{TXE.USER}"}
    note = copy.deepcopy(TXE.load("h5_note_images"))
    note["noteData"]["data"]["noteData"]["user"]["nickName"] = "改了昵称"
    em, err, _, _ = run(TXE.note_url(TXE.IMG_ID), TXE.pages(h5=note))
    assert err is None and em.files and {Path(p).parent for _, p, _ in em.files} == {folder}
    assert "作者已改名为 改了昵称，继续使用原文件夹 呆猫八条" in em.text()
    for nick in ("又改了昵称", ""):                             # (no nickname on the page: the id stands in)
        st, notes = TXE.open_profile(2)
        st["user"]["userPageData"]["basicInfo"]["nickname"] = nick
        em, err, _, _ = run(TXE.PROFILE_URL, TXE.pages(profile=st, notes=notes), logged_in=True, captions=False)
        assert err is None, err
        assert em.files and {Path(p).parent for _, p, _ in em.files} == {folder}
    assert "没有读到作者昵称" in em.text() and names(og_tmp / "xiaohongshu") == ["呆猫八条"]


def test_douyin_renamed_single_work_keeps_the_folder(dy, og_tmp):
    aw = copy.deepcopy(TEP.load("douyin", "aweme_detail"))
    url = f"https://www.douyin.com/note/{aw['aweme_id']}"
    eng, spec, em, _ = dy(og_tmp, url)
    eng.run(spec, em)
    folder = og_tmp / "douyin" / aw["author"]["nickname"]
    assert keys(folder) == {f"douyin:{aw['author']['sec_uid']}"}
    aw["author"]["nickname"] = "改名后的作者"
    eng, spec, em, _ = dy(og_tmp, url, detail=aw)
    eng.run(spec, em)
    dl = TEP.FakeDownloader.instances[-1]
    assert dl.files and {p.parent for _, p, _ in dl.files} == {folder}
    assert names(og_tmp / "douyin") == [folder.name]


def test_douyin_renamed_profile_lists_into_the_original_folder(og_tmp, monkeypatch, service):
    monkeypatch.setattr(time, "sleep", REAL_SLEEP)       # the in-process signing service's loop must not spin
    r = TDL.run_profile(og_tmp, monkeypatch, service, pages=TDL.api_pages(35, 15), total=50)
    folder = og_tmp / "out" / "douyin" / TDL.NICK
    assert len(r.names) == 50 and keys(folder) == {f"douyin:{TDL.SEC}"}
    TDL.touch(folder, range(50))
    monkeypatch.setattr(TDL, "NICK", "登录测试改名")
    r = TDL.run_profile(og_tmp, monkeypatch, service, pages=TDL.api_pages(35, 15), total=50, stop_on_existing=5)
    assert r.dl.files and {p.parent for p in r.dl.files} == {folder}
    assert names(og_tmp / "out" / "douyin") == [folder.name]
    assert f"作者已改名为 登录测试改名，继续使用原文件夹 {folder.name}" in r.em.text()


def test_douyin_mix_title_change_keeps_its_sub_folder(og_tmp):
    def mix(title):
        eps = [dict(TDS.aw(i), mix_info={"mix_name": title, "mix_id": "9", "statis": {"updated_to_episode": 3}})
               for i in range(3)]
        eng, em, queued = TDS.make_engine(og_tmp, TDS.FakeCl([{"aweme_list": eps, "has_more": 0, "cursor": 0}],
                                                             total=None))
        folders: list[Path] = []
        eng._queue = lambda a, folder: (folders.append(folder), (1, 0))[1]
        eng._mix("9")
        return folders, em
    folders, _ = mix("合集A")
    first = og_tmp / "douyin" / "测试用户" / "合集A"
    assert set(folders) == {first} and keys(first) == {"douyin:list:9"}
    folders, em = mix("合集A（第二季）")
    assert set(folders) == {first} and not (og_tmp / "douyin" / "测试用户" / "合集A（第二季）").exists()
    assert "继续使用原文件夹 合集A" in em.text()


# ====================================================================== which router ids the folders record (e7)
@pytest.mark.parametrize("url,author_key,list_key", [
    ("https://www.douyin.com/user/MS4wLjABAAAAabcdefghijklmnopqrstuvwxyz0123456789ABCDEF",
     "douyin:MS4wLjABAAAAabcdefghijklmnopqrstuvwxyz0123456789ABCDEF", ""),
    ("https://space.bilibili.com/528182630", "bilibili:528182630", ""),
    ("https://space.bilibili.com/528182630/lists/123456?type=season", "bilibili:528182630",
     "bilibili:list:season:123456"),
    ("https://space.bilibili.com/528182630/favlist?fid=444", "bilibili:528182630", "bilibili:list:fav:444"),
    ("https://weibo.com/u/1234567890", "weibo:1234567890", ""),
    ("https://www.xiaohongshu.com/user/profile/5f0000000000000000000001?xsec_token=AAA&xsec_source=pc_note",
     "xiaohongshu:5f0000000000000000000001", ""),
    ("https://x.com/nasa", "", ""), ("https://www.tiktok.com/@nasa", "", ""),
    ("https://www.instagram.com/nasa/", "", ""), ("https://www.threads.net/@nasa", "", ""),
])
def test_router_ids_are_the_ids_the_folders_record(url, author_key, list_key):
    """What the engines pass as ``account`` for these links is the router's ident (the 微博 /n/<name> and custom
    links name no uid: the engine resolves it first); the list id of a B站 list is the router's ``list_id``."""
    r = classify(url)
    assert accounts.account_key(r.platform.value, r.ident) == author_key
    assert accounts.list_key(r.platform.value, r.list_id) == list_key


# ====================================================================== lookup cost (e9)
N_FOLDERS = int(os.environ.get("OG_ACCOUNTS_N", "2000"))


def _ms(fn, reps: int) -> float:
    best = None
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        dt = (time.perf_counter() - t0) * 1000
        best = dt if best is None else min(best, dt)
    return best


def test_lookup_cost_over_2000_author_folders(og_tmp):
    plat = og_tmp / "douyin"
    sec = [f"MS4wLjABAAAA{i:040d}" for i in range(N_FOLDERS)]
    for i in range(N_FOLDERS):
        d = plat / f"作者{i:04d}"
        d.mkdir(parents=True)
        (d / ACCOUNT_FILE).write_text(f"douyin:{sec[i]}\t作者{i:04d}\n", "utf-8")
    spec = spec_for(og_tmp)
    hit = _ms(lambda: accounts.author_folder(spec, "作者0001", sec[1]), 30)
    accounts.author_folder(spec, "某人", "MS4wLjABAAAAnew", create=False)        # first miss: every file read once
    index = accounts._index_file(plat)
    assert index.is_file() and len(json.loads(index.read_text("utf-8"))["folders"]) == N_FOLDERS

    def miss():
        accounts.forget_index()                      # a new task is a new process: the index comes from disk
        assert accounts.author_folder(spec, "某人", "MS4wLjABAAAAnew", create=False) is None
    cached = _ms(miss, 5)
    print(f"\n    [accounts N={N_FOLDERS}] current-name hit {hit:.3f} ms, miss (index) {cached:.1f} ms")
    assert hit < 1.0 and cached < 200.0
    # the index is only a shortcut: renamed, copied and broken entries are read again
    os.rename(plat / "作者0042", plat / "改了名字")
    assert accounts.author_folder(spec, "作者0042", sec[42], create=False) == plat / "改了名字"
    (plat / "复制品").mkdir()
    (plat / "复制品" / ACCOUNT_FILE).write_text(f"douyin:{sec[7]}\n", "utf-8")
    assert accounts.author_folder(spec, "作者0007", sec[7]) == plat / "作者0007"            # 1: current name
    (plat / "作者0009" / ACCOUNT_FILE).write_text("douyin:SOMEONE_ELSE\n", "utf-8")
    accounts.forget_index()
    assert accounts.author_folder(spec, "另一个名字", sec[9], create=False) is None
    index.write_text("{not json", "utf-8")
    accounts.forget_index()
    k = 1234 % N_FOLDERS
    assert accounts.author_folder(spec, "随便", sec[k], create=False) == plat / f"作者{k:04d}"


# ====================================================================== 文件夹改名 waits for running tasks
def test_rename_is_refused_while_a_task_of_the_platform_has_no_folder_yet(og_tmp):
    """Critique 4 (with the claim order): a running 抖音 task whose folder is not known yet may be about to write
    into the folder - the rename waits; nothing on disk or in the library changes."""
    spec = spec_for(og_tmp)
    folder, _ = folder_for(spec, "作者", SEC)
    (folder / "20240101_1_1.jpg").write_bytes(b"x")
    lib = Library(og_tmp / "lib.db")
    try:
        lib.scan(og_tmp)
        before = lib.search(limit=10)
        ok, msg = relocate.rename_folder(lib, folder, folder.parent / "新名字", lambda: [("douyin", "")])
        assert not ok and "还不知道它会保存到哪个文件夹" in msg
        assert folder.is_dir() and not (folder.parent / "新名字").exists() and lib.search(limit=10) == before
        ok, msg = relocate.rename_folder(lib, folder, folder.parent / "新名字", lambda: [("weibo", "")])
        assert ok, msg
        assert folder_for(spec, "作者", SEC)[0] == folder.parent / "新名字", "found by the id after the rename"
    finally:
        lib.close()
