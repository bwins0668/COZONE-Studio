"""v1.0.0 macOS native ``~/.Trash`` safe recycle and Finder ``/usr/bin/open`` reveal tests.

Simulates ``sys.platform == "darwin"`` and isolates ``Path.home()`` to ``tmp_path`` so tests run
deterministically offline on both Windows and macOS without touching any real user Trash or Finder.
"""
from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core import result_reveal_worker as RW
from cozone.core import trash as T
from cozone.core.library import Library
from cozone.core.result_reveal import RevealRequest, RevealResponse


@pytest.fixture
def darwin_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "mac_home"
    home.mkdir(parents=True, exist_ok=True)
    if sys.platform != "darwin" and "_scproxy" not in sys.modules:
        monkeypatch.setitem(
            sys.modules,
            "_scproxy",
            SimpleNamespace(
                _get_proxy_settings=lambda: {"exclude_simple": False, "exceptions": []},
                _get_proxies=lambda: {},
            ),
        )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _stat_result(mode: int, *, dev: int = 10, size: int = 128, mtime: float = 1700000000.0):
    return SimpleNamespace(st_mode=mode, st_dev=dev, st_size=size, st_mtime=mtime)


def _reveal_req(path: str, *, kind: str = "file", reveal: bool = True) -> RevealRequest:
    return RevealRequest("macos-reveal", 3, path, kind, reveal)


