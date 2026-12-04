"""v0.14 pre-release review, BT fixes, offline (tests/bt_local.py: seeders on 127.0.0.1, the engine in this process).

* bt-1: a torrent's own name shows its hidden characters (bidi, zero-width, control) as 「�」 in the transfer events,
  the task row, the notices and the log - the README's promise - and the diagnostics scrubber knows that spelling
  (and the stripped one) of every name, also with only the stored .torrent left.
* bt-2: a state's ``final`` that is no plain name below the root (only a hand-edited state has one) counts as none.
* known (a): a torrent keeps the root it was pinned to while it has data there (or its drive is away); one whose data
  went (deleted with its task, moved) or that never wrote any takes the BT folder set now - also on 重试 (ux_docs-8: a
  magnet refused as 路径太长 after its metadata) - and is pinned there anew; the file list's free space is the drive's
  the data goes to.
"""
from __future__ import annotations

import json
import os
import shutil
import zipfile
from pathlib import Path

import pytest

import bt_local as BL
import native_deps
from cozone.core import diagnostics as D
from cozone.core import torrent_meta as TM
from cozone.core.errors import PermanentError
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings, refresh_bt_spec
from cozone.engines import bt_engine as BE
from cozone.engines import bt_safety, bt_session, bt_storage

pytestmark = pytest.mark.bt_open

MB = BL.MB


@pytest.fixture(autouse=True)
def bt_env(fresh_appdata, monkeypatch):
    from cozone.engines import base

    monkeypatch.setattr(BE, "keep_awake", lambda on: True)
    monkeypatch.setattr(base, "DRY_RUN", False)
    first = len(bt_session.opened)
    yield fresh_appdata
    for s in bt_session.opened[first:]:
        BL.assert_loopback(s)


RAW = "סרט \u200fMy Private Show\u200f S01"               # (RLM: common in Hebrew / Arabic titles)


# ====================================================================== bt-1: hidden characters as 「�」
def test_shown_marks_hidden_characters_and_keeps_zwj():
    assert bt_safety.shown("good\u202egpj.exe\u200b") == "good\ufffdgpj.exe\ufffd"
    assert bt_safety.shown(RAW) == "סרט \ufffdMy Private Show\ufffd S01"
    assert bt_safety.stripped("good\u202egpj.exe\u200b") == "goodgpj.exe"
    assert BE._shown("a\u200d\u200cb") == "a\u200d\u200cb", "ZWJ / ZWNJ stay"
    from cozone.gui import bt_files_dialog as BF

    assert BF.display_name(RAW) == bt_safety.shown(RAW), "the file list and the engine spell it alike"


@native_deps.requires_libtorrent
def test_a_torrent_named_with_a_direction_override_keeps_the_mark_in_the_row(og_tmp):
    """The engine's transfer events carry 「�」, so the task row (scheduler -> xfer_name -> bt_name) shows it once the
    worker reports - before the review it flipped to the name without the characters."""
    from cozone.core.scheduler import Scheduler
    from cozone.core.task_state import TaskState
    from cozone.gui.task_model import bt_name

    src = BL.payload(og_tmp / "s", {"t/a.txt": 3000})
    raw = TM.bdecode(BL.make_torrent(src, "t"))
    raw[b"info"][b"name"] = "good\u202egpj.exe".encode("utf-8")
    data = TM.bencode(raw)
    shutil.move(str(src / "t"), str(src / "goodgpj.exe"))        # (libtorrent's seeder drops the RLO as well)
    seeder = BL.Seeder(data, src)
    try:
        root = og_tmp / "dl" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))
    finally:
        seeder.close()
    assert not ev.of("error"), ev.logs()
    names = {e["name"] for e in ev.of("transfer")}
    assert names == {"good\ufffdgpj.exe"}, names
    assert "\u202e" not in ev.logs() and "good\ufffdgpj.exe" in ev.logs()
    st = TaskState(TaskSpec(url=BL.magnet_of(data), platform="bt", kind="single", out_dir=str(root)))
    sch = Scheduler(lambda: (1, {}), lambda s: None)
    try:
        for e in ev.of("transfer"):
            sch._track_transfer(st, e)
    finally:
        sch.shutdown()
    assert st.xfer_name == "good\ufffdgpj.exe" and bt_name(st) == "good\ufffdgpj.exe"
    assert TM.load_state(TM.read_torrent(data).ident)["name"] == "good\ufffdgpj.exe"


def _stored(app: Path, info: dict) -> str:
    data = TM.bencode({"info": info})
    ident = TM.read_torrent(data).ident
    (app / "bt" / "torrents").mkdir(parents=True, exist_ok=True)
    (app / "bt" / "torrents" / f"{ident}.torrent").write_bytes(data)
    return ident


