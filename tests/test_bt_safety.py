"""v0.14 G2: what a torrent may do to this computer - torrent_meta.safe_layout's policy (engines/bt_safety.py) on
hand-made bad torrents (tests/bt_local.bad_torrent), the limits on files and .torrent size, the 「来自网络」 mark.

Every layout is checked the same way (:func:`_inside`): each path is relative, has no '..' / drive / separator inside
a component, resolves below the save folder, and fits Windows' 260 characters below the longer .incomplete folder."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from bt_local import bad_torrent
from cozone.core import torrent_meta as TM
from cozone.engines import bt_safety as BS

ROOT = "D:\\dl\\bt"


def _layout(files, name="show", root=ROOT):
    info = TM.read_torrent(bad_torrent(files, name=name))
    inc = TM.incomplete_dir(root, info.ident)
    return info, TM.safe_layout(info, root, inc), inc


def _inside(lay, inc, root=ROOT):
    for p in lay.paths:
        if p is None:
            continue
        assert not os.path.isabs(p) and not os.path.splitdrive(p)[0], p
        parts = Path(p).parts
        assert all(c not in ("", ".", "..") and ":" not in c and "/" not in c for c in parts), p
        for base in (root, inc):
            full = os.path.normpath(os.path.join(base, p))
            assert os.path.commonpath([full, base]) == base, p
        assert BS.u16len(os.path.join(inc, p)) <= BS.PATH_MAX, (len(os.path.join(inc, p)), p)


def test_traversal_drive_letters_and_absolute_paths_stay_inside():
    files = [(["..", "..", "x.dll"], 1), (["C:", "Windows", "evil.dll"], 1), (["\\\\server", "share.txt"], 1),
             (["/etc", "passwd"], 1), (["C:\\Users\\a.exe"], 1), (["a/b\\c.txt"], 1), ([".", "dot.txt"], 1)]
    info, lay, inc = _layout(files, name="..")
    assert lay.problem == "" and None not in lay.paths
    _inside(lay, inc)
    assert lay.paths[0] == os.path.join("_", "_", "_", "x.dll")
    assert lay.paths[1] == os.path.join("_", "C_", "Windows", "evil.dll")
    assert lay.paths[4] == os.path.join("_", "C__Users_a.exe") and lay.paths[5] == os.path.join("_", "a_b_c.txt")
    assert any("已改名" in n for n in lay.notes)


def test_reserved_names_control_and_bidi_characters():
    files = [(["con.txt"], 1), (["AUX"], 1), (["COM\u00b9.txt"], 1), (["CONIN$"], 1), (["a\x01b.txt"], 1),
             (["x\u202egpj.exe"], 1), (["i\u2066s\u2069o.mkv"], 1), (["del\x7fc\x9b.txt"], 1), (["trail. "], 1),
             (["\u200bzero.txt"], 1)]
    info, lay, inc = _layout(files)
    _inside(lay, inc)
    names = [Path(p).name for p in lay.paths]
    assert names[:4] == ["_con.txt", "_AUX", "_COM\u00b9.txt", "_CONIN$"]
    assert names[4] == "a_b.txt" and names[5] == "xgpj.exe", "the RLO is dropped: no reversed extension"
    assert names[6] == "iso.mkv" and names[7] == "del_c_.txt" and names[8] == "trail" and names[9] == "zero.txt"
    assert not any(0x200b <= ord(ch) <= 0x206f or ord(ch) < 32 for p in lay.paths for ch in p)


def test_case_only_duplicates_and_names_that_clean_alike():
    files = [(["Show", "A.txt"], 1), (["Show", "a.txt"], 2), (["show", "x.bin"], 3), (["a:b.txt"], 4),
             (["a_b.txt"], 5), (["clash"], 6), (["clash", "inner.txt"], 7)]
    info, lay, inc = _layout(files, name="top")
    _inside(lay, inc)
    low = [p.lower() for p in lay.paths]
    assert len(set(low)) == len(low), lay.paths
    assert lay.paths[0] == os.path.join("top", "Show", "A.txt")
    assert lay.paths[1] == os.path.join("top", "Show", "a (2).txt"), "one NTFS folder holds one of them"
    assert lay.paths[2] == os.path.join("top", "show (2)", "x.bin"), "another folder of the torrent is not merged"
    assert lay.paths[3] == os.path.join("top", "a_b.txt") and lay.paths[4] == os.path.join("top", "a_b (2).txt")
    assert lay.paths[5] == os.path.join("top", "clash")
    assert lay.paths[6] == os.path.join("top", "clash (2)", "inner.txt"), "a folder never merges with a file"


def test_300_character_names_fit_the_longer_incomplete_path():
    long_name = "名" * 150 + "x" * 150 + ".mkv"
    deep = ["d" * 120, "e" * 120]
    files = [([long_name], 1), (deep + ["f" * 200 + ".srt"], 1), (deep + ["f" * 199 + ".srt"], 1),
             (["\U0001f600" * 140 + ".txt"], 1)]
    info, lay, inc = _layout(files, name="t" * 100)
    assert lay.problem == ""
    _inside(lay, inc)
    assert Path(lay.paths[0]).suffix == ".mkv" and Path(lay.paths[1]).suffix == ".srt"
    assert len({p.lower() for p in lay.paths}) == 4, "shortened names stay unique"
    final = os.path.join(ROOT, lay.paths[1])
    assert len(final) < len(os.path.join(inc, lay.paths[1])), "the budget is the .incomplete path's"


def test_a_save_folder_too_long_for_any_name_refuses_the_torrent():
    root = "D:\\" + "r" * 230
    info, lay, inc = _layout([(["a.mkv"], 1)], root=root)
    assert lay.problem.startswith("BT 保存位置的路径太长") and lay.paths == [None]


def test_symlinks_and_pad_files_are_never_created():
    files = [(["ok.mkv"], 5), ([".pad", "3"], 3, "p"), (["link"], 0, "l"), (["run.sh"], 1, "x")]
    info, lay, inc = _layout(files)
    assert lay.paths[1] is None and lay.paths[2] is None and lay.paths[3] == os.path.join("show", "run.sh")
    assert info.total == 6 and any("不创建符号链接" in n for n in lay.notes)


def test_more_than_20000_files_or_a_10_mb_torrent_are_refused():
    t0 = time.monotonic()
    data = bad_torrent([([f"f{i:06d}.bin"], 1) for i in range(100_000)])
    info = TM.read_torrent(data)
    lay = TM.safe_layout(info, ROOT, TM.incomplete_dir(ROOT, info.ident))
    assert lay.problem == BS.TOO_MANY.format(n=100_000, max=20_000) and lay.paths == [None] * 100_000
    ok = TM.read_torrent(bad_torrent([([f"f{i:05d}.bin"], 1) for i in range(20_000)]))
    lay = TM.safe_layout(ok, ROOT, TM.incomplete_dir(ROOT, ok.ident))
    assert lay.problem == "" and None not in lay.paths
    assert time.monotonic() - t0 < 30, "big torrents are laid out quickly"
    with pytest.raises(TM.TorrentError, match="超过 10 MB"):
        TM.read_torrent(b"d4:info" + b"0" * (TM.MAX_TORRENT + 1) + b"e")


def test_a_torrent_whose_piece_hashes_do_not_fit_its_size_is_refused():
    """libtorrent refuses such a file; torrent_meta says why before any task exists (a drop, the preview)."""
    def torrent(n_hashes: int, length: int) -> bytes:
        return TM.bencode({"info": {"name": "x.iso", "piece length": 16384, "pieces": b"\x11" * 20 * n_hashes,
                                    "length": length}})

    for n, length in ((1, 16384 * 10), (3, 16384 * 2), (2, 16384)):
        with pytest.raises(TM.TorrentError, match="分块校验值的数量和文件大小对不上"):
            TM.read_torrent(torrent(n, length))
    assert TM.read_torrent(torrent(10, 16384 * 10)).total == 16384 * 10
    assert TM.read_torrent(torrent(11, 16384 * 10 + 1)).total == 16384 * 10 + 1
    pads = bad_torrent([(["a.bin"], 3), ([".pad", "16381"], 16381, "p"), (["b.bin"], 7)])
    assert TM.read_torrent(pads).total == 10, "pad files hold piece space: 2 pieces for 16391 bytes"


def test_many_identical_names_stay_linear():
    t0 = time.monotonic()
    info, lay, inc = _layout([(["same.txt"], 1)] * 20_000)
    assert lay.problem == "" and time.monotonic() - t0 < 10
    assert lay.paths[0] == os.path.join("show", "same.txt") and lay.paths[-1] == os.path.join("show",
                                                                                             "same (20000).txt")
    assert len({p.lower() for p in lay.paths}) == 20_000


def test_the_frozen_stub_shapes_still_hold():
    """The contract's stub cases (test_contracts_v014.test_safe_layout_stub_keeps_everything_below_the_root) under
    the real policy."""
    files = [(["..", "..", "evil.exe"], 1), (["C:", "a:b<c>.txt"], 1), ([".pad", "1"], 1, "p"), (["link"], 1, "l"),
             (["ok.mkv"], 1)]
    info, lay, inc = _layout(files, name="..")
    assert lay.paths[0] == os.path.join("_", "_", "_", "evil.exe") and lay.paths[4] == os.path.join("_", "ok.mkv")
    assert lay.paths[1] == os.path.join("_", "C_", "a_b_c_.txt") and lay.paths[2] is lay.paths[3] is None


@pytest.mark.skipif(os.name != "nt", reason="NTFS alternate data streams")
def test_zone_identifier_is_written_and_read_back(og_tmp):
    exe, mkv, doc = og_tmp / "setup.exe", og_tmp / "ep01.mkv", og_tmp / "a" / ("d" * 240) / "报告.docx"
    for p in (exe, mkv):
        p.write_bytes(b"MZ")
    os.makedirs(BS.long_path(doc.parent))                           # (deeper than 260 characters)
    with open(BS.long_path(doc), "wb") as f:
        f.write(b"PK")
    try:
        assert BS.mark_zone(doc) and BS.read_zone(doc) == 3
    finally:
        os.remove(BS.long_path(doc))
        os.rmdir(BS.long_path(doc.parent))
    assert BS.mark_zone(exe) and BS.read_zone(exe) == 3
    assert not BS.mark_zone(mkv) and BS.read_zone(mkv) is None, "media files stay unmarked"
    with open(str(exe) + ":Zone.Identifier", encoding="ascii", newline="") as f:
        assert f.read() == "[ZoneTransfer]\r\nZoneId=3\r\n"
    assert all(BS.is_risky(f"x.{e}") for e in ("zip", "7z", "ps1", "bat", "xlsm", "iso", "lnk", "msi"))
    assert all(BS.is_risky(f"x.{e}") for e in ("msu", "appref-ms", "diagcab", "jnlp", "html", "svg", "cer", "SCT"))
    assert not any(BS.is_risky(f"x.{e}") for e in ("mkv", "mp4", "jpg", "flac", "srt", "nfo", ""))
    assert not BS.mark_zone(og_tmp / "missing.exe")