# ====================================================================== Trash: platform & availability
def test_darwin_available_and_unsupported_platform_refusal(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    monkeypatch.setattr(sys, "platform", "darwin")
    assert T._make_shell_recycle() is T._darwin_recycle
    assert T.available() is True

    monkeypatch.setattr(sys, "platform", "linux")
    assert T._make_shell_recycle() is None
    assert T.available() is False
    keep = tmp_path / "keep_on_linux.mp4"
    keep.write_bytes(b"safe-data")
    assert T.recycle_guard(str(keep)) == T.NO_BIN
    res = T.trash_files([str(keep)])
    assert res["trashed"] == []
    assert res["failed"] == [(os.path.normpath(os.path.abspath(str(keep))), T.NO_BIN)]
    assert keep.read_bytes() == b"safe-data"


# ====================================================================== Trash: single, batch, cancel & library
def test_darwin_single_and_batch_trash_creates_trash_dir_and_preserves_bytes(darwin_home, tmp_path, monkeypatch):
    monkeypatch.setattr(T, "BATCH", 3)
    dl = tmp_path / "downloads"
    dl.mkdir()
    single = dl / "intro.mp4"
    single.write_bytes(b"video-payload-0")

    trash_dir = darwin_home / ".Trash"
    assert not trash_dir.exists()

    r1 = T.trash_files([str(single)])
    assert r1 == {
        "trashed": [os.path.normpath(os.path.abspath(str(single)))],
        "missing": [],
        "failed": [],
        "cancelled": False,
    }
    assert trash_dir.is_dir()
    assert not single.exists()
    assert (trash_dir / "intro.mp4").read_bytes() == b"video-payload-0"

    # Multi-batch move + progress + mid-batch stop leaves remaining files untouched
    many = []
    for idx in range(8):
        p = dl / f"item_{idx:02d}.jpg"
        p.write_bytes(f"img-{idx}".encode("ascii"))
        many.append(p)

    progress_seen: list[tuple[int, int]] = []
    r2 = T.trash_files([str(p) for p in many[:5]], progress=lambda done, total, _n: progress_seen.append((done, total)))
    assert len(r2["trashed"]) == 5 and not r2["failed"] and not r2["cancelled"]
    assert progress_seen == [(3, 5), (5, 5)]
    for idx in range(5):
        assert not many[idx].exists()
        assert (trash_dir / f"item_{idx:02d}.jpg").read_bytes() == f"img-{idx}".encode("ascii")

    # Cancellation after first batch of 3 keeps remaining files intact
    rest = many[5:]
    extra = [dl / "extra_0.jpg", dl / "extra_1.jpg"]
    for p in extra:
        p.write_bytes(b"extra")
    batch_candidates = rest + extra  # 5 files total, BATCH=3
    stop_calls = {"n": 0}

    def stop_after_first() -> bool:
        stop_calls["n"] += 1
        return stop_calls["n"] > 1

    r3 = T.trash_files([str(p) for p in batch_candidates], stop=stop_after_first)
    assert r3["cancelled"] is True
    assert len(r3["trashed"]) == 3 and not r3["failed"]
    assert all(not p.exists() for p in batch_candidates[:3])
    assert all(p.is_file() for p in batch_candidates[3:])


def test_darwin_trash_posts_updates_library_and_deleted_ledger(darwin_home, tmp_path):
    author_dir = tmp_path / "dl" / "x" / "creator"
    author_dir.mkdir(parents=True)
    media = author_dir / "20260101_9001_1.jpg"
    caption = author_dir / "20260101_9001.txt"
    media.write_bytes(b"jpg-bytes" * 20)
    caption.write_text("caption text", encoding="utf-8")

    lib = Library(tmp_path / "lib.db")
    try:
        lib.scan(tmp_path / "dl")
        rows = lib.search(limit=10)
        assert len(rows) == 1
        res = T.trash_posts(lib, [rows[0]["id"]])
        assert res["posts"] == 1 and res["files"] == 1 and res["captions"] == 1 and not res["failed"]
        assert not media.exists() and not caption.exists()
        assert (darwin_home / ".Trash" / "20260101_9001_1.jpg").read_bytes() == b"jpg-bytes" * 20
        assert (darwin_home / ".Trash" / "20260101_9001.txt").read_text(encoding="utf-8") == "caption text"
        assert "20260101_9001_1.jpg" in (author_dir / ".og_deleted.txt").read_text(encoding="utf-8")
    finally:
        lib.close()


# ====================================================================== Trash: collision safety in ~/.Trash
def test_darwin_duplicate_filename_collision_appends_timestamp_and_counter(darwin_home, tmp_path, monkeypatch):
    trash_dir = darwin_home / ".Trash"
    trash_dir.mkdir(mode=0o700)
    existing = trash_dir / "clip.mp4"
    existing.write_bytes(b"already-in-trash")

    fixed_time = time.strptime("2026-12-03 18:30:05", "%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(T.time, "localtime", lambda *a: fixed_time)

    sources = []
    for idx in range(1, 4):
        sub = tmp_path / f"dir_{idx}"
        sub.mkdir()
        p = sub / "clip.mp4"
        p.write_bytes(f"version-{idx}".encode("ascii"))
        sources.append(p)

    # Also verify extensionless and dotfile collision naming
    sub_misc = tmp_path / "misc"
    sub_misc.mkdir()
    (trash_dir / "README").write_bytes(b"old-readme")
    (trash_dir / ".note").write_bytes(b"old-dotfile")
    readme_src = sub_misc / "README"
    dot_src = sub_misc / ".note"
    readme_src.write_bytes(b"new-readme")
    dot_src.write_bytes(b"new-dotfile")

    res = T.trash_files([*(str(p) for p in sources), str(readme_src), str(dot_src)])
    assert len(res["trashed"]) == 5 and not res["failed"]
    assert all(not p.exists() for p in [*sources, readme_src, dot_src])

    # Pre-existing trashed files are NEVER overwritten; every copy is intact under Finder-style names
    assert (trash_dir / "clip.mp4").read_bytes() == b"already-in-trash"
    assert (trash_dir / "clip 18-30-05.mp4").read_bytes() == b"version-1"
    assert (trash_dir / "clip 18-30-05 2.mp4").read_bytes() == b"version-2"
    assert (trash_dir / "clip 18-30-05 3.mp4").read_bytes() == b"version-3"
    assert (trash_dir / "README").read_bytes() == b"old-readme"
    assert (trash_dir / "README 18-30-05").read_bytes() == b"new-readme"
    assert (trash_dir / ".note").read_bytes() == b"old-dotfile"
    assert (trash_dir / ".note 18-30-05").read_bytes() == b"new-dotfile"


# ====================================================================== Trash: symlinks, missing & folders
def test_darwin_missing_folder_and_symlink_handling(darwin_home, tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    real_target = work / "target.bin"
    real_target.write_bytes(b"keep-target-alive")
    real_folder = work / "sub_dir"
    real_folder.mkdir()
    (real_folder / "inside.txt").write_text("do-not-touch", encoding="utf-8")
    missing = work / "does_not_exist.mp4"

    res_basic = T.trash_files([str(missing), str(real_folder)])
    assert res_basic["trashed"] == []
    assert res_basic["missing"] == [os.path.normpath(os.path.abspath(str(missing)))]
    assert res_basic["failed"] == [(os.path.normpath(os.path.abspath(str(real_folder))), "是文件夹，未删除")]
    assert real_folder.is_dir() and (real_folder / "inside.txt").is_file()

    # Test real filesystem symlinks when permitted by OS, else deterministic lstat/islink simulation
    link_ok = work / "sym_valid.bin"
    link_dangling = work / "sym_broken.bin"
    symlinks_created = False
    try:
        os.symlink(real_target, link_ok)
        os.symlink(work / "vanished_target.bin", link_dangling)
        symlinks_created = True
    except OSError:
        symlinks_created = False

    if symlinks_created:
        res_sym = T.trash_files([str(link_ok), str(link_dangling)])
        assert len(res_sym["trashed"]) == 2 and not res_sym["failed"] and not res_sym["missing"]
        assert not os.path.lexists(link_ok) and not os.path.lexists(link_dangling)
        assert real_target.read_bytes() == b"keep-target-alive"
        assert os.path.islink(darwin_home / ".Trash" / "sym_valid.bin")
        assert os.path.islink(darwin_home / ".Trash" / "sym_broken.bin")
    else:
        # Simulate symlink + dangling symlink on Windows hosts without SeCreateSymbolicLinkPrivilege
        fake_link = work / "simulated_link.bin"
        fake_link.write_bytes(b"link-placeholder")
        fake_link_norm = os.path.normpath(os.path.abspath(str(fake_link)))
        real_lstat = os.lstat
        real_islink = os.path.islink
        trash_dev = os.stat(darwin_home).st_dev

        def fake_lstat_fn(p, *a, **kw):
            st = real_lstat(p, *a, **kw)
            if os.path.normpath(os.path.abspath(str(p))) == fake_link_norm:
                return _stat_result(stat.S_IFLNK | 0o777, dev=trash_dev, size=12, mtime=st.st_mtime)
            return st

        monkeypatch.setattr(os, "lstat", fake_lstat_fn)
        monkeypatch.setattr(
            os.path,
            "islink",
            lambda p: os.path.normpath(os.path.abspath(str(p))) == fake_link_norm or real_islink(p),
        )
        res_sym = T.trash_files([str(fake_link)])
        assert res_sym["trashed"] == [fake_link_norm] and not res_sym["failed"]
        assert not fake_link.exists()
        assert (darwin_home / ".Trash" / "simulated_link.bin").exists()
        assert real_target.read_bytes() == b"keep-target-alive"


# ====================================================================== Trash: recycle_guard & cross-volume safety
def test_darwin_recycle_guard_unwritable_trash_and_cross_volume_space_checks(darwin_home, tmp_path, monkeypatch):
    sample = tmp_path / "sample.mp4"
    sample.write_bytes(b"x" * 200)

    # 1. If ~/.Trash is a regular file instead of a directory -> refused, sample untouched
    bad_home = tmp_path / "bad_home"
    bad_home.mkdir()
    (bad_home / ".Trash").write_bytes(b"not-a-dir")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: bad_home))
    why_file = T.recycle_guard(str(sample))
    assert why_file is not None and "未删除" in why_file
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: darwin_home))

    # 2. Unwritable ~/.Trash -> refused
    bad_trash = darwin_home / ".Trash"
    real_access = os.access
    trash_norm = os.path.normcase(os.path.abspath(str(bad_trash)))
    monkeypatch.setattr(
        os,
        "access",
        lambda p, mode: False if os.path.normcase(os.path.abspath(str(p))) == trash_norm else real_access(p, mode),
    )
    why_ro = T.recycle_guard(str(sample))
    assert why_ro == "废纸篓目录不可写，文件未删除"
    monkeypatch.setattr(os, "access", real_access)

    # 3. Cross-volume file without .Trashes/<uid>: checks free space on ~/.Trash before cross-device move
    ext_dir = tmp_path / "external_vol"
    ext_dir.mkdir()
    f1 = ext_dir / "part1.bin"
    f2 = ext_dir / "part2.bin"
    f3 = ext_dir / "part3.bin"
    f1.write_bytes(b"a" * 200)
    f2.write_bytes(b"b" * 250)
    f3.write_bytes(b"c" * 100)

    real_lstat = os.lstat

    def fake_lstat(p, *a, **kw):
        st = real_lstat(p, *a, **kw)
        if os.path.normcase(os.path.abspath(str(p))).startswith(os.path.normcase(os.path.abspath(str(ext_dir)))):
            return _stat_result(st.st_mode, dev=st.st_dev + 999, size=st.st_size, mtime=st.st_mtime)
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=1000, used=500, free=500))

    # Standalone guard boundary check
    assert T.recycle_guard(str(f1), size=500) is None
    assert T.recycle_guard(str(f1), size=501) == "废纸篓所在磁盘空间不足，文件未删除"

    # Batch cumulative space reservation: 200 + 250 <= 500 succeed, 3rd file (+100 = 550 > 500) is refused!
    res = T.trash_files([str(f1), str(f2), str(f3)])
    assert sorted(os.path.basename(p) for p in res["trashed"]) == ["part1.bin", "part2.bin"]
    assert res["failed"] == [(os.path.normpath(os.path.abspath(str(f3))), "废纸篓所在磁盘空间不足，文件未删除")]
    assert not f1.exists() and not f2.exists()
    assert f3.read_bytes() == b"c" * 100
    assert (darwin_home / ".Trash" / "part1.bin").read_bytes() == b"a" * 200
    assert (darwin_home / ".Trash" / "part2.bin").read_bytes() == b"b" * 250