def test_the_scrubber_knows_the_marked_and_the_stripped_spelling_with_only_the_torrent_left(og_tmp):
    from cozone.gui.bt_files_dialog import display_name
    from cozone.gui.mw_tasks import META_NOTICE

    app = og_tmp / "app"
    _stored(app, {"name": RAW, "piece length": 16384, "pieces": b"\0" * 20,
                  "files": [{"length": 1, "path": ["Ep\u202e1.mkv"]}, {"length": 1, "path": ["x.srt"]}]})
    _stored(app, {"name": "B\x01SECRETNAME", "piece length": 16384, "pieces": b"\0" * 20, "length": 1})
    text = "\n".join([META_NOTICE.format(files=2, size="2 B", name=display_name(RAW)),
                      f"开始下载：{bt_safety.stripped(RAW)}（2 个文件，2 B）",
                      f"下载完成 {bt_safety.shown('Ep' + chr(0x202e) + '1.mkv')} / "
                      f"{bt_safety.stripped('Ep' + chr(0x202e) + '1.mkv')}",
                      "开始下载：BSECRETNAME", "开始下载：B\ufffdSECRETNAME"])
    got = D.make_scrubber({}, [], app, tasks=[])(text)
    for secret in ("My Private Show", "סרט", "SECRETNAME", "Ep\ufffd1", "Ep1.mkv"):
        assert secret not in got, (secret, got)


def test_a_bundle_s_app_log_has_no_marked_torrent_name(og_tmp, bt_env):
    app = bt_env
    out = str(og_tmp / "dl")
    ident = _stored(app, {"name": RAW, "piece length": 16384, "pieces": b"\0" * 20, "length": 1})
    (app / "settings.json").write_text(json.dumps({"out_dir": out}), "utf-8")
    (app / "logs").mkdir(parents=True, exist_ok=True)
    (app / "logs" / "app.log").write_text(
        "2026-11-07 12:00:00 INFO 已取到种子信息：2 个文件，2 B（「סרט \ufffdMy Private Show\ufffd S01」）\n"
        f"2026-11-07 12:00:01 INFO 识别为 BT / 磁力 · 单个 · {ident}\n", "utf-8")
    path = D.build_bundle(og_tmp / "out", app_dir=app, settings_dict={"out_dir": out})
    with zipfile.ZipFile(path) as z:
        blob = "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
    assert "My Private Show" not in blob and ident not in blob and "已取到种子信息" in blob


# ====================================================================== bt-2: a hand-edited final
@pytest.mark.parametrize("bad", ["..\\x", "D:x", "C:x", "a\\b", "a/b", ".", "..", "C:\\x", "\\x", "name:stream"])
def test_a_final_that_is_no_plain_name_counts_as_none(bad):
    assert bt_storage.plain_final(bad) == "" and bt_storage.final_path({"root": "C:\\dl\\bt", "final": bad}) == ""


def test_plain_finals_stay():
    for good in ("show (2)", "x (2).bin", "我的合集", "a.b"):
        assert bt_storage.plain_final(good) == good
        assert bt_storage.final_path({"root": "C:\\dl\\bt", "final": good}) == os.path.join("C:\\dl\\bt", good)


def test_a_hand_edited_final_moves_nothing_outside_the_root(og_tmp):
    src = BL.payload(og_tmp / "s", {"t/a.txt": 1000, "t/b.exe": 2000})
    data = BL.make_torrent(src, "t")
    info = TM.read_torrent(data)
    root = og_tmp / "dl" / "bt"
    inc = TM.incomplete_dir(root, info.ident)
    outside = og_tmp / "dl" / "OUTSIDE"
    for rel, size in (("a.txt", 1000), ("b.exe", 2000)):
        for base in (outside, Path(inc) / "t"):
            (base / rel).parent.mkdir(parents=True, exist_ok=True)
            (base / rel).write_bytes(b"x" * size)
    TM.save_state(info.ident, root=str(root), incomplete=inc, name="t", final="..\\OUTSIDE")
    before = {p: p.stat().st_mtime_ns for p in outside.iterdir()}
    ev = BL.Events()
    r = BE._Run(BL.bt_spec(BL.magnet_of(data), root), Emitter(ev))
    r.prepare(info)
    r.pin()
    assert r.finished_before() is False and r.final_top == ""
    assert {p: p.stat().st_mtime_ns for p in outside.iterdir()} == before
    assert sorted(p.name for p in (Path(inc) / "t").iterdir()) == ["a.txt", "b.exe"]
    assert not ev.of("file")


