"""v0.13 收藏不怕丢 (core/userdata.py + the user-data queries of core/library.py), no GUI.

* export / import round trip on a real tree: ★ / 标签 / 「新」 / 下载时间 come back into an index rebuilt from the
  disk; an import only adds; Instagram / Threads (ids cut at an "_") and dateless / short ids need a shared file name;
  a work in two folders goes back to the copy in the same folder.
* daily snapshots under app_dir()/userdata with a fake clock: one per day, the newest 7 kept, nothing written (and
  nothing pushed out) while the library has nothing to keep; ``daily`` is cheap within a day.
* the 50 000-post index of plan013_library/exp1_lib_scale.py (ported generator, same seeds): 4 397 posts with user
  data, export about 1 MB, all 4 397 matched after the user data was wiped (``OG_USERDATA_N`` makes it smaller).
* 一键恢复's core steps on a garbage file, a page overwritten with 0xFF and a leftover WAL: renamed (never deleted),
  rebuilt, the newest snapshot put back.  A locked file is no damage and is never renamed.
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import time
from pathlib import Path

import pytest

from cozone.core import settings
from cozone.core import userdata as U
from cozone.core.library import Library
from cozone.engines.base import write_caption


@pytest.fixture(autouse=True)
def _fresh_day():
    U._reset_for_tests()
    yield
    U._reset_for_tests()


def tree(root: Path) -> Path:
    dl = root / "dl"
    files = {
        ("douyin", "作者A"): ["20240101_7001_1.jpg", "20240101_7001_2.jpg", "20240202_7002_1.mp4"],
        ("x", "nasa"): ["20240303_1777000000000000001_1.jpg"],
        ("instagram", "a"): ["20240404_AB_x1_1.jpg"],          # shortcode "AB_x1": parse_stem keeps "AB"
        ("instagram", "b"): ["20240404_AB_y2_1.jpg"],          # another post, the same "AB" + date
        ("weibo", "某人"): ["cover.jpg"],                       # no date in the name
    }
    for (p, a), names in files.items():
        d = dl / p / a
        d.mkdir(parents=True)
        for n in names:
            (d / n).write_bytes(b"x" * 100)
    write_caption(dl / "douyin" / "作者A", "20240101_7001", platform="douyin", author="作者A", date="20240101",
                  url="https://www.douyin.com/video/7001", text="同一个作品")
    return dl


def ids(lib: Library) -> dict[str, int]:
    return {f"{r['platform']}/{os.path.basename(r['folder'])}/{r['work_id']}": r["id"] for r in lib.search(limit=100)}


def state(lib: Library) -> dict:
    c = lib._conn()
    by_id = {v: k for k, v in ids(lib).items()}
    out = {}
    for r in c.execute("SELECT id, favorite, is_new, new_src, added_at FROM items"):
        out[by_id[r["id"]]] = (r["favorite"], r["is_new"], r["new_src"], round(r["added_at"], 1),
                               tuple(lib.tags_of(r["id"])))
    return out


def decorate(lib: Library) -> dict[str, int]:
    k = ids(lib)
    lib.set_favorite([k["douyin/作者A/7001"], k["instagram/a/AB"], k["weibo/某人/cover"]], True)
    lib.add_tags([k["douyin/作者A/7001"], k["x/nasa/1777000000000000001"]], "旅行, 风景")
    lib.mark_new([k["x/nasa/1777000000000000001"]], src="x:profile:nasa")
    with lib._wlock:
        lib._conn().execute("UPDATE items SET added_at = 1000000000 + id")
        lib._conn().commit()
    lib.revision += 1
    return k


def test_export_and_import_bring_the_user_data_back_into_a_rebuilt_index(og_tmp, fresh_appdata):
    dl = tree(og_tmp)
    lib = Library(og_tmp / "a.db")
    lib.scan(dl)
    decorate(lib)
    want = state(lib)
    out = og_tmp / "收藏与标签.json"
    c = U.export(lib, out, root=str(dl))
    assert c == {"posts": 4, "favorites": 3, "tagged": 2, "new": 1}
    data = json.loads(out.read_text("utf-8"))
    assert data["format"] == U.FORMAT and data["version"] == U.VERSION and data["root"] == str(dl)
    e = next(p for p in data["posts"] if p["w"] == "7001")
    assert e["f"] == os.path.join("douyin", "作者A") and e["n"] == ["20240101_7001_1.jpg", "20240101_7001_2.jpg"]
    assert e["fav"] == 1 and e["tags"] == ["旅行", "风景"] and "new" not in e
    lib.close()
    fresh = Library(og_tmp / "b.db")                       # 重建索引 into a new index: no ★ / 标签 / 新
    fresh.scan(dl)
    assert fresh.count(favorite=True) == 0 and fresh.all_tags() == []
    res = U.import_file(fresh, out)
    assert res == {"entries": 4, "matched": 4, "posts": 4, "missed": 0}
    got = state(fresh)
    for k, (fav, new, src, at, tags) in want.items():
        g = got[k]
        assert g[0] == fav and g[1] == new and g[2] == src and g[4] == tags, (k, g, want[k])
        if fav or new or tags:
            assert g[3] == at, "the 下载时间 of a post with user data comes back"
    assert got["instagram/b/AB"][0] == 0, "the other post with the same cut id shares no file name"
    assert U.summary(res, "「收藏与标签.json」") == "从「收藏与标签.json」接回了 4 个作品的收藏 / 标签 / 新"
    # importing again changes nothing, and an import never takes anything away
    again = U.import_file(fresh, out)
    assert again["posts"] == 0 and again["matched"] == 4
    assert U.summary(again, "「收藏与标签.json」") == "「收藏与标签.json」里的 4 个作品的收藏 / 标签 / 新都已在资料库里"
    k = ids(fresh)
    fresh.set_favorite([k["douyin/作者A/7002"]], True)
    fresh.add_tags([k["douyin/作者A/7001"]], "新标签")
    with fresh._wlock:                                          # (downloaded earlier than the exported time says)
        fresh._conn().execute("UPDATE items SET added_at = 5 WHERE id = ?", (k["douyin/作者A/7001"],))
        fresh._conn().commit()
    fresh.revision += 1
    U.import_file(fresh, out)
    assert fresh.count(favorite=True) == 4 and fresh.tags_of(k["douyin/作者A/7001"]) == ["新标签", "旅行", "风景"]
    assert state(fresh)["douyin/作者A/7001"][3] == 5.0, "only an earlier 下载时间 is taken"
    fresh.close()


def test_a_work_in_two_folders_goes_back_to_the_copy_it_came_from(og_tmp, fresh_appdata):
    """The same work in 作者A and 作者A_旧 (a rename pair): only the copy in the same folder gets its ★; after the
    author folder was renamed (no copy in that folder any more) every copy gets it."""
    dl = og_tmp / "dl"
    for name in ("作者A", "作者A_旧"):
        (dl / "douyin" / name).mkdir(parents=True)
        (dl / "douyin" / name / "20240101_7001_1.jpg").write_bytes(b"x" * 10)
    lib = Library(og_tmp / "two.db")
    lib.scan(dl)
    k = ids(lib)
    lib.set_favorite([k["douyin/作者A/7001"]], True)
    data = U.collect(lib, root=str(dl))
    lib.set_favorite([k["douyin/作者A/7001"]], False)
    assert U.apply(lib, data)["posts"] == 1
    assert [r["folder"] for r in lib.search(favorite=True)] == [str(dl / "douyin" / "作者A")]
    lib.set_favorite([k["douyin/作者A/7001"]], False)
    data["posts"][0]["f"] = os.path.join("douyin", "改过名")
    assert U.apply(lib, data)["posts"] == 2 and lib.count(favorite=True) == 2
    lib.close()


def test_cut_instagram_ids_and_dateless_names_need_a_shared_file_name(og_tmp, fresh_appdata):
    """Two Instagram posts whose shortcodes ("AB_x1" / "AB_y2") parse_stem cuts to the same "AB": with the author
    folders renamed since (the folder rule cannot tell), only the post sharing a file name gets the ★; a dateless name
    too."""
    dl = tree(og_tmp)
    for a, code in (("c", "ABCD_x1"), ("d", "ABCD_y2")):       # cut to "ABCD": long enough for the short-id rule
        (dl / "instagram" / a).mkdir()
        (dl / "instagram" / a / f"20240505_{code}_1.jpg").write_bytes(b"x" * 100)
    lib = Library(og_tmp / "ig.db")
    lib.scan(dl)
    k = ids(lib)
    stars = [k["instagram/a/AB"], k["instagram/c/ABCD"], k["weibo/某人/cover"]]
    lib.set_favorite(stars, True)
    data = U.collect(lib, root=str(dl))
    lib.set_favorite(stars, False)
    for p in data["posts"]:
        p["f"] = os.path.join(p["p"], "改过名")                    # no folder matches any more
    res = U.apply(lib, data)
    assert res["posts"] == 3 and res["matched"] == 3
    starred = {r["folder"] for r in lib.search(favorite=True)}
    assert starred == {str(dl / "instagram" / "a"), str(dl / "instagram" / "c"), str(dl / "weibo" / "某人")}
    for p in data["posts"]:
        p["n"] = ["something_else.jpg"]
    lib.set_favorite(lib.item_ids(), False)
    assert U.apply(lib, data) == {"entries": 3, "matched": 0, "posts": 0, "missed": 3}, "no shared name: no match"
    lib.close()


def test_daily_snapshots_rotate_with_a_fake_clock(og_tmp, fresh_appdata):
    dl = tree(og_tmp)
    lib = Library(og_tmp / "s.db")
    lib.scan(dl)
    t0 = time.mktime((2026, 11, 1, 9, 0, 0, 0, 0, -1))
    assert U.snapshot(lib, now=t0) is None and U.snapshots() == [], "nothing to keep: nothing written"
    decorate(lib)
    for day in range(10):
        p = U.snapshot(lib, now=t0 + day * 86400)
        assert p is not None and p.parent == settings.app_dir() / "userdata"
    days = [d for d, _p in U.snapshots()]
    assert days == [time.strftime("%Y%m%d", time.localtime(t0 + d * 86400)) for d in range(9, 2, -1)], days
    assert len(days) == U.KEEP
    (settings.app_dir() / "userdata" / "notes.txt").write_text("mine", "utf-8")
    U.snapshot(lib, now=t0 + 10 * 86400)
    assert (settings.app_dir() / "userdata" / "notes.txt").is_file(), "only its own files are removed"
    day, data = U.newest()
    assert day == time.strftime("%Y-%m-%d", time.localtime(t0 + 10 * 86400)) and U.counts(data)["posts"] == 4
    # an index that started over (nothing to keep) never pushes the good snapshots out
    with lib._wlock:
        lib._conn().execute("UPDATE items SET favorite = 0, is_new = 0")
        lib._conn().execute("DELETE FROM tags")
        lib._conn().commit()
    lib.revision += 1
    for day in range(11, 20):
        assert U.snapshot(lib, now=t0 + day * 86400) is None
    assert len(U.snapshots()) == U.KEEP and U.counts(U.newest()[1])["posts"] == 4
    lib.close()


def test_daily_takes_one_snapshot_a_day_and_never_raises(og_tmp, fresh_appdata, monkeypatch):
    dl = tree(og_tmp)
    lib = Library(og_tmp / "d.db")
    lib.scan(dl)
    decorate(lib)
    t0 = time.mktime((2026, 11, 5, 8, 0, 0, 0, 0, -1))
    p = U.daily(lib, now=t0, root=str(dl))
    assert p is not None and p.name == "userdata-20261105.json"
    mtime = p.stat().st_mtime_ns
    calls = []
    real = lib.user_data
    monkeypatch.setattr(lib, "user_data", lambda: calls.append(1) or real())
    for m in range(1, 600):                                       # every minute until 18:00
        assert U.daily(lib, now=t0 + m * 60) is None
    assert calls == [] and p.stat().st_mtime_ns == mtime, "within a day: no query, no file work"
    U._reset_for_tests()                                          # (a restart the same day)
    assert U.daily(lib, now=t0 + 3600) is None and calls == [], "today's file is there"
    assert U.daily(lib, now=t0 + 86400) is not None and len(calls) == 1
    assert U.daily(None, now=t0 + 2 * 86400) is None

    def broken():
        raise sqlite3.DatabaseError("database disk image is malformed")
    monkeypatch.setattr(lib, "user_data", broken)
    assert U.daily(lib, now=t0 + 3 * 86400) is None, "never raises"
    lib.close()


def test_load_refuses_what_it_did_not_write(og_tmp):
    bad = og_tmp / "bad.json"
    for content in (b"\x00\x01garbage", b"[1, 2]", json.dumps({"format": "x", "posts": []}).encode()):
        bad.write_bytes(content)
        with pytest.raises(U.UserDataError):
            U.load(bad)
    bad.write_text(json.dumps({"format": U.FORMAT, "version": U.VERSION + 1, "posts": []}), "utf-8")
    with pytest.raises(U.UserDataError, match="较新版本"):
        U.load(bad)
    with pytest.raises(U.UserDataError):
        U.load(og_tmp / "missing.json")
    bad.write_text("\ufeff" + json.dumps({"format": U.FORMAT, "version": 1, "posts": [{"x": 1}, {"p": "x"}]}),
                   "utf-8")
    assert U.counts(U.load(bad))["posts"] == 2, "a BOM is fine"
    lib = Library(og_tmp / "e.db")
    assert U.apply(lib, U.load(bad)) == {"entries": 0, "matched": 0, "posts": 0, "missed": 0}, "junk entries skipped"
    # edited by hand: a version that is no number is refused like any foreign file, odd values skip their entry
    for version in ("abc", [1]):
        bad.write_text(json.dumps({"format": U.FORMAT, "version": version, "posts": []}), "utf-8")
        with pytest.raises(U.UserDataError):
            U.load(bad)
    odd = {"posts": [{"p": "x", "w": "1", "at": "abc"}, {"p": "x", "w": "2", "n": 5}, {"p": "x", "w": "3"}]}
    assert U.apply(lib, odd) == {"entries": 2, "matched": 0, "posts": 0, "missed": 2}, "only the bad 「at」 is skipped"
    lib.close()


def test_an_export_from_a_download_folder_at_a_drive_root_keeps_relative_folders(og_tmp, fresh_appdata):
    if os.name != "nt":
        pytest.skip("drive letters")
    lib = Library(og_tmp / "root.db")
    c = lib._conn()
    with lib._wlock, c:
        c.execute("INSERT INTO items(id, platform, author, work_id, date, folder, added_at, favorite) "
                  "VALUES (1, 'douyin', '作者A', '7001', '20240101', 'Z:\\douyin\\作者A', 5, 1)")
        c.execute("INSERT INTO files(item_id, path, size, ext, kind) "
                  "VALUES (1, 'Z:\\douyin\\作者A\\20240101_7001_1.jpg', 1, '.jpg', 'image')")
    lib.revision += 1
    for root in ("Z:\\", "z:", "Z:\\\\"):
        assert [p["f"] for p in U.collect(lib, root=root)["posts"]] == ["douyin\\作者A"], root
    lib.close()


# ====================================================================== the 50 000-post index of E1
N = int(os.environ.get("OG_USERDATA_N", "50000"))
E1_PLATFORMS = ["instagram", "x", "weibo", "bilibili", "douyin", "tiktok", "threads"]
E1_ZH = ("火箭 发射 成功 月球 照片 今天 分享 日常 旅行 美食 风景 小猫 小狗 "
         "音乐 电影 读书 健身 工作 周末 城市 夜景 海边 雪山 樱花").split()
E1_EN = ("launch rocket moon photo daily travel food view cat dog music movie book gym work weekend "
         "city night sea snow").split()
E1_ROOT = "D:\\Downloads\\OmniGrab"


def e1_build(path: Path, n: int, seed: int = 7):
    """plan013_library/exp1_lib_scale.build (same seed: the same index)."""
    rnd = random.Random(seed)
    lib = Library(path)
    c = lib._conn()
    n_authors = max(10, n // 25)
    authors = [f"user_{i:05d}" if i % 3 else f"作者{i}" for i in range(n_authors)]
    weights = [1.0 / (i + 1) ** 0.8 for i in range(n_authors)]
    plat_of = {a: rnd.choice(E1_PLATFORMS) for a in authors}
    coll_of = {a: f"合集_{a}_精选" for a in authors if plat_of[a] in ("bilibili", "douyin") and rnd.random() < 0.3}
    items, files, meta = [], [], []
    fid = 0
    now = time.time()
    for i in range(n):
        a = rnd.choices(authors, weights)[0]
        p = plat_of[a]
        date = f"{2022 + rnd.randrange(4)}{1 + rnd.randrange(12):02d}{1 + rnd.randrange(28):02d}"
        if p in ("x", "douyin", "tiktok"):
            wid = f"{rnd.randrange(10 ** 12):012d}"
        else:
            wid = "".join(rnd.choices("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", k=11))
        cap = ("".join(rnd.choices(E1_ZH, k=rnd.randrange(2, 9))) + " "
               + " ".join(rnd.choices(E1_EN, k=rnd.randrange(0, 6))))
        folder = f"{E1_ROOT}\\{p}\\{a}"
        author_col = a
        if a in coll_of and rnd.random() < 0.4:
            folder += "\\" + coll_of[a]
            author_col = coll_of[a]
        added = now - rnd.random() * 86400 * 400
        items.append((i + 1, p, author_col, wid, date, f"https://{p}.com/{a}/status/{wid}", cap.strip(), folder, added))
        names = []
        for k in range(rnd.choices([1, 2, 3, 4, 6, 10], [30, 22, 18, 14, 10, 6])[0]):
            fid += 1
            ext = rnd.choice([".jpg", ".jpg", ".jpg", ".mp4", ".png", ".webp"])
            kind = "video" if ext == ".mp4" else "image"
            size = rnd.randrange(20_000, 8_000_000) if kind == "image" else rnd.randrange(500_000, 300_000_000)
            name = f"{date}_{wid}_{k + 1}{ext}"
            names.append(name)
            files.append((fid, i + 1, f"{folder}\\{name}", size, ext, kind, now))
        meta.append((i + 1, p, a, folder, date, wid, names))
    with lib._wlock, c:
        c.executemany("INSERT INTO items(id, platform, author, work_id, date, url, caption, folder, added_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", items)
        c.executemany("INSERT INTO files(id, item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?,?)", files)
    lib.revision += 1
    return lib, meta, plat_of


def e1_seed_user_data(lib: Library, seed: int = 11) -> None:
    rnd = random.Random(seed)
    c = lib._conn()
    all_ids = [r[0] for r in c.execute("SELECT id FROM items")]
    favs = rnd.sample(all_ids, max(1, len(all_ids) // 50))
    tagged = rnd.sample(all_ids, max(1, len(all_ids) * 6 // 100))
    tags = ["旅行", "风景", "美食", "收藏夹A", "work", "猫"]
    pairs = {(i, t) for i in tagged for t in rnd.sample(tags, rnd.randrange(1, 4))}
    new = rnd.sample(all_ids, max(1, len(all_ids) // 100))
    with lib._wlock, c:
        c.executemany("UPDATE items SET favorite=1 WHERE id=?", [(i,) for i in favs])
        c.executemany("INSERT OR IGNORE INTO tags(item_id, tag) VALUES (?,?)", sorted(pairs))
        c.executemany("UPDATE items SET is_new=1, new_src='douyin:profile:x' WHERE id=?", [(i,) for i in new])
    lib.revision += 1


def e1_rename_pairs(lib: Library, meta, plat_of, n_pairs: int = 40, seed: int = 5) -> None:
    rnd = random.Random(seed)
    c = lib._conn()
    by_author: dict[str, list] = {}
    for m in meta:
        if m[1] in ("douyin", "bilibili", "weibo") and "合集_" not in m[3]:
            by_author.setdefault(m[2], []).append(m)
    cands = [a for a, ms in by_author.items() if len(ms) >= 5]
    rnd.shuffle(cands)
    nid = int(c.execute("SELECT MAX(id) FROM items").fetchone()[0]) + 1
    fid = int(c.execute("SELECT MAX(id) FROM files").fetchone()[0]) + 1
    items, files = [], []
    for a in cands[:n_pairs]:
        p = plat_of[a]
        old = f"{E1_ROOT}\\{p}\\{a}_旧昵称"
        for (_iid, _p, _a, _folder, date, wid, names) in by_author[a]:
            if rnd.random() < 0.85:
                items.append((nid, p, a + "_旧昵称", wid, date, "", "", old, time.time() - 86400 * 500))
                for nm in names:
                    files.append((fid, nid, f"{old}\\{nm}", 1_000_000, os.path.splitext(nm)[1], "image", 0))
                    fid += 1
                nid += 1
        for _k in range(rnd.randrange(0, 4)):
            wid = f"OLD{rnd.randrange(10 ** 9):09d}"
            items.append((nid, p, a + "_旧昵称", wid, "20210101", "", "", old, time.time() - 86400 * 900))
            files.append((fid, nid, f"{old}\\20210101_{wid}_1.jpg", 500_000, ".jpg", "image", 0))
            fid += 1
            nid += 1
    with lib._wlock, c:
        c.executemany("INSERT INTO items(id, platform, author, work_id, date, url, caption, folder, added_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", items)
        c.executemany("INSERT INTO files(id, item_id, path, size, ext, kind, mtime) VALUES (?,?,?,?,?,?,?)", files)
    lib.revision += 1


def _user_rows(lib: Library) -> dict:
    c = lib._conn()
    tags: dict[int, set] = {}
    for iid, t in c.execute("SELECT item_id, tag FROM tags"):
        tags.setdefault(iid, set()).add(t)
    return {r[0]: (r[1], r[2], r[3], round(r[4], 1), frozenset(tags.get(r[0], ())))
            for r in c.execute("SELECT id, favorite, is_new, new_src, added_at FROM items WHERE favorite = 1 OR "
                               "is_new = 1 OR id IN (SELECT item_id FROM tags)")}


def test_e1_export_wipe_import_at_50000_posts(og_tmp, fresh_appdata):
    t0 = time.perf_counter()
    lib, meta, plat_of = e1_build(og_tmp / "e1.db", N)
    e1_seed_user_data(lib)
    e1_rename_pairs(lib, meta, plat_of)
    print(f"\n    [userdata N={N}] generated in {time.perf_counter() - t0:.1f} s")
    want = _user_rows(lib)
    if N == 50000:
        assert len(want) == 4397, "the E1 index: 1 000 ★, 3 000 tagged, 500 新"
    t0 = time.perf_counter()
    data = U.collect(lib, root=E1_ROOT)
    ms = (time.perf_counter() - t0) * 1000
    out = og_tmp / "e1.json"
    U._write(out, data)
    size = out.stat().st_size
    print(f"    collect {ms:.0f} ms, {len(data['posts'])} posts, {size / 1e6:.2f} MB")
    assert len(data["posts"]) == len(want) and ms < 1500 and size < 2_000_000
    c = lib._conn()
    with lib._wlock, c:
        c.execute("UPDATE items SET favorite = 0, is_new = 0, new_src = '', added_at = ?", (time.time(),))
        c.execute("DELETE FROM tags")
    lib.revision += 1
    assert _user_rows(lib) == {}
    t0 = time.perf_counter()
    res = U.import_file(lib, out)
    ms = (time.perf_counter() - t0) * 1000
    print(f"    import {ms:.0f} ms: {res}")
    assert res["matched"] == res["entries"] == len(want) and res["missed"] == 0 and ms < 5000
    got = _user_rows(lib)
    assert {i: v for i, v in got.items() if i in want} == want, "every post got its ★ / 标签 / 新 / 下载时间 back"
    assert set(got) == set(want), "and no copy in another folder got them"
    lib.close()


# ====================================================================== 一键恢复 (core steps)
def _damaged(kind: str, path: Path, dl: Path) -> None:
    if kind == "garbage":
        path.write_bytes(b"this is not a database at all " * 200)
        return
    lib = Library(path)
    lib.scan(dl)
    lib.close()
    if kind == "page":
        data = bytearray(path.read_bytes())
        page = 4096
        data[2 * page:3 * page] = b"\xff" * page                  # one b-tree page overwritten
        path.write_bytes(bytes(data))
    elif kind == "wal":
        Path(str(path) + "-wal").write_bytes(b"\x37\x7f\x06\x82" + b"\x00" * 60 + b"junk" * 500)


@pytest.mark.parametrize("kind", ["garbage", "page"])
def test_restore_sets_the_damaged_index_aside_and_puts_the_snapshot_back(og_tmp, fresh_appdata, kind):
    dl = tree(og_tmp)
    good = Library(og_tmp / "good.db")
    good.scan(dl)
    decorate(good)
    assert U.snapshot(good, now=time.mktime((2026, 11, 4, 9, 0, 0, 0, 0, -1)), root=str(dl)) is not None
    want = state(good)
    good.close()
    path = settings.app_dir() / "library.db"
    _damaged(kind, path, dl)
    raw = path.read_bytes()
    assert U.problem(path), "damage found"
    res = U.restore_library(path, str(dl), lambda p: Library(p))
    moved = Path(res["moved"])
    assert moved.name.startswith(U.DAMAGED_PREFIX) and moved.read_bytes() == raw, "renamed, never deleted"
    lib = res["lib"]
    try:
        assert U.problem(path) == "" and lib.quick_check() == "ok"
        assert res["snapshot"] == "2026-11-04" and res["applied"]["posts"] == 4
        assert res["text"] == "从 2026-11-04 的快照接回了 4 个作品的收藏 / 标签 / 新"
        got = state(lib)
        assert {k: v[:3] + v[4:] for k, v in got.items()} == {k: v[:3] + v[4:] for k, v in want.items()}
        assert not [p.name for p in path.parent.iterdir() if U.RESTORING in p.name], "no new index left aside"
    finally:
        lib.close()


def test_a_restore_that_is_stopped_or_fails_changes_nothing(og_tmp, fresh_appdata, monkeypatch):
    """The program quits during the rebuild (stop), the rebuild fails, the damaged file is locked: the damaged file
    stays where it was, byte for byte (the next start offers 一键恢复 again), nothing is set aside and the unfinished
    new index is gone.  A later restore then works."""
    dl = tree(og_tmp)
    good = Library(og_tmp / "good.db")
    good.scan(dl)
    decorate(good)
    assert U.snapshot(good, now=time.mktime((2026, 11, 4, 9, 0, 0, 0, 0, -1)), root=str(dl)) is not None
    good.close()
    path = settings.app_dir() / "library.db"
    _damaged("garbage", path, dl)
    raw = path.read_bytes()

    def untouched() -> None:
        assert path.read_bytes() == raw
        left = sorted(p.name for p in path.parent.iterdir() if p.name.startswith("library"))
        assert left == ["library.db"], left
    seen = []

    def stop() -> bool:
        seen.append(1)
        return len(seen) > 2                                      # (a few files in)
    with pytest.raises(U.RestoreStopped):
        U.restore_library(path, str(dl), lambda p: Library(p), stop=stop)
    untouched()
    real_scan = Library.scan

    def broken_scan(self, *a, **k):
        real_scan(self, *a, **k)
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(Library, "scan", broken_scan)
    with pytest.raises(sqlite3.OperationalError):
        U.restore_library(path, str(dl), lambda p: Library(p))
    untouched()
    monkeypatch.setattr(Library, "scan", real_scan)
    (path.parent / ("library.db" + U.RESTORING)).write_bytes(b"left by a crash")       # an earlier attempt
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                  wintypes.DWORD, wintypes.HANDLE]
        h = k.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)     # GENERIC_READ, no sharing
        try:
            with pytest.raises(OSError):
                U.restore_library(path, str(dl), lambda p: Library(p))
        finally:
            k.CloseHandle(h)
        untouched()
    res = U.restore_library(path, str(dl), lambda p: Library(p))
    try:
        assert Path(res["moved"]).read_bytes() == raw and res["applied"]["posts"] == 4
        assert not (path.parent / ("library.db" + U.RESTORING)).exists()
    finally:
        res["lib"].close()


def test_a_leftover_wal_and_a_locked_index_are_no_damage(og_tmp, fresh_appdata):
    dl = tree(og_tmp)
    path = settings.app_dir() / "library.db"
    _damaged("wal", path, dl)
    assert U.problem(path) == "", "SQLite ignores a WAL that does not belong to it"
    lib = Library(path)
    assert lib.count() == 6 and lib.quick_check() == "ok"
    lib.close()
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                              wintypes.DWORD, wintypes.HANDLE]
    h = k.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)      # GENERIC_READ, no sharing: "被占用"
    assert h not in (None, wintypes.HANDLE(-1).value)
    try:
        assert U.problem(path) == "", "locked: not damaged (nothing to restore)"
        with pytest.raises(OSError):
            U.set_aside(path)
        assert path.is_file() and not list(path.parent.glob(U.DAMAGED_PREFIX + "*")), "nothing renamed"
    finally:
        k.CloseHandle(h)