def test_darwin_permission_and_busy_errors_never_unlink_or_rmtree(darwin_home, tmp_path, monkeypatch):
    # Safety red line: user files must NEVER be unlinked or rmtree'd on failure
    monkeypatch.setattr(os, "unlink", lambda *_a, **_kw: pytest.fail("os.unlink must never be called"))
    monkeypatch.setattr(os, "remove", lambda *_a, **_kw: pytest.fail("os.remove must never be called"))
    monkeypatch.setattr(Path, "unlink", lambda *_a, **_kw: pytest.fail("Path.unlink must never be called"))
    monkeypatch.setattr(shutil, "rmtree", lambda *_a, **_kw: pytest.fail("shutil.rmtree must never be called"))

    d = tmp_path / "protected"
    d.mkdir()
    ok_file = d / "good.mp4"
    denied_file = d / "denied.mp4"
    busy_file = d / "busy.mp4"
    for p, content in ((ok_file, b"ok"), (denied_file, b"denied"), (busy_file, b"busy")):
        p.write_bytes(content)

    real_rename = os.rename

    def guarded_rename(src, dst):
        name = os.path.basename(src)
        if name == "denied.mp4":
            raise PermissionError(errno.EACCES, "Permission denied", src)
        if name == "busy.mp4":
            raise OSError(errno.EBUSY, "Resource busy", src)
        return real_rename(src, dst)

    monkeypatch.setattr(os, "rename", guarded_rename)
    res = T.trash_files([str(ok_file), str(denied_file), str(busy_file)])
    assert res["trashed"] == [os.path.normpath(os.path.abspath(str(ok_file)))]
    failed_by_name = {os.path.basename(p): why for p, why in res["failed"]}
    assert failed_by_name == {
        "denied.mp4": "没有权限（文件只读或被保护）",
        "busy.mp4": "文件正被其他程序使用",
    }
    assert not ok_file.exists() and (darwin_home / ".Trash" / "good.mp4").read_bytes() == b"ok"
    assert denied_file.read_bytes() == b"denied"
    assert busy_file.read_bytes() == b"busy"


