"""v0.14 G2: the 诊断包 redaction of BT and YouTube data (core/diagnostics.py): a magnet link keeps only the first 8 hex
digits of its hash, every torrent ident in the text likewise, torrent and file names become placeholders, paths below a
BT folder end at the folder, YouTube's share parameter si= goes - unit by unit, then in a real bundle built from a
temporary %APPDATA% with a BT task, its state, its stored .torrent and its task log."""
from __future__ import annotations

import base64
import json
import time
import zipfile
from pathlib import Path

from cozone.core import diagnostics as D
from cozone.core import torrent_meta as TM

H40 = "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"
H64 = "ab" * 32


def test_short_magnets():
    up = H40.upper()
    b32 = base64.b32encode(bytes.fromhex(H40)).decode()
    assert D.short_magnet(f"magnet:?xt=urn:btih:{up}&dn=秘密&tr=udp%3A%2F%2Ft.example%3A1") == \
        "magnet:?xt=urn:btih:c12fe1c0…"
    assert D.short_magnet(f"magnet:?dn=x&xt=urn:btih:{b32}") == "magnet:?xt=urn:btih:c12fe1c0…", "base32 as hex"
    assert D.short_magnet(f"magnet:?xt=urn:btmh:1220{H64}&dn=x") == "magnet:?xt=urn:btmh:1220abababab…"
    assert D.short_magnet("magnet:?dn=only") == "magnet:?"
    assert D.truncate_url(f"magnet:?xt=urn:btih:{H40}&dn=x") == "magnet:?xt=urn:btih:c12fe1c0…"
    assert D.truncate_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=abc") == "https://www.youtube.com/watch"


def _scrub(text: str, root: Path, settings: dict, tasks=None) -> str:
    return D.make_scrubber(settings, [], root, tasks=tasks or [])(text)


def _bt_app(app: Path, root: str) -> dict:
    """A stored torrent with names, its state file; returns the info."""
    info = {"name": "我的秘密合集", "piece length": 16384, "pieces": b"\0" * 20,
            "files": [{"length": 1, "path": ["Season 1", "ep01 秘密.mkv"]}, {"length": 1, "path": ["notes.txt"]},
                      {"length": 1, "path": ["a:b.srt"]}]}
    data = TM.bencode({"info": info})
    ident = TM.read_torrent(data).ident
    (app / "bt" / "torrents").mkdir(parents=True)
    (app / "bt" / "torrents" / f"{ident}.torrent").write_bytes(data)
    (app / "bt" / "state").mkdir(parents=True)
    (app / "bt" / "state" / f"{ident}.json").write_text(json.dumps({"root": root, "name": "我的秘密合集",
                                                                     "final": "我的秘密合集 (2)"}), "utf-8")
    return {"ident": ident, "data": data}


def test_the_bt_and_youtube_texts_are_scrubbed(og_tmp):
    app = og_tmp / "app"
    out = "D:\\Downloads\\OmniGrab"
    t = _bt_app(app, out + "\\bt")
    ident = t["ident"]
    settings = {"out_dir": out, "bt_dir": "E:\\私人种子"}
    tasks = [{"spec": {"platform": "bt", "url": f"magnet:?xt=urn:btih:{ident}&dn=%E5%88%AB%E7%9A%84%E5%90%8D%E5%AD%97",
                       "out_dir": out + "\\bt"}, "xfer": {"name": "快照里的名字"}}]
    text = "\n".join([
        f"链接: magnet:?xt=urn:btih:{ident}&dn=我的秘密合集&tr=udp://tracker.example:1337/announce",
        f"识别为 BT / 磁力 · 单个 · {ident}",
        "正在获取种子信息…（我的秘密合集）",
        f"下载完成，正在移到 {out}\\bt\\我的秘密合集 (2)",
        f"失败: E:\\私人种子\\.incomplete\\{ident[:16]}\\我的秘密合集\\notes.txt 拒绝访问",
        "已改名：我的秘密合集/a:b.srt → 我的秘密合集\\a_b.srt",
        "  ep01 秘密.mkv（12 MB） and notes.txt and a_b.srt",
        f"v2 m{H64} and .incomplete\\m{H64[:15]}",
        "快照里的名字 / 别的名字",
        "→ https://youtu.be/dQw4w9WgXcQ?si=PersonalShareId&t=3",
    ])
    got = _scrub(text, app, settings, tasks)
    for secret in (ident, ident[:16], "我的秘密合集", "ep01 秘密.mkv", "notes.txt", "a_b.srt", "a:b.srt",
                   "tracker.example", "私人种子", H64, H64[:15], "快照里的名字", "别的名字", "PersonalShareId"):
        assert secret not in got, (secret, got)
    assert f"链接: magnet:?xt=urn:btih:{ident[:8]}…" in got and f"单个 · {ident[:8]}…" in got
    assert f"正在移到 {D.BT_DIR_TOKEN}\\{D.BT_FILES_TOKEN}" in got, "the pinned root is a BT folder"
    assert f"失败: {D.BT_DIR_TOKEN}\\{D.BT_FILES_TOKEN}" in got
    assert D.TORRENT_TOKEN in got and D.FILE_TOKEN in got and f"m{H64[:8]}…" in got
    assert "si=<已隐去>" in got and "youtu.be/dQw4w9WgXcQ" in got
    assert "Season 1" not in got, "the torrent's folder names too"


