"""v0.14 G2: BT data on disk (engines/bt_storage.py): sparse partial files (GetCompressedFileSizeW), the final move
and its 「 (2)」 rules, the .parts file, the 保留空间 check at its three points with the scheduler's disk gate, the
mapping of libtorrent's file errors (injected alerts) to this machine's problems, the library and 清理 never seeing
.incomplete, and G3's list_partials / task_paths."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

import bt_local as BL
import native_deps
from cozone.core import cleanup as CL
from cozone.core import scheduler as S
from cozone.core import torrent_meta as TM
from cozone.core.errors import DiskFullError, ErrorKind, LocalError, TransientError
from cozone.core.library import Library
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.task_state import GB, RESERVE_TAG
from cozone.engines import bt_engine as BE
from cozone.engines import bt_session
from cozone.engines import bt_storage as BS

pytestmark = pytest.mark.bt_open

MB = BL.MB


@pytest.fixture(autouse=True)
def bt_env(fresh_appdata, monkeypatch):
    from cozone.engines import base

    monkeypatch.setattr(BE, "keep_awake", lambda on: True)
    monkeypatch.setattr(base, "DRY_RUN", False)
    first = len(bt_session.opened)
    yield
    for s in bt_session.opened[first:]:
        BL.assert_loopback(s)


def _ident(data: bytes) -> str:
    return TM.read_torrent(data).ident


# ====================================================================== sparse files
@native_deps.requires_libtorrent
def test_an_unfinished_file_is_sparse(og_tmp):
    src = BL.payload(og_tmp / "src", {"big.bin": 64 * MB})
    data = BL.make_torrent(src, "big.bin", "v1", piece=1 * MB)
    seeder = BL.Seeder(data, src, up_kb=8 * 1024)
    root = og_tmp / "dl" / "bt"
    try:
        BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]),
                      stop_when=lambda ev: BL.downloaded(ev) >= 16 * MB)
    finally:
        seeder.close()
    part = Path(TM.incomplete_dir(root, _ident(data))) / "big.bin"
    size, disk = part.stat().st_size, BS.allocated(part)
    assert size == 64 * MB and BS.is_sparse(part), "libtorrent sets the sparse attribute"
    assert 16 * MB <= disk < 40 * MB, f"only what arrived takes room ({disk / MB:.1f} MB of 64 MB)"
    got = BS.list_partials([root], {_ident(data): "t1"})
    assert got[0]["size"] == 64 * MB and got[0]["disk"] == disk and got[0]["task_id"] == "t1"


# ====================================================================== the move
def _tree(base: Path, rels) -> None:
    for r in rels:
        p = base / r
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(r.encode())


def test_the_move_its_2_rule_and_the_parts_file(og_tmp):
    root = og_tmp / "bt"
    inc = Path(TM.incomplete_dir(root, "a" * 40))
    rels = [os.path.join("show", "a.mkv"), os.path.join("show", "sub", "b.mkv")]
    _tree(inc, rels)
    (inc / ("." + "a" * 40 + ".parts")).write_bytes(b"partial pieces")
    (root / "show").mkdir(parents=True)
    (root / "show" / "user.txt").write_text("not ours", "utf-8")
    top = BS.free_name(str(root), "show", is_file=False)
    assert top == "show (2)"
    out = BS.finish_move(str(inc), str(root), rels, top)
    assert out == [str(root / "show (2)" / "a.mkv"), str(root / "show (2)" / "sub" / "b.mkv")]
    assert all(Path(p).read_bytes() == r.encode() for p, r in zip(out, rels, strict=True))
    assert not (root / TM.INCOMPLETE_DIR).exists(), ".parts gone, then the empty folders"
    assert sorted(p.name for p in (root / "show").iterdir()) == ["user.txt"], "never merged into a taken name"
    # a single file: its number goes before the extension
    inc2 = Path(TM.incomplete_dir(root, "b" * 40))
    _tree(inc2, ["ubuntu.iso"])
    (root / "ubuntu.iso").write_bytes(b"other")
    name = BS.free_name(str(root), "ubuntu.iso", is_file=True)
    assert name == "ubuntu (2).iso"
    assert BS.finish_move(str(inc2), str(root), ["ubuntu.iso"], name) == [str(root / "ubuntu (2).iso")]


def test_a_single_file_whose_name_was_taken_meanwhile_goes_beside_it(og_tmp):
    """The final name was free when it was chosen, another file has it now: never overwritten, never left behind in
    .incomplete - the file goes to 「 (2)」 (the caller keeps that name)."""
    root = og_tmp / "bt"
    inc = Path(TM.incomplete_dir(root, "e" * 40))
    _tree(inc, ["movie.mkv"])
    (root / "movie.mkv").write_bytes(b"someone else's")
    out = BS.finish_move(str(inc), str(root), ["movie.mkv"], "movie.mkv")
    assert out == [str(root / "movie (2).mkv")] and (root / "movie (2).mkv").read_bytes() == b"movie.mkv"
    assert (root / "movie.mkv").read_bytes() == b"someone else's" and not (root / TM.INCOMPLETE_DIR).exists()
    assert BS.finish_move(str(inc), str(root), ["movie.mkv"], "movie (2).mkv") == [str(root / "movie (2).mkv")], \
        "moved before: nothing to do"


def test_a_file_whose_name_is_taken_in_the_final_folder_gets_2(og_tmp):
    """Missing files of a finished torrent fetched again into its folder, one name taken by a changed copy: that copy
    stays, ours goes beside it."""
    root = og_tmp / "bt"
    inc = Path(TM.incomplete_dir(root, "9" * 40))
    rels = [os.path.join("show", "a.mkv"), os.path.join("show", "b.mkv")]
    _tree(inc, rels)
    (root / "show").mkdir(parents=True)
    (root / "show" / "a.mkv").write_bytes(b"changed by the user")
    out = BS.finish_move(str(inc), str(root), rels, "show")
    assert out == [str(root / "show" / "a (2).mkv"), str(root / "show" / "b.mkv")]
    assert (root / "show" / "a.mkv").read_bytes() == b"changed by the user"
    assert [Path(p).read_bytes() for p in out] == [r.encode() for r in rels] and not (root / TM.INCOMPLETE_DIR).exists()


@pytest.mark.skipif(os.name != "nt", reason="extended-length paths")
def test_the_parts_file_goes_also_below_a_long_bt_root(og_tmp):
    """Below a long BT root libtorrent's .<hash>.parts name passes 260 characters (the layout keeps the files' paths
    inside it, libtorrent writes the .parts file anyway): it still goes, and so do the empty folders."""
    from cozone.engines.bt_safety import long_path

    root = og_tmp / ("r" * max(1, 215 - len(str(og_tmp))))
    inc = Path(TM.incomplete_dir(root, "7" * 40))
    inc.mkdir(parents=True)
    parts = inc / ("." + "7" * 40 + ".parts")
    assert len(str(parts)) > 260
    with open(long_path(parts), "wb") as f:
        f.write(b"partial pieces")
    assert BS.list_partials([root], {})[0]["size"] == len(b"partial pieces")
    BS.cleanup_incomplete(str(inc))
    assert not os.path.exists(long_path(parts)) and not (root / TM.INCOMPLETE_DIR).exists()


@pytest.mark.skipif(os.name != "nt", reason="GetCompressedFileSizeW")
def test_what_a_file_takes_is_read_past_260_characters(og_tmp):
    from cozone.engines.bt_safety import long_path

    deep = og_tmp / ("d" * 120) / ("e" * 120) / "f.bin"
    os.makedirs(long_path(deep.parent))
    with open(long_path(deep), "wb") as f:
        f.write(b"12345")
    try:
        assert len(str(deep)) > 260 and BS.allocated(deep) == 5
        assert BS.allocated(og_tmp / "missing.bin") == 0
    finally:
        os.remove(long_path(deep))
        os.rmdir(long_path(deep.parent))


def test_a_torrent_named_like_the_download_dir_held_by_the_bt_folder(og_tmp):
    """bt_dir D:\\Downloads holding the download dir D:\\Downloads\\OmniGrab: a torrent called OmniGrab never lands in
    the download dir."""
    bt = og_tmp / "Downloads"
    (bt / "OmniGrab" / "bilibili").mkdir(parents=True)
    inc = Path(TM.incomplete_dir(bt, "c" * 40))
    _tree(inc, [os.path.join("OmniGrab", "x.bin")])
    top = BS.free_name(str(bt), "OmniGrab", is_file=False)
    assert top == "OmniGrab (2)"
    BS.finish_move(str(inc), str(bt), [os.path.join("OmniGrab", "x.bin")], top)
    assert (bt / "OmniGrab (2)" / "x.bin").is_file() and sorted(p.name for p in (bt / "OmniGrab").iterdir()) == \
        ["bilibili"]


def test_a_move_that_stopped_halfway_goes_on_and_leftovers_stay(og_tmp):
    root = og_tmp / "bt"
    inc = Path(TM.incomplete_dir(root, "d" * 40))
    rels = [os.path.join("s", f"{i}.bin") for i in range(3)]
    _tree(inc, rels + [os.path.join("s", "deselected.bin")])
    (root / "s" / "0.bin").parent.mkdir(parents=True)
    os.rename(inc / rels[0], root / "s" / "0.bin")                    # (the earlier attempt moved this one)
    out = BS.finish_move(str(inc), str(root), rels, "s")
    assert [Path(p).read_bytes() for p in out] == [r.encode() for r in rels]
    assert (inc / "s" / "deselected.bin").is_file(), "a file that is not ours to move stays (维护 lists it)"
    assert [d["path"] for d in BS.list_partials([root], {})] == [str(inc)]


# ====================================================================== 保留空间
def test_the_reserve_refusal_is_the_downloaders_text(monkeypatch):
    msg = BS.reserve_refusal("D:\\bt", 2 * GB, int(23.4 * GB), free=(int(20 * GB), 100 * GB))
    assert RESERVE_TAG in msg and "这个文件需要 24.4 GB" in msg and "这个种子还要写 23.4 GB" in msg
    assert S.refused_size(msg) >= int(24.4 * GB) and DiskFullError(msg).local == "disk"
    assert BS.reserve_refusal("D:\\bt", 2 * GB, int(10 * GB), free=(int(20 * GB), 100 * GB)) == ""
    assert BS.reserve_refusal("D:\\bt", 0, 10 ** 15, free=(1, 2)) == "", "保留空间 off: no check"
    assert BS.reserve_refusal("D:\\bt", 2 * GB, 1, free=None) in ("", BS.reserve_refusal("D:\\bt", 2 * GB, 1))


def _sched(monkeypatch):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    monkeypatch.setattr(S, "_kill_tree", lambda proc: None)
    s = S.Scheduler(lambda: (6, {"bt": 2}), lambda st: None, auto_retry=lambda: 0)
    s.get_reserve_gb = lambda: 2.0
    return s


def test_a_reserve_refusal_waits_at_the_disk_gate_and_goes_on(monkeypatch, og_tmp):
    s = _sched(monkeypatch)
    try:
        root = og_tmp / "bt"
        st = s.add(TaskSpec(url="magnet:?xt=urn:btih:" + "e" * 40, platform="bt", kind="single", out_dir=str(root),
                            options=TaskOptions(bt=dict(BL.QUIET))))
        free = (int(2.5 * GB), 100 * GB)
        msg = BS.reserve_refusal(str(root), 2 * GB, 3 * GB, free=free)
        monkeypatch.setattr(S, "free_space", lambda path: free)
        st.status, st.xfer_got = S.RUNNING, 64 * MB
        s._finish(st, [msg], False, kind=ErrorKind.LOCAL, completed=True, local="disk")
        assert st.status == S.QUEUED and st.local_wait == "disk" and st.disk_strikes == 0
        assert st.band_need == S.refused_size(msg) >= 4 * GB
        rk = S.root_key(str(root))
        assert rk in s._disk_holds
        room = (2 * GB + st.band_need + GB, 100 * GB)
        monkeypatch.setattr(S, "free_space", lambda path: room)
        s._probes.put(("disk", rk), room)
        gates, _reports, _changed = s._local_gates(time.monotonic())
        assert st.id not in gates and rk not in s._disk_holds, "room for the rest of the torrent: it goes on"
    finally:
        s.shutdown()


@native_deps.requires_libtorrent
@pytest.mark.parametrize("point", ["start", "metadata", "running"])
def test_the_engine_checks_the_reserve_at_its_three_points(og_tmp, monkeypatch, point):
    src = BL.payload(og_tmp / "src", {"big/a.bin": 24 * MB})
    data = BL.make_torrent(src, "big", "v1", piece=1 * MB)
    root = og_tmp / "dl" / "bt"
    reserve = 2 * GB
    low = {"on": point != "running"}
    total = 24 * MB
    if point == "start":                       # a .torrent: its size is known before any session
        url = TM.store_torrent(data)
        free = reserve + total // 2
    elif point == "metadata":                  # a magnet: 1 GB of margin passes, its 24 MB more do not
        url = BL.magnet_of(data)
        free = reserve + BS.RESERVE_MARGIN + total // 2
    else:
        url = BL.magnet_of(data)
        free = reserve + BS.RESERVE_MARGIN + total // 4
        monkeypatch.setattr(BE, "ROOM_EVERY", 0.2)
    monkeypatch.setattr(BS, "free_space", lambda p: (free if low["on"] else 100 * GB, 200 * GB))
    seeder = BL.Seeder(data, src, up_kb=4 * 1024)
    n = len(bt_session.opened)

    def watch(ev):
        if point == "running" and BL.downloaded(ev) >= 4 * MB:
            low["on"] = True
        return False

    try:
        ev, _ = BL.run_engine(BL.bt_spec(url, root, peers=[seeder.peer], min_free_mb=reserve // MB),
                              stop_when=watch, timeout=60)
    finally:
        seeder.close()
    err = ev.of("error")
    assert len(err) == 1 and err[0]["kind"] == "local" and err[0]["local"] == "disk", ev.lines[-5:]
    assert RESERVE_TAG in err[0]["msg"] and "这个文件需要" in err[0]["msg"] and not ev.of("file")
    need = S.refused_size(err[0]["msg"])
    assert need >= BS.RESERVE_MARGIN
    if point == "start":
        assert len(bt_session.opened) == n, "refused before any session"
        assert need >= BS.RESERVE_MARGIN + total
    else:
        assert TM.resume_path(_ident(data)).is_file(), "the resume data was saved before it stopped"
    if point == "running":
        import re

        left = int(re.search(r"这个种子还要写 (\d+) MB", err[0]["msg"]).group(1))
        assert BL.downloaded(ev) >= 4 * MB and left <= 20, "what is left, not the whole torrent"


# ====================================================================== file errors
@pytest.mark.parametrize("value,category,want,local", [
    (112, "system", DiskFullError, "disk"), (39, "system", DiskFullError, "disk"),
    (28, "generic", DiskFullError, "disk"),
    (21, "system", LocalError, "root"), (3, "system", LocalError, "root"), (5, "system", LocalError, "root"),
    (32, "system", LocalError, "root"), (13, "generic", LocalError, "root"), (6, "system", TransientError, "")])
def test_file_errors_map_to_this_machines_problems(og_tmp, value, category, want, local):
    e = BS.file_error(value, category, str(og_tmp / "bt" / "a.mkv"), str(og_tmp / "bt"), "file_write")
    assert type(e) is want and getattr(e, "local", "") == local
    if local == "disk":
        assert e.kind == ErrorKind.LOCAL and "磁盘空间不足" in str(e)
    elif local == "root":
        assert str(e).startswith("BT 保存位置不可用")          # (v0.14 review ux_docs-1)
    assert "a.mkv" in str(e) and "file_write" in str(e)


def test_a_drive_that_is_gone_is_a_root_problem_whatever_the_code():
    e = BS.file_error(6, "system", "Q:\\bt\\a.mkv", "Q:\\bt")
    assert isinstance(e, LocalError) and e.local == "root"


@native_deps.requires_libtorrent
@pytest.mark.parametrize("value,category,local", [(112, "system", "disk"), (28, "generic", "disk"),
                                                  (5, "system", "root"), (21, "system", "root")])
def test_an_injected_file_error_alert_stops_the_engine_as_a_local_problem(og_tmp, monkeypatch, value, category,
                                                                          local):
    import libtorrent as lt

    src = BL.payload(og_tmp / "src", {"big/a.bin": 16 * MB})
    data = BL.make_torrent(src, "big", "v1", piece=1 * MB)
    seeder = BL.Seeder(data, src, up_kb=4 * 1024)
    fake = type("file_error_alert", (), {})
    inject = {"armed": False, "sent": False}
    real = bt_session.BtSession.alerts

    def alerts(self):
        out = real(self)
        if inject["armed"] and not inject["sent"]:
            a = fake()
            a.error = lt.error_code(value, lt.system_category() if category == "system" else lt.generic_category())
            a.filename = lambda: str(og_tmp / "dl" / "bt" / "a.bin")
            a.op = lt.operation_t.file_write
            inject["sent"] = True
            out = list(out) + [a]
        return out

    monkeypatch.setattr(bt_session.BtSession, "alerts", alerts)

    def arm(ev):
        if BL.downloaded(ev) >= 2 * MB:
            inject["armed"] = True
        return False

    try:
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), og_tmp / "dl" / "bt", peers=[seeder.peer]),
                              stop_when=arm, timeout=60)
    finally:
        seeder.close()
    err = ev.of("error")
    assert len(err) == 1 and err[0]["kind"] == "local" and err[0]["local"] == local, ev.lines[-4:]
    assert "file_write" in err[0]["msg"] and TM.resume_path(_ident(data)).is_file()


# ====================================================================== library / 清理 / 维护
@native_deps.requires_libtorrent
def test_the_library_and_cleanup_never_see_unfinished_data(og_tmp, fresh_appdata):
    """Unfinished torrents below <下载目录>\bt and below a custom BT folder inside the download dir (passed as skip /
    bt_dirs, as the GUI does): the library indexes none of their files, 清理 offers none of them - also not a .part
    file of the torrent itself, a week old."""
    out, app = og_tmp / "dl", og_tmp / "app"
    app.mkdir()
    src = BL.payload(og_tmp / "src", {"show/ep01.mkv": 8 * MB, "show/ep01.mkv.part": 300_000})
    data = BL.make_torrent(src, "show", "v1", piece=256 * 1024)
    seeder = BL.Seeder(data, src, up_kb=4 * 1024)
    custom = out / "torrents"
    try:
        for root in (out / "bt", custom):
            BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]),
                          stop_when=lambda ev: BL.downloaded(ev) >= 2 * MB)
    finally:
        seeder.close()
    TM.save_state(_ident(data), root=str(custom), incomplete=TM.incomplete_dir(custom, _ident(data)))
    unfinished = [p for root in (out / "bt", custom) for p in Path(TM.incomplete_dir(root, _ident(data))).rglob("*")
                  if p.is_file()]
    assert len(unfinished) >= 2
    for p in unfinished:
        os.utime(p, (1_000_000_000, 1_000_000_000))
    BL.payload(out / "x" / "nasa", {"20240101_123_1.jpg": 100})
    lib = Library(og_tmp / "lib.db")
    try:
        assert lib.scan(out, skip=[str(custom)])["files"] == 1
        assert [r["work_id"] for r in lib.search("", limit=10)] == ["123"]
    finally:
        lib.close()
    plan = CL.scan(out, app, bt_dirs=[str(custom)])
    assert not [i.path for i in plan.get("parts").items], "no unfinished BT file is offered"
    got = BS.list_partials([out / "bt", custom], {_ident(data): "t9"})
    assert len(got) == 2 and all(d["task_id"] == "t9" and 0 < d["disk"] <= d["size"] for d in got)
    assert BS.task_paths(_ident(data)) == [Path(TM.incomplete_dir(custom, _ident(data)))]


def test_task_paths_list_the_finished_folder_too(og_tmp):
    ident = "f" * 40
    root = og_tmp / "bt"
    inc = Path(TM.incomplete_dir(root, ident))
    inc.mkdir(parents=True)
    (root / "show (2)").mkdir()
    TM.save_state(ident, root=str(root), incomplete=str(inc), final="show (2)")
    assert BS.task_paths(ident) == [inc, root / "show (2)"]
    TM.save_state(ident, final="..\\..\\Windows")
    assert BS.task_paths(ident) == [inc], "a junk final name names nothing"
    assert BS.final_path({"root": str(root), "final": "x"}) == str(root / "x") and BS.final_path({}) == ""


# ====================================================================== synced folders, %APPDATA% files
def test_synced_folders(og_tmp):
    env = {"OneDrive": str(og_tmp / "od")}
    assert BS.sync_folder(og_tmp / "od" / "bt", env) == "OneDrive"
    assert BS.sync_folder(og_tmp / "OneDrive - Contoso" / "x", {}) == "OneDrive"
    assert BS.sync_folder(og_tmp / "Dropbox" / "bt", {}) == "Dropbox"
    assert BS.sync_folder(og_tmp / "Google Drive" / "bt", {}) == "Google Drive"
    assert BS.sync_folder(og_tmp / "我的坚果云" / "bt", {}) == "坚果云", "as the settings dialog names it"
    assert BS.sync_folder(og_tmp / "plain" / "bt", {}) == ""
    assert BS.SYNC_ANY == "同步文件夹"


def test_what_a_finished_torrent_leaves_in_incomplete(og_tmp):
    """After the move only what was fetched of files deselected late stays: counted (files, bytes on the drive) for
    the log line, never removed."""
    inc = og_tmp / "bt" / TM.INCOMPLETE_DIR / ("a" * 16)
    assert BS.leftover(str(inc)) == (0, 0)
    (inc / "show" / "sub").mkdir(parents=True)
    (inc / "show" / "b.mkv").write_bytes(b"b" * 5000)
    (inc / "show" / "sub" / "d.mkv").write_bytes(b"d" * 3000)
    n, disk = BS.leftover(str(inc))
    assert n == 2 and disk >= 8000
    assert sorted(p.name for p in inc.rglob("*") if p.is_file()) == ["b.mkv", "d.mkv"]


def test_resume_and_metadata_files_are_written_atomically(fresh_appdata):
    ident = "1" * 40
    assert BS.load_resume(ident) == b"" and not (fresh_appdata / "bt").exists(), "reading creates nothing"
    BS.save_resume(ident, b"d4:abcde")
    assert BS.load_resume(ident) == b"d4:abcde" and not list((fresh_appdata / "bt").rglob("*.tmp"))
    BS.drop_resume(ident)
    assert BS.load_resume(ident) == b""
    info = TM.bencode({"name": "x", "piece length": 16384, "pieces": b"\0" * 20, "length": 1})
    data = BS.store_metadata(ident, info)
    assert data == b"d4:info" + info + b"e" and TM.torrent_path(ident).read_bytes() == data
    assert BS.load_torrent_file(ident) == data
    assert BS.load_torrent_file("2" * 40, str(TM.torrent_path(ident))) == b"", "another torrent's file is not taken"