# ====================================================================== Finder Reveal: /usr/bin/open
def test_darwin_reveal_file_and_folder_invoke_usr_bin_open_without_shell(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), dict(kwargs)))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(RW.subprocess, "run", fake_run)

    # File with spaces & shell metacharacters: passed as direct argv list with -R and shell=False
    file_target = "/Users/demo/Downloads/clip & $(touch pwn); 'quote'.mp4"
    req_file = _reveal_req(file_target, kind="file")
    resp_file = RW.reveal(req_file, stat_path=lambda _p: _stat_result(stat.S_IFREG | 0o644))
    assert resp_file.matches(req_file)
    assert resp_file.state == "requested" and resp_file.reason == "finder_request_submitted"
    assert RevealResponse.from_bytes(resp_file.to_bytes()) == resp_file
    assert len(calls) == 1
    assert calls[0][0] == ["/usr/bin/open", "-R", file_target]
    assert calls[0][1]["shell"] is False
    assert calls[0][1]["stdin"] is subprocess.DEVNULL
    assert calls[0][1]["stdout"] is subprocess.DEVNULL
    assert calls[0][1]["stderr"] is subprocess.DEVNULL

    # Folder: invoked without -R
    calls.clear()
    folder_target = "/Users/demo/Downloads/Collection Folder"
    req_folder = _reveal_req(folder_target, kind="folder")
    resp_folder = RW.reveal(req_folder, stat_path=lambda _p: _stat_result(stat.S_IFDIR | 0o755))
    assert resp_folder.matches(req_folder)
    assert resp_folder.state == "requested" and resp_folder.reason == "finder_request_submitted"
    assert RevealResponse.from_bytes(resp_folder.to_bytes()) == resp_folder
    assert len(calls) == 1
    assert calls[0][0] == ["/usr/bin/open", folder_target]
    assert calls[0][1]["shell"] is False