# ====================================================================== known (a): where a torrent added again goes
def _settings(og_tmp: Path, bt_dir: Path) -> Settings:
    s = Settings()
    s.out_dir = str(og_tmp / "dl")
    s.bt_dir = str(bt_dir)
    return s


def _refreshed(url: str, s: Settings, bt=None) -> TaskSpec:
    spec = TaskSpec(url=url, platform="bt", kind="single", out_dir="", options=TaskOptions(bt=dict(bt or {})))
    refresh_bt_spec(spec, s)
    return spec


def _free_drive() -> str:
    for c in "QRSTUVWXYZ":
        if not os.path.exists(f"{c}:\\"):
            return c
    pytest.skip("every drive letter Q-Z exists on this machine")


def test_the_pinned_root_is_kept_while_the_torrent_has_data_there(og_tmp):
    ident = "ab" * 20
    url = f"magnet:?xt=urn:btih:{ident}"
    a, b = og_tmp / "A" / "bt", og_tmp / "B" / "bt"
    s = _settings(og_tmp, b)
    TM.save_state(ident, root=str(a), incomplete=TM.incomplete_dir(a, ident), name="x")
    # nothing of it at A (A itself exists): the BT folder as set now, A's .incomplete forgotten
    a.mkdir(parents=True)
    spec = _refreshed(url, s)
    assert spec.out_dir == str(b) and "root" not in spec.options.bt and "incomplete" not in spec.options.bt
    # an empty .incomplete folder (a magnet refused right after its metadata) is no data either
    Path(TM.incomplete_dir(a, ident)).mkdir(parents=True)
    assert _refreshed(url, s).out_dir == str(b)
    # data below .incomplete: A (a restart, 选择文件, a v0.13 rollback that dropped options.bt alike)
    (Path(TM.incomplete_dir(a, ident)) / "x.mkv").write_bytes(b"1")
    for kept in ({}, {"root": str(a)}, {"root": str(a), "files": [0]}):
        spec = _refreshed(url, s, kept)
        assert spec.out_dir == str(a) and spec.options.bt["incomplete"] == TM.incomplete_dir(a, ident), kept
    # finished: its files at A (the .incomplete folder went), A
    shutil.rmtree(a / TM.INCOMPLETE_DIR)
    TM.save_state(ident, final="x (2)")
    (a / "x (2)").mkdir()
    assert _refreshed(url, s).out_dir == str(a)
    # ... gone (deleted with its task): B
    (a / "x (2)").rmdir()
    assert _refreshed(url, s).out_dir == str(b)
    # a drive that is not connected cannot tell: the pin stays (the task waits for the drive)
    q = _free_drive()
    TM.save_state(ident, root=f"{q}:\\OmniGrab-BT", incomplete=TM.incomplete_dir(f"{q}:\\OmniGrab-BT", ident))
    assert _refreshed(url, s).out_dir == f"{q}:\\OmniGrab-BT"


@native_deps.requires_libtorrent
def test_a_torrent_added_again_after_its_data_went_downloads_into_the_bt_folder_set_now(og_tmp):
    src = BL.payload(og_tmp / "s", {"show/a.mkv": MB + 5, "show/b.srt": 3000})
    data = BL.make_torrent(src, "show")
    magnet = BL.magnet_of(data)
    a, b = og_tmp / "A" / "bt", og_tmp / "B" / "bt"
    seeder = BL.Seeder(data, src)
    try:
        ev, _ = BL.run_engine(BL.bt_spec(magnet, a, peers=[seeder.peer]))
        assert not ev.of("error") and (a / "show" / "a.mkv").is_file()
        shutil.move(str(a / "show"), str(og_tmp / "binned"))       # (「删除任务和已下载的数据」: to the recycle bin)
        spec = _refreshed(magnet, _settings(og_tmp, b))
        assert spec.out_dir == str(b)
        spec.options.bt.update(BL.QUIET)
        spec.options.bt["peers"] = [seeder.peer]
        ev2, _ = BL.run_engine(spec)
    finally:
        seeder.close()
    assert not ev2.of("error"), ev2.logs()
    assert sorted(Path(p).relative_to(b).as_posix() for p in (e["path"] for e in ev2.of("file"))) == [
        "show/a.mkv", "show/b.srt"]
    assert all(e["status"] == "ok" for e in ev2.of("file")), "downloaded, never 「已存在」"
    ident = TM.read_torrent(data).ident
    st = TM.load_state(ident)
    assert st["root"] == str(b) and st["final"] == "show" and st["incomplete"] == TM.incomplete_dir(b, ident)
    assert "原来的保存位置" in ev2.logs() and not (a / "show").exists()