def test_a_stored_torrent_is_read_once_until_it_changes(og_tmp, monkeypatch):
    """复制日志（已脱敏） builds the scrubber on the GUI thread each time: a stored .torrent's names come from the cache
    while the file is unchanged, and are read again once it changed."""
    app = og_tmp / "app"
    t = _bt_app(app, "D:\\Downloads\\OmniGrab\\bt")
    reads: list = []
    real = TM.read_torrent
    monkeypatch.setattr(TM, "read_torrent", lambda src: reads.append(src) or real(src))
    D._TORRENT_NAMES.clear()
    for _ in range(3):
        assert D.TORRENT_TOKEN in _scrub("下载完成：我的秘密合集", app, {})
    assert len(reads) == 1
    p = app / "bt" / "torrents" / f"{t['ident']}.torrent"
    info = TM.bdecode(t["data"])[b"info"]
    info[b"name"] = "另一个名字".encode("utf-8")
    p.write_bytes(TM.bencode({b"info": info}))
    got = _scrub("另一个名字 和 我的秘密合集", app, {})
    assert len(reads) == 2 and "另一个名字" not in got


def test_the_torrent_name_cache_may_be_cleared_meanwhile(og_tmp, monkeypatch):
    """The diagnostics bundle (a worker thread) and 复制日志（已脱敏） (the GUI thread) share the cache: one of them
    clearing it right after the other stored an entry changes nothing for the other."""

    class Cleared(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            self.clear()                        # (the other thread, at the cache's limit)

    app = og_tmp / "app"
    _bt_app(app, "D:\\Downloads\\OmniGrab\\bt")
    monkeypatch.setattr(D, "_TORRENT_NAMES", Cleared())
    got = _scrub("下载完成：我的秘密合集 · Season 1", app, {})
    assert D.TORRENT_TOKEN in got and "我的秘密合集" not in got and "Season 1" not in got


def test_ordinary_text_and_json_survive(og_tmp):
    app = og_tmp / "app"
    app.mkdir()
    s = {"out_dir": "D:\\dl"}
    js = json.dumps({"path": "D:\\dl\\bt\\x\\y.mkv", "hash": H40, "note": "plain words"}, ensure_ascii=False)
    got = _scrub(js, app, s)
    d = json.loads(got)                                            # (still valid JSON)
    assert d["path"] == f"<下载目录>\\bt\\{D.BT_FILES_TOKEN}" and d["hash"] == f"{H40[:8]}…"
    assert d["note"] == "plain words"
    assert _scrub("max_tasks=6 sleep 1.0 a 7f3e", app, s) == "max_tasks=6 sleep 1.0 a 7f3e"


def test_a_quoted_magnet_or_bt_path_keeps_the_json_valid(og_tmp):
    """A magnet or a path below a BT folder right before an escaped quote (a message that quotes it): the escape
    stays whole."""
    app = og_tmp / "app"
    app.mkdir()
    s = {"out_dir": "D:\\dl"}
    js = json.dumps({"a": f'打开 "magnet:?xt=urn:btih:{H40}&dn=秘密" 失败', "b": '移动 "D:\\dl\\bt\\秘密\\x.mkv" 失败',
                     "c": "D:\\dl\\bt\\秘密\\", "d": f"magnet:?xt=urn:btih:{H40}\\"}, ensure_ascii=False)
    got = _scrub(js, app, s)
    d = json.loads(got)
    assert d["a"] == f'打开 "magnet:?xt=urn:btih:{H40[:8]}…" 失败' and "秘密" not in got
    assert d["b"] == f'移动 "<下载目录>\\bt\\{D.BT_FILES_TOKEN}" 失败'
    assert d["c"].startswith("<下载目录>\\bt\\") and d["d"].startswith(f"magnet:?xt=urn:btih:{H40[:8]}…")


def test_short_ascii_names_go_as_words_only(og_tmp):
    """A torrent folder called 「en」 or 「SP」 must not eat every 「token」 / 「speed」 of the bundle; as a word of its
    own (also right after a JSON escape such as \\n) it goes."""
    app = og_tmp / "app"
    root = "D:\\dl\\bt"
    info = {"name": "我的合集", "piece length": 16384, "pieces": b"\0" * 20,
            "files": [{"length": 1, "path": ["en", "a.srt"]}, {"length": 1, "path": ["SP", "b.mkv"]}]}
    data = TM.bencode({"info": info})
    (app / "bt" / "torrents").mkdir(parents=True)
    (app / "bt" / "torrents" / f"{TM.read_torrent(data).ident}.torrent").write_bytes(data)
    text = json.dumps({"bt_encryption": "enabled", "speed": "token", "x": "en 字幕\nSP 特典", "y": "目录 en/SP"},
                      ensure_ascii=False)
    got = _scrub(text, app, {"out_dir": "D:\\dl", "bt_dir": root})
    d = json.loads(got)
    assert d["bt_encryption"] == "enabled" and d["speed"] == "token", got
    t = D.TORRENT_TOKEN
    assert d["x"] == f"{t} 字幕\n{t} 特典" and d["y"] == f"目录 {t}/{t}"
    assert "我的合集" not in _scrub("开始下载：我的合集（2 个文件）", app, {})


def test_names_with_invisible_characters_go_in_every_spelling(og_tmp):
    """The safe layout's rename notes write a bidi / zero-width character as \\u202e: that spelling of a torrent's
    name goes as well as the raw and the cleaned one."""
    from cozone.engines import bt_safety

    app = og_tmp / "app"
    info = {"name": "秘密\u202e合集", "piece length": 16384, "pieces": b"\0" * 20,
            "files": [{"length": 1, "path": ["第\u200b一季", "隐\u202e私.mkv"]}]}
    data = TM.bencode({"info": info})
    (app / "bt" / "torrents").mkdir(parents=True)
    (app / "bt" / "torrents" / f"{TM.read_torrent(data).ident}.torrent").write_bytes(data)
    lay = TM.safe_layout(TM.read_torrent(data), "D:\\dl\\bt", "D:\\dl\\bt\\.incomplete\\" + "0" * 16)
    text = "\n".join(lay.notes + ["已取到种子信息：秘密合集 · 1 个文件"])
    assert "秘密\\u202e合集" in text and bt_safety.visible("a\u202eb") == "a\\u202eb"
    got = _scrub(text, app, {})
    for secret in ("秘密", "合集", "第", "一季", "隐", "私.mkv"):
        assert secret not in got, (secret, got)


def test_a_real_bundle_has_no_bt_secret(og_tmp, fresh_appdata):
    app = fresh_appdata
    out = str(og_tmp / "dl")
    t = _bt_app(app, out + "\\bt")
    ident = t["ident"]
    settings = {"out_dir": out, "bt_dir": "", "bt_up_kb": 1024}
    (app / "settings.json").write_text(json.dumps(settings), "utf-8")
    magnet = f"magnet:?xt=urn:btih:{ident}&dn=我的秘密合集&tr=udp%3A%2F%2Ftracker.example%3A1"
    task = {"spec": {"url": magnet, "platform": "bt", "kind": "single", "out_dir": out + "\\bt", "id": "t1"},
            "status": "done", "message": "开始下载：我的秘密合集（3 个文件，3 B）", "ended": time.time(),
            "xfer": {"name": "我的秘密合集", "state": "finished", "done": 3, "total": 3, "uploaded": 0, "files": 3}}
    yt = {"spec": {"url": "https://youtu.be/dQw4w9WgXcQ?si=PersonalShareId", "platform": "youtube", "kind": "single",
                   "out_dir": out, "id": "t2"}, "status": "failed", "message": "x", "ended": time.time()}
    (app / "tasks.json").write_text(json.dumps([task, yt], ensure_ascii=False), "utf-8")
    day = app / "logs" / time.strftime("%Y-%m-%d")
    day.mkdir(parents=True)
    (day / "120000_t1.log").write_text("\n".join([
        f"链接: {magnet}", f"识别为 BT / 磁力 · 单个 · {ident}", "已取到种子信息：我的秘密合集 · 3 个文件 · 3 B",
        f"下载完成，正在移到 {out}\\bt\\我的秘密合集 (2)", "notes.txt 完成", "ep01 秘密.mkv"]), "utf-8")
    (day / "120001_t2.log").write_text("链接: https://youtu.be/dQw4w9WgXcQ?si=PersonalShareId\n"
                                       "→ https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=PersonalShareId", "utf-8")
    path = D.build_bundle(og_tmp / "out", app_dir=app, settings_dict=settings)
    with zipfile.ZipFile(path) as z:
        texts = {n: z.read(n).decode("utf-8") for n in z.namelist()}
    blob = "\n".join(texts.values())
    for secret in (ident, ident[:16], "我的秘密合集", "notes.txt", "ep01 秘密.mkv", "tracker.example",
                   "PersonalShareId"):
        assert secret not in blob, (secret, [n for n, t in texts.items() if secret in t])
    assert not any(n.startswith("bt/") for n in texts), "nothing of bt\\ itself is in the bundle"
    summary = json.loads(texts["tasks_summary.json"])
    urls = sorted(r["url"] for r in summary["recent"])
    assert urls == ["https://youtu.be/dQw4w9WgXcQ", f"magnet:?xt=urn:btih:{ident[:8]}…"]
    for name, body in texts.items():
        if name.endswith(".json"):
            json.loads(body)