@pytest.mark.parametrize(
    "outcome,expected_state,expected_reason",
    [
        (SimpleNamespace(returncode=1), "error", "finder_request_failed"),
        (SimpleNamespace(returncode=13), "unreadable", "permission_denied"),
        (SimpleNamespace(returncode=126), "unreadable", "permission_denied"),
        (SimpleNamespace(returncode=127), "unsupported", "open_unavailable"),
        (FileNotFoundError(errno.ENOENT, "no /usr/bin/open"), "unsupported", "open_unavailable"),
        (PermissionError(errno.EACCES, "denied"), "unreadable", "permission_denied"),
        (subprocess.TimeoutExpired(cmd=["/usr/bin/open"], timeout=10), "timeout", "open_timeout"),
        (RuntimeError("unexpected failure"), "error", "shell_operation_failed"),
    ],
)
def test_darwin_reveal_maps_exit_codes_and_errors_to_valid_wire_responses(
    monkeypatch, outcome, expected_state, expected_reason
):
    monkeypatch.setattr(sys, "platform", "darwin")

    def fake_run(_cmd, **_kwargs):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(RW.subprocess, "run", fake_run)
    req = _reveal_req("/Users/demo/Downloads/video.mp4", kind="file")
    resp = RW.reveal(req, stat_path=lambda _p: _stat_result(stat.S_IFREG | 0o644))
    assert resp.matches(req)
    assert resp.state == expected_state and resp.reason == expected_reason
    assert RevealResponse.from_bytes(resp.to_bytes()) == resp