@native_deps.requires_libtorrent
@pytest.mark.parametrize("legacy_resume", [False, True], ids=["repin-crash", "older-build-resume"])
def test_repin_then_crash_never_trusts_the_old_roots_pieces(og_tmp, legacy_resume):
    """A's fastresume must not certify sparse zeros at B, even after the first B process crashed before its
    first resume save.  The second case also covers a stale file left by an earlier v0.14 build."""
    src = BL.payload(og_tmp / "s", {"movie.bin": 8 * MB})
    data = BL.make_torrent(src, "movie.bin", piece=64 * 1024)
    magnet = BL.magnet_of(data)
    ident = TM.read_torrent(data).ident
    a, b = og_tmp / "A" / "bt", og_tmp / "B" / "bt"
    slow = BL.Seeder(data, src, up_kb=1500)
    try:
        ev, _ = BL.run_engine(BL.bt_spec(magnet, a, peers=[slow.peer]),
                              stop_when=lambda e: BL.downloaded(e) >= 4 * MB, timeout=90)
    finally:
        slow.close()
    assert 0 < BL.downloaded(ev) < 8 * MB, ev.logs()
    saved_resume = bt_storage.load_resume(ident)
    assert saved_resume, "the interrupted A download has real libtorrent resume data"
    # Data still at A keeps its root and resume when the user changes the default to B.
    s = _settings(og_tmp, b)
    assert _refreshed(magnet, s).out_dir == str(a)
    shutil.move(TM.incomplete_dir(a, ident), str(og_tmp / "binned"))
    spec = _refreshed(magnet, s)
    assert spec.out_dir == str(b)
    spec.options.bt.update(BL.QUIET)
    first_b = BE._Run(spec, Emitter(BL.Events()))
    first_b.pin()
    # A crash leaves the new root recorded and the sparse file that libtorrent allocated, but no new resume.
    incomplete = Path(first_b.incomplete)
    incomplete.mkdir(parents=True, exist_ok=True)
    with (incomplete / "movie.bin").open("wb") as f:
        f.truncate(8 * MB)
    if legacy_resume:
        bt_storage.save_resume(ident, saved_resume)
    fast = BL.Seeder(data, src)
    try:
        spec = _refreshed(magnet, s)
        spec.options.bt.update(BL.QUIET)
        spec.options.bt["peers"] = [fast.peer]
        resumed, _ = BL.run_engine(spec, timeout=90)
    finally:
        fast.close()
    assert not resumed.of("error"), resumed.logs()
    assert [(e["status"], Path(e["path"]).name) for e in resumed.of("file")] == [("ok", "movie.bin")]
    assert BL.digest(b / "movie.bin") == BL.digest(src / "movie.bin"), "no unverified pieces from A at B"


def test_a_magnet_refused_as_too_long_takes_the_bt_folder_set_now_on_retry(og_tmp):
    """ux_docs-8: a magnet pins its root before its metadata; refused as 路径太长 after it, its error said to change
    the BT folder - which did not help: 重试 kept the long root."""
    deep = {"length": 1, "path": ["d" * 10] * 20 + ["a.txt"]}          # (20 folders: no shortening makes it fit)
    data = TM.bencode({"info": {"name": "t", "piece length": 16384, "pieces": b"\0" * 20, "files": [deep]}})
    info = TM.read_torrent(data)
    long_root = og_tmp / "A" / "bt"
    r = BE._Run(BL.bt_spec(BL.magnet_of(data), long_root), Emitter(BL.Events()))
    r.pin()                                                 # (run() pins a magnet before its metadata ...)
    Path(r.incomplete).mkdir(parents=True)                  # (... and makes its .incomplete folder)
    with pytest.raises(PermanentError) as e:
        r.prepare(info)
    assert str(e.value).startswith("BT 保存位置的路径太长（连同下载时用的 .incomplete 文件夹 ")
    assert str(e.value).endswith("然后右键「重试」"), str(e.value)
    short = og_tmp / "B" / "bt"
    spec = _refreshed(BL.magnet_of(data), _settings(og_tmp, short), {"root": str(long_root)})
    assert spec.out_dir == str(short), "重试 after changing the BT folder"
    # a torrent that wrote data keeps its pin
    (Path(r.incomplete) / "a.txt").write_bytes(b"x")
    assert _refreshed(BL.magnet_of(data), _settings(og_tmp, short), {"root": str(long_root)}).out_dir == str(long_root)