def test_darwin_reveal_guards_unchecked_bad_paths_missing_and_kind_changed_without_spawning(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(RW.subprocess, "run", lambda *_a, **_kw: pytest.fail("/usr/bin/open must not run"))

    # 1. Unchecked request never stats or spawns
    unchecked = _reveal_req("/Users/demo/Downloads/a.mp4", reveal=False)
    r_un = RW.reveal(unchecked, stat_path=lambda _p: pytest.fail("must not stat"))
    assert r_un.state == "unchecked" and r_un.reason == "not_requested"

    # 2. Invalid / relative / option-injection / UNC / control-char paths rejected before stat
    for bad in ("relative/file.mp4", "-R", "--args", "//server/share/file.mp4", "/Users/demo/bad\x00.mp4", ""):
        r_bad = RW.reveal(_reveal_req(bad), stat_path=lambda _p: pytest.fail("must not stat"))
        assert r_bad.state == "unsupported" and r_bad.reason == "unsupported_path"

    # 3. Missing file -> missing
    r_miss = RW.reveal(
        _reveal_req("/Users/demo/Downloads/gone.mp4"),
        stat_path=lambda _p: (_ for _ in ()).throw(FileNotFoundError()),
    )
    assert r_miss.state == "missing" and r_miss.reason == "not_found"

    # 4. Kind changed (file replaced by folder, or folder replaced by file) -> kind_changed
    r_kc1 = RW.reveal(
        _reveal_req("/Users/demo/Downloads/swapped", kind="file"),
        stat_path=lambda _p: _stat_result(stat.S_IFDIR | 0o755),
    )
    r_kc2 = RW.reveal(
        _reveal_req("/Users/demo/Downloads/swapped.app", kind="folder"),
        stat_path=lambda _p: _stat_result(stat.S_IFREG | 0o755),
    )
    assert r_kc1.state == "kind_changed" and r_kc2.state == "kind_changed"


def test_darwin_audit_allowlist_permits_only_usr_bin_open(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert RW._allowed_darwin_open_audit(
        "subprocess.Popen", ("/usr/bin/open", ["/usr/bin/open", "-R", "/Users/demo/a.mp4"], None, None)
    )
    assert RW._allowed_darwin_open_audit(
        "os.posix_spawn", (b"/usr/bin/open", [b"/usr/bin/open", b"/Users/demo/folder"], {})
    )
    assert not RW._allowed_darwin_open_audit("subprocess.Popen", ("/bin/sh", ["/bin/sh", "-c", "id"], None, None))
    assert not RW._allowed_darwin_open_audit(
        "subprocess.Popen", ("/usr/bin/open", ["/usr/bin/open", "-a", "Terminal", "/Users/demo/x"], None, None)
    )

    monkeypatch.setattr(sys, "platform", "win32")
    assert not RW._allowed_darwin_open_audit(
        "subprocess.Popen", ("/usr/bin/open", ["/usr/bin/open", "-R", "/Users/demo/a.mp4"], None, None)
    )


def test_darwin_reveal_real_tmp_path_file_and_folder_and_volume_trashes(darwin_home, tmp_path, monkeypatch):
    # Real filesystem file & folder on tmp_path revealed via mocked /usr/bin/open
    calls: list[list[str]] = []
    monkeypatch.setattr(RW.subprocess, "run", lambda cmd, **_kw: calls.append(list(cmd)) or SimpleNamespace(returncode=0))

    real_file = tmp_path / "episode_01.mkv"
    real_file.write_bytes(b"mkv-bytes")
    real_dir = tmp_path / "season_01"
    real_dir.mkdir()

    r_f = RW.reveal(_reveal_req(str(real_file), kind="file"))
    r_d = RW.reveal(_reveal_req(str(real_dir), kind="folder"))
    assert r_f.state == "requested" and r_d.state == "requested"
    assert calls == [["/usr/bin/open", "-R", str(real_file)], ["/usr/bin/open", str(real_dir)]]

    # Per-volume .Trashes/<uid> moves same-volume external files without cross-device copy
    mount_root = tmp_path / "vol_ext"
    vol_user_trash = mount_root / ".Trashes" / "501"
    vol_sub = mount_root / "movies"
    vol_user_trash.mkdir(parents=True)
    vol_sub.mkdir(parents=True)
    ext_movie = vol_sub / "external_clip.mp4"
    ext_movie.write_bytes(b"external-video")

    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    real_lstat = os.lstat
    real_stat = os.stat
    mount_norm = os.path.normcase(os.path.abspath(str(mount_root)))

    def vol_stat(fn, p, *a, **kw):
        st = fn(p, *a, **kw)
        if os.path.normcase(os.path.abspath(str(p))).startswith(mount_norm):
            return _stat_result(st.st_mode, dev=st.st_dev + 777, size=st.st_size, mtime=st.st_mtime)
        return st

    monkeypatch.setattr(os, "lstat", lambda p, *a, **kw: vol_stat(real_lstat, p, *a, **kw))
    monkeypatch.setattr(os, "stat", lambda p, *a, **kw: vol_stat(real_stat, p, *a, **kw))
    # Even if ~/.Trash had 0 free bytes, same-volume .Trashes/501 succeeds via atomic rename!
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=1000, used=1000, free=0))

    assert T.recycle_guard(str(ext_movie)) is None
    res_vol = T.trash_files([str(ext_movie)])
    assert res_vol["trashed"] == [os.path.normpath(os.path.abspath(str(ext_movie)))] and not res_vol["failed"]
    assert not ext_movie.exists()
    assert (vol_user_trash / "external_clip.mp4").read_bytes() == b"external-video"

